from hashlib import sha256
import json
import unittest
from unittest.mock import patch

from ai_council.benchmark import benchmark
from ai_council.providers import Generation, ProviderError, ProviderHealth


class FakeOllama:
    def __init__(self, loaded=None, status_by_context=None, fail_at=None, fail_cleanup=False, text=None, *,
                 version="0.40.21", inventory=()):
        self.loaded = list(loaded or [])
        self.status_by_context = status_by_context or {}
        self.fail_at = fail_at
        self.fail_cleanup = fail_cleanup
        self.text = text if text is not None else '{"requirements": ["audit_log", "csv_export", "read_only"]}'
        self.calls = []
        self.payloads = []
        self.version = version
        self.inventory = inventory

    def client(self, model="", timeout=120, context=8192):
        backend = self

        class Client:
            def health(self):
                if isinstance(backend.version, Exception):
                    raise backend.version
                return ProviderHealth(backend.version)

            def models(self):
                if isinstance(backend.inventory, Exception):
                    raise backend.inventory
                return list(backend.inventory)

            def running_models(self):
                return list(backend.loaded)

            def generate(self, prompt, *, format_schema):
                if backend.loaded:
                    raise AssertionError("Models must be unloaded between runs")
                backend.calls.append(("generate", model, context))
                backend.payloads.append((prompt, format_schema))
                backend.loaded.append({
                    "name": model, "context_length": context,
                    **backend.status_by_context.get(context, {"size": 6 << 30, "size_vram": 6 << 30}),
                })
                if context == backend.fail_at:
                    raise ProviderError("Test generation failure")
                return Generation(
                    backend.text,
                    model,
                    {"load_duration": 250_000_000, "prompt_eval_count": 40,
                     "prompt_eval_duration": 10_000_000, "eval_count": 20,
                     "eval_duration": 500_000_000, "total_duration": 760_000_000, "first_token_ms": 280},
                )

            def unload(self):
                backend.calls.append(("unload", model, context))
                if backend.fail_cleanup:
                    raise ProviderError("Test unload failure")
                backend.loaded.clear()

        return Client()


class BenchmarkTests(unittest.TestCase):
    def run_benchmark(self, backend, models, contexts, **options):
        with patch("ai_council.benchmark.Ollama", side_effect=backend.client):
            return benchmark(models, contexts, 30, **options)

    def test_runs_model_context_pairs_sequentially_and_reports_rates(self):
        backend = FakeOllama()
        result = self.run_benchmark(backend, ["local:a", "local:b"], [4096, 8192])
        self.assertTrue(result["complete"])
        self.assertEqual(len(result["runs"]), 4)
        self.assertEqual(
            backend.calls,
            [(action, model, context) for model in ("local:a", "local:b")
             for context in (4096, 8192) for action in ("generate", "unload")],
        )
        first = result["runs"][0]
        self.assertEqual(first["requested_context"], 4096)
        self.assertEqual(first["actual_context"], 4096)
        self.assertEqual(first["residency"], "gpu")
        self.assertEqual(first["load_ms"], 250)
        self.assertEqual(first["prompt_tokens_per_second"], 4000)
        self.assertEqual(first["generation_tokens_per_second"], 40)
        self.assertTrue(first["schema_valid"])
        self.assertTrue(first["requirements_match"])

    def test_records_distinct_run_ids_and_stable_trial_ids_in_report_order(self):
        contexts = [32768, 4096, 4096]
        first = self.run_benchmark(FakeOllama(), ["local:a", "local:a", "local:b"], contexts)
        second = self.run_benchmark(FakeOllama(), ["local:a", "local:b"], contexts)
        self.assertRegex(first["run_id"], r"^[0-9a-f]{32}$")
        self.assertNotEqual(first["run_id"], second["run_id"])
        self.assertEqual([row["trial_id"] for row in first["runs"]], [
            f"{first['run_id']}-{index:04d}" for index in range(1, 5)
        ])
        self.assertEqual([row["status"] for row in first["runs"]], ["ok", "skipped", "ok", "skipped"])

    def test_hashes_actual_inputs_and_allowlists_observed_metadata(self):
        digest = "a" * 64
        backend = FakeOllama(
            status_by_context={4096: {"size": 6 << 30, "size_vram": 6 << 30, "digest": digest}},
            inventory=[
                {"name": "local:a", "digest": f"sha256:{digest.upper()}", "private": "omit",
                 "details": {"quantization_level": "Q4_K_M", "private": "omit"}},
                {"name": "local:unselected", "digest": "b" * 64},
            ],
        )
        report = self.run_benchmark(backend, ["local:a"], [4096])
        prompt, schema = backend.payloads[0]
        self.assertEqual(report["engine_version"], "0.40.21")
        self.assertEqual(report["prompt_sha256"], sha256(prompt.encode("utf-8")).hexdigest())
        self.assertEqual(report["schema_sha256"], sha256(json.dumps(schema).encode("utf-8")).hexdigest())
        self.assertEqual(report["models"], {"local:a": {"digest": digest, "quantization": "Q4_K_M"}})
        self.assertEqual(report["runs"][0]["model_digest"], digest)
        self.assertEqual(report["runs"][0]["model_quantization"], "Q4_K_M")

    def test_missing_metadata_is_unknown_and_does_not_stop_inference(self):
        error = ProviderError("Provider metadata unavailable")
        backend = FakeOllama(version=error, inventory=error)
        report = self.run_benchmark(backend, ["local:a"], [4096])
        self.assertTrue(report["complete"])
        self.assertIsNone(report["engine_version"])
        self.assertEqual(report["models"], {})
        self.assertIsNone(report["runs"][0]["model_digest"])
        self.assertIsNone(report["runs"][0]["model_quantization"])

    def test_does_not_copy_inventory_quantization_to_a_different_resident_digest(self):
        digest = "a" * 64
        backend = FakeOllama(
            version="diagnostic\n",
            status_by_context={4096: {"size": 6 << 30, "size_vram": 6 << 30, "digest": digest}},
            inventory=[{"name": "local:a", "digest": "b" * 64, "details": {"quantization_level": "Q4_K_M"}}],
        )
        report = self.run_benchmark(backend, ["local:a"], [4096])
        self.assertTrue(report["complete"])
        self.assertIsNone(report["engine_version"])
        self.assertEqual(report["runs"][0]["model_digest"], digest)
        self.assertIsNone(report["runs"][0]["model_quantization"])

    def test_preserves_an_already_loaded_model(self):
        backend = FakeOllama(loaded=[{"name": "another:latest"}])
        result = self.run_benchmark(backend, ["local:a"], [4096])
        self.assertFalse(result["complete"])
        self.assertIn("already loaded", result["error"])
        self.assertEqual(backend.calls, [])
        self.assertEqual(backend.loaded, [{"name": "another:latest"}])

    def test_cleans_up_on_inference_failure_and_preserves_partial_results(self):
        backend = FakeOllama(fail_at=8192)
        result = self.run_benchmark(backend, ["local:a"], [4096, 8192])
        self.assertFalse(result["complete"])
        self.assertEqual([run["status"] for run in result["runs"]], ["ok", "failed"])
        self.assertEqual(backend.loaded, [])

    def test_stops_on_cleanup_failure(self):
        backend = FakeOllama(fail_cleanup=True)
        result = self.run_benchmark(backend, ["local:a"], [4096, 8192])
        self.assertFalse(result["complete"])
        self.assertIn("unload", result["error"])
        self.assertEqual(len(result["runs"]), 1)

    def test_reports_offload_and_declines_32k_without_confirmed_headroom(self):
        backend = FakeOllama(status_by_context={16384: {"size": 9 << 30, "size_vram": 8 << 30}})
        result = self.run_benchmark(
            backend, ["local:a"], [8192, 16384, 32768], vram_capacity_bytes=16 << 30,
        )
        self.assertEqual([run["status"] for run in result["runs"]], ["ok", "ok", "skipped"])
        self.assertEqual(result["runs"][1]["residency"], "split")
        self.assertNotIn(("generate", "local:a", 32768), backend.calls)

    def test_allows_32k_when_lower_tiers_fit_and_capacity_is_known(self):
        backend = FakeOllama()
        result = self.run_benchmark(
            backend, ["local:a"], [8192, 16384, 32768], vram_capacity_bytes=16 << 30,
        )
        self.assertEqual([run["status"] for run in result["runs"]], ["ok", "ok", "ok"])

    def test_unguarded_32k_only_benchmark_never_creates_a_provider(self):
        with patch("ai_council.benchmark.Ollama") as provider:
            result = benchmark(["local:a"], [32768], 30)
        provider.assert_not_called()
        self.assertEqual(result["runs"][0]["status"], "skipped")
        self.assertIsNone(result["engine_version"])

    def test_distinguishes_valid_json_from_correct_requirements(self):
        examples = [
            ('{"requirements": ["theme", "csv_export", "read_only"]}', True),
            ('{"requirements": [{}]}', False),
            ("unstructured response", False),
        ]
        for text, schema_valid in examples:
            with self.subTest(text=text):
                result = self.run_benchmark(FakeOllama(text=text), ["local:a"], [4096])
                self.assertEqual(result["runs"][0]["schema_valid"], schema_valid)
                self.assertFalse(result["runs"][0]["requirements_match"])
