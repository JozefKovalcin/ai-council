from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from ai_council.final_verification import parse_verification
from ai_council.preset_run import (
    preset_plan, preset_report, preset_rerun_impact, preset_stage_key, preset_steps, run_local_preset,
    validate_preset_inheritance,
)
from ai_council.providers import Generation, ProviderError
from ai_council.sessions import LocalBudgetExhausted, SessionPaused, open_store
from ai_council.workflow import LOCAL_ONLY_PRESET_WORKFLOW
from ai_council.workflow_plan import resolve_workflow_plan


_TASK = "Design a parser that validates CSV offline."


class PresetRunTests(unittest.TestCase):
    def test_quick_interpreter_only_routes_synthesis_to_codex(self):
        steps = []
        calls = []

        def dispatch(stage, prompt, schema, timeout):
            if stage.provider == "codex":
                self.assertIn(chr(92) + "u00ad", prompt)
                self.assertNotIn(chr(0xAD), prompt)
            calls.append((stage.provider, stage.node, json.loads(prompt)["input"]))
            result, attempt = self._empty_review_dispatch(stage, prompt, schema, timeout)
            return result, attempt if stage.provider == "ollama" else None

        task = f"{_TASK} Review this literal: {chr(0xAD)}."
        report = run_local_preset(task, dispatch, checkpoint=steps.append, preset="quick")
        self.assertEqual([(provider, node) for provider, node, _ in calls], [
            ("ollama", "independent_proposals"), ("ollama", "independent_proposals"),
            ("ollama", "cross_examination"), ("codex", "synthesis"), ("ollama", "final_verification"),
        ])
        self.assertEqual(calls[0][2], calls[1][2])
        synthesis = next(step for step in steps if step["stage"] == "synthesis")
        self.assertEqual(synthesis["provider"], "codex")
        self.assertNotIn("local_attempt_id", synthesis)
        self.assertEqual(preset_report(steps, task, (), preset="quick"), report)
        with self.assertRaisesRegex(ValueError, "reviewed 8,192"):
            preset_plan(context=16384, preset="quick")

    def test_balanced_deep_and_technical_execute_with_main_brain_override(self):
        for preset in ("balanced", "deep", "technical"):
            with self.subTest(preset=preset):
                steps = []
                seen_providers = []
                main_brain = {"provider": "claude", "model": "sonnet"}

                def dispatch(stage, prompt, schema, timeout):
                    seen_providers.append((preset_stage_key(stage), stage.provider, stage.model))
                    result, attempt = self._empty_review_dispatch(stage, prompt, schema, timeout)
                    return result, attempt if stage.provider == "ollama" else None

                report = run_local_preset(
                    _TASK, dispatch, checkpoint=steps.append, preset=preset, main_brain=main_brain,
                )
                keys = [step["stage"] for step in steps]
                self.assertEqual(len(keys), len(set(keys)))
                self.assertEqual(keys[-1], "final_verification")
                synthesis = next(step for step in steps if step["stage"] == "synthesis")
                self.assertEqual((synthesis["provider"], synthesis["model"]), ("claude", "sonnet"))
                self.assertEqual(report["final_verification"]["status"], "covered")
                self.assertEqual(
                    preset_report(steps, _TASK, (), preset=preset, main_brain=main_brain),
                    report,
                )
                if preset == "deep":
                    self.assertIn("final_verification:0:evidence-verifier", keys)

    def test_custom_workflow_executes_locally_and_with_multi_cloud_agents(self):
        custom = {
            "agents": {
                "lead": {"role": "lead-architect", "provider": "ollama", "model": "gemma4:12b",
                         "context_budget": 8192, "timeout": 30, "max_retries": 0},
                "alt": {"role": "independent-analyst", "provider": "gemini", "model": "gemini-2.5-pro",
                        "context_budget": 8192, "timeout": 30, "max_retries": 0},
                "rev": {"role": "critical-reviewer", "provider": "ollama", "model": "gpt-oss:20b",
                        "context_budget": 8192, "timeout": 30, "max_retries": 0},
                "fix": {"role": "prompt-engineer", "provider": "ollama", "model": "gemma4:12b",
                        "context_budget": 8192, "timeout": 30, "max_retries": 0},
                "syn": {"role": "synthesis-agent", "provider": "claude", "model": "sonnet",
                        "context_budget": 8192, "timeout": 30, "max_retries": 0},
                "judge": {"role": "final-judge", "provider": "ollama", "model": "gpt-oss:20b",
                          "context_budget": 8192, "timeout": 30, "max_retries": 0},
            },
            "proposals": ["lead", "alt"],
            "rounds": [{"reviewer": "rev", "rebuttal": "lead", "reviser": "fix"}],
            "synthesis": "syn",
            "verification": ["judge"],
            "limits": {"local_calls": 5, "cloud_calls": 2, "session_timeout": 210},
        }
        steps = []
        calls = []

        def dispatch(stage, prompt, schema, timeout):
            calls.append((stage.provider, stage.model, preset_stage_key(stage)))
            result, attempt = self._empty_review_dispatch(stage, prompt, schema, timeout)
            return result, attempt if stage.provider == "ollama" else None

        report = run_local_preset(_TASK, dispatch, checkpoint=steps.append, preset="custom", custom=custom)
        self.assertEqual(report["final_verification"]["status"], "covered")
        self.assertEqual(steps[-1]["stage"], "final_verification")
        self.assertIn(("gemini", "gemini-2.5-pro", "independent_proposals:0:alt"), calls)
        self.assertIn(("claude", "sonnet", "synthesis"), calls)
        self.assertEqual(preset_report(steps, _TASK, (), preset="custom", custom=custom), report)

    def test_rerun_impact_follows_data_edges_and_keeps_plan_order(self):
        keys = [preset_stage_key(stage) for stage in preset_steps()]
        lead, analyst, review = keys[:3]
        self.assertEqual(preset_rerun_impact(lead), ([analyst], [lead, *keys[2:]]))
        self.assertEqual(preset_rerun_impact(analyst), ([lead], keys[1:]))
        self.assertEqual(preset_rerun_impact(review), (keys[:2], keys[2:]))
        self.assertEqual(preset_rerun_impact("synthesis"), (keys[:-2], keys[-2:]))
        self.assertEqual(preset_rerun_impact("final_verification"), (keys[:-1], keys[-1:]))
        with self.assertRaisesRegex(ValueError, "saved Local Only stage"):
            preset_rerun_impact("synthesis:0:synthesis-agent")

    def test_rerun_inherits_the_blind_analyst_in_order_across_resume(self):
        previous = []
        run_local_preset(_TASK, self._empty_review_dispatch, checkpoint=previous.append)
        lead, analyst, review = [step["stage"] for step in previous[:3]]
        inherited = {analyst: previous[1]}
        checkpoints = []
        generated = []
        materialized = []

        def dispatch(stage, prompt, schema, timeout):
            key = preset_stage_key(stage)
            generated.append(key)
            if key == lead:
                return Generation("Use a new streaming CSV parser.", stage.model, {}), 8
            if key == review:
                review_input = json.loads(prompt)["input"]
                self.assertEqual(review_input[lead], "Use a new streaming CSV parser.")
                self.assertEqual(review_input[analyst], previous[1]["text"])
            return self._empty_review_dispatch(stage, prompt, schema, timeout)

        def pause_after_lead(step):
            checkpoints.append(step)
            raise SessionPaused()

        def pause_after_inheritance(step):
            materialized.append(step)
            checkpoints.append({**step, "inherited_from_revision": 1})
            raise SessionPaused()

        with self.assertRaises(SessionPaused):
            run_local_preset(_TASK, dispatch, checkpoint=pause_after_lead, inherited_steps=inherited,
                             inherit_checkpoint=lambda _: self.fail("unexpected inheritance before pause"))
        with self.assertRaises(SessionPaused):
            run_local_preset(_TASK, dispatch, checkpoint=checkpoints.append, completed_steps=checkpoints,
                             inherited_steps=inherited, inherit_checkpoint=pause_after_inheritance)
        report = run_local_preset(
            _TASK, dispatch, checkpoint=checkpoints.append, completed_steps=tuple(checkpoints),
            inherited_steps=inherited, inherit_checkpoint=lambda _: self.fail("unexpected second inheritance"),
        )
        self.assertEqual(materialized, [previous[1]])
        self.assertEqual([step["stage"] for step in checkpoints], [step["stage"] for step in previous])
        self.assertEqual(generated, [lead, review, "synthesis", "final_verification"])
        self.assertEqual(report["final_verification"]["status"], "covered")

    def test_rerun_rejects_mismatched_or_unknown_fingerprints_before_dispatch(self):
        previous = []
        run_local_preset(_TASK, self._empty_review_dispatch, checkpoint=previous.append)
        analyst = previous[1]
        for field in ("prompt_sha256", "stage_definition_sha256"):
            for value, error in (("0" * 64, "does not match"), (None, "unknown input fingerprints")):
                with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, error):
                    run_local_preset(
                        _TASK, lambda *_: self.fail("unexpected provider call"),
                        checkpoint=lambda _: self.fail("unexpected checkpoint"),
                        inherited_steps={analyst["stage"]: {**analyst, field: value}},
                        inherit_checkpoint=lambda _: self.fail("unexpected inheritance"),
                    )

    def test_explicit_extended_context_preserves_graph_and_changes_input_fingerprints(self):
        default = preset_plan()
        extended = preset_plan(context=16384)
        self.assertEqual(default, resolve_workflow_plan("local_only"))
        self.assertEqual(extended.limits, default.limits)
        self.assertEqual([stage.id for stage in extended.stages], [stage.id for stage in default.stages])
        self.assertEqual({stage.context_budget for stage in extended.stages}, {16384})
        for invalid in (32768, "16384", 16384.0, None):
            with self.subTest(context=invalid), self.assertRaisesRegex(ValueError, "token context"):
                preset_plan(context=invalid)

        steps = []
        seen_contexts = []

        def dispatch(stage, prompt, schema, timeout):
            seen_contexts.append(stage.context_budget)
            return self._empty_review_dispatch(stage, prompt, schema, timeout)

        base_steps = []
        base_report = run_local_preset(_TASK, self._empty_review_dispatch, checkpoint=base_steps.append)
        report = run_local_preset(_TASK, dispatch, checkpoint=steps.append, context=16384)
        self.assertEqual(set(seen_contexts), {16384})
        self.assertEqual(report, base_report)
        self.assertEqual(preset_report(base_steps, _TASK, ()), base_report)
        self.assertEqual(preset_report(steps, _TASK, (), context=16384), report)
        self.assertEqual(steps[0]["prompt_sha256"], base_steps[0]["prompt_sha256"])
        self.assertNotEqual(steps[0]["stage_definition_sha256"], base_steps[0]["stage_definition_sha256"])
        retained = {steps[0]["stage"]: steps[0]}
        validate_preset_inheritance(_TASK, retained, context=16384)
        with self.assertRaisesRegex(ValueError, "does not match"):
            validate_preset_inheritance(_TASK, retained)

    def test_replacement_applies_to_the_failed_stage_and_later_stages_in_that_slot(self):
        first = "rebuttal:1:lead-architect"
        second = "rebuttal:2:lead-architect"
        replacement = {"stage": first, "model": "mimo-v2.6:9b"}
        old_stages = preset_steps(context=16384)
        new_stages = preset_steps(context=16384, replacement=replacement)
        self.assertEqual(preset_plan(16384, replacement=replacement).limits, preset_plan(16384).limits)
        changes = [(old.id, old.model, new.model) for old, new in zip(old_stages, new_stages, strict=True) if old != new]
        self.assertEqual(changes, [(first, "gemma4:12b", replacement["model"]),
                                   (second, "gemma4:12b", replacement["model"])])

        calls = {}

        def dispatch(stage, prompt, schema, timeout):
            calls[preset_stage_key(stage)] = (stage.model, prompt)
            if stage.node == "cross_examination":
                output = json.dumps({"findings": [{
                    "category": "requirement_gap", "severity": "important", "requirement_ids": [],
                    "source": "task", "quote": "validates CSV offline",
                    "summary": f"Check offline case {stage.round}.", "recommendation": "Test with no network.",
                }]})
            elif stage.node == "rebuttal":
                output = json.dumps({"responses": [{
                    "finding_id": f"F{stage.round:03}", "decision": "reject", "source": "none", "quote": "",
                    "reason": "The check is already listed.",
                }]})
            else:
                return self._empty_review_dispatch(stage, prompt, schema, timeout)
            return Generation(output, stage.model, {}), len(calls)

        original = []
        expected = run_local_preset(_TASK, dispatch, checkpoint=original.append, context=16384)
        original_calls = calls.copy()
        calls.clear()
        successor = []
        retained = {step["stage"]: step for step in original[:3]}
        actual = run_local_preset(
            _TASK, dispatch, checkpoint=successor.append, context=16384, replacement=replacement,
            inherited_steps=retained, inherit_checkpoint=successor.append,
        )
        self.assertEqual(actual, expected)
        self.assertEqual(successor[:3], original[:3])
        self.assertTrue(retained.keys().isdisjoint(calls))
        for key in (first, second):
            self.assertEqual(calls[key], (replacement["model"], original_calls[key][1]))
        for key in calls.keys() - {first, second}:
            self.assertEqual(calls[key], original_calls[key])
        self.assertEqual(preset_report(successor, _TASK, (), context=16384, replacement=replacement), actual)
        with self.assertRaisesRegex(ValueError, "does not match"):
            preset_report(successor, _TASK, (), context=16384)

    def test_replacement_rejects_bad_stage_or_model_before_generation(self):
        stage = "rebuttal:1:lead-architect"
        for replacement in (
            {"stage": stage}, {"stage": "unknown", "model": "mimo-v2.6:9b"},
            {"stage": stage, "model": "gemma4:12b"}, {"stage": stage, "model": "family"},
            {"stage": stage, "model": "qwen:cloud"}, {"stage": stage, "model": "example.net:443/qwen:9b"},
        ):
            with self.subTest(replacement=replacement), self.assertRaises(ValueError):
                run_local_preset(_TASK, lambda *_: self.fail("unexpected provider call"),
                                 checkpoint=lambda _: self.fail("unexpected checkpoint"), replacement=replacement)

    def test_optional_replacement_stage_requires_generation_and_propagates_budget_exhaustion(self):
        target = "rebuttal:1:lead-architect"
        replacement = {"stage": target, "model": "mimo-v2.6:9b"}
        budget_error = LocalBudgetExhausted("Budget exhausted.")

        def dispatch(stage, prompt, schema, timeout):
            if preset_stage_key(stage) == target:
                raise budget_error
            if stage.node == "cross_examination":
                output = json.dumps({"findings": [{
                    "category": "requirement_gap", "severity": "important", "requirement_ids": [],
                    "source": "task", "quote": "validates CSV offline",
                    "summary": "Check the offline path.", "recommendation": "Test with no network.",
                }]})
                return Generation(output, stage.model, {}), stage.round
            return self._empty_review_dispatch(stage, prompt, schema, timeout)

        checkpoints = []
        with self.assertRaises(LocalBudgetExhausted) as error:
            run_local_preset(_TASK, dispatch, checkpoint=checkpoints.append, replacement=replacement)
        self.assertIs(error.exception, budget_error)
        self.assertEqual([step["stage"] for step in checkpoints],
                         [preset_stage_key(stage) for stage in preset_steps()[:3]])

        for fallback_dispatch, skip_reason in (
            (dispatch, "local_budget"),
            (self._empty_review_dispatch, "no_assigned_findings"),
        ):
            original = []
            run_local_preset(_TASK, fallback_dispatch, checkpoint=original.append)
            self.assertEqual(original[3]["skip_reason"], skip_reason)
            with self.assertRaisesRegex(ValueError, "requires a provider call"):
                preset_report(original, _TASK, (), replacement=replacement)

    @staticmethod
    def _empty_review_dispatch(stage, _prompt, _schema, _timeout):
        response = {
            "cross_examination": '{"findings":[]}',
            "final_verification": '{"assessments":[{"target_id":"task","status":"covered",'
                                  '"reason":"Quoted.","quote":"CSV offline"}]}',
        }.get(stage.node, "Validate CSV offline.")
        return Generation(response, stage.model, {}), 2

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
        prompt_digests = {}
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
            prompt_digests[key] = sha256(prompt.encode("utf-8")).hexdigest()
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
        self.assertEqual(
            {step["stage"]: step["prompt_sha256"] for step in steps if step["provider"] == "ollama"},
            prompt_digests,
        )
        self.assertEqual(steps[0]["prompt_sha256"], steps[1]["prompt_sha256"])
        self.assertNotEqual(steps[0]["stage_definition_sha256"], steps[1]["stage_definition_sha256"])
        self.assertTrue(all("prompt_sha256" not in step for step in steps if step["provider"] == "system"))
        self.assertIn("validate with the network disabled", str(prompts["synthesis"]))
        self.assertNotIn(first, prompts["synthesis"]["candidates"])
        self.assertEqual(report["final_verification"]["status"], "unresolved")
        self.assertEqual(report["final_verification"]["assessments"][0]["quote"], "")
        self.assertEqual(preset_report(steps, _TASK, ()), report)
        historical = [
            {key: value for key, value in step.items() if key not in ("prompt_sha256", "stage_definition_sha256")}
            for step in steps
        ]
        self.assertEqual(preset_report(historical, _TASK, ()), report)
        self.assertTrue(all(step["provider"] == "system" for step in steps if step["round"] == 2
                            and step["node"] in ("rebuttal", "revision")))

        steps[2]["findings"] = []
        with self.assertRaisesRegex(ValueError, "does not match"):
            preset_report(steps, _TASK, ())

    def test_expired_run_dispatches_no_provider_calls(self):
        with self.assertRaisesRegex(ProviderError, "time limit expired"):
            run_local_preset(_TASK, lambda *_: self.fail("unexpected provider call"),
                             checkpoint=lambda _: self.fail("unexpected checkpoint"), remaining_seconds=0)

    def test_invalid_review_is_attributed_to_the_dispatched_stage(self):
        steps = []

        def dispatch(stage, _prompt, _schema, _timeout):
            output = '{"findings":[],"findings":[]}' if stage.node == "cross_examination" else "Validate CSV offline."
            return Generation(output, stage.model, {}), len(steps) + 1

        with self.assertRaisesRegex(ProviderError, "duplicate JSON key") as error:
            run_local_preset(_TASK, dispatch, checkpoint=steps.append)
        self.assertEqual(error.exception.stage, "cross_examination:1:critical-reviewer")
        self.assertEqual(error.exception.outcome, "failed")
        self.assertEqual(len(steps), 2)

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

    def test_bad_rebuttal_citation_is_preserved_in_raw_text_and_replayed_as_unresolved(self):
        steps = []
        finding = {
            "category": "requirement_gap", "severity": "important", "requirement_ids": [],
            "source": "task", "quote": "validates CSV offline",
            "summary": "Check the offline path.", "recommendation": "Test with no network.",
        }
        raw = json.dumps({"responses": [{
            "finding_id": "F001", "decision": "accept", "source": "task", "quote": "Invented task excerpt",
            "reason": "Apply the proposed change on the basis of the excerpt.",
        }]})

        def dispatch(stage, prompt, schema, timeout):
            if stage.node == "revision":
                self.fail("An ungrounded acceptance must not trigger revision.")
            if stage.node == "cross_examination":
                return Generation(json.dumps({"findings": [finding]}), stage.model, {}), stage.round
            if stage.node == "rebuttal":
                return Generation(raw, stage.model, {}), 4
            return self._empty_review_dispatch(stage, prompt, schema, timeout)

        report = run_local_preset(_TASK, dispatch, checkpoint=steps.append)
        rebuttal = next(step for step in steps if step["node"] == "rebuttal")
        self.assertEqual(rebuttal["text"], raw)
        self.assertEqual(report["rebuttals"], [{
            "finding_id": "F001", "decision": "unresolved", "source": "none", "quote": "",
            "reason": "The rebuttal quote did not match the selected source.",
            "proposal_author": "lead-architect", "responded_by": "lead-architect",
        }])
        self.assertEqual(preset_report(steps, _TASK, ()), report)
        inherited = {step["stage"]: step for step in steps[:-1]}
        rerun = []
        self.assertEqual(run_local_preset(
            _TASK, dispatch, checkpoint=rerun.append, inherited_steps=inherited, inherit_checkpoint=rerun.append,
        ), report)
        self.assertEqual(rerun[:-1], steps[:-1])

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

    def test_agent_catalog_overrides_preset_routing_and_instructions(self):
        from ai_council.agents import default_agents

        catalog = default_agents()
        # Lead architect customized to gpt-oss:20b + custom instruction + timeout 60.
        # Synthesis agent customized to cloud claude (must be ignored by Local Only).
        catalog = [
            {
                **entry,
                "model": "gpt-oss:20b",
                "timeout": 60,
                "instructions": "Always list rollback criteria.",
            } if entry["id"] == "lead-architect" else (
                {**entry, "provider": "claude", "model": "sonnet"} if entry["id"] == "synthesis-agent" else entry
            )
            for entry in catalog
        ]
        local_plan = preset_plan(8192, preset="local_only", agent_catalog=catalog)
        self.assertEqual(local_plan.planned_cloud_calls, 0)
        self.assertEqual(local_plan.stages[0].model, "gpt-oss:20b")
        self.assertEqual(local_plan.stages[0].timeout, 60)
        synth_local = next(stage for stage in local_plan.stages if stage.node == "synthesis")
        self.assertEqual(synth_local.provider, "ollama")

        # Hybrid preset honors catalog cloud synthesis, while explicit main_brain wins over catalog.
        balanced_from_catalog = preset_plan(8192, preset="balanced", agent_catalog=catalog)
        synth_cat = next(stage for stage in balanced_from_catalog.stages if stage.node == "synthesis")
        self.assertEqual((synth_cat.provider, synth_cat.model), ("claude", "sonnet"))

        balanced_explicit = preset_plan(
            8192, preset="balanced", agent_catalog=catalog,
            main_brain={"provider": "gemini", "model": "gemini-2.5-pro"},
        )
        synth_exp = next(stage for stage in balanced_explicit.stages if stage.node == "synthesis")
        self.assertEqual((synth_exp.provider, synth_exp.model), ("gemini", "gemini-2.5-pro"))

        seen_prompts = []

        def dispatch(stage, prompt, schema, timeout):
            seen_prompts.append((stage.id, stage.model, timeout, prompt))
            return self._empty_review_dispatch(stage, prompt, schema, timeout)

        steps = []
        run_local_preset(_TASK, dispatch, checkpoint=steps.append, agent_catalog=catalog)
        lead_stage, lead_model, lead_timeout, lead_prompt = seen_prompts[0]
        self.assertEqual(lead_stage, "independent_proposals:0:lead-architect")
        self.assertEqual(lead_model, "gpt-oss:20b")
        self.assertGreater(lead_timeout, 55)
        self.assertLessEqual(lead_timeout, 60)
        self.assertIn("Always list rollback criteria.", lead_prompt)
