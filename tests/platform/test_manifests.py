"""Structural consistency checks across Grafana, Prometheus, Compose, K8s, CI, and OpenTofu."""

from __future__ import annotations

import json
from pathlib import Path
import re
import unittest

from observability.metrics import PlatformMetrics


REPO_ROOT = Path(__file__).resolve().parents[2]


class ManifestConsistencyTests(unittest.TestCase):
    def test_grafana_dashboard_metrics_match_exported_names(self):
        dashboard_path = REPO_ROOT / "observability" / "grafana" / "dashboards" / "ai-council-platform.json"
        dashboard = json.loads(dashboard_path.read_text(encoding="utf-8"))
        self.assertEqual(dashboard["uid"], "ai-council-platform")
        panels = dashboard["panels"]
        self.assertGreaterEqual(len(panels), 15)

        exported_text = PlatformMetrics().render_prometheus()
        # Strip _bucket/_sum/_count suffixes when comparing against exported base metric families.
        known_metrics = {
            "ai_council_ttft_seconds",
            "ai_council_tokens_per_second",
            "ai_council_last_tokens_per_second",
            "ai_council_stage_duration_seconds",
            "ai_council_stage_executions_total",
            "ai_council_guardrail_failures_total",
            "ai_council_guardrail_failure_ratio",
            "ai_council_stage_retries_total",
            "ai_council_routing_calls_total",
            "ai_council_local_routing_ratio",
            "ai_council_tokens_total",
            "ai_council_estimated_cost_usd_total",
            "ai_council_budget_utilization_ratio",
            "ai_council_sessions_total",
            "ai_council_findings_total",
            "ai_council_requirement_coverage_total",
            "ai_council_http_requests_total",
            "ai_council_http_request_duration_seconds",
        }
        self.assertIn("ai_council_local_routing_ratio", exported_text)

        metric_re = re.compile(r"\b(ai_council_[a-z0-9_]+)\b")
        referenced = set()
        for panel in panels:
            for target in panel.get("targets", []):
                expr = target.get("expr", "")
                for match in metric_re.findall(expr):
                    base = re.sub(r"_(bucket|sum|count)$", "", match)
                    referenced.add(base)

        unknown = referenced - known_metrics
        self.assertFalse(unknown, f"Dashboard references unknown metrics: {sorted(unknown)}")

    def test_required_platform_files_exist(self):
        required = [
            "Dockerfile",
            ".dockerignore",
            "requirements-platform.txt",
            "docker-compose.yml",
            "docker-compose.ollama.yml",
            "observability/prometheus.yml",
            "observability/alerts.yml",
            "observability/grafana/provisioning/datasources/prometheus.yml",
            "observability/grafana/provisioning/dashboards/dashboards.yml",
            "observability/grafana/dashboards/ai-council-platform.json",
            "evals/golden_dataset.jsonl",
            "evals/run_evals.py",
            "evals/README.md",
            ".github/workflows/evals.yml",
            "deploy/k8s/base/kustomization.yaml",
            "deploy/k8s/base/deployment.yaml",
            "deploy/k8s/base/pvc.yaml",
            "deploy/k8s/base/networkpolicy.yaml",
            "deploy/k8s/overlays/local/kustomization.yaml",
            "deploy/k8s/overlays/production/kustomization.yaml",
            "deploy/k8s/README.md",
            "infra/opentofu/versions.tf",
            "infra/opentofu/variables.tf",
            "infra/opentofu/main.tf",
            "infra/opentofu/outputs.tf",
            "infra/opentofu/terraform.tfvars.example",
            "infra/opentofu/README.md",
            "docs/PLATFORM.md",
            "docs/runbooks/guardrail-failure-rate.md",
            "docs/runbooks/pipeline-latency-slo.md",
            "docs/runbooks/provider-unavailable.md",
        ]
        missing = [rel for rel in required if not (REPO_ROOT / rel).is_file()]
        self.assertEqual(missing, [], f"Missing platform files: {missing}")

    def test_opentofu_uses_non_legacy_resources(self):
        tf_main = (REPO_ROOT / "infra" / "opentofu" / "main.tf").read_text(encoding="utf-8")
        self.assertIn("kubernetes_namespace_v1", tf_main)
        self.assertIn("kubernetes_resource_quota_v1", tf_main)
        self.assertIn("kubernetes_network_policy_v1", tf_main)
        self.assertIn("helm_release", tf_main)
        self.assertIn("pod-security.kubernetes.io/enforce", tf_main)
