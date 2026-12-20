import json
import unittest

from ai_council.providers import Generation, ProviderError
from ai_council.workflow import PROBLEM_SOLVING_WORKFLOW, run_council


class RecordingProvider:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.prompts = []

    def generate(self, prompt, *, format_schema=None):
        self.prompts.append(json.loads(prompt))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return Generation(response, "test-model", {"output_tokens": 2})


class CouncilTests(unittest.TestCase):
    def test_hybrid_exchanges_outputs_after_independent_proposals(self):
        local = RecordingProvider("local proposal", json.dumps({"findings": [{
            "category": "technical_risk", "severity": "important", "requirement_ids": [],
            "source": "codex_proposal", "quote": "cloud proposal",
            "summary": "local finding", "recommendation": "Review the proposed approach.",
        }]}))
        cloud = RecordingProvider("cloud proposal", "final prompt")
        previews = []

        result = run_council("original task", local, cloud, previews.append)

        self.assertEqual(local.prompts[0]["input"], {"task": "original task"})
        self.assertEqual(cloud.prompts[0]["input"], {"task": "original task"})
        self.assertEqual(local.prompts[1]["input"]["codex_proposal"], "cloud proposal")
        self.assertEqual(cloud.prompts[1]["input"]["ollama_review"][0]["summary"], "local finding")
        self.assertEqual(len(previews), 2)
        self.assertEqual([json.loads(prompt) for prompt in previews], cloud.prompts)
        self.assertEqual(result["final"], "final prompt")
        self.assertEqual(
            [step["provider"] for step in result["steps"]],
            ["ollama", "codex", "ollama", "codex"],
        )

    def test_local_only_uses_ollama_for_all_three_stages(self):
        local = RecordingProvider("proposal", '{"findings":[]}', "final")
        result = run_council("task", local)
        self.assertEqual(result["final"], "final")
        self.assertEqual([step["provider"] for step in result["steps"]], ["ollama"] * 3)

    def test_problem_solving_compares_options_and_verifies_a_direct_answer(self):
        answer = "Use a dry run to compare options before committing."
        verification = json.dumps({"assessments": [
            {"target_id": "task", "status": "covered", "reason": "The answer recommends a comparison.", "quote": answer},
        ]})
        local = RecordingProvider("Compare two options.", '{"findings":[]}', verification)
        cloud = RecordingProvider("Test each option's assumptions.", answer)
        previews = []
        result = run_council("Compare two rollout strategies.", local, cloud, previews.append,
                             workflow_version=PROBLEM_SOLVING_WORKFLOW)

        self.assertEqual(local.prompts[0]["input"], cloud.prompts[0]["input"])
        self.assertIn("competing explanations or solutions", cloud.prompts[0]["instructions"])
        self.assertIn("Answer the original problem directly", cloud.prompts[1]["instructions"])
        self.assertIn("synthesized answer", local.prompts[-1]["instructions"])
        self.assertEqual(local.prompts[-1]["input"]["synthesized_answer"], answer)
        self.assertEqual(result["template"], "problem_solving")
        self.assertEqual(result["final"], answer)
        self.assertEqual(len(previews), 2)

    def test_cloud_requires_preview_before_any_generation(self):
        local = RecordingProvider("proposal")
        cloud = RecordingProvider("proposal")
        with self.assertRaises(ValueError):
            run_council("task", local, cloud)
        self.assertEqual(local.prompts, [])
        self.assertEqual(cloud.prompts, [])

    def test_provider_failure_stops_the_workflow(self):
        local = RecordingProvider("proposal", ProviderError("test failure"))
        cloud = RecordingProvider("proposal")
        with self.assertRaisesRegex(ProviderError, "test failure"):
            run_council("task", local, cloud, lambda prompt: None)
        self.assertEqual(len(cloud.prompts), 1)

    def test_rejects_empty_or_oversized_task(self):
        for task in ("  ", "x" * 3001):
            with self.subTest(length=len(task)), self.assertRaises(ValueError):
                run_council(task, RecordingProvider())
