"""Local browser routes for reviewing and freezing project context."""

import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field

from .project_context import MAX_CONTEXT_BYTES, MAX_SELECTIONS, ProjectFiles
from .sessions import PROJECT_ROOT, open_history, open_store


PROJECT_BODY_LIMIT = 40_000
RelativePath = Annotated[str, Field(min_length=1, max_length=400)]
IgnorePattern = Annotated[str, Field(min_length=1, max_length=200)]


class ContextInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class PathSelection(ContextInput):
    kind: Literal["file", "directory", "diff"]
    path: RelativePath


class PromptSelection(ContextInput):
    kind: Literal["prompt"]
    text: str = Field(min_length=1, max_length=MAX_CONTEXT_BYTES)


class PatternInput(ContextInput):
    patterns: list[IgnorePattern] = Field(default_factory=list, max_length=16)


class TreeInput(PatternInput):
    path: RelativePath = "."


class PreviewInput(PatternInput):
    selections: list[PathSelection | PromptSelection] = Field(min_length=1, max_length=MAX_SELECTIONS)
    budget: int = Field(default=MAX_CONTEXT_BYTES, ge=1, le=MAX_CONTEXT_BYTES)


class SaveInput(PreviewInput):
    expected_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    scope: Literal["local_only", "cloud_allowed"]


def create_project_router(database, *, require_local, read_json):
    router = APIRouter(prefix="/api/project-context")

    async def parse(request, model):
        body = await read_json(request, limit=PROJECT_BODY_LIMIT)
        try:
            return model.model_validate_json(body)
        except ValueError:
            raise HTTPException(422, "Provide valid context selections, paths, and budget.") from None

    def tree(value):
        try:
            return ProjectFiles(PROJECT_ROOT).tree(value.path, patterns=value.patterns)
        except (OSError, UnicodeError):
            raise HTTPException(422, "The selected project directory could not be read.") from None
        except ValueError as error:
            raise HTTPException(422, str(error)) from None

    def preview(value):
        try:
            selections = [selection.model_dump() for selection in value.selections]
            return ProjectFiles(PROJECT_ROOT).preview(selections, patterns=value.patterns, budget=value.budget)
        except (OSError, UnicodeError):
            raise HTTPException(422, "The selected project context could not be read as UTF-8.") from None
        except ValueError as error:
            raise HTTPException(422, str(error)) from None

    def save(value):
        content = preview(value)
        if content["sha256"] != value.expected_sha256:
            raise HTTPException(409, "Context changed since preview. Open a new preview before saving.")
        try:
            with open_store(database) as store:
                saved = store.save_context(content, expected_sha256=value.expected_sha256, scope=value.scope)
            return {key: saved[key] for key in ("id", "sha256", "bytes", "scope", "created_at")}
        except (OSError, sqlite3.Error, ValueError, KeyError):
            raise HTTPException(503, "The context snapshot could not be saved.") from None

    @router.post("/tree")
    async def project_tree(request: Request):
        return await run_in_threadpool(tree, await parse(request, TreeInput))

    @router.post("/preview")
    async def project_preview(request: Request):
        return await run_in_threadpool(preview, await parse(request, PreviewInput))

    @router.post("/snapshots", status_code=201)
    async def save_project_context(request: Request):
        return await run_in_threadpool(save, await parse(request, SaveInput))

    @router.get("/snapshots", dependencies=[Depends(require_local)])
    def saved_project_context():
        try:
            with open_history(database) as store:
                records = store.list_context() if store is not None else []
            return [{key: item[key] for key in ("id", "sha256", "bytes", "scope", "created_at")} for item in records]
        except (OSError, sqlite3.Error, ValueError, KeyError):
            raise HTTPException(503, "Saved context snapshots are unavailable.") from None

    return router
