"""
Release memory and files between the steps of long workflows.
"""

import ctypes
import ctypes.util
import os
import re
import subprocess
import sys

from qgis.PyQt.QtCore import QCoreApplication, QEvent, QThread
from qgis.core import QgsMapLayer


def free_memory_mb():
    """
    Memory of this computer that new processes can use without swapping [MB], including file caches. None if unknown.
    Without psutil: QGIS for Windows and macOS does not include it.
    """
    try:
        if os.name == 'nt':
            return _free_memory_windows() / 2 ** 20
        if sys.platform == 'darwin':
            return _free_memory_macos(subprocess.run(['/usr/bin/vm_stat'], capture_output=True, text=True,
                                                     check=True, timeout=10).stdout) / 2 ** 20
        with open('/proc/meminfo') as f:
            return int(re.search(r'^MemAvailable:\s+(\d+)', f.read(), re.MULTILINE).group(1)) / 1024
    except (OSError, subprocess.SubprocessError, AttributeError):  # AttributeError: value not found
        return None


def _free_memory_windows():
    class MemoryStatusEx(ctypes.Structure):
        _fields_ = [('dwLength', ctypes.c_uint32), ('dwMemoryLoad', ctypes.c_uint32)] + [
            (name, ctypes.c_uint64) for name in ('ullTotalPhys', 'ullAvailPhys', 'ullTotalPageFile', 'ullAvailPageFile',
                                                 'ullTotalVirtual', 'ullAvailVirtual', 'ullAvailExtendedVirtual')]

    status = MemoryStatusEx(dwLength=ctypes.sizeof(MemoryStatusEx))
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        raise OSError("GlobalMemoryStatusEx failed")
    # ullAvailPageFile: RAM and page file not promised to a process yet. Windows refuses more than that.
    return min(status.ullAvailPhys, status.ullAvailPageFile)


def _free_memory_macos(vm_stat):
    """Free and inactive pages in the output of vm_stat, the same as psutil counts as available."""
    page_size = int(re.search(r'page size of (\d+) bytes', vm_stat).group(1))
    return page_size * sum(int(re.search(rf'^Pages {name}:\s+(\d+)', vm_stat, re.MULTILINE).group(1))
                           for name in ('free', 'speculative', 'inactive'))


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
