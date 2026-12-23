import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from ai_council.benchmark_dataset import load_quality_suite
from ai_council.benchmark_eval import BenchmarkStore
from ai_council.providers import Generation, ProviderError


class BenchmarkEvalTests(unittest.TestCase):
    def _fixture(self, fixture_id="requirement-extraction"):
        return {item.id: item for item in load_quality_suite()}[fixture_id]

    def test_suite_summary_and_blind_comparison_lifecycle(self):
        root = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        database = root / "council.sqlite3"
        fixture = self._fixture("requirement-extraction")
        valid_output = json.dumps({
            "ids": list(fixture.expected_ids),
            "answer": fixture.expected_answer["en"] if fixture.expected_answer else "Complete answer.",
        })

        def ollama(model="", **_kwargs):
            class FakeOllama:
                def generate(self, prompt, **_gen_kwargs):
                    self.last_prompt = prompt
                    return Generation(valid_output, model or "gemma4:12b", {"eval_count": 20})
            return FakeOllama()

        store = BenchmarkStore(database, ollama=ollama)
        suite = store.suite_summary()
        self.assertEqual(suite["version"], "quality-v1")
        self.assertEqual(len(suite["fixtures"]), 12)
        self.assertEqual([arm["arm"] for arm in suite["arms"]], ["A", "B", "C", "D", "E"])
        self.assertTrue(suite["hardware_baselines"])
        self.assertIn("RX 9070 XT", suite["hardware_disclaimer"])

        created = store.create_comparison(
            fixture_id="requirement-extraction",
            locale="en",
            local_model="gemma4:12b",
            cloud_provider="codex",
            context=8192,
        )
        self.assertFalse(created["revealed"])
        self.assertFalse(database.exists(), "Sidecar benchmark store must not touch council.sqlite3")
        self.assertTrue(store.db_path.is_file())

        # Arms A-D must start pending_authorization; Arm E starts pending.
        statuses = {row["arm"]: row["status"] for row in created["arm_matrix"]}
        self.assertEqual(statuses, {
            "A": "pending_authorization",
            "B": "pending_authorization",
            "C": "pending_authorization",
            "D": "pending_authorization",
            "E": "pending",
        })
        # Blind-review leak guard: arm_matrix must never expose blind_label.
        for row in created["arm_matrix"]:
            self.assertNotIn("blind_label", row)
        for candidate in created["blinded_candidates"]:
            self.assertNotIn("arm", candidate)
            self.assertNotIn("arm_label", candidate)
            self.assertNotIn("model_label", candidate)
            self.assertNotIn("elapsed_ms", candidate)
            self.assertNotIn("local_calls", candidate)
            self.assertNotIn("cloud_calls", candidate)
            self.assertNotIn("score", candidate)

        # Run local-only arm E.
        after_local = store.run_local_arm(created["id"])
        self.assertFalse(after_local["revealed"])
        completed = [c for c in after_local["blinded_candidates"] if c["status"] == "completed"]
        self.assertEqual(len(completed), 1)
        self.assertTrue(completed[0]["deterministic_pass"])
        # Still blinded before reveal.
        self.assertNotIn("arm", completed[0])
        self.assertNotIn("model_label", completed[0])

        # Record offline output for arm A (invalid JSON -> deterministic_pass False).
        after_import = store.record_arm_output(
            created["id"],
            arm="A",
            output_text="not json at all",
            model_label="codex-fixture",
            elapsed_ms=125.5,
            local_calls=0,
            cloud_calls=1,
        )
        completed_after_import = [c for c in after_import["blinded_candidates"] if c["status"] == "completed"]
        self.assertEqual(len(completed_after_import), 2)
        self.assertEqual(sorted(c["deterministic_pass"] for c in completed_after_import), [False, True])

        # Save human score on both candidates; preferred flag must stay exclusive.
        first_label = completed_after_import[0]["blind_label"]
        second_label = completed_after_import[1]["blind_label"]
        store.save_human_score(
            created["id"],
            blind_label=first_label,
            clarity=4, completeness=5, accuracy=5,
            notes="Clear extraction.",
            preferred=True,
        )
        after_scores = store.save_human_score(
            created["id"],
            blind_label=second_label,
            clarity=2, completeness=2, accuracy=1,
            notes="Malformed JSON.",
            preferred=True,
        )
        preferred_labels = [
            c["blind_label"]
            for c in after_scores["blinded_candidates"]
            if c["human_score"] and c["human_score"]["preferred"]
        ]
        self.assertEqual(preferred_labels, [second_label])

        # Validation rejects out-of-range ratings.
        with self.assertRaises(ValueError):
            store.save_human_score(
                created["id"], blind_label=first_label,
                clarity=6, completeness=3, accuracy=3,
            )

        # Reveal exposes arm identities, model labels, call counts, scores, and limitations.
        revealed = store.reveal(created["id"])
        self.assertTrue(revealed["revealed"])
        by_arm = {c["arm"]: c for c in revealed["blinded_candidates"]}
        self.assertEqual(by_arm["E"]["model_label"], "gemma4:12b")
        self.assertEqual(by_arm["E"]["local_calls"], 1)
        self.assertEqual(by_arm["E"]["cloud_calls"], 0)
        self.assertEqual(by_arm["E"]["provenance"], "local_live")
        self.assertTrue(by_arm["E"]["score"]["deterministic_pass"])
        self.assertEqual(by_arm["A"]["model_label"], "codex-fixture")
        self.assertEqual(by_arm["A"]["cloud_calls"], 1)
        self.assertEqual(by_arm["A"]["provenance"], "imported_fixture")
        self.assertFalse(by_arm["A"]["score"]["deterministic_pass"])
        self.assertTrue(by_arm["B"]["limitations"])

        listed = store.list_comparisons()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["completed_arms"], 2)
        self.assertEqual(listed[0]["pending_cloud_arms"], 3)
        self.assertTrue(listed[0]["revealed"])

    def test_run_local_arm_marks_failed_on_provider_error(self):
        root = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        database = root / "council.sqlite3"

        def failing_ollama(model="", **_kwargs):
            class Failing:
                def generate(self, _prompt, **_gen_kwargs):
                    raise ProviderError("Ollama offline", code="provider_unavailable")
            return Failing()

        store = BenchmarkStore(database, ollama=failing_ollama)
        created = store.create_comparison(
            fixture_id="requirement-extraction", locale="sk", local_model="gemma4:12b",
        )
        with self.assertRaises(ProviderError):
            store.run_local_arm(created["id"])
        refreshed = store.get_comparison(created["id"])
        statuses = {row["arm"]: row["status"] for row in refreshed["arm_matrix"]}
        self.assertEqual(statuses["E"], "failed")
        self.assertEqual(statuses["A"], "pending_authorization")


if __name__ == "__main__":
    unittest.main()
