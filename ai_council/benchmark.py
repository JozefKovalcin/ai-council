from hashlib import sha256
import json
import re
from time import monotonic, time_ns
from uuid import uuid4

from .providers import Ollama, ProviderError


_REQUIRED = {"audit_log", "csv_export", "read_only"}
_ALLOWED = _REQUIRED | {"theme"}
_SCHEMA = {
    "type": "object",
    "properties": {"requirements": {"type": "array", "items": {"type": "string", "enum": sorted(_ALLOWED)}}},
    "required": ["requirements"],
    "additionalProperties": False,
}
_PROMPT = (
    "Extract only the mandatory feature identifiers into the requirements array. "
    "The tool must export a CSV (csv_export) and create an audit log (audit_log). "
    "It must use read-only access (read_only). Dark theme (theme) is optional."
)
_CONTEXTS = {4096, 8192, 16384, 32768}
_DIGEST = re.compile(r"(?:sha256:)?([a-fA-F0-9]{64})")
_QUANTIZATION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}")
_ENGINE_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)*")


def _check_requirements(text: str) -> tuple[bool, bool]:
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return False, False
    if not isinstance(value, dict) or set(value) != {"requirements"}:
        return False, False
    requirements = value["requirements"]
    if not isinstance(requirements, list) or not all(
        isinstance(item, str) and item in _ALLOWED for item in requirements
    ):
        return False, False
    return True, len(requirements) == len(_REQUIRED) and set(requirements) == _REQUIRED


def _rate(usage: dict, count: str, duration: str) -> float | None:
    if count not in usage or not usage.get(duration):
        return None
    return round(usage[count] * 1_000_000_000 / usage[duration], 2)


def _milliseconds(usage: dict, key: str) -> float | None:
    return round(usage[key] / 1_000_000, 3) if key in usage else None


def _integer(value) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _owned(model: str, record: dict) -> bool:
    return model in (record.get("name"), record.get("model"))


def _residency(model: str, records: list[dict]) -> dict:
    entry = next((record for record in records if _owned(model, record)), {})
    size = _integer(entry.get("size"))
    vram = _integer(entry.get("size_vram"))
    residency = "unknown"
    if size and vram is not None and vram <= size:
        if vram == size:
            residency = "gpu"
        elif vram == 0:
            residency = "cpu"
        else:
            residency = "split"
    return {
        "actual_context": _integer(entry.get("context_length")),
        "resident_bytes": size,
        "vram_bytes": vram,
        "residency": residency,
    }


def _fits_32k(results: dict, capacity: int | None) -> bool:
    if capacity is None:
        return False
    for context in (8192, 16384):
        result = results.get(context, {})
        if result.get("actual_context") != context or result["residency"] != "gpu":
            return False
    low = results[8192]["vram_bytes"]
    high = results[16384]["vram_bytes"]
    # shortcut: estimate the 32K allocation from two snapshots, use live free VRAM before automatic scheduling
    projected = high + 2 * max(high - low, 0)
    return projected + (1 << 30) <= capacity


def _model_provenance(record):
    digest = record.get("digest")
    match = _DIGEST.fullmatch(digest) if isinstance(digest, str) else None
    details = record.get("details")
    quantization = details.get("quantization_level") if isinstance(details, dict) else None
    return {
        "digest": match[1].lower() if match else None,
        "quantization": quantization
        if isinstance(quantization, str) and _QUANTIZATION.fullmatch(quantization) else None,
    }


def _read_provenance(client, models):
    try:
        version = client.health().version
    except ProviderError:
        version = None
    if not isinstance(version, str) or len(version) > 64 or not _ENGINE_VERSION.fullmatch(version):
        version = None
    try:
        inventory = client.models()
    except ProviderError:
        inventory = []
    return version, {
        record["name"]: _model_provenance(record) for record in inventory if record["name"] in models
    }


def _trial_provenance(model, loaded, inventory):
    aliases = (model, f"{model}:local")
    matching = []
    for record in loaded:
        identifiers = (record.get("name"), record.get("model"))
        if any(value in aliases for value in identifiers) and all(
            value is None or value in aliases for value in identifiers
        ):
            matching.append(record)
    observed = _model_provenance(matching[0] if len(matching) == 1 else {})
    installed = inventory.get(model, {})
    # Inventory quantization describes this resident model only if the digests agree.
    quantization = observed["quantization"]
    if quantization is None and observed["digest"] and observed["digest"] == installed.get("digest"):
        quantization = installed["quantization"]
    return {"model_digest": observed["digest"], "model_quantization": quantization}


def benchmark(
    models: list[str], contexts: list[int], timeout: int, *, vram_capacity_bytes: int | None = None,
) -> dict:
    if not models or not contexts or any(context not in _CONTEXTS for context in contexts):
        raise ValueError("Select local models and benchmark contexts of 4096, 8192, 16384, or 32768.")
    selected_models = dict.fromkeys(models)
    run_id = uuid4().hex
    runs = []
    provenance_checked = False
    report = {
        "fixture": "mandatory_requirements_v1", "runs": runs, "complete": False,
        "run_id": run_id, "engine_version": None, "models": {},
        "prompt_sha256": sha256(_PROMPT.encode("utf-8")).hexdigest(),
        # Match the schema serialization used inside the adapter's JSON request.
        "schema_sha256": sha256(json.dumps(_SCHEMA).encode("utf-8")).hexdigest(),
    }
    for model in selected_models:
        model_results = {}
        for context in sorted(set(contexts)):
            run = {
                "model": model, "requested_context": context, "trial_id": f"{run_id}-{len(runs) + 1:04d}",
                "model_digest": None, "model_quantization": None,
            }
            runs.append(run)
            if context == 32768 and not _fits_32k(model_results, vram_capacity_bytes):
                run.update(status="skipped", error="32K requires supplied VRAM capacity and 8K/16K GPU residency with projected headroom.")
                continue
            client = Ollama(model, timeout, context=context)
            if not provenance_checked:
                report["engine_version"], report["models"] = _read_provenance(client, selected_models)
                provenance_checked = True
            try:
                if client.running_models():
                    raise ProviderError("An Ollama model is already loaded. Wait for it to unload before benchmarking.")
            except ProviderError as error:
                run.update(status="skipped", error=str(error))
                report["error"] = str(error)
                return report

            started = monotonic()
            run["started_unix_ms"] = time_ns() // 1_000_000
            try:
                generation = client.generate(_PROMPT, format_schema=_SCHEMA)
                wall_ms = round((monotonic() - started) * 1000, 3)
                loaded = client.running_models()
                resident = _residency(model, loaded)
                schema_valid, requirements_match = _check_requirements(generation.text)
                usage = generation.usage
                run.update(
                    status="ok", wall_ms=wall_ms, load_ms=_milliseconds(usage, "load_duration"),
                    total_ms=_milliseconds(usage, "total_duration"),
                    first_token_ms=usage.get("first_token_ms"),
                    first_response_token_ms=usage.get("first_response_token_ms"),
                    prompt_tokens_per_second=_rate(usage, "prompt_eval_count", "prompt_eval_duration"),
                    generation_tokens_per_second=_rate(usage, "eval_count", "eval_duration"),
                    schema_valid=schema_valid, requirements_match=requirements_match,
                    usage=usage, **resident, **_trial_provenance(model, loaded, report["models"]),
                )
                model_results[context] = run
            except ProviderError as error:
                run.update(status="failed", error=str(error), wall_ms=round((monotonic() - started) * 1000, 3))
            finally:
                run["finished_unix_ms"] = time_ns() // 1_000_000
                try:
                    loaded = client.running_models()
                    if any(_owned(model, record) for record in loaded):
                        client.unload()
                        loaded = client.running_models()
                    if loaded:
                        raise ProviderError("Ollama still has a loaded model after cleanup.")
                except ProviderError as error:
                    report["error"] = f"Benchmark cleanup failed: {error}"
            if "error" in report:
                return report
    report["complete"] = all(run["status"] == "ok" for run in runs)
    return report
