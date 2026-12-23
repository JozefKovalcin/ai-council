"""Fixture-only near-capacity benchmark for a local Ollama 0.40.21 daemon."""

import argparse
import ctypes
from hashlib import sha256
import json
from pathlib import Path
import sys
from threading import Event, Thread
from time import time_ns

from ai_council.benchmark import _model_provenance, _residency
from ai_council.benchmark_dataset import (
    QUALITY_VERSION, load_quality_suite, render_quality_prompt, score_quality_output,
)
from ai_council.providers import Ollama
from ai_council.workload import local_workload


_MODELS = ("gemma4:12b", "gpt-oss:20b")
_CONTEXTS = (8192, 16384)
_ENGINE_VERSION = "0.40.21"
_FIXTURE = "long-context"
_LOCALE = "sk"
_GENERATION_LIMIT = 512
_HEADROOM = 64
_MIN_DEDICATED_INCREASE = 64 * 1024**2


class _MemoryStatus(ctypes.Structure):
    _fields_ = [
        ("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
        ("total_phys", ctypes.c_uint64), ("avail_phys", ctypes.c_uint64),
        ("total_page", ctypes.c_uint64), ("avail_page", ctypes.c_uint64),
        ("total_virtual", ctypes.c_uint64), ("avail_virtual", ctypes.c_uint64),
        ("avail_extended", ctypes.c_uint64),
    ]


def _sample_ram(samples, stop):
    memory_status = ctypes.windll.kernel32.GlobalMemoryStatusEx
    status = _MemoryStatus(length=ctypes.sizeof(_MemoryStatus))
    while not stop.is_set():
        if memory_status(ctypes.byref(status)):
            samples.append({
                "unix_ms": time_ns() // 1_000_000,
                "system_ram_used_bytes": status.total_phys - status.avail_phys,
            })
        stop.wait(0.25)


def _require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def _thinking_setting(client, installed):
    if "thinking" not in (installed.get("capabilities") or ()):
        return None
    controls = client._request("POST", "/api/show", {"model": f"{client.model}:local"}).get("thinking")
    values = controls.get("values", []) if isinstance(controls, dict) else []
    if False in values:
        return False
    return "low" if "low" in values else None


def _sample_windows(report, telemetry):
    """Attribute sampled windows when they identify the same sole substantial adapter increase."""
    summary = {"counter": telemetry["counter"], "status": "insufficient_samples", "adapter_instance": None}
    report["dedicated_vram"] = summary
    report["peak_vram_bytes"] = None
    trials = [trial for trial in report["trials"] if trial["kind"] in ("cold", "warm")]
    for trial in trials:
        trial.update(peak_vram_bytes=None, dedicated_vram_samples=0)

    idle = telemetry["idle"]
    if not idle:
        summary["status"] = "counter_unavailable"
        return
    if len(trials) != 2 or len({sample["unix_ms"] for sample in idle}) < 3:
        return
    if max(sample["unix_ms"] for sample in idle) >= min(trial["start_ms"] for trial in report["trials"]):
        return

    adapters = idle[0]["dedicated_bytes_by_adapter"].keys()
    if not adapters or any(sample["dedicated_bytes_by_adapter"].keys() != adapters for sample in idle):
        summary["status"] = "ambiguous_adapter"
        return
    baselines = {
        adapter: [sample["dedicated_bytes_by_adapter"][adapter] for sample in idle]
        for adapter in adapters
    }
    windows = []
    for trial in trials:
        readings = {
            sample["unix_ms"]: sample["dedicated_bytes_by_adapter"] for sample in telemetry["samples"]
            if trial["start_ms"] <= sample["unix_ms"] <= trial["finish_ms"]
        }
        trial["dedicated_vram_samples"] = len(readings)
        windows.append((trial, readings))

    measured = []
    for trial, readings in windows:
        if any(sample.keys() != adapters for sample in readings.values()):
            summary["status"] = "ambiguous_adapter"
            return
        if len(readings) < 2:
            continue
        peak = {adapter: max(sample[adapter] for sample in readings.values()) for adapter in adapters}
        significant = {
            adapter for adapter, baseline in baselines.items()
            if peak[adapter] - max(baseline) >= max(_MIN_DEDICATED_INCREASE, 2 * (max(baseline) - min(baseline)))
        }
        if len(significant) != 1:
            summary["status"] = "ambiguous_adapter"
            return
        adapter, = significant
        measured.append((trial, adapter, peak[adapter]))

    if not measured:
        return
    selected = {adapter for _, adapter, _ in measured}
    if len(selected) != 1:
        summary["status"] = "ambiguous_adapter"
        return
    adapter, = selected
    complete = len(measured) == len(trials)
    summary.update(
        status="measured" if complete else "partial", adapter_instance=adapter, idle_samples=len(idle),
        idle_min_bytes=min(baselines[adapter]), idle_max_bytes=max(baselines[adapter]),
    )
    for trial, _, peak in measured:
        trial["peak_vram_bytes"] = peak
    if complete:
        report["peak_vram_bytes"] = max(peak for _, _, peak in measured)


def _join_adapter_samples(report_path, samples_path):
    report = json.loads(report_path.read_text(encoding="utf-8"))
    telemetry = json.loads(samples_path.read_text(encoding="utf-8-sig"))
    _sample_windows(report, telemetry)
    temporary = report_path.with_suffix(".joined.tmp")
    temporary.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    temporary.replace(report_path)


def _benchmark(client, fixture, report):
    report["engine_version"] = client.health().version
    _require(report["engine_version"] == _ENGINE_VERSION, f"Benchmark requires Ollama {_ENGINE_VERSION}.")
    _require(not client.running_models(), "Wait for Ollama to be idle.")
    installed = client._installed_model()
    report.update(_model_provenance(installed))
    _require(report["digest"] is not None, "Ollama omitted the installed model digest.")
    think = _thinking_setting(client, installed)
    tagged_model = f"{client.model}:local"
    context = client.context
    report["think"] = think

    def trial(prompt, rows, kind, output_ceiling):
        # This isolated path accepts only the versioned synthetic fixture.
        payload = {
            "model": tagged_model, "prompt": prompt, "stream": False, "truncate": False, "shift": False,
            "keep_alive": 120, "options": {
                "num_ctx": context, "num_predict": output_ceiling, "temperature": 0, "seed": 42,
            },
        }
        if think is not None:
            payload["think"] = think
        _require(len(json.dumps(payload).encode("utf-8")) <= 65536, "Synthetic request exceeds 64 KiB.")
        prompt_bytes = prompt.encode("utf-8")
        samples = []
        item = {
            "kind": kind, "rows": rows, "prompt_sha256": sha256(prompt_bytes).hexdigest(),
            "prompt_bytes": len(prompt_bytes), "output_ceiling": output_ceiling,
            "system_ram_samples": samples, "start_ms": time_ns() // 1_000_000,
        }
        report["trials"].append(item)
        stop = Event()
        sampler = Thread(target=_sample_ram, args=(samples, stop))
        sampler.start()
        try:
            answer = client._request("POST", "/api/generate", payload)
        finally:
            item["finish_ms"] = time_ns() // 1_000_000
            stop.set()
            sampler.join()
        item.update({key: answer.get(key) for key in (
            "done_reason", "prompt_eval_count", "eval_count", "prompt_eval_cached_count",
            "total_duration", "load_duration",
        )})
        running = client.running_models()
        _require(len(running) == 1, "Expected exactly one resident model.")
        item.update(_residency(client.model, running))
        _require(item["actual_context"] == context, "Reported context differs from the request.")
        _require(_model_provenance(running[0])["digest"] == report["digest"],
                 "Resident model digest differs from inventory.")
        _require(answer.get("done") is True and answer.get("model") in (client.model, tagged_model),
                 "Unexpected response model or completion status.")
        count = item["prompt_eval_count"]
        _require(type(count) is int and count > 0, "Ollama omitted the measured input token count.")
        if kind != "calibration":
            _require(count == report["calibrated_input_tokens"],
                     "Calibration and generation token counts differ.")
            item["strict_pass"] = answer.get("done_reason") != "length" and score_quality_output(
                fixture, _LOCALE, answer.get("response") or "",
            ).deterministic_pass
        print(f"{kind}: {count} input tokens, {item['done_reason']}", flush=True)
        return count

    rows = 232 if context == 8192 else 473
    for _ in range(4):
        prompt = render_quality_prompt(fixture, _LOCALE, distractor_rows=rows)
        count = trial(prompt, rows, "calibration", 1)
        if (context * 4 + 4) // 5 <= count <= context - _GENERATION_LIMIT - _HEADROOM:
            report["calibrated_input_tokens"] = count
            break
        rows = max(1, min(700, round(rows * (context * 0.86) / count)))
    else:
        raise RuntimeError("The four calibration probes did not reach the occupancy band.")
    client.unload()
    _require(not client.running_models(), "Calibration model did not unload.")
    trial(prompt, rows, "cold", _GENERATION_LIMIT)
    trial(prompt, rows, "warm", _GENERATION_LIMIT)
    client.unload()
    _require(not client.running_models(), "Benchmark model did not unload.")
    report["complete"] = True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", choices=_MODELS)
    parser.add_argument("--context", choices=_CONTEXTS, type=int)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--adapter-samples", type=Path, help="Join Windows counter samples to an existing report.")
    args = parser.parse_args(argv)
    if args.adapter_samples is not None:
        if args.model is not None or args.context is not None:
            parser.error("Adapter sample joining takes only --report and --adapter-samples.")
        _join_adapter_samples(args.report, args.adapter_samples)
        return
    if args.model is None or args.context is None:
        parser.error("A benchmark requires --model and --context.")
    if sys.platform != "win32":
        parser.error("This benchmark requires Windows.")
    fixture = next(case for case in load_quality_suite() if case.id == _FIXTURE)
    report = {
        "model": args.model, "context": args.context, "locale": _LOCALE, "fixture": fixture.id,
        "fixture_version": QUALITY_VERSION, "cloud_calls": 0, "trials": [], "complete": False,
        "peak_vram_bytes": None,
    }
    client = Ollama(args.model, timeout=100, context=args.context)
    with local_workload(), args.report.open("x", encoding="utf-8") as output:
        try:
            _benchmark(client, fixture, report)
        finally:
            json.dump(report, output, indent=2)
            output.write("\n")


if __name__ == "__main__":
    main()
