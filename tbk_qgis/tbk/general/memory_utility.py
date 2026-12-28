"""
Release memory and files between the steps of long workflows.
"""

import ctypes
import ctypes.util

from qgis.PyQt.QtCore import QCoreApplication, QEvent, QThread
from qgis.core import QgsMapLayer


def release_unused_layers(context, layers_before, variables=(), keep_ids=()):
    """
    Release what a long tool or workflow step no longer needs:

    - the layers added to the context's temporary layer store since layers_before (ids), except the layers among
      variables (e.g. locals() of the caller) and keep_ids: Processing keeps every TEMPORARY_OUTPUT there until
      the context ends, also of child algorithms.
    - the files QGIS keeps open for deleted layers: the OGR connection pool closes them with deleteLater(), which
      needs the event loop. Only done if no event loop runs in this thread (scripts, qgis_process, TBk workers);
      in the QGIS window the event loop does it.
    - the freed memory: glibc keeps it for reuse otherwise (Linux only, no effect elsewhere).
    """
    if context is not None:
        store = context.temporaryLayerStore()
        keep = {value.id() for value in variables if isinstance(value, QgsMapLayer)} | set(keep_ids)
        store.removeMapLayersById([layer_id for layer_id in store.mapLayers()
                                   if layer_id not in layers_before and layer_id not in keep])
    app = QCoreApplication.instance()
    if app is not None and QThread.currentThread() == app.thread() and QThread.currentThread().loopLevel() == 0:
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    try:
        ctypes.CDLL(ctypes.util.find_library('c') or 'libc.so.6').malloc_trim(0)
    except (OSError, AttributeError):  # not glibc
        pass
