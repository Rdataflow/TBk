# *************************************************************************** #
# Helper Class for VHM classification.
#
# Authors: Dominique Weber, Christoph Schaller (BFH-HAFL)
# *************************************************************************** #
"""
/***************************************************************************
    TBk: Toolkit Bestandeskarte (QGIS Plugin)
    Toolkit for the generating and processing forest stand maps
    Copyright (C) 2025 BFH-HAFL (hannes.horneber@bfh.ch, christian.rosset@bfh.ch)

    This program is free software: you can redistribute it and/or modify
    it under the terms of the GNU Affero General Public License as published by
    the Free Software Foundation, either version 3 of the License, or
    (at your option) any later version.

    This program is distributed in the hope that it will be useful,
    but WITHOUT ANY WARRANTY; without even the implied warranty of
    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
    GNU Affero General Public License for more details.

    You should have received a copy of the GNU Affero General Public License
    along with this program.  If not, see <https://www.gnu.org/licenses/>.
 ***************************************************************************/
"""

from osgeo.gdalconst import *
import logging
import math
import numpy
# from rasterstats import zonal_stats


import processing

from tbk_qgis.tbk.general.tbk_utilities import *

# Substep narration only (file/console at DEBUG); joins the "1 Delineate Stand" logger stream
# set up by tool_stand_delineation_algorithm.py, the only caller of these helpers.
log = logging.getLogger('1 Delineate Stand')


class ClassificationHelper:

    ################################################
    # getSortedList
    @staticmethod
    def getSortedList(data, count):
        # array with the columns value, row, col of all cells > 0, highest value first (ties: highest row, col first)
        rows, cols = numpy.nonzero(data > 0)
        values = data[rows, cols]
        order = numpy.lexsort((cols, rows, values))[::-1][:count]
        return numpy.column_stack((values[order], rows[order], cols[order]))

    ################################################
    """ getWindowSize
    The window is calculated as the 
    next uneven rounded to integer square-root of the value (at minimum 3)
    e.g. 49: sqrt() [-> 7]
    e.g. 37: rounded(sqrt(6.)) = 6 [-> 7]
    e.g. 32: rounded(sqrt(5.)) = 6 [-> 5]
    e.g. 4: sqrt() -> 2 < 3 [-> 3] 
    """
    @staticmethod
    def getWindowSize(value):
        if value < 0:
            value = 0
        pixelsTmp = math.sqrt(value)
        pixels = round(pixelsTmp)
        if pixels % 2 == 0:
            # Even number
            if pixelsTmp - pixels > 0:
                pixels += 1
            else:
                pixels -= 1
        pixels = int(pixels)
        if pixels < 3:
            pixels = int(3)
        return pixels

    ################################################
    # Create polygons (ESRI Shapefile) from classified
    # raster.
    @staticmethod
    def polygonize(raster_file, output_file):
        # Opening the raster file
        ds = gdal.Open(raster_file, GA_ReadOnly)
        band = ds.GetRasterBand(1)
        prj = ds.GetProjection()
        srs = osr.SpatialReference(wkt=prj)

        # Create shapefile and layer
        drv = ogr.GetDriverByName("GPKG")
        dst_ds = drv.CreateDataSource(output_file)
        dst_layer = dst_ds.CreateLayer("Polygonized", srs)

        # add field for stand ID
        dst_fieldname = 'ID'
        fd = ogr.FieldDefn(dst_fieldname, ogr.OFTInteger)
        dst_layer.CreateField(fd)
        dst_field = 0
        # use same raster as mask, this will exclude stands with number 0
        mask_band = band

        # polygonize raster data to shape layer
        # gdal.Polygonize(band, mask_band, dst_layer, dst_field, callback=gdal.TermProgress)
        gdal.Polygonize(band, mask_band, dst_layer, dst_field, callback=None)
        log.debug("File %s saved" % output_file)

    ################################################
    # Add stand attributes to polygon shapefile
    @staticmethod
    def add_stand_attributes(vector_file_path, stand_list, remainder_stand_id):
        # open stand polygon file
        dataSource = gdal.OpenEx(vector_file_path, 1)
        layer = dataSource.GetLayer()

        # add stand attribute fields
        layer.CreateField(ogr.FieldDefn('OBJECTID', ogr.OFTInteger))
        layer.CreateField(ogr.FieldDefn('hmax', ogr.OFTInteger))
        layer.CreateField(ogr.FieldDefn('hdom', ogr.OFTInteger))
        layer.CreateField(ogr.FieldDefn('type', ogr.OFTString))
        layer.CreateField(ogr.FieldDefn('area_m2', ogr.OFTInteger64))

        # one transaction for all updates: without it, GPKG commits every SetFeature separately,
        # which is very slow on network storage (P:, Ceph)
        in_transaction = dataSource.StartTransaction() == 0

        # iterate over all features and add stand attribute values
        new_id_counter = 0
        objectid_counter = 0
        stand_by_id = {s[0]: s for s in stand_list}
        for feature in layer:
            # get current stand ID
            current_id = feature.GetField("ID")
            objectid_counter += 1

            # set stand attributes
            feature.SetField('OBJECTID', objectid_counter)
            feature.SetField('hmax', round(stand_by_id[current_id][1] if current_id in stand_by_id else 0))
            feature.SetField('hdom', round(stand_by_id[current_id][2] if current_id in stand_by_id else 0))
            feature.SetField('type', ClassificationHelper.getStandType(current_id, remainder_stand_id))
            feature.SetField("area_m2", feature.GetGeometryRef().GetArea())

            # assign new, unique stand ID for remainders
            if ClassificationHelper.isRemainder(feature.GetField("type")):
                feature.SetField('ID', remainder_stand_id + new_id_counter)
                new_id_counter += 1

            # store information
            layer.SetFeature(feature)

        if in_transaction and dataSource.CommitTransaction() != 0:
            raise RuntimeError(f"Committing stand attributes to {vector_file_path} failed")

        try:
            # this threw errors in specific QGIS versions (e.g. QGIS 3.28.4
            #TODO : check if gdal actually needs close and/or how this is properly handled
            dataSource.Close()
        except:
            log.debug(f"Closing dataSource >> {dataSource} << failed with exception (origin: \n {vector_file_path}")

    ################################################
    # Add hmax effective and 80th percentile (zonal stats)
    @staticmethod
    def add_vhm_stats(vector_file_path, vector_stat_file_path, vhm):
        # Compute max and 80th percentile per polygon directly via GDAL/numpy (no GRASS dependency)
        raster_ds = gdal.Open(vhm)
        band = raster_ds.GetRasterBand(1)
        gt = raster_ds.GetGeoTransform()
        nodata = band.GetNoDataValue()

        raster_data = band.ReadAsArray().astype(float)
        if nodata is not None:
            raster_data[raster_data == nodata] = numpy.nan

        vector_ds = ogr.Open(vector_file_path)
        src_layer = vector_ds.GetLayer()

        # Burn all stands at once (they do not overlap: polygonized from a raster) and group the cells by stand
        stats = {}
        ids_ds = gdal.GetDriverByName('MEM').Create('', raster_ds.RasterXSize, raster_ds.RasterYSize, 1, gdal.GDT_Int32)
        ids_ds.SetGeoTransform(gt)
        ids_ds.SetProjection(raster_ds.GetProjection())
        for feature in src_layer:
            stats[feature.GetField("OBJECTID")] = {'max': None, 'percentile_80': None}
        src_layer.ResetReading()
        gdal.RasterizeLayer(ids_ds, [1], src_layer, options=["ATTRIBUTE=OBJECTID"])
        ids = ids_ds.ReadAsArray().ravel()
        cells = numpy.flatnonzero((ids > 0) & ~numpy.isnan(raster_data.ravel()))
        cells = cells[numpy.argsort(ids[cells], kind='stable')]
        ids, values = ids[cells], raster_data.ravel()[cells]
        starts = numpy.flatnonzero(numpy.r_[True, ids[1:] != ids[:-1]]) if ids.size else numpy.zeros(0, dtype=int)
        for fid, valid in zip(ids[starts].tolist(), numpy.split(values, starts[1:])):
            stats[fid] = {'max': float(numpy.max(valid)),
                          'percentile_80': float(numpy.percentile(valid, 80))}

        vector_ds = None

        # open stand polygon file
        dataSource = gdal.OpenEx(vector_file_path, 1)
        layer = dataSource.GetLayer()

        # add stand attribute fields
        layer.CreateField(ogr.FieldDefn('hmax_eff', ogr.OFTInteger))
        layer.CreateField(ogr.FieldDefn('hp80', ogr.OFTInteger))

        # one transaction for all updates (see add_stand_attributes)
        in_transaction = dataSource.StartTransaction() == 0

        # iterate over all features and add stand attribute values
        counter = 0
        for feature in layer:
            fid = feature.GetField("OBJECTID")
            hmax_eff = 0
            if stats[fid].get('max') is not None and stats[fid].get('max') != NULL:
                hmax_eff = int(round(stats[fid].get('max')))

            hp80 = 0
            if stats[fid].get('percentile_80') is not None and stats[fid].get('percentile_80') != NULL:
                hp80 = int(round(stats[fid].get('percentile_80')))

            # set and store hmax_eff
            feature.SetField('hmax_eff', hmax_eff)
            feature.SetField('hp80', hp80)
            layer.SetFeature(feature)
            counter += 1

        if in_transaction and dataSource.CommitTransaction() != 0:
            raise RuntimeError(f"Committing VHM stats to {vector_file_path} failed")

        try:
            # this threw errors in specific QGIS versions (e.g. QGIS 3.28.4
            #TODO : check if gdal actually needs close and/or how this is properly handled
            dataSource.Close()
        except:
            log.debug(f"Closing dataSource >> {dataSource} << failed with exception (origin: \n {vector_file_path}")

    ################################################
    # get hmax by stand ID
    @staticmethod
    def getHmaxByStandId(stand_list, current_id):
        for s in stand_list:
            if s[0] == current_id:
                return s[1]
        return 0

    ################################################
    # get hdom by stand ID
    @staticmethod
    def getHdomByStandId(stand_list, current_id):
        for s in stand_list:
            if s[0] == current_id:
                return s[2]
        return 0

    ################################################
    # get stand type
    @staticmethod
    def getStandType(current_id, remainder_stand_id):
        if current_id == remainder_stand_id:
            return 'remainder'
        else:
            return 'classified'

    ################################################
    # Returns true if stand type is 'remainder'
    @staticmethod
    def isRemainder(stand_type):
        return stand_type == 'remainder'

    ################################################
    # sieveFilter -> see online description gdal_sieve.bat
    @staticmethod
    def sieveFilter(raster_file, output_file):
        log.debug("starting with sieve filter")
        # Opening the raster file
        src_ds = gdal.Open(raster_file, GA_ReadOnly)
        # Getting Band 1
        srcband = src_ds.GetRasterBand(1)

        # Getting driver
        drv = gdal.GetDriverByName("GTiff")

        # Create file
        dst_ds = drv.Create(output_file, src_ds.RasterXSize, src_ds.RasterYSize, 1,
                            srcband.DataType)
        wkt = src_ds.GetProjection()
        if wkt != '':
            dst_ds.SetProjection(wkt)
        dst_ds.SetGeoTransform(src_ds.GetGeoTransform())

        dstband = dst_ds.GetRasterBand(1)

        maskband = None
        prog_func = None
        result = gdal.SieveFilter(srcband, maskband, dstband, 10, 4,
                                  callback=prog_func)  # min. 10 cells for a valid polygon

        log.debug("File %s saved" % output_file)

        # Clean up
        srcband = None
        src_ds = None
        dst_ds = None
        dstband = None

    @staticmethod
    def focal_majority(data, block_size, criteria, remove):
        """ Reclassifies pixels based on the focal majority
        :param data: Raster data
        :param block_size: Block size (i.e. 3 -> 3 x 3 window)
        :param criteria: To reclassify on pixels with a certain value. Use None to run for all pixels.
        :param remove: Value to ignore. For example "0", to ignore NoData areas.
        :return: Smoothed raster
        """

        data_copy = numpy.copy(data)

        # get subset pixels
        if criteria != None:
            rows, cols = numpy.where(data == criteria)
        else:
            rows, cols = numpy.where(data != 0)

        # cells outside the raster are not counted (own marker value, smaller than any stand number)
        half = block_size // 2
        outside = -1
        padded = numpy.pad(data, half, constant_values=outside)
        width = padded.shape[1]
        padded = padded.ravel()
        offsets = (numpy.arange(-half, half + 1)[:, None] * width + numpy.arange(-half, half + 1)[None, :]).ravel()
        result = numpy.empty(len(rows), dtype=data.dtype)
        for start in range(0, len(rows), 200000):
            part = slice(start, start + 200000)
            block = padded[((rows[part] + half) * width + cols[part] + half)[:, None] + offsets]
            # how often the value of each cell occurs in the block
            counts = numpy.zeros(block.shape, dtype=numpy.int16)
            for k in range(block.shape[1]):
                counts += block == block[:, k:k + 1]
            counts[block == outside] = 0
            if remove != None:
                counts[block == remove] = 0
            # most common value (ties: the first one in the block)
            most_common = block[numpy.arange(len(block)), counts.argmax(axis=1)]
            # keep the origin value (minimum of 3 neighbours needed) regardless
            if criteria == None:
                value = data[rows[part], cols[part]]
                keep = counts[:, block.shape[1] // 2] > 3
                most_common = numpy.where(keep, value, most_common)
            result[part] = most_common
        data_copy[rows, cols] = result
        return data_copy

    @staticmethod
    def focal_majority_inplace(data, block_size, criteria, remove, block_rows=256):
        """
        Same result as focal_majority(), but overwrites data (signed integers) and works on blocks of rows: no
        copies of the raster and no index arrays of all its cells.
        """
        half, outside = block_size // 2, -1
        rows_n, cols_n = data.shape
        width = cols_n + 2 * half
        offsets = (numpy.arange(-half, half + 1)[:, None] * width + numpy.arange(-half, half + 1)[None, :]).ravel()
        above = numpy.full((half, cols_n), outside, dtype=data.dtype)  # original rows above the block
        for first in range(0, rows_n, block_rows):
            last = min(first + block_rows, rows_n)
            below = data[last:last + half]
            block = numpy.vstack([above, data[first:last], below,
                                  numpy.full((half - len(below), cols_n), outside, dtype=data.dtype)])
            above = block[last - first:last - first + half].copy()
            padded = numpy.pad(block, ((0, 0), (half, half)), constant_values=outside).ravel()
            target = data[first:last]
            cells = numpy.flatnonzero(target == criteria if criteria is not None else target != 0)
            result = numpy.empty(len(cells), dtype=data.dtype)
            for start in range(0, len(cells), 200000):
                part = cells[start:start + 200000]
                rows, cols = numpy.divmod(part, cols_n)
                window = padded[((rows + half) * width + cols + half)[:, None] + offsets]
                counts = numpy.zeros(window.shape, dtype=numpy.int8 if len(offsets) < 128 else numpy.int16)
                for k in range(len(offsets)):
                    counts += window == window[:, k:k + 1]
                counts[window == outside] = 0
                if remove is not None:
                    counts[window == remove] = 0
                most_common = window[numpy.arange(len(window)), counts.argmax(axis=1)]
                if criteria is None:  # keep the origin value (minimum of 3 neighbours needed) regardless
                    centre = len(offsets) // 2
                    most_common = numpy.where(counts[:, centre] > 3, window[:, centre], most_common)
                result[start:start + 200000] = most_common
            target.ravel()[cells] = result  # rows of a C contiguous array: a view

    ################################################
    # get_block
    #
    # Returns a subset of the data array based on the position (r, c)
    # and block_size
    @staticmethod
    def get_block(data, r, c, block_size):
        block = []
        relativeStartPos = int(block_size / 2) * -1
        for rp in range(block_size):
            for cp in range(block_size):
                rTmp = r + rp + relativeStartPos
                cTmp = c + cp + relativeStartPos
                # add to block if valid cell (not outside matrix extent)
                if (rTmp >= 0) and (rTmp < data.shape[0]) and (cTmp >= 0) and (cTmp < data.shape[1]):
                    block.append(data[rTmp][cTmp])
        return block

    ################################################
    # get_matrix_subset
    #
    # Returns a subset of the data array based on the position (r, c)
    # and block size. Squared matrix with r/c being the center.
    @staticmethod
    def get_matrix_subset(matrix, r, c, s):
        return matrix[r - s // 2:r + s // 2 + 1, c - s // 2:c + s // 2 + 1]

    ################################################
    # get_matrix_subset2
    #
    # Returns a subset of the data array based on the position (r, c)
    # and block size. Squared matrix with r/c being the center.
    @staticmethod
    def get_matrix_subset2(matrix, r, c, s):
        r_start = r - s // 2
        r_end = r + s // 2 + 1
        c_start = c - s // 2
        c_end = c + s // 2 + 1
        if r_start < 0:
            r_start = 0
        if r_end > matrix.shape[0]:
            r_end = matrix.shape[0]
        if c_start < 0:
            c_start = 0
        if c_end > matrix.shape[1]:
            c_end = matrix.shape[1]

        return matrix[r_start:r_end, c_start:c_end]

    ################################################
    # replaceMatrixSubset
    #
    # Returns a matrix which was replaced by a subset based on the position (r, c)
    # and block size. Squared matrix with r/c being the center.
    @staticmethod
    def replace_matrix_subset(matrix, r, c, subset):
        s = subset.shape[0]
        matrix[r - s // 2:r + s // 2 + 1, c - s // 2:c + s // 2 + 1] = subset
        return matrix

    ################################################
    # get_similar_neighbours
    #
    # Returns a true/false matrix for a block of a certain
    # size indicating pixels within a certain tolerance.
    @staticmethod
    def get_similar_neighbours(data, value, min_tol, max_tol, min_corr, max_corr):
        m_min = data >= (value - value * min_tol) - min_corr
        m_max = data <= (value + value * max_tol) + max_corr
        return m_min & m_max

    ################################################
    # get_similar_neighbours_coniferous
    #
    # Returns a true/false matrix for a block of a certain
    # size indicating pixels within the same coniferous class
    @staticmethod
    def get_similar_neighbours_coniferous(data, value):
        if (value >= 0.0) & (value <= 20.0):
            return (data >= 0.0) & (data <= 50.0)
        elif (value >= 80.0) & (value <= 100.0):
            return (data >= 50.0) & (data <= 100.0)
        else:
            return numpy.zeros(data.shape, dtype=bool)

    ################################################
    # store_raster
    #
    # Stores the raster file
    @staticmethod
    def store_raster(data, path, projectionfrom, geotransform, datatype):
        rows, cols = data.shape
        driver = gdal.GetDriverByName('GTiff')
        ds_out = driver.Create(path, cols, rows, 1, datatype, )
        ds_out.SetProjection(projectionfrom)
        ds_out.SetGeoTransform(geotransform)
        ds_out.GetRasterBand(1).WriteArray(data)
        del ds_out

    def store_raster(data, path, projectionfrom, geotransform, datatype):
        """
        Save raster data to a compressed GeoTIFF file.

        Parameters:
        - data: 2D numpy array containing the raster data.
        - path: Output file path for the GeoTIFF.
        - projectionfrom: Projection string (e.g., WKT or EPSG) for the raster.
        - geotransform: GeoTransform tuple for the raster.
        - datatype: GDAL data type (e.g., gdal.GDT_Float32).
        """
        from osgeo import gdal

        # Define compression options
        compress_options = [
            "COMPRESS=DEFLATE"
        ]

        # Get rows and columns from the data array
        rows, cols = data.shape

        # Get the GeoTIFF driver
        driver = gdal.GetDriverByName('GTiff')
        # Create the raster dataset with compression options
        ds_out = driver.Create(
            path, cols, rows, 1, datatype, options=compress_options
        )

        # Set projection and geotransform
        ds_out.SetProjection(projectionfrom)
        ds_out.SetGeoTransform(geotransform)
        # Write data to the raster band
        ds_out.GetRasterBand(1).WriteArray(data)
        # Flush and clean up
        del ds_out



    ################################################
    # Compare raster projection and extent
    @staticmethod
    def compare_raster(raster_file_1, raster_file_2):
        ds1 = gdal.Open(raster_file_1, GA_ReadOnly)
        ds2 = gdal.Open(raster_file_2, GA_ReadOnly)

        return (ds1.GetProjection() == ds2.GetProjection()) and \
            (ds1.GetGeoTransform() == ds2.GetGeoTransform()) and \
            (ds1.RasterXSize == ds2.RasterXSize) and (ds1.RasterYSize == ds2.RasterYSize)
