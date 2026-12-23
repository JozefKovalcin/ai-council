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
CODEX_DEFAULT_MODEL = "gpt-6.2-sol"
SUPPORTED_CODEX_VERSIONS = frozenset({"0.172.0"})
SUPPORTED_CODEX_MODELS = (CODEX_DEFAULT_MODEL,)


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


def _codex_environment():
    # Keep the existing Codex auth store while removing alternate credentials and endpoints.
    allowed = {
        "APPDATA", "CODEX_HOME", "COMSPEC", "HOME", "HOMEDRIVE", "HOMEPATH", "LANG",
        "LOCALAPPDATA", "LOGNAME", "PATH", "PATHEXT", "SYSTEMDRIVE", "SYSTEMROOT",
        "TEMP", "TMP", "TMPDIR", "USER", "USERNAME", "USERPROFILE", "WINDIR",
    }
    return {key: value for key, value in os.environ.items() if key.upper() in allowed}


def _execute_codex(args, prompt, *, cwd, env, timeout, launch_guard=None, request_deadline=None):
    # Regular temporary files keep subprocess I/O from blocking on a full pipe.
    # Poll their lengths while the child runs and bound what the parent reads.
    with TemporaryFile(dir=cwd) as source, TemporaryFile(dir=cwd) as output, TemporaryFile(dir=cwd) as diagnostics:
        source.write(prompt)
        source.seek(0)
        if request_deadline is not None and monotonic() >= request_deadline:
            raise ProviderError("Codex dispatch deadline expired.", code="provider_timeout", outcome="not_dispatched")
        try:
            spawn = partial(subprocess.Popen, args, stdin=source, stdout=output, stderr=diagnostics, cwd=cwd, env=env)
            process = spawn() if launch_guard is None else launch_guard(spawn)
        except OSError:
            raise ProviderError(
                "Could not confirm the native Codex process launch.", code="provider_unavailable",
            ) from None
        deadline = monotonic() + timeout
        if request_deadline is not None:
            deadline = min(deadline, request_deadline)
        try:
            while process.poll() is None:
                _check_codex_response_size(output, diagnostics)
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise ProviderError(f"Codex exec exceeded its {timeout}s deadline.", code="provider_timeout")
                try:
                    process.wait(timeout=min(remaining, 0.1))
                except subprocess.TimeoutExpired:
                    pass
            if request_deadline is not None and monotonic() >= request_deadline:
                raise ProviderError("Codex exec exceeded its dispatch deadline.", code="provider_timeout")
            _check_codex_response_size(output, diagnostics)
            output.seek(0)
            diagnostics.seek(0)
            captured = output.read(MAX_PROVIDER_RESPONSE_BYTES + 1), diagnostics.read(MAX_PROVIDER_RESPONSE_BYTES + 1)
            if any(len(part) > MAX_PROVIDER_RESPONSE_BYTES for part in captured):
                raise ProviderError("Codex response exceeded the size limit.", code="invalid_output")
            return subprocess.CompletedProcess(args, process.returncode, *captured)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


def _check_codex_response_size(output, diagnostics):
    if any(os.fstat(stream.fileno()).st_size > MAX_PROVIDER_RESPONSE_BYTES for stream in (output, diagnostics)):
        raise ProviderError("Codex response exceeded the size limit.", code="invalid_output")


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
            self._policy_version(env, directory)
            args = [
                str(self.executable), "--ask-for-approval", "never", "exec",
                "--ignore-user-config", "--strict-config", "--ephemeral", "--skip-git-repo-check",
                "--sandbox", "read-only", "--json", "--color", "never",
                "-c", 'forced_login_method="chatgpt"', "-c", 'web_search="disabled"',
                "-c", "project_doc_max_bytes=0", "-c", "memories.use_memories=false",
                "-c", "memories.generate_memories=false", "-c", "mcp_servers={}",
                "--enable", "skip_host_skill_discovery",
                "--model", self.model,
            ]
            for feature in (
                "shell_tool", "unified_exec", "view_image", "apps", "plugins", "hooks",
                "browser_use", "browser_use_external", "in_app_browser", "computer_use",
                "image_generation", "multi_agent", "multi_agent_v2", "code_mode_host",
                "remote_plugin", "skill_search", "tool_suggest",
            ):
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
