# *************************************************************************** #
# Postprocessing: Clip stand shapefile to exact perimeter and fill gaps.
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
import os
import processing
from processing.core.ProcessingConfig import ProcessingConfig
from qgis.core import (QgsFeatureRequest, QgsFeatureSink, QgsGeometry, QgsMemoryProviderUtils, QgsProcessingException,
                       QgsProject, QgsSpatialIndex, QgsVectorFileWriter, QgsVectorLayer, QgsWkbTypes, edit)
from tbk_qgis.tbk.general.tbk_utilities import (delete_shapefile, delete_geopackage, getVectorSaveOptions, delete_fields,
                                               eliminate_selected_polygons)

# Substep narration only (file/console at DEBUG); joins the "Clip to perimeter and eliminate
# gaps" logger stream set up by tool_clip_and_patch.py, the only caller of these functions.
log = logging.getLogger('Clip to perimeter and eliminate gaps')


def clip_to_perimeter(working_root,
                      input_to_clip_path,
                      tmp_output_folder,
                      perimeter,
                      del_tmp=True,
                      context=None,
                      feedback=None):
    log.debug("--------------------------------------------")
    log.debug("START Clip to perimeter...")

    # Clip stand and convert to singlepart
    tmp_stands_clipped_path = os.path.join(tmp_output_folder, "stands_clip_tmp.gpkg")
    clipped = clip_polygons(input_to_clip_path, perimeter, feedback=feedback)
    # context isn't shared in this alg call so that subsequent file deletion of results isn't
    # blocked by QGIS (this OUTPUT is a real file, later delete_shapefile()'d by eliminate_gaps())
    processing.run("native:multiparttosingleparts", {
        'INPUT': clipped,
        'OUTPUT': tmp_stands_clipped_path
    }, feedback=feedback)

    return {"stands_clipped": tmp_stands_clipped_path}


def clip_polygons(input_path, overlay_path, feedback=None):
    """
    Same result as native:clip for polygons. native:clip intersects every polygon at the edge with the whole overlay
    (run time: polygons at the edge x vertices of the perimeter), here only the nearby parts of the overlay are used.
    """
    layer = QgsVectorLayer(input_path, "input", "ogr")
    overlay_layer = QgsVectorLayer(overlay_path, "overlay", "ogr")
    for l in (layer, overlay_layer):
        if not l.isValid():
            raise QgsProcessingException(f"Invalid layer: {l.source()}")
    clip_geometries = [f.geometry() for f in overlay_layer.getFeatures(QgsFeatureRequest().setNoAttributes())
                       if f.hasGeometry()]
    result = QgsMemoryProviderUtils.createMemoryLayer("clipped", layer.fields(), QgsWkbTypes.multiType(layer.wkbType()),
                                                      layer.crs())
    if not clip_geometries:
        return result
    overlay = clip_geometries[0] if len(clip_geometries) == 1 else QgsGeometry.unaryUnion(clip_geometries)
    parts = [g for g in overlay.asGeometryCollection() if g.type() == QgsWkbTypes.PolygonGeometry]
    index = QgsSpatialIndex()
    for i, part in enumerate(parts):
        index.addFeature(i, part.boundingBox())
    engine = QgsGeometry.createGeometryEngine(overlay.constGet())
    engine.prepareGeometry()
    clip_engines = {}  # one conversion of the perimeter parts to GEOS for all polygons at the edge, not one for each

    features = []
    for n, f in enumerate(layer.getFeatures(QgsFeatureRequest().setFilterRect(overlay.boundingBox()))):
        if n % 1000 == 0 and feedback is not None and feedback.isCanceled():
            break
        geom = f.geometry()
        if not f.hasGeometry() or not engine.intersects(geom.constGet()):
            continue
        if not engine.contains(geom.constGet()):
            near = sorted(index.intersects(geom.boundingBox()))
            if len(near) == 1:
                if near[0] not in clip_engines:
                    clip_engines[near[0]] = QgsGeometry.createGeometryEngine(parts[near[0]].constGet())
                clipped = clip_engines[near[0]].intersection(geom.constGet())
                clipped = QgsGeometry() if clipped is None else QgsGeometry(clipped)
            else:
                clipped = QgsGeometry.collectGeometry([parts[i] for i in near]).intersection(geom)
            if QgsWkbTypes.flatType(clipped.wkbType()) in (QgsWkbTypes.Unknown, QgsWkbTypes.GeometryCollection):
                clipped = geom.combine(clipped).difference(geom.symDifference(clipped))
            geom = clipped
        if geom.isNull():
            raise QgsProcessingException(f"Clipping feature {f.id()} failed: {geom.lastError()}")
        if QgsWkbTypes.flatType(geom.wkbType()) == QgsWkbTypes.GeometryCollection:
            geom.convertGeometryCollectionToSubclass(QgsWkbTypes.PolygonGeometry)
        if geom.isEmpty() or geom.type() != QgsWkbTypes.PolygonGeometry:
            continue
        geom.convertToMultiType()
        f.setGeometry(geom)
        features.append(f)
    result.dataProvider().addFeatures(features, QgsFeatureSink.FastInsert)
    return result


def clip_vhm_to_perimeter(working_root, tmp_output_folder, vhm_input, perimeter, vhm_output_name):
    log.debug("--------------------------------------------")
    log.debug("START Clip VHM to perimeter...")

    # Clip to forest mask
    vhm_clipped_path = os.path.join(working_root, vhm_output_name)

    param = {'INPUT': vhm_input, 'MASK': perimeter, 'SOURCE_CRS': None, 'TARGET_CRS': None, 'NODATA': None,
             'ALPHA_BAND': False, 'CROP_TO_CUTLINE': True, 'KEEP_RESOLUTION': False,
             'SET_RESOLUTION': False, 'X_RESOLUTION': 0, 'Y_RESOLUTION': 0, 'MULTITHREADING': False,
             'OPTIONS': '', 'DATA_TYPE': 0,
             'EXTRA': '-multi -wm 5000 -co COMPRESS=LZW -co TILED=YES -co BIGTIFF=YES  -wo \"CUTLINE_ALL_TOUCHED=TRUE\"',
             'OUTPUT': vhm_clipped_path}
    processing.run("gdal:cliprasterbymasklayer", param)

    return vhm_clipped_path


def eliminate_gaps(in_shape_path,
                   output_shape_path,
                   tmp_output_folder,
                   perimeter_shape,
                   del_tmp=True,
                   context=None,
                   feedback=None):
    """
    Align tbk shapefile to perimeter (for example Waldmaske AV).
    Idea: If small gaps remain between a defined perimeter and the
    stands shapefile. They need to be merged with the neighboring stand to
    exactly match the perimeter and therefore remove small gap
    """

    log.debug("--------------------------------------------")
    log.debug("START Eliminate gaps...")

    # File names
    gaps_tmp_path = os.path.join(tmp_output_folder, "gaps_tmp.gpkg")
    gaps_single_tmp_path = os.path.join(tmp_output_folder, "gaps_single_tmp.gpkg")
    union_tmp_path = os.path.join(tmp_output_folder, "stands_gaps_union_tmp.gpkg")

    ########################################
    # Find gaps
    # No shared `context` in this block (feedback alone still gives cancellation): these calls
    # read/write real named files (gaps_tmp_path, gaps_single_tmp_path, union_tmp_path,
    # in_shape_path) that get delete_shapefile()'d by hand below once del_tmp
    # is set, and resolving them through our long-lived workflow context leaves them locked open
    # under Windows until the whole run's context is torn down - the explicit cleanup then fails
    # with "Permission denied" (verified in isolation: same context -> same lock regardless of
    # is_child_algorithm; no shared context -> no lock).
    log.debug("finding gaps...")
    param = {'INPUT': perimeter_shape, 'OVERLAY': in_shape_path, 'OUTPUT': gaps_tmp_path}
    processing.run("native:difference", param, feedback=feedback)

    ########################################
    # Transform gaps to single part
    log.debug("transform gaps to single part")
    param = {'INPUT': gaps_tmp_path, 'OUTPUT': gaps_single_tmp_path}
    processing.run("native:multiparttosingleparts", param, feedback=feedback)

    ########################################
    # Union with stand layer
    # todo remove Union and replace with a different workflow
    log.debug("union gaps with stands...")
    ProcessingConfig.setSettingValue('FILTER_INVALID_GEOMETRIES', 1)
    param = {'INPUT': in_shape_path, 'OVERLAY': gaps_single_tmp_path, 'OVERLAY_FIELDS_PREFIX': '',
             'OUTPUT': union_tmp_path}
    processing.run("native:union", param, feedback=feedback)
    ProcessingConfig.setSettingValue('FILTER_INVALID_GEOMETRIES', 2)

    ########################################
    # Eliminate gaps
    log.debug("eliminate gaps...")
    expression = 'ID IS NULL AND to_int(area($geometry))>0'

    union_layer = QgsVectorLayer(union_tmp_path, "union_tmp", "ogr")
    union_layer.selectByExpression(expression)

    without_gaps = eliminate_selected_polygons(union_layer, feedback)

    ctc = QgsProject.instance().transformContext()
    QgsVectorFileWriter.writeAsVectorFormatV3(
        without_gaps, output_shape_path, ctc,
        getVectorSaveOptions('GPKG', 'utf-8'))

    ########################################
    # Delete gaps not possible to eliminate
    log.debug("delete remaining gaps completely...")
    expression = 'ID IS NULL OR to_int(area($geometry))=0'

    # Delete Fields and keep only major ones
    fields_to_delete = ["ID_2", "GRIDCODE", "FID_stands", "FID_gaps_s", "Id_1", "ORIG_FID"]
    fields_to_keep = ["OBJECTID", "area_m2", "hmax_eff", "hp80", "FID_orig", "ID", "hmax", "hdom", "type"]

    out_layer = QgsVectorLayer(output_shape_path, "union_tmp", "ogr")
    prov = out_layer.dataProvider()
    for field in prov.fields():
        if field.name() not in fields_to_keep:
            fields_to_delete.append(field.name())

    # Eliminating a gap into a neighbour that touches it only along a line can yield a
    # GeometryCollection (polygon + linestring). GPKG accepts it, but subsequent steps (merge
    # similar neighbours) fail on it -> keep only polygon parts (empty results are deleted below).
    fixed_geoms = {}
    for feat in out_layer.getFeatures():
        geom = feat.geometry()
        if QgsWkbTypes.flatType(geom.wkbType()) == QgsWkbTypes.GeometryCollection:
            geom.convertGeometryCollectionToSubclass(QgsWkbTypes.PolygonGeometry)
            geom.convertToMultiType()
            log.debug(f"FID {feat.id()}: GeometryCollection reduced to polygon parts (area {geom.area():.0f} m2)")
            fixed_geoms[feat.id()] = geom
    if fixed_geoms:
        prov.changeGeometryValues(fixed_geoms)

    out_layer.selectByExpression(expression)
    if len(out_layer.selectedFeatureIds()) > 0:
        with edit(out_layer):
            out_layer.deleteSelectedFeatures()

    # Delete fields
    delete_fields(out_layer, fields_to_delete)

    log.debug("DONE!")

    # Delete layers
    if del_tmp:
        delete_shapefile(gaps_single_tmp_path)
        delete_shapefile(gaps_tmp_path)
        delete_shapefile(union_tmp_path)
        delete_shapefile(in_shape_path)

    return {"stands_clipped_no_gaps": output_shape_path, }