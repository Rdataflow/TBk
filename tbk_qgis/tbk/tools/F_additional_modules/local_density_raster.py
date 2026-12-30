# *************************************************************************** #
# Raster and geometry helpers of «TBk postprocess local density».
# They give the same results as the GRASS / QGIS / GDAL algorithms used before (r.neighbors, reclassifybytable,
# polygonize, zonalstatisticsfb), but work in memory and block by block.
# *************************************************************************** #
import math
import os
from collections import namedtuple
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from osgeo import gdal, gdal_array, ogr
from qgis.PyQt.QtCore import QMetaType
from qgis.analysis import QgsZonalStatistics
from qgis.core import (NULL, Qgis, QgsFeature, QgsFeatureRequest, QgsField, QgsFields, QgsGeometry, QgsLineString,
                       QgsMemoryProviderUtils, QgsMultiPolygon, QgsPolygon, QgsProcessingException, QgsRasterLayer,
                       QgsRectangle, QgsWkbTypes)

from tbk_qgis.tbk.general.polygon_pixels import NumberedPolygons, PointInPolygon, pixel_centers_on_boundaries



# rows of a block that are computed at once: arrays of 1024 columns and some bytes per pixel then fit into the L2 cache
STRIP_ROWS = 64

# classified raster of density_class_raster(): numpy array (one bit per density class) and its GDAL geotransform
ClassRaster = namedtuple('ClassRaster', ['array', 'geotransform'])


def density_class_raster(dg_path, den_classes, feedback=None, block=1024):
    """
    Mean degree of cover in a circular moving window (as GRASS r.neighbors -c: cells with a distance of up to half the
    window size, NoData ignored, NoData stays NoData), classified: bit i of the returned ClassRaster is set where
    the mean lies in den_classes[i] (min < mean <= max, with a tolerance of 0.0001). A numpy array and not a GDAL
    raster, so polygonize_density_classes() can use it without a copy.

    The degree of cover is 0 or 1, so the window is described by two whole numbers (sum and number of valid cells). They
    are added up in one integer from sums along the rows, which is looked up in a table with the classes.
    """
    ds = gdal.Open(dg_path)
    band = ds.GetRasterBand(1)
    nodata = band.GetNoDataValue()
    xsize, ysize = ds.RasterXSize, ds.RasterYSize
    dtype = np.uint8 if len(den_classes) <= 8 else np.uint32
    out = np.zeros((ysize, xsize), dtype=dtype)

    windows = []
    for size in sorted({cl["size"] for cl in den_classes}):
        half = size // 2
        base = size * size + 1  # window total = sum + base * number of valid cells
        numbers, sums = np.meshgrid(np.arange(base), np.arange(base), indexing='ij')
        with np.errstate(divide='ignore', invalid='ignore'):
            mean = np.where(numbers > 0, sums / numbers, np.nan)
        table = np.zeros((base, base), dtype=dtype)
        for i, cl in enumerate(den_classes):
            if cl["size"] == size:
                table |= ((mean > cl["min"] - 0.0001) & (mean <= cl["max"] + 0.0001)).astype(dtype) << dtype(i)
        # half width of the circle per row of the window
        widths = [math.isqrt(half * half - dy * dy) for dy in range(-half, half + 1)]
        windows.append((half, base, widths, table.ravel()))
    margin = max(half for half, *_ in windows)

    # Tile by tile (with a margin), tiles without any valid pixel are skipped: often more than half of the extent of a
    # region has no forest
    for row in range(0, ysize, block):
        if feedback is not None and feedback.isCanceled():
            return None
        rows = min(block, ysize - row)
        for col in range(0, xsize, block):
            cols = min(block, xsize - col)
            x0, x1 = max(0, col - margin), min(xsize, col + cols + margin)
            y0, y1 = max(0, row - margin), min(ysize, row + rows + margin)
            data = band.ReadAsArray(x0, y0, x1 - x0, y1 - y0)
            valid = data != nodata if nodata is not None else np.ones(data.shape, dtype=bool)
            inside = valid[row - y0:row - y0 + rows, col - x0:col - x0 + cols]
            if not inside.any():
                continue
            if (data[valid] > 1).any():
                raise QgsProcessingException(f"{dg_path}: only 0, 1 and NoData are expected in a degree of cover raster")
            classes = out[row:row + rows, col:col + cols]  # computed in place
            # empty cells where the margin lies outside of the raster
            around = ((margin - (row - y0), margin - (y1 - row - rows)), (margin - (col - x0), margin - (x1 - col - cols)))
            for half, base, widths, table in windows:
                # cumulative sums along the rows (width margin + 1 before the first column of the tile)
                cells = np.pad(np.where(valid, data + np.int32(base), 0).astype(np.int32, copy=False),
                               (around[0], (around[1][0] + 1, around[1][1])))
                np.cumsum(cells, axis=1, out=cells)
                # in strips that fit into the cache of a processor core: total is read and written once per row of the
                # window, and the memory bus is shared by all worker processes
                for top in range(0, rows, STRIP_ROWS):
                    height = min(STRIP_ROWS, rows - top)
                    total = np.zeros((height, cols), dtype=np.int32)
                    for i, w in enumerate(widths):
                        line = cells[margin - half + i + top:margin - half + i + top + height]
                        total += line[:, margin + 1 + w:margin + 1 + w + cols]
                        total -= line[:, margin - w:margin - w + cols]
                    classes[top:top + height] |= table[total]
            classes[~inside] = 0
        if feedback is not None:
            feedback.setProgress(20 * (row + rows) / ysize)
    return ClassRaster(out, ds.GetGeoTransform())


def connected_windows(values, tile=32):
    """
    Windows (row, column, array) of the raster values which together hold all its pixels > 0, without cutting a group of
    connected pixels: gdal.Polygonize() needs the same time for an empty pixel as for any other, and 70 to 90 % of
    the extent of a region are empty. Tiles with pixels are grouped with their neighbours, one window per group.
    """
    ysize, xsize = values.shape
    starts = np.arange(0, xsize, tile)
    used = np.array([np.logical_or.reduceat(values[row:row + tile].any(axis=0), starts)
                     for row in range(0, ysize, tile)])
    groups = np.zeros(used.shape, dtype=np.int32)
    windows = []
    for first in zip(*(i.tolist() for i in np.nonzero(used))):
        if groups[first]:
            continue
        groups[first] = number = len(windows) + 1
        members, i = [first], 0
        while i < len(members):
            r, c = members[i]
            i += 1
            for neighbour in ((r + dr, c + dc) for dr in (-1, 0, 1) for dc in (-1, 0, 1)):
                if 0 <= neighbour[0] < used.shape[0] and 0 <= neighbour[1] < used.shape[1] \
                        and used[neighbour] and not groups[neighbour]:
                    groups[neighbour] = number
                    members.append(neighbour)
        rows, cols = zip(*members)
        windows.append((min(rows), max(rows) + 1, min(cols), max(cols) + 1))
    if sum((r1 - r0) * (c1 - c0) for r0, r1, c0, c1 in windows) > 0.8 * used.size:  # little to gain
        yield 0, 0, values
        return
    for number, (r0, r1, c0, c1) in enumerate(windows, 1):
        part = values[r0 * tile:r1 * tile, c0 * tile:c1 * tile]
        others = (groups[r0:r1, c0:c1] != number) & used[r0:r1, c0:c1]
        part = part.copy()
        for r, c in zip(*(i.tolist() for i in np.nonzero(others))):  # tiles of other groups
            part[r * tile:(r + 1) * tile, c * tile:(c + 1) * tile] = 0
        yield r0 * tile, c0 * tile, part


def polygonize_density_classes(class_raster, den_classes, min_area, crs, feedback=None, log=None):
    """
    Polygons of all density classes of class_raster (ClassRaster of density_class_raster()) in one memory layer
    (fields fid and class). Polygons that can not reach min_area even without any hole are left out right away
    (typically most of them: single pixels and small groups).
    """
    fields = QgsFields()
    fields.append(QgsField("fid", QMetaType.Type.LongLong))
    fields.append(QgsField("class", QMetaType.Type.QString))
    result = QgsMemoryProviderUtils.createMemoryLayer("density_classes", fields, QgsWkbTypes.Polygon, crs)
    bits = class_raster.array
    mem_driver = ogr.GetDriverByName('MEM') or ogr.GetDriverByName('Memory')  # name before GDAL 3.11

    # classes without any common pixel are polygonized together (neighbouring classes share the pixels exactly on
    # their limit, classes with different windows usually overlap)
    if bits.dtype == np.uint8:  # counted block by block: np.bincount() would copy the raster to int64 first
        counts = np.zeros(256, dtype=np.int64)
        for row in range(0, bits.shape[0], 256):
            counts += np.bincount(bits[row:row + 256].ravel(), minlength=256)
        combinations = np.flatnonzero(counts)
    else:
        combinations = np.unique(bits)
    combinations = [int(c) for c in combinations]
    passes = []
    for i in range(len(den_classes)):
        for members in passes:
            if not any(c >> i & 1 and any(c >> k & 1 for k in members) for c in combinations):
                members.append(i)
                break
        else:
            passes.append([i])

    found = {i: [] for i in range(len(den_classes))}
    for members in passes:
        if feedback is not None and feedback.isCanceled():
            break
        if log is not None:
            log(f"polygonize density class(es) {', '.join(den_classes[i]['class'] for i in members)} ...")
        values = np.zeros(bits.shape, dtype=np.uint8)
        for row in range(0, bits.shape[0], 256):  # in blocks: no temporary arrays of the size of the raster
            part = bits[row:row + 256]
            for value, i in enumerate(members, 1):
                values[row:row + 256][(part >> bits.dtype.type(i)) & 1 == 1] = value
        if not values.any():
            continue
        polygons_ds = mem_driver.CreateDataSource('')
        polygons = polygons_ds.CreateLayer('polygons', None, ogr.wkbPolygon)
        polygons.CreateField(ogr.FieldDefn('value', ogr.OFTInteger))
        gt = class_raster.geotransform
        for row, col, part in connected_windows(values):
            part_ds = gdal_array.OpenArray(part)  # reads the array in place, no copy
            part_ds.SetGeoTransform((gt[0] + col * gt[1], gt[1], 0, gt[3] + row * gt[5], 0, gt[5]))
            gdal.Polygonize(part_ds.GetRasterBand(1), part_ds.GetRasterBand(1), polygons, 0)
            part_ds = part = None
        values = None
        for f in polygons:
            geom = f.GetGeometryRef()
            # (1 % tolerance: the area filter afterwards may measure on the ellipsoid)
            if geom.GetGeometryRef(0).GetArea() > min_area * 0.99:
                qgs_geom = QgsGeometry()
                qgs_geom.fromWkb(bytes(geom.ExportToWkb()))
                found[members[f.GetField(0) - 1]].append(qgs_geom)
        polygons = polygons_ds = None

    features = []
    for i, cl in enumerate(den_classes):
        for geom in found[i]:
            feature = QgsFeature(fields)
            feature.setAttributes([len(features) + 1, cl["class"]])
            feature.setGeometry(geom)
            features.append(feature)
    result.dataProvider().addFeatures(features)
    return result


def transform_geometries(layer, function, feedback=None):
    """
    Memory layer (multi polygons) with function applied to each geometry of layer, features without a resulting
    geometry are left out. Uses several threads: QGIS releases the Python interpreter during GEOS operations. Worker
    processes get their number of threads in TBK_THREADS, so that all workers together do not run more threads than
    the processor has.
    """
    threads = int(os.environ.get('TBK_THREADS') or min(4, os.cpu_count() or 1))
    result = QgsMemoryProviderUtils.createMemoryLayer("transformed", layer.fields(),
                                                      QgsWkbTypes.multiType(layer.wkbType()), layer.crs())
    features = [f for f in layer.getFeatures() if f.hasGeometry()]
    out_features = []
    with ThreadPoolExecutor(max(1, threads)) as executor:
        for start in range(0, len(features), 500):
            if feedback is not None and feedback.isCanceled():
                break
            part = features[start:start + 500]
            for f, geom in zip(part, executor.map(function, [f.geometry() for f in part])):
                if geom is None or geom.isNull() or geom.isEmpty():
                    continue
                geom.convertToMultiType()
                f.setGeometry(geom)
                out_features.append(f)
    result.dataProvider().addFeatures(out_features)
    return result


def clip_large_polygons(layer, rect, margin=200, min_vertices=2000):
    """
    Cut the large polygons of layer (memory layer) to rect plus margin [m], before they are intersected with the stands in
    rect: every intersection goes through all vertices of a density polygon, which can have over 100 000 of them
    and extend over many km. The margin keeps all segments near the stands unchanged.
    """
    rect = rect.buffered(margin)
    box = QgsGeometry.fromRect(rect)
    changes = {}
    for f in layer.getFeatures(QgsFeatureRequest().setNoAttributes()):
        geom = f.geometry()
        if geom.constGet().nCoordinates() > min_vertices and not rect.contains(geom.boundingBox()):
            clipped = geom.intersection(box)
            if QgsWkbTypes.flatType(clipped.wkbType()) == QgsWkbTypes.GeometryCollection:
                clipped.convertGeometryCollectionToSubclass(QgsWkbTypes.PolygonGeometry)
            if not clipped.isEmpty() and clipped.type() == QgsWkbTypes.PolygonGeometry:
                clipped.convertToMultiType()
                changes[f.id()] = clipped
    if changes and not layer.dataProvider().changeGeometryValues(changes):
        raise QgsProcessingException("Could not cut the density polygons")


def make_valid(geom):
    """
    As native:fixgeometries with METHOD 1 (structure) for polygons.
    """
    valid = geom.makeValid(Qgis.MakeValidMethod.Structure, False)
    if not valid.isNull() and QgsWkbTypes.flatType(valid.wkbType()) == QgsWkbTypes.GeometryCollection:
        polygons = [g for g in valid.asGeometryCollection() if g.type() == QgsWkbTypes.PolygonGeometry]
        valid = QgsGeometry.collectGeometry(polygons) if polygons else QgsGeometry()
    return valid


def drop_hidden_corners(geom, distance, segments):
    """
    Polygon without the raster steps that hardly affect a minus buffer by distance: corners pointing out of the
    polygon between two corners pointing into it. The minus buffer is determined by the latter; if they are at most
    max_chord apart, its boundary moves by no more than the arcs of the buffer (segments per quarter circle) deviate
    from a circle anyway.
    """
    max_chord = 2 * distance * math.sin(math.pi / 4 / segments)

    def thin(ring, is_shell):
        p = np.frombuffer(bytes(ring.asWkb()), dtype='<f8', offset=9).reshape(-1, 2)[:-1]
        if len(p) >= 8:
            before, after = np.roll(p, 1, 0), np.roll(p, -1, 0)
            d, e, q = p - before, after - p, p - p[0]
            area = np.sum(q[:, 0] * np.roll(q[:, 1], -1) - np.roll(q[:, 0], -1) * q[:, 1])
            outward = (d[:, 0] * e[:, 1] - d[:, 1] * e[:, 0]) * np.sign(area) * (1 if is_shell else -1) > 0
            p = p[~(outward & ~np.roll(outward, 1) & ~np.roll(outward, -1)
                    & (np.hypot(*(after - before).T) <= max_chord))]
        p = np.vstack([p, p[:1]])
        return QgsLineString(p[:, 0].tolist(), p[:, 1].tolist())

    result = QgsMultiPolygon()
    for part in geom.constParts():
        polygon = QgsPolygon()
        polygon.setExteriorRing(thin(part.exteriorRing(), True))
        for i in range(part.numInteriorRings()):
            polygon.addInteriorRing(thin(part.interiorRing(i), False))
        result.addGeometry(polygon)
    return QgsGeometry(result)


def smooth_by_buffering(geom, distance, fast=False):
    """
    Minus buffer by distance, then plus buffer by distance + 1.5 m: removes thin parts.
    fast: leave out hidden corners before the minus buffer, 3 instead of 5 segments per quarter circle in the minus
    buffer and very large polygons in tiles, the results differ slightly
    """
    minus_segments = 5
    if fast:
        # most of the time goes into the minus buffer of the raster steps. With 3 segments more corners can be left out,
        # and the two deviations partly cancel out: without these corners the polygon gets smaller, with coarser arcs
        # the minus buffer takes away less
        minus_segments = 3
        geom = drop_hidden_corners(geom, distance, minus_segments)
        if geom.constGet().nCoordinates() > 60000:
            return _smooth_in_tiles(geom, distance, distance + 1.5, minus_segments)
    shrunk = geom.buffer(-distance, minus_segments)
    if shrunk.isNull() or shrunk.isEmpty():
        return None
    shrunk.convertToMultiType()
    return shrunk.buffer(distance + 1.5, 5)


def _smooth_in_tiles(geom, minus, plus, minus_segments, tile=600):
    """
    Minus buffer, then plus buffer, tile by tile: the time GEOS needs for a buffer grows faster than the number of
    vertices. Every tile is computed with everything within the reach of both buffers around it.
    """
    reach = minus + plus + 1
    box = geom.boundingBox().buffered(plus)
    nx, ny = max(1, round(box.width() / tile)), max(1, round(box.height() / tile))
    # shared edges: neighbouring tiles must have exactly the same coordinate, else the union leaves hairline gaps
    xs = [box.xMinimum() + i * box.width() / nx for i in range(nx + 1)]
    ys = [box.yMinimum() + j * box.height() / ny for j in range(ny + 1)]
    smoothed = []
    for x, x_end in zip(xs, xs[1:]):
        column = geom.intersection(QgsGeometry.fromRect(
            QgsRectangle(x - reach, box.yMinimum() - 1, x_end + reach, box.yMaximum() + 1)))
        if column.isEmpty():
            continue
        for y, y_end in zip(ys, ys[1:]):
            rect = QgsRectangle(x, y, x_end, y_end)
            part = column.intersection(QgsGeometry.fromRect(rect.buffered(reach)))
            shrunk = part.buffer(-minus, minus_segments) if not part.isEmpty() else part
            if not shrunk.isEmpty():
                part = shrunk.buffer(plus, 5).intersection(QgsGeometry.fromRect(rect))
                if not part.isEmpty():
                    smoothed.append(part)
    return QgsGeometry.unaryUnion(smoothed) if smoothed else None


def zonal_means(layer, group_field, rasters, feedback=None, block=1024):
    """
    Mean of each raster per polygon, as in the QGIS zonal statistics (pixels with the center strictly inside).
    rasters: {name: path}, layer: polygons, which should hardly overlap within a value of group_field.
    Returns {name: list in the order of the features (None without any valid pixel)}, or None if canceled.
    """
    paths, rasters = rasters, {name: gdal.Open(path) for name, path in rasters.items()}
    features = [(f.id(), f[group_field], f.geometry()) for f in layer.getFeatures()]
    fids = [fid for fid, _, _ in features]
    geometries = PointInPolygon(layer, fids)
    mem_driver = ogr.GetDriverByName('MEM') or ogr.GetDriverByName('Memory')
    groups = {}
    for nr, (_, group, geom) in enumerate(features, 1):
        groups.setdefault(group, []).append((nr, geom))

    # rasters on the same grid are evaluated together
    grids = {}
    for name, ds in rasters.items():
        grids.setdefault((ds.GetGeoTransform(), ds.RasterXSize, ds.RasterYSize), {})[name] = ds
    sums = {name: np.zeros(len(features) + 1) for name in rasters}
    counts = {name: np.zeros(len(features) + 1, dtype=np.int64) for name in rasters}

    # polygons with their number, one layer per group
    prepared = []
    for members in groups.values():
        mem = mem_driver.CreateDataSource('')
        numbered = mem.CreateLayer('polygons', None, ogr.wkbUnknown)
        numbered.CreateField(ogr.FieldDefn('nr', ogr.OFTInteger))
        for nr, geom in members:
            out = ogr.Feature(numbered.GetLayerDefn())
            out.SetGeometry(ogr.CreateGeometryFromWkb(geom.asWkb().data()))
            out.SetField('nr', nr)
            numbered.CreateFeature(out)
        prepared.append((mem, numbered, NumberedPolygons(numbered)))

    for (gt, xsize, ysize), datasets in grids.items():
        edges = []
        for _, numbered, _ in prepared:
            by_block = {}
            for nr, r, c in zip(*(i.tolist() for i in pixel_centers_on_boundaries(numbered, gt, xsize, ysize))):
                by_block.setdefault((r // block, c // block), set()).add((nr, r % block, c % block))
            edges.append(by_block)
        for row in range(0, ysize, block):
            for col in range(0, xsize, block):
                if feedback is not None and feedback.isCanceled():
                    return None
                rows, cols = min(block, ysize - row), min(block, xsize - col)
                x0, y0 = gt[0] + col * gt[1], gt[3] + row * gt[5]
                data = {}
                for (_, _, polygons), by_block in zip(prepared, edges):
                    index = polygons.index
                    rasterized = polygons.rasterize((x0, gt[1], 0, y0, 0, gt[5]), cols, rows)
                    if rasterized is None:
                        continue
                    nr, n_polygons = rasterized

                    # pixels on boundaries and in overlaps: (nr, row, col, change of the number of pixels)
                    pairs = by_block.get((row // block, col // block), set())
                    if n_polygons.max() > 1:
                        for r, c in zip(*(i.tolist() for i in np.nonzero(n_polygons > 1))):
                            x, y = x0 + (c + 0.5) * gt[1], y0 + (r + 0.5) * gt[5]
                            pairs.update((i, r, c) for i in index.intersects(QgsRectangle(x, y, x, y)))
                            pairs.add((int(nr[r, c]), r, c))
                    corrections = []
                    for i, r, c in pairs:
                        change = int(geometries.contains(i, x0 + (c + 0.5) * gt[1], y0 + (r + 0.5) * gt[5])) - \
                                 int(nr[r, c] == i)
                        if change:
                            corrections.append((i, r, c, change))

                    if not corrections and not nr.any():
                        continue
                    for name, ds in datasets.items():
                        band = ds.GetRasterBand(1)
                        nodata = band.GetNoDataValue()
                        if name not in data:
                            data[name] = band.ReadAsArray(col, row, cols, rows)
                    for top in range(0, rows, STRIP_ROWS):  # in strips that fit into the cache of a processor core
                        strip = nr[top:top + STRIP_ROWS].ravel()
                        inside = np.flatnonzero(strip)
                        if inside.size == 0:
                            continue
                        nr_inside = strip[inside]
                        for name, ds in datasets.items():
                            nodata = ds.GetRasterBand(1).GetNoDataValue()
                            values, numbers = data[name][top:top + STRIP_ROWS].ravel()[inside], nr_inside
                            if nodata is not None:
                                valid = values != nodata
                                if not valid.all():
                                    values, numbers = values[valid], numbers[valid]
                            if numbers.size:  # only the range of numbers in this strip, not all polygons
                                first = int(numbers.min())
                                n = np.bincount(numbers - first)
                                sums[name][first:first + len(n)] += np.bincount(numbers - first, weights=values)
                                counts[name][first:first + len(n)] += n
                    for name, ds in datasets.items() if corrections else ():
                        nodata = ds.GetRasterBand(1).GetNoDataValue()
                        for i, r, c, change in corrections:
                            if nodata is None or data[name][r, c] != nodata:
                                sums[name][i] += change * float(data[name][r, c])
                                counts[name][i] += change
    prepared.clear()

    means = {}
    for name in rasters:
        count = counts[name][1:]
        means[name] = (sums[name][1:] / np.maximum(count, 1)).tolist()
        # with less than 2 valid pixels, QGIS weights the pixels by the exact overlap: leave these to QGIS
        few = np.flatnonzero(count < 2).tolist()
        if few:
            fields = QgsFields()
            fields.append(QgsField("n", QMetaType.Type.Int))
            subset = QgsMemoryProviderUtils.createMemoryLayer("few_pixels", fields, layer.wkbType(), layer.crs())
            subset_features = []
            for n in few:
                feature = QgsFeature(fields)
                feature.setAttributes([n])
                feature.setGeometry(features[n][2])
                subset_features.append(feature)
            subset.dataProvider().addFeatures(subset_features)
            raster = QgsRasterLayer(paths[name], name)
            if not raster.isValid():
                raise QgsProcessingException(f"{paths[name]} could not be opened")
            QgsZonalStatistics(subset, raster, "z_", 1, QgsZonalStatistics.Mean).calculateStatistics(None)
            for f in subset.getFeatures():
                means[name][f["n"]] = None if f["z_mean"] in (None, NULL) else float(f["z_mean"])
    return means


def class_metrics(layer, with_nh):
    """
    Metrics of the density classes within the stands from the local density polygons:
    {fid_stand: {class: {area, area_pct, dg, nh}}}
      area:     total area of the class within the stand [m^2]
      area_pct: ratio of this area to the area of the stand [0, 1]
      dg:       mean DG of the main layer (= DG_OS + DG_UEB), weighted by area [0, 100] (%)
      nh:       mean NH, weighted by area [0, 100] (%); polygons without NH do not add to the sum
    """
    def rounded(value):  # half away from zero for values >= 0, as round() in QGIS expressions
        whole = math.floor(value)
        return whole + 1 if value - whole >= 0.5 else whole

    totals = {}
    for f in layer.getFeatures(QgsFeatureRequest().setFlags(QgsFeatureRequest.NoGeometry)):
        t = totals.setdefault((f["fid_stand"], f["class"]), [0, 0, 0, 0.0, 0.0])
        area = f["area"]
        t[0] += area
        t[1] += f["area_stand"]
        t[2] += 1
        if f["DG"] not in (None, NULL):
            t[3] += f["DG"] * area
        if with_nh and f["NH"] not in (None, NULL):
            t[4] += f["NH"] * area

    result = {}
    for (fid_stand, cl), (area, area_stand, n, dg, nh) in totals.items():
        values = {"area": area, "area_pct": rounded(area / (area_stand / n) * 100) / 100,
                  "dg": rounded(dg / area * 100) if area else NULL}
        if with_nh:
            values["nh"] = rounded(nh / area) if area else NULL
        result.setdefault(fid_stand, {})[cl] = values
    return result
