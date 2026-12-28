# *************************************************************************** #
# Calculate DG (Deckungsgrad) per polygon.
# Needs a detailed VHM, usually 1.5m max.
#
# Definition of stand layers (Bestandesschichten)
#
# Keine Schicht (ks): < 40 cm
# Unterschicht (us): 40cm bis 1/3 der Oberhoehe (hdom)
# Mittelschicht (ms): 1/3 bis 2/3 der Oberhoehe (hdom)
# Oberschicht (os): 2/3 bis 3/3 der Oberhoehe (hdom)
# Ueberhaelter (ueb): > hmax
# DG Bestand: os + ueb (hdom < 14m: ms + os + ueb)
#
# --> Also see e.g. LFI definition (DE): https://www.lfi.ch/publikationen/publ/LFI4_Anleitung_2017.pdf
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
import processing
from datetime import timedelta
import time

import numpy as np
from osgeo import gdal, ogr
from PyQt5.QtCore import QMetaType

from tbk_qgis.tbk.general.tbk_utilities import *

# Substep narration only (file/console at DEBUG); joins the "Calculate crown coverage" logger
# stream set up by tool_calc_crown_coverage.py, the only caller of this function.
log = logging.getLogger('Calculate crown coverage')


def calculate_dg(working_root,
                 stands_dg,
                 tmp_output_folder,
                 dg_dir,
                 vhm,
                 del_tmp=True,
                 gdal_create_options='COMPRESS=DEFLATE|PREDICTOR=2',
                 context=None,
                 feedback=None,
                 work_extent_buffer=25.0):
    # work_extent_buffer [m]: the DG rasters are only computed within the stands' extent plus this
    # buffer (aligned to the VHM grid), not the full VHM extent (see raster_window_vrt). 25 m covers
    # the default local density moving windows (radius <= 14 m) at the stand map's outer edge.
    # feedback=None still gets the Start/step/Finished lines in the log file via
    # SubprocessTimer(log=log) - only the Processing feedback panel is skipped.
    timer = SubprocessTimer(feedback, "Calculate crown coverage", "C", log=log)

    # Create dg layer output directory
    if not os.path.exists(dg_dir):
        os.makedirs(dg_dir)

    # DG file names
    dg_file_names = {
        "ks": "dg_layer_ks.tif",
        "us": "dg_layer_us.tif",
        "ms": "dg_layer_ms.tif",
        "os": "dg_layer_os.tif",
        "ueb": "dg_layer_ueb.tif",
        "main": "dg_layer.tif"
    }

    # Dictionary containing the path to the crown coverage files
    dg_files = {key: os.path.join(dg_dir, filename) for key, filename in dg_file_names.items()}

    # Layer threshold values (based on NFI definition, www.lfi.ch)
    max_height_ks = 1.0
    min_height_us = 1.0
    min_height_hdom_factor_ms = 1.0 / 3.0
    min_height_hdom_factor_os = 2.0 / 3.0
    min_height_hmax_factor_ueb = 1.0

    ########################################################################

    stands_layer = QgsVectorLayer(stands_dg, "stands", "ogr")

    # Add DG limits fields per stand
    with edit(stands_layer):
        provider = stands_layer.dataProvider()
        provider.addAttributes([
            QgsField("dg_ks_max", QMetaType.Double, len=10, prec=3),
            QgsField("dg_us_min", QMetaType.Double, len=10, prec=3),
            QgsField("dg_ms_min", QMetaType.Double, len=10, prec=3),
            QgsField("dg_os_min", QMetaType.Double, len=10, prec=3),
            QgsField("dg_ueb_min", QMetaType.Double, len=10, prec=3),
            QgsField("dg_min", QMetaType.Double, len=10, prec=3),
        ])
        stands_layer.updateFields()

        # Calculate DG limits per stand
        timer.step("calculating DG limits...")

        for i, f in enumerate(stands_layer.getFeatures()):
            if i % 2000 == 0 and feedback is not None and feedback.isCanceled():
                break
            # ensure numeric type
            hdom = f["hdom"]
            hmax = f["hmax"]

            hdom = float(hdom) if hdom not in (None, NULL) else None
            hmax = float(hmax) if hmax not in (None, NULL) else None

            f["dg_ks_max"] = max_height_ks
            f["dg_us_min"] = min_height_us
            # guard against a missing hdom/hmax (e.g. a sub-pixel-area stand with no
            # overlapping VHM pixels - seen from TBk regionwise's small-region fast path on
            # geometry-cleanup debt) rather than crash the whole run on one degenerate
            # feature: leave its dg_ms_min/dg_os_min/dg_ueb_min/dg_min NULL instead
            if hdom is not None and hmax is not None:
                f["dg_ms_min"] = hdom * min_height_hdom_factor_ms
                f["dg_os_min"] = hdom * min_height_hdom_factor_os
                f["dg_ueb_min"] = hmax * min_height_hmax_factor_ueb
                if hdom < 14:
                    # fix small stands issue
                    f["dg_min"] = hdom * min_height_hdom_factor_ms
                else:
                    f["dg_min"] = f["dg_os_min"]

            stands_layer.updateFeature(f)

    # Restrict the work area to the stands' extent (+ buffer): rasterizing and classifying over the
    # full VHM extent costs hours and dozens of GB per temp file on large VHMs (e.g. CH-wide VHM
    # with a regionwise run, where each region only covers a small part of it)
    ext = stands_layer.extent()
    vhm_window = os.path.join(tmp_output_folder, "dg_vhm_window.vrt")
    vhm_work = raster_window_vrt(vhm, (ext.xMinimum(), ext.yMinimum(), ext.xMaximum(), ext.yMaximum()),
                                 vhm_window, buffer=work_extent_buffer, origin_step=1.0) or vhm
    # (origin_step=1.0: add_coniferous_proportion() resamples the DG layer to 1 m, keep that grid)
    if vhm_work != vhm:
        log.debug(f'DG work area limited to stands extent + {work_extent_buffer} m: {vhm_work}')

    # Classify all layers in one pass over the VHM (block by block)
    timer.step("classify stand layers...")
    _classify_dg_layers(stands_dg, vhm_work, dg_files, gdal_create_options, feedback)

    if del_tmp and vhm_work != vhm and os.path.exists(vhm_window):
        os.remove(vhm_window)

    if feedback is not None and feedback.isCanceled():
        results = {f"dg_layer_{key}": value for key, value in dg_files.items()}
        results["stands_dg"] = stands_dg
        return results

    # Calculate DG per stand and per layer
    timer.step("zonal statistics...")
    for key in ["ueb", "os", "ms", "us", "ks", "main"]:
        start_time = time.time()
        column_prefix = f"dg_{key}_" if key != "main" else "dg_"

        # using the "old" zonalstatistics algorithm (not zonalstatisticsfb), that appends fields to input layer
        # for more info, read https://github.com/qgis/QGIS/issues/40356
        # No shared `context` here (feedback alone still gives cancellation): this appends fields
        # directly to the real stands_dg file, which is immediately re-opened below via a fresh
        # QgsVectorLayer - sharing context keeps this write on a cached, uncommitted connection,
        # so the fresh re-open doesn't see the new dg_xx_mean fields (they read back as NULL).
        param = {'INPUT_RASTER': dg_files[key], 'RASTER_BAND': 1,
                 'INPUT_VECTOR': stands_dg,
                 'COLUMN_PREFIX': column_prefix, 'STATS': [2]}
        processing.run("qgis:zonalstatistics", param, feedback=feedback, is_child_algorithm=True)

        end_time = time.time()
        log.debug(f'{column_prefix}layer classification execution time: {str(timedelta(seconds=(end_time - start_time)))}')

    # re-read the input, as it was modified by zonal statistics
    stands_layer = QgsVectorLayer(stands_dg, "stands", "ogr")
    with edit(stands_layer):
        # Add DG fields
        provider = stands_layer.dataProvider()
        provider.addAttributes([QgsField("DG_ks", QMetaType.Int),
                                QgsField("DG_us", QMetaType.Int),
                                QgsField("DG_ms", QMetaType.Int),
                                QgsField("DG_os", QMetaType.Int),
                                QgsField("DG_ueb", QMetaType.Int),
                                QgsField("DG", QMetaType.Int)])
        stands_layer.updateFields()

        # Calculate DG per stand
        for i, f in enumerate(stands_layer.getFeatures()):
            if i % 2000 == 0 and feedback is not None and feedback.isCanceled():
                break
            # round if is a number, copy NULL values without rounding to avoid errors
            f["DG_ks"] = round(f["dg_ks_mean"] * 100) if f["dg_ks_mean"] != core.NULL else f["dg_ks_mean"]
            f["DG_us"] = round(f["dg_us_mean"] * 100) if f["dg_us_mean"] != core.NULL else f["dg_us_mean"]
            f["DG_ms"] = round(f["dg_ms_mean"] * 100) if f["dg_ms_mean"] != core.NULL else f["dg_ms_mean"]
            f["DG_os"] = round(f["dg_os_mean"] * 100) if f["dg_os_mean"] != core.NULL else f["dg_os_mean"]
            f["DG_ueb"] = round(f["dg_ueb_mean"] * 100) if f["dg_ueb_mean"] != core.NULL else f["dg_ueb_mean"]
            f["DG"] = round(f["dg_mean"] * 100) if f["dg_mean"] != core.NULL else f["dg_mean"]

            stands_layer.updateFeature(f)

    # Delete temporary fields
    if del_tmp:
        delete_fields(stands_layer,
                      ["dg_ks_max", 'dg_ks_count', "dg_ks_mean", 'dg_ks_sum',
                       "dg_us_min", "dg_us_mean", 'dg_us_count', 'dg_us_sum',
                       "dg_ms_min", "dg_ms_mean", 'dg_ms_count', 'dg_ms_sum',
                       "dg_os_min", "dg_os_mean", 'dg_os_count', 'dg_os_sum',
                       "dg_ueb_min", "dg_ueb_mean", 'dg_ueb_count', 'dg_ueb_sum',
                       "dg_min", "dg_mean", 'dg_count', 'dg_sum',
                       "dissolve",])

    timer.finish()

    # Add "output_dg_layer_" as a prefix to keys to improve clarity when reusing the output.
    results = {f"dg_layer_{key}": value for key, value in dg_files.items()}
    results["stands_dg"] = stands_dg

    return results


def _classify_dg_layers(stands_dg, vhm, dg_files, gdal_create_options, feedback, block_rows=1024):
    """
    Write all DG layers (1 = covered, 0 = not covered, 255 = NoData).

    Each pixel gets the number of its stand once (rasterized in memory), the limits of the stand are then looked up
    in a table (fields dg_ks_max, dg_us_min, ... of stands_dg). That replaces one threshold raster + one raster
    calculator call per layer. Pixels outside the stands have the limits 0. Memory: about 20 bytes per pixel of
    block_rows rows.
    """
    ds = gdal.Open(vhm)
    band = ds.GetRasterBand(1)
    nodata = band.GetNoDataValue()
    gt, xsize, ysize = ds.GetGeoTransform(), ds.RasterXSize, ds.RasterYSize
    dtype = band.ReadAsArray(0, 0, 1, 1).dtype

    # stand polygons with their number (1, 2, ...) and the limits per number (0 = outside, limits 0)
    limit_names = ["dg_ks_max", "dg_us_min", "dg_ms_min", "dg_os_min", "dg_ueb_min"]
    limits = {name: [0.0] for name in limit_names}
    src = gdal.OpenEx(stands_dg, gdal.OF_VECTOR)
    src_layer = src.GetLayer(0)
    mem_driver = ogr.GetDriverByName('MEM') or ogr.GetDriverByName('Memory')  # name before GDAL 3.11
    mem = mem_driver.CreateDataSource('')
    numbered = mem.CreateLayer('stands', src_layer.GetSpatialRef(), ogr.wkbUnknown)
    numbered.CreateField(ogr.FieldDefn('nr', ogr.OFTInteger))
    for i, f in enumerate(src_layer, 1):
        for name in limit_names:
            limits[name].append(f.GetFieldAsDouble(name))  # 0 if NULL
        if f.GetGeometryRef() is not None:
            out = ogr.Feature(numbered.GetLayerDefn())
            out.SetGeometry(f.GetGeometryRef())
            out.SetField('nr', i)
            numbered.CreateFeature(out)
    src_layer = src = None

    # table of the limits in the data type of the VHM
    def table(name):
        values = np.array(limits[name])
        if np.issubdtype(dtype, np.integer):  # rounded like gdal_rasterize burns values to an integer raster
            values = np.clip(np.where(values >= 0, np.floor(values + 0.5), np.ceil(values - 0.5)),
                             np.iinfo(dtype).min, np.iinfo(dtype).max)
        return values.astype(dtype)
    ks_max, us_min, ms_min, os_min, ueb_min = (table(name) for name in limit_names)

    options = [o for o in gdal_create_options.split('|') if o]
    outputs = {}
    for key, path in dg_files.items():
        out_ds = gdal.GetDriverByName('GTiff').Create(path, xsize, ysize, 1, gdal.GDT_Byte, options)
        out_ds.SetGeoTransform(gt)
        out_ds.SetProjection(ds.GetProjection())
        out_ds.GetRasterBand(1).SetNoDataValue(255)
        outputs[key] = out_ds

    for row in range(0, ysize, block_rows):
        if feedback is not None and feedback.isCanceled():
            break
        rows = min(block_rows, ysize - row)
        a = band.ReadAsArray(0, row, xsize, rows)
        nr_ds = gdal.GetDriverByName('MEM').Create('', xsize, rows, 1, gdal.GDT_Int32)
        y0 = gt[3] + row * gt[5]
        nr_ds.SetGeoTransform((gt[0], gt[1], gt[2], y0, gt[4], gt[5]))
        nr_ds.SetProjection(ds.GetProjection())
        numbered.SetSpatialFilterRect(gt[0], y0 + (rows + 1) * gt[5], gt[0] + xsize * gt[1], y0 - gt[5])
        gdal.RasterizeLayer(nr_ds, [1], numbered, options=["ATTRIBUTE=nr"])
        nr = nr_ds.ReadAsArray()

        lim_ms, lim_os, lim_ueb = ms_min[nr], os_min[nr], ueb_min[nr]
        above_os = a > lim_os
        layers = {"ueb": a > lim_ueb,
                  "os": above_os & (a <= lim_ueb),
                  "ms": (a > lim_ms) & (a <= lim_os),
                  "us": (a >= us_min[nr]) & (a <= lim_ms),
                  "ks": a < ks_max[nr]}
        layers["main"] = layers["os"] | layers["ueb"]
        valid = np.ones(a.shape, dtype=bool) if nodata is None else \
            (~np.isnan(a) if np.isnan(nodata) else a != nodata)

        for key, covered in layers.items():
            data = covered.astype(np.uint8)
            data[~valid] = 255
            outputs[key].GetRasterBand(1).WriteArray(data, 0, row)
        if feedback is not None:
            feedback.setProgress(100 * (row + rows) / ysize)

    numbered = mem = None
    outputs.clear()
