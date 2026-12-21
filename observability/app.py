"""Platform ASGI wrapper for AI Council adding /healthz, /readyz, /metrics, and tracing.

Does not modify ai_council.web: wraps the existing FastAPI app so:
- /healthz, /readyz, and /metrics work for kubelet and Prometheus scrapers
  regardless of the Host header.
- All UI and /api/* traffic continues through ai_council.web's strict
  TrustedHostMiddleware and same-origin browser CSRF protections.
- Live Ollama calls record TTFT, tokens/s, token totals, routing ratio, and
  guardrail failures into PlatformMetrics + optional OpenTelemetry spans.
"""

from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import socket
import sqlite3
from threading import Event, Timer
from time import monotonic, monotonic_ns
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

from ai_council.providers import (
    MAX_PROVIDER_RESPONSE_BYTES,
    Ollama,
    ProviderError,
    _object,
)

from .metrics import PlatformMetrics, json_log, normalize_route


DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
_PROMETHEUS_CONTENT_TYPE = b"text/plain; version=0.0.4; charset=utf-8"
_JSON_CONTENT_TYPE = b"application/json"


def parse_ollama_url(url: str) -> tuple[str, str, int]:
    """Validate and split an Ollama base URL into (scheme, host, port)."""
    parsed = urlparse((url or DEFAULT_OLLAMA_URL).strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"AI_COUNCIL_OLLAMA_URL must be an http(s) URL, got: {url!r}")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return parsed.scheme, parsed.hostname, port


def make_instrumented_ollama(ollama_url: str, metrics: PlatformMetrics):
    """Build an Ollama subclass targeting ollama_url and emitting platform telemetry."""
    scheme, host, port = parse_ollama_url(ollama_url)
    conn_cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection

    class InstrumentedOllama(Ollama):
        def _request(self, method: str, path: str, payload: dict | None = None, *, on_text=None) -> dict:
            if self.check_cancelled is not None:
                self.check_cancelled()
            generation = payload is not None and "prompt" in payload and path == "/api/generate"
            outcome = "ambiguous" if generation else "not_dispatched"
            body = json.dumps(payload).encode() if payload is not None else None
            timeout = self.timeout
            deadline = getattr(self, "request_deadline", None)
            if deadline is not None:
                timeout = min(timeout, deadline - monotonic())
                if timeout <= 0:
                    raise ProviderError(
                        "The Ollama stage time limit expired.",
                        code="provider_timeout",
                        outcome="not_dispatched",
                    )
            connection = conn_cls(host, port, timeout=timeout)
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
                            raise ProviderError(
                                "Ollama response exceeded the size limit.",
                                code="invalid_output",
                                outcome=outcome,
                            )
                        result = _object(raw, "Ollama", outcome=outcome)
                    if expired.is_set():
                        raise TimeoutError
                    return result
            except (OSError, http.client.HTTPException, ProviderError) as error:
                if expired.is_set() or isinstance(error, TimeoutError):
                    raise ProviderError(
                        f"Ollama {path} timed out after {self.timeout}s.",
                        code="provider_timeout",
                        retryable=True,
                        outcome=outcome,
                    ) from None
                if isinstance(error, ProviderError):
                    raise
                raise ProviderError(
                    f"Could not reach Ollama at {host}:{port}. Start Ollama and retry.",
                    code="provider_unavailable",
                    retryable=True,
                    outcome=outcome,
                ) from None
            finally:
                if timer is not None:
                    timer.cancel()
                connection.close()

        def generate(self, prompt: str, *, format_schema=None, on_text=None, options=None, keep_alive=None):
            with metrics.tracer.start_span(
                "ai_council.ollama.generate",
                {"ai_council.provider": "ollama", "ai_council.model": self.model or "unknown"},
            ) as span:
                started = monotonic()
                try:
                    result = super().generate(
                        prompt,
                        format_schema=format_schema,
                        on_text=on_text,
                        options=options,
                        keep_alive=keep_alive,
                    )
                except ProviderError as error:
                    span.record_exception(error)
                    metrics.record_guardrail_failure(
                        model=self.model or "unknown",
                        stage=error.stage or "unknown",
                        error_message=str(error),
                    )
                    json_log(
                        "warn",
                        "ollama_generation_failed",
                        entry_point="web",
                        provider="ollama",
                        model=self.model or "unknown",
                        error_code=error.code,
                        duration_ms=round((monotonic() - started) * 1000, 1),
                    )
                    raise
                metrics.record_generation(provider="ollama", model=self.model or "unknown", usage=result.usage)
                ttft_ms = result.usage.get("first_token_ms") or result.usage.get("first_response_token_ms")
                eval_count = result.usage.get("eval_count")
                eval_duration = result.usage.get("eval_duration")
                tps = (
                    round(eval_count / (eval_duration / 1e9), 2)
                    if isinstance(eval_count, int) and isinstance(eval_duration, int) and eval_duration > 0
                    else None
                )
                span.set_attribute("ai_council.input_tokens", result.usage.get("prompt_eval_count", 0))
                span.set_attribute("ai_council.output_tokens", result.usage.get("eval_count", 0))
                json_log(
                    "info",
                    "ollama_generation_completed",
                    entry_point="web",
                    provider="ollama",
                    model=self.model or "unknown",
                    ttft_ms=ttft_ms,
                    tokens_per_second=tps,
                    input_tokens=result.usage.get("prompt_eval_count"),
                    output_tokens=result.usage.get("eval_count"),
                    duration_ms=round((monotonic() - started) * 1000, 1),
                )
                return result

    return InstrumentedOllama


def _check_database_ready(database: Path) -> tuple[bool, str | None]:
    parent = database.parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False, "Database directory is not writable."
    if not database.is_file():
        return True, None
    try:
        uri = database.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
        return True, None
    except (sqlite3.Error, OSError, ValueError):
        return False, "Database could not be opened."


async def _send_bytes(send, status: int, content_type: bytes, body: bytes, extra_headers=()) -> None:
    headers = [
        (b"content-type", content_type),
        (b"content-length", str(len(body)).encode("ascii")),
        (b"cache-control", b"no-store"),
        *extra_headers,
    ]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class PlatformASGIApp:
    """Thin ASGI shell exposing /healthz, /readyz, /metrics, RED metrics, and request IDs."""

    def __init__(self, inner_app, *, database: Path, ollama_cls, metrics: PlatformMetrics):
        self.inner_app = inner_app
        self.database = Path(database)
        self.ollama_cls = ollama_cls
        self.metrics = metrics

    async def __call__(self, scope: dict[str, Any], receive, send) -> None:
        if scope["type"] != "http":
            await self.inner_app(scope, receive, send)
            return

        path = scope.get("path", "/")
        method = scope.get("method", "GET").upper()
        headers_dict = {k.lower(): v for k, v in scope.get("headers", ())}
        raw_request_id = headers_dict.get(b"x-request-id", b"").decode("ascii", errors="ignore").strip()
        request_id = raw_request_id[:64] if raw_request_id else uuid4().hex
        req_id_header = (b"x-request-id", request_id.encode("ascii", errors="ignore"))

        started = monotonic()
        if path == "/healthz" and method in ("GET", "HEAD"):
            body = json.dumps({"status": "ok", "service": "ai-council"}).encode("utf-8")
            await _send_bytes(send, 200, _JSON_CONTENT_TYPE, b"" if method == "HEAD" else body, (req_id_header,))
            return

        if path == "/readyz" and method in ("GET", "HEAD"):
            db_ok, db_error = _check_database_ready(self.database)
            ollama_version = None
            ollama_error = None
            try:
                ollama_version = self.ollama_cls(timeout=2).health().version
            except ProviderError as error:
                ollama_error = error.code
            ready = db_ok and ollama_version is not None
            payload: dict[str, Any] = {"status": "ready" if ready else "degraded"}
            if ollama_version is not None:
                payload["ollama_version"] = ollama_version
            if db_error:
                payload["database_error"] = db_error
            if ollama_error:
                payload["ollama_error"] = ollama_error
            status = 200 if ready else 503
            body = json.dumps(payload).encode("utf-8")
            await _send_bytes(send, status, _JSON_CONTENT_TYPE, b"" if method == "HEAD" else body, (req_id_header,))
            return

        if path == "/metrics" and method == "GET":
            payload_text = self.metrics.render_prometheus(self.database)
            await _send_bytes(send, 200, _PROMETHEUS_CONTENT_TYPE, payload_text.encode("utf-8"), (req_id_header,))
            return

        status_holder = [500]

        async def send_with_telemetry(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                status_holder[0] = int(message.get("status", 500))
                headers = list(message.get("headers", ()))
                headers.append(req_id_header)
                message = {**message, "headers": headers}
            await send(message)

        with self.metrics.tracer.start_span(
            "http.request",
            {"http.method": method, "http.route": normalize_route(path), "request.id": request_id},
        ):
            try:
                await self.inner_app(scope, receive, send_with_telemetry)
            finally:
                duration = monotonic() - started
                status_code = status_holder[0]
                self.metrics.record_http_request(method, path, status_code, duration)
                if not path.startswith("/assets/"):
                    json_log(
                        "info" if status_code < 500 else "error",
                        "http_request_completed",
                        request_id=request_id,
                        entry_point="web",
                        method=method,
                        route=normalize_route(path),
                        status_code=status_code,
                        status_class=f"{status_code // 100}xx",
                        duration_ms=round(duration * 1000, 1),
                    )


def create_platform_app(
    database: Path | None = None,
    *,
    web_build: Path | None = None,
    ollama_url: str | None = None,
    metrics: PlatformMetrics | None = None,
):
    """Create the instrumented ASGI application with health probes and /metrics."""
    from ai_council.sessions import DATABASE
    from ai_council.web import WEB_BUILD, create_app

    resolved_db = Path(database or os.environ.get("AI_COUNCIL_DATABASE") or DATABASE)
    resolved_build = Path(web_build or os.environ.get("AI_COUNCIL_WEB_BUILD") or WEB_BUILD)
    resolved_ollama = ollama_url or os.environ.get("AI_COUNCIL_OLLAMA_URL") or DEFAULT_OLLAMA_URL
    registry = metrics if metrics is not None else PlatformMetrics()
    ollama_cls = make_instrumented_ollama(resolved_ollama, registry)
    inner = create_app(database=resolved_db, web_build=resolved_build, ollama=ollama_cls)
    return PlatformASGIApp(inner, database=resolved_db, ollama_cls=ollama_cls, metrics=registry)


def main() -> None:
    import uvicorn

    host = os.environ.get("AI_COUNCIL_HOST", "127.0.0.1")
    port = int(os.environ.get("AI_COUNCIL_PORT", "8765"))
    uvicorn.run(
        create_platform_app(),
        host=host,
        port=port,
        access_log=False,
        proxy_headers=False,
        timeout_graceful_shutdown=5,
    )


if __name__ == "__main__":
    main()
