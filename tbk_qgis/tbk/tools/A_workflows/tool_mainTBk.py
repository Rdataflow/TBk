# todo: set header

import processing
import logging
import traceback
from collections import ChainMap
from osgeo import ogr, gdal

from qgis.PyQt.QtGui import QTransform
from qgis.PyQt.QtWidgets import QApplication
from qgis._core import QgsProcessingFeatureSourceDefinition, QgsFeatureRequest, QgsVectorLayer, QgsVectorFileWriter, \
    QgsFeature, QgsProject, QgsProcessingException, QgsProcessingParameterBoolean, \
    QgsProcessingMultiStepFeedback, QgsProcessingParameterField, QgsWkbTypes, QgsProcessingParameterNumber, \
    QgsApplication, QgsProcessingUtils

from tbk_qgis.tbk.general.memory_utility import free_memory_mb, release_unused_layers
from tbk_qgis.tbk.general.tbk_utilities import (getVectorSaveOptions, dict_diff, finalize_TBk, SubprocessTimer,
                                                write_tbk_gpkg_metadata, raster_window_vrt, embed_tbk_styles,
                                                TBK_STAND_MAP_STYLES, TBK_LOCAL_DENSITY_STYLES)
from tbk_qgis.tbk.general.persistence_utility import (read_dict_from_toml_file, write_dict_to_toml_file)
from tbk_qgis.tbk.general.qgis_processing_utility import QgsUtility
from tbk_qgis.tbk.tools.A_workflows.tbk_qgis_processing_algorithm_toolsA import TBkProcessingAlgorithmToolA
from tbk_qgis.tbk.tools.C_stand_delineation.tool_stand_delineation_algorithm import TBkStandDelineationAlgorithm
from tbk_qgis.tbk.tools.C_stand_delineation.tool_simplify_and_clean import TBkSimplifyAndCleanAlgorithm
from tbk_qgis.tbk.tools.D_postproc_geom.tool_merge_similar_neighbours import \
    TBkMergeSimilarNeighboursAlgorithm
from tbk_qgis.tbk.tools.D_postproc_geom.tool_clip_and_patch import TBkClipToPerimeterAndEliminateGapsAlgorithm
from tbk_qgis.tbk.tools.E_postproc_attributes.tool_calc_crown_coverage import \
    TBkCalculateCrownCoverageAlgorithm
from tbk_qgis.tbk.tools.E_postproc_attributes.tool_add_coniferous_proportion import \
    TBkAddConiferousProportionAlgorithm
from tbk_qgis.tbk.tools.E_postproc_attributes.tool_append_attributes import TBkAppendStandAttributesAlgorithm
from tbk_qgis.tbk.tools.E_postproc_attributes.estimate_hdom_existing_stands import estimate_hdom_existing_stands
from tbk_qgis.tbk.tools.G_utility.tool_hdom_vhm_diff import TBkPostprocessHdomDiff
from tbk_qgis.tbk.tools.G_utility.tool_create_TBk_project import TBkCreateProject

import gc
import json
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import timedelta
ogr.UseExceptions()  # To avoid warnings, though this isn't necessary in future versions.


class TBkAlgorithmMainWorkflow(TBkProcessingAlgorithmToolA):
    """
    Generate BK: the complete TBk workflow, for the whole perimeter or per region (fieldname_region).
    """
    REQUIRED_GRASS_ALGORITHMS = ("v.generalize",)

    # array containing the algorithms to use
    algorithms = [
        TBkStandDelineationAlgorithm(),
        TBkSimplifyAndCleanAlgorithm(),
        TBkMergeSimilarNeighboursAlgorithm(),
        TBkClipToPerimeterAndEliminateGapsAlgorithm(),
        TBkCalculateCrownCoverageAlgorithm(),
        TBkAddConiferousProportionAlgorithm(),
        TBkAppendStandAttributesAlgorithm()
    ]

    # input order in the dialog (as in the core plugin, tbk_qgis_core). Only affects this workflow, the
    # tools above keep their own order. New parameters work without an entry here (shown at the end).
    PARAMETER_ORDER = [
        'config_file',
        'vhm_10m', 'vhm_150cm', 'coniferous_raster', 'coniferous_raster_for_classification',
        'perimeter', 'fieldname_region',
        'output_root', 'calc_local_density',
        # advanced
        'n_workers', 'simplify_small_regions', 'thresh_small_region',
        'vegZoneDefault', 'vegZoneLayer', 'vegZoneLayerField',
        'forestSiteDefault', 'forestSiteLayer', 'forestSiteLayerField',
        'create_subdir_time', 'logfile_name', 'description',
        'min_tol', 'max_tol', 'min_corr', 'max_corr',
        'min_valid_cells', 'min_cells_per_stand', 'min_cells_per_pure_stand',
        'vhm_min_height', 'vhm_max_height',
        'simplification_tolerance', 'smoothing', 'min_area_m2',
        'similar_neighbours_min_area', 'similar_neighbours_hdom_diff_rel',
        'calc_mixture_for_main_layer', 'calc_hdom_diff', 'fast_buffer_smoothing',
        'gdal_create_options', 'del_tmp',
    ]

    def initAlgorithm(self, config=None):
        """
        Here we define the inputs and output of the algorithm, along with some other properties.
        """
        params = []

        # Initialisation config used to adapt the output root UI description
        init_config = {
            # Indicates the tool is running in a standalone or modularized context in the initAlgorithm() method
            'is_standalone_context': False,
        }
        params = []

        # init all used algorithm and add their parameters to parameters list
        for alg in self.algorithms:
            alg.initAlgorithm(init_config)
            alg_params = alg.parameterDefinitions()
            alg_params_dict = {p.name(): p for p in alg_params}
            params.append(alg_params_dict)

        # parameters chain map used as a simple way to avoid duplicate parameter
        params_chain = ChainMap(*params)
        unique_param_definitions = list(params_chain.values())
        for param in unique_param_definitions:
            if param.name() != 'working_root':
                self.addParameter(param.clone())

        self.addParameter(
            QgsProcessingParameterField('fieldname_region',
                                        'Region field in the perimeter layer: each region is processed separately'
                                        '\n(leave empty to process the whole perimeter at once)',
                                        type=QgsProcessingParameterField.Any,
                                        parentLayerParameterName='perimeter', allowMultiple=False,
                                        optional=True))

        parameter = QgsProcessingParameterBoolean('create_subdir_time', "Create subfolder with timestamp",
                                                  defaultValue=True)
        self._add_advanced_parameter(parameter)

        parameter = QgsProcessingParameterBoolean('calc_local_density', "Calculate local densities (can take a while)",
                                                  defaultValue=True)
        self.addParameter(parameter)

        parameter = QgsProcessingParameterBoolean('fast_buffer_smoothing',
                                                  "Local densities: fast buffer smoothing (3 to 6 times as fast, "
                                                  "results differ slightly)",
                                                  defaultValue=False)
        self._add_advanced_parameter(parameter)

        parameter = QgsProcessingParameterBoolean('calc_hdom_diff',
                                                  "Calculate hdom/VHM difference raster (diff_hdom_vhm) and "
                                                  "VHM 10m label points",
                                                  defaultValue=True)
        self._add_advanced_parameter(parameter)

        parameter = QgsProcessingParameterBoolean('simplify_small_regions',
                                                  "Treat small regions as a single stand (faster)",
                                                  defaultValue=False)
        parameter.setHelp("Regions below the area threshold skip the stand delineation: the whole region becomes "
                          "one stand, with an estimated hdom and the highest VHM 10m pixel as hmax.")
        self._add_advanced_parameter(parameter)

        parameter = QgsProcessingParameterNumber('thresh_small_region',
                                                 "Area threshold for small regions [m2]",
                                                 type=QgsProcessingParameterNumber.Double,
                                                 defaultValue=1000.0, minValue=0.0)
        self._add_advanced_parameter(parameter)

        parameter = QgsProcessingParameterNumber('n_workers',
                                                 "Number of regions processed in parallel"
                                                 "\n(each needs RAM for its region, see help)",
                                                 type=QgsProcessingParameterNumber.Integer,
                                                 defaultValue=1, minValue=1)
        parameter.setHelp("1 = all regions one after the other in this process. With more workers, each "
                          "region runs in its own background process (log: regions/<region>/region_worker.log); "
                          "a failed region does not stop the others and is listed at the end. Each worker "
                          "needs the RAM of its region, large regions several GB: a PC with 32 GB RAM "
                          "managed 4 workers only just on CH-wide data. Start low and watch the memory.")
        self._add_advanced_parameter(parameter)

        self._sort_parameters(self.PARAMETER_ORDER)

    def processAlgorithm(self, parameters, context, feedback):
        """
        Here is where the processing itself takes place.
        """
        try:
            return self._processAlgorithm(parameters, context, feedback)
        except Exception:
            if feedback.isCanceled():
                # after a cancel the running step stops or fails on incomplete data: no error
                feedback.pushInfo("Cancelled. Run the tool again with the same output folder to resume.")
                return {}
            # Many child steps only report progress via print()/logging, which can be silently
            # invisible depending on QGIS version/session state (GitHub issue #5/#6). Make sure
            # a failure always surfaces its real traceback in the Processing log, not just a bare
            # "Execution failed".
            feedback.reportError(traceback.format_exc(), fatalError=True)
            raise

    def _processAlgorithm(self, parameters, context, feedback):
        # --- OVERWRITE FLAG for testing/debugging

        overwrite = False
        # overwrite = True
        # --- Setup parameters/config, dir and logging

        # read configuration file path
        config_path = parameters['config_file']
        if config_path:
            # Set input parameters from config file
            try:
                config = read_dict_from_toml_file(config_path)
                # compare config file parameters and tool parameters
                only_different = True
                print(f'\n------ Compare tool parameters / config -------')
                if only_different: print(f'------ show only different entries -------')
                for key, value in parameters.items():
                    try:
                        config_value = config[key]

                        # Only print if values are different (or print everything if only_different is False)
                        if only_different and value == config_value:
                            continue  # Skip if values are the same and only_different is True

                        # Convert both values to strings for length comparison
                        value_str = str(value)
                        config_value_str = str(config_value)

                        # If both string representations are shorter than 10, print side-by-side
                        if len(value_str) < 10 and len(config_value_str) < 10:
                            print(f"{key}: {value_str} || {config_value_str}")
                        else:
                            print(f"{key}:\n\t{value_str}\n\t{config_value_str}")
                    except KeyError:
                        # Skip keys not present in config
                        continue

                parameters_backup = parameters.copy()
                config_removed, config_added, config_changed = dict_diff(parameters, config)

                # apply config_file to parameters (overwrite values in parameters if they have an entry in config_file values)
                parameters.update(config)
                feedback.pushInfo(f'Read config file: ')
                feedback.pushInfo(f'Parameters overwritten through provided config file:')
                feedback.pushInfo(f'{list(config_changed.keys())}')
                feedback.pushInfo(f'Parameters not contained in config file (using values from tool-dialog/defaults):')
                feedback.pushInfo(f'{list(config_removed.keys())}')
                feedback.pushInfo(f'Unused config file parameters:')
                feedback.pushInfo(f'{list(config_added.keys())}')

                print(f'Read config file: ')
                print(f'Parameters overwritten through provided config file:')
                print(f'{list(config_changed.keys())}')
                print(f'Parameters not contained in config file (using values from tool-dialog/defaults):')
                print(f'{list(config_removed.keys())}')
                print(f'Unused config file parameters:')
                print(f'{list(config_added.keys())}')
            except FileNotFoundError:
                raise QgsProcessingException(f"The configuration file was not found at this location: {config_path}")

        # Handle the working root and temp output folder
        if parameters['create_subdir_time']:
            result_dir = self._get_result_dir(parameters['output_root'])
        else:
            result_dir = parameters['output_root']
        bk_process_dir = self._get_bk_output_dir(result_dir)
        os.makedirs(bk_process_dir, exist_ok=True)

        # Write the resolved workflow parameters (including any config_file overrides applied
        # above, and with layer parameters resolved to their source paths) as a TOML file in
        # the run's bk_process_dir, so the full run - not just individual steps - has a
        # persisted record of what was actually used. Named distinctly from "input_config.txt":
        # without regions, child steps (stand delineation, simplify & clean) share this
        # bk_process_dir and write their own input_config.txt and input_config_simplify.txt into it.
        try:
            write_dict_to_toml_file(self._extract_context_params(parameters, context).__dict__, bk_process_dir,
                                    file_name="workflow_input_config.txt",
                                    header_comment=f"Written by '{self.displayName()}', "
                                                   f"{self._get_version_line(context)}")
        except Exception:
            feedback.pushWarning('The TOML file was not written in the output folder because an error occurred')

        # set logger (log file starts with the run header: versions + effective input parameters)
        self._update_run_header(parameters, context)
        self._configure_logging(bk_process_dir, parameters['logfile_name'], context)
        log = logging.getLogger(self.name())

        # elapsed time helper — timestamps prefixed [W …] distinguish main-workflow
        # log lines from sub-algorithm output (which resets to [0:00:00] at each call)
        start_time = time.time()
        def elapsed():
            return str(timedelta(seconds=round(time.time() - start_time)))
        def wf_log(msg):
            full = f"[W {elapsed()}] {msg}"
            log.info(full)
            feedback.pushInfo(full)

        wf_log("====================================================================")
        wf_log(f"START WORKFLOW: {self.name()}")
        wf_log("====================================================================")

        # *************************************** #
        # --- *  Main Region-wise Processing * ---#
        # *************************************** #
        log.info('TBk Starting Region-wise Processing')

        # --- Prepare looping through regions (load regions, create folder, init arrays, setup feedback)

        # Load the perimeter vector layer from the path stored in parameters
        # to get a usable source path, the param needs to be extracted
        # TODO: this tackles the same issue as the newly implemented QgsUtility.ensure_vector_layer, however can't handle memory layers (parameterAsFeatureSource())... should be handled consistently.
        params = self._extract_context_params(parameters, context)

        # without a region field the whole perimeter is processed at once, directly in result_dir
        # (see the job after the region loop): nothing to split, merge or mosaic
        fieldname_region = parameters.get('fieldname_region')
        has_regions = bool(fieldname_region)
        merge_bk_process = has_regions

        # perimeter_layer = QgsVectorLayer(params.perimeter, "perimeter", "ogr")
        perimeter_layer = QgsUtility.ensure_vector_layer(params.perimeter, context)
        if not perimeter_layer.isValid():
            raise Exception(f"Invalid perimeter layer: {perimeter_layer.source()}")

        if has_regions:
            if perimeter_layer.fields().lookupField(fieldname_region) < 0:
                raise QgsProcessingException(f"Region field '{fieldname_region}' not found in the perimeter layer.")
            num_features = perimeter_layer.featureCount()
            num_regions = len(perimeter_layer.uniqueValues(perimeter_layer.fields().lookupField(fieldname_region)))

            # dissolve by fieldname_region (avoid redundant IDs overwriting each others result when being
            # subsequently processed), only needed if a region has several features
            if num_regions < num_features:
                log.info(f"Loaded perimeter {perimeter_layer.source()}\n Dissolving {num_features} features into "
                         f"{num_regions} regions by {fieldname_region}.")
                perimeter_layer = processing.run("native:dissolve", {
                    'INPUT': perimeter_layer,
                    'FIELD': [fieldname_region],
                    'SEPARATE_DISJOINT': False,
                    'OUTPUT': 'TEMPORARY_OUTPUT'}, context=context, feedback=feedback, is_child_algorithm=True)['OUTPUT']
                # create layer from memory layer ID
                perimeter_layer = QgsUtility.ensure_vector_layer(perimeter_layer, context)
            else:
                log.info(f"Loaded perimeter {perimeter_layer.source()}\n One feature per {fieldname_region}, "
                         f"no dissolve needed.")

            num_regions = perimeter_layer.featureCount()
            log.info(f"Regionwise processing for {num_regions} regions with unique {fieldname_region}.")
            _raise_open_files_limit(num_regions, log, feedback)

            # Create subfolder "regions" within result_dir
            regions_dir = os.path.join(bk_process_dir, 'regions')
            os.makedirs(regions_dir, exist_ok=True)

        # Loop over each feature in the perimeter layer
        log.info(f"Processing single regions")
        # list for storing all results
        regions_stand_map = []

        if merge_bk_process:
            regions_classified_raw = []
            regions_classified_smooth_1 = []
            regions_classified_smooth_2 = []
            regions_stands_highest_tree = []
            regions_stand_boundaries = []
            regions_stands_clipped = []
            regions_stands_merged = []
            regions_stands_simplified = []
            regions_stands_simplified2 = []
            # prefixes for the bk_process debug/troubleshooting merges above - excludes small
            # regions (fast path, see is_small_region), unlike region_ID_prefix below which
            # covers every region and is used for the actual final stand map merge
            bk_process_region_ID_prefix = []

        region_ID_prefix = []
        # per-region stands with DG/NH and region root dirs (for the DG layer mosaic)
        regions_stands_dg_nh = []
        region_root_dirs = []
        regions_diff_hdom_vhm = []

        log.info(f"Sorting with region attribute")
        # create list and sort after attribute region
        # (without geometries: those of all regions need several times the size of the perimeter file, and would stay in
        # memory next to the workers until the end of the run)
        features = list(perimeter_layer.getFeatures(QgsFeatureRequest().setFlags(QgsFeatureRequest.NoGeometry))) \
            if has_regions else []
        features_sorted = sorted(features, key=lambda f: f[fieldname_region])

        # initialize feedback
        # number of total_processing_steps is number of regions + merging (1)
        # + DG mosaic (1) + processing steps (see alg loop after merging) + project (1)
        # + local densities (1 + 1 per region)
        # + last step (so that the second to last step doesn't already show 100%)
        n_regions = len(features_sorted) or 1
        total_processing_steps = n_regions + 1 + 1 + 1 + 1 + 1 + n_regions + 1
        feedback = QgsProcessingMultiStepFeedback(total_processing_steps, feedback)
        processing_step = 0

        # --- -------------------------------- ---#
        # --- Prepare the regions in the main process (folders, perimeter files, result lists); the
        # processing of each region itself runs in _process_region(), serially in this process or,
        # with n_workers > 1, in parallel worker processes (see _run_regions_parallel)
        n_workers = max(1, int(parameters.get('n_workers', 1) or 1))
        region_jobs = []

        # perimeter files, one region after the other in the order of the layer
        region_areas = {}
        for feature in perimeter_layer.getFeatures() if has_regions else []:
            region_name = feature[fieldname_region]
            region_geom = feature.geometry()
            if not region_geom.isGeosValid():
                region_geom = region_geom.makeValid()
            region_areas[region_name] = region_geom.area()
            region_base_data_dir = os.path.join(regions_dir, str(region_name), 'base_data_preprocessed')
            os.makedirs(region_base_data_dir, exist_ok=True)
            output_vector = os.path.join(region_base_data_dir, f'perimeter_{region_name}.gpkg')
            if overwrite or not _step_output_done(output_vector):
                # Delete existing file
                if os.path.exists(output_vector):
                    os.remove(output_vector)

                _write_single_feature_gpkg(perimeter_layer, region_geom, feature.attributes(),
                                           "perimeter", output_vector)
                _mark_step_output_done(output_vector, feedback)
                print(f"Successfully saved perimeter {region_name} to {output_vector}")
        feature = region_geom = None
        release_unused_layers(None, ())

        for i, feature in enumerate(features_sorted, start=1):  # perimeter_layer.getFeatures():
            # --- Create folders for current feature
            region_name = feature[fieldname_region]  # Adjust attribute name if different

            # small-region fast path (GitHub issue: TBk regionwise for Kanton Glarus): regions
            # below thresh_small_region skip the full delineation chain entirely and are
            # attributed as a single stand = the region perimeter itself (see _process_region)
            region_area_m2 = region_areas[region_name]
            is_small_region = parameters.get('simplify_small_regions') and region_area_m2 < parameters['thresh_small_region']

            region_root_dir = os.path.join(regions_dir, str(region_name))
            region_base_data_dir = os.path.join(region_root_dir, 'base_data_preprocessed')
            region_bk_process_dir = os.path.join(region_root_dir, 'bk_process')

            os.makedirs(region_base_data_dir, exist_ok=True)

            # Construct the output path for the vector files (GeoPackage)
            output_vector = os.path.join(region_base_data_dir, f'perimeter_{region_name}.gpkg')
            perimeter_buffered = os.path.join(region_base_data_dir, f'perimeter_{region_name}_buffered.gpkg')

            region_jobs.append({
                'index': i, 'total': len(features_sorted), 'region_name': str(region_name),
                'region_root_dir': region_root_dir, 'perimeter': output_vector,
                'perimeter_buffered': perimeter_buffered, 'is_small_region': bool(is_small_region),
                'region_area_m2': region_area_m2, 'overwrite': overwrite,
                # resolved source paths (layer parameters can be layer IDs in the GUI)
                'vhm_10m_src': params.vhm_10m, 'coniferous_raster_src': params.coniferous_raster,
            })

            # --- Collect regions and ID/name
            regions_stand_map.append(os.path.join(region_bk_process_dir, 'TBk_Bestandeskarte.gpkg'))
            regions_stands_dg_nh.append(os.path.join(region_bk_process_dir, 'stands_dg_nh.gpkg'))
            region_root_dirs.append(region_root_dir)
            # collect bk_process results as well - not available for small regions (fast path
            # skips the delineation chain entirely, so these per-step debug/troubleshooting
            # artifacts are never produced); bk_process_region_ID_prefix tracks only the
            # regions actually contributing to these lists, kept aligned by appending in lockstep
            if merge_bk_process and not is_small_region:
                # add alg outputs
                regions_stand_boundaries.append(os.path.join(region_bk_process_dir, "stand_boundaries.gpkg"))
                regions_stands_merged.append(os.path.join(region_bk_process_dir, "stands_merged.gpkg"))
                regions_stands_clipped.append(os.path.join(region_bk_process_dir, "stands_clipped.gpkg"))
                regions_stands_simplified.append(os.path.join(region_bk_process_dir, "stands_simplified.gpkg"))

                regions_classified_raw.append(
                    os.path.join(region_root_dir, 'bk_process', 'classified_raw.tif'))
                regions_classified_smooth_1.append(
                    os.path.join(region_root_dir, 'bk_process', 'classified_smooth_1.tif'))
                regions_classified_smooth_2.append(
                    os.path.join(region_root_dir, 'bk_process', 'classified_smooth_2.tif'))
                regions_stands_highest_tree.append(
                    os.path.join(region_root_dir, 'bk_process', 'stands_highest_tree.gpkg'))
                bk_process_region_ID_prefix.append(feature[fieldname_region])

            region_ID_prefix.append(feature[fieldname_region])

        if not has_regions:
            region_jobs.append({
                'index': 1, 'total': 1, 'region_name': 'whole perimeter', 'whole_perimeter': True,
                'region_root_dir': result_dir, 'is_small_region': False, 'overwrite': overwrite,
                'vhm_10m_src': params.vhm_10m,
            })

        # The perimeter is not needed any more: close it and give back its memory
        perimeter_layer = features = feature = None
        release_unused_layers(None, ())

        # --- Process the regions
        if n_workers > 1 and len(region_jobs) > 1:
            wf_log(f"Processing {len(region_jobs)} regions with {n_workers} parallel worker processes")
            # parameters for the workers: layer parameters as resolved source paths (JSON file)
            worker_parameters = dict(parameters)
            worker_parameters.update(params.__dict__)
            for job in region_jobs:
                job['memory_mb'] = _worker_memory_mb(job['region_area_m2'], params.vhm_150cm,
                                                     REGION_MEMORY_BASE_MB, REGION_MEMORY_BYTES_PER_PIXEL)
            failed = _run_regions_parallel(region_jobs, worker_parameters, n_workers, feedback, wf_log,
                                           step_offset=processing_step)
            if failed is None:  # cancelled
                return {}
            processing_step = processing_step + len(region_jobs)
            if failed:
                raise QgsProcessingException(
                    f"{len(failed)} of {len(region_jobs)} regions failed: {[name for name, _ in failed]}. "
                    f"See the worker logs: {[log_path for _, log_path in failed]}. The other regions are "
                    f"complete; run the tool again with the same output folder to resume.")
        else:
            for job in region_jobs:
                region_name, i = job['region_name'], job['index']
                region_start = time.time()

                # progress info
                processing_step = processing_step + 1
                feedback.setCurrentStep(processing_step)
                feedback.setProgressText("\n")  # insert processing log space
                feedback.setProgressText(f"Process region {region_name} :: ({i:>2} / {n_regions})")
                if feedback.isCanceled():
                    return {}

                # region-scoped, indented sub-timeline: [R …] resets to 0:00:00 for each region,
                # distinguishing it from the workflow's own [W …] timeline and other regions' output
                wf_log(f"-> Region {region_name} ({i}/{n_regions})")

                def region_line(line):
                    log.info(line)
                    print(line)
                    feedback.pushInfo(line)

                _process_region(job, parameters, context, feedback, region_line)

                region_elapsed = str(timedelta(seconds=round(time.time() - region_start)))
                wf_log(f"<- Region {region_name} ({i}/{n_regions}) done — region: {region_elapsed}, total: {elapsed()}")

                # --- cleanup after each loop iteration
                # Let the UI thread flush before continuing:
                QApplication.processEvents()
                # forces cleanup of unused objects in memory (on Python-level objects)
                gc.collect()

        # per-region hdom/VHM difference rasters (masked to the perimeters) for the mosaic
        if parameters.get('calc_hdom_diff', True):
            for region_root_dir in region_root_dirs:
                region_diff_perimeter = os.path.join(region_root_dir, "diff_hdom_vhm_perimeter.tif")
                if os.path.exists(region_diff_perimeter):
                    regions_diff_hdom_vhm.append(region_diff_perimeter)
        # --- -------------------------------- ---#

        # --- Merge stand map

        # progress info
        feedback.setProgressText("\n\n")  # insert processing log space
        processing_step = processing_step + 1
        feedback.setCurrentStep(processing_step)
        feedback.setProgressText("Merging of regions")
        if feedback.isCanceled():
            return {}
        log.info(f"All {len(region_ID_prefix)} Regions processed: \n{region_ID_prefix}")
        log.info(f"Layer results per region: \n{regions_stand_map}")

        # Merges of the region results, all independent of each other: each one is a job, in parallel with n_workers > 1.
        # The region stand maps already carry DG/NH and the vegetation zone (computed per region).
        # (without regions, _process_region already wrote the outputs there)
        dg_dir = self._get_dg_output_dir(result_dir)
        merge_jobs = []

        def add_merge_job(kind, sources, output, **options):
            if overwrite or not _step_output_done(output):
                merge_jobs.append(dict(options, task='merge', kind=kind, sources=sources, output=output,
                                       tmp_dir=bk_process_dir))
            else:
                print(f"Skipped merge of {os.path.basename(output)}, file already exists (overwrite = False)")

        if has_regions:
            add_merge_job('stands', [os.path.join(r, 'bk_process', 'stands_dg_nh_vegZone.gpkg') for r in region_root_dirs],
                          os.path.join(bk_process_dir, 'stands_dg_nh_vegZone.gpkg'), prefixes=region_ID_prefix)
            add_merge_job('stands', regions_stands_dg_nh, os.path.join(bk_process_dir, 'stands_dg_nh.gpkg'),
                          prefixes=region_ID_prefix)
        if merge_bk_process and bk_process_region_ID_prefix:
            # bk_process_region_ID_prefix, not region_ID_prefix: these debug/troubleshooting lists never include small
            # regions (fast path skips the delineation chain that produces them), so it must stay aligned with their
            # (shorter) length instead of all regions
            for name, sources in {'stand_boundaries': regions_stand_boundaries,
                                  'stands_merged': regions_stands_merged,
                                  'stands_clipped': regions_stands_clipped,
                                  'stands_simplified': regions_stands_simplified,
                                  'stands_highest_tree': regions_stands_highest_tree}.items():
                add_merge_job('stands', sources, os.path.join(bk_process_dir, f'{name}.gpkg'),
                              prefixes=bk_process_region_ID_prefix)
            for name, sources in {'classified_raw': regions_classified_raw,
                                  'classified_smooth_1': regions_classified_smooth_1,
                                  'classified_smooth_2': regions_classified_smooth_2}.items():
                add_merge_job('mosaic', sources, os.path.join(bk_process_dir, f'{name}.tif'), nodata=0,
                              create_options=[o for o in parameters['gdal_create_options'].split('|') if o],
                              output_type=gdal.GDT_Int32)
        # per-region DG layers and hdom/VHM difference rasters (each masked to its own perimeter): into
        # result_dir/dg_layers and bk_process/diff_hdom_vhm.tif, where the following tools and TBkCreateProject expect them
        for dg_file in DG_LAYER_FILES if has_regions else []:
            add_merge_job('mosaic', [os.path.join(r, 'dg_layers_perimeter', dg_file) for r in region_root_dirs],
                          os.path.join(dg_dir, dg_file), nodata=DG_NODATA)
        if parameters.get('calc_hdom_diff', True) and regions_diff_hdom_vhm:
            add_merge_job('mosaic', regions_diff_hdom_vhm, os.path.join(bk_process_dir, "diff_hdom_vhm.tif"),
                          nodata=DIFF_NODATA)
        if merge_jobs:
            wf_log(f"-> merge region results ({len(merge_jobs)} outputs)")
            step_start = time.time()
            if not _run_merges(merge_jobs, bk_process_dir, n_workers, context, feedback, wf_log, processing_step):
                return {}
            wf_log(f"<- merge region results done ({str(timedelta(seconds=round(time.time() - step_start)))})")
        processing_step = processing_step + 1
        feedback.setCurrentStep(processing_step)

        # --- VHM 10m label points of all regions as one layer (bk_process/VHM_10m_points.vrt, where
        # TBkCreateProject expects it)
        if has_regions:
            _write_label_points_vrt(
                [os.path.join(r, 'base_data_preprocessed', REGION_LABEL_POINTS) for r in region_root_dirs],
                os.path.join(bk_process_dir, "VHM_10m_points.vrt"))

        # *************************************** #
        # ---   ***  TBk Attributierung    *** ---#
        # *************************************** #

        # prepare parameters for running multiple tbk algorithms
        parameters["result_dir"] = result_dir
        parameters["working_dir"] = bk_process_dir

        # set outputs of the individual tools (for toolchain)
        # (crown coverage and coniferous proportion ran per region, see region loop)
        parameters['dg_layer'] = os.path.join(parameters["result_dir"], "dg_layers", "dg_layer.tif")  # DG mosaic
        parameters['stands_dg_nh'] = os.path.join(parameters["working_dir"],
                                                  "stands_dg_nh.gpkg")  # merged regions > in add_attributes
        parameters["input_to_attribute"] = parameters['stands_dg_nh']  # > in add_attributes
        parameters['stands_dg_nh_vegZone'] = os.path.join(parameters["working_dir"],
                                                          "stands_dg_nh_vegZone.gpkg")  # out add_attributes

        # (hdom diff ran per region, see region loop; mosaic in working_dir/diff_hdom_vhm.tif)

        parameters['final_stand_map'] = os.path.join(parameters["result_dir"],
                                                     'TBk_Bestandeskarte.gpkg')  # out finalize


        # --- run remaining algorithms (skip if output exists and overwrite = False)
        # (with regions, the attributes were appended per region, see _process_region)
        attribution_algs_and_outputs = [] if has_regions else [
            (TBkAppendStandAttributesAlgorithm(), parameters['stands_dg_nh_vegZone']),
            # TBkCreateProject runs after finalize (below), so it can copy the stand map's metadata
            # cleanup tool is not included as the region maps are already cleaned up
        ]

        for alg, skip_output in attribution_algs_and_outputs:
            # progress info (no setProgressText() here - it echoes into the Processing log as
            # a bare duplicate of the wf_log "-> alg.name()" line right below it)
            processing_step = processing_step + 1
            feedback.setCurrentStep(processing_step)
            if feedback.isCanceled():
                return {}
            if not overwrite and skip_output and _step_output_done(skip_output):
                print(f"Skipped {alg.name()}, output already exists (overwrite = False)")
                feedback.pushInfo(f"Skipped {alg.name()}, output already exists (overwrite = False)")
                continue
            wf_log(f"-> {alg.name()}")
            alg_start = time.time()
            result = processing.run(alg, parameters, context=context, feedback=feedback, is_child_algorithm=True)
            if skip_output:
                _mark_step_output_done(skip_output, feedback)
            alg_elapsed = str(timedelta(seconds=round(time.time() - alg_start)))
            wf_log(f"<- {alg.name()} done ({alg_elapsed})")

        print("\n--------------------------------------------")
        print("\n--- Final cleanup and appends ---")
        feedback.pushInfo("\n--------------------------------------------")
        feedback.pushInfo("\n--- Final cleanup and appends ---")
        if overwrite or not _step_output_done(parameters['final_stand_map']):
            if os.path.exists(parameters['final_stand_map']):
                os.remove(parameters['final_stand_map'])
            layers_before = set(context.temporaryLayerStore().mapLayers())
            finalize_TBk(parameters['stands_dg_nh_vegZone'], parameters['final_stand_map'],
                        context=context, feedback=feedback)
            # its intermediate copies of the stand map would stay in memory (several GB for all regions of a large run)
            # until the end of the run, which leaves less memory for the local density workers
            release_unused_layers(context, layers_before)
            write_tbk_gpkg_metadata(parameters['final_stand_map'], self._get_version_line(context),
                                    self.displayName(), os.path.join(bk_process_dir, 'workflow_input_config.txt'),
                                    feedback)
            _mark_step_output_done(parameters['final_stand_map'], feedback)
        else:
            print(f"Skipped final cleanup, output already exists (overwrite = False)")
            feedback.pushInfo(f"Skipped final cleanup, output already exists (overwrite = False)")
        print("--------------------------------------------")
        feedback.pushInfo("--------------------------------------------")

        # --- create QGIS project (after finalize, see attribution_algs_and_outputs above)
        processing_step = processing_step + 1
        feedback.setCurrentStep(processing_step)
        if feedback.isCanceled():
            return {}
        project_output = os.path.join(parameters["result_dir"], 'TBk_Project.qgz')
        project_alg = TBkCreateProject()
        if not overwrite and _step_output_done(project_output):
            feedback.pushInfo(f"Skipped {project_alg.name()}, output already exists (overwrite = False)")
        else:
            wf_log(f"-> {project_alg.name()}")
            alg_start = time.time()
            processing.run(project_alg, parameters, context=context, feedback=feedback, is_child_algorithm=True)
            _mark_step_output_done(project_output, feedback)
            wf_log(f"<- {project_alg.name()} done ({str(timedelta(seconds=round(time.time() - alg_start)))})")

        # progress info
        processing_step = processing_step + 1
        feedback.setCurrentStep(processing_step)
        feedback.setProgressText("Calculate local densities (can take a while)")
        if feedback.isCanceled():
            return {}

        ld_parameters = dict(LOCAL_DENSITY_PARAMETERS,
                             fast_buffer_smoothing=bool(parameters.get('fast_buffer_smoothing', False)))
        if parameters['calc_local_density'] and not has_regions:
            # whole map at once (without .done marker check: last step of the run)
            wf_log("-> local density")
            ld_start = time.time()
            processing.run("TBk:TBk postprocess local density", dict(
                ld_parameters, path_tbk_input=result_dir, mg_use=bool(params.coniferous_raster),
                mg_input=params.coniferous_raster, embed_styles=True),
                context=context, feedback=feedback, is_child_algorithm=True)
            if feedback.isCanceled():
                return {}
            wf_log(f"<- local density done ({str(timedelta(seconds=round(time.time() - ld_start)))})")
        elif parameters['calc_local_density']:
            # per region (on a window of the DG mosaic around the region's stands, see
            # _process_region_local_density), serially or in parallel worker processes, then merged
            local_density_dir = os.path.join(result_dir, "local_densities")
            local_density_output = os.path.join(local_density_dir, "TBk_local_densities.gpkg")
            if overwrite or not _step_output_done(local_density_output):
                wf_log("-> local density (per region)")
                ld_start = time.time()
                _index_field(parameters['final_stand_map'], 'div_id', wf_log)
                ld_jobs = [{
                    'task': 'local_density', 'index': job['index'], 'total': job['total'],
                    'region_name': job['region_name'], 'region_root_dir': job['region_root_dir'],
                    'region_area_m2': job['region_area_m2'], 'overwrite': overwrite,
                    'final_stand_map': parameters['final_stand_map'], 'dg_dir': dg_dir,
                    'mg_src': params.coniferous_raster, 'ld_parameters': ld_parameters,
                    'memory_mb': _worker_memory_mb(
                        job['region_area_m2'], os.path.join(dg_dir, DG_LAYER_FILES[0]),
                        LOCAL_DENSITY_MEMORY_BASE_MB,
                        LOCAL_DENSITY_MEMORY_BYTES_PER_PIXEL_FAST if ld_parameters['fast_buffer_smoothing']
                        else LOCAL_DENSITY_MEMORY_BYTES_PER_PIXEL),
                } for job in region_jobs]
                if n_workers > 1 and len(ld_jobs) > 1:
                    failed = _run_regions_parallel(ld_jobs, {}, n_workers, feedback, wf_log,
                                                   step_offset=processing_step)
                    if failed is None:  # cancelled
                        return {}
                    if failed:
                        raise QgsProcessingException(
                            f"Local density failed for {len(failed)} of {len(ld_jobs)} regions: "
                            f"{[name for name, _ in failed]}. See the worker logs: "
                            f"{[log_path for _, log_path in failed]}. Run the tool again with the same "
                            f"output folder to resume.")
                else:
                    for ld_job in ld_jobs:
                        feedback.setCurrentStep(processing_step + ld_job['index'])
                        if feedback.isCanceled():
                            return {}
                        wf_log(f"-> local density region {ld_job['region_name']} "
                               f"({ld_job['index']}/{ld_job['total']})")
                        _process_region_local_density(ld_job, context, feedback, wf_log)
                processing_step = processing_step + len(region_jobs)
                feedback.setCurrentStep(processing_step)
                if not _merge_region_local_densities(ld_jobs, local_density_dir, bk_process_dir, n_workers, context,
                                                     feedback, wf_log, processing_step):
                    return {}
                _mark_step_output_done(local_density_output, feedback)
                ld_elapsed = str(timedelta(seconds=round(time.time() - ld_start)))
                wf_log(f"<- local density done ({ld_elapsed})")
            else:
                wf_log(f"Skipped local density, output already exists (overwrite = False)")
        else:
            wf_log("Skipped local density (calc_local_density = False)")

        # Run finished successfully end-to-end: the .done markers used to resume an
        # interrupted run have no further purpose and would otherwise clutter the
        # deliverable (some sit right next to TBk_Bestandeskarte.gpkg/TBk_Project.qgz
        # in result_dir). Only reached on full success — a cancelled/failed run must
        # keep them so the next resume attempt can tell what's genuinely done.
        _cleanup_step_markers(result_dir)

        wf_log("====================================================================")
        wf_log(f"FINISHED — total processing time: {elapsed()} (h:min:sec)")
        wf_log("====================================================================")
        results = {'TBk_Bestandeskarte': parameters['final_stand_map']}
        for dg_file in DG_LAYER_FILES:
            key = os.path.splitext(dg_file)[0]
            results['dg_layer_main' if key == 'dg_layer' else key] = os.path.join(dg_dir, dg_file)
        return results

    def createInstance(self):
        """
        Returns a new algorithm instance
        """
        return TBkAlgorithmMainWorkflow()

    def name(self):
        """
        Returns the algorithm name, used for identifying the algorithm. This
        string should be fixed for the algorithm, and must not be localised.
        The name should be unique within each provider. Names should contain
        lowercase alphanumeric characters only and no spaces or other
        formatting characters.
        """
        return 'Generate BK'

    def shortHelpString(self):
        """
        Returns a localised short help string for the algorithm.
        """
        return """<p>Generates a forest stand map (TBk) from a vegetation height model (VHM), for the whole perimeter at once or <b>region by region</b> (select a <i>region field</i> of the perimeter layer).</p>
<p>Steps: stand delineation, simplification, clipping to the perimeter, merging of similar neighbours, crown coverage (DG), coniferous proportion (NH), vegetation zone / forest site, QGIS project.</p>

<h3>Inputs</h3>
<ul>
<li><b>VHM 10m / 150cm, MG 10m / 10m binary</b>: rasters from <i>Prepare VHM and MG</i>. The coniferous rasters (MG) are optional: without them NH stays empty and the development phase (PH_STRUCTURE) uses the thresholds for deciduous stands.</li>
<li><b>Perimeter</b>: forest mask, the stand map is clipped to it.</li>
<li><b>Region field</b> (optional): each unique value, e.g. a forest district, is processed separately and the results are merged. Recommended for large areas (less memory). Stands end at region borders, and their ID starts with the region name.</li>
<li><b>Configuration file</b> (optional, .toml): overwrites the settings of the dialog.</li>
</ul>

<h3>Regions (advanced)</h3>
<ul>
<li><b>Number of regions processed in parallel</b>: faster, but each worker needs the memory of its region. Start low.</li>
<li><b>Treat small regions as a single stand</b>: regions below the area threshold skip the stand delineation.</li>
</ul>

<h3>Outputs</h3>
<ul>
<li><b>TBk_Bestandeskarte.gpkg</b>: stand map with attributes and styles</li>
<li><b>TBk_Project.qgz</b>: QGIS project with all layers</li>
<li><b>dg_layers</b>: crown coverage rasters per layer</li>
<li><b>local_densities</b>: zones of similar density within stands (optional)</li>
<li><b>bk_process</b>: intermediate results and log file (with regions: also one folder per region)</li>
</ul>

<p>A cancelled or failed run can be resumed: set its result folder as output folder and switch off <i>Create subfolder with timestamp</i>.</p>
<p align="right">BFH-HAFL</p>"""


import os
from qgis.core import QgsVectorLayer, QgsVectorFileWriter, QgsProject, QgsFeature, QgsField, NULL, edit, \
    QgsGeometry, QgsMultiPolygon, QgsPolygon, QgsSpatialIndex
from qgis.PyQt.QtCore import QMetaType


def _write_single_feature_gpkg(source_layer, geometry, attributes, layer_name, output_path):
    """
    Write a single feature to a new GeoPackage in one pass.

    Avoids the write-full-layer / reopen / truncate / addFeature pattern, which can
    silently leave an empty file if the reopened GPKG isn't fully committed yet
    (observed on Windows). Raises QgsProcessingException if the write fails or the
    resulting file ends up without the feature, instead of failing silently.
    """
    single_layer = QgsVectorLayer(
        f"{QgsWkbTypes.displayString(source_layer.wkbType())}?crs={source_layer.crs().authid()}",
        layer_name, "memory")
    provider = single_layer.dataProvider()
    provider.addAttributes(source_layer.fields())
    single_layer.updateFields()

    feat = QgsFeature(single_layer.fields())
    feat.setGeometry(geometry)
    feat.setAttributes(attributes)
    if not provider.addFeature(feat):
        raise QgsProcessingException(f"Failed to add feature to in-memory layer for {output_path}")

    options = QgsVectorFileWriter.SaveVectorOptions()
    options.driverName = "GPKG"
    options.fileEncoding = "UTF-8"
    options.layerName = layer_name
    options.actionOnExistingFile = QgsVectorFileWriter.CreateOrOverwriteFile

    write_result = QgsVectorFileWriter.writeAsVectorFormatV3(
        single_layer, output_path, QgsProject.instance().transformContext(), options)
    error, error_msg = write_result[0], write_result[1]
    if error != QgsVectorFileWriter.NoError:
        raise QgsProcessingException(f"Failed to write {output_path}: {error_msg}")

    written_layer = QgsVectorLayer(output_path, layer_name, "ogr")
    if not written_layer.isValid() or written_layer.featureCount() == 0:
        raise QgsProcessingException(f"Wrote {output_path} but it contains no features")


def _buffer_perimeter(geometry, distance, segments):
    """
    Same area as geometry.buffer(distance, segments), for perimeters with thousands of polygons and holes.

    GEOS buffers a multipolygon as a whole, which gets disproportionately slow with the number of rings
    (over a minute for large regions) and dropped whole polygons in one case (JU2, GEOS
    3.12.2). Here each ring is buffered on its own: outer rings grow, holes shrink. A shrunk hole stays
    inside its hole, so no overlay is needed to put a polygon together again. Only buffered polygons that
    touch each other are then merged.
    """
    buffered = []
    for part in geometry.asGeometryCollection():
        polygon = part.constGet()
        if QgsWkbTypes.flatType(part.wkbType()) != QgsWkbTypes.Polygon or polygon.numInteriorRings() == 0:
            buffered.append(part.buffer(distance, segments))  # also lines and points left by makeValid()
            continue
        outer = QgsGeometry(QgsPolygon(polygon.exteriorRing().clone())).buffer(distance, segments)
        result = QgsPolygon(outer.asGeometryCollection()[0].constGet())
        for i in range(polygon.numInteriorRings()):
            hole = QgsGeometry(QgsPolygon(polygon.interiorRing(i).clone())).buffer(-distance, segments)
            for rest in hole.asGeometryCollection():
                if not rest.isEmpty():
                    result.addInteriorRing(rest.constGet().exteriorRing().clone())
        buffered.append(QgsGeometry(result))

    # groups of polygons that touch each other (union-find), starting with the most detailed polygons:
    # their prepared geometry is then used for many comparisons
    index = QgsSpatialIndex()
    for i, polygon in enumerate(buffered):
        index.addFeature(i, polygon.boundingBox())
    group = list(range(len(buffered)))

    def find(i):
        while group[i] != i:
            group[i] = group[group[i]]
            i = group[i]
        return i

    order = sorted(group, key=lambda i: buffered[i].constGet().nCoordinates(), reverse=True)
    rank = {i: k for k, i in enumerate(order)}
    for i in order:
        engine = None
        for j in index.intersects(buffered[i].boundingBox()):
            if rank[j] <= rank[i] or find(i) == find(j):
                continue
            if engine is None:
                engine = QgsGeometry.createGeometryEngine(buffered[i].constGet())
                engine.prepareGeometry()
            if engine.intersects(buffered[j].constGet()):
                group[find(j)] = find(i)

    members = {}
    for i in range(len(buffered)):
        members.setdefault(find(i), []).append(buffered[i])
    result = QgsMultiPolygon()
    for polygons in members.values():
        merged = polygons[0] if len(polygons) == 1 else QgsGeometry.unaryUnion(polygons)
        for polygon in merged.asGeometryCollection():
            if not polygon.isEmpty():
                result.addGeometry(polygon.constGet().clone())
    return QgsGeometry(result)


def _build_small_region_stand_map(perimeter_layer, geom, region_area_m2, vhm_10m, gdal_create_options,
                                  output_path, tmp_output_folder, context, feedback):
    """
    Fast path for small regions (see 'simplify_small_regions' / 'thresh_small_region'): instead
    of running the full stand delineation chain, attributes the whole region perimeter as a
    single stand directly at `output_path` (the region's 'output_stand_map_clean', same as the
    normal per-region cleanup output) with the minimal field set the downstream global
    attribution steps (crown coverage/DG, coniferous proportion/NH, hdom_vhm_diff) need:
    ID, type, area_m2, hmax, hdom (+ hdom_std/hdom_homogeneity/hdom_class as a bonus QA signal).

    - hmax: highest vhm_10m pixel within the region (zonal max, native VHM10m resolution).
    - hdom: VHM10m-percentile method, see estimate_hdom_existing_stands().
    - type: "small_region" - distinct from the main delineation path's "classified" and
      "remainder" (see bk_hafl_ClassificationHelper.getStandType()), so small-region stands
      stay identifiable in the final TBk_Bestandeskarte.gpkg.

    Both are read directly off the un-clipped vhm_10m raster (no per-region raster clip needed -
    the zonal/windowed reads only touch the region's own extent), which is the point of this
    fast path: it skips the buffered-perimeter and raster-clipping steps entirely.
    """
    single_layer = QgsVectorLayer(f"Polygon?crs={perimeter_layer.crs().authid()}",
                                  "small_region_stand", "memory")
    provider = single_layer.dataProvider()
    provider.addAttributes([
        QgsField("ID", QMetaType.Type.Int),
        QgsField("type", QMetaType.Type.QString),
        QgsField("area_m2", QMetaType.Type.Double),
    ])
    single_layer.updateFields()

    feat = QgsFeature(single_layer.fields())
    feat.setGeometry(geom)
    feat.setAttributes([1, "small_region", region_area_m2])
    if not provider.addFeature(feat):
        raise QgsProcessingException(f"Failed to add feature to in-memory small-region layer for {output_path}")

    # hmax: zonal max directly against vhm_10m (native resolution, no resampling)
    alg_output = processing.run("native:zonalstatisticsfb", {
        'INPUT': single_layer, 'INPUT_RASTER': vhm_10m, 'RASTER_BAND': 1,
        'COLUMN_PREFIX': 'hmax_', 'STATISTICS': [6],  # 6 = Max
        'OUTPUT': 'TEMPORARY_OUTPUT'
    }, context=context, feedback=feedback, is_child_algorithm=True)

    processing.run("native:renametablefield", {
        'INPUT': alg_output['OUTPUT'], 'FIELD': 'hmax_max', 'NEW_NAME': 'hmax',
        'OUTPUT': output_path
    }, context=context, feedback=feedback, is_child_algorithm=True)

    # hdom: VHM10m-percentile method (estimate_hdom_existing_stands, GitHub issue #43) - edits
    # output_path in place, adding hdom/hdom_std/hdom_homogeneity/hdom_class fields
    estimate_hdom_existing_stands(output_path, vhm_10m, tmp_output_folder=tmp_output_folder,
                                  gdal_create_options=gdal_create_options,
                                  context=context, feedback=feedback)

    written_layer = QgsVectorLayer(output_path, "small_region_stand", "ogr")
    if not written_layer.isValid() or written_layer.featureCount() == 0:
        raise QgsProcessingException(f"Wrote {output_path} but it contains no features")

    # fallback for genuinely sub-pixel-area regions (seen down to 1e-19 m2 - geometry-cleanup
    # debt from upstream parcel dissolves, not real stand slivers): estimate_hdom_existing_stands()
    # leaves hdom NULL when zero VHM pixel centers fall inside the polygon (its own documented
    # behavior - see its "left NULL" warning), and the zonal-max hmax calc can in principle hit
    # the same "no pixel at all" wall too, even though it wasn't restricted to pixel centers in
    # the cases seen so far. A NULL hdom/hmax then crashes calculate_dg.py (hdom * float) for the
    # whole canton-wide run, not just this one degenerate stand - so default missing values to 0
    # here rather than leave them NULL. Not an estimate (a stand this small has no meaningful
    # height to estimate), just a numeric sentinel that keeps it from blocking every other stand.
    feat = next(written_layer.getFeatures())
    hdom_missing = feat["hdom"] in (None, NULL)
    hmax_missing = feat["hmax"] in (None, NULL)
    if hdom_missing or hmax_missing:
        with edit(written_layer):
            if hdom_missing:
                feat["hdom"] = 0
            if hmax_missing:
                feat["hmax"] = 0
            written_layer.updateFeature(feat)


def _process_region(job, parameters, context, feedback, log_line):
    """
    Processing of one region of «Generate BK» (stand delineation chain or small region fast
    path, crown coverage, coniferous proportion, hdom diff), from the perimeter files prepared by the
    main workflow (job, see region_jobs there). Runs in the main process (n_workers = 1) or in a worker
    process (regionwise_worker.py), so it may only depend on the job, the parameters (JSON-serializable
    in a worker) and the given context/feedback. log_line(str) writes one log line.
    Every step is skipped if its output has a .done marker (resume).
    Without regions (job['whole_perimeter']) the same steps run once on the unclipped inputs, with the outputs
    directly in result_dir.
    """
    overwrite = job['overwrite']
    region_name = job['region_name']
    is_small_region = job['is_small_region']
    whole_perimeter = job.get('whole_perimeter', False)
    region_area_m2 = job.get('region_area_m2')
    region_root_dir = job['region_root_dir']
    region_base_data_dir = os.path.join(region_root_dir, 'base_data_preprocessed')
    region_bk_process_dir = os.path.join(region_root_dir, 'bk_process')
    output_vector = job.get('perimeter')
    perimeter_buffered = job.get('perimeter_buffered')
    region_start = time.time()

    region_indent = '    '
    def region_log(msg):
        log_line(f"{region_indent}{msg}")
    # temporary layers of the caller, kept when a step releases its own
    layers_before = set(context.temporaryLayerStore().mapLayers())

    def region_step(msg):
        region_log(f"[R {str(timedelta(seconds=round(time.time() - region_start)))}] {msg}")
        if msg.startswith("<-"):  # step done: its outputs are files, release its layers and memory
            release_unused_layers(context, layers_before)

    region_log("-------------------------------")
    region_log(f"to {region_root_dir if whole_perimeter else region_base_data_dir}")

    # region perimeter as prepared by the main workflow (crs for the small region fast path)
    if not whole_perimeter:
        perimeter_layer = QgsVectorLayer(output_vector, "perimeter", "ogr")
        if not perimeter_layer.isValid():
            raise QgsProcessingException(f"Invalid region perimeter: {output_vector}")
        region_feature = next(perimeter_layer.getFeatures())
        region_geom = region_feature.geometry()

    # Construct output file path for the clipped rasters
    vhm_10m_clipped = os.path.join(region_base_data_dir, 'VHM_10m.tif')
    mg_10m_clipped = os.path.join(region_base_data_dir, 'MG_10m.tif')

    # small regions skip the buffered perimeter and the raster clipping entirely - only needed as inputs
    # to the stand delineation chain, which the fast path below doesn't run (it reads hmax/hdom straight
    # off the un-clipped VHM_10m instead)
    if not is_small_region and not whole_perimeter:
        # Buffered perimeter, created here and not in the main process: takes seconds for large regions,
        # so the workers do it in parallel
        if overwrite or not _step_output_done(perimeter_buffered):
            if os.path.exists(perimeter_buffered):
                os.remove(perimeter_buffered)
            _write_single_feature_gpkg(perimeter_layer, _buffer_perimeter(region_geom, 11, 5),
                                       region_feature.attributes(), "perimeter_buffered", perimeter_buffered)
            _mark_step_output_done(perimeter_buffered, feedback)
            print(f"Successfully saved buffered perimeter to {perimeter_buffered}")

        print(f"Clipping VHM10m / Coniferous raster with buffered perimeter")

        if overwrite or not _step_output_done(vhm_10m_clipped):
            # Clip VHM with buffered mask
            processing.run("gdal:cliprasterbymasklayer", {
                'INPUT': parameters["vhm_10m"],
                'MASK': perimeter_buffered,
                # 'MASK': buffered_feature_layer,
                'OPTIONS': parameters['gdal_create_options'],
                'OUTPUT': vhm_10m_clipped
            }, context=context, feedback=feedback, is_child_algorithm=True)
            if not os.path.exists(vhm_10m_clipped):
                raise QgsProcessingException(
                    f"Clipping VHM raster for region {region_name} produced no output file "
                    f"({vhm_10m_clipped}). The buffered perimeter mask ({perimeter_buffered}) "
                    f"may be empty or not overlap the input VHM raster.")
            vhm_ds = gdal.Open(vhm_10m_clipped)
            if vhm_ds.GetRasterBand(1).GetMaskBand().ComputeRasterMinMax(False)[1] == 0:
                raise QgsProcessingException(f"The VHM has no data in region {region_name} (only NoData pixels).")
            vhm_ds = None
            _mark_step_output_done(vhm_10m_clipped, feedback)

        # coniferous_raster_for_classification is optional (TBkStandDelineationAlgorithm
        # skips mixture-based classification entirely when it's None) - only clip it per
        # region if a global raster was actually supplied, otherwise gdal:cliprasterbymasklayer
        # fails with "Konnte Quelllayer für INPUT nicht laden: ungültiger Wert" on INPUT=None.
        if parameters["coniferous_raster_for_classification"]:
            if overwrite or not _step_output_done(mg_10m_clipped):
                # Clip Coniferous raster with buffered perimeter
                processing.run("gdal:cliprasterbymasklayer", {
                    'INPUT': parameters["coniferous_raster_for_classification"],
                    'MASK': perimeter_buffered,
                    'OPTIONS': parameters['gdal_create_options'],
                    'OUTPUT': mg_10m_clipped
                }, context=context, feedback=feedback, is_child_algorithm=True)
                if not os.path.exists(mg_10m_clipped):
                    raise QgsProcessingException(
                        f"Clipping coniferous raster for region {region_name} produced no output file "
                        f"({mg_10m_clipped}). The buffered perimeter mask ({perimeter_buffered}) "
                        f"may be empty or not overlap the input raster.")
                _mark_step_output_done(mg_10m_clipped, feedback)

    # --- Configure parameters for region

    # copy parent parameters and adjust only those relevant for the region
    parameters_region = parameters.copy()
    parameters_region["config_file"] = ""

    # region input files (clipped vhm and mg)
    if not whole_perimeter:
        parameters_region["perimeter"] = output_vector
        parameters_region["vhm_10m"] = vhm_10m_clipped
        parameters_region["coniferous_raster_for_classification"] = \
            mg_10m_clipped if parameters["coniferous_raster_for_classification"] else None

    # region outpoot roots
    parameters_region["output_root"] = region_root_dir
    parameters_region["working_root"] = region_root_dir  # the tools add bk_process
    parameters_region["result_dir"] = region_root_dir

    parameters_region['output_stand_boundaries'] = os.path.join(region_bk_process_dir, "stand_boundaries.gpkg")
    parameters_region['h_max_input'] = os.path.join(region_bk_process_dir, "hmax.tif")

    # TODO add input parameters
    # parameters for single steps
    parameters_region["input_to_simplify"] = parameters_region["output_stand_boundaries"]
    parameters_region['stands_highest_tree'] = os.path.join(region_bk_process_dir, "stands_highest_tree.gpkg")
    parameters_region['stands_simplified'] = os.path.join(region_bk_process_dir, "stands_simplified.gpkg")

    parameters_region["input_to_clip"] = parameters_region["stands_simplified"]
    parameters_region['stands_clipped_no_gaps'] = os.path.join(region_bk_process_dir, "stands_clipped.gpkg")

    parameters_region["input_to_merge"] = parameters_region["stands_clipped_no_gaps"]
    parameters_region['stands_merged'] = os.path.join(region_bk_process_dir, "stands_merged.gpkg")

    parameters_region["input_to_clean"] = parameters_region["stands_merged"]
    parameters_region["output_stand_map_clean"] = os.path.join(
        region_bk_process_dir, 'stands_clean.gpkg' if whole_perimeter else 'TBk_Bestandeskarte.gpkg')

    parameters_region['final_stand_map_clean'] = os.path.join(region_bk_process_dir, "TBk_Bestandeskarte.gpkg")

    if is_small_region:
        # --- Small region fast path: attribute the whole region perimeter as a single
        # stand instead of running the full delineation chain (see _build_small_region_stand_map)
        if overwrite or not _step_output_done(parameters_region["output_stand_map_clean"]):
            region_step(f"-> small region fast path (area {region_area_m2:.0f} m2 < "
                       f"thresh_small_region {parameters['thresh_small_region']:.0f} m2)")
            step_start = time.time()
            os.makedirs(region_bk_process_dir, exist_ok=True)
            _build_small_region_stand_map(perimeter_layer, region_geom, region_area_m2,
                                          vhm_10m=parameters["vhm_10m"],
                                          gdal_create_options=parameters['gdal_create_options'],
                                          output_path=parameters_region["output_stand_map_clean"],
                                          tmp_output_folder=region_bk_process_dir,
                                          context=context, feedback=feedback)
            _mark_step_output_done(parameters_region["output_stand_map_clean"], feedback)
            region_step(f"<- small region fast path done ({str(timedelta(seconds=round(time.time() - step_start)))})")
        else:
            region_log(f"Skipped small region fast path, file already exists (overwrite = False)")
    else:
        # --- Run Stand Delineation
        if overwrite or not _step_output_done(parameters_region["output_stand_boundaries"]):
            region_step("-> stand delineation")
            step_start = time.time()
            results_stand_delineation = processing.run(TBkStandDelineationAlgorithm(), parameters_region,
                                                       context=context, feedback=feedback,
                                                       is_child_algorithm=True)
            _mark_step_output_done(parameters_region["output_stand_boundaries"], feedback)
            region_step(f"<- stand delineation done ({str(timedelta(seconds=round(time.time() - step_start)))})")
        else:
            region_log(f"Skipped stand delineation, file already exists (overwrite = False)")

        # --- Simplify and eliminate
        if overwrite or not _step_output_done(parameters_region['stands_simplified']):
            region_step("-> simplify & clean")
            step_start = time.time()
            results_simplify = processing.run(TBkSimplifyAndCleanAlgorithm(), parameters_region,
                                              context=context, feedback=feedback,
                                              is_child_algorithm=True)
            _mark_step_output_done(parameters_region['stands_simplified'], feedback)
            region_step(f"<- simplify & clean done ({str(timedelta(seconds=round(time.time() - step_start)))})")
        else:
            region_log(f"Skipped simplify & clean, file already exists (overwrite = False)")

        # --- Clip & Singlepart
        if overwrite or not _step_output_done(parameters_region["stands_clipped_no_gaps"]):
            region_step("-> clip to perimeter and eliminate gaps")
            step_start = time.time()
            results_clipped = processing.run(TBkClipToPerimeterAndEliminateGapsAlgorithm(), parameters_region,
                                             context=context, feedback=feedback,
                                             is_child_algorithm=True)
            _mark_step_output_done(parameters_region["stands_clipped_no_gaps"], feedback)
            region_step(f"<- clip to perimeter and eliminate gaps done ({str(timedelta(seconds=round(time.time() - step_start)))})")
        else:
            region_log(f"Skipped clip, file already exists (overwrite = False)")

        # --- Merge
        if overwrite or not _step_output_done(parameters_region["stands_merged"]):
            region_step("-> merge similar neighbours")
            step_start = time.time()
            algOutput = processing.run(TBkMergeSimilarNeighboursAlgorithm(), parameters_region,
                                       context=context, feedback=feedback,
                                       is_child_algorithm=True)
            _mark_step_output_done(parameters_region["stands_merged"], feedback)
            region_step(f"<- merge similar neighbours done ({str(timedelta(seconds=round(time.time() - step_start)))})")
        else:
            region_log(f"Skipped merge, file already exists (overwrite = False)")

        # --- Cleanup
        if overwrite or not _step_output_done(parameters_region["output_stand_map_clean"]):
            region_step("-> postprocess cleanup")
            step_start = time.time()
            algOutput = processing.run("TBk:TBk postprocess Cleanup", parameters_region,
                                       context=context, feedback=feedback,
                                       is_child_algorithm=True)
            _mark_step_output_done(parameters_region["output_stand_map_clean"], feedback)
            region_step(f"<- postprocess cleanup done ({str(timedelta(seconds=round(time.time() - step_start)))})")
        else:
            region_log(f"Skipped cleanup, file already exists (overwrite = False)")

    # --- Crown coverage (DG) and coniferous proportion (NH) per region
    # (not once on the merged stand map: there both would work on the full extent of
    # vhm_150cm/the DG layers, hours to days for a CH-wide VHM). calculate_dg() limits its
    # work area to the region's stands itself, so vhm_150cm needs no per-region clip.
    region_dg_dir = os.path.join(region_root_dir, 'dg_layers')
    region_dg_perimeter_dir = os.path.join(region_root_dir, 'dg_layers_perimeter')
    parameters_region['stands_clipped_no_gaps'] = parameters_region["output_stand_map_clean"]
    parameters_region['stands_dg'] = os.path.join(region_bk_process_dir, "stands_dg.gpkg")
    parameters_region['dg_layer'] = os.path.join(region_dg_dir, "dg_layer.tif")
    # the DG layers of a region are only used at its stands (without regions they are a result)
    parameters_region['dg_skip_empty_areas'] = not whole_perimeter
    parameters_region['stands_dg_nh'] = os.path.join(region_bk_process_dir, "stands_dg_nh.gpkg")

    if overwrite or not _step_output_done(parameters_region['stands_dg']):
        region_step("-> crown coverage")
        step_start = time.time()
        processing.run(TBkCalculateCrownCoverageAlgorithm(), parameters_region,
                       context=context, feedback=feedback, is_child_algorithm=True)
        _mark_step_output_done(parameters_region['stands_dg'], feedback)
        region_step(f"<- crown coverage done ({str(timedelta(seconds=round(time.time() - step_start)))})")
    else:
        region_log(f"Skipped crown coverage, file already exists (overwrite = False)")

    # DG layers outside the region's own stands are meaningless (threshold 0 there, i.e.
    # every vegetation pixel in the buffer counts as covered): keep only pixels whose
    # center lies in the (unbuffered) region perimeter for the mosaic, so they don't
    # overwrite the neighbouring regions
    if not whole_perimeter and (
            overwrite or not _step_output_done(os.path.join(region_dg_perimeter_dir, DG_LAYER_FILES[0]))):
        _mask_dg_layers_to_perimeter(region_dg_dir, output_vector, region_dg_perimeter_dir)
        _mark_step_output_done(os.path.join(region_dg_perimeter_dir, DG_LAYER_FILES[0]), feedback)

    # coniferous raster: only the region's window (VRT, grid of the source raster kept),
    # add_coniferous_proportion() otherwise aggregates over the source raster's full extent
    if job.get('coniferous_raster_src'):
        bb = region_geom.boundingBox()
        parameters_region['coniferous_raster'] = raster_window_vrt(
            job['coniferous_raster_src'], (bb.xMinimum(), bb.yMinimum(), bb.xMaximum(), bb.yMaximum()),
            os.path.join(region_base_data_dir, 'MG_window.vrt'), buffer=50)
    if overwrite or not _step_output_done(parameters_region['stands_dg_nh']):
        region_step("-> coniferous proportion")
        step_start = time.time()
        processing.run(TBkAddConiferousProportionAlgorithm(), parameters_region,
                       context=context, feedback=feedback, is_child_algorithm=True)
        _mark_step_output_done(parameters_region['stands_dg_nh'], feedback)
        region_step(f"<- coniferous proportion done ({str(timedelta(seconds=round(time.time() - step_start)))})")
    else:
        region_log(f"Skipped coniferous proportion, file already exists (overwrite = False)")

    # --- Vegetation zone and forest site per region: each stand only depends on the polygons it touches
    if not whole_perimeter:
        parameters_region['input_to_attribute'] = parameters_region['stands_dg_nh']
        parameters_region['stands_dg_nh_vegZone'] = os.path.join(region_bk_process_dir, "stands_dg_nh_vegZone.gpkg")
        if overwrite or not _step_output_done(parameters_region['stands_dg_nh_vegZone']):
            region_step("-> append stand attributes")
            step_start = time.time()
            processing.run(TBkAppendStandAttributesAlgorithm(), parameters_region,
                           context=context, feedback=feedback, is_child_algorithm=True)
            _mark_step_output_done(parameters_region['stands_dg_nh_vegZone'], feedback)
            region_step(f"<- append stand attributes done ({str(timedelta(seconds=round(time.time() - step_start)))})")
        else:
            region_log(f"Skipped append stand attributes, file already exists (overwrite = False)")

    # --- hdom/VHM difference raster per region (on a VRT window of vhm_10m: same grid as the
    # full raster), masked to the region perimeter for the mosaic. The label points go to
    # regions/<R>/base_data_preprocessed instead of a CH-wide cache next to vhm_10m; the window is
    # masked to the perimeter first, so that no pixel gets a label in two regions
    if parameters.get('calc_hdom_diff', True):
        region_diff = os.path.join(region_bk_process_dir, "diff_hdom_vhm.tif")
        region_diff_perimeter = region_diff if whole_perimeter else \
            os.path.join(region_root_dir, "diff_hdom_vhm_perimeter.tif")
        if overwrite or not _step_output_done(region_diff_perimeter):
            region_step("-> hdom diff")
            step_start = time.time()
            if whole_perimeter:  # label points next to vhm_10m, where TBkCreateProject expects them
                vhm_10m_window = job['vhm_10m_src']
            else:
                bb = region_geom.boundingBox()
                vhm_10m_window = raster_window_vrt(
                    job['vhm_10m_src'], (bb.xMinimum(), bb.yMinimum(), bb.xMaximum(), bb.yMaximum()),
                    os.path.join(region_base_data_dir, 'VHM_10m_window.vrt'), buffer=20)
                if vhm_10m_window:
                    vhm_10m_window = _mask_vhm_to_perimeter(
                        vhm_10m_window, output_vector, os.path.join(region_base_data_dir, 'VHM_10m_perimeter.tif'))
                    region_points = os.path.join(region_base_data_dir, REGION_LABEL_POINTS)
                    if os.path.exists(region_points):  # TBkPostprocessHdomDiff skips existing outputs
                        os.remove(region_points)
            if vhm_10m_window:
                if os.path.exists(region_diff):  # TBkPostprocessHdomDiff skips existing outputs
                    gdal.GetDriverByName('GTiff').Delete(region_diff)
                processing.run(TBkPostprocessHdomDiff(), {
                    'tbk_bestandesgrenzen': parameters_region["output_stand_map_clean"],
                    'vhm_10m': vhm_10m_window,
                    'diff_hdom_vhm': region_diff,
                    'vhm_10m_points': os.path.splitext(vhm_10m_window)[0] + "_points.gpkg",
                }, context=context, feedback=feedback, is_child_algorithm=True)
                if not whole_perimeter:
                    _mask_raster_to_perimeter(region_diff, output_vector, region_diff_perimeter,
                                              DIFF_NODATA, gdal.GDT_Int16)
                _mark_step_output_done(region_diff_perimeter, feedback)
            region_step(f"<- hdom diff done ({str(timedelta(seconds=round(time.time() - step_start)))})")
        else:
            region_log(f"Skipped hdom diff, file already exists (overwrite = False)")

    region_log("-------------------------------")


# parameters of «TBk postprocess local density» in Generate BK
LOCAL_DENSITY_PARAMETERS = {
    'tbk_input_file': 'TBk_Bestandeskarte.gpkg', 'output_suffix': '',
    'table_density_classes': [1, 85, 100, 7, 2, 60, 85, 14, 3, 40, 60, 14, 4, 25, 40, 14, 5, 0, 25, 7, 12, 60,
                              100, 14],
    'calc_all_dg': True, 'min_size_clump': 1200, 'min_size_stand': 1200, 'holes_thresh': 400,
    'buffer_smoothing': True,
    'buffer_smoothing_dist': 7, 'save_unclipped': False, 'grid_cell_size': 3,
    'embed_styles': False}  # styles are embedded after merging the regions


def _local_density_window_buffer(ld_parameters):
    """
    Buffer [m] of the DG window around a region's stands for the local densities: the largest moving
    window radius (focal statistics see the real neighbour pixels) plus the reach of the buffer smoothing
    (minus/plus buffer, plus 1.5 m), plus a margin for density polygons cut at the window edge (their
    holes and area filters).
    """
    radii = [float(r) for r in ld_parameters['table_density_classes'][3::4]]
    smoothing = ld_parameters['buffer_smoothing_dist'] + 1.5 if ld_parameters['buffer_smoothing'] else 0
    return max(radii) + smoothing + 25


# peak memory of a local density worker: grows with the forest area (pixels of the DG layers inside the region),
# hardly with the extent of the region. Measured on 10 regions of 3'500-31'800 ha (1.5 m pixels, QGIS master):
# 950-3070 MB with fast_buffer_smoothing. Without it GEOS buffers the large density polygons as a whole:
# 1240-5680 MB, more than 6 GB for VD4
LOCAL_DENSITY_MEMORY_BASE_MB = 1000
LOCAL_DENSITY_MEMORY_BYTES_PER_PIXEL = 75
LOCAL_DENSITY_MEMORY_BYTES_PER_PIXEL_FAST = 16

# peak memory of a region worker including its GRASS/GDAL processes, measured on the same regions: 630-1610 MB;
# with a margin
REGION_MEMORY_BASE_MB = 850
REGION_MEMORY_BYTES_PER_PIXEL = 6


def _worker_memory_mb(region_area_m2, raster, base_mb, bytes_per_pixel):
    """
    Estimated peak memory [MB] of a worker: base_mb plus bytes_per_pixel for the pixels of raster (path) inside
    the region. None if it can not be estimated.
    """
    try:
        ds = gdal.Open(raster)
        gt = ds.GetGeoTransform()
        ds = None
        return round(base_mb + bytes_per_pixel * region_area_m2 / abs(gt[1] * gt[5]) / 2 ** 20)
    except Exception:
        return None


def _available_memory_mb():
    """
    Memory available for new processes [MB]: TBK_WORKER_MEMORY_MB if set, else the free memory of the computer.
    None if unknown: then the workers are not limited by memory.
    """
    if os.environ.get('TBK_WORKER_MEMORY_MB'):
        return float(os.environ['TBK_WORKER_MEMORY_MB'])
    return free_memory_mb()


def _process_region_local_density(job, context, feedback, log_line):
    """
    Local densities of one region of «Generate BK» (job, see ld_jobs there): the region's
    stands from the final stand map (div_id = region name, set by the region merge), the DG layers as a
    window of the DG mosaic (result_dir/dg_layers) around these stands, so that the moving windows see
    the neighbour regions' pixels at the region border as in a run on the whole map. Then the unchanged
    «TBk postprocess local density» on this folder (regions/<R>/local_density, outputs in its
    local_densities subfolder). Runs in the main process or in a worker (regionwise_worker.py).
    A region without stands large enough or without any density polygon writes the marker
    no_local_densities instead. Skipped if done (.done marker).
    """
    region_name = job['region_name']
    ld_root = os.path.join(job['region_root_dir'], 'local_density')
    ld_parameters = job['ld_parameters']
    ld_output = os.path.join(ld_root, 'local_densities', 'TBk_local_densities.gpkg')
    no_ld_marker = os.path.join(ld_root, 'no_local_densities')
    start = time.time()
    def step(msg):
        log_line(f"    [R {str(timedelta(seconds=round(time.time() - start)))}] {msg}")

    if not job['overwrite'] and (_step_output_done(ld_output) or _step_output_done(no_ld_marker)):
        step(f"Skipped local density of region {region_name}, output already exists (overwrite = False)")
        return
    if os.path.exists(ld_root):
        shutil.rmtree(ld_root)
    os.makedirs(os.path.join(ld_root, 'dg_layers'))

    def no_local_densities(reason):
        with open(no_ld_marker, 'w', encoding='utf-8') as f:
            f.write(reason + "\n")
        _mark_step_output_done(no_ld_marker, feedback)
        step(f"<- no local densities in region {region_name}: {reason}")

    # --- the region's stands from the final stand map (exact match on div_id, not an ID prefix)
    stands = os.path.join(ld_root, ld_parameters['tbk_input_file'])
    src = gdal.OpenEx(job['final_stand_map'], gdal.OF_VECTOR)
    layer_name = src.GetLayer(0).GetName()
    src = None
    region_value = region_name.replace("'", "''")
    out = gdal.VectorTranslate(stands, job['final_stand_map'], format='GPKG', layers=[layer_name],
                               layerName=layer_name, where=f"\"div_id\" = '{region_value}'")
    if out is None:
        raise QgsProcessingException(f"Extracting the stands of region {region_name} failed")
    out = None
    ds = ogr.Open(stands)
    stand_layer = ds.GetLayer(0)
    n_stands = stand_layer.GetFeatureCount()
    n_large = sum(1 for f in stand_layer
                  if f.GetGeometryRef() is not None
                  and f.GetGeometryRef().GetArea() > ld_parameters['min_size_stand'])
    xmin, xmax, ymin, ymax = stand_layer.GetExtent() if n_stands else (0, 0, 0, 0)
    ds = None
    if n_large == 0:
        no_local_densities(f"no stand > {ld_parameters['min_size_stand']} m2 ({n_stands} stands)")
        return

    # --- DG layers: window of the mosaic around the stands (origin on whole metres from the mosaic
    # origin, so the coniferous raster resampled to 1 m on the window keeps the grid of the whole map)
    buffer = _local_density_window_buffer(ld_parameters)
    step(f"-> DG window ({n_stands} stands, buffer {buffer} m)")
    for dg_file in DG_LAYER_FILES:
        # a VRT named like the DG layer (GDAL recognizes it by its content): no copy of the pixels
        window = raster_window_vrt(os.path.join(job['dg_dir'], dg_file), (xmin, ymin, xmax, ymax),
                                   os.path.join(ld_root, 'dg_layers', dg_file), buffer=buffer, origin_step=1.0)
        if window is None:
            raise QgsProcessingException(f"The stands of region {region_name} do not overlap "
                                         f"{os.path.join(job['dg_dir'], dg_file)}")
        if window == os.path.join(job['dg_dir'], dg_file):  # the whole mosaic
            gdal.Translate(os.path.join(ld_root, 'dg_layers', dg_file), window, format='VRT')

    # --- local densities (tool unchanged)
    step("-> TBk postprocess local density")
    try:
        processing.run("TBk:TBk postprocess local density", dict(
            ld_parameters, path_tbk_input=ld_root, mg_use=bool(job['mg_src']), mg_input=job['mg_src']),
            context=context, feedback=feedback, is_child_algorithm=True)
    except QgsProcessingException as e:
        if "No local density polygons overlap" not in str(e):
            raise
        no_local_densities("no local density polygon in the stands")
        return
    _mark_step_output_done(ld_output, feedback)
    step(f"<- local density of region {region_name} done")


def _merge_region_local_densities(ld_jobs, local_density_dir, bk_process_dir, n_workers, context, feedback, wf_log,
                                  step_offset):
    """
    Merge the regions' local densities (regions/<R>/local_density/local_densities) into
    local_density_dir: TBk_local_densities.gpkg and TBk_Bestandeskarte_local_densities.gpkg (all
    stands; those of regions without local densities with empty metrics, as in a run on the whole map).
    Returns False if canceled.
    """
    os.makedirs(local_density_dir, exist_ok=True)
    ld_files, stand_files, stands_without = [], [], []
    for job in ld_jobs:
        ld_root = os.path.join(job['region_root_dir'], 'local_density')
        region_ld = os.path.join(ld_root, 'local_densities', 'TBk_local_densities.gpkg')
        if os.path.exists(region_ld):
            ld_files.append(region_ld)
            stand_files.append(os.path.join(ld_root, 'local_densities', 'TBk_Bestandeskarte_local_densities.gpkg'))
        else:
            stands_without.append(os.path.join(ld_root, job['ld_parameters']['tbk_input_file']))
    if not ld_files:
        wf_log("No local densities in any region, nothing to merge")
        return True
    # regions with local densities first: the first file sets the fields of the output
    # TBk styles only in the merged outputs (a layer_styles table in the region files would break the merge)
    if not _run_merges([
            {'task': 'merge', 'kind': 'append', 'sources': ld_files, 'styles': TBK_LOCAL_DENSITY_STYLES,
             'output': os.path.join(local_density_dir, 'TBk_local_densities.gpkg')},
            {'task': 'merge', 'kind': 'append', 'sources': stand_files + stands_without, 'styles': TBK_STAND_MAP_STYLES,
             'output': os.path.join(local_density_dir, 'TBk_Bestandeskarte_local_densities.gpkg')}],
            bk_process_dir, n_workers, context, feedback, wf_log, step_offset):
        return False
    wf_log(f"Merged local densities of {len(ld_files)} regions"
           + (f" ({len(stands_without)} regions without local densities)" if stands_without else ""))
    return True


MERGE_WORKER_MIN_BYTES = 20 * 2 ** 20


def _run_merges(merge_jobs, bk_process_dir, n_workers, context, feedback, wf_log, step_offset):
    """
    Run the merges (see _process_merge), with n_workers > 1 in parallel worker processes, except for small ones: starting
    a worker takes longer. The worker logs are kept: bk_process/merge_logs/<output>/region_worker_merge.log.
    Returns False if canceled.
    """
    for job in merge_jobs:
        job['region_area_m2'] = sum(os.path.getsize(path) for path in job['sources'] if os.path.exists(path))
    in_workers = [job for job in merge_jobs if n_workers > 1 and job['region_area_m2'] > MERGE_WORKER_MIN_BYTES]
    if len(in_workers) == 1:
        in_workers = []
    for job in merge_jobs:
        if job in in_workers:
            continue
        if feedback.isCanceled():
            return False
        step_start = time.time()
        wf_log(f"-> merge {os.path.basename(job['output'])}")
        _process_merge(job, context, feedback)
        wf_log(f"<- merge {os.path.basename(job['output'])} done "
               f"({str(timedelta(seconds=round(time.time() - step_start)))})")
    merge_jobs = in_workers
    if not merge_jobs:
        return True

    log_root = os.path.join(bk_process_dir, 'merge_logs')
    for i, job in enumerate(merge_jobs):
        name = os.path.splitext(os.path.basename(job['output']))[0]
        # keys of the region jobs used by _run_regions_parallel(): the largest merges (region_area_m2) start first
        job.update(index=i + 1, total=len(merge_jobs), region_name=name, label=f"Merge {name}",
                   region_root_dir=os.path.join(log_root, name))
        os.makedirs(job['region_root_dir'], exist_ok=True)
    failed = _run_regions_parallel(merge_jobs, {}, n_workers, feedback, wf_log, step_offset=step_offset, progress=False)
    if failed is None:  # cancelled
        return False
    if failed:
        raise QgsProcessingException(
            f"{len(failed)} of {len(merge_jobs)} merges failed: {[name for name, _ in failed]}. See the worker logs: "
            f"{[log_path for _, log_path in failed]}. Run the tool again with the same output folder to resume.")
    return True


def _process_merge(job, context, feedback):
    """
    Merge the results of the regions (job['sources']) into one file (job['output']). Runs in the main process or in a
    worker (regionwise_worker.py). job['kind']:
      stands  vector layers with prefixed IDs («TBk postprocess merge stand maps»)
      append  vector layers as they are, with styles
      mosaic  rasters
    """
    if job['kind'] == 'stands':
        layers_before = set(context.temporaryLayerStore().mapLayers())
        processing.run("TBk:TBk postprocess merge stand maps", {
            'tbk_map_layers': job['sources'],
            'id_prefix': 2,  # '2' corresponds to the "custom" option
            'custom_prefix_list': str(job['prefixes']),  # Pass the list as a string
            'OUTPUT': job['output']
        }, context=context, feedback=feedback, is_child_algorithm=True)
        # the region layers would stay in the context with their files open until the end (two files per region and
        # merge, too many with many regions)
        release_unused_layers(context, layers_before)
    elif job['kind'] == 'append':
        _merge_gpkg_layers(job['sources'], job['output'])
        embed_tbk_styles(job['output'], job['styles'])
        return  # marked as done when all outputs of the step are
    else:
        os.makedirs(os.path.dirname(job['output']), exist_ok=True)
        _mosaic_rasters(job['sources'], job['output'], job['tmp_dir'], job['nodata'],
                        job.get('create_options') or DG_CREATE_OPTIONS, job.get('output_type') or gdal.GDT_Unknown)
    _mark_step_output_done(job['output'], feedback)


def _merge_gpkg_layers(sources, output_path):
    """Append the first layer of each source GeoPackage into one layer (named as the output file)."""
    layer_name = os.path.splitext(os.path.basename(output_path))[0]
    if os.path.exists(output_path):
        os.remove(output_path)
    for i, source in enumerate(sources):
        out = gdal.VectorTranslate(output_path, source, format='GPKG', layerName=layer_name,
                                   accessMode=None if i == 0 else 'append')
        if out is None:
            raise QgsProcessingException(f"Merging {source} into {output_path} failed")
        out = None


def _worker_python():
    """
    Python interpreter for the region worker processes: the one of the running QGIS. In QGIS Desktop
    sys.executable is the QGIS binary, not Python (OSGeo4W sets PYTHONEXECUTABLE for that case).
    Can be overridden with the environment variable TBK_WORKER_PYTHON.
    """
    candidates = [os.environ.get('TBK_WORKER_PYTHON')]
    if sys.platform == 'darwin':
        # QGIS.app has its Python next to the QGIS binary, older ones in bin. Before sys.executable: that can be
        # Apple's python3 in the PATH, which does not fit the modules of QGIS
        app_dir = QgsApplication.applicationDirPath()
        candidates += [os.path.join(app_dir, 'python{}.{}'.format(*sys.version_info[:2])),
                       os.path.join(app_dir, 'bin', 'python3')]
    if os.path.basename(sys.executable or '').lower().startswith('python'):
        candidates.append(sys.executable)
    candidates += [os.environ.get('PYTHONEXECUTABLE'),
                   os.path.join(sys.prefix, 'python.exe'),
                   os.path.join(sys.prefix, 'bin', 'python3'),
                   os.path.join(sys.prefix, 'bin', 'python')]
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    raise QgsProcessingException("No Python interpreter found for the region worker processes "
                                 "(set the environment variable TBK_WORKER_PYTHON, or use n_workers = 1)")


# open files needed per region when merging the regions, measured: 2 per region and vector merge,
# 1 per region and raster merge, plus margin
OPEN_FILES_PER_REGION = 20
OPEN_FILES_BASE = 200


def _raise_open_files_limit(num_regions, log, feedback):
    """Raise the limit of open files of this process (and its workers) to the maximum allowed.

    Merging the regions opens each region's files again for each merge. QGIS keeps them open in its connection
    pool, which closes idle connections only after 60 s, and only while an event loop runs (not during
    processing). With many regions this exceeded the usual default of 1024 open files ("unable to open database
    file"). Linux and macOS only; Windows has no such limit for these files.
    """
    try:
        import resource
    except ImportError:
        return
    needed = OPEN_FILES_BASE + OPEN_FILES_PER_REGION * num_regions
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = hard if hard != resource.RLIM_INFINITY else max(soft, 65536)
    if sys.platform == 'darwin':
        target = min(target, 10240)  # OPEN_MAX, setrlimit refuses more
    if soft != resource.RLIM_INFINITY and soft < target:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
            log.info(f"Raised the limit of open files from {soft} to {target}.")
            soft = target
        except (ValueError, OSError) as e:
            log.warning(f"Could not raise the limit of open files ({soft}): {e}")
    if soft != resource.RLIM_INFINITY and soft < needed:
        message = (f"The limit of open files ({soft}) may be too low to merge {num_regions} regions (about {needed} "
                   f"needed). Raise it before starting, e.g. 'ulimit -n {needed}' (may need a higher hard limit "
                   f"in /etc/security/limits.conf).")
        log.warning(message)
        feedback.pushWarning(message)


def _kill_process_tree(proc):
    """Stop a worker process including its children (GRASS, GDAL)."""
    try:
        if os.name == 'nt':
            subprocess.run(['taskkill', '/F', '/T', '/PID', str(proc.pid)], capture_output=True,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        proc.kill()
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        pass


def _index_field(gpkg_path, field, log_line):
    """
    Attribute index on field of the first layer of gpkg_path (if missing), so that each region's
    where-filter on it does not scan the whole (CH: several GB) map. Not fatal if it fails.
    """
    try:
        ds = gdal.OpenEx(gpkg_path, gdal.OF_VECTOR | gdal.OF_UPDATE)
        layer_name = ds.GetLayer(0).GetName()
        ds.ExecuteSQL(f'CREATE INDEX IF NOT EXISTS "idx_{layer_name}_{field}" ON "{layer_name}" ("{field}")')
        ds = None
    except Exception as e:
        log_line(f"Attribute index on {field} of {gpkg_path} not created ({e}), continuing without")


# stall watchdog of the worker processes: a worker without log output and without progress (heartbeat
# file, touched by the worker whenever an algorithm reports progress) for this long is killed and
# restarted (at most WORKER_MAX_ATTEMPTS starts per region). Override in hours with the environment
# variable TBK_WORKER_STALL_TIMEOUT_H (0 = no watchdog).
WORKER_STALL_TIMEOUT_S = 3 * 3600
WORKER_MAX_ATTEMPTS = 2


def _threads_per_worker(job, pending, running, n_workers, memory_budget):
    """
    Threads for a new worker (job): the processors divided by the number of workers that will run at the same time, i. e.
    the running ones, the new one and the pending ones for which there is a free place and memory. 1 to 4 threads.
    """
    n = len(running) + 1
    reserved = sum(r[1].get('memory_mb') or 0 for r in running.values()) + (job.get('memory_mb') or 0)
    for other in pending:
        reserved += other.get('memory_mb') or 0
        if n >= n_workers or (memory_budget is not None and reserved > memory_budget):
            break
        n += 1
    return max(1, min(4, (os.cpu_count() or 1) // n))


def _worker_activity(log_path, heartbeat):
    """(log size, heartbeat mtime): changes while the worker writes log lines or reports progress."""
    try:
        size = os.path.getsize(log_path)
    except OSError:
        size = None
    try:
        beat = os.path.getmtime(heartbeat)
    except OSError:
        beat = None
    return size, beat


# GDAL block cache of the worker processes [MB]. The default is 5 % of the memory for each process (3.2 GB with 64 GB, which
# large regions fill up), without being faster. Another value can be set with the environment variable GDAL_CACHEMAX.
WORKER_GDAL_CACHE_MB = 128


def _run_regions_parallel(region_jobs, worker_parameters, n_workers, feedback, wf_log, step_offset, progress=True):
    """
    Process the regions in up to n_workers parallel worker processes (regionwise_worker.py: headless
    QGIS running _process_region for one region). Largest regions start first. Each worker writes its
    output to regions/<R>/region_worker.log. A failing region does not stop the others. A worker without
    log output or progress for WORKER_STALL_TIMEOUT_S is killed and retried once, then counted as failed.
    Each worker gets its own temporary folder (inside the one of this QGIS), deleted as soon as it ends:
    workers skip the QGIS teardown, so they cannot clean up themselves.
    Jobs with an estimated memory (job['memory_mb']) only start while the estimates of the running workers and
    of the new one fit into the memory available when starting (90 %, see _available_memory_mb()); a smaller
    job may start before a larger one that does not fit. A job always starts if no worker is running.
    Also used for the merges of the region results (_run_merges), with progress=False: no progress steps.
    Returns the list of failed regions [(name, log path)], or None if cancelled (workers are killed).
    """
    python = _worker_python()
    worker_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'regionwise_worker.py')
    # folder containing the tbk_qgis package of this run (the worker imports the same code)
    plugin_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))))
    env = os.environ.copy()
    env['PYTHONUNBUFFERED'] = '1'
    env.setdefault('GDAL_CACHEMAX', str(WORKER_GDAL_CACHE_MB))
    if sys.platform == 'darwin' and '.app/Contents/MacOS/' in python:
        # the Python in QGIS.app does not find its modules by itself (the worker removes the variable again)
        env.setdefault('PYTHONHOME', sys.prefix)
    set_threads = 'TBK_THREADS' not in env
    popen_kwargs = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' \
        else {'start_new_session': True}

    pending = sorted(region_jobs, key=lambda j: j['region_area_m2'], reverse=True)
    running = {}
    attempts = {}  # region name -> number of starts
    activity = {}  # region name -> [(log size, heartbeat mtime), time of the last change]
    heartbeats = {}  # region name -> heartbeat file (touched by the worker on progress)
    stall_timeout = float(os.environ.get('TBK_WORKER_STALL_TIMEOUT_H', WORKER_STALL_TIMEOUT_S / 3600)) * 3600
    n_done = 0
    failed = []
    start_time = time.time()
    memory_budget = _available_memory_mb() if any(j.get('memory_mb') for j in region_jobs) else None
    if memory_budget is not None:
        memory_budget *= 0.9
        wf_log(f"Memory for workers: {memory_budget:.0f} MB, estimates per region "
               f"{min(j.get('memory_mb') or 0 for j in region_jobs)}-{max(j.get('memory_mb') or 0 for j in region_jobs)} MB")
    elif any(j.get('memory_mb') for j in region_jobs):
        wf_log("Free memory unknown: workers are not limited by memory (set TBK_WORKER_MEMORY_MB to limit them)")
    waiting_for_memory = set()
    temp_root = tempfile.mkdtemp(prefix='workers_', dir=QgsProcessingUtils.tempFolder())
    try:
        while pending or running:
            if feedback.isCanceled():
                wf_log(f"Cancelled: stopping {len(running)} worker processes")
                for proc, _job, _start, _log_file, _log_path in running.values():
                    _kill_process_tree(proc)
                return None

            # start workers
            while pending and len(running) < n_workers:
                if memory_budget is not None and running:
                    reserved = sum(r[1].get('memory_mb') or 0 for r in running.values())
                    fitting = [j for j in pending if reserved + (j.get('memory_mb') or 0) <= memory_budget]
                    if not fitting:
                        if pending[0]['region_name'] not in waiting_for_memory:
                            waiting_for_memory.add(pending[0]['region_name'])
                            wf_log(f"   region {pending[0]['region_name']} waits for memory (needs about "
                                   f"{pending[0].get('memory_mb')} MB, {max(0, memory_budget - reserved):.0f} MB free "
                                   f"for workers)")
                        break
                    job = fitting[0]
                    pending.remove(job)
                else:
                    job = pending.pop(0)
                attempts[job['region_name']] = attempts.get(job['region_name'], 0) + 1
                # region_worker.log for the region processing, region_worker_<task>.log for later tasks
                suffix = f"_{job['task']}" if job.get('task', 'region') != 'region' else ''
                job_file = os.path.join(job['region_root_dir'], f'region_worker{suffix}_job.json')
                heartbeat = os.path.join(job['region_root_dir'], f'region_worker{suffix}.heartbeat')
                with open(job_file, 'w', encoding='utf-8') as f:
                    json.dump({'job': job, 'parameters': worker_parameters,
                               'prefix_path': QgsApplication.prefixPath(), 'plugin_root': plugin_root,
                               'sys_path': sys.path, 'parent_pid': os.getpid(), 'heartbeat': heartbeat},
                              f, indent=1, default=str)
                log_path = os.path.join(job['region_root_dir'], f'region_worker{suffix}.log')
                # logs of earlier runs in the same output folder (resumed runs) and of stalled attempts are kept
                log_file = open(log_path, 'a', encoding='utf-8')
                if log_file.tell() and attempts[job['region_name']] == 1:
                    log_file.write(f"\n=== New run {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n")
                    log_file.flush()
                if attempts[job['region_name']] > 1:
                    log_file.write(f"\n=== Retry {attempts[job['region_name']]} (previous attempt stalled) ===\n")
                    log_file.flush()
                temp_dir = os.path.join(temp_root, str(job['index']))
                os.makedirs(temp_dir, exist_ok=True)
                env.update(TMPDIR=temp_dir, TEMP=temp_dir, TMP=temp_dir)
                if set_threads:
                    env['TBK_THREADS'] = str(_threads_per_worker(job, pending, running, n_workers, memory_budget))
                proc = subprocess.Popen([python, worker_script, job_file], stdout=log_file,
                                        stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env,
                                        cwd=job['region_root_dir'], **popen_kwargs)
                running[job['region_name']] = (proc, job, time.time(), log_file, log_path)
                heartbeats[job['region_name']] = heartbeat
                activity[job['region_name']] = [_worker_activity(log_path, heartbeat), time.time()]
                wf_log(f"-> {job.get('label') or 'Region ' + job['region_name']} ({job['index']}/{job['total']}) started "
                       f"(worker pid {proc.pid}, log {log_path}"
                       + (f", attempt {attempts[job['region_name']]}" if attempts[job['region_name']] > 1 else "")
                       + ")")

            # collect finished workers
            for name, (proc, job, start, log_file, log_path) in list(running.items()):
                returncode = proc.poll()
                if returncode is None:
                    # stall watchdog: a worker without log output and without progress for
                    # WORKER_STALL_TIMEOUT_S hangs (e.g. GRASS v.generalize): kill it and retry once
                    # (it resumes from the .done markers), then count the region as failed
                    state = _worker_activity(log_path, heartbeats[name])
                    if state != activity[name][0]:
                        activity[name] = [state, time.time()]
                        continue
                    if not stall_timeout or time.time() - activity[name][1] < stall_timeout:
                        continue
                    _kill_process_tree(proc)
                    log_file.close()
                    del running[name]
                    shutil.rmtree(os.path.join(temp_root, str(job['index'])), ignore_errors=True)
                    stalled = str(timedelta(seconds=round(time.time() - activity[name][1])))
                    if attempts[name] < WORKER_MAX_ATTEMPTS:
                        feedback.pushWarning(f"Region {name}: worker stalled (no log output or progress for {stalled}), "
                                             f"killed, retrying. Log: {log_path}")
                        wf_log(f"<- Region {name} STALLED (no log output or progress for {stalled}), retrying")
                        pending.insert(0, job)
                        continue
                    returncode = 'stalled'
                else:
                    log_file.close()
                    del running[name]
                    shutil.rmtree(os.path.join(temp_root, str(job['index'])), ignore_errors=True)
                region_elapsed = str(timedelta(seconds=round(time.time() - start)))
                label = job.get('label') or f"Region {name}"
                if returncode == 0:
                    n_done += 1
                    wf_log(f"<- {label} done ({n_done + len(failed)}/{len(region_jobs)} finished) — "
                           f"region: {region_elapsed}, workers total: "
                           f"{str(timedelta(seconds=round(time.time() - start_time)))}")
                else:
                    failed.append((name, log_path))
                    with open(log_path, encoding='utf-8', errors='replace') as f:
                        tail = ''.join(f.readlines()[-30:])
                    feedback.reportError(f"{label} FAILED (worker exit code {returncode}, after "
                                         f"{region_elapsed}), log: {log_path}\n{tail}", fatalError=False)
                    wf_log(f"<- {label} FAILED ({n_done + len(failed)}/{len(region_jobs)} finished)")
                if not progress:
                    continue
                feedback.setCurrentStep(step_offset + n_done + len(failed))
                feedback.setProgressText(f"Regions finished: {n_done + len(failed)} / {len(region_jobs)}"
                                         + (f" ({len(failed)} failed)" if failed else ""))
            time.sleep(1)
    finally:
        # e.g. an exception in this loop: never leave workers running
        for proc, _job, _start, log_file, _log_path in running.values():
            if proc.poll() is None:
                _kill_process_tree(proc)
            log_file.close()
        shutil.rmtree(temp_root, ignore_errors=True)
    return failed


# DG layers written by calculate_dg() (dg_layer.tif first: its .done marker stands for all of them)
DG_LAYER_FILES = ["dg_layer.tif", "dg_layer_ks.tif", "dg_layer_us.tif", "dg_layer_ms.tif", "dg_layer_os.tif",
                  "dg_layer_ueb.tif"]
DG_NODATA = 255
DG_CREATE_OPTIONS = ['TILED=YES', 'COMPRESS=DEFLATE', 'BIGTIFF=IF_SAFER', 'NUM_THREADS=ALL_CPUS']


DIFF_NODATA = -32768  # diff_hdom_vhm (Int16)


def _mask_dg_layers_to_perimeter(dg_dir, perimeter_gpkg, out_dir):
    """
    Copies of the DG layers of a region with NoData outside the (unbuffered) region perimeter.
    """
    os.makedirs(out_dir, exist_ok=True)
    # all DG layers of a region have the same grid: one mask for all
    _mask_rasters_to_perimeter([(os.path.join(dg_dir, dg_file), os.path.join(out_dir, dg_file))
                                for dg_file in DG_LAYER_FILES], perimeter_gpkg, DG_NODATA, gdal.GDT_Byte)


def _mask_raster_to_perimeter(src, perimeter_gpkg, dst, nodata, output_type):
    """Same as _mask_rasters_to_perimeter() for one raster."""
    _mask_rasters_to_perimeter([(src, dst)], perimeter_gpkg, nodata, output_type)


def _mask_rasters_to_perimeter(files, perimeter_gpkg, nodata, output_type, block_rows=1024):
    """
    Copy each src to dst (files: list of (src, dst), all on the same grid), keeping only pixels whose center lies inside the
    (unbuffered) region perimeter; all others (and NoData of src) become nodata. Same grid as src.
    The perimeter is rasterized block by block: gdalwarp with a cutline needs two bytes per pixel of the whole raster and
    goes through all vertices of the perimeter again for each of its chunks.
    """
    sources, outputs = [], []
    for src, dst in files:
        ds = gdal.Open(src)
        if os.path.exists(dst):
            gdal.GetDriverByName('GTiff').Delete(dst)
        # fast compression: these files are only read once, for the mosaic
        out = gdal.GetDriverByName('GTiff').Create(dst, ds.RasterXSize, ds.RasterYSize, 1, output_type,
                                                   DG_CREATE_OPTIONS + ['ZLEVEL=1', 'SPARSE_OK=TRUE'])
        if out is None:
            raise QgsProcessingException(f"Masking {src} to {perimeter_gpkg} failed")
        out.SetGeoTransform(ds.GetGeoTransform())
        out.SetProjection(ds.GetProjection())
        out.GetRasterBand(1).SetNoDataValue(nodata)
        sources.append(ds)
        outputs.append(out)
    grid = sources[0]
    gt, xsize, ysize = grid.GetGeoTransform(), grid.RasterXSize, grid.RasterYSize

    # single polygons in memory: each block only rasterizes those that touch it. In pixel coordinates like the cutline of
    # gdalwarp, which decides about pixel centers exactly on the perimeter in the same way.
    inverse = gdal.InvGeoTransform(gt)
    to_pixels = QTransform(inverse[1], inverse[4], inverse[2], inverse[5], inverse[0], inverse[3])
    polygons_ds = (ogr.GetDriverByName('MEM') or ogr.GetDriverByName('Memory')).CreateDataSource('')
    polygons = polygons_ds.CreateLayer('polygons', None, ogr.wkbPolygon)
    perimeter_layer = QgsVectorLayer(f"{perimeter_gpkg}|layername=perimeter", "perimeter", "ogr")
    if not perimeter_layer.isValid():
        raise QgsProcessingException(f"Invalid region perimeter: {perimeter_gpkg}")
    for f in perimeter_layer.getFeatures():
        geom = f.geometry()
        geom.transform(to_pixels)
        for part in geom.asGeometryCollection():
            if part.type() == QgsWkbTypes.PolygonGeometry:
                out_feature = ogr.Feature(polygons.GetLayerDefn())
                out_feature.SetGeometry(ogr.CreateGeometryFromWkb(part.asWkb().data()))
                polygons.CreateFeature(out_feature)

    for row in range(0, ysize, block_rows):
        rows = min(block_rows, ysize - row)
        mask = gdal.GetDriverByName('MEM').Create('', xsize, rows, 1, gdal.GDT_Byte)
        mask.SetGeoTransform((0, 1, 0, row, 0, 1))
        polygons.SetSpatialFilterRect(0, row, xsize, row + rows)
        gdal.RasterizeLayer(mask, [1], polygons, burn_values=[1])
        outside_perimeter = mask.ReadAsArray() == 0
        # only the tiles with pixels in the perimeter: the others are not written (NoData)
        for col in range(0, xsize, block_rows):
            outside = outside_perimeter[:, col:col + block_rows]
            if outside.all():
                continue
            for ds, out in zip(sources, outputs):
                band = ds.GetRasterBand(1)
                data = band.ReadAsArray(col, row, outside.shape[1], rows)
                if band.GetNoDataValue() is not None:
                    data[data == band.GetNoDataValue()] = nodata
                data[outside] = nodata
                out.GetRasterBand(1).WriteArray(data, col, row)
    outputs.clear()
    polygons = polygons_ds = None


# VHM 10m label points of a region (TBkPostprocessHdomDiff names them after its VHM), in base_data_preprocessed
REGION_LABEL_POINTS = 'VHM_10m_perimeter_points.gpkg'


def _mask_vhm_to_perimeter(src, perimeter_gpkg, dst):
    """Copy the VHM window src to dst, masked to the region perimeter, with its data type and NoData kept."""
    ds = gdal.Open(src)
    band = ds.GetRasterBand(1)
    nodata, data_type = band.GetNoDataValue(), band.DataType
    ds = band = None
    if nodata is None:  # values that are no vegetation heights [m]
        nodata = 255 if data_type == gdal.GDT_Byte else -9999
    _mask_raster_to_perimeter(src, perimeter_gpkg, dst, nodata, data_type)
    return dst


def _write_label_points_vrt(region_points, output_path):
    """
    One layer (VHM_10m_points) over the label points of all regions, as OGR VRT: no points are copied, CH
    has over 100 million. Paths relative to the VRT, so the result folder can be moved.
    """
    from xml.sax.saxutils import escape, quoteattr
    if os.path.exists(output_path):
        os.remove(output_path)
    region_points = [path for path in region_points if os.path.exists(path)]
    if not region_points:  # calc_hdom_diff = False
        return
    lines = ['<OGRVRTDataSource>', '  <OGRVRTUnionLayer name="VHM_10m_points">']
    for path in region_points:
        ds = gdal.OpenEx(path, gdal.OF_VECTOR)
        layer_name = ds.GetLayer(0).GetName()
        ds = None
        relative_path = os.path.relpath(path, os.path.dirname(output_path)).replace(os.sep, '/')
        lines += [f'    <OGRVRTLayer name={quoteattr(layer_name)}>',
                  f'      <SrcDataSource relativeToVRT="1">{escape(relative_path)}</SrcDataSource>',
                  f'      <SrcLayer>{escape(layer_name)}</SrcLayer>',
                  '    </OGRVRTLayer>']
    lines += ['  </OGRVRTUnionLayer>', '</OGRVRTDataSource>']
    with open(output_path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines) + '\n')


def _mosaic_rasters(region_files, output_path, tmp_dir, nodata, create_options, output_type):
    """
    Mosaic per-region rasters (all on the same grid, e.g. the DG layers on the vhm_150cm grid) into one compressed
    GeoTIFF. Where regions overlap (classified rasters: buffered perimeters), the last one counts.
    """
    vrt_path = os.path.join(tmp_dir, os.path.splitext(os.path.basename(output_path))[0] + "_mosaic.vrt")
    vrt = gdal.BuildVRT(vrt_path, region_files, srcNodata=nodata, VRTNodata=nodata)
    if vrt is None:
        raise QgsProcessingException(f"Building the mosaic {vrt_path} failed")
    vrt = None
    if os.path.exists(output_path):
        gdal.GetDriverByName('GTiff').Delete(output_path)
    out = gdal.Translate(output_path, vrt_path, format='GTiff', creationOptions=create_options, outputType=output_type)
    if out is None:
        raise QgsProcessingException(f"Writing the mosaic {output_path} failed")
    out = None
    os.remove(vrt_path)


def _step_output_done(output_path):
    """
    True only if output_path exists AND a companion ".done" marker exists.

    A bare os.path.exists() on a step's output is not a reliable "step is fully done"
    signal for resuming an interrupted run: several TBk sub-algorithms write/commit their
    main output incrementally (e.g. calculate_dg.py commits stands_dg.gpkg before any of
    its six dg_layer_*.tif byproducts exist, and again after), so a process killed mid-step
    can leave an output file that exists but is incomplete. The marker is only ever written
    by _mark_step_output_done(), immediately after the step's processing.run() call returned
    without raising — it can't be left behind by a step that got killed mid-way.
    """
    return bool(output_path) and os.path.exists(output_path) and os.path.exists(output_path + ".done")


def _mark_step_output_done(output_path, feedback):
    # a cancelled child algorithm returns normally, but with empty or incomplete outputs: no marker
    # (a resumed run would reuse them) and no further steps
    if feedback.isCanceled():
        raise QgsProcessingException("Cancelled")
    open(output_path + ".done", 'w').close()


def _cleanup_step_markers(root_dir):
    """
    Remove all ".done" resume markers under root_dir. Call only once the whole workflow
    has finished successfully — the markers exist solely to let an interrupted run resume
    correctly, and are meaningless (and visible clutter, some sitting next to the final
    deliverables) once the run is complete.
    """
    for dirpath, _dirnames, filenames in os.walk(root_dir):
        for filename in filenames:
            if filename.endswith(".done"):
                os.remove(os.path.join(dirpath, filename))


def merge_layers_with_composite_id(vector_paths, region_ids, output_path):
    """
    Merges multiple vector layers into a single layer, adding a composite ID.

    Parameters:
        vector_paths (list): List of paths to the vector layers to be merged.
        region_ids (list): List of region IDs corresponding to each vector layer.
        output_path (str): Path to save the merged output layer.
    """

    # Verify inputs
    if len(vector_paths) != len(region_ids):
        raise ValueError("The number of region IDs must match the number of vector paths.")

    # Remove existing output file if it exists
    if os.path.exists(output_path):
        os.remove(output_path)

    # Create an empty memory layer for merging
    crs = QgsProject.instance().crs()  # Assume all layers share project CRS
    merged_layer = QgsVectorLayer(f"Polygon?crs={crs.authid()}", "merged_layer", "memory")
    merged_data_provider = merged_layer.dataProvider()

    # Fields to include in the merged layer
    merged_data_provider.addAttributes([
        QgsField("ID", QMetaType.Type.QString),
        QgsField("ID_inRegion", QMetaType.Type.QString)
    ])
    merged_layer.updateFields()

    # Iterate through each vector layer and region ID
    for path, region_id in zip(vector_paths, region_ids):
        # Attempt to load the layer
        layer = QgsVectorLayer(path, "temp_layer", "ogr")

        if not layer.isValid():
            print(f"Error: Could not load the layer from path: {path}")
            continue  # Skip this layer if it couldn't be loaded

        # Ensure the original layer has an "ID" field
        if "ID" not in [field.name() for field in layer.fields()]:
            print(f"Warning: Layer at {path} does not contain an 'ID' field. Skipping this layer.")
            continue

        # Process features and add them to the merged layer
        for feature in layer.getFeatures():
            new_feature = QgsFeature()
            new_feature.setGeometry(feature.geometry())

            # Set the composite ID and original ID fields
            original_id = feature["ID"]
            new_feature.setAttributes([
                f"{region_id}-{original_id}",  # Composite ID (ID field)
                original_id  # Original ID (ID_inRegion field)
            ])

            merged_data_provider.addFeature(new_feature)

    # Define output options and write the merged layer to a file
    output_options = QgsVectorFileWriter.SaveVectorOptions()
    output_options.driverName = "GPKG"
    output_options.fileEncoding = "UTF-8"
    output_options.layerName = "stands_regions_merged"  # Explicit layer name

    error = QgsVectorFileWriter.writeAsVectorFormatV3(
        merged_layer,
        output_path,
        QgsProject.instance().transformContext(),
        output_options
    )

    # Check for errors during the write operation
    if error == QgsVectorFileWriter.NoError:
        print(f"Successfully saved merged layer to {output_path}")
    else:
        print(f"Error: Could not save merged layer to {output_path}. Error code: {error}")
