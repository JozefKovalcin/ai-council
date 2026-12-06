from concurrent.futures import Future
import logging
import sqlite3
from threading import Event, Lock, Thread

from .providers import ProviderError
from .sessions import SessionCancelled, open_history, open_store
from .workflow import LATEST_WORKFLOW, run_council
from .workload import WorkloadBusy, local_workload


log = logging.getLogger(__name__)


class UnknownLocalModel(ValueError):
    pass


class LocalRuns:
    def __init__(self, database, ollama):
        self.database = database
        self.lock_path = database.with_suffix(".lock")
        self.ollama = ollama
        self.slot = Lock()
        self.stopping = Event()

    def models(self):
        return sorted({model["name"] for model in self.ollama(timeout=5).models()})

    def recover(self):
        self.stopping.clear()
        if not self.database.is_file():
            return
        try:
            with local_workload(self.lock_path):
                with open_history(self.database) as history:
                    exists = history is not None
                if exists:
                    with open_store(self.database) as store:
                        store.mark_interrupted()
        except WorkloadBusy:
            pass
        except (OSError, sqlite3.Error, ValueError):
            log.warning("Could not reconcile interrupted local sessions.")

    def start(self, task, model, context) -> Future[str]:
        if not self.slot.acquire(blocking=False):
            raise WorkloadBusy("Another session holds the local inference slot.")
        ready = Future()
        ready.set_running_or_notify_cancel()
        try:
            if self.stopping.is_set():
                raise RuntimeError("The web service is stopping.")
            Thread(
                target=self._run, args=(ready, task, model, context),
                name="ai-council-local-run", daemon=True,
            ).start()
        except Exception:
            self.slot.release()
            raise
        return ready

    def shutdown(self):
        self.stopping.set()
        # The worker owns the slot until its current checkpoint or provider failure is durable.
        with self.slot:
            pass

    def _run(self, ready, task, model, context):
        startup_error = None
        try:
            with local_workload(self.lock_path):
                if model not in self.models():
                    raise UnknownLocalModel()
                if self.stopping.is_set():
                    raise RuntimeError("The web service is stopping.")
                with open_store(self.database) as store:
                    store.mark_interrupted()
                    with store.session(
                        task, model, None, hybrid=False, workflow_version=LATEST_WORKFLOW,
                    ) as (session_id, save):
                        ready.set_result(session_id)

                        def save_at_boundary(step):
                            save(step)
                            if self.stopping.is_set():
                                raise SessionCancelled()

                        if self.stopping.is_set():
                            raise SessionCancelled()
                        run_council(
                            task, self.ollama(model, context=context),
                            checkpoint=save_at_boundary, workflow_version=LATEST_WORKFLOW,
                        )
        except SessionCancelled:
            pass
        except Exception as error:
            if not ready.done():
                startup_error = error
            elif not isinstance(error, ProviderError):
                log.warning("A local session stopped with an internal error.")
        finally:
            self.slot.release()
            if startup_error is not None:
                ready.set_exception(startup_error)
