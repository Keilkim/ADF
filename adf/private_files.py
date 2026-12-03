"""Temporary PDF working files that belong to the current user."""
import os
from pathlib import Path
import shutil
import stat
import tempfile
from threading import Lock
import time
from weakref import WeakSet


# scripts/bench_pdf_memory.py, Windows 11, NVMe SSD, file cache warm, median of 3:
#   size MiB   first page s (memory / working copy)   peak private MiB over baseline
#      18           0.020 / 0.044                          +31 / +13
#      33           0.024 / 0.049                          +46 / +13
#      66           0.036 / 0.072                          +79 / +13
#      96           0.053 / 0.086                         +109 / +13
#     129           0.079 / 0.095                         +142 / +13
#     192           0.100 / 0.123                         +205 / +13
#     258           0.131 / 0.152                         +271 / +13
# A working copy costs a fixed 15-35 ms (private folder and the extra write) and
# keeps the peak flat; a buffer costs its whole size. Up to 64 MiB the buffer
# shows the first page up to twice as fast for at most ~80 MiB; past it the
# time saved stays ~20 ms while memory keeps growing, so larger files use a
# working copy. 192 MiB bounds all buffers together to three such files.
PDF_MEMORY_FILE_BYTES = 64 * 1024 * 1024
PDF_MEMORY_TOTAL_BYTES = 192 * 1024 * 1024
_reservations = WeakSet()
_budget_lock = Lock()


class _PdfReservation:
    def __init__(self, size):
        self.size = size


def reserve_pdf_bytes(size):
    """Hold input-buffer space as long as the document or reader uses it."""
    with _budget_lock:
        if (size <= PDF_MEMORY_FILE_BYTES
                and sum(item.size for item in tuple(_reservations)) + size <= PDF_MEMORY_TOTAL_BYTES):
            reservation = _PdfReservation(size)
            _reservations.add(reservation)
            return reservation
    return None


def restrict_worker_directory(folder):
    """Keep snapshots and short-lived password requests private to this user."""
    if os.name != 'nt':
        os.chmod(folder, 0o700)
        return
    import ctypes
    from ctypes import wintypes

    security = ctypes.WinDLL('advapi32', use_last_error=True)
    security.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.DWORD)]
    security.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    security.SetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
    security.SetFileSecurityW.restype = wintypes.BOOL
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    descriptor = ctypes.c_void_p()
    # A protected DACL grants inheritable full access only to the owner.
    if not security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            'D:P(A;OICI;FA;;;OW)', 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not security.SetFileSecurityW(str(folder), 0x80000004, descriptor):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.LocalFree(descriptor)


def inherit_folder_access(path):
    """Replace a file's own ACL with the one its folder passes on.

    A result created in a private folder and linked into place keeps that
    folder's owner-only ACL; other saves create their file in the destination.
    """
    if os.name != 'nt':
        return
    import ctypes
    from ctypes import wintypes

    security = ctypes.WinDLL('advapi32', use_last_error=True)
    security.InitializeAcl.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD]
    security.InitializeAcl.restype = wintypes.BOOL
    security.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p]
    security.SetNamedSecurityInfoW.restype = wintypes.DWORD
    acl = (wintypes.DWORD * 2)()  # an ACL header, no entries
    if not security.InitializeAcl(acl, ctypes.sizeof(acl), 2):
        raise ctypes.WinError(ctypes.get_last_error())
    # DACL_SECURITY_INFORMATION | UNPROTECTED_DACL_SECURITY_INFORMATION on
    # SE_FILE_OBJECT: no explicit entries, every entry inherited from the folder.
    error = security.SetNamedSecurityInfoW(str(path), 1, 0x20000004, None, None, acl, None)
    if error:
        raise ctypes.WinError(error)


WORKING_PREFIX = 'adf-pdf-'
STALE_WORKING_SECONDS = 24 * 60 * 60
_stale_sweep_lock = Lock()
_stale_swept = False


def remove_stale_working_folders(directory=None, *, max_age=STALE_WORKING_SECONDS, now=None):
    """Remove the working-copy folders a killed XDF left in TEMP; return them.

    Only folders named exactly like a working copy and untouched for
    `max_age` seconds. Only on Windows: there the copy an open document still
    reads cannot be deleted, so a long-running window keeps its copy. Elsewhere
    an open file can be unlinked, and the system cleans TEMP itself.
    """
    if os.name != 'nt':
        return []
    directory = Path(directory if directory is not None else tempfile.gettempdir())
    limit = (time.time() if now is None else now) - max_age
    removed = []
    for name in _names_starting_with(directory, WORKING_PREFIX):
        path = directory / name
        try:
            # lstat never follows a link or junction; neither is ever removed.
            status = os.lstat(path)
        except OSError:
            continue
        if (not name.startswith(WORKING_PREFIX) or not stat.S_ISDIR(status.st_mode)
                or status.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or status.st_mtime > limit):
            continue
        shutil.rmtree(path, ignore_errors=True)
        if not os.path.lexists(path):
            removed.append(str(path))
    return removed


def _names_starting_with(directory, prefix):
    """Names in a Windows folder that start with `prefix`, matched by Windows.

    os.scandir hands every TEMP entry to Python and takes the GIL back for
    each one; next to a busy GUI thread a large TEMP then takes seconds.
    """
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.FindFirstFileExW.argtypes = [wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(wintypes.WIN32_FIND_DATAW),
                                        ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.FindFirstFileExW.restype = wintypes.HANDLE
    kernel.FindNextFileW.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.WIN32_FIND_DATAW)]
    kernel.FindNextFileW.restype = wintypes.BOOL
    kernel.FindClose.argtypes = [wintypes.HANDLE]
    kernel.FindClose.restype = wintypes.BOOL
    found = wintypes.WIN32_FIND_DATAW()
    # FindExInfoBasic, FindExSearchNameMatch, FIND_FIRST_EX_LARGE_FETCH.
    handle = kernel.FindFirstFileExW(str(Path(directory) / f'{prefix}*'), 1, ctypes.byref(found), 0, None, 2)
    if handle is None or handle == wintypes.HANDLE(-1).value:
        return []
    names = []
    try:
        while True:
            names.append(found.cFileName)
            if not kernel.FindNextFileW(handle, ctypes.byref(found)):
                return names
    finally:
        kernel.FindClose(handle)


def _sweep_stale_working_folders_once():
    global _stale_swept
    with _stale_sweep_lock:
        if _stale_swept:
            return
        _stale_swept = True
    try:
        remove_stale_working_folders()
    except Exception:
        pass  # Cleanup is a courtesy; it must never stop a document opening.


class WorkingPdf:
    def __init__(self, folder=None):
        # In a given folder (one its owner removes), not TEMP, when the creator
        # may be killed before its own cleanup runs.
        if folder is None:
            _sweep_stale_working_folders_once()
        self.directory = tempfile.TemporaryDirectory(prefix='.adf-pdf-' if folder else WORKING_PREFIX, dir=folder)
        try:
            restrict_worker_directory(self.directory.name)
        except BaseException:
            self.directory.cleanup()
            raise
        self.path = Path(self.directory.name) / 'document.pdf'

    def close(self):
        self.directory.cleanup()
