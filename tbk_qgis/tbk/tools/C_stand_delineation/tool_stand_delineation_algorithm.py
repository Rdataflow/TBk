# -*- coding: utf-8 -*-

""" TBk stand delineation algorithm.
This QGIS plugin allows to generate "raw" forest stand maps.

This program is free software; you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation; either version 2 of the License, or
(at your option) any later version.
"""

__authors__ = 'Dominique Weber, Christoph Schaller'
__copyright__ = '(C) 2024 by Berner Fachhochschule HAFL'
__date__ = '2020-08-03'
__email__ = "christian.rosset@bfh.ch"
# This will get replaced with a git SHA1 when you do a git archive
__revision__ = '$Format:%H$'
__version__ = '0.9'

import logging
import math
import os
import time
import numpy as np
from osgeo import gdal, osr
from osgeo.gdalconst import GA_ReadOnly
from qgis.core import (QgsProcessingOutputFile,
                       QgsProcessingParameterBoolean,
                       QgsProcessingParameterFile,
                       QgsProcessingParameterFileDestination,
                       QgsProcessingParameterFolderDestination,
                       QgsProcessingParameterRasterLayer,
                       QgsProcessingParameterString,
                       QgsProcessingUtils,
                       QgsProcessingParameterNumber)
from tbk_qgis.tbk.general.persistence_utility import write_dict_to_toml_file
from tbk_qgis.tbk.general.tbk_utilities import ensure_dir
from tbk_qgis.tbk.general.tbk_version_info import format_tbk_version
from tbk_qgis.tbk.tools.C_stand_delineation.bk_hafl_ClassificationHelper import ClassificationHelper as helper
from tbk_qgis.tbk.tools.C_stand_delineation.tbk_qgis_processing_algorithm_toolsC import TBkProcessingAlgorithmToolC


class TBkStandDelineationAlgorithm(TBkProcessingAlgorithmToolC):
    """
    todo
    """
    # ------- Define Constants -------#
    # Constants used to refer to parameters and outputs.

    # These constants will be used when calling the algorithm from another algorithm,
    # or when calling from the QGIS console.

    # Directory containing the output files
    OUTPUT_ROOT = "output_root"
    # File storing configuration parameters
    CONFIG_FILE = "config_file"
    # Default log file name
    LOGFILE_NAME = "logfile_name"

    # VHM 10m as main TBk input
    VHM_10M = "vhm_10m"
    # Coniferous raster to be used during stand delineation
    CONIFEROUS_RASTER_FOR_CLASSIFICATION = "coniferous_raster_for_classification"

    # Result directory output (folder with timestamp)
    OUTPUT_RESULT_DIR = "result_dir"
    # Main output layer
    OUTPUT_STAND_BOUNDARIES = "output_stand_boundaries"
    # Other outputs
    OUTPUT_H_MAX = "output_h_max"
    OUTPUT_CLASSIFIED_RAW = "classified_raw"
    OUTPUT_CLASSIFIED_SMOOTH_1 = "classified_smooth_1"
    OUTPUT_CLASSIFIED_SMOOTH_2 = "classified_smooth_2"


    # Short description
    DESCRIPTION = "description"
    # Relative min tolerance
    MIN_TOL = "min_tol"
    # Relative max tolerance
    MAX_TOL = "max_tol"
    # Extension of the range down [m]
    MIN_CORR = "min_corr"
    # Extension of the range up [m]
    MAX_CORR = "max_corr"
    # Minimum relative amount of valid cells
    MIN_VALID_CELLS = "min_valid_cells"
    # Minimum cells per stand
    MIN_CELLS_PER_STAND = "min_cells_per_stand"
    # Minimum cells for pure mixture stands
    MIN_CELLS_PER_PURE_STAND = "min_cells_per_pure_stand"
    # VHM minimum height
    VHM_MIN_HEIGHT = "vhm_min_height"
    # VHM maximum height
    VHM_MAX_HEIGHT = "vhm_max_height"
    # Delete temporary files and fields
    DEL_TMP = "del_tmp"

    def initAlgorithm(self, config=None):
        """
        Here we define the inputs and outputs of the algorithm.
        """
        # --- Handle config argument
        # Indicates whether the tool is running in standalone or modularized mode, and adjusts the GUI/behavior if needed.
        is_standalone_context = config.get('is_standalone_context') if config else True

        # --- Parameters

        # Config file containing all parameter key-value pairs
        self.addParameter(QgsProcessingParameterFile(self.CONFIG_FILE,
                                                     'Configuration file to set the algorithm parameters.\nThe below '
                                                     'non-optional parameters must still be set but will not be used.',
                                                     optional=True))

        # VHM 10m as main TBk input
        self.addParameter(QgsProcessingParameterRasterLayer(self.VHM_10M,
                                                            "VHM 10m as main TBk input  (.tif)"))

        # Coniferous raster
        self.addParameter(QgsProcessingParameterRasterLayer(self.CONIFEROUS_RASTER_FOR_CLASSIFICATION,
                                                            "MG 10m binary: Coniferous raster used during stand "
                                                            "delineation (.tif)\nA simplified binarized "
                                                            "raster may achieve better results",
                                                            optional=True))

        # Folder for algorithm output
        self.addParameter(QgsProcessingParameterFolderDestination(self.OUTPUT_ROOT,
                                                                  "Output folder (a subfolder with timestamp will be "
                                                                  "created within)"))

        # Not needed in a modular context; can use the previous algorithm's output directly
        if is_standalone_context:
            # Main output (stand boundaries) for algorithm output
            self.addParameter(QgsProcessingParameterFileDestination(self.OUTPUT_STAND_BOUNDARIES,
                                                                    "Stand Boundaries Output (GeoPackage)",
                                                                    "GPKG files (*.gpkg)",
                                                                    optional=True))

            # --- Add output definition, so that they can be used in model designer
            self.addOutput(QgsProcessingOutputFile(self.OUTPUT_RESULT_DIR,
                                                   "Result output folder (folder with timestamp)"))

            # Stand boundaries output
            self.addOutput(QgsProcessingOutputFile(self.OUTPUT_STAND_BOUNDARIES,
                                                   "Stand Boundaries Output file"))

            # H max output
            self.addOutput(QgsProcessingOutputFile(self.OUTPUT_H_MAX,
                                                   "H max Output file"))

        # --- Advanced Parameters

        # Main TBk Algorithm parameters

        parameter = QgsProcessingParameterString(self.LOGFILE_NAME, "Log File Name (.log)",
                                                 defaultValue="tbk_processing.log")
        self._add_advanced_parameter(parameter)

        parameter = QgsProcessingParameterString(self.DESCRIPTION, "Short description",
                                                 defaultValue="TBk dataset")
        self._add_advanced_parameter(parameter)

        parameter = QgsProcessingParameterNumber(self.MIN_TOL, "Relative min tolerance",
                                                 type=QgsProcessingParameterNumber.Double, defaultValue=0.1)
        self._add_advanced_parameter(parameter)

        parameter = QgsProcessingParameterNumber(self.MAX_TOL, "Relative max tolerance",
                                                 type=QgsProcessingParameterNumber.Double, defaultValue=0.1)
        self._add_advanced_parameter(parameter)

        parameter = QgsProcessingParameterNumber(self.MIN_CORR, "Extension of the range down [m]",
                                                 type=QgsProcessingParameterNumber.Double, defaultValue=4)
        self._add_advanced_parameter(parameter)

        parameter = QgsProcessingParameterNumber(self.MAX_CORR, "Extension of the range up [m]",
                                                 type=QgsProcessingParameterNumber.Double, defaultValue=4)
        self._add_advanced_parameter(parameter)

        parameter = QgsProcessingParameterNumber(self.MIN_VALID_CELLS,
                                                 "Minimum relative amount of valid cells",
                                                 type=QgsProcessingParameterNumber.Double, defaultValue=0.5)
        self._add_advanced_parameter(parameter)

        parameter = QgsProcessingParameterNumber(self.MIN_CELLS_PER_STAND, "Minimum cells per stand",
                                                 type=QgsProcessingParameterNumber.Integer, defaultValue=10)
        self._add_advanced_parameter(parameter)

        parameter = QgsProcessingParameterNumber(self.MIN_CELLS_PER_PURE_STAND,
                                                 "Minimum cells for pure mixture stands",
                                                 type=QgsProcessingParameterNumber.Integer, defaultValue=30)
        self._add_advanced_parameter(parameter)

        parameter = QgsProcessingParameterNumber(self.VHM_MIN_HEIGHT, "VHM minimum height",
                                                 type=QgsProcessingParameterNumber.Double, defaultValue=0)
        self._add_advanced_parameter(parameter)

        parameter = QgsProcessingParameterNumber(self.VHM_MAX_HEIGHT, "VHM maximum height",
                                                 type=QgsProcessingParameterNumber.Double, defaultValue=60)
        self._add_advanced_parameter(parameter)

        parameter = QgsProcessingParameterBoolean(self.DEL_TMP, "Delete temporary files and fields", defaultValue=True)
        self._add_advanced_parameter(parameter)

    def processAlgorithm(self, parameters, context, feedback):
        """
        Here is where the processing itself takes place.
        """
        # prepare the algorithm
        self.prepare(parameters, context, feedback)

        # --- get and check input parameters

        params = self._extract_context_params(parameters, context)

        # Handle the outputs directories
        result_dir = params.output_root
        working_root = self._get_bk_output_dir(result_dir) #
        ensure_dir(working_root)

        # set logger
        self._configure_logging(working_root, params.logfile_name, context)
        log = logging.getLogger(self.name())

        # check tif files extension
        self._check_tif_extension(params.vhm_10m, self.VHM_10M)
        if params.coniferous_raster_for_classification:
            self._check_tif_extension(params.coniferous_raster_for_classification,
                                      self.CONIFEROUS_RASTER_FOR_CLASSIFICATION)

        # Write the used parameters in a toml file
        try:
            write_dict_to_toml_file(params.__dict__, working_root)
        except Exception:
            feedback.pushWarning('The TOML file was not written in the output folder because an error occurred')

        # ------- TBk Processing --------#
        # --- Stand delineation (Main)
        self._log_milestone(feedback, log, 'Starting stand delineation')

        # None correspond to the zone_raster_file that is not used yet
        params_args = {
            'del_tmp': params.del_tmp,
            'out_path': working_root,
            'input_vhm_raster': params.vhm_10m,
            'coniferous_raster_file': params.coniferous_raster_for_classification,
            'zone_raster': None,
            'min_tol': params.min_tol,
            'max_tol': params.max_tol,
            'min_corr': params.min_corr,
            'max_corr': params.max_corr,
            'min_valid_cells': params.min_valid_cells,
            'min_cells_per_stand': params.min_cells_per_stand,
            'min_cells_per_pure_stand': params.min_cells_per_pure_stand,
            'vhm_min_height': params.vhm_min_height,
            'vhm_max_height': params.vhm_max_height,
            'output_stand_boundaries': params.output_stand_boundaries,
            'feedback': feedback,
        }

        log.debug(f"used parameters: {params_args}")

        results = self.run_stand_delineation(**params_args)

        self._remove_tmp_output_folder(self._get_tmp_output_path(working_root), params.del_tmp)
        log.debug(f"Results: {results}")
        self._log_milestone(feedback, log, "Finished stand delineation")

        results = {
            self.OUTPUT_CLASSIFIED_RAW: results["raw_classified"],
            self.OUTPUT_CLASSIFIED_SMOOTH_1: results["smooth_1"],
            self.OUTPUT_CLASSIFIED_SMOOTH_2: results["smooth_2"],
            self.OUTPUT_H_MAX: results["hmax"],
            self.OUTPUT_RESULT_DIR: result_dir,
            self.OUTPUT_STAND_BOUNDARIES: results["stand_boundaries"],
        }

        return results

    def createInstance(self):
        """
        Returns a new algorithm instance
        """
        return TBkStandDelineationAlgorithm()

    def name(self):
        """
        Returns the algorithm name, used for identifying the algorithm. This
        string should be fixed for the algorithm, and must not be localised.
        The name should be unique within each provider. Names should contain
        lowercase alphanumeric characters only and no spaces or other
        formatting characters.
        """
        return '1 Delineate Stand'

    def shortHelpString(self):
        """
        Returns a localised short help string for the algorithm.
        """
        return ('Stand classification based on a vegetation height raster. The vegetation height raster (VHM) is '
                'usually a 10x10m max height raster from LiDAR or stereo image matching data.')

    def run_stand_delineation(self,
                              del_tmp,
                              out_path,
                              output_stand_boundaries,
                              input_vhm_raster,
                              coniferous_raster_file,
                              zone_raster,
                              min_tol,
                              max_tol,
                              min_corr,
                              max_corr,
                              min_valid_cells,
                              min_cells_per_stand,
                              min_cells_per_pure_stand,
                              vhm_min_height,
                              vhm_max_height,
                              feedback=None):
        """
        Run stand classification based on vegetation height model input raster.

        :param out_path: Folder path in which to save the outputs
        :param input_vhm_raster: Input file, single band tif
        :param coniferous_raster_file: Coniferous proportion (0-100), single band tif
        :param zone_raster: single band tif
        :param min_tol: Min tolerance (example 0.25 = 25% less than the reference value)
        :param max_tol: Max tolerance (example 0.20 = 20% more than the reference value)
        :param min_corr: Additional correction of the min value. This is important to improve classification of smaller trees.
        :param max_corr: additional correction of the max value. This is important to improve classification of smaller trees.
        :param min_valid_cells: This is the factor of how many cells inside the search window must be found within the range to be assign to the stand.
        :param min_cells_per_stand: Min amount of cells assigned to the same stand to be kept as a separate stand at the end.
        :param min_cells_per_pure_stand: Min amount of cells to be classified as pure mixture stand if option is chosen.
        :param vhm_min_height: Min VHM height in meters for cells to be processed -> set to zero
        :param vhm_max_height: Max VHM height in meters for cells to be processed -> set to zero
        """

        # -------- INIT --------#

        log = logging.getLogger(self.name())
        gdal.UseExceptions()
        start_time = time.time()
        ensure_dir(out_path)

        # Define output file paths
        output_files = {
            "raw_classified": os.path.join(out_path, "classified_raw.tif"),
            "smooth_1": os.path.join(out_path, "classified_smooth_1.tif"),
            "smooth_2": os.path.join(out_path, "classified_smooth_2.tif"),
            "hmax": os.path.join(out_path, "hmax.tif"),
            "stand_boundaries": output_stand_boundaries
        }

        # Define temporary output file paths
        # temp_file_folder = QgsProcessingUtils.tempFolder() if del_tmp else out_path
        temp_file_folder = os.path.join(out_path, 'tmp')
        ensure_dir(temp_file_folder)
        if del_tmp:
            tmp_stat = os.path.join(temp_file_folder, "stand_boundaries_stat.gpkg")
        else:
            tmp_stat = output_stand_boundaries.rsplit(".gpkg", 1)[0] + "_stat.gpkg"

        temp_output_files = {
            "hdom": os.path.join(temp_file_folder, "hdom.tif"),
            'stand_boundaries_stat': tmp_stat,
        }

        # Log configurations
        log.info(format_tbk_version())
        log.info(f"Output path: {out_path}")
        log.info(f"VHM input path: {input_vhm_raster}")
        log.info(f"Coniferous input path: {coniferous_raster_file}")

        # Load VHM data in the narrowest data type that holds it exactly (see _load_vhm)
        vhm_dataset = gdal.Open(input_vhm_raster, GA_ReadOnly)
        geotransform = vhm_dataset.GetGeoTransform()
        vhm_projection = vhm_dataset.GetProjection()
        vhm_data = self._load_vhm(vhm_dataset.GetRasterBand(1), vhm_min_height, vhm_max_height)
        shape = vhm_data.shape

        log.info(f"VHM raster info: "
                 f"{vhm_dataset.RasterCount} bands, "
                 f"{shape[0]} rows x {shape[1]} cols, "
                 f"{geotransform[1]} resolution, "
                 f"X: {round(geotransform[0], 2)}, "
                 f"Y: {round(geotransform[3], 2)}, "
                 f"CRS: {osr.SpatialReference(wkt=vhm_projection).GetAttrValue('projcs')}")

        # Seeds: pixels > 0, biggest tree on top (ties: highest row, col first), as index in the padded arrays.
        # All arrays of the classification have a margin as wide as the largest half window, in which no cell matches.
        highest = vhm_data.max() if np.issubdtype(vhm_data.dtype, np.integer) else np.nanmax(vhm_data, initial=0)
        pad = helper.getWindowSize(max(float(highest), 0)) // 2
        width = shape[1] + 2 * pad
        seeds = np.flatnonzero(vhm_data > 0)[::-1].astype(np.int32 if width * (shape[0] + 2 * pad) < 2 ** 31
                                                          else np.int64)
        values = vhm_data.ravel()[seeds]
        order = np.argsort(-values, kind='stable')  # radix sort for 16 bit integers
        seeds, values = seeds[order], values[order]
        del order
        seeds += (seeds // shape[1]) * (2 * pad) + pad * width + pad
        no_match = np.nan if np.issubdtype(vhm_data.dtype, np.floating) else np.iinfo(vhm_data.dtype).min
        vhm = np.pad(vhm_data, pad, constant_values=no_match).ravel()
        del vhm_data

        # stand numbers: signed, focal_majority() marks cells outside the raster with -1
        stand = np.zeros(len(vhm), dtype=np.int32)

        # Init list to store stand information [ID, hmax, hdom], and the position of the highest tree of each stand
        stands, tops = [], []

        # if provided, load zone raster
        zone = None
        if zone_raster:
            zone = np.pad(self._load_raster(zone_raster, int), pad).ravel()
            if not helper.compare_raster(input_vhm_raster, zone_raster):
                log.warning("VHM and ZONE raster have different extents and/or projections!")

        # if provided, load coniferous raster
        coniferous = None
        if coniferous_raster_file:
            coniferous = self._load_raster(coniferous_raster_file, None)
            if coniferous.dtype not in (np.int8, np.int16):
                coniferous = coniferous.astype(np.int16 if coniferous.dtype == np.uint8 else np.int32)
            coniferous = np.pad(coniferous, pad, constant_values=-1).ravel()

            if not helper.compare_raster(input_vhm_raster, coniferous_raster_file):
                log.warning("VHM and MG raster have different extents and/or projections!")

        log.info(f"--- {self._get_elapsed_time(start_time)} minutes, input data loaded---")

        # ------- STAND CLASSIFICATION -------#

        # Init stand number with one
        stand_nbr = 1
        common = (min_tol, max_tol, min_corr, max_corr, min_valid_cells)

        if coniferous is not None:
            log.info("pre-classification with mixture information...")
            stand_nbr = self.classify_pixels(vhm, width, pad, seeds, values, stand_nbr, *common,
                                             min_cells_per_pure_stand, zone, coniferous, stand, stands, tops, feedback)
            coniferous = None

        if feedback is not None and feedback.isCanceled():
            log.info("Canceled by user - skipping remaining classification, smoothing and polygonizing")
            return output_files

        log.info("classification without mixture information...")
        stand_nbr = self.classify_pixels(vhm, width, pad, seeds, values, stand_nbr, *common,
                                         min_cells_per_stand, zone, None, stand, stands, tops, feedback)
        del seeds, values

        log.info(f"--- {self._get_elapsed_time(start_time)} minutes, classification finished ---")

        if feedback is not None and feedback.isCanceled():
            log.info("Canceled by user - skipping smoothing and polygonizing")
            return output_files

        # hmax: starting value at the highest tree of each stand
        hmax = np.zeros(shape, dtype=np.uint8)
        for (_, hmax_stand, _), top in zip(stands, tops):
            hmax[top // width - pad, top % width - pad] = min(255, int(hmax_stand + 0.5))
        helper.store_raster(hmax, output_files["hmax"], vhm_projection, geotransform, gdal.GDT_Byte)
        del hmax

        # hdom per pixel, only to look at: needs no array of its own, looked up from the stand number
        inside = (slice(pad, pad + shape[0]), slice(pad, pad + shape[1]))
        if not del_tmp:
            table = np.zeros(stand_nbr + 1, dtype=np.uint8)
            for number, _, hdom_stand in stands:
                table[number] = min(255, int(hdom_stand + 0.5))
            helper.store_raster(table[stand.reshape(-1, width)[inside]], temp_output_files["hdom"], vhm_projection,
                                geotransform, gdal.GDT_Byte)

        # Assign remaining pixels to last stand number
        stand[(vhm >= 0) & (stand == 0)] = stand_nbr
        del vhm
        stand = stand.reshape(-1, width)[inside].copy()

        # Save results
        helper.store_raster(stand, output_files["raw_classified"], vhm_projection, geotransform, gdal.GDT_UInt32)
        log.info(f"--- {self._get_elapsed_time(start_time)} minutes, raw_classified, hmax and hdom saved  ---")

        # ------- SMOOTHING -------#

        # focal majority for all pixels where no stand was found (last stand number)
        helper.focal_majority_inplace(stand, 3, stand_nbr, 0)
        helper.store_raster(stand, output_files["smooth_1"], vhm_projection, geotransform, gdal.GDT_UInt32)

        # focal majority for all pixels
        helper.focal_majority_inplace(stand, 3, None, 0)
        helper.store_raster(stand, output_files["smooth_2"], vhm_projection, geotransform, gdal.GDT_UInt32)
        del stand

        log.info(f"--- {self._get_elapsed_time(start_time)} minutes, raster smoothed and saved  ---")

        # ------- POLYGONIZE, ADD ATTRIBUTES -------#

        # polygonize the raster -> to vector file
        helper.polygonize(output_files["smooth_2"], output_files["stand_boundaries"])
        log.info(f"--- {self._get_elapsed_time(start_time)} minutes, stand boundaries vector file saved ---")

        # add stand information to polygon vector file
        helper.add_stand_attributes(output_files["stand_boundaries"], stands, stand_nbr)
        log.info(f"--- {self._get_elapsed_time(start_time)} minutes, stand attributes added ---")

        # zonal statistics for vhm per polygon, which is later used to calculate remainder hmax & hdom
        helper.add_vhm_stats(output_files["stand_boundaries"],
                             temp_output_files['stand_boundaries_stat'],
                             input_vhm_raster)
        log.info(f"--- {self._get_elapsed_time(start_time)} minutes, vhm stats calculated ---")

        return output_files

    def classify_pixels(self, vhm, width, pad, seeds, seed_values, stand_nbr,
                        min_tol, max_tol, min_corr, max_corr, min_valid_cells, min_cells_per_stand,
                        zone, coniferous, stand, stands, tops, feedback=None):
        """
        Region growing from the highest pixel downwards. Works on whole rings of the breadth-first queue instead
        of pixel by pixel: once the reference value of a stand is set (after its first window), the cells that can
        join it do not change any more, so a ring can be evaluated in one go. The order of the queue (and with it
        the position of the highest tree) is the same as in the pixel by pixel version.

        vhm, stand, zone, coniferous: flat arrays of rasters with a margin of pad cells (width: columns with margin).
        seeds, seed_values: starting pixels (index in these arrays), highest first.
        Writes to stand, stands ([number, hmax, hdom]) and tops (index of the highest tree), returns the next number.
        Memory: only seeds x 2 bytes in addition to the arguments, everything that depends on the height of a
        seed (limits, window) is looked up in a table.
        """
        log = logging.getLogger(self.name())
        n_pixels = len(seeds)

        # limits and window size per height
        if np.issubdtype(seed_values.dtype, np.integer):
            code = seed_values
            heights = np.arange(int(seed_values.max(initial=0)) + 1)
        else:
            heights, code = np.unique(seed_values, return_inverse=True)
            code = code.astype(np.int32)
        window_of = np.array([helper.getWindowSize(float(h)) for h in heights], dtype=np.int32)
        limits = [_limits(float(h), min_tol, max_tol, min_corr, max_corr, vhm.dtype) for h in heights]
        lower = np.array([lo for lo, _ in limits], dtype=vhm.dtype)
        upper = np.array([up for _, up in limits], dtype=vhm.dtype)
        windows = {}
        for s in range(3, 2 * pad + 2, 2):
            h = s // 2
            offsets = (np.arange(-h, h + 1)[:, None] * width + np.arange(-h, h + 1)[None, :]).ravel()
            windows[s] = (offsets, int(round(s * s * min_valid_cells)))

        # Pre-selection of the seeds: the number of similar cells in the window can only get smaller with the
        # stands classified before, so seeds with too few of them from the start can be skipped.
        # Pixels closer to the upper/left raster edge than the half window are not grown from (as before:
        # their window starts at a negative index and is empty)
        LOW, HIGH = 1, 2  # broadleaved, coniferous
        conif_low = conif_high = seed_conif = None
        if coniferous is not None:
            conif_low = (coniferous >= 0) & (coniferous <= 50)
            conif_high = (coniferous >= 50) & (coniferous <= 100)
            seed_conif = np.zeros(n_pixels, dtype=np.uint8)
        candidate = np.zeros(n_pixels, dtype=bool)
        for start in range(0, n_pixels, 200000):
            chunk_code = code[start:start + 200000]
            chunk_window = window_of[chunk_code]
            chunk_seeds = seeds[start:start + 200000]
            rows, cols = chunk_seeds // width - pad, chunk_seeds % width - pad
            for s in np.unique(chunk_window).tolist():
                offsets, min_count = windows[s]
                part = np.flatnonzero((chunk_window == s) & (rows >= s // 2) & (cols >= s // 2))
                idx = chunk_seeds[part].astype(np.int64)
                lo, up = lower[chunk_code[part]], upper[chunk_code[part]]
                count, count_low, count_high = (np.zeros(len(part), dtype=np.int32) for _ in range(3))
                conif_sum = np.zeros(len(part), dtype=np.int64)
                for offset in offsets:
                    cells = idx + offset
                    v = vhm[cells]
                    similar = (v >= lo) & (v <= up)
                    count += similar
                    if coniferous is not None:
                        conif_sum += np.where(similar, coniferous[cells], 0)
                        count_low += similar & conif_low[cells]
                        count_high += similar & conif_high[cells]
                if coniferous is not None:
                    mean = np.where(count > 0, conif_sum / np.maximum(count, 1), 50)
                    low, high = (mean >= 0) & (mean <= 20), (mean >= 80) & (mean <= 100)
                    seed_conif[start + part] = np.where(low, LOW, np.where(high, HIGH, 0))
                    count = np.where(low, count_low, np.where(high, count_high, 0))
                candidate[start + part] = count > min_count

        candidates = np.flatnonzero(candidate)
        del candidate
        log.info(f"{len(candidates)} of {n_pixels} pixels are possible starting points")
        next_progress = progress_step = max(1, len(candidates) // 10)
        # Scalars in the data type of the arrays: numpy would look for a common type again in every comparison, which
        # takes as long as the comparison of a window of 25 cells itself
        nothing = np.int32(0)
        # (and lists: reading one element of an array takes several times as long)
        window_list, lower_list, upper_list = window_of.tolist(), list(lower), list(upper)
        for n, i, seed in self._free_seeds(candidates, seeds, stand):
            # check for cancellation between stands
            if feedback is not None and feedback.isCanceled():
                log.info(f"Canceled by user after {n} of {len(candidates)} starting points")
                break
            if n >= next_progress:
                log.info(f"{n // progress_step * 10}% of the starting points processed, "
                         f"value {round(float(seed_values[i]), 1)}, standNbr {stand_nbr}")
                next_progress = (n // progress_step + 1) * progress_step
            if stand[seed] != 0:
                continue

            # first window: similar to the starting pixel
            c = int(code[i])
            offsets, min_count = windows[window_list[c]]
            cells = seed + offsets
            v = vhm[cells]
            match = (v >= lower_list[c]) & (v <= upper_list[c]) & (stand[cells] == nothing)
            conif_ok = None
            if coniferous is not None:
                conif_ok = conif_low if seed_conif[i] == LOW else conif_high
                match &= conif_ok[cells]
            if zone is not None:
                match &= zone[cells] == zone[seed]
            count = np.count_nonzero(match)
            if count <= min_count:
                continue
            ring = cells[match]
            this_stand = np.int32(stand_nbr)
            stand[ring] = this_stand
            queue = [np.array([seed], dtype=ring.dtype), ring]

            # reference value for all further windows: mean of the first one
            value = float(np.add.reduce(v[match], dtype=np.float64)) / count  # np.mean() without its overhead
            window = helper.getWindowSize(value)
            offsets, min_count = windows[window]
            half = window // 2
            lo, up = _limits(value, min_tol, max_tol, min_corr, max_corr, vhm.dtype)

            while ring.size:
                cells = ring[:, None] + offsets
                v = vhm[cells]
                s_cells = stand[cells]
                free = s_cells == nothing
                match = (v >= lo) & (v <= up) & (free | (s_cells == this_stand))
                if conif_ok is not None:
                    match &= conif_ok[cells]
                if zone is not None:
                    match &= zone[cells] == zone[ring][:, None]
                grow = np.count_nonzero(match, axis=1) > min_count
                grow &= (ring // width - pad >= half) & (ring % width - pad >= half)
                new = cells[grow][(match & free)[grow]]
                if new.size == 0:
                    break
                # keep the first occurrence of each cell, in queue order
                new = new[np.sort(np.unique(new, return_index=True)[1])]
                stand[new] = this_stand
                queue.append(new)
                ring = new

            classified = np.concatenate(queue)
            # a minimum amount of pixels is needed, otherwise reset classification
            if len(classified) - 1 >= min_cells_per_stand:
                # hmax: starting value of the stand, hdom: mean height of all its cells
                stands.append([stand_nbr, float(seed_values[i]),
                               float(np.add.reduce(vhm[classified], dtype=np.float64)) / len(classified)])
                tops.append(int(classified[-1]))
                stand_nbr += 1
            else:
                stand[classified] = 0

        return stand_nbr

    @staticmethod
    def _free_seeds(candidates, seeds, stand, block=1000):
        """
        (position, number, index) of the starting points that do not belong to a stand yet, as Python integers: numpy
        needs several times as long to read an element with an int32 scalar as index than with a Python integer.
        Most candidates are part of a stand when it is their turn: they are left out block by block.
        """
        for start in range(0, len(candidates), block):
            numbers = candidates[start:start + block]
            cells = seeds[numbers]
            free = np.flatnonzero(stand[cells] == 0)
            yield from zip((start + free).tolist(), numbers[free].tolist(), cells[free].tolist())

    @staticmethod
    def _load_vhm(band, vhm_min_height, vhm_max_height):
        """
        VHM in the data type of the raster (int8 or int16, float32; uint8 as int16), unrealistic values set to 0, NoData as
        NaN or, for integers, as the lowest number of the data type.
        """
        data = band.ReadAsArray()
        nodata = band.GetNoDataValue()
        nodata_cells = data == nodata if nodata is not None else None
        if np.issubdtype(data.dtype, np.floating):
            no_match = np.nan
        else:
            if data.dtype not in (np.int8, np.int16):
                data = data.astype(np.int16 if data.dtype == np.uint8 else np.int64)
            no_match = np.iinfo(data.dtype).min
        data[(data < vhm_min_height) | (data > vhm_max_height)] = 0
        if nodata_cells is not None:
            data[nodata_cells] = no_match
        return data

    @staticmethod
    def _get_elapsed_time(start_time):
        """
        return the elapsed minutes between the start time and now
        """
        return round((time.time() - start_time) / 60, 2)

    @staticmethod
    def _load_raster(raster_path, dtype):
        """
        Load a raster file and read the data from its first band
        """
        dataset = gdal.Open(raster_path, gdal.GA_ReadOnly)
        data = dataset.GetRasterBand(1).ReadAsArray()
        return data if dtype is None else data.astype(dtype)


def _limits(value, min_tol, max_tol, min_corr, max_corr, dtype):
    """
    Limits (lowest, highest) of the heights similar to value, as the numbers of dtype next to the exact limits on the
    inner side: comparing the VHM in its own data type gives the same result as in float64.
    """
    lo = (value - value * min_tol) - min_corr
    up = (value + value * max_tol) + max_corr
    if dtype.kind == 'i':
        highest = (1 << (8 * dtype.itemsize - 1)) - 1  # (the lowest number of the data type is NoData)
        return dtype.type(min(max(math.ceil(lo), -highest), highest)), \
            dtype.type(min(max(math.floor(up), -highest), highest))
    low, high = dtype.type(lo), dtype.type(up)
    if low < lo:
        low = np.nextafter(low, dtype.type(np.inf))
    if high > up:
        high = np.nextafter(high, dtype.type(-np.inf))
    return low, high
