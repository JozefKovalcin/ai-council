"""FastAPI routes for reproducible A–E benchmarking and blinded human evaluation."""

from __future__ import annotations

import asyncio
import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path as PathParam, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field
from starlette.requests import ClientDisconnect

from .benchmark_eval import BenchmarkStore
from .providers import Ollama, ProviderError
from .workload import WorkloadBusy


COMPARISON_ID = Annotated[str, PathParam(pattern=r"^[a-f0-9]{32}$")]


class CreateComparisonInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    fixture_id: str = Field(min_length=1, max_length=128)
    locale: Literal["en", "sk"]
    local_model: str = Field(min_length=1, max_length=192)
    cloud_provider: Literal["codex", "claude", "gemini", "kimi"] = "codex"
    context: Literal[8192, 16384] = 8192
    distractor_rows: int = Field(default=0, ge=0, le=4096)


class RecordArmInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    arm: Literal["A", "B", "C", "D", "E"]
    output_text: str = Field(min_length=1, max_length=20_000)
    model_label: str | None = Field(default=None, max_length=192)
    elapsed_ms: float | None = Field(default=None, ge=0, le=3_600_000, allow_inf_nan=False)
    local_calls: int = Field(default=0, ge=0, le=100)
    cloud_calls: int = Field(default=0, ge=0, le=100)


class HumanScoreInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    blind_label: str = Field(pattern=r"^Candidate [1-5]$")
    clarity: int = Field(ge=1, le=5)
    completeness: int = Field(ge=1, le=5)
    accuracy: int = Field(ge=1, le=5)
    notes: str = Field(default="", max_length=1000)
    preferred: bool = False


async def _read_json(request: Request, model, require_origin, *, limit: int = 8192):
    require_origin(request)
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "Send the benchmark request as JSON.")
    body = bytearray()
    try:
        async with asyncio.timeout(5):
            async for chunk in request.stream():
                if len(body) + len(chunk) > limit:
                    raise HTTPException(413, "The benchmark request is too large.")
                body.extend(chunk)
    except TimeoutError:
        raise HTTPException(408, "The benchmark request timed out.") from None
    except ClientDisconnect:
        raise HTTPException(400, "The benchmark request was interrupted.") from None
    try:
        return model.model_validate_json(body)
    except ValueError:
        raise HTTPException(422, "Supply valid benchmark request fields.") from None


def _run(operation, *args, **kwargs):
    try:
        return operation(*args, **kwargs)
    except KeyError:
        raise HTTPException(404, "Comparison not found.") from None
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    except WorkloadBusy as error:
        raise HTTPException(409, str(error)) from None
    except ProviderError as error:
        message = {
            "provider_unavailable": "Ollama is unavailable. Start it and try again.",
            "provider_timeout": "Ollama did not complete the benchmark run in time.",
            "invalid_output": "Ollama returned an unusable result.",
        }.get(error.code, "The local benchmark run failed.")
        raise HTTPException(503, message) from None
    except (OSError, sqlite3.Error):
        raise HTTPException(503, "Benchmark storage is unavailable. Check the local workspace.") from None


def create_benchmark_router(database, *, require_origin, require_local, ollama=Ollama, store=None):
    service = BenchmarkStore(database, ollama=ollama) if store is None else store
    router = APIRouter(prefix="/api/benchmarks")

    @router.get("/suite", dependencies=[Depends(require_local)])
    def suite():
        return _run(service.suite_summary)

    @router.get("/comparisons", dependencies=[Depends(require_local)])
    def list_comparisons():
        return _run(service.list_comparisons)

    @router.post("/comparisons", status_code=201)
    async def create_comparison(request: Request):
        value = await _read_json(request, CreateComparisonInput, require_origin, limit=8192)
        return await run_in_threadpool(
            _run,
            service.create_comparison,
            fixture_id=value.fixture_id,
            locale=value.locale,
            local_model=value.local_model,
            cloud_provider=value.cloud_provider,
            context=value.context,
            distractor_rows=value.distractor_rows,
        )

    @router.get("/comparisons/{comparison_id}", dependencies=[Depends(require_local)])
    def get_comparison(comparison_id: COMPARISON_ID):
        return _run(service.get_comparison, comparison_id)

    @router.post("/comparisons/{comparison_id}/run-local")
    async def run_local(comparison_id: COMPARISON_ID, request: Request):
        require_origin(request)
        return await run_in_threadpool(_run, service.run_local_arm, comparison_id)

    @router.post("/comparisons/{comparison_id}/record-arm")
    async def record_arm(comparison_id: COMPARISON_ID, request: Request):
        value = await _read_json(request, RecordArmInput, require_origin, limit=32768)
        return await run_in_threadpool(
            _run,
            service.record_arm_output,
            comparison_id,
            arm=value.arm,
            output_text=value.output_text,
            model_label=value.model_label,
            elapsed_ms=value.elapsed_ms,
            local_calls=value.local_calls,
            cloud_calls=value.cloud_calls,
        )

    @router.post("/comparisons/{comparison_id}/human-scores")
    async def save_human_score(comparison_id: COMPARISON_ID, request: Request):
        value = await _read_json(request, HumanScoreInput, require_origin, limit=8192)
        return await run_in_threadpool(
            _run,
            service.save_human_score,
            comparison_id,
            blind_label=value.blind_label,
            clarity=value.clarity,
            completeness=value.completeness,
            accuracy=value.accuracy,
            notes=value.notes,
            preferred=value.preferred,
        )

    @router.post("/comparisons/{comparison_id}/reveal")
    async def reveal(comparison_id: COMPARISON_ID, request: Request):
        require_origin(request)
        return await run_in_threadpool(_run, service.reveal, comparison_id)

    return router
