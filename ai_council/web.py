from contextlib import contextmanager
from pathlib import Path
import sqlite3
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Path as PathParam
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .providers import ProviderError
from .sessions import DATABASE, PROJECT_ROOT, open_history


WEB_BUILD = PROJECT_ROOT / "web" / "dist"
SESSION_ID = Annotated[str, PathParam(pattern=r"^[a-f0-9]{32}$")]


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


@contextmanager
def read_history(database: Path):
    try:
        with open_history(database) as store:
            yield store
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, ProviderError):
        raise HTTPException(503, "Session data is unavailable. Check the workspace with the CLI.") from None


def create_app(database: Path = DATABASE, *, web_build: Path = WEB_BUILD) -> FastAPI:
    app = FastAPI(title="AI Council", docs_url=None, redoc_url=None, openapi_url=None)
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

    uvicorn.run(create_app(), host="127.0.0.1", port=8765, access_log=False)


if __name__ == "__main__":
    main()
