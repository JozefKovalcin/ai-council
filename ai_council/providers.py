import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
from dataclasses import dataclass
from tempfile import TemporaryDirectory
from threading import Event, Timer
from time import monotonic_ns


class ProviderError(RuntimeError):
    """A provider failed without exposing its raw diagnostics."""


MAX_GENERATION_BYTES = 8000


@dataclass(frozen=True)
class Generation:
    text: str
    model: str | None
    usage: dict[str, int]

    def __post_init__(self):
        if not isinstance(self.text, str) or not self.text.strip():
            raise ProviderError("Provider returned no text.")
        if len(self.text.encode("utf-8", errors="replace")) > MAX_GENERATION_BYTES:
            raise ProviderError("Provider response exceeded the proof-of-concept limit.")


def _object(raw: bytes | str, provider: str) -> dict:
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        raise ProviderError(f"{provider} returned invalid JSON.") from None
    if not isinstance(value, dict):
        raise ProviderError(f"{provider} returned an unexpected response.")
    return value


def _usage(value: dict, keys: tuple[str, ...]) -> dict[str, int]:
    return {key: value[key] for key in keys if type(value.get(key)) is int and value[key] >= 0}


class Ollama:
    def __init__(self, model: str = "", timeout: int = 120, *, context: int = 8192, check_cancelled=None):
        self.model = model
        self.timeout = timeout
        self.context = context
        self.check_cancelled = check_cancelled

    def _request(self, method: str, path: str, payload: dict | None = None, *, on_text=None) -> dict:
        if self.check_cancelled is not None:
            self.check_cancelled()
        connection = http.client.HTTPConnection("127.0.0.1", 11434, timeout=self.timeout)
        started = monotonic_ns()
        expired = Event()
        timer = None
        try:
            body = json.dumps(payload).encode() if payload is not None else None
            connection.request(method, path, body=body, headers={"Content-Type": "application/json"})
            connected_socket = connection.sock

            def interrupt_read():
                expired.set()
                try:
                    connected_socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

            remaining = self.timeout - (monotonic_ns() - started) / 1_000_000_000
            timer = Timer(max(remaining, 0), interrupt_read)
            timer.daemon = True
            timer.start()
            with connection.getresponse() as response:
                if response.status != 200:
                    raise ProviderError(f"Ollama {path} returned HTTP {response.status}.")
                if payload is not None and payload.get("stream") is True:
                    result = self._stream(response, started, on_text)
                else:
                    raw = response.read(1_048_577)
                    if len(raw) > 1_048_576:
                        raise ProviderError("Ollama response exceeded the size limit.")
                    result = _object(raw, "Ollama")
                if expired.is_set():
                    raise TimeoutError
                return result
        except TimeoutError:
            raise ProviderError(f"Ollama {path} timed out after {self.timeout}s.") from None
        except (OSError, http.client.HTTPException):
            if expired.is_set():
                raise ProviderError(f"Ollama {path} timed out after {self.timeout}s.") from None
            raise ProviderError("Could not reach Ollama at 127.0.0.1:11434. Start Ollama and retry.") from None
        except ProviderError:
            if expired.is_set():
                raise ProviderError(f"Ollama {path} timed out after {self.timeout}s.") from None
            raise
        finally:
            if timer is not None:
                timer.cancel()
            connection.close()

    def _stream(self, response, started, on_text) -> dict:
        chunks = []
        timings = {}
        remaining = 1_048_576
        while raw := response.readline(remaining + 1):
            if self.check_cancelled is not None:
                self.check_cancelled()
            remaining -= len(raw)
            elapsed_ms = (monotonic_ns() - started) // 1_000_000
            if remaining < 0:
                raise ProviderError("Ollama response exceeded the size limit.")
            if elapsed_ms > self.timeout * 1000:
                raise ProviderError(f"Ollama generation exceeded its {self.timeout}s deadline.")
            packet = _object(raw, "Ollama")
            if "error" in packet:
                raise ProviderError("Ollama reported a generation error.")
            part = packet.get("response", "")
            if not isinstance(part, str):
                raise ProviderError("Ollama returned an invalid response chunk.")
            if part or packet.get("thinking"):
                timings.setdefault("first_token_ms", elapsed_ms)
            if part:
                timings.setdefault("first_response_token_ms", elapsed_ms)
                chunks.append(part)
                if on_text is not None:
                    on_text(part)
            if packet.get("done") is True:
                return {**packet, **timings, "client_total_ms": elapsed_ms, "response": "".join(chunks)}
        raise ProviderError("Ollama closed its response before generation completed.")

    def models(self) -> list[dict]:
        models = self._request("GET", "/api/tags").get("models")
        if not isinstance(models, list):
            raise ProviderError("Ollama returned an invalid model list.")
        return [
            model for model in models
            if isinstance(model, dict)
            and isinstance(model.get("name"), str)
            and model["name"]
            and model["name"].rsplit("/", 1)[-1].partition(":")[2] != "cloud"
            and not model.get("remote_host")
            and not model.get("remote_model")
        ]

    def generate(self, prompt: str, *, format_schema: dict | None = None, on_text=None) -> Generation:
        # shortcut: conservative byte budget until model-specific token counting is available
        if len(prompt.encode("utf-8")) > self.context - 2700:
            raise ProviderError("Ollama prompt exceeds the context budget. Select a larger context or shorten the inputs.")
        model = next((model for model in self.models() if model["name"] == self.model), None)
        if model is None:
            raise ProviderError("Select an installed local model from 'python -m ai_council models'.")
        request = {
            "model": f"{self.model}:local",
            "prompt": prompt,
            "stream": format_schema is not None or on_text is not None,
            "truncate": False,
            "shift": False,
            "options": {"num_ctx": self.context, "num_predict": 2048},
        }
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
        if result.get("done") is not True or result.get("done_reason") == "length":
            raise ProviderError("Ollama did not complete its response within the generation limit.")
        return Generation(result.get("response"), self.model, _usage(
            result, (
                "prompt_eval_count", "prompt_eval_duration", "eval_count", "total_duration", "eval_duration",
                "load_duration", "first_token_ms", "first_response_token_ms", "client_total_ms",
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
        raise ProviderError("Set --codex-exe to the path of a native Codex executable.")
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
    raise ProviderError("Codex was not found. Set --codex-exe to its native executable.")


def _codex_failure(diagnostics: str) -> ProviderError:
    message = diagnostics.casefold()
    if any(signal in message for signal in (
        "usage limit", "rate limit", "too many requests", "insufficient_quota", "429 too many",
    )):
        return ProviderError("Codex reported a usage or rate limit. Retry later or run with Ollama only.")
    if any(signal in message for signal in ("not logged in", "unauthorized", "authentication")):
        return ProviderError("Codex could not authenticate. Check 'codex login status' and sign in with ChatGPT.")
    return ProviderError("Codex exec failed. Check CLI compatibility, ChatGPT login, and network availability.")


def _codex_result(stdout: bytes, stderr: bytes, returncode: int, model: str | None) -> Generation:
    text = ""
    usage = None
    for line in stdout.splitlines():
        event = _object(line, "Codex")
        kind = event.get("type")
        if kind == "turn.failed":
            raise _codex_failure(line.decode(errors="replace") + stderr.decode(errors="replace"))
        if kind == "turn.completed":
            reported = event.get("usage")
            usage = _usage(reported, (
                "input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens",
            )) if isinstance(reported, dict) else {}
        if kind in ("item.started", "item.updated", "item.completed"):
            item = event.get("item")
            if not isinstance(item, dict) or item.get("type") not in (
                "agent_message", "reasoning", "plan", "todo_list", "error",
            ):
                raise ProviderError("Codex emitted a tool event outside the text-only workflow.")
            if kind == "item.completed" and item["type"] == "agent_message":
                text = item.get("text")
    if returncode or usage is None:
        raise _codex_failure((stdout + stderr).decode(errors="replace"))
    return Generation(text, model, usage)


class Codex:
    def __init__(
        self, executable: Path, model: str | None = None, timeout: int = 120,
        reasoning_effort: str | None = None, *, check_cancelled=None,
    ):
        self.executable = executable
        self.model = model
        self.timeout = timeout
        self.reasoning_effort = reasoning_effort
        self.check_cancelled = check_cancelled

    def generate(self, prompt: str) -> Generation:
        if self.check_cancelled is not None:
            self.check_cancelled()
        # Keep the existing Codex auth store while removing alternate credentials and endpoints.
        env = {
            key: value for key, value in os.environ.items()
            if key.upper() in {
                "APPDATA", "CODEX_HOME", "COMSPEC", "HOME", "HOMEDRIVE", "HOMEPATH", "LANG",
                "LOCALAPPDATA", "LOGNAME", "PATH", "PATHEXT", "SYSTEMDRIVE", "SYSTEMROOT",
                "TEMP", "TMP", "TMPDIR", "USER", "USERNAME", "USERPROFILE", "WINDIR",
            }
        }
        with TemporaryDirectory(prefix="ai-council-") as directory:
            args = [
                str(self.executable), "--ask-for-approval", "never", "exec",
                "--ignore-user-config", "--strict-config", "--ephemeral", "--skip-git-repo-check",
                "--sandbox", "read-only", "--json", "--color", "never",
                "-c", 'forced_login_method="chatgpt"', "-c", 'web_search="disabled"',
                "-c", "project_doc_max_bytes=0", "-c", "memories.use_memories=false",
                "-c", "memories.generate_memories=false", "-c", "mcp_servers={}",
                "--enable", "skip_host_skill_discovery",
            ]
            for feature in (
                "shell_tool", "unified_exec", "view_image", "apps", "plugins", "hooks",
                "browser_use", "browser_use_external", "in_app_browser", "computer_use",
                "image_generation", "multi_agent", "multi_agent_v2", "code_mode_host",
                "remote_plugin", "skill_search", "tool_suggest",
            ):
                args.extend(("--disable", feature))
            if self.model:
                args.extend(("--model", self.model))
            if self.reasoning_effort:
                args.extend(("-c", f"model_reasoning_effort={json.dumps(self.reasoning_effort)}"))
            try:
                status = subprocess.run(
                    [str(self.executable), "login", "status"], capture_output=True,
                    cwd=directory, env=env, timeout=min(10, self.timeout), check=False,
                )
                if status.returncode or b"Logged in using ChatGPT" not in (
                    status.stdout + b"\n" + status.stderr
                ).splitlines():
                    raise ProviderError("Codex requires an existing ChatGPT login. Check 'codex login status'.")
                if self.check_cancelled is not None:
                    self.check_cancelled()
                result = subprocess.run(
                    [*args, "-"], input=prompt.encode(), capture_output=True,
                    cwd=directory, env=env, timeout=self.timeout, check=False,
                )
            except subprocess.TimeoutExpired:
                raise ProviderError(f"Codex exec exceeded its {self.timeout}s deadline.") from None
            except OSError:
                raise ProviderError("Could not start the native Codex executable.") from None
        return _codex_result(result.stdout, result.stderr, result.returncode, self.model)
