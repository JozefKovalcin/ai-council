from contextlib import contextmanager
import os

from .providers import ProviderError
from .sessions import DATABASE


LOCK_PATH = DATABASE.with_suffix(".lock")


class WorkloadBusy(ProviderError):
    """A competing run holds the local inference lock."""


@contextmanager
def local_workload(lock_path=None):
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
            raise WorkloadBusy("Another AI Council workload already holds the Ollama lock.") from None
        yield
