# *************************************************************************** #
# Which pixels belong to a polygon? gdal_rasterize and the QGIS zonal statistics agree except for pixel centers exactly
# on a boundary: gdal_rasterize assigns them to one of the polygons, the QGIS zonal statistics to none. These helpers
# find and test such pixels, so that fast counting on rasterized polygons gives the same result as QGIS.
# *************************************************************************** #
import numpy as np
from osgeo import gdal, ogr
from qgis.core import QgsFeatureRequest, QgsGeometry, QgsPoint, QgsRectangle, QgsSpatialIndex


def pixel_centers_on_boundaries(layer, gt, xsize, ysize, tolerance=1e-6):
    """
    Pixel centers that lie on the boundary of a polygon of layer (field nr).
    Returns the arrays nr, row, col (a pixel can occur several times).
    """
    def rings(geom):
        if geom.GetGeometryCount() == 0:
            points = geom.GetPoints()
            if points:
                yield np.array(points, dtype=float)[:, :2]
        for i in range(geom.GetGeometryCount()):
            yield from rings(geom.GetGeometryRef(i))

    starts, ends, numbers = [], [], []
    layer.SetSpatialFilter(None)
    for f in layer:
        for xy in rings(f.GetGeometryRef()):
            starts.append(xy[:-1])
            ends.append(xy[1:])
            numbers.append(np.full(len(xy) - 1, f.GetField(0), dtype=np.int64))
    layer.ResetReading()
    if not starts:
        return (np.zeros(0, dtype=np.int64),) * 3
    # pixel coordinates in which the pixel centers are integers
    origin, size = np.array([gt[0], gt[3]]), np.array([gt[1], gt[5]])
    p0 = (np.concatenate(starts) - origin) / size - 0.5
    p1 = (np.concatenate(ends) - origin) / size - 0.5
    numbers = np.concatenate(numbers)

    found = []
    steep = np.abs(p1[:, 1] - p0[:, 1]) >= np.abs(p1[:, 0] - p0[:, 0])
    for main, selected in ((1, steep), (0, ~steep)):  # go along the rows for steep segments, else along the columns
        a, b, nr = p0[selected], p1[selected], numbers[selected]
        first = np.ceil(np.minimum(a[:, main], b[:, main]) - tolerance).astype(np.int64)
        last = np.floor(np.maximum(a[:, main], b[:, main]) + tolerance).astype(np.int64)
        n = np.maximum(last - first + 1, 0)
        segment = np.repeat(np.arange(len(n)), n)
        along = first[segment] + np.arange(len(segment)) - np.repeat(np.cumsum(n) - n, n)
        length = b[segment, main] - a[segment, main]
        with np.errstate(divide='ignore', invalid='ignore'):
            t = np.where(length != 0, (along - a[segment, main]) / length, 0)
        across = a[segment, 1 - main] + t * (b[segment, 1 - main] - a[segment, 1 - main])
        nearest = np.rint(across)
        hit = np.abs(across - nearest) < tolerance
        along, nearest = along[hit], nearest[hit].astype(np.int64)
        found.append((nr[segment[hit]],) + ((along, nearest) if main == 1 else (nearest, along)))
    nr, row, col = (np.concatenate(x) for x in zip(*found))
    in_raster = (row >= 0) & (row < ysize) & (col >= 0) & (col < xsize)
    return nr[in_raster], row[in_raster], col[in_raster]


class NumberedPolygons:
    """
    Polygons with their numbers, to rasterize them block by block. An OGR layer in memory has no spatial index: a spatial
    filter goes through all vertices of all polygons again for every block.
    """
    def __init__(self, layer, field=0):
        """layer: OGR layer with the number in the given field"""
        self.features, self.bounds, self.index = {}, {}, QgsSpatialIndex()
        self.definition = layer.GetLayerDefn()
        layer.SetSpatialFilter(None)
        for f in layer:
            x0, x1, y0, y1 = f.GetGeometryRef().GetEnvelope()
            self.features[f.GetField(field)] = f
            self.bounds[f.GetField(field)] = (x0, x1)
            self.index.addFeature(f.GetField(field), QgsRectangle(x0, y0, x1, y1))
        self.driver = ogr.GetDriverByName('MEM') or ogr.GetDriverByName('Memory')  # name before GDAL 3.11

    def x_ranges(self, rectangle):
        """[(xmin, xmax)] of the polygons whose bounding boxes touch the rectangle"""
        return [self.bounds[number] for number in self.index.intersects(rectangle)]

    def rasterize(self, geotransform, cols, rows):
        """
        Arrays with the number of the polygon (0: none) and the number of polygons of each pixel, or None if there is no
        polygon in the block.
        """
        x0, y0 = geotransform[0], geotransform[3]
        numbers = sorted(self.index.intersects(QgsRectangle(x0, y0 + rows * geotransform[5],
                                                            x0 + cols * geotransform[1], y0)))
        if not numbers:
            return None
        ds = self.driver.CreateDataSource('')
        layer = ds.CreateLayer('block', None, ogr.wkbUnknown)
        layer.CreateField(self.definition.GetFieldDefn(0))
        for number in numbers:
            layer.CreateFeature(self.features[number])
        result = []
        for data_type, options in ((gdal.GDT_Int32, {'options': ["ATTRIBUTE=" + self.definition.GetFieldDefn(0).GetName()]}),
                                   (gdal.GDT_Byte, {'burn_values': [1], 'options': ["MERGE_ALG=ADD"]})):
            raster = gdal.GetDriverByName('MEM').Create('', cols, rows, 1, data_type)
            raster.SetGeoTransform(geotransform)
            gdal.RasterizeLayer(raster, [1], layer, **options)
            result.append(raster.ReadAsArray())
        return result


class PointInPolygon:
    """
    Exact point in polygon tests for the polygons of a layer (number = position in fids + 1), prepared on first use.
    """
    def __init__(self, layer, fids):
        self.layer = layer
        self.fids = fids
        self.number = {fid: i + 1 for i, fid in enumerate(fids)}
        self.index = None
        self.engines = {}

    def contains(self, nr, x, y):
        if nr not in self.engines:
            geom = self.layer.getGeometry(self.fids[nr - 1])
            engine = QgsGeometry.createGeometryEngine(geom.constGet())
            engine.prepareGeometry()
            self.engines[nr] = (geom, engine)  # the engine needs the geometry to stay alive
        return self.engines[nr][1].contains(QgsPoint(x, y))

    def at(self, x, y):
        if self.index is None:
            self.index = QgsSpatialIndex(self.layer.getFeatures(QgsFeatureRequest().setNoAttributes()))
        return [self.number[fid] for fid in self.index.intersects(QgsRectangle(x, y, x, y)) if fid in self.number]
