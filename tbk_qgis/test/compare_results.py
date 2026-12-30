# -*- coding: utf-8 -*-
"""Compare two result folders of «Generate BK» file by file.

    python3 tbk_qgis/test/compare_results.py <reference folder> <new folder>

GeoTIFF: grid, data type, NoData and all pixels. GeoPackage: fields, attributes and exact geometries of all features.
Features in another order are reported, but accepted (the row order of the local densities is random in every run).
Logs, temporary files, VRTs and the QGIS project are ignored. Exit code 1 if anything differs.
compare_details.py measures how much the stand maps and local densities differ.
"""

import collections
import os
import sys

from osgeo import gdal, ogr

gdal.UseExceptions()
ogr.UseExceptions()


def files(folder):
    found = (os.path.relpath(os.path.join(path, name), folder) for path, _, names in os.walk(folder) for name in names)
    return {f for f in found if f.endswith(('.tif', '.gpkg')) and 'tmp' not in f.split(os.sep)[:-1]}


def compare_raster(a, b):
    a, b = gdal.Open(a), gdal.Open(b)
    for name, value in (('size', lambda d: (d.RasterXSize, d.RasterYSize)), ('grid', lambda d: d.GetGeoTransform()),
                        ('data type', lambda d: d.GetRasterBand(1).DataType),
                        ('NoData', lambda d: repr(d.GetRasterBand(1).GetNoDataValue()))):
        if value(a) != value(b):
            return f"{name} {value(a)} / {value(b)}"
    different = 0
    for row in range(0, a.RasterYSize, 1024):
        window = (0, row, a.RasterXSize, min(1024, a.RasterYSize - row))
        different += int((a.ReadAsArray(*window) != b.ReadAsArray(*window)).sum())
    return f"{different} pixels" if different else None


def features(path):
    ds = ogr.Open(path)
    layer = ds.GetLayer(0)
    definition = layer.GetLayerDefn()
    fields = [(definition.GetFieldDefn(i).GetName(), definition.GetFieldDefn(i).GetTypeName())
              for i in range(definition.GetFieldCount())]
    rows = [(tuple(repr(f.GetField(i)) for i in range(len(fields))),
             bytes(f.GetGeometryRef().ExportToWkb()) if f.GetGeometryRef() else None) for f in layer]
    return fields, rows


def compare_vector(a, b):
    (fields_a, rows_a), (fields_b, rows_b) = features(a), features(b)
    if fields_a != fields_b:
        return f"fields {fields_a} / {fields_b}"
    if rows_a == rows_b:
        return None
    only_a = collections.Counter(rows_a) - collections.Counter(rows_b)
    if len(rows_a) == len(rows_b) and not only_a:
        return "order"
    return f"{len(rows_a)} / {len(rows_b)} features, {sum(only_a.values())} without counterpart"


if __name__ == '__main__':
    reference, new = sys.argv[1:3]
    files_a, files_b = files(reference), files(new)
    failed = 0
    for f in sorted(files_a - files_b):
        print(f"only in reference: {f}")
    for f in sorted(files_b - files_a):
        print(f"only in new:       {f}")
    for f in sorted(files_a & files_b):
        compare = compare_raster if f.endswith('.tif') else compare_vector
        difference = compare(os.path.join(reference, f), os.path.join(new, f))
        if difference == "order":
            print(f"other row order:   {f}")
        elif difference:
            failed += 1
            print(f"DIFFERENT:         {f}: {difference}")
    if not files_a & files_b:
        sys.exit("ERROR: no common files, nothing compared")
    print(f"{len(files_a & files_b)} files compared, {failed} different")
    sys.exit(1 if failed else 0)
