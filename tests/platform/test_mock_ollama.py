"""Tests for the standalone mock Ollama HTTP server and full 6-stage integration."""

from __future__ import annotations

import threading
import unittest

from ai_council.providers import ProviderError
from ai_council.workflow import LATEST_WORKFLOW, PROBLEM_SOLVING_WORKFLOW, run_council
from observability.app import make_instrumented_ollama
from observability.metrics import PlatformMetrics, classify_guardrail_error
from observability.mock_ollama import MOCK_VERSION, create_server


class MockOllamaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = create_server("127.0.0.1", 0, ttft_ms=0, chunk_delay_ms=0)
        cls.port = cls.server.server_address[1]
        cls.url = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_discovery_and_capabilities(self):
        metrics = PlatformMetrics()
        cls = make_instrumented_ollama(self.url, metrics)
        provider = cls(model="gemma4:12b", timeout=10)
        self.assertEqual(provider.health().version, MOCK_VERSION)
        names = {item["name"] for item in provider.models()}
        self.assertIn("gemma4:12b", names)
        self.assertIn("mock-guardrail-fail:demo", names)
        caps = provider.capabilities()
        self.assertEqual(caps.context_limit, 32768)
        self.assertTrue(caps.streaming_text)

    def test_full_six_stage_master_prompt_and_problem_solving(self):
        metrics = PlatformMetrics()
        cls = make_instrumented_ollama(self.url, metrics)
        for model, wf in (("gemma4:12b", LATEST_WORKFLOW), ("gpt-oss:20b", PROBLEM_SOLVING_WORKFLOW)):
            result = run_council(
                "Build a deterministic CSV validator that preserves source files read-only.",
                cls(model=model, timeout=15),
                workflow_version=wf,
            )
            self.assertEqual(len(result["steps"]), 6)
            self.assertEqual(result["final_verification"]["status"], "covered")

        prom = metrics.render_prometheus()
        self.assertIn('ai_council_ttft_seconds_count{provider="ollama",model="gemma4:12b",source="live"}', prom)
        self.assertIn('ai_council_last_tokens_per_second{provider="ollama",model="gpt-oss:20b"}', prom)

    def test_mock_guardrail_fail_triggers_citation_verbatim(self):
        metrics = PlatformMetrics()
        cls = make_instrumented_ollama(self.url, metrics)
        with self.assertRaises(ProviderError) as ctx:
            run_council(
                "Design a strict read-only CSV validator.",
                cls(model="mock-guardrail-fail:demo", timeout=15),
                workflow_version=LATEST_WORKFLOW,
            )
        self.assertEqual(ctx.exception.stage, "cross_examination")
        self.assertEqual(classify_guardrail_error(str(ctx.exception)), "citation_verbatim")
