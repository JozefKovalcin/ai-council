import http.client
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
from dataclasses import dataclass
from functools import partial
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Event, Timer
from time import monotonic, monotonic_ns


class ProviderError(RuntimeError):
    """A provider failed without exposing its raw diagnostics."""

    def __init__(self, message, *, code="provider_failure", retryable=False, outcome="ambiguous", stage=None):
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.outcome = outcome
        self.stage = stage

    def with_stage(self, stage):
        return ProviderError(
            f"{stage}: {self}", code=self.code, retryable=self.retryable, outcome=self.outcome, stage=stage,
        )


MAX_GENERATION_BYTES = 8000
MAX_PROVIDER_RESPONSE_BYTES = 1_048_576
MAX_CODEX_PROMPT_BYTES = 64_000
MAX_CLOUD_PROMPT_BYTES = MAX_CODEX_PROMPT_BYTES
CODEX_DEFAULT_MODEL = "gpt-6.2-sol"
SUPPORTED_CODEX_VERSIONS = frozenset({"0.172.0", "0.177.4"})
SUPPORTED_CODEX_MODELS = (CODEX_DEFAULT_MODEL,)
CLOUD_PROVIDERS = ("codex", "claude", "gemini", "kimi")
ALL_PROVIDERS = ("ollama", *CLOUD_PROVIDERS)


@dataclass(frozen=True)
class CloudProviderSpec:
    id: str
    display_name: str
    destination: str
    default_model: str
    models: tuple[str, ...]
    settings: tuple[str, ...]


CLOUD_PROVIDER_SPECS = {
    "codex": CloudProviderSpec(
        id="codex",
        display_name="Codex",
        destination="Codex via ChatGPT",
        default_model=CODEX_DEFAULT_MODEL,
        models=SUPPORTED_CODEX_MODELS,
        settings=("model", "reasoning_effort"),
    ),
    "claude": CloudProviderSpec(
        id="claude",
        display_name="Claude",
        destination="Claude via Claude Code CLI",
        default_model="sonnet",
        models=("sonnet", "opus", "haiku", "claude-sonnet-4-6", "claude-opus-4-6", "claude-haiku-4-5"),
        settings=("model",),
    ),
    "gemini": CloudProviderSpec(
        id="gemini",
        display_name="Gemini",
        destination="Gemini via Gemini CLI",
        default_model="gemini-2.5-pro",
        models=("gemini-2.5-pro", "gemini-2.5-flash", "gemini-3-pro-preview", "gemini-3-flash-preview"),
        settings=("model",),
    ),
    "kimi": CloudProviderSpec(
        id="kimi",
        display_name="Kimi",
        destination="Kimi via Kimi CLI",
        default_model="kimi-k2.5",
        models=("kimi-k2.5", "kimi-k2-thinking", "kimi-k2"),
        settings=("model",),
    ),
}


def is_cloud_provider(provider: str | None) -> bool:
    return isinstance(provider, str) and provider in CLOUD_PROVIDER_SPECS


def cloud_provider_spec(provider: str) -> CloudProviderSpec:
    if provider not in CLOUD_PROVIDER_SPECS:
        raise ProviderError(
            f"Unsupported cloud provider: {provider}.",
            code="unsupported_capability", outcome="not_dispatched",
        )
    return CLOUD_PROVIDER_SPECS[provider]


def cloud_provider_label(provider: str) -> str:
    return CLOUD_PROVIDER_SPECS[provider].display_name if provider in CLOUD_PROVIDER_SPECS else (
        "Ollama" if provider == "ollama" else str(provider)
    )


def cloud_provider_destination(provider: str) -> str:
    return cloud_provider_spec(provider).destination


def supported_models_for_provider(provider: str) -> tuple[str, ...]:
    return cloud_provider_spec(provider).models


def default_model_for_provider(provider: str) -> str:
    return cloud_provider_spec(provider).default_model


@dataclass(frozen=True)
class ProviderCapabilities:
    streaming_text: bool
    structured_output: bool
    cooperative_stream_cancellation: bool
    settings: tuple[str, ...]
    context_limit: int | None = None


@dataclass(frozen=True)
class ProviderHealth:
    version: str
    authenticated: bool | None = None


@dataclass(frozen=True)
class Generation:
    text: str
    model: str | None
    usage: dict[str, int]

    def __post_init__(self):
        if not isinstance(self.text, str) or not self.text.strip():
            raise ProviderError("Provider returned no text.", code="invalid_output", outcome="failed")
        if len(self.text.encode("utf-8", errors="replace")) > MAX_GENERATION_BYTES:
            raise ProviderError("Provider response exceeded the generation limit.", code="invalid_output", outcome="failed")

    @property
    def metrics(self) -> dict[str, int]:
        """Return measured counts and durations using a common vocabulary."""
        mapping = {
            "prompt_eval_count": "input_tokens",
            "eval_count": "output_tokens",
            "prompt_eval_cached_count": "cached_input_tokens",
            "total_duration": "provider_duration_ns",
            "load_duration": "load_duration_ns",
            "prompt_eval_duration": "prompt_duration_ns",
            "eval_duration": "generation_duration_ns",
        }
        return {mapping.get(key, key): value for key, value in self.usage.items()}


def _unique_keys(pairs):
    seen = {}
    for key, value in pairs:
        if key in seen:
            raise ValueError("Duplicate JSON key.")
        seen[key] = value
    return seen


def _object(raw: bytes | str, provider: str, *, outcome="ambiguous") -> dict:
    try:
        value = json.loads(raw, object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError):
        raise ProviderError(f"{provider} returned invalid JSON.", code="invalid_output", outcome=outcome) from None
    if not isinstance(value, dict):
        raise ProviderError(f"{provider} returned an unexpected response.", code="invalid_output", outcome=outcome)
    return value


def _usage(value: dict, keys: tuple[str, ...]) -> dict[str, int]:
    return {key: value[key] for key in keys if type(value.get(key)) is int and value[key] >= 0}


_OOM_SIGNALS = ("out of memory", "unable to allocate", "not enough memory", "insufficient memory")


def _looks_like_oom(raw: bytes | str) -> bool:
    text = (raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)).casefold()
    return any(signal in text for signal in _OOM_SIGNALS)


def _ollama_options(options, keep_alive):
    if options is None:
        options = {}
    if not isinstance(options, dict) or set(options) - {"temperature", "top_p", "seed"}:
        raise ProviderError("Unsupported Ollama generation option.", code="invalid_input", outcome="not_dispatched")
    for key, bound in (("temperature", 2), ("top_p", 1)):
        if key in options and (type(options[key]) not in (int, float) or not 0 <= options[key] <= bound):
            raise ProviderError(f"Invalid Ollama {key}.", code="invalid_input", outcome="not_dispatched")
    if "seed" in options and (type(options["seed"]) is not int or not 0 <= options["seed"] < 2**31):
        raise ProviderError("Invalid Ollama seed.", code="invalid_input", outcome="not_dispatched")
    if isinstance(keep_alive, str):
        duration = re.fullmatch(r"(0|[1-9][0-9]{0,3})([smh])", keep_alive)
        if duration is not None:
            amount, unit = duration.groups()
            keep_alive = int(amount) * {"s": 1, "m": 60, "h": 3600}[unit]
        elif keep_alive == "0":
            keep_alive = 0
    if keep_alive is not None and (type(keep_alive) is not int or not 0 <= keep_alive <= 3600):
        raise ProviderError(
            "Ollama keep-alive must be between zero and one hour.",
            code="invalid_input", outcome="not_dispatched",
        )
    return options


class Ollama:
    provider_id = "ollama"

    def __init__(self, model: str = "", timeout: int = 120, *, context: int = 8192, check_cancelled=None):
        self.model = model
        self.timeout = timeout
        self.context = context
        self.check_cancelled = check_cancelled
        self.request_deadline = None

    @property
    def max_prompt_bytes(self) -> int:
        return max(0, self.context - 2700)

    def _request(self, method: str, path: str, payload: dict | None = None, *, on_text=None) -> dict:
        if self.check_cancelled is not None:
            self.check_cancelled()
        generation = payload is not None and "prompt" in payload and path == "/api/generate"
        outcome = "ambiguous" if generation else "not_dispatched"
        body = json.dumps(payload).encode() if payload is not None else None
        timeout = self.timeout
        if self.request_deadline is not None:
            timeout = min(timeout, self.request_deadline - monotonic())
            if timeout <= 0:
                raise ProviderError("The Ollama stage time limit expired.", code="provider_timeout",
                                    outcome="not_dispatched")
        connection = http.client.HTTPConnection("127.0.0.1", 11434, timeout=timeout)
        started = monotonic_ns()
        expired = Event()
        timer = None
        try:
            connection.request(method, path, body=body, headers={"Content-Type": "application/json"})
            connected_socket = connection.sock

            def interrupt_read():
                expired.set()
                try:
                    connected_socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

            remaining = timeout - (monotonic_ns() - started) / 1_000_000_000
            timer = Timer(max(remaining, 0), interrupt_read)
            timer.daemon = True
            timer.start()
            with connection.getresponse() as response:
                if response.status != 200:
                    limited = response.status == 429
                    if generation and response.status == 500:
                        raw_error = response.read(4096)
                        if _looks_like_oom(raw_error):
                            raise ProviderError(
                                "Ollama ran out of memory for this model and context.",
                                code="resource_exhausted", retryable=False, outcome="failed",
                            )
                    raise ProviderError(
                        f"Ollama {path} returned HTTP {response.status}.",
                        code="provider_quota" if limited else "provider_failure",
                        retryable=limited,
                        outcome="failed" if generation and 400 <= response.status < 500 else outcome,
                    )
                if payload is not None and payload.get("stream") is True:
                    result = self._stream(response, started, on_text)
                else:
                    raw = response.read(MAX_PROVIDER_RESPONSE_BYTES + 1)
                    if len(raw) > MAX_PROVIDER_RESPONSE_BYTES:
                        raise ProviderError("Ollama response exceeded the size limit.", code="invalid_output", outcome=outcome)
                    result = _object(raw, "Ollama", outcome=outcome)
                if expired.is_set():
                    raise TimeoutError
                return result
        except (OSError, http.client.HTTPException, ProviderError) as error:
            if expired.is_set() or isinstance(error, TimeoutError):
                raise ProviderError(
                    f"Ollama {path} timed out after {self.timeout}s.",
                    code="provider_timeout", retryable=True, outcome=outcome,
                ) from None
            if isinstance(error, ProviderError):
                raise
            raise ProviderError(
                "Could not reach Ollama at 127.0.0.1:11434. Start Ollama and retry.",
                code="provider_unavailable", retryable=True, outcome=outcome,
            ) from None
        finally:
            if timer is not None:
                timer.cancel()
            connection.close()

    def _stream(self, response, started, on_text) -> dict:
        chunks = []
        timings = {}
        remaining = MAX_PROVIDER_RESPONSE_BYTES
        visible_bytes = 0
        while raw := response.readline(remaining + 1):
            if self.check_cancelled is not None:
                self.check_cancelled()
            remaining -= len(raw)
            elapsed_ms = (monotonic_ns() - started) // 1_000_000
            if remaining < 0:
                raise ProviderError("Ollama response exceeded the size limit.", code="invalid_output")
            if elapsed_ms > self.timeout * 1000:
                raise ProviderError(
                    f"Ollama generation exceeded its {self.timeout}s deadline.", code="provider_timeout", retryable=True,
                )
            packet = _object(raw, "Ollama")
            if "error" in packet:
                if _looks_like_oom(packet.get("error", "")):
                    raise ProviderError(
                        "Ollama ran out of memory for this model and context.",
                        code="resource_exhausted", retryable=False, outcome="failed",
                    )
                raise ProviderError("Ollama reported a generation error.", outcome="failed")
            part = packet.get("response", "")
            if not isinstance(part, str):
                raise ProviderError("Ollama returned an invalid response chunk.", code="invalid_output")
            if part or packet.get("thinking"):
                timings.setdefault("first_token_ms", elapsed_ms)
            if part:
                visible_bytes += len(part.encode("utf-8", errors="replace"))
                if visible_bytes > MAX_GENERATION_BYTES:
                    raise ProviderError("Provider response exceeded the generation limit.", code="invalid_output")
                timings.setdefault("first_response_token_ms", elapsed_ms)
                chunks.append(part)
                if on_text is not None:
                    on_text(part)
            if packet.get("done") is True:
                return {**packet, **timings, "client_total_ms": elapsed_ms, "response": "".join(chunks)}
        raise ProviderError("Ollama closed its response before generation completed.", retryable=True)

    def health(self) -> ProviderHealth:
        version = self._request("GET", "/api/version").get("version")
        if not isinstance(version, str) or not version.strip() or len(version) > 64:
            raise ProviderError("Ollama returned an invalid version.", code="invalid_output", outcome="not_dispatched")
        return ProviderHealth(version)

    def models(self) -> list[dict]:
        models = self._request("GET", "/api/tags").get("models")
        if not isinstance(models, list):
            raise ProviderError("Ollama returned an invalid model list.", code="invalid_output", outcome="not_dispatched")
        return [
            model for model in models
            if isinstance(model, dict)
            and isinstance(model.get("name"), str)
            and model["name"]
            and model["name"].rsplit("/", 1)[-1].partition(":")[2] != "cloud"
            and not model.get("remote_host")
            and not model.get("remote_model")
        ]

    def _installed_model(self):
        model = next((model for model in self.models() if model["name"] == self.model), None)
        if model is None:
            raise ProviderError(
                "Select an installed local model from 'python -m ai_council models'.",
                code="unsupported_capability", outcome="not_dispatched",
            )
        return model

    def capabilities(self) -> ProviderCapabilities:
        self._installed_model()
        info = self._request("POST", "/api/show", {"model": f"{self.model}:local"}).get("model_info")
        model_context = None
        if isinstance(info, dict):
            architecture = info.get("general.architecture")
            value = info.get(f"{architecture}.context_length") if isinstance(architecture, str) else None
            if type(value) is int and value > 0:
                model_context = value
        return ProviderCapabilities(
            streaming_text=True, structured_output=True, cooperative_stream_cancellation=True,
            settings=("context", "options", "keep_alive"), context_limit=model_context,
        )

    def generate(
        self, prompt: str, *, format_schema: dict | None = None, on_text=None,
        options: dict | None = None, keep_alive: str | int | None = None,
    ) -> Generation:
        # shortcut: conservative byte budget until model-specific token counting is available
        if len(prompt.encode("utf-8")) > self.max_prompt_bytes:
            raise ProviderError(
                "Ollama prompt exceeds the context budget. Select a larger context or shorten the inputs.",
                code="context_limit", outcome="not_dispatched",
            )
        controls = _ollama_options(options, keep_alive)
        model = self._installed_model()
        request = {
            "model": f"{self.model}:local",
            "prompt": prompt,
            "stream": format_schema is not None or on_text is not None,
            "truncate": False,
            "shift": False,
            "options": {"num_ctx": self.context, "num_predict": 2048, **controls},
        }
        if keep_alive is not None:
            request["keep_alive"] = keep_alive
        capabilities = model.get("capabilities")
        if isinstance(capabilities, list) and "thinking" in capabilities:
            controls = self._request("POST", "/api/show", {"model": request["model"]}).get("thinking")
            values = controls.get("values") if isinstance(controls, dict) else None
            if isinstance(values, list):
                if False in values:
                    request["think"] = False
                elif "low" in values:
                    request["think"] = "low"
        if format_schema is not None:
            request["format"] = format_schema
        result = self._request("POST", "/api/generate", request, on_text=on_text) if on_text else (
            self._request("POST", "/api/generate", request)
        )
        if "error" in result:
            if _looks_like_oom(result.get("error", "")):
                raise ProviderError(
                    "Ollama ran out of memory for this model and context.",
                    code="resource_exhausted", retryable=False, outcome="failed",
                )
            raise ProviderError("Ollama reported a generation error.", outcome="failed")
        if result.get("done") is not True or result.get("done_reason") == "length":
            raise ProviderError(
                "Ollama did not complete its response within the generation limit.",
                code="invalid_output", outcome="failed" if result.get("done") is True else "ambiguous",
            )
        if result.get("model", self.model) not in (self.model, request["model"]):
            raise ProviderError("Ollama reported an unexpected model.", code="invalid_output", outcome="failed")
        return Generation(result.get("response"), self.model, _usage(
            result, (
                "prompt_eval_count", "prompt_eval_duration", "eval_count", "total_duration", "eval_duration",
                "prompt_eval_cached_count", "load_duration", "first_token_ms", "first_response_token_ms", "client_total_ms",
            ),
        ))

    def running_models(self) -> list[dict]:
        models = self._request("GET", "/api/ps").get("models")
        if not isinstance(models, list) or not all(isinstance(model, dict) for model in models):
            raise ProviderError("Ollama returned an invalid running model list.")
        return models

    def unload(self) -> None:
        result = self._request("POST", "/api/generate", {
            "model": f"{self.model}:local",
            "keep_alive": 0,
            "stream": False,
        })
        if result.get("done") is not True:
            raise ProviderError("Ollama did not confirm the unload request.")


def find_codex(explicit: str | None) -> Path:
    if explicit:
        path = Path(explicit).resolve()
        if path.is_file() and (os.name != "nt" or path.suffix.lower() == ".exe"):
            return path
        raise ProviderError(
            "Set --codex-exe to the path of a native Codex executable.",
            code="provider_unavailable", outcome="not_dispatched",
        )
    if os.name == "nt":
        npm_shim = shutil.which("codex.cmd")
        if npm_shim:
            package = Path(npm_shim).parent / "node_modules" / "@openai" / "codex"
            for root in (package, package / "node_modules" / "@openai"):
                candidates = sorted(root.glob("codex-win32-*/vendor/*/bin/codex.exe"))
                if len(candidates) == 1:
                    return candidates[0].resolve()
        executable = shutil.which("codex.exe")
    else:
        executable = shutil.which("codex")
    if executable:
        return Path(executable).resolve()
    raise ProviderError(
        "Codex was not found. Set --codex-exe to its native executable.",
        code="provider_unavailable", outcome="not_dispatched",
    )


def _find_cli_executable(name: str, explicit: str | None, *, flag_hint: str) -> Path:
    if explicit:
        path = Path(explicit).resolve()
        allowed_suffixes = (".exe", ".cmd") if os.name == "nt" else None
        if path.is_file() and (allowed_suffixes is None or path.suffix.lower() in allowed_suffixes):
            return path
        raise ProviderError(
            f"Set {flag_hint} to the path of a native {name} executable.",
            code="provider_unavailable", outcome="not_dispatched",
        )
    if os.name == "nt":
        executable = shutil.which(f"{name}.exe") or shutil.which(f"{name}.cmd")
    else:
        executable = shutil.which(name)
    if executable:
        return Path(executable).resolve()
    raise ProviderError(
        f"{name} CLI was not found. Install it or set {flag_hint}.",
        code="provider_unavailable", outcome="not_dispatched",
    )


def find_claude(explicit: str | None = None) -> Path:
    return _find_cli_executable("claude", explicit, flag_hint="--claude-exe")


def find_gemini(explicit: str | None = None) -> Path:
    return _find_cli_executable("gemini", explicit, flag_hint="--gemini-exe")


def find_kimi(explicit: str | None = None) -> Path:
    return _find_cli_executable("kimi", explicit, flag_hint="--kimi-exe")


def _cli_failure(provider_name: str, diagnostics: str, *, outcome="ambiguous") -> ProviderError:
    message = diagnostics.casefold()
    if provider_name == "Gemini" and (
        "no longer supported" in message or "gemini code assist for individuals" in message
    ):
        return ProviderError(
            "Gemini CLI does not support individual Google accounts; use a Google Cloud / Enterprise account "
            "with GOOGLE_CLOUD_PROJECT set, or select Ollama or Codex.",
            code="unsupported_capability", outcome=outcome,
        )
    if any(signal in message for signal in (
        "usage limit", "rate limit", "too many requests", "insufficient_quota", "quota", "429 too many",
    )):
        return ProviderError(
            f"{provider_name} reported a usage or rate limit. Retry later or run with Ollama only.",
            code="provider_quota", retryable=outcome == "failed", outcome=outcome,
        )
    if any(signal in message for signal in (
        "not logged in", "unauthorized", "authentication", "sign in", "login required", "auth",
    )):
        return ProviderError(
            f"{provider_name} could not authenticate. Sign in through the official {provider_name} CLI.",
            code="provider_authentication", outcome=outcome,
        )
    return ProviderError(
        f"{provider_name} CLI failed. Check CLI compatibility, login status, and network availability.",
        outcome=outcome,
    )


def _codex_failure(diagnostics: str, *, outcome="ambiguous") -> ProviderError:
    message = diagnostics.casefold()
    if any(signal in message for signal in (
        "usage limit", "rate limit", "too many requests", "insufficient_quota", "429 too many",
    )):
        return ProviderError(
            "Codex reported a usage or rate limit. Retry later or run with Ollama only.",
            code="provider_quota", retryable=outcome == "failed", outcome=outcome,
        )
    if any(signal in message for signal in ("not logged in", "unauthorized", "authentication")):
        return ProviderError(
            "Codex could not authenticate. Check 'codex login status' and sign in with ChatGPT.",
            code="provider_authentication", outcome=outcome,
        )
    return ProviderError(
        "Codex exec failed. Check CLI compatibility, ChatGPT login, and network availability.", outcome=outcome,
    )


def _codex_result(stdout: bytes, stderr: bytes, returncode: int, model: str | None) -> Generation:
    text = ""
    usage = None
    for line in stdout.splitlines():
        event = _object(line, "Codex")
        kind = event.get("type")
        if kind == "turn.failed":
            raise _codex_failure((line + stderr).decode(errors="replace"), outcome="failed")
        if kind == "error":
            raise _codex_failure((line + stderr).decode(errors="replace"))
        if usage is not None:
            raise ProviderError("Codex emitted an event after the completed turn.", code="invalid_output")
        if kind in ("thread.started", "turn.started"):
            continue
        if kind == "turn.completed":
            reported = event.get("usage")
            usage = _usage(reported, (
                "input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens",
            )) if isinstance(reported, dict) else {}
        elif kind in ("item.started", "item.updated", "item.completed"):
            item = event.get("item")
            if not isinstance(item, dict) or item.get("type") not in (
                "agent_message", "reasoning", "plan", "todo_list", "error",
            ):
                raise ProviderError(
                    "Codex emitted a tool event outside the text-only workflow.", code="unsupported_capability",
                )
            if kind == "item.completed" and item["type"] == "agent_message":
                text = item.get("text")
        else:
            raise ProviderError(
                "Codex emitted an unsupported event outside the text-only workflow.", code="unsupported_capability",
            )
    if returncode or usage is None:
        raise _codex_failure(stderr.decode(errors="replace"))
    return Generation(text, model, usage)


def _cli_environment(extra_allowed=()):
    # Keep the existing CLI auth store while removing alternate API-key credentials and endpoints.
    allowed = {
        "APPDATA", "COMSPEC", "HOME", "HOMEDRIVE", "HOMEPATH", "LANG",
        "LOCALAPPDATA", "LOGNAME", "PATH", "PATHEXT", "SYSTEMDRIVE", "SYSTEMROOT",
        "TEMP", "TMP", "TMPDIR", "USER", "USERNAME", "USERPROFILE", "WINDIR",
        *(item.upper() for item in extra_allowed),
    }
    return {key: value for key, value in os.environ.items() if key.upper() in allowed}


def _codex_environment():
    return _cli_environment(("CODEX_HOME",))


def _execute_cli(
    args, prompt, *, cwd, env, timeout, provider_name="Codex", launch_guard=None, request_deadline=None,
):
    # Regular temporary files keep subprocess I/O from blocking on a full pipe.
    # Poll their lengths while the child runs and bound what the parent reads.
    label = "Codex exec" if provider_name == "Codex" else f"{provider_name} CLI"
    with TemporaryFile(dir=cwd) as source, TemporaryFile(dir=cwd) as output, TemporaryFile(dir=cwd) as diagnostics:
        source.write(prompt)
        source.seek(0)
        if request_deadline is not None and monotonic() >= request_deadline:
            raise ProviderError(
                f"{provider_name} dispatch deadline expired.", code="provider_timeout", outcome="not_dispatched",
            )
        try:
            spawn = partial(subprocess.Popen, args, stdin=source, stdout=output, stderr=diagnostics, cwd=cwd, env=env)
            process = spawn() if launch_guard is None else launch_guard(spawn)
        except OSError:
            raise ProviderError(
                f"Could not confirm the native {provider_name} process launch.", code="provider_unavailable",
            ) from None
        deadline = monotonic() + timeout
        if request_deadline is not None:
            deadline = min(deadline, request_deadline)
        try:
            while process.poll() is None:
                _check_codex_response_size(output, diagnostics, provider_name=provider_name)
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise ProviderError(f"{label} exceeded its {timeout}s deadline.", code="provider_timeout")
                try:
                    process.wait(timeout=min(remaining, 0.1))
                except subprocess.TimeoutExpired:
                    pass
            if request_deadline is not None and monotonic() >= request_deadline:
                raise ProviderError(f"{label} exceeded its dispatch deadline.", code="provider_timeout")
            _check_codex_response_size(output, diagnostics, provider_name=provider_name)
            output.seek(0)
            diagnostics.seek(0)
            captured = output.read(MAX_PROVIDER_RESPONSE_BYTES + 1), diagnostics.read(MAX_PROVIDER_RESPONSE_BYTES + 1)
            if any(len(part) > MAX_PROVIDER_RESPONSE_BYTES for part in captured):
                raise ProviderError(f"{provider_name} response exceeded the size limit.", code="invalid_output")
            return subprocess.CompletedProcess(args, process.returncode, *captured)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


def _execute_codex(args, prompt, *, cwd, env, timeout, launch_guard=None, request_deadline=None):
    return _execute_cli(
        args, prompt, cwd=cwd, env=env, timeout=timeout, provider_name="Codex",
        launch_guard=launch_guard, request_deadline=request_deadline,
    )


def _check_codex_response_size(output, diagnostics, *, provider_name="Codex"):
    if any(os.fstat(stream.fileno()).st_size > MAX_PROVIDER_RESPONSE_BYTES for stream in (output, diagnostics)):
        raise ProviderError(f"{provider_name} response exceeded the size limit.", code="invalid_output")


class Codex:
    provider_id = "codex"

    def __init__(
        self, executable: Path, model: str | None = None, timeout: int = 120,
        reasoning_effort: str | None = None, *, check_cancelled=None, launch_guard=None,
    ):
        self.executable = executable
        self.model = CODEX_DEFAULT_MODEL if model is None else model
        if self.model not in SUPPORTED_CODEX_MODELS:
            raise ProviderError(
                f"Choose a reviewed Codex model ({', '.join(SUPPORTED_CODEX_MODELS)}).",
                code="unsupported_capability", outcome="not_dispatched",
            )
        self.timeout = timeout
        self.reasoning_effort = reasoning_effort
        self.check_cancelled = check_cancelled
        self.launch_guard = launch_guard
        self.request_deadline = None

    @staticmethod
    def models() -> list[dict]:
        return [{"name": model} for model in SUPPORTED_CODEX_MODELS]

    @staticmethod
    def capabilities() -> ProviderCapabilities:
        return ProviderCapabilities(
            streaming_text=False, structured_output=True, cooperative_stream_cancellation=False,
            settings=("model", "reasoning_effort"),
        )

    def _preflight_command(self, command, env, directory):
        timeout = min(10, self.timeout)
        if self.request_deadline is not None:
            timeout = min(timeout, self.request_deadline - monotonic())
        if timeout <= 0:
            raise ProviderError("Codex preflight deadline expired.", code="provider_timeout", outcome="not_dispatched")
        try:
            return subprocess.run(
                [str(self.executable), *command], capture_output=True, stdin=subprocess.DEVNULL,
                cwd=directory, env=env, timeout=timeout, check=False,
            )
        except subprocess.TimeoutExpired:
            raise ProviderError(
                "Codex preflight timed out.", code="provider_timeout", retryable=True, outcome="not_dispatched",
            ) from None
        except OSError:
            raise ProviderError(
                "Could not start the native Codex executable.", code="provider_unavailable", outcome="not_dispatched",
            ) from None

    def _policy_version(self, env, directory):
        probe = self._preflight_command(("--version",), env, directory)
        version = re.fullmatch(rb"codex-cli ([0-9]+\.[0-9]+\.[0-9]+)\s*", probe.stdout)
        if probe.returncode or version is None or version[1].decode() not in SUPPORTED_CODEX_VERSIONS:
            raise ProviderError(
                "The installed Codex CLI version has no reviewed text-only policy.",
                code="unsupported_capability", outcome="not_dispatched",
            )
        return version[1].decode()

    def _check_authentication(self, env, directory):
        status = self._preflight_command(("login", "status"), env, directory)
        if status.returncode or b"Logged in using ChatGPT" not in (status.stdout + b"\n" + status.stderr).splitlines():
            raise ProviderError(
                "Codex requires an existing ChatGPT login. Check 'codex login status'.",
                code="provider_authentication", outcome="not_dispatched",
            )

    def health(self) -> ProviderHealth:
        if self.check_cancelled is not None:
            self.check_cancelled()
        env = _codex_environment()
        with TemporaryDirectory(prefix="ai-council-") as directory:
            version = self._policy_version(env, directory)
            self._check_authentication(env, directory)
        return ProviderHealth(version, authenticated=True)

    def generate(self, prompt: str, *, format_schema: dict | None = None, on_text=None) -> Generation:
        if self.check_cancelled is not None:
            self.check_cancelled()
        payload = prompt.encode("utf-8")
        if len(payload) > MAX_CODEX_PROMPT_BYTES:
            raise ProviderError("Codex prompt exceeds the byte limit.", code="context_limit", outcome="not_dispatched")
        env = _codex_environment()
        with TemporaryDirectory(prefix="ai-council-") as directory:
            version = self._policy_version(env, directory)
            exec_flags = [
                "--ignore-user-config", "--strict-config", "--ephemeral", "--skip-git-repo-check",
            ]
            if version == "0.177.4":
                exec_flags.append("--ignore-rules")
            args = [
                str(self.executable), "--ask-for-approval", "never", "exec",
                *exec_flags,
                "--sandbox", "read-only", "--json", "--color", "never",
                "-c", 'forced_login_method="chatgpt"', "-c", 'web_search="disabled"',
                "-c", "project_doc_max_bytes=0", "-c", "memories.use_memories=false",
                "-c", "memories.generate_memories=false", "-c", "mcp_servers={}",
                "--enable", "skip_host_skill_discovery",
                "--model", self.model,
            ]
            if version == "0.177.4":
                disabled_features = (
                    "shell_tool", "unified_exec", "view_image", "apps", "plugins", "hooks",
                    "browser_use", "browser_use_external", "browser_use_full_cdp_access",
                    "in_app_browser", "in_app_local_automation", "computer_use",
                    "image_generation", "multi_agent", "multi_agent_v2", "code_mode_host",
                    "remote_plugin", "goals", "sleep_tool",
                    "skill_mcp_dependency_install", "tool_call_mcp_elicitation", "tool_suggest",
                )
            else:
                disabled_features = (
                    "shell_tool", "unified_exec", "view_image", "apps", "plugins", "hooks",
                    "browser_use", "browser_use_external", "in_app_browser", "computer_use",
                    "image_generation", "multi_agent", "multi_agent_v2", "code_mode_host",
                    "remote_plugin", "skill_search", "tool_suggest",
                )
            for feature in disabled_features:
                args.extend(("--disable", feature))
            if self.reasoning_effort:
                args.extend(("-c", f"model_reasoning_effort={json.dumps(self.reasoning_effort)}"))
            if format_schema is not None:
                schema_path = Path(directory) / "output-schema.json"
                try:
                    schema = json.dumps(format_schema, allow_nan=False).encode("utf-8")
                except (TypeError, ValueError, RecursionError):
                    raise ProviderError(
                        "Could not encode the Codex output schema.", code="invalid_input", outcome="not_dispatched",
                    ) from None
                if not isinstance(format_schema, dict) or len(schema) > MAX_CODEX_PROMPT_BYTES:
                    raise ProviderError(
                        "Invalid Codex output schema.", code="invalid_input", outcome="not_dispatched",
                    )
                try:
                    schema_path.write_bytes(schema)
                except OSError:
                    raise ProviderError(
                        "Could not materialize the Codex output schema.",
                        code="storage_unavailable", outcome="not_dispatched",
                    ) from None
                args.extend(("--output-schema", str(schema_path)))
            if self.check_cancelled is not None:
                self.check_cancelled()
            self._check_authentication(env, directory)
            if self.check_cancelled is not None:
                self.check_cancelled()
            result = _execute_codex([*args, "-"], payload, cwd=directory, env=env, timeout=self.timeout,
                                    launch_guard=self.launch_guard, request_deadline=self.request_deadline)
        generation = _codex_result(result.stdout, result.stderr, result.returncode, self.model)
        if on_text is not None:
            on_text(generation.text)
        return generation


_SEMVER_RE = re.compile(rb"([0-9]+\.[0-9]+\.[0-9]+)")
_CLAUDE_DISALLOWED_TOOLS = "Bash,Edit,Write,Read,Glob,Grep,WebFetch,WebSearch,NotebookEdit,Task"


def _claude_result(stdout: bytes, stderr: bytes, returncode: int, model: str | None) -> Generation:
    if not stdout.strip():
        raise _cli_failure("Claude", stderr.decode(errors="replace"))
    payload = _object(stdout, "Claude")
    if payload.get("is_error") is True or payload.get("type") == "error":
        detail = json.dumps(payload) + "\n" + stderr.decode(errors="replace")
        raise _cli_failure("Claude", detail, outcome="failed")
    subtype = payload.get("subtype")
    if isinstance(subtype, str) and subtype not in ("success", ""):
        raise _cli_failure("Claude", subtype + "\n" + stderr.decode(errors="replace"), outcome="failed")
    if payload.get("permission_denials") or payload.get("tool_uses"):
        raise ProviderError(
            "Claude emitted a tool event outside the text-only workflow.", code="unsupported_capability",
        )
    if returncode:
        raise _cli_failure("Claude", stderr.decode(errors="replace"))
    text = payload.get("result")
    reported = payload.get("usage")
    usage = _usage(reported, (
        "input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens",
    )) if isinstance(reported, dict) else {}
    return Generation(text, model, usage)


def _gemini_result(stdout: bytes, stderr: bytes, returncode: int, model: str | None) -> Generation:
    if not stdout.strip():
        raise _cli_failure("Gemini", stderr.decode(errors="replace"))
    payload = _object(stdout, "Gemini")
    if payload.get("error"):
        detail = json.dumps(payload.get("error")) + "\n" + stderr.decode(errors="replace")
        raise _cli_failure("Gemini", detail, outcome="failed")
    stats = payload.get("stats")
    usage: dict[str, int] = {}
    if isinstance(stats, dict):
        tools = stats.get("tools")
        if isinstance(tools, dict) and type(tools.get("totalCalls")) is int and tools["totalCalls"] > 0:
            raise ProviderError(
                "Gemini emitted a tool call outside the text-only workflow.", code="unsupported_capability",
            )
        tokens = stats.get("tokens")
        if isinstance(tokens, dict):
            usage.update(_usage(tokens, ("input", "output", "cached", "thoughts", "total")))
        else:
            models = stats.get("models")
            if isinstance(models, dict):
                totals: dict[str, int] = {}
                for entry in models.values():
                    model_tokens = entry.get("tokens") if isinstance(entry, dict) else None
                    if isinstance(model_tokens, dict):
                        for src, dst in (("prompt", "input_tokens"), ("candidates", "output_tokens"),
                                         ("cached", "cached_input_tokens")):
                            value = model_tokens.get(src)
                            if type(value) is int and value >= 0:
                                totals[dst] = totals.get(dst, 0) + value
                usage.update(totals)
    if returncode:
        raise _cli_failure("Gemini", stderr.decode(errors="replace"))
    text = payload.get("response")
    return Generation(text, model, usage)


def _kimi_extract_text(event: dict) -> str | None:
    for key in ("content", "text", "result", "response"):
        value = event.get(key)
        if isinstance(value, str) and value:
            return value
    message = event.get("message")
    if isinstance(message, dict):
        content = message.get("content")
        if isinstance(content, str) and content:
            return content
        if isinstance(content, list):
            parts = []
            for block in content:
                if isinstance(block, dict):
                    if block.get("type") in ("tool_use", "tool_call", "tool_result"):
                        raise ProviderError(
                            "Kimi emitted a tool event outside the text-only workflow.",
                            code="unsupported_capability",
                        )
                    if block.get("type") == "text" and isinstance(block.get("text"), str):
                        parts.append(block["text"])
            if parts:
                return "".join(parts)
    return None


def _kimi_result(stdout: bytes, stderr: bytes, returncode: int, model: str | None) -> Generation:
    if not stdout.strip():
        raise _cli_failure("Kimi", stderr.decode(errors="replace"))
    lines = [line for line in stdout.splitlines() if line.strip()]
    events = [_object(line, "Kimi") for line in lines]
    text_parts: list[str] = []
    usage: dict[str, int] = {}
    for event in events:
        kind = str(event.get("type") or event.get("event") or "").casefold()
        if kind in ("error", "turn.failed"):
            raise _cli_failure("Kimi", json.dumps(event) + "\n" + stderr.decode(errors="replace"), outcome="failed")
        if "tool" in kind or event.get("tool_calls") or event.get("tool_use") or event.get("tool_result"):
            raise ProviderError(
                "Kimi emitted a tool event outside the text-only workflow.", code="unsupported_capability",
            )
        if isinstance(event.get("usage"), dict):
            usage.update(_usage(event["usage"], ("input_tokens", "output_tokens", "total_tokens")))
        if event.get("role") == "user":
            continue
        fragment = _kimi_extract_text(event)
        if fragment is not None:
            text_parts.append(fragment)
    if returncode:
        raise _cli_failure("Kimi", stderr.decode(errors="replace"))
    text = text_parts[-1] if text_parts else ""
    return Generation(text, model, usage)


class _SubscriptionCLIProvider:
    provider_id: str = ""
    display_name: str = ""
    env_allowlist: tuple[str, ...] = ()

    def __init__(
        self, executable: Path, model: str | None = None, timeout: int = 120,
        reasoning_effort: str | None = None, *, check_cancelled=None, launch_guard=None,
    ):
        spec = cloud_provider_spec(self.provider_id)
        self.executable = executable
        self.model = spec.default_model if model is None else model
        if self.model not in spec.models:
            raise ProviderError(
                f"Choose a supported {spec.display_name} model ({', '.join(spec.models)}).",
                code="unsupported_capability", outcome="not_dispatched",
            )
        if reasoning_effort is not None and "reasoning_effort" not in spec.settings:
            raise ProviderError(
                f"{spec.display_name} does not support reasoning_effort.",
                code="unsupported_capability", outcome="not_dispatched",
            )
        self.timeout = timeout
        self.reasoning_effort = reasoning_effort
        self.check_cancelled = check_cancelled
        self.launch_guard = launch_guard
        self.request_deadline = None

    @classmethod
    def models(cls) -> list[dict]:
        return [{"name": model} for model in supported_models_for_provider(cls.provider_id)]

    @classmethod
    def capabilities(cls) -> ProviderCapabilities:
        spec = cloud_provider_spec(cls.provider_id)
        return ProviderCapabilities(
            streaming_text=False, structured_output=True, cooperative_stream_cancellation=False,
            settings=spec.settings,
        )

    def _preflight_command(self, command, env, directory):
        timeout = min(10, self.timeout)
        if self.request_deadline is not None:
            timeout = min(timeout, self.request_deadline - monotonic())
        if timeout <= 0:
            raise ProviderError(
                f"{self.display_name} preflight deadline expired.", code="provider_timeout", outcome="not_dispatched",
            )
        try:
            return subprocess.run(
                [str(self.executable), *command], capture_output=True, stdin=subprocess.DEVNULL,
                cwd=directory, env=env, timeout=timeout, check=False,
            )
        except subprocess.TimeoutExpired:
            raise ProviderError(
                f"{self.display_name} preflight timed out.", code="provider_timeout",
                retryable=True, outcome="not_dispatched",
            ) from None
        except OSError:
            raise ProviderError(
                f"Could not start the native {self.display_name} executable.",
                code="provider_unavailable", outcome="not_dispatched",
            ) from None

    def _version(self, env, directory) -> str:
        probe = self._preflight_command(("--version",), env, directory)
        match = _SEMVER_RE.search(probe.stdout + b" " + probe.stderr)
        if probe.returncode or match is None:
            raise ProviderError(
                f"Could not verify the installed {self.display_name} CLI version.",
                code="unsupported_capability", outcome="not_dispatched",
            )
        return match[1].decode()

    def health(self) -> ProviderHealth:
        if self.check_cancelled is not None:
            self.check_cancelled()
        env = _cli_environment(self.env_allowlist)
        with TemporaryDirectory(prefix=f"ai-council-{self.provider_id}-") as directory:
            version = self._version(env, directory)
        return ProviderHealth(version, authenticated=None)

    def _build_args(self, directory: str) -> list[str]:
        raise NotImplementedError

    def _parse_result(self, stdout: bytes, stderr: bytes, returncode: int) -> Generation:
        raise NotImplementedError

    def generate(self, prompt: str, *, format_schema: dict | None = None, on_text=None) -> Generation:
        if self.check_cancelled is not None:
            self.check_cancelled()
        payload = prompt.encode("utf-8")
        if len(payload) > MAX_CLOUD_PROMPT_BYTES:
            raise ProviderError(
                f"{self.display_name} prompt exceeds the byte limit.", code="context_limit", outcome="not_dispatched",
            )
        if format_schema is not None:
            try:
                schema = json.dumps(format_schema, allow_nan=False)
            except (TypeError, ValueError, RecursionError):
                raise ProviderError(
                    f"Could not encode the {self.display_name} output schema.",
                    code="invalid_input", outcome="not_dispatched",
                ) from None
            payload = (
                f"{prompt}\n\nReturn ONLY a single valid JSON object matching this schema:\n{schema}"
            ).encode("utf-8")
            if len(payload) > MAX_CLOUD_PROMPT_BYTES:
                raise ProviderError(
                    f"{self.display_name} prompt exceeds the byte limit.", code="context_limit", outcome="not_dispatched",
                )
        env = _cli_environment(self.env_allowlist)
        with TemporaryDirectory(prefix=f"ai-council-{self.provider_id}-") as directory:
            self._version(env, directory)
            args = self._build_args(directory)
            if self.check_cancelled is not None:
                self.check_cancelled()
            result = _execute_cli(
                args, payload, cwd=directory, env=env, timeout=self.timeout, provider_name=self.display_name,
                launch_guard=self.launch_guard, request_deadline=self.request_deadline,
            )
        generation = self._parse_result(result.stdout, result.stderr, result.returncode)
        if on_text is not None:
            on_text(generation.text)
        return generation


class ClaudeCLI(_SubscriptionCLIProvider):
    provider_id = "claude"
    display_name = "Claude"
    env_allowlist = ("CLAUDE_CONFIG_DIR",)

    def _build_args(self, directory: str) -> list[str]:
        return [
            str(self.executable), "-p", "--output-format", "json", "--bare",
            "--no-session-persistence", "--model", self.model,
            "--disallowedTools", _CLAUDE_DISALLOWED_TOOLS,
        ]

    def _parse_result(self, stdout: bytes, stderr: bytes, returncode: int) -> Generation:
        return _claude_result(stdout, stderr, returncode, self.model)


class GeminiCLI(_SubscriptionCLIProvider):
    provider_id = "gemini"
    display_name = "Gemini"
    env_allowlist = ("GEMINI_CLI_HOME", "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_PROJECT_ID")

    def _build_args(self, directory: str) -> list[str]:
        settings_dir = Path(directory) / ".gemini"
        settings_dir.mkdir(exist_ok=True)
        (settings_dir / "settings.json").write_text(
            json.dumps({"tools": {"core": [], "exclude": ["*"]}, "mcpServers": {}}),
            encoding="utf-8",
        )
        return [
            str(self.executable), "-p", "", "--approval-mode", "plan",
            "--output-format", "json", "--model", self.model,
        ]

    def _parse_result(self, stdout: bytes, stderr: bytes, returncode: int) -> Generation:
        return _gemini_result(stdout, stderr, returncode, self.model)


class KimiCLI(_SubscriptionCLIProvider):
    provider_id = "kimi"
    display_name = "Kimi"
    env_allowlist = ("KIMI_HOME",)

    def _build_args(self, directory: str) -> list[str]:
        return [
            str(self.executable), "--print", "--output-format", "stream-json",
            "--final-message-only", "--model", self.model,
        ]

    def _parse_result(self, stdout: bytes, stderr: bytes, returncode: int) -> Generation:
        return _kimi_result(stdout, stderr, returncode, self.model)


def create_cloud_provider(
    provider: str, *, model: str | None = None, executable: str | None = None, timeout: int = 120,
    reasoning_effort: str | None = None, check_cancelled=None, launch_guard=None,
):
    cloud_provider_spec(provider)
    adapters = {
        "codex": (find_codex, Codex),
        "claude": (find_claude, ClaudeCLI),
        "gemini": (find_gemini, GeminiCLI),
        "kimi": (find_kimi, KimiCLI),
    }
    finder, adapter_cls = adapters[provider]
    return adapter_cls(
        finder(executable), model, timeout, reasoning_effort,
        check_cancelled=check_cancelled, launch_guard=launch_guard,
    )


def check_cloud_provider_health(provider: str, *, timeout: int = 5) -> ProviderHealth:
    return create_cloud_provider(provider, timeout=timeout).health()
