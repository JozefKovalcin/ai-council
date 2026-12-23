"""Tests for the automated LLM evals regression gate."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from evals.run_evals import main, render_markdown_report, run_evals


class EvalsGateTests(unittest.TestCase):
    def test_default_evals_pass_all_gates(self):
        report = run_evals()
        self.assertTrue(report["gate_passed"], render_markdown_report(report))
        self.assertEqual(report["failed"], 0)
        self.assertEqual(report["guardrail_pass_rate"], 1.0)
        self.assertEqual(report["pipeline_pass_rate"], 1.0)
        self.assertGreaterEqual(report["total"], 46)
        preset = next(case for case in report["cases"] if case["id"] == "pipe-04-local-only-v5")
        self.assertTrue(preset["passed"], preset["detail"])
        self.assertIn("local_calls=8, blind_proposals=True, cloud_free=True", preset["detail"])

    def test_cli_writes_json_and_markdown_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            json_out = Path(tmp) / "report.json"
            md_out = Path(tmp) / "report.md"
            rc = main(["--json-out", str(json_out), "--markdown-out", str(md_out)])
            self.assertEqual(rc, 0)
            payload = json.loads(json_out.read_text(encoding="utf-8"))
            self.assertTrue(payload["gate_passed"])
            self.assertIn("PASS", md_out.read_text(encoding="utf-8"))

    def test_regression_gate_fails_on_broken_case(self):
        with tempfile.TemporaryDirectory() as tmp:
            broken = Path(tmp) / "broken.jsonl"
            broken.write_text(
                json.dumps({
                    "id": "broken-01",
                    "category": "citation_guard",
                    "task": "Keep inputs unchanged.",
                    "requirements": [],
                    "sources": ["task"],
                    "raw": '{"findings":[]}',
                    "expect_pass": False,
                    "expect_guardrail": "citation_verbatim",
                }) + "\n",
                encoding="utf-8",
            )
            rc = main(["--dataset", str(broken)])
            self.assertEqual(rc, 1)
