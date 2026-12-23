import asyncio
import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field
from starlette.requests import ClientDisconnect

from .model_management import ModelActionError, ModelManager, ModelSettings
from .providers import Ollama, ProviderError
from .workload import WorkloadBusy


class ModelInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    model: str = Field(min_length=1, max_length=192)


class SettingsInput(ModelInput):
    context: Literal[8192, 16384]
    temperature: float = Field(ge=0, le=2, allow_inf_nan=False)
    top_p: float = Field(ge=0, le=1, allow_inf_nan=False)
    seed: int | None = Field(default=None, ge=0, lt=2**31)
    keep_alive: int = Field(ge=0, le=3600)


class ChangeInput(ModelInput):
    action: Literal["pull", "remove", "unload"]


class ConfirmInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    token: str = Field(pattern=r"^[a-f0-9]{32}$")


async def _form(request, model, require_origin):
    require_origin(request)
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "Send the model request as JSON.")
    body = bytearray()
    try:
        async with asyncio.timeout(5):
            async for chunk in request.stream():
                if len(body) + len(chunk) > 4096:
                    raise HTTPException(413, "The model request is too large.")
                body.extend(chunk)
    except TimeoutError:
        raise HTTPException(408, "The model request timed out.") from None
    except ClientDisconnect:
        raise HTTPException(400, "The model request was interrupted.") from None
    try:
        return model.model_validate_json(body)
    except ValueError:
        raise HTTPException(422, "Supply valid model request fields.") from None


def _operate(operation, *args):
    try:
        return operation(*args)
    except ModelActionError as error:
        raise HTTPException(error.status_code, str(error)) from None
    except WorkloadBusy as error:
        raise HTTPException(409, str(error)) from None
    except ProviderError as error:
        message = {
            "provider_unavailable": "Ollama is unavailable. Start it and refresh.",
            "provider_timeout": "Ollama did not complete the request in time.",
            "invalid_output": "Ollama returned an unusable result.",
        }.get(error.code, "The Ollama request failed. Refresh the model inventory and try again.")
        raise HTTPException(503, message) from None
    except (OSError, sqlite3.Error, TypeError, ValueError):
        raise HTTPException(503, "Model management is unavailable. Check the local workspace.") from None


def create_model_router(database, *, require_origin, require_local, ollama=Ollama, manager=None):
    service = ModelManager(database, ollama=ollama) if manager is None else manager
    router = APIRouter(prefix="/api/model-manager")

    @router.get("", dependencies=[Depends(require_local)])
    def inventory():
        return _operate(service.inventory)

    @router.get("/details", dependencies=[Depends(require_local)])
    def details(model: Annotated[str, Query(min_length=1, max_length=192)]):
        return _operate(service.details, model)

    @router.get("/capacity", dependencies=[Depends(require_local)])
    def capacity(
        model: Annotated[str, Query(min_length=1, max_length=192)],
        context: Annotated[int, Query(ge=1, le=32768)] = 8192,
    ):
        if context not in (8192, 16384):
            raise HTTPException(422, "Select an 8,192 or 16,384 token context.")
        return _operate(service.capacity, model, context)

    @router.put("/settings")
    async def settings(request: Request):
        values = await _form(request, SettingsInput, require_origin)
        settings_value = ModelSettings(**values.model_dump(exclude={"model"}))
        return await run_in_threadpool(_operate, service.save_settings, values.model, settings_value)

    @router.post("/smoke")
    async def smoke(request: Request):
        values = await _form(request, ModelInput, require_origin)
        return await run_in_threadpool(_operate, service.smoke, values.model)

    @router.post("/prepare-change")
    async def prepare(request: Request):
        values = await _form(request, ChangeInput, require_origin)
        return await run_in_threadpool(_operate, service.prepare_change, values.action, values.model)

    @router.post("/confirm-change")
    async def confirm(request: Request):
        values = await _form(request, ConfirmInput, require_origin)
        return await run_in_threadpool(_operate, service.confirm_change, values.token)

    return router
