from concurrent.futures import Future
import logging
import sqlite3
from threading import Event, Lock, Thread
from time import monotonic

from .providers import MAX_GENERATION_BYTES, ProviderError
from .sessions import SessionCancelled, SessionStateWriteError, open_history, open_store
from .workflow import LATEST_WORKFLOW, run_council, stage_order
from .workload import WorkloadBusy, local_workload


log = logging.getLogger(__name__)
_TEXT_STAGES = {"ollama_proposal", "revision", "synthesis"}
_LOCAL_TERMINAL_STAGE = stage_order(False, LATEST_WORKFLOW)[-1]


class UnknownLocalModel(ValueError):
    pass


class LiveRun:
    def __init__(self, session_id):
        self.id = session_id
        self.lock = Lock()
        self.started = monotonic()
        self.stage = None
        self.text = ""
        self.cancelling = False
        self.cancellable = True

    def snapshot(self):
        with self.lock:
            return {
                "stage": self.stage, "text": self.text, "elapsed_seconds": int(monotonic() - self.started),
                "cancelling": self.cancelling, "cancellable": self.cancellable,
            }

    def cancel(self):
        with self.lock:
            if not self.cancellable:
                return False
            self.cancelling = True
            self.text = ""
            return True

    def _check_cancelled(self):
        if self.cancelling:
            raise SessionCancelled()

    def check_cancelled(self):
        with self.lock:
            self._check_cancelled()

    def begin(self, stage):
        with self.lock:
            self._check_cancelled()
            self.stage = stage
            self.text = ""

    def append(self, stage, fragment):
        with self.lock:
            self._check_cancelled()
            if stage in _TEXT_STAGES:
                preview = (self.text + fragment).encode("utf-8", errors="replace")[:MAX_GENERATION_BYTES]
                self.text = preview.decode("utf-8", errors="ignore")

    def checkpoint(self, save, step):
        with self.lock:
            self._check_cancelled()
            save(step)
            self.text = ""
            if step["stage"] == _LOCAL_TERMINAL_STAGE:
                self.cancellable = False

    def seal(self):
        with self.lock:
            self.cancellable = False
            self._check_cancelled()


class LocalRuns:
    def __init__(self, database, ollama):
        self.database = database
        self.lock_path = database.with_suffix(".lock")
        self.ollama = ollama
        self.slot = Lock()
        self.stopping = Event()
        self._active_lock = Lock()
        self._active = None
        self._recovery_needed = None

    def active(self, session_id):
        with self._active_lock:
            return self._active if self._active is not None and self._active.id == session_id else None

    def needs_recovery(self, session_id):
        with self._active_lock:
            return self._recovery_needed == session_id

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
        live = None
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
                        live = LiveRun(session_id)
                        with self._active_lock:
                            self._active = live
                        ready.set_result(session_id)

                        def save_at_boundary(step):
                            live.checkpoint(save, step)
                            if self.stopping.is_set():
                                raise SessionCancelled()

                        try:
                            if self.stopping.is_set():
                                raise SessionCancelled()
                            run_council(
                                task, self.ollama(model, context=context, check_cancelled=live.check_cancelled),
                                checkpoint=save_at_boundary, workflow_version=LATEST_WORKFLOW,
                                on_stage=live.begin, on_text=live.append,
                            )
                        except Exception:
                            live.seal()
                            raise
        except SessionCancelled:
            pass
        except SessionStateWriteError as error:
            if not ready.done():
                startup_error = error
            if live is not None:
                with self._active_lock:
                    self._recovery_needed = live.id
            log.warning("Could not save the local session's terminal status.")
        except Exception as error:
            if not ready.done():
                startup_error = error
            elif not isinstance(error, ProviderError):
                log.warning("A local session stopped with an internal error.")
        finally:
            with self._active_lock:
                self._active = None
            self.slot.release()
            if startup_error is not None:
                ready.set_exception(startup_error)
