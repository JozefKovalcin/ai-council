"""Sequential measurements for AI Council's synthetic quality fixtures."""

from dataclasses import asdict
from time import monotonic, time_ns
from uuid import uuid4

from .benchmark import _milliseconds, _owned, _rate, _residency
from .benchmark_dataset import (
    LOCALES,
    QUALITY_VERSION,
    load_quality_suite,
    quality_prompt_sha256,
    render_quality_prompt,
    score_quality_output,
)
from .providers import Ollama, ProviderError
from .workload import local_workload


_CONTEXTS = (4096, 8192, 16384)
_GENERATION_OPTIONS = {"temperature": 0.0, "seed": 42}
_KEEP_ALIVE_SECONDS = 120


def _selected(values, choices, label):
    if values is None:
        return tuple(choices)
    if not values or any(value not in choices for value in values):
        raise ValueError(f"Select supported {label}: {', '.join(choices)}.")
    return tuple(dict.fromkeys(values))


def _run_generation(client, trial, fixture, prompt):
    started = monotonic()
    trial["started_unix_ms"] = time_ns() // 1_000_000
    try:
        # Stream visible output for timing without constraining the JSON decoder.
        generated = client.generate(
            prompt, on_text=lambda _text: None, options=_GENERATION_OPTIONS, keep_alive=_KEEP_ALIVE_SECONDS,
        )
    except ProviderError as error:
        trial.update(status="failed", reason="generation_failed", provider_error_code=error.code)
        return
    finally:
        trial["wall_ms"] = round((monotonic() - started) * 1000, 3)
        trial["finished_unix_ms"] = time_ns() // 1_000_000

    usage = generated.usage
    score = score_quality_output(fixture, trial["locale"], generated.text)
    trial.update(
        status="ok", answer=generated.text, human_review="pending",
        score={**asdict(score), "deterministic_pass": score.deterministic_pass},
        input_tokens=usage.get("prompt_eval_count"), output_tokens=usage.get("eval_count"),
        cached_input_tokens=usage.get("prompt_eval_cached_count"),
        first_token_ms=usage.get("first_token_ms"),
        first_response_token_ms=usage.get("first_response_token_ms"),
        load_ms=_milliseconds(usage, "load_duration"),
        total_ms=_milliseconds(usage, "total_duration"),
        prompt_tokens_per_second=_rate(usage, "prompt_eval_count", "prompt_eval_duration"),
        generation_tokens_per_second=_rate(usage, "eval_count", "eval_duration"),
    )


def _sample_placement(client, trial):
    try:
        running = client.running_models()
    except ProviderError as error:
        trial.update(_residency(trial["model"], []), placement_error_code=error.code)
        return None
    trial.update(_residency(trial["model"], running))
    if any(not _owned(trial["model"], record) for record in running):
        trial["competing_model_observed"] = True
    return running


def _cleanup(client, model):
    running = client.running_models()
    if any(_owned(model, record) for record in running):
        client.unload()
        running = client.running_models()
    if running:
        raise ProviderError("Ollama still has a loaded model after cleanup.", code="model_still_loaded")


def _run_pair(client, fixture, prompt, cold, warm):
    cold["adapter_prompt_byte_limit"] = client.max_prompt_bytes
    if warm is not None:
        warm["adapter_prompt_byte_limit"] = client.max_prompt_bytes
    if cold["prompt_bytes"] > client.max_prompt_bytes:
        cold.update(status="skipped", reason="prompt_exceeds_adapter_byte_limit")
        return None
    try:
        if client.running_models():
            return "ollama_model_already_loaded"
    except ProviderError as error:
        cold["provider_error_code"] = error.code
        return "ollama_idle_check_failed"

    abort_reason = None
    try:
        _run_generation(client, cold, fixture, prompt)
        if cold["status"] == "ok":
            running = _sample_placement(client, cold)
            if cold.get("competing_model_observed"):
                abort_reason = "competing_model_observed"
            if (
                warm is not None
                and running and len(running) == 1
                and _owned(cold["model"], running[0])
                and cold["actual_context"] == cold["requested_context"]
            ):
                # The same model and context were observed resident between requests.
                _run_generation(client, warm, fixture, prompt)
                if warm["status"] == "ok":
                    _sample_placement(client, warm)
                    if warm.get("competing_model_observed"):
                        abort_reason = "competing_model_observed"
    finally:
        try:
            _cleanup(client, cold["model"])
        except ProviderError as error:
            cold["cleanup_error_code"] = error.code
            abort_reason = "ollama_cleanup_failed"
    return abort_reason


def quality_benchmark(
    models: list[str], context: int, timeout: int, *,
    fixture_ids: list[str] | None = None, locales: list[str] | None = None,
    distractor_rows: int = 0, warm: bool = False,
) -> dict:
    """Run each selected synthetic case with an idle model and optional warm repeat."""
    if not models or any(not isinstance(model, str) or not model.strip() for model in models):
        raise ValueError("Select one or more installed Ollama models.")
    if type(context) is not int or context not in _CONTEXTS:
        raise ValueError("Select a quality benchmark context of 4096, 8192, or 16384.")
    if type(timeout) is not int or not 1 <= timeout <= 900:
        raise ValueError("Select a quality benchmark timeout from 1 to 900 seconds.")
    if type(warm) is not bool:
        raise ValueError("Select whether to run a warm repeat.")
    fixtures = {fixture.id: fixture for fixture in load_quality_suite()}
    selected_ids = _selected(fixture_ids, fixtures, "quality fixtures")
    selected_locales = _selected(locales, LOCALES, "fixture locales")
    if type(distractor_rows) is not int or (distractor_rows and "long-context" not in selected_ids):
        raise ValueError("Select the long-context fixture to set its archive row count.")
    prompts = {}
    for identifier in selected_ids:
        for locale in selected_locales:
            rows = distractor_rows if identifier == "long-context" else 0
            prompts[identifier, locale] = (
                render_quality_prompt(fixtures[identifier], locale, distractor_rows=rows), rows,
            )

    run_id = uuid4().hex
    runs = []
    pairs = []
    for model in dict.fromkeys(models):
        for (identifier, locale), (prompt, rows) in prompts.items():
            pair = []
            for state in (("cold", "warm") if warm else ("cold",)):
                pair.append({
                    "trial_id": f"{run_id}-{len(runs) + 1:04d}", "status": "pending", "state": state,
                    "model": model, "fixture_id": identifier, "locale": locale,
                    "requested_context": context, "distractor_rows": rows,
                    "prompt_bytes": len(prompt.encode("utf-8")), "prompt_sha256": quality_prompt_sha256(prompt),
                })
                runs.append(pair[-1])
            pairs.append((fixtures[identifier], prompt, pair[0], pair[1] if warm else None))
    report = {
        "run_id": run_id, "fixture_version": QUALITY_VERSION, "provider": "ollama",
        "engine_version": None, "models": {}, "cloud_attempts": 0, "complete": False,
        "generation_options": dict(_GENERATION_OPTIONS), "keep_alive_seconds": _KEEP_ALIVE_SECONDS,
        "timeout_seconds": timeout,
        "driver": None, "peak_dedicated_vram_bytes": None, "peak_system_ram_bytes": None,
        "peak_gpu_utilization_percent": None, "runs": runs,
    }

    with local_workload():
        try:
            inventory_client = Ollama(timeout=timeout)
            report["engine_version"] = inventory_client.health().version
            available = {record["name"]: record for record in inventory_client.models()}
        except ProviderError as error:
            report.update(abort_reason="ollama_preflight_failed", provider_error_code=error.code)
        else:
            for model in dict.fromkeys(models):
                record = available.get(model, {})
                details = record.get("details")
                report["models"][model] = {
                    "digest": record.get("digest"),
                    "quantization": details.get("quantization_level") if isinstance(details, dict) else None,
                }
            for fixture, prompt, cold, repeat in pairs:
                model = cold["model"]
                if model not in available:
                    cold.update(status="skipped", reason="model_not_available_locally")
                    continue
                client = Ollama(model, timeout, context=context)
                abort_reason = _run_pair(client, fixture, prompt, cold, repeat)
                if abort_reason:
                    report["abort_reason"] = abort_reason
                    break

    if "abort_reason" in report:
        for trial in runs:
            if trial["status"] == "pending":
                trial.update(status="skipped", reason=report["abort_reason"])
    else:
        for _, _, cold, repeat in pairs:
            if repeat is not None and repeat["status"] == "pending":
                reason = "cold_trial_failed" if cold["status"] == "failed" else cold.get(
                    "reason", "warm_residency_not_confirmed",
                )
                repeat.update(status="skipped", reason=reason)
    report["complete"] = "abort_reason" not in report and all(trial["status"] == "ok" for trial in runs)
    return report
