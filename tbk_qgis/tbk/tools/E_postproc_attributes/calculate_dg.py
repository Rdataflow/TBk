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

import numpy as np
from osgeo import gdal, ogr

from qgis.PyQt.QtCore import QMetaType
from qgis.analysis import QgsZonalStatistics
from qgis.core import QgsFeatureRequest, QgsField, QgsRasterLayer, QgsRectangle, QgsVectorLayer, NULL

from tbk_qgis.tbk.general.polygon_pixels import NumberedPolygons, PointInPolygon, pixel_centers_on_boundaries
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
                 gdal_create_options='COMPRESS=DEFLATE',
                 context=None,
                 feedback=None,
                 work_extent_buffer=25.0,
                 skip_empty_areas=False):
    # work_extent_buffer [m]: the DG rasters are only computed within the stands' extent plus this
    # buffer (aligned to the VHM grid), not the full VHM extent (see raster_window_vrt). 25 m covers
    # the default local density moving windows (radius <= 14 m) at the stand map's outer edge.
    # skip_empty_areas: leave the DG rasters empty (NoData) further than work_extent_buffer from the stands, for the
    # regions of a regionwise run: their DG layers are only used at the stands, and cover much more than the forest.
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

    # DG limits per stand, in the order of the features
    timer.step("calculating DG limits...")
    limit_names = ["dg_ks_max", "dg_us_min", "dg_ms_min", "dg_os_min", "dg_ueb_min", "dg_min"]
    stands_layer = QgsVectorLayer(stands_dg, "stands", "ogr")
    stand_fids = []
    limits = {name: [] for name in limit_names}
    for i, f in enumerate(stands_layer.getFeatures(QgsFeatureRequest().setFlags(QgsFeatureRequest.NoGeometry))):
        if i % 2000 == 0 and feedback is not None and feedback.isCanceled():
            break
        # ensure numeric type
        hdom = float(f["hdom"]) if f["hdom"] not in (None, NULL) else None
        hmax = float(f["hmax"]) if f["hmax"] not in (None, NULL) else None
        # guard against a missing hdom/hmax (e.g. a sub-pixel-area stand with no overlapping VHM pixels)
        # rather than crash the whole run on one degenerate feature: no limits (burned as 0) instead
        known = hdom is not None and hmax is not None
        limits["dg_ks_max"].append(max_height_ks)
        limits["dg_us_min"].append(min_height_us)
        limits["dg_ms_min"].append(hdom * min_height_hdom_factor_ms if known else None)
        limits["dg_os_min"].append(hdom * min_height_hdom_factor_os if known else None)
        limits["dg_ueb_min"].append(hmax * min_height_hmax_factor_ueb if known else None)
        # hdom < 14: fix small stands issue
        limits["dg_min"].append((limits["dg_ms_min"] if known and hdom < 14 else limits["dg_os_min"])[-1])
        stand_fids.append(f.id())

    # Restrict the work area to the stands' extent (+ buffer): rasterizing and classifying over the
    # full VHM extent costs hours and dozens of GB per temp file on large VHMs (e.g. CH-wide VHM
    # with a regionwise run, where each region only covers a small part of it)
    # (extent rounded outwards to 32 bit floats like in the spatial index of a GeoPackage: the exact window matters,
    # because rounding in the 1 m resampling of the DG layer in add_coniferous_proportion() depends on it)
    ext = stands_layer.extent()
    ext = QgsRectangle(_float32_outwards(ext.xMinimum(), -1), _float32_outwards(ext.yMinimum(), -1),
                       _float32_outwards(ext.xMaximum(), 1), _float32_outwards(ext.yMaximum(), 1))
    vhm_window = os.path.join(tmp_output_folder, "dg_vhm_window.vrt")
    vhm_work = raster_window_vrt(vhm, (ext.xMinimum(), ext.yMinimum(), ext.xMaximum(), ext.yMaximum()),
                                 vhm_window, buffer=work_extent_buffer, origin_step=1.0) or vhm
    # (origin_step=1.0: add_coniferous_proportion() resamples the DG layer to 1 m, keep that grid)
    if vhm_work != vhm:
        log.debug(f'DG work area limited to stands extent + {work_extent_buffer} m: {vhm_work}')

    # Classify all layers and count their pixels per stand in one pass over the VHM (block by block)
    timer.step("classify stand layers and zonal statistics...")
    counts = _classify_dg_layers(stands_dg, stand_fids, limits, vhm_work, dg_files, gdal_create_options, feedback,
                                 empty_distance=work_extent_buffer if skip_empty_areas else None)

    if del_tmp and vhm_work != vhm and os.path.exists(vhm_window):
        os.remove(vhm_window)

    results = {f"dg_layer_{key}": value for key, value in dg_files.items()}
    results["stands_dg"] = stands_dg
    if counts is None:  # canceled
        return results

    # Mean per stand and layer. Stands with at most one pixel center inside: as in the QGIS zonal statistics,
    # weighted by the exact overlap with the pixels
    timer.step("writing DG per stand...")
    means = {key: [n / total if total else None for n, total in zip(counts[key].tolist(), counts["all"].tolist())]
             for key in dg_files}
    tiny = [i for i, total in enumerate(counts["all"].tolist()) if total <= 1]
    if tiny:
        _dg_means_tiny_stands(stands_layer, [stand_fids[i] for i in tiny], tiny, dg_files, means)

    provider = stands_layer.dataProvider()
    dg_order = ["ks", "us", "ms", "os", "ueb", "main"]
    fields = [(f"DG_{key}" if key != "main" else "DG", QMetaType.Type.Int,
               [round(m * 100) if m is not None else NULL for m in means[key]]) for key in dg_order]
    if not del_tmp:  # keep the intermediate values
        intermediate = [(name, limits[name]) for name in limit_names]
        for key in ["ueb", "os", "ms", "us", "ks", "main"]:
            prefix = f"dg_{key}_" if key != "main" else "dg_"
            intermediate += [(prefix + "count", counts["all"].tolist()), (prefix + "sum", counts[key].tolist()),
                             (prefix + "mean", means[key])]
        fields = [(name, QMetaType.Type.Double, [NULL if v is None else float(v) for v in values])
                  for name, values in intermediate] + fields
    provider.addAttributes([QgsField(name, field_type) for name, field_type, _ in fields])
    stands_layer.updateFields()
    # exact names (dg_ms_mean/DG_ms: lookupField() ignores the case)
    names = [f.name() for f in stands_layer.fields()]
    index = [names.index(name) for name, _, _ in fields]
    if not provider.changeAttributeValues({
            fid: {idx: values[i] for idx, (_, _, values) in zip(index, fields)} for i, fid in enumerate(stand_fids)}):
        raise RuntimeError(f"Writing the DG attributes to {stands_dg} failed")

    # Delete temporary fields
    if del_tmp:
        delete_fields(stands_layer, ["dissolve"])

    timer.finish()

    return results


def _float32_outwards(value, direction):
    """
    value as 32 bit float, rounded down (direction -1) or up (1) like the coordinates in an SQLite R*Tree.
    """
    rounded = float(np.float32(value))
    if (rounded - value) * direction < 0:
        rounded = float(np.float32(value * (1 + direction * (1 if value >= 0 else -1) / 8388608)))
    return rounded


def _classify_dg_layers(stands_dg, stand_fids, limits, vhm, dg_files, gdal_create_options, feedback,
                        block_pixels=1_000_000, empty_distance=None):
    """
    Write all DG layers (1 = covered, 0 = not covered, 255 = NoData) and count their pixels per stand.

    Each pixel gets the number of its stand once (rasterized in memory), the limits of the stand are then looked up
    in a table. That replaces one threshold raster + one raster calculator call per layer and the zonal statistics
    per layer. Pixels outside the stands have the limits 0. Memory: about 20 bytes per pixel of a block of about
    block_pixels pixels (whole rows).

    empty_distance [m]: skip the pixels further away from the stands (in steps of 256 columns). They are not written
    (NoData) and take no space in the files (temporary layers then, tiled and with fast compression).

    Returns a dictionary with the number of pixels per stand for each layer and "all" (all valid pixels), or None if
    canceled.
    """
    ds = gdal.Open(vhm)
    band = ds.GetRasterBand(1)
    nodata = band.GetNoDataValue()
    gt, xsize, ysize = ds.GetGeoTransform(), ds.RasterXSize, ds.RasterYSize
    dtype = band.ReadAsArray(0, 0, 1, 1).dtype
    block_rows = max(16, block_pixels // xsize)

    # table of the limits per stand number (0 = outside), in the data type of the VHM
    def table(name):
        values = np.array([0.0] + [v if v is not None else 0.0 for v in limits[name]])
        if np.issubdtype(dtype, np.integer):  # rounded like gdal_rasterize burns values to an integer raster
            values = np.clip(np.where(values >= 0, np.floor(values + 0.5), np.ceil(values - 0.5)),
                             np.iinfo(dtype).min, np.iinfo(dtype).max)
        return values.astype(dtype)
    ks_max, us_min, ms_min, os_min, ueb_min = (table(name) for name in
                                               ("dg_ks_max", "dg_us_min", "dg_ms_min", "dg_os_min", "dg_ueb_min"))
    n_stands = len(stand_fids)

    # stand polygons with their number
    src = gdal.OpenEx(stands_dg, gdal.OF_VECTOR)
    src_layer = src.GetLayer(0)
    mem_driver = ogr.GetDriverByName('MEM') or ogr.GetDriverByName('Memory')  # name before GDAL 3.11
    mem = mem_driver.CreateDataSource('')
    numbered = mem.CreateLayer('stands', src_layer.GetSpatialRef(), ogr.wkbUnknown)
    numbered.CreateField(ogr.FieldDefn('nr', ogr.OFTInteger))
    number = {fid: i + 1 for i, fid in enumerate(stand_fids)}
    for f in src_layer:
        if f.GetFID() in number and f.GetGeometryRef() is not None:
            out = ogr.Feature(numbered.GetLayerDefn())
            out.SetGeometry(f.GetGeometryRef())
            out.SetField('nr', number[f.GetFID()])
            numbered.CreateFeature(out)
    src_layer = src = None

    # Pixel centers exactly on a stand boundary: gdal_rasterize assigns them to one of the stands, the QGIS zonal
    # statistics to none. The smoothed boundaries hit many pixel centers, so these pixels are tested individually.
    edge_nr, edge_row, edge_col = pixel_centers_on_boundaries(numbered, gt, xsize, ysize)
    polygons = NumberedPolygons(numbered)
    order = np.argsort(edge_row, kind='stable')
    edge_nr, edge_row, edge_col = edge_nr[order], edge_row[order], edge_col[order]
    geometries = PointInPolygon(QgsVectorLayer(stands_dg, "stands", "ogr"), stand_fids)

    options = [o for o in gdal_create_options.split('|') if o] if empty_distance is None else \
        ['TILED=YES', 'COMPRESS=DEFLATE', 'ZLEVEL=1', 'SPARSE_OK=TRUE', 'BIGTIFF=IF_SAFER']

    def column_ranges(row, rows, step=256):
        """[(first column, number of columns)] of a block to work on"""
        if empty_distance is None:
            return [(0, xsize)]
        box = QgsRectangle(gt[0], gt[3] + (row + rows) * gt[5], gt[0] + xsize * gt[1], gt[3] + row * gt[5])
        near_stands = np.zeros(xsize // step + 3, dtype=bool)  # one more on both sides
        for x0, x1 in polygons.x_ranges(box.buffered(empty_distance)):
            first = int((x0 - empty_distance - gt[0]) / gt[1]) // step
            last = int((x1 + empty_distance - gt[0]) / gt[1]) // step
            near_stands[max(first, 0) + 1:min(last, xsize // step) + 2] = True
        changes = np.flatnonzero(near_stands[1:] != near_stands[:-1]) * step
        return [(first, min(end, xsize) - first) for first, end in zip(changes[::2].tolist(), changes[1::2].tolist())
                if first < xsize]

    outputs = {}
    for key, path in dg_files.items():
        out_ds = gdal.GetDriverByName('GTiff').Create(path, xsize, ysize, 1, gdal.GDT_Byte, options)
        out_ds.SetGeoTransform(gt)
        out_ds.SetProjection(ds.GetProjection())
        out_ds.GetRasterBand(1).SetNoDataValue(255)
        outputs[key] = out_ds
    counts = {key: np.zeros(n_stands + 1, dtype=np.int64) for key in list(dg_files) + ["all"]}

    for row in range(0, ysize, block_rows):
        if feedback is not None and feedback.isCanceled():
            return None
        rows = min(block_rows, ysize - row)
        # stand number and number of stands per pixel: small overlaps of the polygons count for all of them
        y0 = gt[3] + row * gt[5]
        block_nr, block_n_polygons = polygons.rasterize((gt[0], gt[1], gt[2], y0, gt[4], gt[5]), xsize, rows) or \
            (np.zeros((rows, xsize), dtype=np.int32), np.zeros((rows, xsize), dtype=np.uint8))
        for col, cols in column_ranges(row, rows):
            a = band.ReadAsArray(col, row, cols, rows)
            nr, n_polygons = block_nr[:, col:col + cols], block_n_polygons[:, col:col + cols]
            overlap_row, overlap_col = np.nonzero(n_polygons > 1)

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

            in_stand = valid & (nr > 0)
            nr_in_stand = nr[in_stand]
            counts["all"] += np.bincount(nr_in_stand, minlength=n_stands + 1)
            for key, covered in layers.items():
                counts[key] += np.bincount(nr_in_stand[covered[in_stand]], minlength=n_stands + 1)
                data = covered.astype(np.uint8)
                data[~valid] = 255
                outputs[key].GetRasterBand(1).WriteArray(data, col, row)

            # correct the counts for the pixels on boundaries and in overlaps
            part = slice(*np.searchsorted(edge_row, [row, row + rows]))
            in_range = (edge_col[part] >= col) & (edge_col[part] < col + cols)
            pairs = set(zip(edge_nr[part][in_range].tolist(), (edge_row[part][in_range] - row).tolist(),
                            (edge_col[part][in_range] - col).tolist()))
            for r, c in zip(overlap_row.tolist(), overlap_col.tolist()):
                x, y = gt[0] + (col + c + 0.5) * gt[1], gt[3] + (row + r + 0.5) * gt[5]
                pairs.update((i, r, c) for i in geometries.at(x, y))
                pairs.add((int(nr[r, c]), r, c))
            for i, r, c in pairs:
                if i == 0 or not valid[r, c]:
                    continue
                inside = geometries.contains(i, gt[0] + (col + c + 0.5) * gt[1], gt[3] + (row + r + 0.5) * gt[5])
                change = int(inside) - int(nr[r, c] == i)
                if change:
                    counts["all"][i] += change
                    for key, covered in layers.items():
                        if covered[r, c]:
                            counts[key][i] += change
        if feedback is not None:
            feedback.setProgress(100 * (row + rows) / ysize)

    numbered = mem = None
    outputs.clear()
    return {key: n[1:] for key, n in counts.items()}


def _dg_means_tiny_stands(stands_layer, fids, positions, dg_files, means):
    """
    DG means of stands with at most one pixel center inside from the QGIS zonal statistics (exact overlap).
    """
    for key, path in dg_files.items():
        subset = stands_layer.materialize(QgsFeatureRequest().setFilterFids(fids).setNoAttributes())
        fid_order = [f.id() for f in stands_layer.getFeatures(QgsFeatureRequest().setFilterFids(fids).setNoAttributes())]
        raster = QgsRasterLayer(path, key)
        QgsZonalStatistics(subset, raster, "z_", 1, QgsZonalStatistics.Mean).calculateStatistics(None)
        value = {fid: f["z_mean"] for fid, f in zip(fid_order, subset.getFeatures())}
        for fid, i in zip(fids, positions):
            means[key][i] = None if value[fid] in (None, NULL) else float(value[fid])
