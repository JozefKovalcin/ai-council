"""Tests for observability metrics, SQLite backfill, structured logging, and ASGI wrapper."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from observability.metrics import (
    PlatformMetrics,
    classify_guardrail_error,
    json_log,
    normalize_route,
)


def _has_fastapi() -> bool:
    try:
        import fastapi  # noqa: F401
        return True
    except ImportError:
        return False


class MetricsUnitTests(unittest.TestCase):
    def test_normalize_route_bounds_session_ids(self):
        sid = "a" * 32
        pid = "b" * 32
        self.assertEqual(normalize_route(f"/api/sessions/{sid}"), "/api/sessions/:id")
        self.assertEqual(normalize_route(f"/api/sessions/{sid}/export?format=json"), "/api/sessions/:id/export")
        self.assertEqual(
            normalize_route(f"/api/sessions/{sid}/cloud-preview/{pid}/approve"),
            "/api/sessions/:id/cloud-preview/:preview_id/approve",
        )
        self.assertEqual(normalize_route("/assets/index-abc123.js"), "/assets/:asset")
        self.assertEqual(normalize_route("/healthz"), "/healthz")
        self.assertEqual(normalize_route("/api/sessions/preset"), "/api/sessions/preset")
        self.assertEqual(normalize_route(f"/api/sessions/{sid}/requirements/revise"), "/api/sessions/:id/requirements/revise")
        self.assertEqual(normalize_route(f"/api/sessions/{sid}/rerun-preview"), "/api/sessions/:id/rerun-preview")
        self.assertEqual(normalize_route(f"/api/sessions/{sid}/private-value"), "/api/other")
        self.assertEqual(normalize_route("/api/arbitrary-value"), "/api/other")

    def test_classify_guardrail_error(self):
        self.assertEqual(
            classify_guardrail_error("cross_examination: A finding quote does not match an available task or proposal."),
            "citation_verbatim",
        )
        self.assertEqual(classify_guardrail_error("The reviewer returned invalid JSON."), "json_schema")
        self.assertEqual(classify_guardrail_error("Duplicate JSON key."), "duplicate_key")
        self.assertEqual(classify_guardrail_error("A finding cites an unknown requirement."), "unknown_requirement")
        self.assertEqual(classify_guardrail_error("Ollama prompt exceeds the context budget."), "context_budget")
        self.assertEqual(classify_guardrail_error("Ollama /api/generate timed out after 120s."), "provider_timeout")

    def test_live_metrics_and_routing_cost(self):
        metrics = PlatformMetrics()
        metrics.record_generation(
            provider="ollama",
            model="gemma4:12b",
            usage={
                "first_token_ms": 40,
                "prompt_eval_count": 200,
                "eval_count": 100,
                "eval_duration": 2_000_000_000,
            },
        )
        metrics.record_generation(
            provider="codex",
            model="gpt-6.2-sol",
            usage={"input_tokens": 1000, "output_tokens": 500},
        )
        metrics.record_guardrail_failure(
            model="gemma4:12b",
            stage="cross_examination",
            error_message="cross_examination: A finding quote does not match an available task or proposal.",
        )
        metrics.record_http_request("GET", f"/api/sessions/{'f' * 32}", 200, 0.015)

        text = metrics.render_prometheus()
        self.assertIn('ai_council_ttft_seconds_count{provider="ollama",model="gemma4:12b",source="live"} 1', text)
        self.assertIn('ai_council_last_tokens_per_second{provider="ollama",model="gemma4:12b"} 50.0', text)
        self.assertIn('guardrail="citation_verbatim"', text)
        self.assertIn("ai_council_local_routing_ratio 0.5", text)
        self.assertIn('ai_council_estimated_cost_usd_total{route="cloud",provider="codex",model="gpt-6.2-sol"}', text)
        self.assertIn('route="/api/sessions/:id"', text)
        self.assertNotIn("f" * 32, text)

    def test_sqlite_readonly_collector(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "council.sqlite3"
            conn = sqlite3.connect(db)
            conn.executescript(
                """
                CREATE TABLE sessions (
                    id TEXT PRIMARY KEY, task TEXT, mode TEXT, local_model TEXT,
                    codex_model TEXT, status TEXT, error TEXT, created_at TEXT
                );
                CREATE TABLE steps (session_id TEXT, stage TEXT, data TEXT);
                CREATE TABLE cloud_runs (session_id TEXT PRIMARY KEY, codex_effort TEXT, max_calls INTEGER);
                CREATE TABLE cloud_attempts (session_id TEXT, stage TEXT, created_at TEXT);
                CREATE TABLE execution_state (session_id TEXT PRIMARY KEY, local_call_limit INTEGER);
                CREATE TABLE local_attempts (id INTEGER PRIMARY KEY, session_id TEXT, stage TEXT, ordinal INTEGER, outcome TEXT);
                """
            )
            conn.execute(
                "INSERT INTO sessions VALUES ('s1','task','hybrid','gemma4:12b','gpt-6.2-sol','complete',NULL,'now')"
            )
            conn.execute(
                "INSERT INTO sessions VALUES ('s2','task','local','gemma4:12b',NULL,'failed','cross_examination: A finding quote does not match an available task or proposal.','now')"
            )
            step = {
                "stage": "cross_examination",
                "provider": "ollama",
                "model": "gemma4:12b",
                "seconds": 1.25,
                "usage": {
                    "first_token_ms": 30,
                    "prompt_eval_count": 120,
                    "eval_count": 60,
                    "eval_duration": 1_000_000_000,
                },
                "findings": [{"category": "technical_risk", "severity": "critical"}],
            }
            conn.execute("INSERT INTO steps VALUES ('s1','cross_examination',?)", (json.dumps(step),))
            verif = {
                "stage": "final_verification",
                "provider": "ollama",
                "model": "gemma4:12b",
                "seconds": 0.5,
                "usage": {"prompt_eval_count": 80, "eval_count": 20},
                "final_verification": {"assessments": [{"status": "covered"}, {"status": "unresolved"}]},
            }
            conn.execute("INSERT INTO steps VALUES ('s1','final_verification',?)", (json.dumps(verif),))
            conn.execute("INSERT INTO cloud_runs VALUES ('s1','low',2)")
            conn.execute("INSERT INTO cloud_attempts VALUES ('s1','codex_proposal','now')")
            conn.execute("INSERT INTO execution_state VALUES ('s1',6)")
            conn.execute("INSERT INTO local_attempts VALUES (1,'s1','cross_examination',1,'failed')")
            conn.execute("INSERT INTO local_attempts VALUES (2,'s1','cross_examination',2,'succeeded')")
            conn.commit()
            conn.close()

            text = PlatformMetrics().render_prometheus(db)
            self.assertIn('ai_council_stage_duration_seconds_count{stage="cross_examination",provider="ollama",model="gemma4:12b"} 1', text)
            self.assertIn('ai_council_stage_retries_total{stage="cross_examination"} 1.0', text)
            self.assertIn('ai_council_findings_total{category="technical_risk",severity="critical"} 1.0', text)
            self.assertIn('ai_council_requirement_coverage_total{status="covered"} 1.0', text)
            self.assertIn('ai_council_requirement_coverage_total{status="unresolved"} 1.0', text)
            self.assertIn('ai_council_budget_utilization_ratio{budget="cloud_attempts"} 0.5', text)
            self.assertIn('ai_council_budget_utilization_ratio{budget="local_attempts"} 0.333333', text)
            self.assertIn('guardrail="citation_verbatim"', text)

    def test_preset_metrics_use_stage_labels_and_keep_quarantined_claims_separate(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "council.sqlite3"
            with sqlite3.connect(db) as conn:
                conn.executescript(
                    """
                    CREATE TABLE sessions (id TEXT, mode TEXT, status TEXT, local_model TEXT,
                                           codex_model TEXT, error TEXT, workflow_version INTEGER);
                    CREATE TABLE steps (session_id TEXT, stage TEXT, data TEXT);
                    CREATE TABLE local_attempts (stage TEXT, ordinal INTEGER);
                    INSERT INTO sessions VALUES ('s1','local','complete','gemma4:12b',NULL,NULL,5);
                    INSERT INTO sessions VALUES (
                        's2','local','failed','gemma4:12b',NULL,
                        'independent_proposals:0:independent-analyst: The Ollama stage time limit expired.',5
                    );
                    INSERT INTO local_attempts VALUES ('cross_examination:1:critical-reviewer',2);
                    INSERT INTO local_attempts VALUES ('cross_examination:2:devils-advocate',2);
                    INSERT INTO local_attempts VALUES ('cross_examination:2:devils-advocate',3);
                    """
                )
                conn.execute("INSERT INTO steps VALUES ('s1','cross_examination:1:critical-reviewer',?)", (
                    json.dumps({"provider": "ollama", "model": "gpt-oss:20b",
                                "rejected_findings": [{"summary": "PRIVATE CLAIM"}]}),
                ))
                conn.execute("INSERT INTO steps VALUES ('s1','revision:1:prompt-engineer',?)", (
                    json.dumps({"provider": "system", "seconds": 0}),
                ))
            conn.close()
            before = db.read_bytes()
            first = PlatformMetrics().render_prometheus(db)
            self.assertEqual(PlatformMetrics().render_prometheus(db), first)
            self.assertEqual(db.read_bytes(), before)
            self.assertIn('ai_council_stage_retries_total{stage="cross_examination"} 3.0', first)
            self.assertIn('ai_council_review_citation_rejections_total{stage="cross_examination",provider="ollama",model="gpt-oss:20b"} 1.0', first)
            self.assertIn('ai_council_guardrail_failures_total{model="gpt-oss:20b",stage="independent_proposals",guardrail="provider_timeout"} 1.0', first)
            self.assertNotIn('stage="revision"', first)
            self.assertNotIn("PRIVATE CLAIM", first)

    def test_structured_json_log_allowlists_fields(self):
        buf = io.StringIO()
        json_log(
            "info",
            "http_request_completed",
            request_id="req-123",
            entry_point="web",
            stream=buf,
            method="GET",
            route="/metrics",
            status_code=200,
            prompt="SECRET PROMPT MUST BE DROPPED",
            token="SECRET_TOKEN",
        )
        record = json.loads(buf.getvalue())
        self.assertEqual(record["request_id"], "req-123")
        self.assertEqual(record["entry_point"], "web")
        self.assertEqual(record["route"], "/metrics")
        self.assertNotIn("prompt", record)
        self.assertNotIn("token", record)


@unittest.skipUnless(_has_fastapi(), "FastAPI web dependencies not installed")
class PlatformASGIWrapperTests(unittest.TestCase):
    def _call_asgi(self, app, method: str, path: str, headers=()):
        messages = []

        async def run():
            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": method,
                "scheme": "http",
                "path": path,
                "raw_path": path.encode("ascii"),
                "query_string": b"",
                "headers": list(headers),
            }

            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(msg):
                messages.append(msg)

            await app(scope, receive, send)

        asyncio.run(run())
        start = next(m for m in messages if m["type"] == "http.response.start")
        body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
        return start["status"], dict(start.get("headers", ())), body

    def test_healthz_readyz_and_metrics_endpoints(self):
        import threading
        from observability.app import create_platform_app
        from observability.mock_ollama import create_server

        server = create_server("127.0.0.1", 0, ttft_ms=0, chunk_delay_ms=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                app = create_platform_app(
                    database=Path(tmp) / "council.sqlite3",
                    web_build=Path(tmp) / "missing-dist",
                    ollama_url=f"http://127.0.0.1:{port}",
                )
                status, headers, body = self._call_asgi(app, "GET", "/healthz")
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body)["status"], "ok")
                self.assertIn(b"x-request-id", headers)

                status, _, body = self._call_asgi(app, "GET", "/readyz")
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body)["status"], "ready")
                self.assertEqual(json.loads(body)["ollama_version"], "0.40.21-mock")

                status, headers, body = self._call_asgi(app, "GET", "/metrics")
                self.assertEqual(status, 200)
                self.assertIn(b"text/plain", headers[b"content-type"])
                self.assertIn(b"ai_council_local_routing_ratio", body)
        finally:
            server.shutdown()
            server.server_close()

    def test_readyz_degraded_when_ollama_unreachable(self):
        from observability.app import create_platform_app

        with tempfile.TemporaryDirectory() as tmp:
            app = create_platform_app(
                database=Path(tmp) / "council.sqlite3",
                web_build=Path(tmp) / "missing-dist",
                ollama_url="http://127.0.0.1:1",
            )
            status, _, body = self._call_asgi(app, "GET", "/readyz")
            self.assertEqual(status, 503)
            self.assertEqual(json.loads(body)["status"], "degraded")
