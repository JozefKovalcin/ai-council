"""Local browser endpoints for the revisioned agent catalog."""

import json
import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

from .agents import CATALOG_LIMIT, default_agents
from .sessions import open_history, open_store


def create_agent_router(database, *, require_local, read_json):
    router = APIRouter(prefix="/api/agents", dependencies=[Depends(require_local)])

    @router.get("")
    def get_catalog(revision: int | None = None):
        if revision is not None and not 1 <= revision <= 2**63 - 1:
            raise HTTPException(422, "Select a positive agent catalog revision.")
        try:
            with open_history(database) as store:
                if store is not None:
                    return store.agents.get(revision)
                if revision in (None, 1):
                    return {"revision": 1, "agents": default_agents()}
                raise ValueError("Agent catalog revision not found.")
        except ValueError:
            raise HTTPException(404, "Agent catalog revision is unavailable.") from None
        except (OSError, sqlite3.Error):
            raise HTTPException(503, "The agent catalog is unavailable.") from None

    def replace_catalog(revision, agents):
        with open_store(database) as store:
            return {"revision": store.agents.replace(revision, agents), "agents": agents}

    @router.post("")
    async def save_catalog(request: Request):
        raw = await read_json(request, limit=CATALOG_LIMIT + 10_000)
        try:
            body = json.loads(raw)
            if not isinstance(body, dict) or set(body) != {"revision", "agents"} or (
                type(body["revision"]) is not int or not 1 <= body["revision"] <= 2**63 - 1
            ):
                raise ValueError
        except (ValueError, RecursionError):
            raise HTTPException(422, "Supply an agent list and the current catalog revision.") from None
        try:
            return await run_in_threadpool(replace_catalog, body["revision"], body["agents"])
        except ValueError as error:
            status = 409 if "revision changed" in str(error) else 422
            raise HTTPException(status, str(error)) from None
        except (OSError, sqlite3.Error):
            raise HTTPException(503, "The agent catalog could not be saved.") from None

    return router
