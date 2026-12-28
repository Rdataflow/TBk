# -*- coding: utf-8 -*-
"""Run «Generate BK» without GUI with the parameters of a TOML config file.

    python3 tbk_qgis/test/run_config.py <config.toml> [--set name=value ...]

--set replaces single parameters of the file (value in TOML syntax, plain text is taken as string), e.g.
    --set output_root=/tmp/new --set calc_local_density=true --set n_workers=2

Needs the Python of a QGIS installation with the GRASS provider. If QGIS is not installed in /usr, set QGIS_PREFIX_PATH.
Two results can be compared with compare_results.py.
"""

import argparse
import os
import pathlib
import shutil
import sys
import time
import traceback

import toml

parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument('config')
parser.add_argument('--set', action='append', default=[], metavar='name=value')
args = parser.parse_args()

config = toml.load(args.config)
for item in args.set:
    name, value = item.split('=', 1)
    try:
        config[name] = toml.loads(f"value = {value}")['value']
    except toml.TomlDecodeError:
        config[name] = value
os.makedirs(config['output_root'], exist_ok=True)

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from qgis.core import QgsApplication, QgsProcessingFeedback, QgsProcessingUtils

QgsApplication.setPrefixPath(os.environ.get('QGIS_PREFIX_PATH', '/usr'), True)
qgs = QgsApplication([], False)
qgs.initQgis()
sys.path.append(os.path.join(QgsApplication.pkgDataPath(), 'python', 'plugins'))
sys.path.insert(0, pathlib.Path(__file__).resolve().parents[2].as_posix())

import processing
from processing.core.Processing import Processing
from grassprovider.grass_provider import GrassProvider
from tbk_qgis.tbk_qgis_provider import TBkProvider

Processing.initialize()
registry = QgsApplication.processingRegistry()
providers = [TBkProvider()]  # keep a reference, otherwise they are garbage collected
if registry.providerById('grass') is None:
    providers.append(GrassProvider())
for provider in providers:
    registry.addProvider(provider)

algorithm = registry.createAlgorithmById('TBk:Generate BK')
parameters = {p.name(): p.defaultValue() for p in algorithm.parameterDefinitions()}
parameters.update(config)

start = time.time()
exit_code = 0
try:
    processing.run('TBk:Generate BK', parameters, feedback=QgsProcessingFeedback())
    print(f"Finished in {time.time() - start:.1f} s: {config['output_root']}")
except BaseException:
    traceback.print_exc()
    exit_code = 1
# skip the QGIS cleanup, which can crash without GUI, but delete its temporary folder
shutil.rmtree(QgsProcessingUtils.tempFolder(), ignore_errors=True)
sys.stdout.flush()
sys.stderr.flush()
os._exit(exit_code)
