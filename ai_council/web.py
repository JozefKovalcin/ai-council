import asyncio
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
import sqlite3
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Path as PathParam, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import ClientDisconnect

from .local_runs import LocalRuns, UnknownLocalModel
from .providers import Ollama, ProviderError
from .sessions import DATABASE, PROJECT_ROOT, open_history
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


class SessionDetail(SessionSummary):
    final: str | None
    steps: list[Checkpoint]
    stale_stages: list[str]
    final_verification: FinalCoverage | None = None


class LocalRunInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    task: str
    model: str = Field(min_length=1, max_length=256)
    context: Literal[8192, 16384] = 8192


async def local_run_input(request: Request) -> LocalRunInput:
    if request.headers.getlist("origin") != [f"http://{request.headers.get('host')}"]:
        raise HTTPException(403, "Start sessions from the local AI Council page.")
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
        value = LocalRunInput.model_validate_json(body)
        validate_task(value.task)
        return value
    except ValueError:
        raise HTTPException(422, "Supply a model, a supported context, and a task of 1–3,000 UTF-8 bytes.") from None


@contextmanager
def read_history(database: Path):
    try:
        with open_history(database) as store:
            yield store
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, ProviderError):
        raise HTTPException(503, "Session data is unavailable. Check the workspace with the CLI.") from None


def create_app(database: Path = DATABASE, *, web_build: Path = WEB_BUILD, ollama=Ollama) -> FastAPI:
    local = LocalRuns(database, ollama)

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
        value = await local_run_input(request)
        try:
            session_id = await asyncio.wrap_future(local.start(value.task, value.model, value.context))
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
            return SessionDetail.model_validate(session)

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

    uvicorn.run(create_app(), host="127.0.0.1", port=8765, access_log=False, proxy_headers=False)


if __name__ == "__main__":
    main()
