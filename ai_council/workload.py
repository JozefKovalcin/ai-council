from contextlib import contextmanager, nullcontext
import os

from .providers import ProviderError
from .sessions import DATABASE


LOCK_PATH = DATABASE.with_suffix(".lock")
_BUSY_MESSAGE = "Another AI Council workload already holds the Ollama lock."

if os.name == "nt":
    from ctypes import WinDLL, wintypes
    from threading import Lock

    _HOST_MUTEX_NAME = r"Global\AI Council Ollama Workload"
    _SYNCHRONIZE = 0x00100000
    _WAIT_OBJECT_0 = 0x00000000
    _WAIT_ABANDONED = 0x00000080
    _WAIT_TIMEOUT = 0x00000102
    _process_slot = Lock()

    _kernel32 = WinDLL("kernel32")
    _kernel32.CreateMutexExW.argtypes = (
        wintypes.LPVOID, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
    )
    _kernel32.CreateMutexExW.restype = wintypes.HANDLE
    _kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    _kernel32.WaitForSingleObject.restype = wintypes.DWORD
    _kernel32.ReleaseMutex.argtypes = (wintypes.HANDLE,)
    _kernel32.ReleaseMutex.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel32.CloseHandle.restype = wintypes.BOOL


class WorkloadBusy(ProviderError):
    """Local inference cannot safely acquire its lock."""


@contextmanager
def _windows_host_workload():
    # Win32 mutexes allow recursive waits by the owning thread. Reject nested
    # workloads even when they use different workspace paths.
    if not _process_slot.acquire(blocking=False):
        raise WorkloadBusy(_BUSY_MESSAGE)
    try:
        handle = _kernel32.CreateMutexExW(None, _HOST_MUTEX_NAME, 0, _SYNCHRONIZE)
        if not handle:
            raise WorkloadBusy("The Windows Ollama workload lock could not be opened.")
        try:
            result = _kernel32.WaitForSingleObject(handle, 0)
            if result == _WAIT_TIMEOUT:
                raise WorkloadBusy(_BUSY_MESSAGE)
            if result not in (_WAIT_OBJECT_0, _WAIT_ABANDONED):
                raise WorkloadBusy("The Windows Ollama workload lock could not be acquired.")

            # An abandoned mutex still grants ownership. The workspace lock
            # below remains responsible for protecting workspace recovery.
            try:
                yield
            finally:
                if not _kernel32.ReleaseMutex(handle):
                    raise WorkloadBusy("The Windows Ollama workload lock could not be released.")
        finally:
            _kernel32.CloseHandle(handle)
    finally:
        _process_slot.release()


@contextmanager
def workspace_workload(lock_path=None):
    """Protect one workspace's database from concurrent runs and recovery."""
    path = LOCK_PATH if lock_path is None else lock_path
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise WorkloadBusy(_BUSY_MESSAGE) from None
        yield


@contextmanager
def local_workload(lock_path=None):
    """Acquire the workspace lock and, on Windows, a shared Ollama slot."""
    host_slot = _windows_host_workload() if os.name == "nt" else nullcontext()
    with host_slot, workspace_workload(lock_path):
        yield
