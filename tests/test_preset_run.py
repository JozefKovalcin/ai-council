import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from ai_council.final_verification import parse_verification
from ai_council.preset_run import preset_report, preset_stage_key, preset_steps, run_local_preset
from ai_council.providers import Generation, ProviderError
from ai_council.sessions import open_store
from ai_council.workflow import LOCAL_ONLY_PRESET_WORKFLOW


_TASK = "Design a parser that validates CSV offline."


class PresetRunTests(unittest.TestCase):
    def test_oversized_coverage_proof_cannot_support_a_coverage_claim(self):
        text = "Validate CSV offline. " * 25
        raw = json.dumps({"assessments": [{
            "target_id": "task", "status": "covered", "reason": "Quoted.", "quote": text,
        }]})
        report = parse_verification(raw, [{"id": "task", "kind": "task"}], text,
                                    downgrade_invalid_citations=True)
        self.assertEqual(report["unresolved_targets"], ["task"])
        self.assertEqual(report["assessments"][0]["quote"], "")

    def test_blind_proposals_and_duplicate_round_preserve_required_steps(self):
        steps = []
        prompts = {}
        responses = {
            "independent_proposals:0:lead-architect": "Use a streaming CSV parser.",
            "independent_proposals:0:independent-analyst": "Use a batch CSV parser.",
            "rebuttal": '{"responses":[{"finding_id":"F001","decision":"accept",'
                        '"reason":"The offline constraint needs an explicit check.","source":"none","quote":""}]}',
            "revision": "Use a streaming CSV parser and validate with the network disabled.",
            "synthesis": "Validate CSV offline using a streaming parser.",
            "final_verification": '{"assessments":[{"target_id":"task","status":"covered",'
                                  '"reason":"Includes offline validation.","quote":"Invented citation"}]}',
        }
        finding = {
            "category": "requirement_gap", "severity": "important", "requirement_ids": [],
            "source": "task", "quote": "validates CSV offline",
            "summary": "Include a network-disabled check.", "recommendation": "Test with networking disabled.",
        }

        def dispatch(stage, prompt, schema, timeout):
            key = preset_stage_key(stage)
            self.assertEqual(stage.provider, "ollama")
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, stage.timeout)
            prompts[key] = json.loads(prompt)["input"]
            if stage.node == "cross_examination":
                self.assertIsNotNone(schema)
                response = json.dumps({"findings": [finding]})
            else:
                response = responses.get(key) or responses[stage.node]
            return Generation(response, stage.model, {}), len(prompts)

        report = run_local_preset(_TASK, dispatch, checkpoint=steps.append)
        first, second = [preset_stage_key(stage) for stage in preset_steps()[:2]]
        self.assertEqual(prompts[first], prompts[second])
        self.assertEqual(report["converged_at_round"], 2)
        self.assertEqual([finding["id"] for finding in report["findings"]], ["F001"])
        self.assertEqual(len(prompts), 8)
        self.assertEqual(len(steps), 10)
        self.assertIn("validate with the network disabled", str(prompts["synthesis"]))
        self.assertNotIn(first, prompts["synthesis"]["candidates"])
        self.assertEqual(report["final_verification"]["status"], "unresolved")
        self.assertEqual(report["final_verification"]["assessments"][0]["quote"], "")
        self.assertEqual(preset_report(steps, _TASK, ()), report)
        self.assertTrue(all(step["provider"] == "system" for step in steps if step["round"] == 2
                            and step["node"] in ("rebuttal", "revision")))

        steps[2]["findings"] = []
        with self.assertRaisesRegex(ValueError, "does not match"):
            preset_report(steps, _TASK, ())

    def test_expired_run_dispatches_no_provider_calls(self):
        with self.assertRaisesRegex(ProviderError, "time limit expired"):
            run_local_preset(_TASK, lambda *_: self.fail("unexpected provider call"),
                             checkpoint=lambda _: self.fail("unexpected checkpoint"), remaining_seconds=0)

    def test_bad_review_citation_does_not_count_as_convergence(self):
        steps = []
        finding = {
            "category": "requirement_gap", "severity": "important", "requirement_ids": [],
            "source": "task", "quote": "Invented task excerpt",
            "summary": "Check the offline path.", "recommendation": "Test with no network.",
        }

        def dispatch(stage, _prompt, _schema, _timeout):
            output = {
                "cross_examination": json.dumps({"findings": [finding]}) if stage.round == 1 else '{"findings":[]}',
                "final_verification": '{"assessments":[{"target_id":"task","status":"covered",'
                                      '"reason":"Quoted.","quote":"CSV offline"}]}',
            }.get(stage.node, "Validate CSV offline.")
            return Generation(output, stage.model, {}), len(steps) + 1

        report = run_local_preset(_TASK, dispatch, checkpoint=steps.append)
        self.assertEqual(report["converged_at_round"], 2)
        self.assertEqual(report["findings"], [])
        self.assertEqual(report["rejected_findings"][0]["round"], 1)
        self.assertEqual(preset_report(steps, _TASK, ()), report)

    def test_budget_skip_keeps_required_synthesis_and_verification(self):
        def dispatch(stage, _prompt, _schema, _timeout):
            attempt_id = save.reserve_local(preset_stage_key(stage))
            if stage.node == "cross_examination":
                output = json.dumps({"findings": [{
                    "category": "requirement_gap", "severity": "important", "requirement_ids": [],
                    "source": "task", "quote": "validates CSV offline",
                    "summary": "Check the offline path.", "recommendation": "Test with no network.",
                }]})
            elif stage.node == "final_verification":
                output = '{"assessments":[{"target_id":"task","status":"covered","reason":"Quoted.","quote":"CSV offline"}]}'
            else:
                output = "Validate CSV offline."
            return Generation(output, stage.model, {}), attempt_id

        path = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd()))) / "council.db"
        with open_store(path) as store:
            with self.assertRaises(ProviderError), store.session(
                _TASK, "gemma4:12b", None, hybrid=False, workflow_version=LOCAL_ONLY_PRESET_WORKFLOW,
                pin_local_budget=True,
            ) as (session_id, save):
                save.reserve_local(preset_stage_key(preset_steps()[0]))
                raise ProviderError("Generation failed.")
            for _ in range(4):
                with self.assertRaises(ProviderError), store.resume(session_id) as (_, save):
                    save.reserve_local(preset_stage_key(preset_steps()[0]))
                    raise ProviderError("Generation failed.")
            with store.resume(session_id) as (saved, save):
                report = run_local_preset(_TASK, dispatch, checkpoint=save, completed_steps=saved["steps"])
            completed = store.get(session_id)
        steps = completed["steps"]
        self.assertEqual(completed["local_usage"]["charged"], 10)
        self.assertEqual(completed["status"], "complete")
        skipped = [step["node"] for step in steps if step.get("skip_reason") == "local_budget"]
        self.assertEqual(skipped, ["rebuttal", "cross_examination"])
        self.assertEqual(report["rebuttals"][0]["decision"], "unresolved")
        self.assertNotIn("converged_at_round", report)
        self.assertEqual(report["final_verification"]["status"], "covered")
        self.assertEqual(preset_report(steps, _TASK, ()), report)
