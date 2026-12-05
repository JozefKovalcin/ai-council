from contextlib import contextmanager
import os
from pathlib import Path
from tempfile import gettempdir

from .providers import ProviderError


class WorkloadBusy(ProviderError):
    """A competing run holds the local inference lock."""


@contextmanager
def local_workload():
    lock_path = Path(gettempdir()) / "ai-council-ollama.lock"
    with lock_path.open("a+b") as lock:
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
