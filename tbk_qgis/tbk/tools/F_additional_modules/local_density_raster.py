# *************************************************************************** #
# Raster and geometry helpers of «TBk postprocess local density».
# They give the same results as the GRASS / QGIS / GDAL algorithms used before (r.neighbors,
# reclassifybytable), but work in memory.
# *************************************************************************** #
import math

import numpy as np
from osgeo import gdal
from qgis.core import QgsProcessingException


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


def write_class_mask(class_raster, bit, path):
    """
    GeoTIFF with 1 for the pixels of a class (bit of the result of density_class_raster()), else NoData.
    """
    bits = class_raster.GetRasterBand(1).ReadAsArray()
    out = gdal.GetDriverByName('GTiff').Create(path, class_raster.RasterXSize, class_raster.RasterYSize, 1,
                                               gdal.GDT_Byte, ['TILED=YES', 'COMPRESS=DEFLATE', 'BIGTIFF=IF_SAFER'])
    out.SetGeoTransform(class_raster.GetGeoTransform())
    out.SetProjection(class_raster.GetProjection())
    out.GetRasterBand(1).SetNoDataValue(0)
    out.GetRasterBand(1).WriteArray(((bits >> bits.dtype.type(bit)) & 1).astype(np.uint8))
