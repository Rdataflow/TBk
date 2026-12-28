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

        # Load VHM data
        vhm_dataset = gdal.Open(input_vhm_raster, GA_ReadOnly)
        vhm_band = vhm_dataset.GetRasterBand(1)
        vhm_data = vhm_band.ReadAsArray().astype(float)  # format: data[row, col] -> data[y, x]
        geotransform = vhm_dataset.GetGeoTransform()
        vhm_projection = vhm_dataset.GetProjection()

        log.info(f"VHM raster info: "
                 f"{vhm_dataset.RasterCount} bands, "
                 f"{vhm_data.shape[0]} rows x {vhm_data.shape[1]} cols, "
                 f"{geotransform[1]} resolution, "
                 f"X: {round(geotransform[0], 2)}, "
                 f"Y: {round(geotransform[3], 2)}, "
                 f"CRS: {osr.SpatialReference(wkt=vhm_projection).GetAttrValue('projcs')}")

        # handle unrealistic values and NoData values
        nodata_value = vhm_band.GetNoDataValue()
        vhm_data[vhm_data == nodata_value] = np.nan
        tmp_zero_mask = (vhm_data < vhm_min_height) | (vhm_data > vhm_max_height)
        vhm_data[tmp_zero_mask] = 0

        # Sort VHM data (biggest tree on top)
        sorted_vhm_data = helper.getSortedList(vhm_data, vhm_data.size)

        # Init stand, hmax, hdom arrays
        stand = np.zeros(vhm_data.shape, dtype=int)
        hmax = np.zeros(vhm_data.shape, dtype=float)
        hdom = np.zeros(vhm_data.shape, dtype=float)

        # Init list to store stand information [ID, hmax, hdom]
        stands = []

        # if provided, load zone raster
        zone = np.ones(vhm_data.shape, dtype=int)
        if zone_raster:
            zone = self._load_raster(zone_raster, int)
            if not helper.compare_raster(input_vhm_raster, zone_raster):
                log.warning("VHM and ZONE raster have different extents and/or projections!")

        # if provided, load coniferous raster
        coniferous_data = None
        if coniferous_raster_file:
            coniferous_data = self._load_raster(coniferous_raster_file, int)

            if not helper.compare_raster(input_vhm_raster, coniferous_raster_file):
                log.warning("VHM and MG raster have different extents and/or projections!")

        log.info(f"--- {self._get_elapsed_time(start_time)} minutes, input data loaded---")

        # ------- STAND CLASSIFICATION -------#

        # Init stand number with one
        stand_nbr = 1

        if coniferous_data is not None:
            log.info("pre-classification with mixture information...")
            stand, stand_nbr, stands, hdom, hmax = self.classify_pixels(vhm_data, sorted_vhm_data, stand_nbr,
                                                                        min_tol, max_tol, min_corr, max_corr,
                                                                        min_valid_cells, min_cells_per_pure_stand,
                                                                        zone, coniferous_data,
                                                                        stand, stands, hdom, hmax, feedback)

        if feedback is not None and feedback.isCanceled():
            log.info("Canceled by user - skipping remaining classification, smoothing and polygonizing")
            return output_files

        log.info("classification without mixture information...")
        stand, stand_nbr, stands, hdom, hmax = self.classify_pixels(vhm_data, sorted_vhm_data, stand_nbr,
                                                                    min_tol, max_tol, min_corr, max_corr,
                                                                    min_valid_cells, min_cells_per_stand,
                                                                    zone, None,
                                                                    stand, stands, hdom, hmax, feedback)

        log.info(f"--- {self._get_elapsed_time(start_time)} minutes, classification finished ---")

        if feedback is not None and feedback.isCanceled():
            log.info("Canceled by user - skipping smoothing and polygonizing")
            return output_files

        # Assign remaining pixels to last stand number
        m_tmp = (vhm_data >= 0) & (stand == 0)
        stand[m_tmp] = stand_nbr

        # Save results
        helper.store_raster(stand, output_files["raw_classified"], vhm_projection, geotransform, gdal.GDT_UInt32)
        helper.store_raster(hmax, output_files["hmax"], vhm_projection, geotransform, gdal.GDT_Byte)
        helper.store_raster(hdom, temp_output_files["hdom"], vhm_projection, geotransform, gdal.GDT_Byte)
        log.info(f"--- {self._get_elapsed_time(start_time)} minutes, raw_classified, hmax and hdom saved  ---")

        # ------- SMOOTHING -------#

        # focal majority for all pixels where no stand was found (last stand number)
        stand = helper.focal_majority(stand, 3, stand_nbr, 0)
        helper.store_raster(stand, output_files["smooth_1"], vhm_projection, geotransform, gdal.GDT_UInt32)

        # focal majority for all pixels
        stand = helper.focal_majority(stand, 3, None, 0)
        helper.store_raster(stand, output_files["smooth_2"], vhm_projection, geotransform, gdal.GDT_UInt32)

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

    def classify_pixels(self,
                        vhm_data,
                        sorted_vhm_data,
                        stand_nbr,
                        min_tol,
                        max_tol,
                        min_corr,
                        max_corr,
                        min_valid_cells,
                        min_cells_per_stand,
                        zone,
                        coniferous_data,
                        stand,
                        stands,
                        hdom,
                        hmax,
                        feedback=None):

        """
        Region growing from the highest pixel downwards. Works on whole rings of the breadth-first queue instead
        of pixel by pixel: once the reference value of a stand is set (after its first window), the cells that can
        join it do not change any more, so a ring can be evaluated in one go. The order of the queue (and with it
        the position of the highest tree) is the same as in the pixel by pixel version.
        """
        log = logging.getLogger(self.name())
        rows_n, cols_n = vhm_data.shape
        n_pixels = len(sorted_vhm_data)

        # arrays with a NaN margin as wide as the largest half window: cells outside the raster never match
        max_window = helper.getWindowSize(np.nanmax(vhm_data)) if n_pixels else 3
        pad = max_window // 2
        width = cols_n + 2 * pad
        vhm = np.pad(vhm_data, pad, constant_values=np.nan)
        # Pixels closer to the upper/left raster edge than the half window are not grown from (as before:
        # their window starts at a negative index and is empty)
        vhm_shape = vhm.shape
        vhm = vhm.ravel()
        stand_flat = np.pad(stand, pad).ravel()
        zone_flat = None if (zone == zone.flat[0]).all() else np.pad(zone, pad).ravel()
        windows = {}
        for s in range(3, max_window + 1, 2):
            h = s // 2
            offsets = (np.arange(-h, h + 1)[:, None] * width + np.arange(-h, h + 1)[None, :]).ravel()
            windows[s] = (offsets, int(round(s * s * min_valid_cells)))

        # seeds: pixels of sorted_vhm_data (highest first) as flat index and value
        seed_values = sorted_vhm_data[:, 0]
        seed_rows = sorted_vhm_data[:, 1].astype(np.int64)
        seed_cols = sorted_vhm_data[:, 2].astype(np.int64)
        seeds = (seed_rows + pad) * width + seed_cols + pad
        seed_window = np.array([helper.getWindowSize(v) for v in np.unique(seed_values)], dtype=int)[
            np.unique(seed_values, return_inverse=True)[1]] if n_pixels else np.zeros(0, dtype=int)
        lower = (seed_values - seed_values * min_tol) - min_corr
        upper = (seed_values + seed_values * max_tol) + max_corr

        # Pre-selection of the seeds: the number of similar cells in the window can only get smaller with the
        # stands classified before, so seeds with too few of them from the start can be skipped
        conif_low = conif_high = None
        seed_conif = np.zeros(n_pixels, dtype=np.int8)  # 1: broadleaved, 2: coniferous
        if coniferous_data is not None:
            conif = np.pad(coniferous_data, pad, constant_values=-1).ravel()
            conif_low = (conif >= 0) & (conif <= 50)
            conif_high = (conif >= 50) & (conif <= 100)
        candidate = np.zeros(n_pixels, dtype=bool)
        for s, (offsets, min_count) in windows.items():
            of_size = np.flatnonzero((seed_window == s) & (seed_rows >= s // 2) & (seed_cols >= s // 2))
            for part in np.array_split(of_size, len(of_size) // 200000 + 1):
                idx, lo, up = seeds[part], lower[part], upper[part]
                count, count_low, count_high = (np.zeros(len(part), dtype=np.int32) for _ in range(3))
                conif_sum = np.zeros(len(part), dtype=np.int64)
                for offset in offsets:
                    cells = idx + offset
                    v = vhm[cells]
                    similar = (v >= lo) & (v <= up)
                    count += similar
                    if coniferous_data is not None:
                        conif_sum += np.where(similar, conif[cells], 0)
                        count_low += similar & conif_low[cells]
                        count_high += similar & conif_high[cells]
                if coniferous_data is not None:
                    mean = np.where(count > 0, conif_sum / np.maximum(count, 1), 50)
                    low, high = (mean >= 0) & (mean <= 20), (mean >= 80) & (mean <= 100)
                    seed_conif[part] = np.where(low, 1, np.where(high, 2, 0))
                    count = np.where(low, count_low, np.where(high, count_high, 0))
                candidate[part] = count > min_count

        candidates = np.flatnonzero(candidate)
        log.info(f"{len(candidates)} of {n_pixels} pixels are possible starting points")
        progress_step = max(1, len(candidates) // 10)
        for n, i in enumerate(candidates.tolist()):
            # check for cancellation between stands
            if n % 256 == 0 and feedback is not None and feedback.isCanceled():
                log.info(f"Canceled by user after {n} of {len(candidates)} starting points")
                break
            if n % progress_step == 0 and n:
                log.info(f"{n // progress_step * 10}% of the starting points processed, "
                         f"value {round(float(seed_values[i]), 1)}, standNbr {stand_nbr}")

            seed = seeds[i]
            if stand_flat[seed] != 0:
                continue

            # first window: similar to the starting pixel
            offsets, min_count = windows[seed_window[i]]
            cells = seed + offsets
            v = vhm[cells]
            match = (v >= lower[i]) & (v <= upper[i]) & (stand_flat[cells] == 0)
            conif_ok = None
            if coniferous_data is not None:
                conif_ok = conif_low if seed_conif[i] == 1 else conif_high
                match &= conif_ok[cells]
            if zone_flat is not None:
                match &= zone_flat[cells] == zone_flat[seed]
            if np.count_nonzero(match) <= min_count:
                continue
            ring = cells[match]
            stand_flat[ring] = stand_nbr
            queue = [seed.reshape(1), ring]

            # reference value for all further windows: mean of the first one
            value = np.mean(v[match])
            window = helper.getWindowSize(value)
            offsets, min_count = windows[window]
            half = window // 2
            lo = (value - value * min_tol) - min_corr
            up = (value + value * max_tol) + max_corr

            while ring.size:
                cells = ring[:, None] + offsets
                v = vhm[cells]
                s_cells = stand_flat[cells]
                free = s_cells == 0
                match = (v >= lo) & (v <= up) & (free | (s_cells == stand_nbr))
                if conif_ok is not None:
                    match &= conif_ok[cells]
                if zone_flat is not None:
                    match &= zone_flat[cells] == zone_flat[ring][:, None]
                grow = np.count_nonzero(match, axis=1) > min_count
                if half and pad:
                    grow &= (ring // width - pad >= half) & (ring % width - pad >= half)
                new = cells[grow][(match & free)[grow]]
                if new.size == 0:
                    break
                # keep the first occurrence of each cell, in queue order
                new = new[np.sort(np.unique(new, return_index=True)[1])]
                stand_flat[new] = stand_nbr
                queue.append(new)
                ring = new

            classified = np.concatenate(queue)
            # a minimum amount of pixels is needed, otherwise reset classification
            if len(classified) - 1 >= min_cells_per_stand:
                rows, cols = classified // width - pad, classified % width - pad
                # hmax: starting value of the stand, hdom: mean height of all its cells
                hmax_stand = seed_values[i]
                hdom_stand = np.mean(vhm[classified])
                stands.append([stand_nbr, hmax_stand, hdom_stand])
                hmax[rows[-1], cols[-1]] = hmax_stand
                hdom[rows, cols] = hdom_stand
                stand_nbr += 1
            else:
                stand_flat[classified] = 0

        stand[:] = stand_flat.reshape(vhm_shape)[pad:pad + rows_n, pad:pad + cols_n]
        return stand, stand_nbr, stands, hdom, hmax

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
        band = dataset.GetRasterBand(1)
        return band.ReadAsArray().astype(dtype)
