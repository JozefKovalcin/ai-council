import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fastapi.testclient import TestClient

from ai_council.benchmark_dataset import load_quality_suite
from ai_council.providers import Generation, ProviderError, ProviderHealth
from ai_council.web import create_app
from ai_council.workload import local_workload


ORIGIN = "http://127.0.0.1:8765"
HEADERS = {"Origin": ORIGIN}


def _ollama_factory(model="", **_kwargs):
    fixture = {item.id: item for item in load_quality_suite()}["requirement-extraction"]
    valid = json.dumps({
        "ids": list(fixture.expected_ids),
        "answer": fixture.expected_answer["en"] if fixture.expected_answer else "Valid answer.",
    })

    class FakeOllama:
        def health(self):
            return ProviderHealth("0.40.21", True)

        def models(self):
            return [{"name": "gemma4:12b", "size": 8_100_000_000, "details": {"parameter_size": "12B"}}]

        def running_models(self):
            return []

        def generate(self, _prompt, **_gen_kwargs):
            return Generation(valid, model or "gemma4:12b", {"eval_count": 16})

    return FakeOllama()


class BenchmarkAndDiagnosticsApiTests(unittest.TestCase):
    def test_benchmark_endpoints_enforce_origin_blindness_and_workload_lock(self):
        root = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        database = root / "council.sqlite3"
        app = create_app(
            database,
            ollama=_ollama_factory,
            cloud_health={p: (lambda: ProviderHealth("1.0.0", True)) for p in ("codex", "claude", "gemini", "kimi")},
        )
        with TestClient(app, base_url=ORIGIN) as client:
            suite = client.get("/api/benchmarks/suite")
            self.assertEqual(suite.status_code, 200, suite.text)
            self.assertEqual(len(suite.json()["fixtures"]), 12)

            # Cross-origin mutation rejected.
            bad = client.post(
                "/api/benchmarks/comparisons",
                headers={"Origin": "http://evil.example"},
                json={"fixture_id": "requirement-extraction", "locale": "en", "local_model": "gemma4:12b"},
            )
            self.assertEqual(bad.status_code, 403)

            # Invalid fixture rejected.
            invalid = client.post(
                "/api/benchmarks/comparisons",
                headers=HEADERS,
                json={"fixture_id": "nonexistent", "locale": "en", "local_model": "gemma4:12b"},
            )
            self.assertEqual(invalid.status_code, 422)

            created = client.post(
                "/api/benchmarks/comparisons",
                headers=HEADERS,
                json={"fixture_id": "requirement-extraction", "locale": "en", "local_model": "gemma4:12b"},
            )
            self.assertEqual(created.status_code, 201, created.text)
            comp = created.json()
            comp_id = comp["id"]
            self.assertFalse(comp["revealed"])

            # Unknown ID returns 404.
            missing = client.get(f"/api/benchmarks/comparisons/{'0' * 32}")
            self.assertEqual(missing.status_code, 404)

            # Workload lock conflict returns 409.
            with local_workload(database.with_suffix(".lock")):
                busy = client.post(f"/api/benchmarks/comparisons/{comp_id}/run-local", headers=HEADERS)
                self.assertEqual(busy.status_code, 409)

            ran = client.post(f"/api/benchmarks/comparisons/{comp_id}/run-local", headers=HEADERS)
            self.assertEqual(ran.status_code, 200, ran.text)
            ran_data = ran.json()
            self.assertFalse(ran_data["revealed"])
            done_candidate = next(c for c in ran_data["blinded_candidates"] if c["status"] == "completed")
            self.assertNotIn("arm", done_candidate)
            self.assertTrue(done_candidate["deterministic_pass"])

            scored = client.post(
                f"/api/benchmarks/comparisons/{comp_id}/human-scores",
                headers=HEADERS,
                json={
                    "blind_label": done_candidate["blind_label"],
                    "clarity": 5, "completeness": 4, "accuracy": 5,
                    "notes": "Strong output.", "preferred": True,
                },
            )
            self.assertEqual(scored.status_code, 200, scored.text)

            revealed = client.post(f"/api/benchmarks/comparisons/{comp_id}/reveal", headers=HEADERS)
            self.assertEqual(revealed.status_code, 200, revealed.text)
            rev_data = revealed.json()
            self.assertTrue(rev_data["revealed"])
            arm_e = next(c for c in rev_data["blinded_candidates"] if c["arm"] == "E")
            self.assertEqual(arm_e["local_calls"], 1)
            self.assertEqual(arm_e["cloud_calls"], 0)
            self.assertEqual(arm_e["model_label"], "gemma4:12b")

    def test_diagnostics_endpoint_is_redacted_and_handles_unavailable_ollama(self):
        root = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        database = root / "council.sqlite3"
        app = create_app(
            database,
            ollama=_ollama_factory,
            cloud_health={p: (lambda: ProviderHealth("1.0.0", True)) for p in ("codex", "claude", "gemini", "kimi")},
        )
        with TestClient(app, base_url=ORIGIN) as client:
            blocked = client.get("/api/diagnostics", headers={"Sec-Fetch-Site": "cross-site"})
            self.assertEqual(blocked.status_code, 403)

            res = client.get("/api/diagnostics")
            self.assertEqual(res.status_code, 200, res.text)
            data = res.json()
            self.assertEqual(data["app"]["database_name"], "council.sqlite3")
            self.assertTrue(data["security"]["loopback_only"])
            self.assertTrue(data["security"]["api_keys_stripped"])
            self.assertTrue(data["security"]["cloud_consent_required"])
            self.assertFalse(data["security"]["auto_execute_prompts"])
            self.assertEqual(len(data["providers"]), 5)
            self.assertEqual(len(data["capabilities"]["workflow_templates"]), 7)
            self.assertNotIn(str(root), res.text)

        def offline_ollama(model="", **_kwargs):
            class Offline:
                def models(self):
                    raise ProviderError("Offline", code="provider_unavailable")
            return Offline()

        offline_app = create_app(
            database,
            ollama=offline_ollama,
            cloud_health={p: (lambda: ProviderHealth("1.0.0", True)) for p in ("codex", "claude", "gemini", "kimi")},
        )
        with TestClient(offline_app, base_url=ORIGIN) as client:
            res = client.get("/api/diagnostics")
            self.assertEqual(res.status_code, 200, res.text)
            data = res.json()
            ollama_status = next(p["status"] for p in data["providers"] if p["id"] == "ollama")
            self.assertEqual(ollama_status, "provider_unavailable")
            self.assertEqual(data["models"]["installed_count"], 0)


if __name__ == "__main__":
    unittest.main()
