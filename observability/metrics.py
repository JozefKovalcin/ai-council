"""Zero-dependency Prometheus metrics, structured JSON logging, and optional OTel tracing.

Combines live in-process telemetry from InstrumentedOllama and the ASGI wrapper
with a read-only SQLite collector so historical checkpoints, retries, guardrail
failures, findings, and requirement coverage are visible immediately on restart.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import sys
from threading import Lock
from typing import Any, Iterator

from ai_council.preset_run import preset_stage_key, preset_steps
from ai_council.providers import CLOUD_PROVIDERS
from ai_council.workflow import workflow_preset

_ROUTE_PATTERNS = (
    (re.compile(r"^/api/sessions/[a-f0-9]{32}/cloud-preview/[a-f0-9]{32}/approve$"),
     "/api/sessions/:id/cloud-preview/:preview_id/approve"),
    (re.compile(r"^/api/sessions/[a-f0-9]{32}/("
                r"pause|resume|cancel|events|export|cloud-preview|rerun-preview|rerun-drafts|requirements(?:/revise|/approve)?"
                r"|evidence(?:/references|/claims|/verification)?"
                r")$"),
     r"/api/sessions/:id/\1"),
    (re.compile(r"^/api/sessions/[a-f0-9]{32}$"), "/api/sessions/:id"),
    (re.compile(r"^/assets/.+$"), "/assets/:asset"),
)

_TTFT_BUCKETS = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0)
_TPS_BUCKETS = (1.0, 5.0, 10.0, 20.0, 40.0, 60.0, 80.0, 120.0, 200.0)
_STAGE_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0)
_HTTP_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

_KNOWN_STAGES = (
    "ollama_proposal",
    "codex_proposal",
    "independent_proposals",
    "cross_examination",
    "rebuttal",
    "revision",
    "synthesis",
    "final_verification",
)

_ALLOWED_LOG_KEYS = frozenset({
    "method",
    "route",
    "status_code",
    "status_class",
    "duration_ms",
    "provider",
    "model",
    "stage",
    "guardrail",
    "outcome",
    "ttft_ms",
    "tokens_per_second",
    "input_tokens",
    "output_tokens",
    "session_status",
    "ollama_version",
    "error_code",
})

_DEFAULT_CLOUD_INPUT_USD_PER_1M = 2.50
_DEFAULT_CLOUD_OUTPUT_USD_PER_1M = 10.00


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        value = float(raw)
        return value if math.isfinite(value) and value >= 0 else default
    except ValueError:
        return default


def normalize_route(path: str) -> str:
    """Return a bounded route template suitable for Prometheus labels."""
    clean = path.split("?", 1)[0] or "/"
    if clean in (
        "/",
        "/healthz",
        "/readyz",
        "/metrics",
        "/api/models",
        "/api/sessions",
        "/api/sessions/prepare",
        "/api/sessions/preset",
        "/api/agents",
        "/api/workflow-plans/preview",
        "/api/model-manager",
        "/api/model-manager/details",
        "/api/model-manager/settings",
        "/api/model-manager/smoke",
        "/api/model-manager/prepare-change",
        "/api/model-manager/confirm-change",
        "/api/project-context/tree",
        "/api/project-context/preview",
        "/api/project-context/snapshots",
    ):
        return clean
    for pattern, replacement in _ROUTE_PATTERNS:
        if pattern.match(clean):
            return pattern.sub(replacement, clean)
    if clean.startswith("/api/"):
        return "/api/other"
    return "/other"


def classify_guardrail_error(message: str) -> str:
    """Map a ProviderError or persisted session error message to a bounded guardrail label."""
    lower = (message or "").lower()
    if "duplicate json key" in lower or "repeated json key" in lower:
        return "duplicate_key"
    if "quote does not match" in lower or "exact quote" in lower or "quote needs a source" in lower:
        return "citation_verbatim"
    if "unknown requirement" in lower:
        return "unknown_requirement"
    if any(
        token in lower
        for token in (
            "invalid json",
            "invalid findings",
            "invalid finding",
            "invalid rebuttal",
            "invalid assessment",
            "invalid output",
            "unknown category",
            "unknown coverage status",
            "unknown decision",
            "unknown or duplicate",
            "needs exactly one assessment",
            "respond exactly once",
            "unexpected response",
        )
    ):
        return "json_schema"
    if "context budget" in lower or "exceeds the context" in lower:
        return "context_budget"
    if "generation limit" in lower or "oversized text" in lower:
        return "generation_limit"
    if "timed out" in lower or "deadline" in lower or "timeout" in lower or "time limit expired" in lower:
        return "provider_timeout"
    return "other"


def _stage_label(key: str) -> str:
    node = key.split(":", 1)[0]
    return node if node in _KNOWN_STAGES else "unknown"


def _extract_stage_from_error(message: str) -> str:
    return _stage_label((message or "").partition(": ")[0])


def _escape_label(value: Any) -> str:
    text = str(value)
    return text.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _format_labels(labels: tuple[tuple[str, str], ...]) -> str:
    if not labels:
        return ""
    joined = ",".join(f'{k}="{_escape_label(v)}"' for k, v in labels)
    return f"{{{joined}}}"


def _format_float(value: float) -> str:
    if not math.isfinite(value):
        return "0"
    if value == int(value) and abs(value) < 1e12:
        return f"{value:.1f}"
    return f"{value:.6g}"


def json_log(
    level: str,
    event: str,
    *,
    request_id: str | None = None,
    entry_point: str | None = None,
    stream=None,
    **fields: Any,
) -> None:
    """Emit one allowlisted structured JSON log line (never prompts or secrets)."""
    record: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "level": level.lower(),
        "event": event,
    }
    if request_id:
        record["request_id"] = str(request_id)[:64]
    if entry_point:
        record["entry_point"] = str(entry_point)[:32]
    for key, value in fields.items():
        if key in _ALLOWED_LOG_KEYS and value is not None:
            record[key] = value
    target = stream if stream is not None else sys.stdout
    try:
        target.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        target.flush()
    except OSError:
        pass


class _NoOpSpan:
    def set_attribute(self, _key: str, _value: Any) -> None:
        pass

    def record_exception(self, _exc: BaseException) -> None:
        pass


class _TracerWrapper:
    """Uses OpenTelemetry SDK when configured via OTEL_EXPORTER_OTLP_ENDPOINT, otherwise no-op."""

    def __init__(self, service_name: str = "ai-council"):
        self._tracer = None
        endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
        if not endpoint:
            return
        try:
            from opentelemetry import trace
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor

            provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
            trace.set_tracer_provider(provider)
            self._tracer = trace.get_tracer(service_name)
        except Exception:
            # Tracing must never break the serving path if optional SDK deps are absent.
            self._tracer = None

    @contextmanager
    def start_span(self, name: str, attributes: dict[str, Any] | None = None) -> Iterator[Any]:
        if self._tracer is None:
            yield _NoOpSpan()
            return
        with self._tracer.start_as_current_span(name) as span:
            if attributes:
                for key, value in attributes.items():
                    if value is not None:
                        span.set_attribute(key, value)
            yield span


@dataclass
class _HistogramData:
    buckets: tuple[float, ...]
    counts: dict[tuple[tuple[str, str], ...], list[int]] = field(default_factory=dict)
    sums: dict[tuple[tuple[str, str], ...], float] = field(default_factory=dict)
    totals: dict[tuple[tuple[str, str], ...], int] = field(default_factory=dict)

    def observe(self, labels: tuple[tuple[str, str], ...], value: float) -> None:
        if not math.isfinite(value) or value < 0:
            return
        bucket_counts = self.counts.setdefault(labels, [0] * len(self.buckets))
        for idx, bound in enumerate(self.buckets):
            if value <= bound:
                bucket_counts[idx] += 1
        self.sums[labels] = self.sums.get(labels, 0.0) + value
        self.totals[labels] = self.totals.get(labels, 0) + 1

    def render(self, name: str, help_text: str, out: list[str]) -> None:
        if not self.totals:
            return
        out.append(f"# HELP {name} {help_text}")
        out.append(f"# TYPE {name} histogram")
        for labels in sorted(self.totals):
            bucket_counts = self.counts[labels]
            for bound, count in zip(self.buckets, bucket_counts):
                lbl = _format_labels((*labels, ("le", _format_float(bound))))
                out.append(f"{name}_bucket{lbl} {count}")
            lbl_inf = _format_labels((*labels, ("le", "+Inf")))
            out.append(f"{name}_bucket{lbl_inf} {self.totals[labels]}")
            lbl_base = _format_labels(labels)
            out.append(f"{name}_sum{lbl_base} {_format_float(self.sums[labels])}")
            out.append(f"{name}_count{lbl_base} {self.totals[labels]}")


def _render_counter(
    name: str,
    help_text: str,
    values: dict[tuple[tuple[str, str], ...], float],
    out: list[str],
) -> None:
    if not values:
        return
    out.append(f"# HELP {name} {help_text}")
    out.append(f"# TYPE {name} counter")
    for labels in sorted(values):
        out.append(f"{name}{_format_labels(labels)} {_format_float(values[labels])}")


def _render_gauge(
    name: str,
    help_text: str,
    values: dict[tuple[tuple[str, str], ...], float],
    out: list[str],
) -> None:
    if not values:
        return
    out.append(f"# HELP {name} {help_text}")
    out.append(f"# TYPE {name} gauge")
    for labels in sorted(values):
        out.append(f"{name}{_format_labels(labels)} {_format_float(values[labels])}")


class PlatformMetrics:
    """Thread-safe metrics registry for live AI Council telemetry."""

    def __init__(self, *, service_name: str = "ai-council"):
        self._lock = Lock()
        self.tracer = _TracerWrapper(service_name)
        self._http_requests: dict[tuple[tuple[str, str], ...], float] = {}
        self._http_duration = _HistogramData(_HTTP_BUCKETS)
        self._ttft = _HistogramData(_TTFT_BUCKETS)
        self._tps = _HistogramData(_TPS_BUCKETS)
        self._last_tps: dict[tuple[tuple[str, str], ...], float] = {}
        self._live_guardrail_failures: dict[tuple[tuple[str, str], ...], float] = {}
        self._live_generation_calls: dict[tuple[tuple[str, str], ...], float] = {}
        self._live_routing_calls: dict[tuple[tuple[str, str], ...], float] = {}
        self._live_tokens: dict[tuple[tuple[str, str], ...], float] = {}
        self._live_cost_usd: dict[tuple[tuple[str, str], ...], float] = {}

    def record_http_request(self, method: str, path: str, status_code: int, duration_seconds: float) -> None:
        route = normalize_route(path)
        status_class = f"{status_code // 100}xx"
        req_labels = (("method", method.upper()), ("route", route), ("status_class", status_class))
        dur_labels = (("method", method.upper()), ("route", route))
        with self._lock:
            self._http_requests[req_labels] = self._http_requests.get(req_labels, 0.0) + 1.0
            self._http_duration.observe(dur_labels, duration_seconds)

    def record_generation(
        self,
        *,
        provider: str,
        model: str,
        usage: dict[str, int] | None,
        stage: str | None = None,
    ) -> None:
        safe_model = model or "unknown"
        route = "cloud" if provider in CLOUD_PROVIDERS else "local"
        with self._lock:
            key = (("provider", provider), ("model", safe_model))
            self._live_generation_calls[key] = self._live_generation_calls.get(key, 0.0) + 1.0
            route_key = (("route", route), ("provider", provider), ("model", safe_model))
            self._live_routing_calls[route_key] = self._live_routing_calls.get(route_key, 0.0) + 1.0
            if not usage:
                return
            ttft_ms = usage.get("first_token_ms") or usage.get("first_response_token_ms")
            if isinstance(ttft_ms, (int, float)) and ttft_ms >= 0:
                self._ttft.observe(
                    (("provider", provider), ("model", safe_model), ("source", "live")),
                    ttft_ms / 1000.0,
                )
            eval_count = usage.get("eval_count")
            eval_duration_ns = usage.get("eval_duration")
            if isinstance(eval_count, int) and isinstance(eval_duration_ns, int) and eval_duration_ns > 0:
                tps = eval_count / (eval_duration_ns / 1_000_000_000.0)
                self._tps.observe(key, tps)
                self._last_tps[key] = tps
            input_tokens = usage.get("prompt_eval_count") or usage.get("input_tokens") or 0
            output_tokens = usage.get("eval_count") or usage.get("output_tokens") or 0
            cached_tokens = usage.get("prompt_eval_cached_count") or usage.get("cached_input_tokens") or 0
            for direction, count in (
                ("input", input_tokens),
                ("output", output_tokens),
                ("cached_input", cached_tokens),
            ):
                if isinstance(count, int) and count > 0:
                    tok_key = (("provider", provider), ("model", safe_model), ("direction", direction))
                    self._live_tokens[tok_key] = self._live_tokens.get(tok_key, 0.0) + count
            if provider in CLOUD_PROVIDERS:
                in_rate = _env_float("AI_COUNCIL_CLOUD_INPUT_USD_PER_1M", _DEFAULT_CLOUD_INPUT_USD_PER_1M)
                out_rate = _env_float("AI_COUNCIL_CLOUD_OUTPUT_USD_PER_1M", _DEFAULT_CLOUD_OUTPUT_USD_PER_1M)
                cost = (input_tokens * in_rate + output_tokens * out_rate) / 1_000_000.0
            else:
                cost = 0.0
            cost_key = (("route", route), ("provider", provider), ("model", safe_model))
            self._live_cost_usd[cost_key] = self._live_cost_usd.get(cost_key, 0.0) + cost

    def record_guardrail_failure(self, *, model: str, stage: str, error_message: str) -> None:
        safe_model = model or "unknown"
        safe_stage = _stage_label(stage)
        if safe_stage == "unknown":
            safe_stage = _extract_stage_from_error(error_message)
        guardrail = classify_guardrail_error(error_message)
        labels = (("model", safe_model), ("stage", safe_stage), ("guardrail", guardrail))
        with self._lock:
            self._live_guardrail_failures[labels] = self._live_guardrail_failures.get(labels, 0.0) + 1.0

    def render_prometheus(self, database: Path | None = None) -> str:
        """Render combined live + persisted SQLite metrics in Prometheus Text 0.0.4."""
        out: list[str] = []
        persisted = collect_sqlite_metrics(database) if database is not None else _EmptySnapshot()

        with self._lock:
            http_requests = dict(self._http_requests)
            http_dur = _clone_histogram(self._http_duration)
            ttft_hist = _clone_histogram(self._ttft)
            tps_hist = _clone_histogram(self._tps)
            last_tps = dict(self._last_tps)
            live_guardrail = dict(self._live_guardrail_failures)
            live_gen_calls = dict(self._live_generation_calls)
            live_routing = dict(self._live_routing_calls)
            live_tokens = dict(self._live_tokens)
            live_cost = dict(self._live_cost_usd)

        # Merge persisted TTFT/TPS when no live sample exists for a series, avoiding double counts.
        for labels, values in persisted.ttft_samples:
            ttft_hist.observe(labels, values)
        if not tps_hist.totals:
            for labels, value in persisted.tps_samples:
                tps_hist.observe(labels, value)
                last_tps[labels] = value
        else:
            for labels, value in persisted.tps_samples:
                if labels not in last_tps:
                    tps_hist.observe(labels, value)
                    last_tps[labels] = value

        # Use persisted counters as the durable source of truth, taking max with live per series.
        routing_calls = _merge_max(persisted.routing_calls, live_routing)
        tokens_total = _merge_max(persisted.tokens_total, live_tokens)
        cost_usd = _merge_max(persisted.cost_usd, live_cost)
        guardrail_failures = _merge_max(persisted.guardrail_failures, live_guardrail)

        local_calls = sum(v for k, v in routing_calls.items() if ("route", "local") in k)
        cloud_calls = sum(v for k, v in routing_calls.items() if ("route", "cloud") in k)
        total_calls = local_calls + cloud_calls
        local_ratio = (local_calls / total_calls) if total_calls > 0 else 1.0

        # Guardrail failure ratio per model
        attempts_by_model: dict[str, float] = defaultdict(float)
        for labels, count in persisted.stage_executions.items():
            model_name = dict(labels).get("model", "unknown")
            attempts_by_model[model_name] += count
        for labels, count in live_gen_calls.items():
            model_name = dict(labels).get("model", "unknown")
            if attempts_by_model[model_name] < count:
                attempts_by_model[model_name] = count

        failures_by_model: dict[str, float] = defaultdict(float)
        for labels, count in guardrail_failures.items():
            model_name = dict(labels).get("model", "unknown")
            failures_by_model[model_name] += count

        guardrail_ratio: dict[tuple[tuple[str, str], ...], float] = {}
        all_models = set(attempts_by_model) | set(failures_by_model)
        for model_name in sorted(all_models):
            denom = max(attempts_by_model.get(model_name, 0.0) + failures_by_model.get(model_name, 0.0), 1.0)
            guardrail_ratio[(("model", model_name),)] = min(1.0, failures_by_model.get(model_name, 0.0) / denom)

        ttft_hist.render(
            "ai_council_ttft_seconds",
            "Time to first token in seconds by provider, model, and telemetry source.",
            out,
        )
        tps_hist.render(
            "ai_council_tokens_per_second",
            "Model decode throughput in tokens per second.",
            out,
        )
        _render_gauge(
            "ai_council_last_tokens_per_second",
            "Most recently measured decode throughput in tokens per second per model.",
            last_tps,
            out,
        )
        persisted.stage_duration.render(
            "ai_council_stage_duration_seconds",
            "Duration of each AI Council deliberation pipeline stage in seconds.",
            out,
        )
        _render_counter(
            "ai_council_stage_executions_total",
            "Completed deliberation stage executions by stage, provider, and model.",
            persisted.stage_executions,
            out,
        )
        _render_counter(
            "ai_council_guardrail_failures_total",
            "Guardrail validation and provider safety failures by model, stage, and guardrail type.",
            guardrail_failures,
            out,
        )
        _render_gauge(
            "ai_council_guardrail_failure_ratio",
            "Fraction of stage attempts failing guardrails per model.",
            guardrail_ratio,
            out,
        )
        _render_counter(
            "ai_council_stage_retries_total",
            "Local stage retry attempts observed in SQLite (attempt ordinal > 1).",
            persisted.stage_retries,
            out,
        )
        _render_counter(
            "ai_council_review_citation_rejections_total",
            "Review claims excluded from saved findings because their citations did not match.",
            persisted.review_citation_rejections,
            out,
        )
        _render_counter(
            "ai_council_routing_calls_total",
            "Model calls routed to local Ollama versus cloud Codex.",
            routing_calls,
            out,
        )
        _render_gauge(
            "ai_council_local_routing_ratio",
            "Ratio of local model calls to total (local + cloud) calls.",
            {(): local_ratio},
            out,
        )
        _render_counter(
            "ai_council_tokens_total",
            "Tokens processed by provider, model, and direction.",
            tokens_total,
            out,
        )
        _render_counter(
            "ai_council_estimated_cost_usd_total",
            "Estimated reference inference cost in USD ($0 for local Ollama).",
            cost_usd,
            out,
        )
        _render_gauge(
            "ai_council_budget_utilization_ratio",
            "Peak observed session budget consumption ratio for cloud and local call limits.",
            persisted.budget_utilization,
            out,
        )
        _render_gauge(
            "ai_council_sessions_total",
            "Persisted AI Council sessions grouped by status and execution mode.",
            persisted.sessions,
            out,
        )
        _render_counter(
            "ai_council_findings_total",
            "Validated cross-examination findings by category and severity.",
            persisted.findings,
            out,
        )
        _render_gauge(
            "ai_council_requirement_coverage_total",
            "Final verification assessment counts by coverage status.",
            persisted.coverage,
            out,
        )
        _render_counter(
            "ai_council_http_requests_total",
            "HTTP requests served by the AI Council platform wrapper.",
            http_requests,
            out,
        )
        http_dur.render(
            "ai_council_http_request_duration_seconds",
            "HTTP request latency distribution in seconds by method and route template.",
            out,
        )
        if not out:
            out.append("# HELP ai_council_local_routing_ratio Ratio of local model calls to total calls.")
            out.append("# TYPE ai_council_local_routing_ratio gauge")
            out.append("ai_council_local_routing_ratio 1.0")
        return "\n".join(out) + "\n"


def _clone_histogram(src: _HistogramData) -> _HistogramData:
    clone = _HistogramData(src.buckets)
    clone.counts = {k: list(v) for k, v in src.counts.items()}
    clone.sums = dict(src.sums)
    clone.totals = dict(src.totals)
    return clone


def _merge_max(
    left: dict[tuple[tuple[str, str], ...], float],
    right: dict[tuple[tuple[str, str], ...], float],
) -> dict[tuple[tuple[str, str], ...], float]:
    merged = dict(left)
    for key, value in right.items():
        if value > merged.get(key, 0.0):
            merged[key] = value
    return merged


@dataclass
class _EmptySnapshot:
    ttft_samples: list[tuple[tuple[tuple[str, str], ...], float]] = field(default_factory=list)
    tps_samples: list[tuple[tuple[tuple[str, str], ...], float]] = field(default_factory=list)
    stage_duration: _HistogramData = field(default_factory=lambda: _HistogramData(_STAGE_BUCKETS))
    stage_executions: dict[tuple[tuple[str, str], ...], float] = field(default_factory=dict)
    guardrail_failures: dict[tuple[tuple[str, str], ...], float] = field(default_factory=dict)
    stage_retries: dict[tuple[tuple[str, str], ...], float] = field(default_factory=dict)
    review_citation_rejections: dict[tuple[tuple[str, str], ...], float] = field(default_factory=dict)
    routing_calls: dict[tuple[tuple[str, str], ...], float] = field(default_factory=dict)
    tokens_total: dict[tuple[tuple[str, str], ...], float] = field(default_factory=dict)
    cost_usd: dict[tuple[tuple[str, str], ...], float] = field(default_factory=dict)
    budget_utilization: dict[tuple[tuple[str, str], ...], float] = field(default_factory=dict)
    sessions: dict[tuple[tuple[str, str], ...], float] = field(default_factory=dict)
    findings: dict[tuple[tuple[str, str], ...], float] = field(default_factory=dict)
    coverage: dict[tuple[tuple[str, str], ...], float] = field(default_factory=dict)


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?",
        (name,),
    ).fetchone()
    return row is not None


def collect_sqlite_metrics(database: Path) -> _EmptySnapshot:
    """Read AI Council SQLite database read-only and derive durable platform metrics."""
    snapshot = _EmptySnapshot()
    if not database or not Path(database).is_file():
        return snapshot

    in_rate = _env_float("AI_COUNCIL_CLOUD_INPUT_USD_PER_1M", _DEFAULT_CLOUD_INPUT_USD_PER_1M)
    out_rate = _env_float("AI_COUNCIL_CLOUD_OUTPUT_USD_PER_1M", _DEFAULT_CLOUD_OUTPUT_USD_PER_1M)
    uri = Path(database).resolve().as_uri() + "?mode=ro"

    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as conn:
            conn.row_factory = sqlite3.Row
            session_models: dict[str, tuple[str, str]] = {}
            if _table_exists(conn, "sessions"):
                columns = {row["name"] for row in conn.execute("PRAGMA table_info(sessions)")}
                version = "workflow_version" if "workflow_version" in columns else "NULL AS workflow_version"
                preset_models = {
                    preset: {preset_stage_key(stage): stage.model for stage in preset_steps(preset=preset)}
                    for preset in ("local_only", "quick")
                }
                for row in conn.execute(
                    f"SELECT id, mode, status, local_model, codex_model, error, {version} FROM sessions"
                ):
                    sid = row["id"]
                    mode = row["mode"] or "local"
                    status = row["status"] or "unknown"
                    local_model = row["local_model"] or "unknown"
                    codex_model = row["codex_model"] or "unknown"
                    session_models[sid] = (local_model, codex_model)
                    key = (("status", status), ("mode", mode))
                    snapshot.sessions[key] = snapshot.sessions.get(key, 0.0) + 1.0
                    error_text = row["error"]
                    if status == "failed" and isinstance(error_text, str) and error_text.strip():
                        stage_key = error_text.partition(": ")[0]
                        stage = _stage_label(stage_key)
                        preset = workflow_preset(row["workflow_version"])
                        if preset is not None:
                            model_name = preset_models[preset].get(stage_key, "unknown")
                        else:
                            model_name = codex_model if mode == "hybrid" and stage in (
                                "codex_proposal", "synthesis",
                            ) else local_model
                        guardrail = classify_guardrail_error(error_text)
                        gkey = (("model", model_name), ("stage", stage), ("guardrail", guardrail))
                        snapshot.guardrail_failures[gkey] = snapshot.guardrail_failures.get(gkey, 0.0) + 1.0

            if _table_exists(conn, "steps"):
                for row in conn.execute("SELECT session_id, stage, data FROM steps"):
                    try:
                        data = json.loads(row["data"])
                    except (ValueError, TypeError):
                        continue
                    if not isinstance(data, dict):
                        continue
                    stage = _stage_label(str(row["stage"] or data.get("stage") or "unknown"))
                    provider = str(data.get("provider") or "unknown")
                    local_model, codex_model = session_models.get(row["session_id"], ("unknown", "unknown"))
                    model = str(data.get("model") or (codex_model if provider == "codex" else local_model) or "unknown")
                    if provider == "system":
                        continue
                    seconds = data.get("seconds")
                    if isinstance(seconds, (int, float)) and seconds >= 0:
                        snapshot.stage_duration.observe(
                            (("stage", stage), ("provider", provider), ("model", model)),
                            float(seconds),
                        )
                    ekey = (("stage", stage), ("provider", provider), ("model", model))
                    snapshot.stage_executions[ekey] = snapshot.stage_executions.get(ekey, 0.0) + 1.0
                    route = "cloud" if provider in CLOUD_PROVIDERS else "local"
                    rkey = (("route", route), ("provider", provider), ("model", model))
                    snapshot.routing_calls[rkey] = snapshot.routing_calls.get(rkey, 0.0) + 1.0

                    usage = data.get("usage")
                    if isinstance(usage, dict):
                        ttft_ms = usage.get("first_token_ms") or usage.get("first_response_token_ms")
                        if isinstance(ttft_ms, (int, float)) and ttft_ms >= 0:
                            snapshot.ttft_samples.append(
                                ((("provider", provider), ("model", model), ("source", "persisted")), ttft_ms / 1000.0)
                            )
                        eval_count = usage.get("eval_count")
                        eval_duration_ns = usage.get("eval_duration")
                        if isinstance(eval_count, int) and isinstance(eval_duration_ns, int) and eval_duration_ns > 0:
                            snapshot.tps_samples.append(
                                ((("provider", provider), ("model", model)), eval_count / (eval_duration_ns / 1e9))
                            )
                        in_tok = usage.get("prompt_eval_count") or usage.get("input_tokens") or 0
                        out_tok = usage.get("eval_count") or usage.get("output_tokens") or 0
                        cached_tok = usage.get("prompt_eval_cached_count") or usage.get("cached_input_tokens") or 0
                        for direction, count in (("input", in_tok), ("output", out_tok), ("cached_input", cached_tok)):
                            if isinstance(count, int) and count > 0:
                                tkey = (("provider", provider), ("model", model), ("direction", direction))
                                snapshot.tokens_total[tkey] = snapshot.tokens_total.get(tkey, 0.0) + count
                        cost = (in_tok * in_rate + out_tok * out_rate) / 1_000_000.0 if provider in CLOUD_PROVIDERS else 0.0
                        ckey = (("route", route), ("provider", provider), ("model", model))
                        snapshot.cost_usd[ckey] = snapshot.cost_usd.get(ckey, 0.0) + cost

                    findings = data.get("findings")
                    if isinstance(findings, list):
                        for item in findings:
                            if isinstance(item, dict):
                                fkey = (
                                    ("category", str(item.get("category") or "unknown")),
                                    ("severity", str(item.get("severity") or "unknown")),
                                )
                                snapshot.findings[fkey] = snapshot.findings.get(fkey, 0.0) + 1.0
                    rejected = data.get("rejected_findings")
                    if stage == "cross_examination" and isinstance(rejected, list) and rejected:
                        key = (("stage", stage), ("provider", provider), ("model", model))
                        snapshot.review_citation_rejections[key] = (
                            snapshot.review_citation_rejections.get(key, 0.0) + len(rejected)
                        )

                    verification = data.get("final_verification")
                    if isinstance(verification, dict) and isinstance(verification.get("assessments"), list):
                        for assessment in verification["assessments"]:
                            if isinstance(assessment, dict):
                                status = str(assessment.get("status") or "unresolved")
                                ckey = (("status", status),)
                                snapshot.coverage[ckey] = snapshot.coverage.get(ckey, 0.0) + 1.0

            if _table_exists(conn, "local_attempts"):
                for row in conn.execute(
                    "SELECT stage, COUNT(*) AS retries FROM local_attempts WHERE ordinal > 1 GROUP BY stage"
                ):
                    stage = (("stage", _stage_label(str(row["stage"] or "unknown"))),)
                    snapshot.stage_retries[stage] = snapshot.stage_retries.get(stage, 0.0) + row["retries"]

            # Budget utilization peak ratios
            cloud_ratio = 0.0
            if _table_exists(conn, "cloud_runs") and _table_exists(conn, "cloud_attempts"):
                for row in conn.execute(
                    """
                    SELECT r.max_calls, COUNT(a.stage) AS used
                    FROM cloud_runs r
                    LEFT JOIN cloud_attempts a ON a.session_id = r.session_id
                    GROUP BY r.session_id, r.max_calls
                    """
                ):
                    max_calls = row["max_calls"]
                    if isinstance(max_calls, int) and max_calls > 0:
                        cloud_ratio = max(cloud_ratio, min(1.0, row["used"] / max_calls))
            snapshot.budget_utilization[(("budget", "cloud_attempts"),)] = cloud_ratio

            local_ratio = 0.0
            if _table_exists(conn, "execution_state") and _table_exists(conn, "local_attempts"):
                for row in conn.execute(
                    """
                    SELECT e.local_call_limit,
                           SUM(CASE WHEN a.outcome != 'not_dispatched' THEN 1 ELSE 0 END) AS used
                    FROM execution_state e
                    LEFT JOIN local_attempts a ON a.session_id = e.session_id
                    WHERE e.local_call_limit IS NOT NULL AND e.local_call_limit > 0
                    GROUP BY e.session_id, e.local_call_limit
                    """
                ):
                    limit = row["local_call_limit"]
                    used = row["used"] or 0
                    local_ratio = max(local_ratio, min(1.0, used / limit))
            snapshot.budget_utilization[(("budget", "local_attempts"),)] = local_ratio
    except (sqlite3.Error, OSError, ValueError):
        return snapshot

    return snapshot
