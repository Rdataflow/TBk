# -*- coding: utf-8 -*-
"""Measure how much two results of «Generate BK» differ: matching of the stands, areas, categories and numbers.

    python3 tbk_qgis/test/compare_details.py <reference folder> <new folder> [--out <folder>] [--all]

Compares the stand map and the local densities, with --all also the polygon layers in bk_process. compare_results.py
only tells whether files are the same, this script tells by how much they differ. Rasters are not compared.

Verdict of each layer:
  IDENTICAL         same attributes and geometries
  EQUIVALENT        only row order, first vertex of a ring or the numbering of the stands differ
  WITHIN TOLERANCE  no polygon differs by more than --tol-area and no DG, NH or percentage by more than --tol-percent,
                    all other attributes are the same
  DIFFERENT         anything else

With --out: summary.txt, regions.csv (one row per layer and region) and changes.gpkg (layer «changed»: polygons above
the tolerance, layer «areas»: what was lost and gained).

Speed: one pass over each file in parallel computes a hash per row. Only rows without the same row in the other file are
read again. Their geometries are normalized, and only those that still differ are intersected, region by region.
Needs GDAL and NumPy only. Exit code 1 if a layer is DIFFERENT.
"""

import argparse
import bisect
import collections
import csv
import hashlib
import multiprocessing
import os
import sqlite3
import struct
import sys
import time

import numpy as np
from osgeo import gdal, ogr, osr

FINAL = ['TBk_Bestandeskarte.gpkg', 'local_densities/TBk_Bestandeskarte_local_densities.gpkg',
         'local_densities/TBk_local_densities.gpkg']
IDENTIFIERS = ('ID', 'ID_stand', 'ID_pre_merge', 'div_id')
CATEGORIES = ('class', 'type', 'PH_STRUCTURE', 'VegZone_Code', 'ForestSite')
# limits of the map styles (tbk_stands_hdom, tbk_stands_nh: upper limit included), DG: of the density classes
CLASSES = {'hdom': ((5, 10, 15, 20, 25, 30, 34, 40), bisect.bisect_left),
           'NH': ((10, 20, 30, 40, 50, 60, 70, 80, 90), bisect.bisect_left),
           'DG': ((25, 40, 60, 85), bisect.bisect_right)}
CHUNK = 20000  # rows per job of the first pass


def class_label(field, value):
    """Category of a value: the value itself, or its class for hdom, DG and NH."""
    if value is None:
        return 'NULL'
    if field not in CLASSES:
        return str(int(value)) if isinstance(value, float) and value.is_integer() else str(value)
    limits, find = CLASSES[field]
    i = find(limits, value)
    return f">{limits[-1]}" if i == len(limits) else f"{limits[i - 1] if i else 0}-{limits[i]}"


def tolerance(field, args):
    name = field.lower()
    if name.startswith(('dg', 'nh')) or name.endswith(('_dg', '_nh', '_pct')):
        return args.tol_percent
    return args.tol_area if 'area' in name else 0


class Layer:
    """Table of a GeoPackage, read with SQLite (faster than OGR, and the geometry stays as bytes)."""

    def __init__(self, path):
        self.path = path
        self.db = sqlite3.connect('file:' + os.path.abspath(path).replace('?', '%3f').replace('#', '%23') + '?mode=ro',
                                  uri=True)
        self.table, self.geom, self.type, self.srs = self.db.execute(
            'SELECT table_name, column_name, geometry_type_name, srs_id FROM gpkg_geometry_columns').fetchone()
        info = self.db.execute(f'PRAGMA table_info("{self.table}")').fetchall()
        self.fid = next(c[1] for c in info if c[5])
        self.types = {c[1]: c[2] for c in info if c[1] not in (self.fid, self.geom)}
        self.fields = list(self.types)

    def select(self, fields):
        return 'SELECT ' + ', '.join(f'"{c}"' for c in [self.fid, self.geom] + fields) + f' FROM "{self.table}"'


def key_fields(fields):
    return [f for f in (('ID_stand', 'class') if 'ID_stand' in fields else ('ID',)) if f in fields]


def region_of(row):
    """Region of a stand: div_id, else the part of the ID before the last «_»."""
    if row.get('div_id') is not None:
        return str(row['div_id'])
    return str(row.get('ID_stand') or row.get('ID') or '').rpartition('_')[0]


def wkb(blob):
    """Geometry without the GeoPackage header."""
    return blob[8 + (0, 32, 48, 48, 64)[blob[3] >> 1 & 7]:]


def area(data):
    """Area of a (multi)polygon in WKB."""
    def polygon(pos):
        rings, = struct.unpack_from('<I', data, pos + 5)
        pos, total = pos + 9, 0.0
        for i in range(rings):
            n, = struct.unpack_from('<I', data, pos)
            xy = np.frombuffer(data, '<f8', 2 * n, pos + 4).reshape(-1, 2)
            if n:
                x, y = xy[:, 0] - xy[0, 0], xy[:, 1] - xy[0, 1]
                part = abs(np.dot(x[:-1], y[1:]) - np.dot(x[1:], y[:-1])) / 2
                total += part if i == 0 else -part
            pos += 4 + 16 * n
        return pos, total

    if data[0] == 1:
        kind, = struct.unpack_from('<I', data, 1)
        if kind == 3:
            return float(polygon(0)[1])
        if kind == 6:
            pos, total = 9, 0.0
            for _ in range(struct.unpack_from('<I', data, 5)[0]):
                pos, part = polygon(pos)
                total += part
            return float(total)
    g = ogr.CreateGeometryFromWkb(data)
    return geom_area(g)


def geom_area(g):
    return g.GetArea() if g is not None and g.GetDimension() == 2 else 0.0


def hash64(data):
    return int.from_bytes(hashlib.blake2b(data, digest_size=8).digest(), 'little')


# --- first pass: one hash per row, and the totals of the categories ---

def scan(job):
    path, fields, first, last = job
    layer = Layer(path)
    fids, hashes, regions = [], [], []
    totals = collections.defaultdict(lambda: [0, 0.0])  # (region, field, category): number, m2
    wrong_area = 0
    names = categories(fields)
    area_field = next((i for i, f in enumerate(fields) if f in ('area_m2', 'area')), None)
    for fid, blob, *values in layer.db.execute(layer.select(fields) + f' WHERE "{layer.fid}" BETWEEN ? AND ?',
                                               (first, last)):
        data = wkb(blob) if blob else b''
        row = dict(zip(fields, values))
        region = region_of(row)
        fids.append(fid)
        hashes.append(hash64(data + repr(values).encode()))
        regions.append(region)
        size = area(data) if data else 0.0
        if area_field is not None and (values[area_field] is None or abs(values[area_field] - size) > 1):
            wrong_area += 1
        for name, category in [('', '')] + [(f, class_label(f, row[f])) for f in names]:
            total = totals[region, name, category]
            total[0] += 1
            total[1] += size
    return np.array(fids, np.int64), np.array(hashes, np.uint64), regions, dict(totals), wrong_area


def read_layer(pool, path, fields):
    layer = Layer(path)
    low, high = layer.db.execute(f'SELECT min("{layer.fid}"), max("{layer.fid}") FROM "{layer.table}"').fetchone()
    jobs = [] if low is None else [(path, fields, i, i + CHUNK - 1) for i in range(low, high + 1, CHUNK)]
    parts = pool.map(scan, jobs, chunksize=1)
    totals = collections.defaultdict(lambda: [0, 0.0])
    for part in parts:
        for k, (n, size) in part[3].items():
            totals[k][0] += n
            totals[k][1] += size
    return (np.concatenate([p[0] for p in parts] or [np.zeros(0, np.int64)]),
            np.concatenate([p[1] for p in parts] or [np.zeros(0, np.uint64)]),
            [r for p in parts for r in p[2]], totals, sum(p[4] for p in parts))


def without_counterpart(a, b):
    """Masks of the rows whose hash does not occur in the other file (the same row twice needs two counterparts)."""
    def numbered(h):
        order = np.argsort(h, kind='stable')
        s = h[order]
        start = np.r_[True, s[1:] != s[:-1]] if len(s) else np.zeros(0, bool)
        position = np.arange(len(s))
        out = np.empty_like(h)
        repeat = position - np.maximum.accumulate(np.where(start, position, 0)) if len(s) else position
        out[order] = s + repeat.astype(np.uint64) * np.uint64(0x9E3779B97F4A7C15)
        return out

    a, b = numbered(a), numbered(b)
    return ~np.isin(a, b), ~np.isin(b, a)


# --- second pass: match and measure the remaining rows of one region ---

class Row:
    def __init__(self, fid, blob, values):
        self.fid, self.values, self.data = fid, values, wkb(blob) if blob else b''
        self.geometry = ogr.CreateGeometryFromWkb(self.data) if self.data else ogr.Geometry(ogr.wkbPolygon)
        self.area = geom_area(self.geometry)
        self.box = self.geometry.GetEnvelope()
        self.key = tuple(values[f] for f in key_fields(values))
        self.normal = self.normalized()
        self.valid = None

    def normalized(self):
        """Same bytes for the same polygon, whatever its first vertex, direction and order of the parts."""
        g = self.geometry.Normalize() if self.data else None
        return bytes(g.ExportToWkb()) if g is not None else self.data

    def usable(self):
        if self.valid is None:
            self.valid = self.geometry if self.geometry.IsValid() else self.geometry.MakeValid()
        return self.valid


def vertices(data):
    g = ogr.ForceToMultiPolygon(ogr.CreateGeometryFromWkb(data))
    return [np.array(ring.GetPoints())[:, :2] for polygon in g for ring in polygon if ring.GetPointCount() > 1]


def shift(a, b):
    """Largest distance of a vertex of one outline to the other outline, in both directions [m]."""
    def distances(points, p0, d):
        """Distance of each point to the nearest segment."""
        found = []
        length = np.maximum((d ** 2).sum(1), 1e-12)
        step = max(1, 500000 // len(p0))
        for i in range(0, len(points), step):
            v = points[i:i + step, None] - p0
            t = np.clip((v * d).sum(2) / length, 0, 1)
            found.append((((v - t[..., None] * d) ** 2).sum(2)).min(1))
        return np.concatenate(found) ** 0.5

    def one_way(points, rings):
        p0, p1 = np.concatenate([r[:-1] for r in rings]), np.concatenate([r[1:] for r in rings])
        low, high = np.minimum(p0, p1), np.maximum(p0, p1)
        worst, far = 0.0, []
        # most points are close to the other outline: look only at the segments within 5 m first
        for i in range(0, len(points), 64):
            part = points[i:i + 64]
            near = ((high >= part.min(0) - 5) & (low <= part.max(0) + 5)).all(1)
            d = distances(part, p0[near], (p1 - p0)[near]) if near.any() else np.full(len(part), np.inf)
            far.append(part[d > 5])
            worst = max(worst, float(d[d <= 5].max(initial=0)))
        far = np.concatenate(far)
        return max(worst, float(distances(far, p0, p1 - p0).max())) if len(far) else worst

    rings_a, rings_b = vertices(a), vertices(b)
    if not rings_a or not rings_b:
        return 0.0
    set_a, set_b = ({tuple(p) for r in rings for p in r.tolist()} for rings in (rings_a, rings_b))
    only_a = np.array([p for r in rings_a for p in r.tolist() if tuple(p) not in set_b])  # in the order of the rings
    only_b = np.array([p for r in rings_b for p in r.tolist() if tuple(p) not in set_a])
    return max([one_way(points, rings) for points, rings in ((only_a, rings_b), (only_b, rings_a)) if len(points)]
               or [0.0])


def overlaps(rows_a, rows_b):
    """Overlap [m2] of all pairs of the same density class (or of all stands) with overlapping bounding boxes."""
    classes = {r.values.get('class') for r in rows_a}
    if len(classes) > 1:
        return [p for c in classes for p in overlaps([r for r in rows_a if r.values.get('class') == c],
                                                     [r for r in rows_b if r.values.get('class') == c])]
    rows_b = [r for r in rows_b if r.values.get('class') in classes]
    found = []
    if not rows_a or not rows_b:
        return found
    rows_b = sorted(rows_b, key=lambda r: r.box[0])
    boxes = np.array([r.box for r in rows_b])
    for a in rows_a:
        end = np.searchsorted(boxes[:, 0], a.box[1])
        near = boxes[:end]
        for i in np.nonzero((near[:, 1] > a.box[0]) & (near[:, 2] < a.box[3]) & (near[:, 3] > a.box[2]))[0]:
            size = geom_area(a.usable().Intersection(rows_b[i].usable()))
            if size > 0:
                found.append((a, rows_b[i], size))
    return found


def match(rows_a, rows_b):
    """Pairs of rows, the remaining rows with the reason, and all overlaps of changed polygons."""
    pairs = []
    for same in (lambda r: (r.normal, r.key), lambda r: (r.normal, r.values.get('class'))):
        waiting = collections.defaultdict(list)
        for b in rows_b:
            waiting[same(b)].append(b)
        used, rest = set(), []
        for a in rows_a:
            others = waiting.get(same(a))
            if others:
                # several times the same polygon: take the one with the same attributes first
                b = next((o for o in others if o.values == a.values), others[0])
                others.remove(b)
                used.add(id(b))
                pairs.append((a, b, None))
            else:
                rest.append(a)
        rows_a, rows_b = rest, [b for b in rows_b if id(b) not in used]

    pieces = overlaps(rows_a, rows_b)
    used = set()
    for a, b, size in sorted(pieces, key=lambda p: (p[0].key != p[1].key, -p[2], p[0].fid, p[1].fid)):
        if id(a) not in used and id(b) not in used and size >= 0.5 * min(a.area, b.area):
            pairs.append((a, b, size))
            used.update((id(a), id(b)))
    best = collections.defaultdict(float)
    for a, b, size in pieces:
        best[id(a)], best[id(b)] = max(best[id(a)], size), max(best[id(b)], size)
    gone = [(a, 'merged' if best[id(a)] >= 0.5 * a.area > 0 else 'gone') for a in rows_a if id(a) not in used]
    new = [(b, 'split' if best[id(b)] >= 0.5 * b.area > 0 else 'new') for b in rows_b if id(b) not in used]
    return pairs, gone, new, pieces, rows_a, rows_b


def class_changes(pieces, changed_a, changed_b):
    """
    (old class, new class): m2. Only what a class lost in one place and another one gained there, because the smoothed
    classes overlap a little within one result already. Class 12 covers 1 and 2 again and is left out.
    """
    parts = []
    for side, changed in enumerate((changed_a, changed_b)):
        others = collections.defaultdict(list)
        for p in pieces:
            others[id(p[side])].append(p[1 - side])
        parts.append([])
        for r in changed:
            if r.values['class'] != '12':
                g = r.usable()
                for other in others[id(r)]:
                    g = g.Difference(other.usable())
                size = geom_area(g)
                if size > 0:
                    parts[side].append([r.values['class'], g, g.GetEnvelope(), size])
    moves = collections.Counter()
    boxes = np.array([p[2] for p in parts[1]]).reshape(-1, 4)
    for old, g, box, size in parts[0]:
        for i in np.nonzero((boxes[:, 0] < box[1]) & (boxes[:, 1] > box[0]) & (boxes[:, 2] < box[3])
                            & (boxes[:, 3] > box[2]))[0]:
            common = geom_area(g.Intersection(parts[1][i][1]))
            if common > 0:
                moves[old, parts[1][i][0]] += common
                size -= common
                parts[1][i][3] -= common
        moves[old, 'none'] += max(size, 0)
    for now, _, _, size in parts[1]:
        moves['none', now] += max(size, 0)
    return moves


def categories(fields):
    """Density polygons: only the class. Their other attributes are compared as numbers."""
    return ['class'] if 'class' in fields else [f for f in (*CATEGORIES, *CLASSES) if f in fields]


def same_value(a, b):
    return a == b or (isinstance(a, float) and isinstance(b, float) and a != a and b != b)


def measure(job):
    region, path_a, path_b, fields, fids_a, fids_b, args = job
    rows = []
    for path, fids in ((path_a, fids_a), (path_b, fids_b)):
        layer = Layer(path)
        query = layer.select(fields) + f' WHERE "{layer.fid}" = ?'
        found = (layer.db.execute(query, (int(fid),)).fetchone() for fid in fids)
        rows.append([Row(f[0], f[1], dict(zip(fields, f[2:]))) for f in found])
    pairs, gone, new, pieces, changed_a, changed_b = match(*rows)

    count = collections.Counter()
    numbers = collections.defaultdict(list)  # field: differences new - reference
    nulls = collections.Counter()  # field: values that appeared or disappeared
    moves = collections.defaultdict(lambda: [0, 0.0])  # (field, old, new): number of polygons, m2
    records, lost_total, gained_total, largest = [], 0.0, 0.0, 0.0
    names = categories(fields)
    count['invalid in reference'] = sum(not r.geometry.IsValid() for r in rows[0])
    count['invalid in new'] = sum(not r.geometry.IsValid() for r in rows[1])

    def record(status, a, b, lost, gained, distance, text):
        parts = []
        if a and b:
            if lost + gained > args.tol_area:
                parts = [('lost', a.usable().Difference(b.usable())), ('gained', b.usable().Difference(a.usable()))]
        else:
            parts = [('lost', a.geometry)] if a else [('gained', b.geometry)]
        records.append((status, a and '/'.join(map(str, a.key)), b and '/'.join(map(str, b.key)), lost, gained, distance,
                        text, (b or a).data, [(kind, bytes(g.ExportToWkb()), geom_area(g)) for kind, g in parts
                                              if geom_area(g) > 0]))

    for a, b, size in pairs:
        lost, gained, distance = 0.0, 0.0, 0.0
        if size is not None:
            lost, gained = max(a.area - size, 0.0), max(b.area - size, 0.0)
            distance = shift(a.data, b.data)
        lost_total, gained_total, largest = lost_total + lost, gained_total + gained, max(largest, distance)
        differing = [f for f in fields if not same_value(a.values[f], b.values[f])]
        beyond, text = lost + gained > args.tol_area, []
        for f in differing:
            x, y = a.values[f], b.values[f]
            if f in IDENTIFIERS:
                continue
            text.append(f"{f}: {x} -> {y}")
            if f in CATEGORIES or isinstance(x, (str, bytes)) or isinstance(y, (str, bytes)) or x is None or y is None:
                beyond = True
                if f not in CATEGORIES:
                    nulls[f] += x is None or y is None
            else:
                numbers[f].append(y - x)
                beyond |= abs(y - x) > tolerance(f, args) + 1e-9
        for f in names:
            old, now = class_label(f, a.values[f]), class_label(f, b.values[f])
            if old != now:
                moves[f, old, now][0] += 1
                if size is None:
                    moves[f, old, now][1] += a.area
        geometry = size is not None
        count['renumbered'] += a.key != b.key
        status = ('geometry and attributes' if geometry and text else 'geometry' if geometry else
                  'attributes' if text else 'equivalent')
        count[status] += 1
        if beyond:
            count['above tolerance'] += 1
            record(status, a, b, lost, gained, distance, '; '.join(text))
    for a, status in gone:
        count[status] += 1
        lost_total += a.area
        record(status, a, None, a.area, 0.0, 0.0, '')
    for b, status in new:
        count[status] += 1
        gained_total += b.area
        record(status, None, b, 0.0, b.area, 0.0, '')

    # areas that changed their category: overlaps of the changed polygons
    if names == ['class']:
        for (old, now), size in class_changes(pieces, changed_a, changed_b).items():
            moves['class', old, now][1] += size
    else:
        covered = collections.Counter()
        for a, b, size in pieces:
            covered[id(a)] += size
            covered[id(b)] += size
            for f in names:
                old, now = class_label(f, a.values[f]), class_label(f, b.values[f])
                if old != now:
                    moves[f, old, now][1] += size
        for side, changed in ((0, changed_a), (1, changed_b)):
            for r in changed:
                rest = r.area - covered[id(r)]
                for f in names if rest > 1e-6 else ():
                    label = class_label(f, r.values[f])
                    moves[(f, label, 'none') if side == 0 else (f, 'none', label)][1] += rest
    return region, count, dict(numbers), nulls, dict(moves), (lost_total, gained_total, largest), records


# --- report ---

def label_order(label):
    """-2, 1, 12, 0-10, 10-20, >90, then text."""
    for number in (label, label.lstrip('>').split('-')[0]):
        try:
            return float(number) + (0.5 if label[0] == '>' else 0), label
        except ValueError:
            pass
    return float('inf'), label


def percent(part, total):
    if not total:
        return '-'
    p = 100 * part / total
    return '<0.0001 %' if 0 < p < 0.0001 else '>99.99 %' if 99.99 < p < 100 else f"{p:.4g} %"


def compare_layer(pool, name, path_a, path_b, args, say, regions_csv, gpkg):
    start = time.time()
    a, b = Layer(path_a), Layer(path_b)
    say(f"\n== {name}")
    structure = []
    for what, x, y in (('coordinate system', a.srs, b.srs), ('geometry type', a.type, b.type)):
        if x != y:
            structure.append(f"{what}: {x} / {y}")
    for f in a.fields + [f for f in b.fields if f not in a.types]:
        if a.types.get(f) != b.types.get(f):
            structure.append(f"field {f}: {a.types.get(f, 'missing')} / {b.types.get(f, 'missing')}")
    fields = [f for f in a.fields if f in b.types]  # the same order for both files
    for line in structure:
        say(f"structure differs: {line}")

    fids_a, hash_a, regions_a, totals_a, wrong_a = read_layer(pool, path_a, fields)
    fids_b, hash_b, regions_b, totals_b, wrong_b = read_layer(pool, path_b, fields)
    rest_a, rest_b = without_counterpart(hash_a, hash_b)
    scanned = time.time() - start
    jobs = collections.defaultdict(lambda: ([], []))
    for side, (fids, rest, regions) in enumerate(((fids_a, rest_a, regions_a), (fids_b, rest_b, regions_b))):
        for i in np.nonzero(rest)[0]:
            jobs[regions[i]][side].append(fids[i])
    jobs = sorted(((r, path_a, path_b, fields, x, y, args) for r, (x, y) in jobs.items()),
                  key=lambda j: -len(j[4]) - len(j[5]))

    count, nulls, numbers = collections.Counter(), collections.Counter(), collections.defaultdict(list)
    moves = collections.defaultdict(lambda: [0, 0.0])
    lost = gained = largest = 0.0
    per_region = {}
    for region, c, n, empty, m, (x, y, distance), records in pool.imap_unordered(measure, jobs, chunksize=1):
        count.update(c)
        per_region[region] = c, x, y, distance
        lost, gained, largest = lost + x, gained + y, max(largest, distance)
        nulls.update(empty)
        for f, d in n.items():
            numbers[f].extend(d)
        for k, (i, size) in m.items():
            moves[k][0] += i
            moves[k][1] += size
        if gpkg:
            gpkg.write(name, region, records)

    def total(totals, field, category=None, region=None):
        found = [v for (r, f, c), v in totals.items()
                 if f == field and category in (None, c) and region in (None, r)]
        return sum(v[0] for v in found), sum(v[1] for v in found)

    (n_a, size_a), (n_b, size_b) = total(totals_a, ''), total(totals_b, '')
    same = len(fids_a) - int(rest_a.sum())
    unmatched = sum(count[s] for s in ('merged', 'gone', 'split', 'new'))
    if structure or count['above tolerance'] or unmatched:
        verdict = 'DIFFERENT'
    elif count['geometry'] or count['attributes'] or count['geometry and attributes']:
        verdict = 'WITHIN TOLERANCE'
    elif count['equivalent'] or not np.array_equal(hash_a, hash_b):
        verdict = 'EQUIVALENT'
    else:
        verdict = 'IDENTICAL'
    say(f"{verdict}   ({scanned:.0f} s to read, {time.time() - start - scanned:.0f} s to measure)")
    say(f"polygons            {n_a} / {n_b}")
    say(f"area                {size_a / 1e4:.4f} / {size_b / 1e4:.4f} ha")
    say(f"identical           {same} ({percent(same, n_a)})")
    for status, text in (('equivalent', 'same polygon, other first vertex or number'), ('attributes', 'same polygon'),
                         ('geometry', 'same attributes'), ('geometry and attributes', ''),
                         ('merged', 'mostly inside a polygon that has another counterpart'), ('gone', 'no counterpart'),
                         ('split', 'mostly inside a polygon that has another counterpart'), ('new', 'no counterpart')):
        if count[status]:
            title = 'only ' + status if status in ('attributes', 'geometry') else status
            say(f"{title:<24}{count[status]} ({percent(count[status], n_b if status in ('split', 'new') else n_a)})"
                + (f"   {text}" if text else ''))
    if count['renumbered']:
        say(f"renumbered              {count['renumbered']}   (included above)")
    above = count['above tolerance'] + unmatched
    if above:
        say(f"above the tolerance     {above} ({percent(above, n_a)})")
    if lost or gained:
        say(f"area lost / gained      {lost:.1f} / {gained:.1f} m2 ({percent(lost, size_a)} / {percent(gained, size_b)})")
        say(f"largest shift           {largest:.2f} m")
    for side, wrong in (('reference', wrong_a), ('new', wrong_b)):
        if wrong:
            say(f"area attribute wrong    {wrong} in {side} (more than 1 m2 from the geometry)")
        if count[f'invalid in {side}']:
            say(f"invalid polygons        {count[f'invalid in {side}']} of the differing ones in {side}")

    if numbers or nulls:
        say(f"\n{'changed numbers':<18}{'polygons':>10}{'share':>10}{'> tol.':>9}{'mean':>10}{'95 % of |d|':>13}{'max |d|':>10}"
            f"{'NULL':>7}")
        for f in fields:
            if f in numbers or nulls[f]:
                d = np.array(numbers.get(f, [0]), float)
                n = len(numbers.get(f, []))
                say(f"{f:<18}{n:>10}{percent(n, n_a):>10}{int((abs(d) > tolerance(f, args) + 1e-9).sum()):>9}"
                    f"{d.mean():>10.2f}{np.percentile(abs(d), 95):>13.2f}{abs(d).max():>10.2f}{nulls[f] or '':>7}")
        say("mean: of the changed values, new - reference. NULL: value only in one of the results")
    for f in (*CATEGORIES, *CLASSES):
        changed = {k[1:]: v for k, v in moves.items() if k[0] == f and (v[0] or v[1] >= 0.5)}
        if not changed:
            continue
        if f != 'class' and not any('none' not in k for k in changed):
            continue  # only areas without a stand in one of the results, see area lost / gained
        labels = {c for totals in (totals_a, totals_b) for _, g, c in totals if g == f}
        say(f"\n{f:<14}{'polygons':>20}{'ha reference':>16}{'ha new':>14}{'difference':>13}")
        for c in sorted(labels, key=label_order):
            (x, old), (y, now) = total(totals_a, f, c), total(totals_b, f, c)
            say(f"{c:<14}{f'{x} / {y}':>20}{old / 1e4:>16.4f}{now / 1e4:>14.4f}{round((now - old) / 1e4, 4) + 0.0:>+13.4f}")
        rows = sorted(changed.items(), key=lambda kv: -kv[1][1])
        size = sum(v[1] for _, v in rows) / 1e4
        if f == 'class':  # the polygons are matched within their class
            say(f"  {size:.4f} ha changed. Largest changes (none: in no density class):")
        else:
            say(f"  {sum(v[0] for _, v in rows)} polygons and {size:.4f} ha changed. Largest changes (none: no stand):")
        for (old, now), (n, size) in rows[:args.top]:
            say(f"  {old + ' -> ' + now:<20}{'' if f == 'class' else f'{n} polygons':>18}{size / 1e4:>12.4f} ha")

    if regions_csv:
        for region in sorted({k[0] for k in totals_a} | {k[0] for k in totals_b}):
            c, x, y, distance = per_region.get(region, (collections.Counter(), 0.0, 0.0, 0.0))
            (n_a, size_a), (n_b, size_b) = total(totals_a, '', None, region), total(totals_b, '', None, region)
            regions_csv.writerow([name, region, n_a, n_b, round(size_a / 1e4, 4), round(size_b / 1e4, 4)]
                                 + [c[s] for s in STATUS] + [round(x, 1), round(y, 1), round(distance, 2)])
    return verdict


STATUS = ['equivalent', 'attributes', 'geometry', 'geometry and attributes', 'merged', 'gone', 'split', 'new', 'renumbered',
          'above tolerance']


class ChangesFile:
    """GeoPackage with the changed polygons and the areas lost and gained."""

    def __init__(self, path, epsg):
        if os.path.exists(path):
            os.remove(path)
        self.ds = ogr.GetDriverByName('GPKG').CreateDataSource(path)
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(epsg)
        text, real = ogr.OFTString, ogr.OFTReal
        self.changed = self.ds.CreateLayer('changed', srs, ogr.wkbMultiPolygon)
        self.areas = self.ds.CreateLayer('areas', srs, ogr.wkbMultiPolygon)
        for layer, fields in ((self.changed, (('layer', text), ('region', text), ('status', text), ('id_reference', text),
                                              ('id_new', text), ('lost_m2', real), ('gained_m2', real), ('shift_m', real),
                                              ('attributes', text))),
                              (self.areas, (('layer', text), ('region', text), ('change', text), ('id_reference', text),
                                            ('id_new', text), ('m2', real)))):
            for field in fields:
                layer.CreateField(ogr.FieldDefn(*field))

    @staticmethod
    def add(layer, data, *values):
        g = ogr.CreateGeometryFromWkb(data)
        if g.GetGeometryType() not in (ogr.wkbPolygon, ogr.wkbMultiPolygon):  # lines and points next to the polygons
            parts = ogr.Geometry(ogr.wkbMultiPolygon)
            for part in g:
                for polygon in ogr.ForceToMultiPolygon(part.Clone()) if part.GetDimension() == 2 else ():
                    parts.AddGeometry(polygon)
            g = parts
        f = ogr.Feature(layer.GetLayerDefn())
        for i, value in enumerate(values):
            if value is not None:
                f.SetField(i, value)
        f.SetGeometry(ogr.ForceToMultiPolygon(g))
        layer.CreateFeature(f)

    def write(self, name, region, records):
        self.ds.StartTransaction()
        for status, id_a, id_b, lost, gained, distance, text, data, parts in records:
            if data:
                self.add(self.changed, data, name, region, status, id_a, id_b, lost, gained, distance, text)
            for kind, part, size in parts:
                self.add(self.areas, part, name, region, kind, id_a, id_b, size)
        self.ds.CommitTransaction()


def start_worker():
    gdal.UseExceptions()
    ogr.UseExceptions()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('reference')
    parser.add_argument('new')
    parser.add_argument('--out', metavar='FOLDER', help="write summary.txt, regions.csv and changes.gpkg")
    parser.add_argument('--all', action='store_true', help="also the polygon layers in bk_process")
    parser.add_argument('--tol-area', type=float, default=1, metavar='M2', help="per polygon, lost + gained (default 1)")
    parser.add_argument('--tol-percent', type=float, default=1, metavar='P', help="DG, NH and percentages (default 1)")
    parser.add_argument('--top', type=int, default=8, metavar='N', help="category changes listed (default 8)")
    parser.add_argument('--workers', type=int, default=os.cpu_count() or 1)
    args = parser.parse_args()
    start_worker()

    names = list(FINAL)
    if args.all:
        found = {f'bk_process/{f}' for d in (args.reference, args.new) if os.path.isdir(os.path.join(d, 'bk_process'))
                 for f in os.listdir(os.path.join(d, 'bk_process')) if f.endswith('.gpkg')}
        names += sorted(found)
    lines, verdicts, gpkg, table, writer = [], {}, None, None, None

    def say(line):
        line = line.rstrip(' ')
        print(line, flush=True)
        lines.append(line)

    start = time.time()
    with multiprocessing.get_context('spawn').Pool(args.workers, start_worker) as pool:
        for name in names:
            path_a, path_b = os.path.join(args.reference, name), os.path.join(args.new, name)
            missing = [side for side, p in (('reference', path_a), ('new', path_b)) if not os.path.exists(p)]
            if len(missing) == 2:
                continue
            if missing:
                say(f"\n== {name}\nDIFFERENT   missing in {missing[0]}")
                verdicts[name] = 'DIFFERENT'
                continue
            if 'POLYGON' not in Layer(path_a).type.upper() or 'POLYGON' not in Layer(path_b).type.upper():
                say(f"\n== {name}\nskipped: no polygons, see compare_results.py")
                continue
            if args.out and gpkg is None:
                os.makedirs(args.out, exist_ok=True)
                gpkg = ChangesFile(os.path.join(args.out, 'changes.gpkg'), Layer(path_a).srs)
                table = open(os.path.join(args.out, 'regions.csv'), 'w', newline='', encoding='utf-8')
                writer = csv.writer(table)
                writer.writerow(['layer', 'region', 'polygons_reference', 'polygons_new', 'ha_reference', 'ha_new']
                                + [s.replace(' ', '_') for s in STATUS] + ['lost_m2', 'gained_m2', 'shift_m'])
            verdicts[name] = compare_layer(pool, name, path_a, path_b, args, say, writer, gpkg)
    if not verdicts:
        sys.exit("ERROR: no common layers, nothing compared")
    say(f"\n== Result ({time.time() - start:.0f} s)")
    for name, verdict in verdicts.items():
        say(f"{verdict:<18}{name}")
    if args.out:
        table.close()
        gpkg.changed = gpkg.areas = gpkg.ds = None
        with open(os.path.join(args.out, 'summary.txt'), 'w', encoding='utf-8') as f:
            f.write(f"reference: {os.path.abspath(args.reference)}\nnew:       {os.path.abspath(args.new)}\n"
                    + '\n'.join(lines) + '\n')
    sys.exit(1 if 'DIFFERENT' in verdicts.values() else 0)


if __name__ == '__main__':
    main()
