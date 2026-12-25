import asyncio
from contextlib import asynccontextmanager, contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Path as PathParam, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from fastapi.sse import EventSourceResponse, ServerSentEvent
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import ClientDisconnect

from .agent_routes import create_agent_router
from .benchmark_routes import create_benchmark_router
from .evidence import EvidenceRegistry
from .exports import build_export, render_export
from .local_runs import DEFAULT_PROVIDER_TIMEOUT, DraftConflict, LocalRuns, ResumeConflict, UnknownLocalModel
from .preset_run import EXECUTABLE_PRESETS, preset_plan, preset_rerun_impact, preset_seconds_remaining
from .project_context import ContextSelectionError
from .model_management import ModelManager
from .model_routes import create_model_router
from .project_routes import create_project_router
from .providers import (
    ALL_PROVIDERS, CLOUD_PROVIDERS, CLOUD_PROVIDER_SPECS, CODEX_DEFAULT_MODEL,
    Codex, Ollama, ProviderError, create_cloud_provider, find_codex, is_cloud_provider,
)
from .requirements import manual_requirements
from .sessions import (
    DATABASE, PROJECT_ROOT, SCHEMA_VERSION, CloudApprovalExpired, LocalBudgetExhausted, SessionStore,
    open_history, open_store, validate_rerun_draft_source,
)
from .workflow import (
    CONFIGURABLE_COUNCIL_WORKFLOW, LOCAL_ONLY_PRESET_WORKFLOW, PRESET_WORKFLOWS, QUICK_PRESET_WORKFLOW,
    TEMPLATE_WORKFLOWS, WORKFLOW_TEMPLATES, council_uses_cloud, normalize_council_config, validate_task,
    workflow_preset, workflow_template,
)
from .workflow_plan import resolve_workflow_plan
from .workload import WorkloadBusy, workspace_workload


WEB_BUILD = PROJECT_ROOT / "web" / "dist"
SESSION_ID = Annotated[str, PathParam(pattern=r"^[a-f0-9]{32}$")]
EXECUTION_REVISION = Annotated[int, Query(ge=1, le=2**63 - 1)]
RUN_BODY_LIMIT = 20_000
OLLAMA_UNAVAILABLE = "Ollama is unavailable. Start it and try again."
PRESET_TIME_EXPIRED = "The Local Only session time limit expired. Start a new session."
QUICK_TIME_EXPIRED = "The Quick session time limit expired. Start a new session."
WorkflowTemplate = Literal[
    "master_prompt", "problem_solving", "prompt_improvement",
    "architecture_design", "implementation_planning", "code_review", "research_analysis",
]


class SessionSummary(BaseModel):
    id: str
    task: str
    mode: str
    status: str
    local_model: str | None
    codex_model: str | None
    created_at: str
    template: WorkflowTemplate = "master_prompt"
    preset: Literal["local_only", "quick", "balanced", "deep", "technical", "custom"] | None = None
    council_config: dict | None = None


class Checkpoint(BaseModel):
    stage: str
    text: str
    provider: str | None = None
    model: str | None = None
    seconds: float | None = None
    usage: dict[str, int] | None = None
    local_attempt_id: int | None = None
    node: str | None = None
    agent_slot: str | None = None
    round: int | None = None
    skip_reason: str | None = None
    inherited_from_revision: int | None = None


class Assessment(BaseModel):
    target_id: str
    kind: Literal["task", "requirement", "finding"]
    status: Literal["covered", "partial", "unresolved"]
    reason: str
    quote: str


class FinalCoverage(BaseModel):
    status: Literal["covered", "unresolved"]
    assessments: list[Assessment]
    unresolved_targets: list[str]


class SavedFinding(BaseModel):
    id: str
    category: Literal["requirement_gap", "contradiction", "assumption", "unsupported_claim", "technical_risk", "tradeoff"]
    severity: Literal["critical", "important", "minor"]
    classification: Literal["assumption", "unverified"]
    summary: str
    recommendation: str
    source: str
    quote: str
    requirement_ids: list[str]
    round: int | None = None


class SavedRebuttal(BaseModel):
    finding_id: str
    decision: Literal["accept", "reject", "unresolved"]
    reason: str
    proposal_author: str
    responded_by: str | None
    source: str
    quote: str


class RejectedFinding(BaseModel):
    summary: str
    reason: str
    round: int


class CloudBudget(BaseModel):
    attempted_stages: list[str]
    limit: int
    remaining: int


class CloudReview(BaseModel):
    id: str
    stage: str
    prompt: str
    attempt: int
    limit: int
    expires_after_seconds: int
    provider: str = "codex"
    model: str
    reasoning_effort: str | None = None
    destination: str = "Codex via ChatGPT"


class ExecutionDetails(BaseModel):
    execution_revision: int
    state_revision: int
    context: int | None
    timeout: int | None


class LocalBudget(BaseModel):
    limit: int | None
    charged: int | None
    remaining: int | None
    recorded: int


class ReplacementRoute(BaseModel):
    stage: str
    model: str


class SessionDetail(SessionSummary):
    final: str | None
    steps: list[Checkpoint]
    stale_stages: list[str]
    final_verification: FinalCoverage | None = None
    findings: list[SavedFinding] = Field(default_factory=list)
    rebuttals: list[SavedRebuttal] = Field(default_factory=list)
    rejected_findings: list[RejectedFinding] = Field(default_factory=list)
    live: bool = False
    recovery_required: bool = False
    cloud_budget: CloudBudget | None = None
    local_budget: LocalBudget
    local_budget_blocked: bool = False
    approval_expired: bool = False
    preset_expired: bool = False
    converged_at_round: int | None = None
    execution: ExecutionDetails
    execution_elapsed_seconds: int | None = None
    agent_catalog_revision: int | None = None
    replacement: ReplacementRoute | None = None
    resumable: bool = False


class BrainSelectionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    provider: Literal["ollama", "codex", "claude", "gemini", "kimi"]
    model: str | None = Field(default=None, min_length=1, max_length=256)
    reasoning_effort: Literal["low", "medium", "high", "xhigh", "max", "ultra"] | None = None


class CouncilMemberInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    provider: Literal["codex", "claude", "gemini", "kimi"]
    model: str | None = Field(default=None, min_length=1, max_length=256)
    role: Literal["proposer", "reviewer"]
    reasoning_effort: Literal["low", "medium", "high", "xhigh", "max", "ultra"] | None = None


class SessionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    task: str
    model: str = Field(min_length=1, max_length=256)
    context: Literal[8192, 16384] = 8192
    mode: Literal["local", "hybrid"] = "local"
    template: WorkflowTemplate = "master_prompt"
    context_snapshot_id: int | None = Field(default=None, ge=1, le=2**53 - 1)
    main_brain: BrainSelectionInput | None = None
    council_members: list[CouncilMemberInput] | None = Field(default=None, max_length=4)
    allow_smaller_fallback: bool = False


class ResumeInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    execution_revision: int = Field(ge=1, le=2**63 - 1)
    state_revision: int = Field(ge=0, le=2**63 - 1)


class RerunDraftInput(ResumeInput):
    stage: str = Field(min_length=1, max_length=96)


class ReplacementInput(RerunDraftInput):
    model: str = Field(min_length=1, max_length=256)
    attempt_id: int = Field(ge=1, le=2**53 - 1)


class RerunDraftSummary(BaseModel):
    id: int
    stage: str
    execution_revision: int
    state_revision: int
    created_at: str


class WorkflowPreviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    preset: Literal["quick", "balanced", "deep", "technical", "local_only", "custom"]
    custom: dict | None = None
    context: Literal[8192, 16384] | None = None
    main_brain: BrainSelectionInput | None = None


class PresetSessionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    preset: Literal["local_only", "quick", "balanced", "deep", "technical", "custom"]
    task: str
    context: Literal[8192, 16384] = 8192
    main_brain: BrainSelectionInput | None = None
    custom: dict | None = None


PositiveRevision = Annotated[int, Field(ge=1, le=2**63 - 1)]
RequirementId = Annotated[str, Field(pattern=r"^R[0-9]{3,19}$")]
EvidenceId = Annotated[str, Field(pattern=r"^E[0-9]{3,19}$")]
RequirementText = Annotated[str, Field(min_length=1, max_length=500)]
EvidenceIds = Annotated[list[EvidenceId], Field(max_length=100)]


class RegistryInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class PrepareInput(RegistryInput):
    task: str
    model: str = Field(min_length=1, max_length=256)
    requirements: list[RequirementText] = Field(min_length=1, max_length=32)


class RevisionInput(RegistryInput):
    revision: PositiveRevision


class ReviseInput(RevisionInput):
    requirement_id: RequirementId | None = None
    addition: RequirementText | None = None
    interpretation: RequirementText | None = None
    priority: Literal["required", "preferred", "optional"] | None = None
    acceptance_criterion: RequirementText | None = None
    status: Literal["pending", "not_applicable"] | None = None
    conflict_with: RequirementId | None = None
    conflict_action: Literal["add", "resolve"] | None = None
    conflict_note: RequirementText | None = None


class ApproveInput(RevisionInput):
    context: Literal[8192, 16384] = 8192
    mode: Literal["local", "hybrid"] = "local"
    template: WorkflowTemplate = "master_prompt"
    context_snapshot_id: int | None = Field(default=None, ge=1, le=2**53 - 1)
    main_brain: BrainSelectionInput | None = None
    council_members: list[CouncilMemberInput] | None = Field(default=None, max_length=4)
    allow_smaller_fallback: bool = False


class EvidenceInput(RevisionInput):
    requirement_id: RequirementId
    path: str = Field(min_length=1, max_length=1024)
    start_line: PositiveRevision
    end_line: PositiveRevision
    kind: Literal["file", "test", "command", "document", "external"] = "file"
    label: str | None = Field(default=None, min_length=1, max_length=250)
    locator: str | None = Field(default=None, min_length=1, max_length=1024)
    external_approved: bool = False


class ClaimInput(RevisionInput):
    requirement_id: RequirementId
    text: str = Field(min_length=1, max_length=1000)
    classification: Literal["verified", "supported_inference", "assumption", "unverified", "contradicted"]
    evidence_ids: EvidenceIds = Field(default_factory=list)


class VerifyInput(RevisionInput):
    requirement_id: RequirementId
    status: Literal["pending", "covered", "verified", "partial", "failed", "unresolved", "not_applicable"]
    note: str = Field(min_length=1, max_length=1000)
    evidence_ids: EvidenceIds = Field(default_factory=list)


def require_browser_origin(request: Request):
    if request.headers.getlist("origin") != [f"http://{request.headers.get('host')}"]:
        raise HTTPException(403, "Use the local AI Council page for this action.")


def require_local_stream(request: Request):
    if request.headers.getlist("origin"):
        require_browser_origin(request)
    if request.headers.get("sec-fetch-site") not in (None, "none", "same-origin"):
        raise HTTPException(403, "Open the session on the local AI Council page.")


async def browser_json_body(request: Request, *, limit=RUN_BODY_LIMIT) -> bytearray:
    require_browser_origin(request)
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "Send the request as JSON.")
    body = bytearray()
    try:
        async with asyncio.timeout(5):
            async for chunk in request.stream():
                if len(body) + len(chunk) > limit:
                    raise HTTPException(413, "The request is too large.")
                body.extend(chunk)
    except TimeoutError:
        raise HTTPException(408, "The session request timed out.") from None
    except ClientDisconnect:
        raise HTTPException(400, "The session request was interrupted.") from None
    return body


async def session_input(request: Request) -> SessionInput:
    body = await browser_json_body(request)
    try:
        value = SessionInput.model_validate_json(body)
        validate_task(value.task)
        return value
    except ValueError:
        raise HTTPException(422, "Supply a supported mode, model, context, and a task of 1–3,000 UTF-8 bytes.") from None


def registry_body(model):
    async def parse(request: Request):
        body = await browser_json_body(request)
        try:
            return model.model_validate_json(body)
        except ValueError:
            raise HTTPException(422, "Provide valid registry fields and limits.") from None
    return parse


@contextmanager
def read_history(database: Path):
    try:
        with open_history(database) as store:
            yield store
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, ProviderError):
        raise HTTPException(503, "Session data is unavailable. Check the workspace with the CLI.") from None


@contextmanager
def write_registry(database: Path):
    try:
        with open_store(database) as store:
            yield store
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, ProviderError):
        raise HTTPException(503, "The registry could not be saved. Check the local workspace.") from None


def get_session(store, session_id):
    session = store.get(session_id) if store is not None else None
    if session is None:
        raise HTTPException(404, "Session not found.")
    return session


def selected_registry(session, revision):
    if revision is None:
        return session["registry"]
    match = next((version for version in session["requirement_history"] if version["revision"] == revision), None)
    if match is None:
        raise HTTPException(404, "Requirements revision not found.")
    return match


def browser_codex(check_cancelled, *, model=CODEX_DEFAULT_MODEL, timeout=DEFAULT_PROVIDER_TIMEOUT,
                  reasoning_effort=None):
    return Codex(find_codex(None), model, timeout, reasoning_effort,
                 check_cancelled=check_cancelled, launch_guard=check_cancelled)


def browser_cloud_provider(provider: str):
    def factory(check_cancelled, *, model=None, timeout=DEFAULT_PROVIDER_TIMEOUT, reasoning_effort=None):
        return create_cloud_provider(
            provider, model=model, timeout=timeout, reasoning_effort=reasoning_effort,
            check_cancelled=check_cancelled, launch_guard=check_cancelled,
        )
    return factory


def local_budget_blocks_resume(session):
    try:
        SessionStore.require_local_budget(session)
    except LocalBudgetExhausted:
        return True
    return False


def _current_agent_catalog(database: Path):
    try:
        with open_history(database) as store:
            if store is None or store.schema_version < 8:
                return None
            return store.agents.get()["agents"]
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, ProviderError):
        return None


def preset_expired(session, *, agent_catalog=None):
    preset = workflow_preset(session["workflow_version"])
    started_at = session.get("rerun_started_at") or session["created_at"]
    config = session.get("council_config") if isinstance(session.get("council_config"), dict) else {}
    return preset is not None and preset_seconds_remaining(
        started_at, preset=preset, main_brain=config.get("main_brain"), custom=config.get("custom"),
        agent_catalog=agent_catalog,
    ) <= 0


def execution_elapsed_seconds(timing, *, running):
    if timing["started_at"] is None or timing["last_event_at"] is None:
        return None
    started = datetime.fromisoformat(timing["started_at"]).replace(tzinfo=timezone.utc)
    ended = (datetime.now(timezone.utc) if running
             else datetime.fromisoformat(timing["last_event_at"]).replace(tzinfo=timezone.utc))
    elapsed = (ended - started).total_seconds()
    return int(elapsed) if elapsed >= 0 else None


def can_resume(session, *, recovery_required, expired):
    if not recovery_required and session["status"] not in {"paused", "failed", "cancelled", "interrupted"}:
        return False
    if session["execution"]["context"] is None or session["requirements_revision"] != (session["registry"] or {}).get("revision"):
        return False
    if expired or local_budget_blocks_resume(session):
        return False
    if session["mode"] == "hybrid":
        ledger = session["cloud_usage"]
        saved = [step["stage"] for step in session["steps"] if is_cloud_provider(step.get("provider"))]
        return ledger is not None and ledger["attempted_stages"] == saved
    return True


def create_app(database: Path = DATABASE, *, web_build: Path = WEB_BUILD, ollama=Ollama,
               codex=browser_codex, cloud_providers=None, cloud_health=None) -> FastAPI:
    providers_map = dict(cloud_providers) if cloud_providers is not None else {}
    providers_map.setdefault("codex", codex)
    for pid in CLOUD_PROVIDERS:
        providers_map.setdefault(pid, browser_cloud_provider(pid))
    local = LocalRuns(database, ollama, codex, cloud_providers=providers_map)
    model_manager = ModelManager(database, ollama=ollama, cloud_health=cloud_health)

    @asynccontextmanager
    async def lifespan(_app):
        await run_in_threadpool(local.recover)
        try:
            yield
        finally:
            await run_in_threadpool(local.shutdown)

    app = FastAPI(title="AI Council", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.include_router(create_agent_router(database, require_local=require_local_stream, read_json=browser_json_body))
    app.include_router(create_benchmark_router(database, ollama=ollama, require_origin=require_browser_origin,
                                               require_local=require_local_stream))
    app.include_router(create_model_router(database, ollama=ollama, require_origin=require_browser_origin,
                                           require_local=require_local_stream, manager=model_manager))
    app.include_router(create_project_router(database, require_local=require_local_stream, read_json=browser_json_body))
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @app.middleware("http")
    async def local_content_headers(request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
        )
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/api/sessions", response_model=list[SessionSummary], dependencies=[Depends(require_local_stream)])
    def history():
        with read_history(database) as store:
            return [
                SessionSummary.model_validate({
                    **row, "template": workflow_template(row["workflow_version"], row.get("council_config")),
                    "preset": workflow_preset(row["workflow_version"]),
                })
                for row in store.recent()
            ] if store is not None else []

    @app.get("/api/models", dependencies=[Depends(require_local_stream)])
    def installed_models() -> list[str]:
        try:
            return local.models()
        except ProviderError:
            raise HTTPException(503, OLLAMA_UNAVAILABLE) from None

    @app.get("/api/providers", dependencies=[Depends(require_local_stream)])
    def available_providers():
        try:
            inventory = model_manager.inventory()
        except (OSError, sqlite3.Error, ValueError, ProviderError):
            raise HTTPException(503, "Provider status is unavailable.") from None
        local_models = [item["name"] for item in inventory["models"]]
        providers = []
        for entry in inventory["providers"]:
            if entry["id"] == "ollama":
                providers.append({
                    "id": "ollama",
                    "display_name": "Ollama (Local)",
                    "kind": "local",
                    "destination": "Local Ollama on this PC",
                    "status": entry["status"],
                    "version": entry["version"],
                    "default_model": local_models[0] if local_models else None,
                    "models": local_models,
                    "supports_reasoning_effort": False,
                })
            else:
                spec = CLOUD_PROVIDER_SPECS[entry["id"]]
                providers.append({
                    "id": entry["id"],
                    "display_name": entry.get("display_name", spec.display_name),
                    "kind": "cloud",
                    "destination": entry.get("destination", spec.destination),
                    "status": entry["status"],
                    "version": entry["version"],
                    "default_model": entry.get("default_model", spec.default_model),
                    "models": entry.get("models", list(spec.models)),
                    "supports_reasoning_effort": entry.get(
                        "supports_reasoning_effort", "reasoning_effort" in spec.settings,
                    ),
                })
        return {"local_models": local_models, "providers": providers}

    @app.get("/api/diagnostics", dependencies=[Depends(require_local_stream)])
    def diagnostics():
        providers = []
        installed_models = []
        hardware = None
        try:
            inventory = model_manager.inventory()
            providers = inventory.get("providers", [])
            installed_models = inventory.get("models", [])
            hardware = inventory.get("hardware")
        except (OSError, sqlite3.Error, ValueError, ProviderError):
            providers = [{
                "id": "ollama",
                "display_name": "Ollama",
                "status": "provider_unavailable",
                "version": None,
            }]
        database_status = "ok"
        rows = []
        try:
            with read_history(database) as store:
                rows = store.recent() if store is not None else []
        except HTTPException:
            database_status = "error"
        return {
            "app": {
                "title": "AI Council",
                "schema_version": SCHEMA_VERSION,
                "database_name": database.name,
                "database_exists": database.exists(),
                "database_status": database_status,
            },
            "security": {
                "loopback_only": True,
                "same_origin_mutations": True,
                "csp_enabled": True,
                "api_keys_stripped": True,
                "cloud_consent_required": True,
                "auto_execute_prompts": False,
                "secret_files_excluded": True,
            },
            "providers": providers,
            "models": {
                "installed_count": len(installed_models),
                "resident": [
                    item["name"] for item in installed_models
                    if item.get("resident_vram_bytes") is not None
                ],
            },
            "hardware": hardware,
            "sessions": {
                "total_recent": len(rows),
                "active_runs": sum(1 for row in rows if row.get("status") in ("running", "pausing")),
            },
            "capabilities": {
                "workflow_templates": list(WORKFLOW_TEMPLATES.keys()),
                "executable_presets": list(EXECUTABLE_PRESETS),
                "cloud_providers": list(CLOUD_PROVIDERS),
            },
        }

    @app.post("/api/workflow-plans/preview")
    async def workflow_preview(request: Request):
        body = await browser_json_body(request)
        try:
            value = WorkflowPreviewInput.model_validate_json(body)
        except ValueError:
            raise HTTPException(422, "Supply a supported preset, custom recipe or Local Only context.") from None
        executable = value.preset in EXECUTABLE_PRESETS
        brain_dict = value.main_brain.model_dump(exclude_none=True) if value.main_brain is not None else None
        try:
            if executable:
                if value.preset == "custom":
                    if value.context is not None or value.main_brain is not None:
                        raise ValueError("Configure custom context and synthesis inside the recipe.")
                    plan = preset_plan(preset="custom", custom=value.custom)
                else:
                    if value.custom is not None:
                        raise ValueError("A built-in preset cannot include a custom recipe.")
                    if value.preset != "local_only" and value.context is not None:
                        raise ValueError("Select an explicit context only for Local Only.")
                    plan = preset_plan(
                        value.context or 8192, preset=value.preset, main_brain=brain_dict,
                        agent_catalog=_current_agent_catalog(database),
                    )
            else:
                if value.context is not None:
                    raise ValueError("Select an explicit context only for Local Only.")
                plan = resolve_workflow_plan(
                    value.preset, custom=value.custom, main_brain=brain_dict,
                    agent_catalog=_current_agent_catalog(database),
                )
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        return {"plan": asdict(plan), "execution_available": executable}

    async def start_run(response, task, model, context, *, workflow_version, hybrid=False,
                        context_snapshot_id=None, council_config=None, allow_smaller_fallback=False):
        try:
            session_id = await asyncio.wrap_future(
                local.start(task, model, context, hybrid=hybrid, context_snapshot_id=context_snapshot_id,
                            workflow_version=workflow_version, council_config=council_config,
                            allow_smaller_fallback=allow_smaller_fallback),
            )
        except WorkloadBusy:
            raise HTTPException(409, "Another AI Council workload is running. Try again when it finishes.") from None
        except UnknownLocalModel as error:
            message = str(error) if (
                workflow_preset(workflow_version) or workflow_version == CONFIGURABLE_COUNCIL_WORKFLOW
            ) else "Choose an installed local Ollama model."
            raise HTTPException(422, message) from None
        except ContextSelectionError as error:
            raise HTTPException(409, str(error)) from None
        except ProviderError:
            raise HTTPException(503, OLLAMA_UNAVAILABLE) from None
        except (OSError, sqlite3.Error, RuntimeError):
            raise HTTPException(503, "The session could not be started. Check the local workspace.") from None
        except ValueError as error:
            if "schema" in str(error).casefold():
                raise HTTPException(503, "The session could not be started. Check the local workspace.") from None
            raise HTTPException(422, str(error)) from None
        response.headers["Location"] = f"/api/sessions/{session_id}"
        return {"id": session_id}

    def resolve_session_routing(local_model, *, mode, template, main_brain, council_members):
        if main_brain is None and not council_members and template in TEMPLATE_WORKFLOWS:
            return TEMPLATE_WORKFLOWS[template], mode == "hybrid", None
        brain = main_brain.model_dump() if main_brain is not None else {
            "provider": "codex" if mode == "hybrid" else "ollama",
            "model": None if mode == "hybrid" else local_model,
            "reasoning_effort": None,
        }
        members = [item.model_dump() for item in (council_members or [])]
        if not members and mode == "hybrid" and main_brain is None:
            members = [{"provider": "codex", "model": None, "role": "proposer", "reasoning_effort": None}]
        config = normalize_council_config(
            {"template": template, "main_brain": brain, "council_members": members},
            local_model=local_model, template=template,
        )
        return CONFIGURABLE_COUNCIL_WORKFLOW, council_uses_cloud(config), config

    @app.post("/api/sessions", status_code=202)
    async def start_session(request: Request, response: Response) -> dict[str, str]:
        value = await session_input(request)
        try:
            wf_version, is_hybrid, council_config = resolve_session_routing(
                value.model, mode=value.mode, template=value.template,
                main_brain=value.main_brain, council_members=value.council_members,
            )
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        return await start_run(
            response, value.task, value.model, value.context, hybrid=is_hybrid,
            context_snapshot_id=value.context_snapshot_id,
            workflow_version=wf_version, council_config=council_config,
            allow_smaller_fallback=value.allow_smaller_fallback,
        )

    @app.post("/api/sessions/preset", status_code=202)
    async def start_preset_session(request: Request, response: Response) -> dict[str, str]:
        body = await browser_json_body(request)
        try:
            value = PresetSessionInput.model_validate_json(body)
            validate_task(value.task)
            brain_dict = value.main_brain.model_dump(exclude_none=True) if value.main_brain is not None else None
            if value.preset == "custom":
                if value.custom is None or brain_dict is not None:
                    raise ValueError("Supply a custom workflow recipe.")
                plan = preset_plan(preset="custom", custom=value.custom)
                return await start_run(
                    response, value.task, None, None,
                    hybrid=plan.planned_cloud_calls > 0,
                    workflow_version=PRESET_WORKFLOWS["custom"],
                    council_config={"preset": "custom", "custom": value.custom},
                )
            if value.custom is not None:
                raise ValueError("Custom recipes require the Custom preset.")
            if brain_dict is not None and value.preset == "local_only":
                raise ValueError("Local Only uses fixed local routing.")
            plan = preset_plan(
                value.context, preset=value.preset, main_brain=brain_dict,
                agent_catalog=_current_agent_catalog(database),
            )
        except ValueError as error:
            detail = str(error)
            if any(word in detail.casefold() for word in ("cycle", "exceeds", "custom", "recipe", "limits", "agent", "dependency", "dependencies")):
                raise HTTPException(422, detail) from None
            raise HTTPException(
                422, "Select a supported preset, context and a task of 1–3,000 UTF-8 bytes.",
            ) from None
        council_config = (
            {"preset": value.preset, "main_brain": brain_dict}
            if brain_dict is not None else None
        )
        return await start_run(
            response, value.task, None, value.context,
            hybrid=(plan.planned_cloud_calls > 0),
            workflow_version=PRESET_WORKFLOWS[value.preset],
            council_config=council_config,
        )

    @app.post("/api/sessions/prepare", status_code=201)
    def prepare_registry(value: Annotated[PrepareInput, Depends(registry_body(PrepareInput))], response: Response):
        try:
            validate_task(value.task)
            entries = manual_requirements(value.requirements)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        with write_registry(database) as store:
            session_id = store.prepare(value.task, value.model, entries)
        response.headers["Location"] = f"/api/sessions/{session_id}/requirements"
        return {"id": session_id, "revision": 1}

    @app.get("/api/sessions/{session_id}/requirements", dependencies=[Depends(require_local_stream)])
    def requirements_registry(session_id: SESSION_ID, revision: PositiveRevision | None = None):
        with read_history(database) as store:
            session = get_session(store, session_id)
            selected = selected_registry(session, revision)
            return {
                "status": session["status"], "revision": selected["revision"] if selected else None,
                "current_revision": (session["registry"] or {}).get("revision"),
                "pinned_revision": session["requirements_revision"], "entries": selected["entries"] if selected else [],
                "revisions": [{"revision": item["revision"], "created_at": item["created_at"]}
                              for item in session["requirement_history"]],
                "assumptions": [{key: item[key] for key in ("id", "summary", "requirement_ids")}
                                for item in session.get("unresolved_assumptions", ())],
            }

    @app.post("/api/sessions/{session_id}/requirements/revise", status_code=201)
    def revise_registry(session_id: SESSION_ID, value: Annotated[ReviseInput, Depends(registry_body(ReviseInput))]):
        with read_history(database) as history:
            session = get_session(history, session_id)
            if selected_registry(session, None) is None:
                raise HTTPException(409, "This session has no requirements registry.")
        with write_registry(database) as store:
            try:
                revision = store.revise_requirements(session_id, value.revision, **value.model_dump(exclude={"revision"}))
            except ValueError as error:
                code = 409 if "revision changed" in str(error) else 422
                raise HTTPException(code, str(error)) from None
        return {"revision": revision}

    @app.post("/api/sessions/{session_id}/requirements/approve", status_code=202)
    def approve_registry(session_id: SESSION_ID, value: Annotated[ApproveInput, Depends(registry_body(ApproveInput))],
                         response: Response):
        with read_history(database) as store:
            session = get_session(store, session_id)
            registry = selected_registry(session, None)
            if session["status"] != "draft" or registry is None or value.revision != registry["revision"]:
                raise HTTPException(409, "The draft changed. Review the current revision before starting.")
            if any(conflict["status"] == "open" for entry in registry["entries"] for conflict in entry["conflicts"]):
                raise HTTPException(409, "Resolve open requirement conflicts before starting.")
        try:
            wf_version, is_hybrid, council_config = resolve_session_routing(
                session["local_model"], mode=value.mode, template=value.template,
                main_brain=value.main_brain, council_members=value.council_members,
            )
            local.start(session["task"], session["local_model"], value.context, hybrid=is_hybrid,
                        prepared_id=session_id, revision=value.revision, context_snapshot_id=value.context_snapshot_id,
                        workflow_version=wf_version, council_config=council_config).result()
        except WorkloadBusy:
            raise HTTPException(409, "Another AI Council workload is running. Try again when it finishes.") from None
        except DraftConflict as error:
            raise HTTPException(409, str(error)) from None
        except ContextSelectionError as error:
            raise HTTPException(409, str(error)) from None
        except UnknownLocalModel:
            raise HTTPException(422, "Choose an installed local Ollama model.") from None
        except ProviderError:
            raise HTTPException(503, OLLAMA_UNAVAILABLE) from None
        except (OSError, sqlite3.Error, ValueError, RuntimeError):
            raise HTTPException(503, "The session could not be started. Check the local workspace.") from None
        response.headers["Location"] = f"/api/sessions/{session_id}"
        return {"id": session_id, "revision": value.revision}

    @app.get("/api/sessions/{session_id}/evidence", dependencies=[Depends(require_local_stream)])
    def evidence_registry(session_id: SESSION_ID, revision: PositiveRevision | None = None):
        with read_history(database) as store:
            session = get_session(store, session_id)
            selected = selected_registry(session, revision if revision is not None else session["requirements_revision"])
            if selected is None:
                raise HTTPException(404, "This session has no requirements registry.")
            return store.evidence.report(session_id, selected["revision"])

    def write_evidence(session_id, value, method):
        with read_history(database) as history:
            selected_registry(get_session(history, session_id), value.revision)
        with write_registry(database) as store:
            try:
                return method(store.evidence, session_id, **value.model_dump())
            except ValueError as error:
                raise HTTPException(422, str(error)) from None

    @app.post("/api/sessions/{session_id}/evidence/references", status_code=201)
    def record_reference(session_id: SESSION_ID, value: Annotated[EvidenceInput, Depends(registry_body(EvidenceInput))]):
        return {"id": write_evidence(session_id, value, EvidenceRegistry.add_file)}

    @app.post("/api/sessions/{session_id}/evidence/claims", status_code=201)
    def record_claim(session_id: SESSION_ID, value: Annotated[ClaimInput, Depends(registry_body(ClaimInput))]):
        return {"id": write_evidence(session_id, value, EvidenceRegistry.add_claim)}

    @app.post("/api/sessions/{session_id}/evidence/verification", status_code=201)
    def record_verification(session_id: SESSION_ID, value: Annotated[VerifyInput, Depends(registry_body(VerifyInput))]):
        write_evidence(session_id, value, EvidenceRegistry.verify)
        return {"revision": value.revision}

    @app.get("/api/sessions/{session_id}", response_model=SessionDetail, dependencies=[Depends(require_local_stream)])
    def session_detail(session_id: SESSION_ID, execution_revision: EXECUTION_REVISION | None = None):
        with read_history(database) as store:
            session = store.get(session_id, execution_revision=execution_revision) if store is not None else None
            if session is None:
                raise HTTPException(404, "Session not found.")
            running = session["status"] in {"running", "pausing"}
            live = running and local.active(session_id) is not None
            recovery_required = running and local.needs_recovery(session_id)
            if running and not live and not recovery_required and session["execution"]["context"] is not None:
                # Another CLI or web worker may have died after this service started.
                # The resume request rechecks ownership, status and revisions before any write.
                try:
                    with workspace_workload(local.lock_path):
                        recovery_required = True
                except (WorkloadBusy, OSError):
                    pass
            archived = session.get("archived_execution", False)
            pinned_catalog = (
                store.agents.get(session["agent_catalog_revision"])["agents"]
                if store.schema_version >= 8 and session.get("agent_catalog_revision") is not None else None
            )
            expired = (
                not archived and session["status"] != "complete"
                and preset_expired(session, agent_catalog=pinned_catalog)
            )
            return SessionDetail.model_validate({
                **session, "template": workflow_template(session["workflow_version"], session.get("council_config")),
                "live": live and not recovery_required,
                "resumable": not archived and can_resume(
                    session, recovery_required=recovery_required, expired=expired,
                ),
                "recovery_required": recovery_required, "cloud_budget": session["cloud_usage"],
                "execution_elapsed_seconds": execution_elapsed_seconds(
                    session["execution_timing"], running=running and not recovery_required,
                ),
                "local_budget": session["local_usage"],
                "local_budget_blocked": (not running or recovery_required) and local_budget_blocks_resume(session),
                "approval_expired": session["status"] == "cancelled" and CloudApprovalExpired.is_expiry_error(session["error"]),
                "preset_expired": expired,
            })

    @app.get("/api/sessions/{session_id}/rerun-preview", dependencies=[Depends(require_local_stream)])
    def rerun_preview(session_id: SESSION_ID, stage: Annotated[str, Query(min_length=1, max_length=96)]):
        with read_history(database) as store:
            session = get_session(store, session_id)
        if (
            session["workflow_version"] != LOCAL_ONLY_PRESET_WORKFLOW
            or session["mode"] != "local"
            or session["status"] != "complete"
        ):
            raise HTTPException(409, "Rerun preview is available for completed Local Only sessions.")
        try:
            retained, invalidated = preset_rerun_impact(stage)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        retained_steps = {step["stage"]: step for step in session["steps"] if step["stage"] in retained}
        blocker = None
        execution = session["execution"]
        replacement = session.get("replacement")
        if replacement is not None and replacement["stage"] in invalidated:
            blocker = "This rerun would invalidate the approved replacement stage."
        elif session["requirements_revision"] != (session["registry"] or {}).get("revision"):
            blocker = "The approved requirements changed after this execution."
        elif not execution["settings_pinned"] or execution["context"] is None or execution["timeout"] is None:
            blocker = "The source execution lacks saved browser context and timeout settings."
        elif any(
            step["provider"] == "ollama" and not all(step.get(field) for field in (
                "local_attempt_id", "prompt_sha256", "stage_definition_sha256",
            )) for step in retained_steps.values()
        ):
            blocker = "A retained local stage lacks input and attempt provenance."
        elif session["local_usage"]["remaining"] is None:
            blocker = "This session lacks a pinned local call budget."
        elif local_budget_blocks_resume({**session, "steps": [], "inherited_steps": retained_steps}):
            blocker = "The remaining Ollama calls cannot cover the required rerun stages."
        return {
            "stage": stage,
            "retained": retained,
            "invalidated": invalidated,
            "execution_available": blocker is None,
            **({"execution_blocker": blocker} if blocker is not None else {}),
        }

    @app.get("/api/sessions/{session_id}/rerun-drafts", dependencies=[Depends(require_local_stream)])
    def rerun_drafts(session_id: SESSION_ID) -> list[RerunDraftSummary]:
        with read_history(database) as store:
            get_session(store, session_id)
            return [RerunDraftSummary.model_validate(draft) for draft in store.list_rerun_drafts(session_id)]

    @app.post("/api/sessions/{session_id}/rerun-drafts")
    async def save_rerun_draft(session_id: SESSION_ID, request: Request) -> RerunDraftSummary:
        body = await browser_json_body(request)
        try:
            value = RerunDraftInput.model_validate_json(body)
            preset_rerun_impact(value.stage)
        except ValueError:
            raise HTTPException(422, "Select a saved Local Only stage and provide the reviewed revisions.") from None

        def save():
            revisions = {
                "expected_state_revision": value.state_revision,
                "expected_execution_revision": value.execution_revision,
            }
            with read_history(database) as history:
                session = get_session(history, session_id)
                try:
                    validate_rerun_draft_source(session, **revisions)
                except ValueError as error:
                    raise HTTPException(409, str(error)) from None
            with write_registry(database) as store:
                try:
                    return store.save_rerun_draft(session_id, value.stage, **revisions)
                except ValueError as error:
                    raise HTTPException(409, str(error)) from None

        return RerunDraftSummary.model_validate(await run_in_threadpool(save))

    @app.post("/api/sessions/{session_id}/rerun-drafts/{draft_id}/start", status_code=202)
    async def activate_rerun_draft(
        session_id: SESSION_ID, draft_id: Annotated[int, PathParam(ge=2, le=2**63 - 1)],
        request: Request, response: Response,
    ) -> dict[str, str]:
        body = await browser_json_body(request)
        try:
            value = ResumeInput.model_validate_json(body)
        except ValueError:
            raise HTTPException(422, "Supply the reviewed execution and state revisions.") from None
        with read_history(database) as store:
            session = get_session(store, session_id)
            try:
                validate_rerun_draft_source(
                    session, expected_state_revision=value.state_revision,
                    expected_execution_revision=value.execution_revision,
                )
            except ValueError as error:
                raise HTTPException(409, str(error)) from None
            if not any(draft["id"] == draft_id for draft in store.list_rerun_drafts(session_id)):
                raise HTTPException(404, "Rerun draft not found.")
        try:
            await asyncio.wrap_future(local.activate_rerun(
                session_id, draft_id, state_revision=value.state_revision, execution_revision=value.execution_revision,
            ))
        except WorkloadBusy:
            raise HTTPException(409, "Another AI Council workload is running. Try again when it finishes.") from None
        except ResumeConflict as error:
            raise HTTPException(409, str(error)) from None
        except UnknownLocalModel as error:
            raise HTTPException(422, str(error)) from None
        except ProviderError:
            raise HTTPException(503, OLLAMA_UNAVAILABLE) from None
        except (OSError, sqlite3.Error, ValueError, RuntimeError):
            raise HTTPException(503, "The rerun could not be started. Check the local workspace.") from None
        response.headers["Location"] = f"/api/sessions/{session_id}"
        return {"id": session_id}

    @app.get("/api/sessions/{session_id}/failed-agent-replacement", dependencies=[Depends(require_local_stream)])
    def failed_agent_replacement_preview(session_id: SESSION_ID):
        with read_history(database) as store:
            get_session(store, session_id)
            try:
                return store.replacement_preview(session_id)
            except ValueError as error:
                raise HTTPException(409, str(error)) from None

    @app.post("/api/sessions/{session_id}/failed-agent-replacement", status_code=202)
    async def activate_failed_agent_replacement(
        session_id: SESSION_ID, request: Request, response: Response,
    ) -> dict[str, str]:
        body = await browser_json_body(request)
        try:
            value = ReplacementInput.model_validate_json(body)
        except ValueError:
            raise HTTPException(422, "Select a replacement model and provide the reviewed failure and revisions.") from None
        with read_history(database) as store:
            get_session(store, session_id)
        try:
            await asyncio.wrap_future(local.activate_replacement(session_id, **value.model_dump()))
        except WorkloadBusy:
            raise HTTPException(409, "Another AI Council workload is running. Try again when it finishes.") from None
        except ResumeConflict as error:
            raise HTTPException(409, str(error)) from None
        except UnknownLocalModel as error:
            raise HTTPException(422, str(error)) from None
        except ProviderError:
            raise HTTPException(503, OLLAMA_UNAVAILABLE) from None
        except (OSError, sqlite3.Error, ValueError, RuntimeError):
            raise HTTPException(503, "The replacement could not be started. Check the local workspace.") from None
        response.headers["Location"] = f"/api/sessions/{session_id}"
        return {"id": session_id}

    @app.post("/api/sessions/{session_id}/pause", status_code=202)
    def pause_session(session_id: SESSION_ID, request: Request, execution_revision: EXECUTION_REVISION = 1) -> dict[str, str]:
        require_browser_origin(request)
        try:
            pausing = local.pause(session_id, execution_revision=execution_revision)
        except (OSError, sqlite3.Error, ValueError):
            raise HTTPException(503, "The pause request could not be saved.") from None
        if not pausing:
            raise HTTPException(409, "This session cannot pause in its current state.")
        return {"status": "pausing"}

    @app.post("/api/sessions/{session_id}/resume", status_code=202)
    async def resume_session(session_id: SESSION_ID, request: Request, response: Response) -> dict[str, str]:
        body = await browser_json_body(request)
        try:
            value = ResumeInput.model_validate_json(body)
        except ValueError:
            raise HTTPException(422, "Supply the displayed execution and state revisions.") from None
        with read_history(database) as store:
            session = store.get(session_id) if store is not None else None
            if session is None:
                raise HTTPException(404, "Session not found.")
            if session["execution"]["context"] is None:
                raise HTTPException(409, "This session has no saved browser execution settings.")
            if preset_expired(session):
                preset_name = workflow_preset(session["workflow_version"])
                message = (
                    f"The {preset_name.replace('_', ' ').title()} session time limit expired. Start a new session."
                    if preset_name else PRESET_TIME_EXPIRED
                )
                raise HTTPException(409, message)
        try:
            await asyncio.wrap_future(local.resume(
                session_id, state_revision=value.state_revision, execution_revision=value.execution_revision,
            ))
        except WorkloadBusy:
            raise HTTPException(409, "Another AI Council workload is running. Try again when it finishes.") from None
        except ResumeConflict as error:
            raise HTTPException(409, str(error)) from None
        except UnknownLocalModel as error:
            raise HTTPException(422, str(error) or "Choose an installed local Ollama model.") from None
        except (OSError, sqlite3.Error, ValueError, RuntimeError):
            raise HTTPException(503, "The session could not be resumed. Check the local workspace.") from None
        response.headers["Location"] = f"/api/sessions/{session_id}"
        return {"id": session_id}

    @app.get(
        "/api/sessions/{session_id}/cloud-preview", response_model=CloudReview,
        dependencies=[Depends(require_local_stream)],
    )
    def cloud_preview(session_id: SESSION_ID):
        live = local.active(session_id)
        preview = live.pending_cloud() if live is not None else None
        if preview is None:
            raise HTTPException(404, "No Codex payload is awaiting approval.")
        return preview

    @app.get("/api/sessions/{session_id}/export", dependencies=[Depends(require_local_stream)])
    def export_session(
        session_id: SESSION_ID, format: Literal["markdown", "text", "json"] = "json",
        execution_revision: EXECUTION_REVISION | None = None,
    ):
        with read_history(database) as store:
            session = store.get(session_id, include_evidence=True, execution_revision=execution_revision) if store is not None else None
            if session is None:
                raise HTTPException(404, "Session not found.")
            if session["status"] != "complete":
                raise HTTPException(409, "Export is available for completed sessions.")
            checkpoints = [
                Checkpoint.model_validate(step).model_dump(
                    exclude={"inherited_from_revision"} if "inherited_from_revision" not in step else None,
                )
                for step in session["steps"]
            ]
            body = render_export(build_export(session, checkpoints), format).encode("utf-8", errors="backslashreplace")
        extension, media_type = {
            "markdown": ("md", "text/markdown"), "text": ("txt", "text/plain"), "json": ("json", "application/json"),
        }[format]
        exported_revision = session["execution"]["execution_revision"]
        revision_suffix = f"-execution-{exported_revision}" if exported_revision > 1 else ""
        return Response(body, media_type=media_type, headers={
            "Content-Disposition": f'attachment; filename="ai-council-{session_id}{revision_suffix}.{extension}"',
        })

    @app.post("/api/sessions/{session_id}/cloud-preview/{preview_id}/approve", status_code=202)
    def approve_cloud(session_id: SESSION_ID, preview_id: SESSION_ID, request: Request) -> dict[str, str]:
        require_browser_origin(request)
        live = local.active(session_id)
        if live is None or not live.approve_cloud(preview_id):
            raise HTTPException(409, "This Codex preview is no longer available for approval.")
        return {"status": "approved"}

    @app.get(
        "/api/sessions/{session_id}/events", response_class=EventSourceResponse,
        dependencies=[Depends(require_local_stream)],
    )
    async def session_events(session_id: SESSION_ID, request: Request):
        previous = None
        last_id = request.headers.get("last-event-id", "")
        after = int(last_id) if last_id.isascii() and last_id.isdecimal() and len(last_id) <= 19 else 0
        after = min(after, 2**63 - 1)
        for iteration in range(75):
            live = local.active(session_id)
            if live is None or iteration % 5 == 0:
                events = await run_in_threadpool(saved_events, session_id, after)
                for event in events:
                    after = event["sequence"]
                    yield ServerSentEvent(event="workflow", id=str(after), data=event)
                if len(events) == 100:
                    continue
            if live is None:
                yield ServerSentEvent(event="finished", data={})
                return
            snapshot = await run_in_threadpool(live.snapshot)
            if snapshot != previous:
                yield ServerSentEvent(event="progress", data=snapshot, retry=250)
                previous = snapshot
            await asyncio.sleep(0.2)

    def saved_events(session_id, after):
        try:
            with read_history(database) as store:
                return store.workflow_events(session_id, after=after) if store is not None else []
        except HTTPException:
            return []

    @app.post("/api/sessions/{session_id}/cancel", status_code=202)
    def cancel_session(session_id: SESSION_ID, request: Request, execution_revision: EXECUTION_REVISION = 1) -> dict[str, str]:
        require_browser_origin(request)
        try:
            cancelling = local.cancel(session_id, execution_revision=execution_revision)
        except (OSError, sqlite3.Error, ValueError, ProviderError):
            raise HTTPException(503, "The cancellation request could not be saved.") from None
        if not cancelling:
            raise HTTPException(409, "This session is no longer cancellable from this browser.")
        return {"status": "cancelling"}

    @app.get("/favicon.ico")
    def favicon():
        return Response(status_code=204)

    @app.get("/favicon.svg")
    def favicon_svg():
        svg_file = web_build / "favicon.svg"
        if not svg_file.is_file():
            return Response(status_code=204)
        return FileResponse(svg_file, media_type="image/svg+xml")

    @app.get("/", response_class=FileResponse)
    def index():
        index_file = web_build / "index.html"
        if not index_file.is_file():
            raise HTTPException(503, "Web client is missing. Build it with npm --prefix web run build.")
        return FileResponse(index_file)

    if (web_build / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=web_build / "assets"), name="assets")
    return app


def main():
    import uvicorn

    uvicorn.run(
        create_app(), host="127.0.0.1", port=8765, access_log=False, proxy_headers=False,
        timeout_graceful_shutdown=5,
    )


if __name__ == "__main__":
    main()
