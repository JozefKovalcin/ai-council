"""Hardware-aware capacity assessment and opt-in smaller-model fallback."""

from __future__ import annotations

from .providers import ProviderError


_GIB = 2 ** 30
_VRAM_HEADROOM_TIGHT = int(1.5 * _GIB)
_RAM_HEADROOM_TIGHT = int(2.0 * _GIB)
_AVAILABLE_RAM_SLACK = int(1.0 * _GIB)
_GPU_USABLE_RATIO = 0.96

# Observed RX 9070 XT (16 GiB VRAM, 32 GiB RAM) measurements from docs/BENCHMARKS.md.
# Values represent measured peak dedicated VRAM and system-wide RAM (NOT isolated model weights).
MEASURED_PROFILES: dict[tuple[str, int], dict] = {
    ("qwen3.5:9b", 8192): {
        "peak_vram_bytes": int(8.33 * _GIB),
        "peak_ram_bytes": int(18.68 * _GIB),
        "placement": "gpu",
    },
    ("qwen3.5:9b", 16384): {
        "peak_vram_bytes": int(8.51 * _GIB),
        "peak_ram_bytes": int(18.68 * _GIB),
        "placement": "gpu",
    },
    ("mimo-v2.6:9b", 8192): {
        "peak_vram_bytes": int(8.36 * _GIB),
        "peak_ram_bytes": int(19.33 * _GIB),
        "placement": "gpu",
    },
    ("mimo-v2.6:9b", 16384): {
        "peak_vram_bytes": int(7.36 * _GIB),
        "peak_ram_bytes": int(18.39 * _GIB),
        "placement": "gpu",
    },
    ("gemma4:12b", 8192): {
        "peak_vram_bytes": int(10.95 * _GIB),
        "peak_ram_bytes": int(21.26 * _GIB),
        "placement": "gpu",
    },
    ("gemma4:12b", 16384): {
        "peak_vram_bytes": int(11.18 * _GIB),
        "peak_ram_bytes": int(22.37 * _GIB),
        "placement": "gpu",
    },
    ("gpt-oss:20b", 8192): {
        "peak_vram_bytes": int(15.59 * _GIB),
        "peak_ram_bytes": int(26.31 * _GIB),
        "placement": "gpu",
    },
    ("gpt-oss:20b", 16384): {
        "peak_vram_bytes": int(14.51 * _GIB),
        "peak_ram_bytes": int(26.54 * _GIB),
        "placement": "gpu",
    },
    ("qwen3.8:27b", 8192): {
        "peak_vram_bytes": int(15.44 * _GIB),
        "peak_ram_bytes": int(29.97 * _GIB),
        "placement": "gpu_cpu_offload",
    },
    ("qwen3.8:27b", 16384): {
        "peak_vram_bytes": int(15.26 * _GIB),
        "peak_ram_bytes": int(30.11 * _GIB),
        "placement": "gpu_cpu_offload",
    },
}

_MEASURED_UNCERTAINTY = (
    "Reference peaks were recorded on an AMD Radeon RX 9070 XT (16 GiB VRAM, 32 GiB RAM) with Ollama 0.40.21; "
    "other GPUs, drivers, desktop load, and quantizations may differ."
)
_ESTIMATED_UNCERTAINTY = (
    "Memory requirements are estimated from installed disk size and context budget; "
    "estimates are not guarantees of fit."
)
_UNKNOWN_UNCERTAINTY = (
    "Memory capacity or model size could not be measured; runtime out-of-memory or CPU offload remains possible."
)


def _positive_int(value) -> int | None:
    return value if type(value) is int and value > 0 else None


def _host_memory(hardware: dict | None) -> tuple[int | None, int | None, int | None]:
    if not isinstance(hardware, dict):
        return None, None, None
    adapters = hardware.get("display_adapters")
    vram_values = [
        value for adapter in (adapters if isinstance(adapters, list) else ())
        if isinstance(adapter, dict) and (value := _positive_int(adapter.get("dedicated_vram_bytes"))) is not None
    ]
    host_vram = max(vram_values) if vram_values else None
    host_ram = _positive_int(hardware.get("ram_bytes"))
    available_ram = _positive_int(hardware.get("available_ram_bytes"))
    return host_vram, host_ram, available_ram


def _find_installed(model: str, installed_models: list[dict]) -> dict | None:
    for entry in installed_models:
        if isinstance(entry, dict) and entry.get("name") == model:
            return entry
    return None


def _model_disk_bytes(entry: dict | None) -> int | None:
    if not isinstance(entry, dict):
        return None
    return _positive_int(entry.get("disk_bytes")) or _positive_int(entry.get("size"))


def _kv_estimate_bytes(context: int) -> int:
    # Conservative KV-cache allowance for 8K/16K/32K tiers when no measured profile exists.
    return max(int(0.5 * _GIB), int((context / 8192) * 0.75 * _GIB))


def _evaluate_single(
    model: str,
    context: int,
    *,
    installed_models: list[dict],
    hardware: dict | None,
) -> dict:
    host_vram, host_ram, available_ram = _host_memory(hardware)
    entry = _find_installed(model, installed_models)
    disk_bytes = _model_disk_bytes(entry)
    measured = MEASURED_PROFILES.get((model, context))

    warnings: list[str] = []
    if measured is not None:
        required_vram = measured["peak_vram_bytes"]
        required_ram = measured["peak_ram_bytes"]
        measured_placement = measured["placement"]
        basis = "measured_rx9070xt_baseline"
        uncertainty = _MEASURED_UNCERTAINTY
    elif disk_bytes is not None:
        kv = _kv_estimate_bytes(context)
        required_vram = int(disk_bytes * 1.15) + kv
        required_ram = int(disk_bytes * 1.5) + int(4 * _GIB)
        measured_placement = None
        basis = "estimated_from_disk_size"
        uncertainty = _ESTIMATED_UNCERTAINTY
    else:
        return {
            "model": model,
            "context": context,
            "status": "unknown",
            "measurement_basis": "unknown",
            "required_vram_bytes": None,
            "required_ram_bytes": None,
            "host_vram_bytes": host_vram,
            "host_ram_bytes": host_ram,
            "available_ram_bytes": available_ram,
            "warnings": ["Model footprint is unknown for this tag and context."],
            "uncertainty_note": _UNKNOWN_UNCERTAINTY,
        }

    if host_vram is None and host_ram is None:
        warnings.append("Host VRAM and RAM capacities are unavailable.")
        return {
            "model": model,
            "context": context,
            "status": "unknown",
            "measurement_basis": basis,
            "required_vram_bytes": required_vram,
            "required_ram_bytes": required_ram,
            "host_vram_bytes": host_vram,
            "host_ram_bytes": host_ram,
            "available_ram_bytes": available_ram,
            "warnings": warnings,
            "uncertainty_note": _UNKNOWN_UNCERTAINTY,
        }

    needs_offload = False
    if host_vram is not None and (
        required_vram > int(host_vram * _GPU_USABLE_RATIO)
        or (measured_placement == "gpu_cpu_offload" and host_vram <= int(16.5 * _GIB))
    ):
        needs_offload = True

    exceeds_ram = host_ram is not None and required_ram > host_ram
    if exceeds_ram:
        status = "exceeds_capacity"
        warnings.append("Projected working set exceeds available system RAM for this model and context.")
    elif needs_offload:
        status = "gpu_cpu_offload"
        warnings.append("Model exceeds dedicated VRAM capacity and is expected to offload layers to CPU/RAM.")
    else:
        vram_headroom = (host_vram - required_vram) if host_vram is not None else None
        ram_headroom = (host_ram - required_ram) if host_ram is not None else None
        if (
            (vram_headroom is not None and vram_headroom < _VRAM_HEADROOM_TIGHT)
            or (ram_headroom is not None and ram_headroom < _RAM_HEADROOM_TIGHT)
        ):
            status = "tight"
            warnings.append("Limited memory headroom; close heavy GPU applications before running.")
        else:
            status = "fits"

    if host_vram is None:
        warnings.append("Dedicated GPU VRAM capacity could not be detected.")
    if host_ram is None:
        warnings.append("System RAM capacity could not be detected.")

    return {
        "model": model,
        "context": context,
        "status": status,
        "measurement_basis": basis,
        "required_vram_bytes": required_vram,
        "required_ram_bytes": required_ram,
        "host_vram_bytes": host_vram,
        "host_ram_bytes": host_ram,
        "available_ram_bytes": available_ram,
        "warnings": warnings,
        "uncertainty_note": uncertainty,
    }


def assess_capacity(
    model: str,
    context: int,
    *,
    installed_models: list[dict],
    hardware: dict | None,
) -> dict:
    """Assess whether `model` fits at `context` and list smaller fallback candidates."""
    primary = _evaluate_single(model, context, installed_models=installed_models, hardware=hardware)
    target_entry = _find_installed(model, installed_models)
    target_disk = _model_disk_bytes(target_entry)
    candidates: list[tuple[str, int, str]] = []
    if target_disk is not None:
        for entry in installed_models:
            if not isinstance(entry, dict):
                continue
            name = entry.get("name")
            size = _model_disk_bytes(entry)
            if not isinstance(name, str) or name == model or size is None or size >= target_disk:
                continue
            check = _evaluate_single(name, context, installed_models=installed_models, hardware=hardware)
            if check["status"] in ("fits", "tight"):
                candidates.append((check["status"], size, name))
    # Prefer comfortable GPU fits over tight headroom when selecting a smaller fallback.
    candidates.sort(key=lambda item: (item[0] != "fits", -item[1], item[2]))
    primary["fallback_candidates"] = [name for _, _, name in candidates]
    return primary


def select_smaller_fallback(
    model: str,
    context: int,
    *,
    installed_models: list[dict],
    hardware: dict | None,
    excluded=(),
) -> str | None:
    """Pick the largest smaller installed model that fits at the exact same `context`."""
    excluded_set = set(excluded)
    assessment = assess_capacity(model, context, installed_models=installed_models, hardware=hardware)
    for candidate in assessment["fallback_candidates"]:
        if candidate not in excluded_set:
            return candidate
    return None


def is_oom_error(error: BaseException) -> bool:
    return isinstance(error, ProviderError) and error.code == "resource_exhausted"
