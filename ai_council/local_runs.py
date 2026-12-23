from concurrent.futures import Future
from contextlib import ExitStack
from dataclasses import dataclass
from functools import partial
import logging
from math import ceil
import sqlite3
from threading import Condition, Event, Lock, Thread
from time import monotonic
from uuid import uuid4

from .agents import catalog_overrides
from .capacity import assess_capacity, is_oom_error, select_smaller_fallback
from .local_model_schedule import local_model_session
from .model_management import hardware_inventory
from .preset_run import preset_plan, preset_seconds_remaining, preset_stage_key, run_local_preset
from .project_context import ContextSelectionError
from .providers import (
    CODEX_DEFAULT_MODEL, MAX_GENERATION_BYTES, Codex, Ollama, ProviderError,
    cloud_provider_destination, create_cloud_provider, is_cloud_provider,
)
from .sessions import (
    SCHEMA_VERSION, CloudApprovalExpired, CloudDispatchCancelled, LocalBudgetExhausted, SessionCancelled, SessionPaused,
    SessionStateWriteError, open_history, open_store,
)
from .workflow import (
    CONFIGURABLE_COUNCIL_WORKFLOW, LATEST_WORKFLOW, cloud_stage_order, council_uses_cloud,
    normalize_council_config, run_council, stage_order, stage_provider_map, workflow_preset,
)
from .workload import WorkloadBusy, local_workload, workspace_workload


log = logging.getLogger(__name__)
_TEXT_STAGES = {"ollama_proposal", "revision", "synthesis"}
_TERMINAL_STAGE = stage_order(False, LATEST_WORKFLOW)[-1]
CLOUD_APPROVAL_SECONDS = 120
DEFAULT_PROVIDER_TIMEOUT = 120
_CLOUD_PROMPT_LIMIT = 64_000


def _load_catalog(store, revision=None):
    if getattr(store, "schema_version", 0) < 8:
        return None
    try:
        return store.agents.get(revision)["agents"]
    except ValueError:
        return None


class UnknownLocalModel(ValueError):
    pass


class ResumeConflict(ValueError):
    pass


class DraftConflict(ValueError):
    pass


@dataclass(slots=True)
class CloudPreview:
    id: str
    stage: str
    prompt: str
    deadline: float
    provider: str = "codex"
    model: str = CODEX_DEFAULT_MODEL
    destination: str = "Codex via ChatGPT"
    reasoning_effort: str | None = None
    approved: bool = False


class LiveRun:
    def __init__(self, session_id, *, pause_at_boundary=None, terminal_stage=_TERMINAL_STAGE,
                 codex_model=CODEX_DEFAULT_MODEL, codex_effort=None, execution_revision=1, cloud_stages=(),
                 stage_providers=None):
        self.id = session_id
        self.execution_revision = execution_revision
        self.lock = Condition()
        self.started = monotonic()
        self.stage = None
        self.provider = None
        self.model = None
        self.text = ""
        self.cancelling = False
        self.pausing = False
        self.cancellable = True
        self.cloud_preview = None
        self.cloud_deadline = None
        self.cloud_stopping = False
        self.pause_at_boundary = pause_at_boundary
        self.terminal_stage = terminal_stage
        self.codex_model = codex_model
        self.codex_effort = codex_effort
        self.cloud_stages = cloud_stages
        self.stage_providers = stage_providers or {}

    def snapshot(self):
        with self.lock:
            return {
                "stage": self.stage, "provider": self.provider, "model": self.model,
                "text": self.text, "elapsed_seconds": int(monotonic() - self.started),
                "cancelling": self.cancelling, "pausing": self.pausing, "cancellable": self.cancellable,
                "cloud_review": self._waiting_for_approval(),
            }

    def pause(self, request_pause):
        with self.lock:
            if not self.cancellable or self.cancelling or self.pausing or not request_pause():
                return False
            self.pausing = True
            self.cloud_preview = None
            self.lock.notify_all()
            return True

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
            and not self.cloud_stopping and not self.cancelling and not self.pausing
            and monotonic() < self.cloud_preview.deadline
        )

    def pending_cloud(self):
        with self.lock:
            if not self._waiting_for_approval():
                return None
            preview = self.cloud_preview
            return {
                "id": preview.id, "stage": preview.stage, "prompt": preview.prompt,
                "attempt": self.cloud_stages.index(preview.stage) + 1, "limit": len(self.cloud_stages),
                "expires_after_seconds": ceil(preview.deadline - self.started),
                "provider": preview.provider, "destination": preview.destination,
                "model": preview.model, "reasoning_effort": preview.reasoning_effort,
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

    def check_cloud_allowed(self, spawn=None):
        with self.lock:
            if self.cloud_deadline is None:
                raise ValueError("The Codex dispatch has no matching approval.")
            if self.cancelling or self.cloud_stopping:
                raise CloudDispatchCancelled(self.stage)
            if self.pausing:
                self._pause_boundary(release_cloud=self.stage)
            if monotonic() >= self.cloud_deadline:
                self._expire_cloud()
            if spawn is not None:
                process = spawn()
                self.cloud_deadline = None
                return process

    def _cloud_boundary(self):
        self._check_cancelled()
        self._pause_boundary()
        self._check_cloud_allowed()

    def _expire_cloud(self):
        self.cloud_preview = None
        self.cancellable = False
        raise CloudApprovalExpired(self.stage, provider=self.provider if is_cloud_provider(self.provider) else "codex")

    def await_cloud(self, prompt, *, dispatch_deadline=None):
        if len(prompt.encode("utf-8")) > _CLOUD_PROMPT_LIMIT:
            raise ProviderError("The cloud payload exceeds the browser preview limit.")
        with self.lock:
            self._cloud_boundary()
            if self.stage not in self.cloud_stages or self.cloud_preview is not None:
                raise ValueError("This stage is not ready for a cloud preview.")
            deadline = monotonic() + CLOUD_APPROVAL_SECONDS
            if dispatch_deadline is not None:
                deadline = min(deadline, dispatch_deadline)
            info = self.stage_providers.get(self.stage) or {}
            provider = info.get("provider") if is_cloud_provider(info.get("provider")) else (
                self.provider if is_cloud_provider(self.provider) else "codex"
            )
            model = info.get("model") or self.model or self.codex_model
            effort = info.get("reasoning_effort") if provider in ("codex",) and info else (
                self.codex_effort if provider == "codex" else None
            )
            preview = CloudPreview(
                uuid4().hex, self.stage, prompt, deadline,
                provider=provider, model=model, destination=cloud_provider_destination(provider),
                reasoning_effort=effort,
            )
            self.cloud_preview = preview
            while not preview.approved:
                if self.pausing:
                    self._cloud_boundary()
                self._check_cloud_allowed()
                remaining = preview.deadline - monotonic()
                if remaining <= 0:
                    self._expire_cloud()
                self.lock.wait(remaining)

    def reserve_cloud(self, stage, reserve):
        with self.lock:
            self._cloud_boundary()
            preview = self.cloud_preview
            if preview is None or not preview.approved or preview.stage != stage:
                raise ValueError("The Codex dispatch has no matching approval.")
            if monotonic() >= preview.deadline:
                self._expire_cloud()
            reserve(stage)
            self.cloud_deadline = preview.deadline
            self.cloud_preview = None

    def reserve_local(self, stage, reserve):
        with self.lock:
            self._check_cancelled()
            self._pause_boundary()
            return reserve(stage)

    def _check_cancelled(self):
        if self.cancelling:
            raise SessionCancelled()

    def check_cancelled(self):
        with self.lock:
            self._check_cancelled()

    def begin(self, stage, *, provider=None, model=None):
        with self.lock:
            self._check_cancelled()
            self._pause_boundary()
            self.stage = stage
            self.provider = provider
            self.model = model
            self.text = ""

    def _pause_boundary(self, *, release_cloud=None):
        if self.pause_at_boundary is None:
            return
        try:
            self.pause_at_boundary(release_cloud=release_cloud)
        except SessionPaused:
            self.cancellable = False
            self.cloud_preview = None
            raise

    def append(self, stage, fragment):
        with self.lock:
            self._check_cancelled()
            if stage in _TEXT_STAGES or stage.startswith(("independent_proposals:", "revision:")):
                preview = (self.text + fragment).encode("utf-8", errors="replace")[:MAX_GENERATION_BYTES]
                self.text = preview.decode("utf-8", errors="ignore")

    def checkpoint(self, save, step):
        with self.lock:
            if not is_cloud_provider(step.get("provider")):
                self._check_cancelled()
            else:
                self.cloud_deadline = None
            try:
                if self.cancelling and self.pausing:
                    save(step, settle_pause=False)
                else:
                    save(step)
            except SessionPaused:
                self.cancellable = False
                self.text = ""
                raise
            self.text = ""
            if step["stage"] == self.terminal_stage:
                self.cancellable = False
            self._check_cancelled()
            if self.cancellable:
                self._pause_boundary()

    def seal(self, *, check_cancellation=True):
        with self.lock:
            self.cancellable = False
            self.cloud_preview = None
            if check_cancellation:
                self._check_cancelled()


class LocalRuns:
    def __init__(self, database, ollama, codex=None, cloud_providers=None):
        self.database = database
        self.lock_path = database.with_suffix(".lock")
        self.ollama = ollama
        self.codex = codex
        self.cloud_providers = dict(cloud_providers) if cloud_providers is not None else {}
        if codex is not None and "codex" not in self.cloud_providers:
            self.cloud_providers["codex"] = codex
        self.slot = Lock()
        self.stopping = Event()
        self._active_lock = Lock()
        self._active = None
        self._recovery_needed = None

    def _build_cloud_client(self, provider, check_cancelled, *, model=None, timeout=DEFAULT_PROVIDER_TIMEOUT,
                            reasoning_effort=None):
        factory = self.cloud_providers.get(provider)
        if factory is not None:
            if provider == "codex" and model == CODEX_DEFAULT_MODEL and reasoning_effort is None and (
                timeout == DEFAULT_PROVIDER_TIMEOUT
            ):
                return factory(check_cancelled)
            return factory(check_cancelled, model=model, timeout=timeout, reasoning_effort=reasoning_effort)
        return create_cloud_provider(
            provider, model=model, timeout=timeout, reasoning_effort=reasoning_effort,
            check_cancelled=check_cancelled, launch_guard=check_cancelled,
        )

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
            with workspace_workload(self.lock_path):
                with open_history(self.database) as history:
                    current = history is not None and history.schema_version == SCHEMA_VERSION
                if current:
                    with open_store(self.database) as store:
                        store.mark_interrupted()
        except WorkloadBusy:
            pass
        except (OSError, sqlite3.Error, ValueError):
            log.warning("Could not reconcile interrupted local sessions.")

    def start(self, task, model, context, *, hybrid=False, prepared_id=None, revision=None,
              context_snapshot_id=None, workflow_version=LATEST_WORKFLOW, council_config=None,
              allow_smaller_fallback=False) -> Future[str]:
        return self._submit(self._start, task, model, context, hybrid, prepared_id, revision, context_snapshot_id,
                            workflow_version, council_config, allow_smaller_fallback)

    def resume(self, session_id, *, state_revision, execution_revision) -> Future[str]:
        return self._submit(self._resume, session_id, state_revision, execution_revision)

    def activate_rerun(self, session_id, draft_id, *, state_revision, execution_revision) -> Future[str]:
        return self._submit(self._activate_revision, session_id, state_revision, execution_revision, draft_id, None)

    def activate_replacement(self, session_id, *, stage, model, attempt_id, state_revision,
                             execution_revision) -> Future[str]:
        selection = {"stage": stage, "model": model, "attempt_id": attempt_id}
        return self._submit(
            self._activate_revision, session_id, state_revision, execution_revision, None, selection,
        )

    def pause(self, session_id, *, execution_revision=1):
        live = self.active(session_id)
        if live is None or live.execution_revision != execution_revision:
            return False
        with open_store(self.database) as store:
            return live.pause(partial(store.request_pause, session_id, expected_execution_revision=execution_revision))

    def cancel(self, session_id, *, execution_revision=1):
        live = self.active(session_id)
        if live is not None:
            if live.execution_revision != execution_revision:
                return False
            if live.cancel():
                return True
        with open_history(self.database) as history:
            session = history.get(session_id) if history is not None else None
        if session is None or session["status"] != "paused" or session["execution"]["execution_revision"] != execution_revision:
            return False
        with open_store(self.database) as store:
            return store.cancel_paused(session_id, expected_execution_revision=execution_revision)

    def _submit(self, operation, *args):
        if not self.slot.acquire(blocking=False):
            raise WorkloadBusy("Another session holds the local inference slot.")
        ready = Future()
        ready.set_running_or_notify_cancel()
        try:
            if self.stopping.is_set():
                raise RuntimeError("The web service is stopping.")
            Thread(
                target=self._work, args=(ready, operation, args),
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

    def _work(self, ready, operation, args):
        startup_error = None
        try:
            with local_workload(self.lock_path):
                operation(ready, *args)
        except SessionCancelled:
            pass
        except SessionStateWriteError as error:
            if not ready.done():
                startup_error = error
            with self._active_lock:
                if self._active is not None:
                    self._recovery_needed = self._active.id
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

    def _start(self, ready, task, model, context, hybrid, prepared_id, revision, context_snapshot_id,
               workflow_version, council_config, allow_smaller_fallback=False):
        preset = workflow_preset(workflow_version)
        codex_model = None
        if preset == "custom":
            custom_recipe = council_config.get("custom") if isinstance(council_config, dict) else None
            if custom_recipe is None or any(
                value is not None for value in (model, prepared_id, revision, context_snapshot_id)
            ):
                raise ValueError("Start a custom workflow with a valid recipe and task.")
            plan = preset_plan(preset="custom", custom=custom_recipe)
            hybrid = plan.planned_cloud_calls > 0
            self._check_preset_models(plan)
            model = next((stage.model for stage in plan.stages if stage.provider == "ollama"), plan.stages[0].model)
            context = max(stage.context_budget for stage in plan.stages)
            if hybrid:
                synthesis = next(stage for stage in plan.stages if stage.node == "synthesis")
                codex_model = (
                    synthesis.model if synthesis.provider == "codex"
                    else f"{synthesis.provider}:{synthesis.model}"
                )
        elif preset is not None:
            name = preset.replace("_", " ").title()
            if hybrid != (preset != "local_only") or any(
                value is not None for value in (model, prepared_id, revision, context_snapshot_id)
            ):
                raise ValueError(f"Start {name} with its fixed models, the task and a supported context.")
            if preset == "local_only" and council_config is not None:
                raise ValueError("Start Local Only with its fixed models, the task and a supported context.")
            main_brain = council_config.get("main_brain") if isinstance(council_config, dict) else None
            with open_history(self.database) as history:
                current_catalog = _load_catalog(history) if history is not None else None
            plan = preset_plan(
                context if context is not None else 8192, preset=preset,
                main_brain=main_brain, agent_catalog=current_catalog,
            )
            hybrid = plan.planned_cloud_calls > 0
            self._check_preset_models(plan)
            model = plan.stages[0].model
            context = plan.stages[0].context_budget
            if hybrid:
                synthesis = next(stage for stage in plan.stages if stage.node == "synthesis")
                codex_model = (
                    synthesis.model if synthesis.provider == "codex"
                    else f"{synthesis.provider}:{synthesis.model}"
                )
        else:
            installed = set(self.models())
            if model not in installed:
                raise UnknownLocalModel()
            if allow_smaller_fallback:
                raw_models = self.ollama(timeout=5).models()
                hw = hardware_inventory()
                assessment = assess_capacity(model, context, installed_models=raw_models, hardware=hw)
                if assessment["status"] == "exceeds_capacity":
                    fallback = select_smaller_fallback(model, context, installed_models=raw_models, hardware=hw)
                    if fallback is None:
                        raise ValueError(
                            f"{model} exceeds host memory at {context} tokens and no smaller model fits."
                        )
                    log.info("Opt-in capacity fallback switched %s -> %s at %d tokens.", model, fallback, context)
                    model = fallback
            if workflow_version == CONFIGURABLE_COUNCIL_WORKFLOW:
                council_config = normalize_council_config(council_config, local_model=model)
                hybrid = council_uses_cloud(council_config)
                brain = council_config["main_brain"]
                if brain["provider"] == "ollama" and brain["model"] not in installed:
                    raise UnknownLocalModel(f"Install required Ollama model: {brain['model']}.")
        if self.stopping.is_set():
            raise RuntimeError("The web service is stopping.")
        with open_store(self.database) as store:
            store.mark_interrupted()
            try:
                if codex_model is None and hybrid and workflow_version != CONFIGURABLE_COUNCIL_WORKFLOW:
                    codex_model = CODEX_DEFAULT_MODEL
                with store.session(
                    task, model, codex_model, hybrid=hybrid, workflow_version=workflow_version,
                    context=context, timeout=DEFAULT_PROVIDER_TIMEOUT, prepared_id=prepared_id, revision=revision,
                    context_snapshot_id=context_snapshot_id, pin_local_budget=True, council_config=council_config,
                ) as (session_id, save):
                    saved_session = store.get(session_id)
                    agent_catalog = _load_catalog(store, saved_session.get("agent_catalog_revision"))
                    self._execute(ready, session_id, save, saved_session,
                                  project_context=store.context_for_session(session_id),
                                  allow_smaller_fallback=allow_smaller_fallback,
                                  agent_catalog=agent_catalog)
            except ContextSelectionError:
                raise
            except ValueError:
                if prepared_id is None or ready.done():
                    raise
                raise DraftConflict("The draft changed. Review the current revision before starting.") from None

    def _resume(self, ready, session_id, state_revision, execution_revision):
        if self.stopping.is_set():
            raise RuntimeError("The web service is stopping.")
        with open_store(self.database) as store:
            try:
                saved = store.get(session_id)
                if saved is None or saved["execution"]["context"] is None:
                    raise ResumeConflict("This session has no saved browser execution settings.")
                execution = saved["execution"]
                if execution["execution_revision"] != execution_revision or execution["state_revision"] != state_revision:
                    raise ResumeConflict("Session state changed. Refresh and retry.")
                preset = workflow_preset(saved["workflow_version"])
                agent_catalog = _load_catalog(store, saved.get("agent_catalog_revision"))
                if preset is not None:
                    started_at = saved.get("rerun_started_at") or saved["created_at"]
                    main_brain = (saved.get("council_config") or {}).get("main_brain")
                    custom_recipe = (saved.get("council_config") or {}).get("custom")
                    if preset_seconds_remaining(
                        started_at, preset=preset, main_brain=main_brain, custom=custom_recipe,
                        agent_catalog=agent_catalog,
                    ) <= 0:
                        name = preset.replace("_", " ").title()
                        raise ResumeConflict(f"The {name} session time limit expired. Start a new session.")
                    reusable = set(saved.get("inherited_steps", ())) | {step["stage"] for step in saved["steps"]}
                    plan = preset_plan(
                        execution["context"], replacement=saved.get("replacement"),
                        preset=preset, main_brain=main_brain, custom=custom_recipe,
                        agent_catalog=agent_catalog,
                    )
                    self._check_preset_models(plan, excluded_stages=reusable)
                if saved["status"] in {"running", "pausing"}:
                    # The workload lock proves the previous worker is absent.
                    store.mark_interrupted()
                    state_revision = store.get(session_id)["execution"]["state_revision"]
                claim = store.resume(
                    session_id, allow_cloud=True, expected_state_revision=state_revision,
                    expected_execution_revision=execution_revision,
                )
                with claim as (saved, save):
                    self._execute(ready, session_id, save, saved,
                                  project_context=store.context_for_session(session_id),
                                  agent_catalog=agent_catalog)
            except UnknownLocalModel:
                raise
            except ValueError as error:
                if ready.done():
                    raise
                message = str(error)
                if isinstance(error, LocalBudgetExhausted):
                    raise ResumeConflict(message) from None
                if any(reason in message for reason in ("ledger", "cloud attempt", "cloud checkpoints")):
                    raise ResumeConflict("Cloud dispatch status is uncertain. Start a newly authorized session.") from None
                if isinstance(error, ResumeConflict):
                    raise
                raise ResumeConflict("This session cannot resume from its saved checkpoints. Refresh to see its state.") from None

    def _activate_revision(self, ready, session_id, state_revision, execution_revision, draft_id, replacement):
        if self.stopping.is_set():
            raise RuntimeError("The web service is stopping.")
        revisions = {
            "expected_state_revision": state_revision, "expected_execution_revision": execution_revision,
        }
        try:
            with open_history(self.database) as history:
                if history is None:
                    raise ResumeConflict("Session not found.")
                if replacement is None:
                    retained = history.validate_rerun_activation(session_id, draft_id, **revisions)
                    source = history.get(session_id)
                    pinned_catalog = _load_catalog(history, source.get("agent_catalog_revision"))
                    plan = preset_plan(
                        context=source["execution"]["context"], replacement=source.get("replacement"),
                        agent_catalog=pinned_catalog,
                    )
                else:
                    retained = history.validate_replacement_activation(session_id, **replacement, **revisions)
                    source = history.get(session_id)
                    pinned_catalog = _load_catalog(history, source.get("agent_catalog_revision"))
                    plan = preset_plan(
                        replacement={key: replacement[key] for key in ("stage", "model")},
                        agent_catalog=pinned_catalog,
                    )
            self._check_preset_models(plan, excluded_stages=retained)
            with open_store(self.database) as store:
                claim = (
                    store.activate_rerun(session_id, draft_id, **revisions) if replacement is None
                    else store.activate_replacement(session_id, **replacement, **revisions)
                )
                with claim as (saved, save):
                    self._execute(ready, session_id, save, saved,
                                  project_context=store.context_for_session(session_id),
                                  agent_catalog=_load_catalog(store, saved.get("agent_catalog_revision")))
        except (UnknownLocalModel, ResumeConflict):
            raise
        except ValueError as error:
            if ready.done():
                raise
            raise ResumeConflict(str(error)) from None

    def _execute(self, ready, session_id, save, saved, *, project_context, allow_smaller_fallback=False,
                 agent_catalog=None):
        hybrid = saved["mode"] == "hybrid"
        version = saved["workflow_version"]
        council_config = saved.get("council_config")
        preset = workflow_preset(version)
        cloud_stages = cloud_stage_order(hybrid, version, council_config=council_config, agent_catalog=agent_catalog)
        stage_providers = stage_provider_map(hybrid, version, council_config, agent_catalog=agent_catalog)
        execution = saved["execution"]
        timeout = execution["timeout"] if execution["timeout"] is not None else DEFAULT_PROVIDER_TIMEOUT
        codex_model = saved["codex_model"] or CODEX_DEFAULT_MODEL
        effort = (saved["cloud_usage"] or {}).get("codex_effort")
        if effort is None and agent_catalog:
            overrides = catalog_overrides(agent_catalog)
            for role_id in ("synthesis-agent", "independent-analyst"):
                role_effort = ((overrides.get(role_id) or {}).get("generation") or {}).get("reasoning_effort")
                if role_effort:
                    effort = role_effort
                    break
        live = LiveRun(session_id, pause_at_boundary=save.pause_at_boundary,
                       terminal_stage=stage_order(
                           hybrid, version, council_config=council_config, agent_catalog=agent_catalog,
                       )[-1],
                       codex_model=codex_model, codex_effort=effort,
                       execution_revision=execution["execution_revision"], cloud_stages=cloud_stages,
                       stage_providers=stage_providers)
        with self._active_lock:
            self._active = live
            if self._recovery_needed == session_id:
                self._recovery_needed = None
        ready.set_result(session_id)

        def save_at_boundary(step):
            live.checkpoint(save, step)
            if self.stopping.is_set():
                raise SessionCancelled()

        def reserve_cloud(stage):
            live.reserve_cloud(stage, save.reserve_cloud)

        def begin(stage):
            info = stage_providers.get(stage) or {}
            use_cloud = stage in cloud_stages
            provider = info.get("provider") or ("codex" if use_cloud else "ollama")
            model_name = info.get("model") or (codex_model if use_cloud else saved["local_model"])
            live.begin(stage, provider=provider, model=model_name)

        try:
            if self.stopping.is_set():
                raise SessionCancelled()
            if preset is not None:
                self._execute_preset(
                    saved, live, save, save_at_boundary, project_context, preset=preset,
                    agent_catalog=agent_catalog,
                )
                return
            cloud = None
            cloud_factory = None
            completed = {step["stage"] for step in saved["steps"]}
            cloud_pending = any(stage not in completed for stage in cloud_stages)
            if version == CONFIGURABLE_COUNCIL_WORKFLOW:
                if cloud_pending:
                    def cloud_factory(_stage, provider, model_name, reasoning_effort):
                        return self._build_cloud_client(
                            provider, live.check_cloud_allowed, model=model_name, timeout=timeout,
                            reasoning_effort=reasoning_effort,
                        )
            elif cloud_pending:
                if codex_model != CODEX_DEFAULT_MODEL or effort is not None or timeout != DEFAULT_PROVIDER_TIMEOUT:
                    cloud = self.codex(live.check_cloud_allowed, model=codex_model, timeout=timeout,
                                       reasoning_effort=effort)
                else:
                    cloud = self.codex(live.check_cloud_allowed)
            registry = saved["registry"]
            local = self.ollama(saved["local_model"], timeout=timeout, context=execution["context"],
                                check_cancelled=live.check_cancelled)
            with ExitStack() as residency:
                scheduled = residency.enter_context(local_model_session(local, defer_residency=True))
                current_local = [saved["local_model"], scheduled]

                def local_factory(_stage, model_name):
                    target = model_name or saved["local_model"]
                    if target != current_local[0]:
                        residency.close()
                        next_client = self.ollama(
                            target, timeout=timeout, context=execution["context"],
                            check_cancelled=live.check_cancelled,
                        )
                        next_scheduled = residency.enter_context(
                            local_model_session(next_client, defer_residency=True),
                        )
                        current_local[0] = target
                        current_local[1] = next_scheduled
                    return current_local[1]

                class _FallbackLocal:
                    def __init__(self, inner_runs, active_live):
                        self._runs = inner_runs
                        self._live = active_live
                        self._tried = set()

                    @property
                    def model(self):
                        return current_local[0]

                    def generate(self, prompt, *, format_schema=None, on_text=None):
                        while True:
                            target = current_local[0]
                            self._tried.add(target)
                            try:
                                return current_local[1].generate(
                                    prompt, format_schema=format_schema, on_text=on_text,
                                )
                            except ProviderError as error:
                                if not allow_smaller_fallback or not is_oom_error(error):
                                    raise
                                raw_models = self._runs.ollama(timeout=5).models()
                                fallback = select_smaller_fallback(
                                    target, execution["context"],
                                    installed_models=raw_models, hardware=hardware_inventory(),
                                    excluded=self._tried,
                                )
                                if fallback is None:
                                    raise
                                log.info("Opt-in OOM fallback switched %s -> %s at %d tokens.",
                                         target, fallback, execution["context"])
                                self._live.begin(self._live.stage, provider="ollama", model=fallback)
                                residency.close()
                                next_client = self._runs.ollama(
                                    fallback, timeout=timeout, context=execution["context"],
                                    check_cancelled=self._live.check_cancelled,
                                )
                                next_scheduled = residency.enter_context(
                                    local_model_session(next_client, defer_residency=True),
                                )
                                current_local[0] = fallback
                                current_local[1] = next_scheduled

                local_runner = _FallbackLocal(self, live) if allow_smaller_fallback else scheduled
                run_council(
                    saved["task"], local_runner, cloud, live.await_cloud if cloud_pending else None,
                    checkpoint=save_at_boundary, requirements=registry["entries"] if registry is not None else None,
                    completed_steps=saved["steps"], workflow_version=version, hybrid=hybrid,
                    before_cloud=reserve_cloud if cloud_pending else None,
                    before_local=lambda stage: live.reserve_local(stage, save.reserve_local),
                    check_local_budget=save.check_local_budget if cloud_pending else None,
                    on_stage=begin, on_text=live.append, project_context=project_context,
                    council_config=council_config, cloud_factory=cloud_factory,
                    local_factory=(
                        (lambda stage, model_name: (
                            local_factory(stage, model_name) if model_name and model_name != current_local[0]
                            else local_runner
                        )) if version == CONFIGURABLE_COUNCIL_WORKFLOW else None
                    ),
                    agent_catalog=agent_catalog,
                )
        except SessionCancelled:
            live.seal(check_cancellation=False)
            raise
        except Exception as error:
            try:
                live.seal()
            except SessionCancelled:
                if isinstance(error, ProviderError) and error.outcome == "not_dispatched" and error.stage in cloud_stages:
                    raise CloudDispatchCancelled(error.stage) from None
                raise
            raise

    def _check_preset_models(self, plan, *, excluded_stages=()):
        required = {
            stage.model for stage in plan.stages
            if stage.provider == "ollama" and preset_stage_key(stage) not in excluded_stages
        }
        missing = required - set(self.models()) if required else set()
        if missing:
            raise UnknownLocalModel(f"Install required Ollama models: {', '.join(sorted(missing))}.")

    def _execute_preset(self, saved, live, save, checkpoint, project_context, *, preset, agent_catalog=None):
        current = None
        client = None
        scheduled = None
        overrides = catalog_overrides(agent_catalog)

        def check_cancelled():
            if self.stopping.is_set():
                raise SessionCancelled()
            live.check_cancelled()

        def inherit_checkpoint(step):
            live.checkpoint(save.inherit, step)
            if self.stopping.is_set():
                raise SessionCancelled()

        def dispatch_cloud(stage, key, prompt, schema, deadline, reasoning_effort=None):
            save.check_local_budget()
            live.await_cloud(prompt, dispatch_deadline=deadline)
            live.reserve_cloud(key, save.reserve_cloud)
            live.check_cloud_allowed()
            cloud_client = self._build_cloud_client(
                stage.provider, live.check_cloud_allowed, model=stage.model,
                timeout=max(0, deadline - monotonic()),
                reasoning_effort=reasoning_effort,
            )
            if isinstance(cloud_client, Codex) or hasattr(cloud_client, "request_deadline"):
                cloud_client.request_deadline = deadline
            live.check_cloud_allowed()
            if schema is not None:
                return cloud_client.generate(prompt, format_schema=schema), None
            return cloud_client.generate(prompt), None

        main_brain = (saved.get("council_config") or {}).get("main_brain")
        custom_recipe = (saved.get("council_config") or {}).get("custom")
        with ExitStack() as residency:
            def dispatch(stage, prompt, schema, timeout):
                nonlocal client, current, scheduled
                deadline = monotonic() + timeout
                key = preset_stage_key(stage)
                override = overrides.get(stage.role) or overrides.get(stage.agent_slot) or {}
                generation = override.get("generation") if isinstance(override.get("generation"), dict) else {}
                live.begin(key, provider=stage.provider, model=stage.model)
                if is_cloud_provider(stage.provider):
                    effort = generation.get("reasoning_effort") if stage.provider == "codex" else None
                    return dispatch_cloud(stage, key, prompt, schema, deadline, reasoning_effort=effort)
                settings = stage.model, stage.context_budget, stage.timeout
                if settings != current:
                    residency.close()
                    client = self.ollama(stage.model, context=stage.context_budget, timeout=stage.timeout,
                                         check_cancelled=check_cancelled)
                    scheduled = residency.enter_context(local_model_session(client, defer_residency=True))
                    current = settings
                attempt = live.reserve_local(key, save.reserve_local)
                if isinstance(client, Ollama):
                    client.request_deadline = deadline
                gen_kwargs = {"format_schema": schema, "on_text": partial(live.append, key)}
                if generation:
                    gen_kwargs["options"] = generation
                response = scheduled.generate(prompt, **gen_kwargs)
                return response, attempt

            registry = saved["registry"]
            started_at = saved.get("rerun_started_at") or saved["created_at"]
            try:
                run_local_preset(
                    saved["task"], dispatch, checkpoint=checkpoint, completed_steps=saved["steps"],
                    context=saved["execution"]["context"] or 8192,
                    replacement=saved.get("replacement"),
                    requirements=registry["entries"] if registry is not None else (),
                    project_context=project_context, check_cancelled=check_cancelled,
                    remaining_seconds=preset_seconds_remaining(
                        started_at, preset=preset, main_brain=main_brain, custom=custom_recipe,
                        agent_catalog=agent_catalog,
                    ),
                    inherited_steps=saved.get("inherited_steps"), inherit_checkpoint=inherit_checkpoint,
                    preset=preset, main_brain=main_brain, custom=custom_recipe,
                    agent_catalog=agent_catalog,
                )
            finally:
                residency.close()
