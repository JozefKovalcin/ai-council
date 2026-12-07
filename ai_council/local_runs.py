from concurrent.futures import Future
from dataclasses import dataclass
from functools import partial
import logging
from math import ceil
import sqlite3
from threading import Condition, Event, Lock, Thread
from time import monotonic
from uuid import uuid4

from .providers import MAX_GENERATION_BYTES, ProviderError
from .sessions import CloudApprovalExpired, SessionCancelled, SessionStateWriteError, open_history, open_store
from .workflow import CLOUD_STAGES, LATEST_WORKFLOW, run_council, stage_order
from .workload import WorkloadBusy, local_workload


log = logging.getLogger(__name__)
_TEXT_STAGES = {"ollama_proposal", "revision", "synthesis"}
_TERMINAL_STAGE = stage_order(False, LATEST_WORKFLOW)[-1]
CLOUD_APPROVAL_SECONDS = 120
_CLOUD_PROMPT_LIMIT = 64_000


class UnknownLocalModel(ValueError):
    pass


@dataclass(slots=True)
class CloudPreview:
    id: str
    stage: str
    prompt: str
    deadline: float
    approved: bool = False


class LiveRun:
    def __init__(self, session_id):
        self.id = session_id
        self.lock = Condition()
        self.started = monotonic()
        self.stage = None
        self.text = ""
        self.cancelling = False
        self.cancellable = True
        self.cloud_preview = None
        self.cloud_stopping = False

    def snapshot(self):
        with self.lock:
            return {
                "stage": self.stage, "text": self.text, "elapsed_seconds": int(monotonic() - self.started),
                "cancelling": self.cancelling, "cancellable": self.cancellable,
                "cloud_review": self._waiting_for_approval(),
            }

    def cancel(self):
        with self.lock:
            if not self.cancellable:
                return False
            self.cancelling = True
            self.text = ""
            self.lock.notify_all()
            return True

    def stop_cloud(self):
        with self.lock:
            self.cloud_stopping = True
            self.lock.notify_all()

    def _waiting_for_approval(self):
        return (
            self.cloud_preview is not None and not self.cloud_preview.approved
            and not self.cloud_stopping and not self.cancelling
            and monotonic() < self.cloud_preview.deadline
        )

    def pending_cloud(self):
        with self.lock:
            if not self._waiting_for_approval():
                return None
            preview = self.cloud_preview
            return {
                "id": preview.id, "stage": preview.stage, "prompt": preview.prompt,
                "attempt": CLOUD_STAGES.index(preview.stage) + 1, "limit": len(CLOUD_STAGES),
                "expires_after_seconds": ceil(preview.deadline - self.started),
            }

    def approve_cloud(self, preview_id):
        with self.lock:
            if not self._waiting_for_approval() or preview_id != self.cloud_preview.id:
                return False
            self.cloud_preview.approved = True
            self.lock.notify_all()
            return True

    def _check_cloud_allowed(self):
        self._check_cancelled()
        if self.cloud_stopping:
            raise SessionCancelled()

    def check_cloud_allowed(self):
        with self.lock:
            self._check_cloud_allowed()

    def _expire_cloud(self):
        self.cloud_preview = None
        self.cancellable = False
        raise CloudApprovalExpired()

    def await_cloud(self, prompt):
        if len(prompt.encode("utf-8")) > _CLOUD_PROMPT_LIMIT:
            raise ProviderError("The Codex payload exceeds the browser preview limit.")
        with self.lock:
            self._check_cloud_allowed()
            if self.stage not in CLOUD_STAGES or self.cloud_preview is not None:
                raise ValueError("This stage is not ready for a Codex preview.")
            preview = CloudPreview(uuid4().hex, self.stage, prompt, monotonic() + CLOUD_APPROVAL_SECONDS)
            self.cloud_preview = preview
            while not preview.approved:
                self._check_cloud_allowed()
                remaining = preview.deadline - monotonic()
                if remaining <= 0:
                    self._expire_cloud()
                self.lock.wait(remaining)

    def reserve_cloud(self, stage, reserve):
        with self.lock:
            self._check_cloud_allowed()
            preview = self.cloud_preview
            if preview is None or not preview.approved or preview.stage != stage:
                raise ValueError("The Codex dispatch has no matching approval.")
            if monotonic() >= preview.deadline:
                self._expire_cloud()
            self.cloud_preview = None
            reserve(stage)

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
            if step.get("provider") != "codex":
                self._check_cancelled()
            save(step)
            self.text = ""
            if step["stage"] == _TERMINAL_STAGE:
                self.cancellable = False
            self._check_cancelled()

    def seal(self):
        with self.lock:
            self.cancellable = False
            self.cloud_preview = None
            self._check_cancelled()


class LocalRuns:
    def __init__(self, database, ollama, codex=None):
        self.database = database
        self.lock_path = database.with_suffix(".lock")
        self.ollama = ollama
        self.codex = codex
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

    def start(self, task, model, context, *, hybrid=False) -> Future[str]:
        if not self.slot.acquire(blocking=False):
            raise WorkloadBusy("Another session holds the local inference slot.")
        ready = Future()
        ready.set_running_or_notify_cancel()
        try:
            if self.stopping.is_set():
                raise RuntimeError("The web service is stopping.")
            Thread(
                target=self._run, args=(ready, task, model, context, hybrid),
                name="ai-council-local-run", daemon=True,
            ).start()
        except Exception:
            self.slot.release()
            raise
        return ready

    def shutdown(self):
        self.stopping.set()
        with self._active_lock:
            live = self._active
        if live is not None:
            live.stop_cloud()
        # The worker owns the slot until its current checkpoint or provider failure is durable.
        with self.slot:
            pass

    def _run(self, ready, task, model, context, hybrid):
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
                        task, model, None, hybrid=hybrid, workflow_version=LATEST_WORKFLOW,
                    ) as (session_id, save):
                        live = LiveRun(session_id)
                        with self._active_lock:
                            self._active = live
                        ready.set_result(session_id)

                        def save_at_boundary(step):
                            live.checkpoint(save, step)
                            if self.stopping.is_set():
                                raise SessionCancelled()

                        def reserve_cloud(stage):
                            live.reserve_cloud(stage, partial(store.reserve_cloud, session_id))

                        try:
                            if self.stopping.is_set():
                                raise SessionCancelled()
                            cloud = self.codex(live.check_cloud_allowed) if hybrid else None
                            run_council(
                                task, self.ollama(model, context=context, check_cancelled=live.check_cancelled),
                                cloud, live.await_cloud if hybrid else None,
                                checkpoint=save_at_boundary, workflow_version=LATEST_WORKFLOW,
                                before_cloud=reserve_cloud if hybrid else None,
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
