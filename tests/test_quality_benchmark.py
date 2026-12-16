import json
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from ai_council.providers import Generation, Ollama, ProviderError, ProviderHealth
from ai_council.quality_benchmark import quality_benchmark
from ai_council.workload import WorkloadBusy


MODEL = "fixture:a"
SECOND_MODEL = "fixture:b"
CASE = "logical-reasoning"


class SimulatedOllama:
    def __init__(self):
        self.lock_held = False
        self.calls = []
        self.inventory = [
            {"name": MODEL, "digest": "fixture-digest", "details": {"quantization_level": "test-q"}},
            {"name": SECOND_MODEL},
        ]
        self.inference_count = 0
        self.loaded = []
        self.expire_after_generation = False
        self.fail_at = None
        self.fail_cleanup = False
        self.fail_health = False
        self.supply_token_counts = True
        self.raw_answer = '{"ids":["LR-ONE","LR-THREE"],"answer":"Both pass recovery and satisfy the signed or offline rule."}'

    @contextmanager
    def workload(self):
        self.lock_held = True
        try:
            yield
        finally:
            self.lock_held = False

    def client(self, model="", timeout=120, *, context=8192):
        service = self

        class Client:
            max_prompt_bytes = context - 2700

            def health(self):
                if service.fail_health:
                    raise ProviderError("unnecessary diagnostic", code="unreachable")
                return ProviderHealth(version="simulated")

            def models(self):
                return service.inventory

            def running_models(self):
                return list(service.loaded)

            def generate(self, prompt, *, on_text, options, keep_alive):
                if not service.lock_held:
                    raise AssertionError("Generation must hold the workload lock")
                if service.loaded and service.loaded[0]["name"] != model:
                    raise AssertionError("A different model remained loaded")
                if options != {"temperature": 0.0, "seed": 42} or keep_alive != 120:
                    raise AssertionError("Generation settings must stay consistent across comparable trials")
                service.calls.append(("generation", model, prompt))
                service.inference_count += 1
                service.loaded = [] if service.expire_after_generation else [
                    {"name": model, "context_length": context, "size": 6 << 30, "size_vram": 6 << 30}
                ]
                if service.inference_count == service.fail_at:
                    raise ProviderError("unnecessary diagnostic", code="timeout")
                usage = {
                    "load_duration": 30_000_000, "total_duration": 400_000_000,
                    "first_token_ms": 70, "first_response_token_ms": 81,
                    "prompt_eval_duration": 100_000_000, "eval_duration": 300_000_000,
                }
                if service.supply_token_counts:
                    usage.update(prompt_eval_count=345, eval_count=23)
                return Generation(service.raw_answer, model, usage)

            def unload(self):
                service.calls.append(("unload", model, None))
                if service.fail_cleanup:
                    raise ProviderError("unnecessary diagnostic", code="unload_rejected")
                service.loaded.clear()

        return Client()


class QualityBenchmarkTests(unittest.TestCase):
    def run_simulation(self, service, *, models=None, fixture_ids=None, **options):
        with (
            patch("ai_council.quality_benchmark.local_workload", side_effect=service.workload),
            patch("ai_council.quality_benchmark.Ollama", side_effect=service.client),
        ):
            return quality_benchmark(
                models or [MODEL], 8192, 20, fixture_ids=fixture_ids or [CASE], locales=["en"], **options,
            )

    def test_runs_cold_and_warm_sequentially_with_inference_measurements(self):
        service = SimulatedOllama()
        report = self.run_simulation(service, models=[MODEL, SECOND_MODEL], warm=True)

        self.assertTrue(report["complete"])
        self.assertEqual(report["engine_version"], "simulated")
        self.assertEqual(report["models"][MODEL], {"digest": "fixture-digest", "quantization": "test-q"})
        self.assertEqual(report["models"][SECOND_MODEL], {"digest": None, "quantization": None})
        self.assertEqual(report["cloud_attempts"], 0)
        self.assertIsNone(report["peak_dedicated_vram_bytes"])
        self.assertIsNone(report["peak_system_ram_bytes"])
        self.assertIsNone(report["peak_gpu_utilization_percent"])
        self.assertIsNone(report["driver"])
        self.assertEqual(
            [(action, model) for action, model, _ in service.calls],
            [(action, model) for model in (MODEL, SECOND_MODEL) for action in ("generation", "generation", "unload")],
        )
        self.assertEqual(service.loaded, [])
        runs = report["runs"]
        self.assertEqual({("cold", MODEL), ("warm", MODEL), ("cold", SECOND_MODEL), ("warm", SECOND_MODEL)},
                         {(run["state"], run["model"]) for run in runs})
        self.assertEqual(len({run["trial_id"] for run in runs}), 4)
        self.assertEqual(len({run["prompt_sha256"] for run in runs}), 1)
        for trial in runs:
            self.assertEqual(trial["status"], "ok")
            self.assertEqual(trial["input_tokens"], 345)
            self.assertEqual(trial["output_tokens"], 23)
            self.assertIsNone(trial["cached_input_tokens"])
            self.assertEqual(trial["prompt_tokens_per_second"], 3450)
            self.assertEqual(trial["actual_context"], 8192)
            self.assertEqual(trial["residency"], "gpu")
            self.assertEqual(trial["first_token_ms"], 70)
            self.assertEqual(trial["first_response_token_ms"], 81)
            self.assertEqual(trial["human_review"], "pending")
            self.assertTrue(trial["score"]["deterministic_pass"])

    def test_separates_successful_generation_from_quality_and_unknown_usage(self):
        service = SimulatedOllama()
        service.raw_answer = "Not JSON."
        service.supply_token_counts = False
        report = self.run_simulation(service)
        self.assertTrue(report["complete"])
        trial, = report["runs"]
        self.assertFalse(trial["score"]["deterministic_pass"])
        self.assertIsNone(trial["input_tokens"])
        self.assertIsNone(trial["output_tokens"])
        self.assertIsNone(trial["prompt_tokens_per_second"])

    def test_skips_warm_trial_when_residency_is_missing(self):
        service = SimulatedOllama()
        service.expire_after_generation = True
        report = self.run_simulation(service, warm=True)
        self.assertFalse(report["complete"])
        cold, warm = report["runs"]
        self.assertEqual(cold["status"], "ok")
        self.assertEqual(cold["residency"], "unknown")
        self.assertEqual(warm["reason"], "warm_residency_not_confirmed")
        self.assertEqual(service.inference_count, 1)

    def test_over_budget_prompt_skips_both_attempts(self):
        service = SimulatedOllama()
        report = self.run_simulation(service, fixture_ids=["long-context"], distractor_rows=200, warm=True)
        self.assertFalse(report["complete"])
        for trial in report["runs"]:
            self.assertGreater(trial["prompt_bytes"], trial["adapter_prompt_byte_limit"])
            self.assertEqual(trial["reason"], "prompt_exceeds_adapter_byte_limit")
            self.assertNotIn("input_tokens", trial)
        self.assertEqual(service.calls, [])

    def test_preflight_failure_marks_trials_skipped_without_diagnostics(self):
        service = SimulatedOllama()
        service.fail_health = True
        report = self.run_simulation(service, warm=True)
        self.assertEqual(report["abort_reason"], "ollama_preflight_failed")
        self.assertEqual(report["provider_error_code"], "unreachable")
        self.assertEqual([run["status"] for run in report["runs"]], ["skipped", "skipped"])
        self.assertNotIn("unnecessary diagnostic", json.dumps(report))
        self.assertEqual(service.calls, [])

    def test_preserves_an_already_loaded_model(self):
        service = SimulatedOllama()
        service.loaded = [{"name": "unrelated:local"}]
        report = self.run_simulation(service, warm=True)
        self.assertEqual(report["abort_reason"], "ollama_model_already_loaded")
        self.assertEqual([run["status"] for run in report["runs"]], ["skipped", "skipped"])
        self.assertEqual(service.loaded, [{"name": "unrelated:local"}])
        self.assertEqual(service.calls, [])

    def test_cleanup_failure_blocks_next_pair_and_leaves_prior_result_readable(self):
        service = SimulatedOllama()
        service.fail_cleanup = True
        report = self.run_simulation(service, models=[MODEL, SECOND_MODEL])
        self.assertFalse(report["complete"])
        self.assertEqual(report["abort_reason"], "ollama_cleanup_failed")
        first, second = report["runs"]
        self.assertEqual(first["status"], "ok")
        self.assertEqual(first["cleanup_error_code"], "unload_rejected")
        self.assertEqual(second["status"], "skipped")
        self.assertEqual(service.inference_count, 1)

    def test_generation_failure_skips_warm_and_next_pair_uses_a_clean_daemon(self):
        service = SimulatedOllama()
        service.fail_at = 1
        report = self.run_simulation(service, models=[MODEL, SECOND_MODEL], warm=True)
        cold, warm, next_cold, next_warm = report["runs"]
        self.assertEqual(cold["provider_error_code"], "timeout")
        self.assertEqual(warm["reason"], "cold_trial_failed")
        self.assertEqual((next_cold["status"], next_warm["status"]), ("ok", "ok"))
        self.assertEqual([action for action, _, _ in service.calls],
                         ["generation", "unload", "generation", "generation", "unload"])
        self.assertFalse(report["complete"])

    def test_missing_local_model_is_skipped(self):
        service = SimulatedOllama()
        report = self.run_simulation(service, models=["missing:test"], warm=True)
        self.assertEqual(service.calls, [])
        self.assertEqual([run["reason"] for run in report["runs"]],
                         ["model_not_available_locally", "model_not_available_locally"])

    def test_workload_contention_and_unguarded_32k_prevent_provider_creation(self):
        with patch("ai_council.quality_benchmark.Ollama") as provider:
            with self.assertRaises(ValueError):
                quality_benchmark([MODEL], 32768, 20)
            with (
                patch("ai_council.quality_benchmark.local_workload", side_effect=WorkloadBusy("busy")),
                self.assertRaises(WorkloadBusy),
            ):
                quality_benchmark([MODEL], 8192, 20)
            provider.assert_not_called()

    def test_sends_streaming_quality_prompt_through_current_adapter(self):
        state = []
        requests = []
        service = SimulatedOllama()

        def fake_transport(method, path, payload=None, *, on_text=None):
            if (method, path) == ("GET", "/api/version"):
                return {"version": "simulated"}
            if (method, path) == ("GET", "/api/tags"):
                return {"models": service.inventory}
            if (method, path) == ("GET", "/api/ps"):
                return {"models": state.copy()}
            if (method, path) == ("POST", "/api/generate"):
                requests.append(payload)
                if "prompt" not in payload:
                    state.clear()
                    return {"done": True}
                state.append({"name": MODEL, "context_length": 8192})
                self.assertIsNotNone(on_text)
                return {
                    "done": True, "model": MODEL, "response": service.raw_answer,
                    "prompt_eval_count": 220, "prompt_eval_cached_count": 40,
                }
            self.fail(f"Unexpected synthetic transport request {method} {path}")

        with (
            patch("ai_council.quality_benchmark.local_workload", side_effect=service.workload),
            patch.object(Ollama, "_request", side_effect=fake_transport),
        ):
            report = quality_benchmark([MODEL], 8192, 20, fixture_ids=[CASE], locales=["sk"])
        self.assertTrue(report["complete"])
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0]["model"], f"{MODEL}:local")
        self.assertTrue(requests[0]["stream"])
        self.assertFalse(requests[0]["truncate"])
        self.assertNotIn("format", requests[0])
        self.assertEqual(requests[1]["keep_alive"], 0)
        self.assertEqual(report["runs"][0]["input_tokens"], 220)
        self.assertEqual(report["runs"][0]["cached_input_tokens"], 40)
