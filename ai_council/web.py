import asyncio
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
import sqlite3
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Path as PathParam, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from fastapi.sse import EventSourceResponse, ServerSentEvent
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import ClientDisconnect

from .local_runs import LocalRuns, UnknownLocalModel
from .providers import Codex, Ollama, ProviderError, find_codex
from .sessions import DATABASE, PROJECT_ROOT, CloudApprovalExpired, open_history
from .workflow import validate_task
from .workload import WorkloadBusy


WEB_BUILD = PROJECT_ROOT / "web" / "dist"
SESSION_ID = Annotated[str, PathParam(pattern=r"^[a-f0-9]{32}$")]
RUN_BODY_LIMIT = 20_000
OLLAMA_UNAVAILABLE = "Ollama is unavailable. Start it and try again."


class SessionSummary(BaseModel):
    id: str
    task: str
    mode: str
    status: str
    local_model: str | None
    codex_model: str | None
    created_at: str


class Checkpoint(BaseModel):
    stage: str
    text: str
    provider: str | None = None
    model: str | None = None
    seconds: float | None = None
    usage: dict[str, int] | None = None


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


class CloudBudget(BaseModel):
    attempted_stages: list[str]
    limit: int
    remaining: int


class CloudReview(BaseModel):
    id: str
    stage: Literal["codex_proposal", "synthesis"]
    prompt: str
    attempt: int
    limit: int
    expires_after_seconds: int
    destination: Literal["Codex via ChatGPT"] = "Codex via ChatGPT"


class SessionDetail(SessionSummary):
    final: str | None
    steps: list[Checkpoint]
    stale_stages: list[str]
    final_verification: FinalCoverage | None = None
    live: bool = False
    recovery_required: bool = False
    cloud_budget: CloudBudget | None = None
    approval_expired: bool = False


class SessionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    task: str
    model: str = Field(min_length=1, max_length=256)
    context: Literal[8192, 16384] = 8192
    mode: Literal["local", "hybrid"] = "local"


def require_browser_origin(request: Request):
    if request.headers.getlist("origin") != [f"http://{request.headers.get('host')}"]:
        raise HTTPException(403, "Use the local AI Council page for this action.")


def require_local_stream(request: Request):
    if request.headers.getlist("origin"):
        require_browser_origin(request)
    if request.headers.get("sec-fetch-site") not in (None, "none", "same-origin"):
        raise HTTPException(403, "Open the session on the local AI Council page.")


async def session_input(request: Request) -> SessionInput:
    require_browser_origin(request)
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "Send the session as JSON.")
    body = bytearray()
    try:
        async with asyncio.timeout(5):
            async for chunk in request.stream():
                if len(body) + len(chunk) > RUN_BODY_LIMIT:
                    raise HTTPException(413, "The session request is too large.")
                body.extend(chunk)
    except TimeoutError:
        raise HTTPException(408, "The session request timed out.") from None
    except ClientDisconnect:
        raise HTTPException(400, "The session request was interrupted.") from None
    try:
        value = SessionInput.model_validate_json(body)
        validate_task(value.task)
        return value
    except ValueError:
        raise HTTPException(422, "Supply a supported mode, model, context, and a task of 1–3,000 UTF-8 bytes.") from None


@contextmanager
def read_history(database: Path):
    try:
        with open_history(database) as store:
            yield store
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, ProviderError):
        raise HTTPException(503, "Session data is unavailable. Check the workspace with the CLI.") from None


def browser_codex(check_cancelled):
    return Codex(find_codex(None), check_cancelled=check_cancelled)


def create_app(database: Path = DATABASE, *, web_build: Path = WEB_BUILD, ollama=Ollama,
               codex=browser_codex) -> FastAPI:
    local = LocalRuns(database, ollama, codex)

    @asynccontextmanager
    async def lifespan(_app):
        await run_in_threadpool(local.recover)
        try:
            yield
        finally:
            await run_in_threadpool(local.shutdown)

    app = FastAPI(title="AI Council", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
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

    @app.get("/api/sessions", response_model=list[SessionSummary])
    def history():
        with read_history(database) as store:
            return [SessionSummary.model_validate(row) for row in store.recent()] if store is not None else []

    @app.get("/api/models")
    def installed_models() -> list[str]:
        try:
            return local.models()
        except ProviderError:
            raise HTTPException(503, OLLAMA_UNAVAILABLE) from None

    @app.post("/api/sessions", status_code=202)
    async def start_session(request: Request, response: Response) -> dict[str, str]:
        value = await session_input(request)
        try:
            session_id = await asyncio.wrap_future(
                local.start(value.task, value.model, value.context, hybrid=value.mode == "hybrid"),
            )
        except WorkloadBusy:
            raise HTTPException(409, "Another AI Council workload is running. Try again when it finishes.") from None
        except UnknownLocalModel:
            raise HTTPException(422, "Choose an installed local Ollama model.") from None
        except ProviderError:
            raise HTTPException(503, OLLAMA_UNAVAILABLE) from None
        except (OSError, sqlite3.Error, ValueError, RuntimeError):
            raise HTTPException(503, "The session could not be started. Check the local workspace.") from None
        response.headers["Location"] = f"/api/sessions/{session_id}"
        return {"id": session_id}

    @app.get("/api/sessions/{session_id}", response_model=SessionDetail)
    def session_detail(session_id: SESSION_ID):
        with read_history(database) as store:
            session = store.get(session_id) if store is not None else None
            if session is None:
                raise HTTPException(404, "Session not found.")
            running = session["status"] == "running"
            recovery_required = running and local.needs_recovery(session_id)
            return SessionDetail.model_validate({
                **session, "live": running and not recovery_required and local.active(session_id) is not None,
                "recovery_required": recovery_required, "cloud_budget": session["cloud_usage"],
                "approval_expired": session["status"] == "cancelled" and session["error"] == CloudApprovalExpired.reason,
            })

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
    async def session_events(session_id: SESSION_ID):
        previous = None
        for _ in range(75):
            live = local.active(session_id)
            if live is None:
                yield ServerSentEvent(event="finished", data={})
                return
            snapshot = await run_in_threadpool(live.snapshot)
            if snapshot != previous:
                yield ServerSentEvent(event="progress", data=snapshot, retry=250)
                previous = snapshot
            await asyncio.sleep(0.2)

    @app.post("/api/sessions/{session_id}/cancel", status_code=202)
    def cancel_session(session_id: SESSION_ID, request: Request) -> dict[str, str]:
        require_browser_origin(request)
        live = local.active(session_id)
        if live is None or not live.cancel():
            raise HTTPException(409, "This session is no longer cancellable from this browser.")
        return {"status": "cancelling"}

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
