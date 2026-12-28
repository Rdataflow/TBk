# *************************************************************************** #
# Add new field NH(german abreviation (Nadelholz) for coniferous) for coniferous proportion.
#
# WARNING: identical coordinate system needed!
#
# Authors: Hannes Horneber, Dominique Weber, Christoph Schaller (BFH-HAFL)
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
import logging
import sys
import os
import shutil
from typing import Dict
import numpy as np
from osgeo import gdal
from qgis import core
from PyQt5.QtWidgets import *
from PyQt5.QtCore import QVariant, QMetaType
from qgis.utils import iface
from qgis.core import QgsProject
import processing

from tbk_qgis.tbk.general.tbk_utilities import *

# Substep narration only (file/console at DEBUG); joins the "6 Add coniferous proportion"
# logger stream set up by tool_add_coniferous_proportion.py, the only caller of this function.
log = logging.getLogger('6 Add coniferous proportion')


def add_coniferous_proportion(working_root,
                              tmp_output_folder,
                              dg_layer,
                              stands_dg_copy,
                              coniferous_raster,
                              calc_main_layer,
                              tbk_result_dir,
                              del_tmp=True,
                              gdal_create_options='COMPRESS=DEFLATE|PREDICTOR=2',
                              context=None,
                              feedback=None):
    # feedback=None (e.g. Y_legacy callers) still gets the Start/step/Finished lines in the
    # log file via SubprocessTimer(log=log) - only the Processing feedback panel is skipped.
    timer = SubprocessTimer(feedback, "Add coniferous proportion", "A", log=log)

    timer.step("loading files...")
    if coniferous_raster == 'null' or coniferous_raster == None:
        timer.step("No coniferous raster found.")
        timer.finish()
        return stands_dg_copy

    timer.step("calc mean coniferous proportion...")

    # No shared `context` here (feedback alone still gives cancellation): this appends fields
    # directly to the real stands_dg_copy file, which is immediately re-opened below via a fresh
    # QgsVectorLayer - sharing context keeps this write on a cached, uncommitted connection,
    # so the fresh re-open doesn't see the new nh_mean field (it reads back as NULL).
    zonal_statistics(coniferous_raster, stands_dg_copy, 'nh_', [2], feedback=feedback)

    stands_layer_copy = QgsVectorLayer(stands_dg_copy, "stands", "ogr")

    with edit(stands_layer_copy):
        # Add NH fields
        provider = stands_layer_copy.dataProvider()
        provider.addAttributes([QgsField("NH", QMetaType.Int)])
        stands_layer_copy.updateFields()

        # Write NH attribute per stand
        for i, f in enumerate(stands_layer_copy.getFeatures()):
            if i % 2000 == 0 and feedback is not None and feedback.isCanceled():
                break
            f["NH"] = f["nh_mean"]
            stands_layer_copy.updateFeature(f)

    if feedback is not None and feedback.isCanceled():
        timer.finish()
        return stands_dg_copy

    # NH OS
    if calc_main_layer:
        timer.step("calc mean coniferous proportion for main layer...")
        # dg raster layer
        # todo: variable name refers to the upper layer(os) file but the main layer file is used since at least 2023. Not sure if wanted
        dg_layer_os = dg_layer

        # minimum degree of cover to select valid 10 m NH pixels
        cover = 40
        # output raster file
        tmp_files_names = {
            "dg_layer_os_nh": "nh_os.tif",
            "dg_layer_os_1m": "dg_layer_os_1m.tif",
            "dg_layer_os_10m_mask": "dg_layer_os_10m_mask.tif",
        }

        # Dictionary containing the path to temp files
        tmp_files = {key: os.path.join(tmp_output_folder, filename) for key, filename in tmp_files_names.items()}

        # Resample os layer to 1m to align with 10m raster
        # No shared `context` from here down to the delete_raster() calls below (feedback alone
        # still gives cancellation): these read/write real named temp files that get deleted by
        # hand when del_tmp is set, and resolving them through our long-lived workflow context
        # leaves the file locked open under Windows until the whole run's context is torn down -
        # the explicit cleanup then fails with "Permission denied" (verified in isolation: same
        # context -> same lock regardless of is_child_algorithm; no shared context -> no lock).
        # Fast compression for this large temp file. No TILED=YES: the block layout changes how gdalwarp splits
        # the work, and with it the rounding of values exactly between 0 and 1
        param = {'INPUT': dg_layer_os, 'SOURCE_CRS': None, 'TARGET_CRS': None, 'RESAMPLING': 1, 'NODATA': None,
                 'TARGET_RESOLUTION': 1, 'OPTIONS': 'COMPRESS=DEFLATE|ZLEVEL=1|BIGTIFF=IF_SAFER', 'DATA_TYPE': 0,
                 'TARGET_EXTENT': None, 'TARGET_EXTENT_CRS': None, 'MULTITHREADING': False, 'EXTRA': '',
                 'OUTPUT': tmp_files["dg_layer_os_1m"]}
        algoOutput = processing.run("gdal:warpreproject", param, feedback=feedback)

        # Aggregate os sum per 10m Sentinel-2 pixel and mask the coniferous raster with it
        _mask_coniferous_with_cover(tmp_files["dg_layer_os_1m"], coniferous_raster, cover,
                                    tmp_files["dg_layer_os_10m_mask"], tmp_files["dg_layer_os_nh"],
                                    gdal_create_options)

        # Calculate mean NH_OS
        zonal_statistics(tmp_files["dg_layer_os_nh"], stands_dg_copy, 'nh_os_', [2], feedback=feedback)

        # Calculate sum NH_OS pixels
        zonal_statistics(tmp_files["dg_layer_os_10m_mask"], stands_dg_copy, 'nhm_', [1], feedback=feedback)

        with edit(stands_layer_copy):
            # Add NH fields
            provider = stands_layer_copy.dataProvider()
            provider.addAttributes([QgsField("NH_OS", QMetaType.Int),
                                    QgsField("NH_OS_PIX", QMetaType.Int)])
            stands_layer_copy.updateFields()

            # Write NH_OS attribute per stand
            for i, f in enumerate(stands_layer_copy.getFeatures()):
                if i % 2000 == 0 and feedback is not None and feedback.isCanceled():
                    break
                # todo: It looks like NH_OS_PIX field is not necessary. we could do:
                #  if f["NH_OS_PIX"] > 0:
                #  f["NH_OS"] = f["nh_os_mean"]...
                f["NH_OS_PIX"] = f["nhm_sum"]
                if f["NH_OS_PIX"] > 0:
                    f["NH_OS"] = f["nh_os_mean"]
                else:
                    # set value to -1 if no NH_OS pixels
                    f["NH_OS"] = -1
                stands_layer_copy.updateFeature(f)

        # Delete tmp files and fields
        if del_tmp:
            delete_fields(stands_layer_copy, ['nh_count', "nh_mean", 'nh_sum',
                                              'nhm_count', 'nhm_mean', "nhm_sum",
                                              'nh_os_count', "nh_os_mean", 'nh_os_sum',
                                              'NH_OS_PIX'])

            delete_raster(tmp_files["dg_layer_os_1m"])
            delete_raster(tmp_files["dg_layer_os_nh"])
            delete_raster(tmp_files["dg_layer_os_10m_mask"])

    timer.finish()
    return stands_dg_copy


def _mask_coniferous_with_cover(cover_1m, coniferous_raster, min_cover, mask_path, coniferous_masked_path,
                                gdal_create_options, block_rows=100):
    """
    Sum of the 1 m cover raster (0/1) per pixel of the coniferous raster, and from it
      mask_path:              1 where the sum is > min_cover, else 0 (also without any valid 1 m pixel)
      coniferous_masked_path: coniferous raster * mask
    A 1 m pixel belongs to the 10 m pixel in which its (rounded) upper left corner lies, as in GRASS r.resamp.stats.
    """
    nh_ds, src_ds = gdal.Open(coniferous_raster), gdal.Open(cover_1m)
    nh_band, src_band = nh_ds.GetRasterBand(1), src_ds.GetRasterBand(1)
    gt, src_gt = nh_ds.GetGeoTransform(), src_ds.GetGeoTransform()
    cols, rows = nh_ds.RasterXSize, nh_ds.RasterYSize
    nh_nodata, src_nodata = nh_band.GetNoDataValue(), src_band.GetNoDataValue()

    # first 1 m column/row of each 10 m pixel (and the end of the last one)
    col_map = np.floor((gt[0] + np.arange(cols + 1) * gt[1] - src_gt[0]) / src_gt[1] + 0.5).astype(int)
    row_map = np.floor((gt[3] + np.arange(rows + 1) * gt[5] - src_gt[3]) / src_gt[5] + 0.5).astype(int)
    col_map = np.clip(col_map, 0, src_ds.RasterXSize)
    row_map = np.clip(row_map, 0, src_ds.RasterYSize)

    options = [o for o in gdal_create_options.split('|') if o]
    outputs = []
    for path in (mask_path, coniferous_masked_path):
        out = gdal.GetDriverByName('GTiff').Create(path, cols, rows, 1, gdal.GDT_Byte, options)
        out.SetGeoTransform(gt)
        out.SetProjection(nh_ds.GetProjection())
        out.GetRasterBand(1).SetNoDataValue(255)
        outputs.append(out)

    def block_sums(data, r_map):
        # sums over [r_map[i], r_map[i + 1]) x [col_map[j], col_map[j + 1]); reduceat returns a single element for
        # empty ranges (10 m pixels outside the 1 m raster), these are set to 0
        data = np.pad(data[:r_map[-1], :col_map[-1]], ((0, 1), (0, 1)))
        sums = np.add.reduceat(data, r_map[:-1], axis=0, dtype=np.int32) * (np.diff(r_map) > 0)[:, None]
        return np.add.reduceat(sums, col_map[:-1], axis=1) * (np.diff(col_map) > 0)

    for row in range(0, rows, block_rows):
        n = min(block_rows, rows - row)
        r_map = row_map[row:row + n + 1]
        nh = nh_band.ReadAsArray(0, row, cols, n)
        if r_map[-1] > r_map[0]:
            data = src_band.ReadAsArray(0, int(r_map[0]), src_ds.RasterXSize, int(r_map[-1] - r_map[0]))
            if src_nodata is not None:
                data[data == src_nodata] = 0
            mask = (block_sums(data, r_map - r_map[0]) > min_cover).astype(np.uint8)
        else:
            mask = np.zeros(nh.shape, dtype=np.uint8)
        masked = nh * mask
        if nh_nodata is not None:
            masked[nh == nh_nodata] = 255
        outputs[0].GetRasterBand(1).WriteArray(mask, 0, row)
        outputs[1].GetRasterBand(1).WriteArray(masked, 0, row)
    outputs.clear()


def zonal_statistics(input_raster: str, input_vector: str, column_prefix: str, stats: list, rasterband=1,
                     context=None, feedback=None) -> Dict:
    """
    For the statistics: 0=count, 1=sum, 2=mean
    """
    return processing.run("qgis:zonalstatistics", {
        'INPUT_RASTER': input_raster,
        'RASTER_BAND': rasterband,
        'INPUT_VECTOR': input_vector,
        'COLUMN_PREFIX': column_prefix,
        'STATISTICS': stats}, context=context, feedback=feedback, is_child_algorithm=True)
