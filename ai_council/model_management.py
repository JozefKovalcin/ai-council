from contextlib import closing
from dataclasses import asdict, dataclass
import http.client
import json
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import socket
import sqlite3
from threading import Lock, Timer
from time import monotonic
import unicodedata

from .capacity import assess_capacity
from .providers import (
    CLOUD_PROVIDERS, CLOUD_PROVIDER_SPECS, Codex, Ollama, ProviderError,
    check_cloud_provider_health, find_codex,
)
from .workload import WorkloadBusy, local_workload


LOCAL_TAG = re.compile(r"(?:[a-zA-Z0-9][a-zA-Z0-9_-]{0,62}/)?[a-zA-Z0-9][a-zA-Z0-9._-]{0,62}:[a-zA-Z0-9][a-zA-Z0-9._-]{0,62}")
MODEL_DIGEST = re.compile(r"(?:sha256:)?([a-fA-F0-9]{64})")
# Headroom checks use rounded catalogue bytes for the five primary tags verified in the hardware work.
DOWNLOAD_BYTES = {
    "gemma4:12b": 8_100_000_000,
    "gpt-oss:20b": 14_000_000_000,
    "mimo-v2.6:9b": 6_600_000_000,
    "qwen3.5:9b": 6_600_000_000,
    "qwen3.8:27b": 18_000_000_000,
}
CHANGE_APPROVAL_SECONDS = 120
MAX_PENDING_CHANGES = 24
SMOKE_PROMPT = "Reply with exactly OK."


class ModelActionError(ValueError):
    def __init__(self, message, status_code=409):
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class ModelSettings:
    context: int = 8192
    temperature: float = 0
    top_p: float = 1
    seed: int | None = None
    keep_alive: int = 0

    def __post_init__(self):
        if (
            type(self.context) is not int or self.context not in (8192, 16384)
            or type(self.temperature) not in (float, int) or not 0 <= self.temperature <= 2
            or type(self.top_p) not in (float, int) or not 0 <= self.top_p <= 1
            or (self.seed is not None and (type(self.seed) is not int or not 0 <= self.seed < 2**31))
            or type(self.keep_alive) is not int or not 0 <= self.keep_alive <= 3600
        ):
            raise ValueError("Invalid model settings.")


@dataclass(frozen=True)
class ModelChange:
    action: str
    model: str
    deadline: float
    digest: str | None = None
    download_bytes: int | None = None
    residency: tuple[int, str] | None = None


def _local_tag(value):
    return (
        isinstance(value, str) and LOCAL_TAG.fullmatch(value) is not None
        and "cloud" not in re.split(r"[^a-z0-9]+", value.casefold())
    )


def _local_entry(item):
    return (
        isinstance(item, dict) and _local_tag(item.get("name"))
        and not item.get("remote_host") and not item.get("remote_model")
    )


def _count(value):
    return value if type(value) is int and 0 <= value <= 2**53 - 1 else None


def _label(value, limit=120):
    if not isinstance(value, str):
        return None
    return "".join(char for char in value[:limit] if unicodedata.category(char)[0] != "C").strip() or None


def _digest(value):
    match = MODEL_DIGEST.fullmatch(value) if isinstance(value, str) else None
    return match[1].lower() if match is not None else None


def _version(value):
    valid = (
        isinstance(value, str) and len(value) <= 64
        and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)?", value)
    )
    return value if valid else None


def _public_model(row, resident):
    details = row.get("details")
    if not isinstance(details, dict):
        details = {}
    return {
        "name": row["name"], "disk_bytes": _count(row.get("size")),
        "digest": _digest(row.get("digest")),
        "family": _label(details.get("family")),
        "parameters": _label(details.get("parameter_size")),
        "quantization": _label(details.get("quantization_level")),
        "resident_vram_bytes": _count(resident.get("size_vram")),
        "resident_context": _count(resident.get("context_length")),
    }


def _windows_hardware():
    import winreg

    def read(key, name):
        try:
            return winreg.QueryValueEx(key, name)[0]
        except OSError:
            return None

    cpu = platform.processor()
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
            cpu = read(key, "ProcessorNameString") or cpu
    except OSError:
        pass

    adapters = []
    display_class = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, display_class) as key:
            for index in range(min(winreg.QueryInfoKey(key)[0], 32)):
                entry = winreg.EnumKey(key, index)
                if not entry.isdecimal():
                    continue
                with winreg.OpenKey(key, entry) as device:
                    name = _label(read(device, "DriverDesc"))
                    if name:
                        adapters.append({
                            "name": name, "driver": _label(read(device, "DriverVersion")),
                            "dedicated_vram_bytes": _count(read(device, "HardwareInformation.qwMemorySize")),
                        })
    except OSError:
        pass

    import ctypes

    class MemoryStatus(ctypes.Structure):
        _fields_ = [
            ("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
            ("total_physical", ctypes.c_uint64), ("available_physical", ctypes.c_uint64),
            ("total_page_file", ctypes.c_uint64), ("available_page_file", ctypes.c_uint64),
            ("total_virtual", ctypes.c_uint64), ("available_virtual", ctypes.c_uint64),
            ("available_extended_virtual", ctypes.c_uint64),
        ]

    memory_status = MemoryStatus()
    memory_status.length = ctypes.sizeof(memory_status)
    available = ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(memory_status))
    total_ram = _count(memory_status.total_physical) if available else None
    available_ram = _count(memory_status.available_physical) if available else None
    return cpu, total_ram, available_ram, adapters


def hardware_inventory():
    if os.name == "nt":
        cpu, ram_bytes, available_ram_bytes, adapters = _windows_hardware()
    else:
        cpu, ram_bytes, available_ram_bytes, adapters = platform.processor(), None, None, []
        try:
            page_size = os.sysconf("SC_PAGE_SIZE")
            ram_bytes = _count(os.sysconf("SC_PHYS_PAGES") * page_size)
            available_ram_bytes = _count(os.sysconf("SC_AVPHYS_PAGES") * page_size)
        except (OSError, ValueError):
            pass
    return {
        "system": _label(platform.system()), "architecture": _label(platform.machine()),
        "cpu": _label(cpu), "logical_processors": os.cpu_count(),
        "ram_bytes": ram_bytes, "available_ram_bytes": available_ram_bytes, "display_adapters": adapters,
    }


def _model_disk_free():
    model_dir = Path(os.environ.get("OLLAMA_MODELS") or (Path.home() / ".ollama" / "models"))
    if not model_dir.is_absolute() or model_dir.drive.startswith("\\\\") or not model_dir.is_dir():
        return None
    try:
        return shutil.disk_usage(model_dir).free
    except OSError:
        return None


def _codex_health():
    return Codex(find_codex(None), timeout=5).health()


def _change_model(action, model):
    if action not in ("pull", "remove") or not _local_tag(model) or (action == "pull" and model not in DOWNLOAD_BYTES):
        raise ModelActionError("Select an eligible local Ollama tag.", 422)
    if action == "pull":
        method, path, body, timeout = "POST", "/api/pull", {"model": model, "stream": False}, 900
    else:
        method, path, body, timeout = "DELETE", "/api/delete", {"model": model}, 30
    with closing(http.client.HTTPConnection("127.0.0.1", 11434, timeout=timeout)) as connection:
        deadline = monotonic() + timeout
        timer = None
        try:
            connection.request(method, path, json.dumps(body).encode(), {"Content-Type": "application/json"})
            connected = connection.sock

            def stop_waiting():
                try:
                    connected.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

            timer = Timer(max(0, deadline - monotonic()), stop_waiting)
            timer.daemon = True
            timer.start()
            with connection.getresponse() as response:
                if response.status != 200:
                    raise ModelActionError("Ollama rejected the model operation. Refresh the inventory.", 503)
                if action == "pull":
                    raw = response.read(65_537)
                    result = json.loads(raw) if len(raw) <= 65_536 else None
                    if not isinstance(result, dict) or result.get("status") != "success":
                        raise ModelActionError("Ollama did not confirm the download. Refresh the inventory.", 503)
        except (OSError, http.client.HTTPException, json.JSONDecodeError, UnicodeDecodeError, RecursionError):
            raise ModelActionError("The Ollama operation could not be confirmed. Refresh the inventory.", 503) from None
        finally:
            if timer is not None:
                timer.cancel()


class ModelManager:
    def __init__(
        self, database, *, ollama=Ollama, codex_health=_codex_health, cloud_health=None,
        hardware=hardware_inventory, free_space=_model_disk_free, change_model=_change_model,
    ):
        self.ollama = ollama
        self.codex_health = codex_health
        self.cloud_health = dict(cloud_health) if cloud_health is not None else {}
        self.hardware = hardware
        self.free_space = free_space
        self.change_model = change_model
        self.workload_lock = database.with_suffix(".lock")
        self.settings_path = database.with_suffix(".model-settings.sqlite3")
        self.pending = {}
        self.pending_lock = Lock()

    def _installed(self):
        return {row["name"]: row for row in self.ollama(timeout=5).models() if _local_entry(row)}

    def _cloud_provider_status(self, provider_id):
        spec = CLOUD_PROVIDER_SPECS[provider_id]
        if provider_id in self.cloud_health:
            probe = self.cloud_health[provider_id]
        elif provider_id == "codex":
            probe = self.codex_health
        else:
            probe = lambda: check_cloud_provider_health(provider_id, timeout=5)
        try:
            version = _version(probe().version)
            status = "available"
        except ProviderError as error:
            status = error.code
            version = None
        except OSError:
            status = "provider_unavailable"
            version = None
        return {
            "id": provider_id,
            "display_name": spec.display_name,
            "destination": spec.destination,
            "default_model": spec.default_model,
            "models": list(spec.models),
            "supports_reasoning_effort": "reasoning_effort" in spec.settings,
            "status": status,
            "version": version,
        }

    def inventory(self):
        ollama = self.ollama(timeout=5)
        local = {"id": "ollama", "display_name": "Ollama", "status": "available", "version": None}
        try:
            models = {row["name"]: row for row in ollama.models() if _local_entry(row)}
        except ProviderError as error:
            models = {}
            local["status"] = error.code
        resident = {}
        if local["status"] == "available":
            try:
                local["version"] = _version(ollama.health().version)
            except (ProviderError, AttributeError):
                pass
            try:
                resident = {row["name"]: row for row in ollama.running_models() if _local_entry(row)}
            except (ProviderError, AttributeError):
                pass
        providers = [local, *(self._cloud_provider_status(pid) for pid in CLOUD_PROVIDERS)]
        hardware = self.hardware()
        installed_list = list(models.values())
        names = sorted(models)
        public_models = []
        for name in names:
            item = _public_model(models[name], resident.get(name, {}))
            assessment = assess_capacity(name, 8192, installed_models=installed_list, hardware=hardware)
            item["capacity_8k"] = {
                "status": assessment["status"],
                "measurement_basis": assessment["measurement_basis"],
                "warnings": assessment["warnings"],
            }
            public_models.append(item)
        return {
            "providers": providers, "hardware": hardware, "disk_free_bytes": _count(self.free_space()),
            "models": public_models,
            "downloadable": [
                {"name": name, "download_bytes_estimate": size}
                for name, size in DOWNLOAD_BYTES.items()
                if name not in models and local["status"] == "available"
            ],
        }

    def capacity(self, model: str, context: int = 8192) -> dict:
        if type(context) is not int or context not in (8192, 16384):
            raise ModelActionError("Select an 8,192 or 16,384 token context.", 422)
        self._require_installed(model)
        installed_list = list(self._installed().values())
        return assess_capacity(model, context, installed_models=installed_list, hardware=self.hardware())

    def _require_installed(self, model):
        if not _local_tag(model) or model not in self._installed():
            raise ModelActionError("Choose an installed local Ollama tag.", 404)

    def _settings(self, model):
        if not self.settings_path.is_file():
            return ModelSettings()
        with closing(sqlite3.connect(self.settings_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
            row = db.execute("SELECT settings FROM model_settings WHERE model=?", (model,)).fetchone()
        return ModelSettings(**json.loads(row[0])) if row is not None else ModelSettings()

    def details(self, model):
        self._require_installed(model)
        capabilities = self.ollama(model, timeout=5).capabilities()
        return {"settings": asdict(self._settings(model)), "capabilities": asdict(capabilities)}

    def save_settings(self, model, settings):
        self._require_installed(model)
        context_limit = self.ollama(model, timeout=5).capabilities().context_limit
        if context_limit is not None and settings.context > context_limit:
            raise ModelActionError("The requested context exceeds the model limit.", 422)
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.settings_path, timeout=3)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS model_settings (model TEXT PRIMARY KEY, settings TEXT NOT NULL)")
            db.execute(
                "INSERT INTO model_settings (model, settings) VALUES (?, ?) "
                "ON CONFLICT(model) DO UPDATE SET settings=excluded.settings",
                (model, json.dumps(asdict(settings), allow_nan=False)),
            )
        return asdict(settings)

    def smoke(self, model):
        with local_workload(self.workload_lock):
            self._require_installed(model)
            settings = self._settings(model)
            client = self.ollama(model, timeout=30, context=settings.context)
            if any(row.get("name") not in (model, f"{model}:local") for row in client.running_models()):
                raise WorkloadBusy("Wait for the other loaded Ollama model to unload.")
            if (limit := client.capabilities().context_limit) is not None and settings.context > limit:
                raise ModelActionError("Lower the smoke-test context to fit this model.", 422)
            options = {"temperature": settings.temperature, "top_p": settings.top_p}
            if settings.seed is not None:
                options["seed"] = settings.seed
            start = monotonic()
            result = client.generate(SMOKE_PROMPT, options=options, keep_alive=settings.keep_alive)
            return {
                "passed": result.text.strip() == "OK", "model": model,
                "elapsed_seconds": round(monotonic() - start, 3), "usage": result.metrics,
            }

    def _validate_change(self, action, model, installed):
        if not _local_tag(model):
            raise ModelActionError("Select an eligible local Ollama tag.", 422)
        if action in ("remove", "unload"):
            digest = _digest(installed.get(model, {}).get("digest"))
            if digest is None:
                raise ModelActionError("Refresh the local inventory to identify this installed model.")
            return digest, None
        if action != "pull" or model not in DOWNLOAD_BYTES:
            raise ModelActionError("Select a reviewed local download.", 422)
        if model in installed:
            raise ModelActionError("This tag is already installed.")
        expected = DOWNLOAD_BYTES[model]
        space = self.free_space()
        if space is None or space < expected + expected // 10:
            raise ModelActionError("The Ollama model storage has insufficient or unknown free space.")
        return None, expected

    def _loaded_revision(self, model, digest):
        names = (model, f"{model}:local")
        records = [row for row in self.ollama(timeout=5).running_models()
                   if row.get("name") in names or row.get("model") in names]
        if len(records) != 1:
            raise ModelActionError("Select one currently loaded Ollama model.")
        record = records[0]
        context = _count(record.get("context_length"))
        expires = record.get("expires_at")
        identifiers = [value for key in ("name", "model") if (value := record.get(key)) is not None]
        if (_digest(record.get("digest")) != digest or not context or not isinstance(expires, str)
                or not 1 <= len(expires) <= 64 or any(value not in names for value in identifiers)):
            raise ModelActionError("Ollama did not confirm the loaded model revision. Refresh the inventory.")
        return context, expires

    def prepare_change(self, action, model):
        digest, expected = self._validate_change(action, model, self._installed())
        residency = self._loaded_revision(model, digest) if action == "unload" else None
        now = monotonic()
        with self.pending_lock:
            self.pending = {token: item for token, item in self.pending.items() if item.deadline > now}
            if len(self.pending) >= MAX_PENDING_CHANGES:
                raise ModelActionError("Too many model confirmations are pending. Try again shortly.")
            token = secrets.token_hex(16)
            self.pending[token] = ModelChange(action, model, now + CHANGE_APPROVAL_SECONDS, digest, expected, residency)
        return {
            "token": token, "action": action, "model": model, "digest": digest,
            "download_bytes_estimate": expected, "expires_in_seconds": CHANGE_APPROVAL_SECONDS,
        }

    def confirm_change(self, token):
        with local_workload(self.workload_lock):
            with self.pending_lock:
                plan = self.pending.pop(token, None)
            if plan is None or plan.deadline <= monotonic():
                raise ModelActionError("This model confirmation expired or was already used.")
            digest, _ = self._validate_change(plan.action, plan.model, self._installed())
            if digest != plan.digest or plan.deadline <= monotonic():
                raise ModelActionError("The reviewed model or confirmation changed. Preview the operation again.")
            if plan.action == "unload":
                if self._loaded_revision(plan.model, digest) != plan.residency or plan.deadline <= monotonic():
                    raise ModelActionError("The loaded model changed. Review it before unloading.")
                controller = self.ollama(plan.model, timeout=5)
                controller.unload()
                names = (plan.model, f"{plan.model}:local")
                if any(row.get("name") in names or row.get("model") in names for row in controller.running_models()):
                    raise ModelActionError("Ollama still lists the model as loaded.", 503)
                if plan.model not in self._installed():
                    raise ModelActionError("The installed model inventory changed. Refresh the inventory.", 503)
                return {"action": plan.action, "model": plan.model, "installed": True}
            if plan.action == "remove" and any(
                row.get("name") in (plan.model, f"{plan.model}:local")
                for row in self.ollama(timeout=5).running_models()
            ):
                raise ModelActionError("Wait for this Ollama model to unload before removing it.")
            self.change_model(plan.action, plan.model)
            actual_installed = plan.model in self._installed()
            if actual_installed != (plan.action == "pull"):
                raise ModelActionError("The model inventory did not confirm the operation.", 503)
        return {"action": plan.action, "model": plan.model, "installed": actual_installed}
