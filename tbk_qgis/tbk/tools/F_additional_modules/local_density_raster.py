# *************************************************************************** #
# Raster and geometry helpers of «TBk postprocess local density».
# They give the same results as the GRASS / QGIS / GDAL algorithms used before (r.neighbors,
# reclassifybytable, polygonize), but work in memory.
# *************************************************************************** #
import math

import numpy as np
from osgeo import gdal, ogr
from PyQt5.QtCore import QMetaType
from qgis.core import (QgsFeature, QgsField, QgsFields, QgsGeometry, QgsMemoryProviderUtils, QgsProcessingException,
                       QgsWkbTypes)


def density_class_raster(dg_path, den_classes, feedback=None, block_rows=1024):
    """
    Mean degree of cover in a circular moving window (as GRASS r.neighbors -c: cells with a distance of up to half the
    window size, NoData ignored, NoData stays NoData), classified: bit i of the returned in-memory raster is set where
    the mean lies in den_classes[i] (min < mean <= max, with a tolerance of 0.0001).

    The degree of cover is 0 or 1, so the window is described by two whole numbers (sum and number of valid cells). They
    are added up in one integer from sums along the rows, which is looked up in a table with the classes.
    """
    ds = gdal.Open(dg_path)
    band = ds.GetRasterBand(1)
    nodata = band.GetNoDataValue()
    xsize, ysize = ds.RasterXSize, ds.RasterYSize
    dtype, gdal_type = (np.uint8, gdal.GDT_Byte) if len(den_classes) <= 8 else (np.uint32, gdal.GDT_UInt32)
    out = gdal.GetDriverByName('MEM').Create('', xsize, ysize, 1, gdal_type)
    out.SetGeoTransform(ds.GetGeoTransform())
    out.SetProjection(ds.GetProjection())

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

    for row in range(0, ysize, block_rows):
        if feedback is not None and feedback.isCanceled():
            return None
        rows = min(block_rows, ysize - row)
        first, last = max(0, row - margin), min(ysize, row + rows + margin)
        data = band.ReadAsArray(0, first, xsize, last - first)
        valid = data != nodata if nodata is not None else np.ones(data.shape, dtype=bool)
        if (data[valid] > 1).any():
            raise QgsProcessingException(f"{dg_path}: only 0, 1 and NoData are expected in a degree of cover raster")
        classes = np.zeros((rows, xsize), dtype=dtype)
        for half, base, widths, table in windows:
            # cumulative sums along the rows, with a margin of empty cells (also above and below the raster)
            top, bottom = row - half - first, row + rows + half - first
            cells = np.where(valid, data + np.int32(base), 0)[max(top, 0):bottom].astype(np.int32, copy=False)
            cells = np.pad(cells, ((max(-top, 0), rows + 2 * half - max(-top, 0) - cells.shape[0]), (half + 1, half)))
            np.cumsum(cells, axis=1, out=cells)
            total = np.zeros((rows, xsize), dtype=np.int32)
            for i, w in enumerate(widths):
                line = cells[i:i + rows]
                total += line[:, half + 1 + w:half + 1 + w + xsize]
                total -= line[:, half - w:half - w + xsize]
            classes |= table[total]
        classes[~valid[row - first:row - first + rows]] = 0
        out.GetRasterBand(1).WriteArray(classes, 0, row)
        if feedback is not None:
            feedback.setProgress(20 * (row + rows) / ysize)
    return out


def polygonize_density_classes(class_raster, den_classes, min_area, crs, feedback=None, log=None):
    """
    Polygons of all density classes in one memory layer (fields fid and class). Polygons that can not reach min_area
    even without any hole are left out right away (typically most of them: single pixels and small groups).
    """
    fields = QgsFields()
    fields.append(QgsField("fid", QMetaType.LongLong))
    fields.append(QgsField("class", QMetaType.QString))
    result = QgsMemoryProviderUtils.createMemoryLayer("density_classes", fields, QgsWkbTypes.Polygon, crs)
    bits = class_raster.GetRasterBand(1).ReadAsArray()
    mem_driver = ogr.GetDriverByName('MEM') or ogr.GetDriverByName('Memory')  # name before GDAL 3.11

    # classes without any common pixel are polygonized together (neighbouring classes share the pixels exactly on
    # their limit, classes with different windows usually overlap)
    combinations = np.flatnonzero(np.bincount(bits.ravel())) if bits.dtype == np.uint8 else np.unique(bits)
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
        for value, i in enumerate(members, 1):
            values[(bits >> bits.dtype.type(i)) & 1 == 1] = value
        if not values.any():
            continue
        values_ds = gdal.GetDriverByName('MEM').Create('', class_raster.RasterXSize, class_raster.RasterYSize, 1,
                                                       gdal.GDT_Byte)
        values_ds.SetGeoTransform(class_raster.GetGeoTransform())
        values_ds.GetRasterBand(1).WriteArray(values)
        del values
        polygons_ds = mem_driver.CreateDataSource('')
        polygons = polygons_ds.CreateLayer('polygons', None, ogr.wkbPolygon)
        polygons.CreateField(ogr.FieldDefn('value', ogr.OFTInteger))
        gdal.Polygonize(values_ds.GetRasterBand(1), values_ds.GetRasterBand(1), polygons, 0)
        values_ds = None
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
