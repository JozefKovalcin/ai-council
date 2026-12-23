import json
import unittest

from ai_council.providers import Generation, ProviderError
from ai_council.workflow import (
    CONFIGURABLE_COUNCIL_WORKFLOW, PROBLEM_SOLVING_WORKFLOW, normalize_council_config, run_council,
)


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

    def test_configurable_council_supports_cloud_main_brain_and_members(self):
        config = normalize_council_config(
            {
                "template": "master_prompt",
                "main_brain": {"provider": "claude", "model": "sonnet"},
                "council_members": [
                    {"provider": "codex", "model": "gpt-6.2-sol", "role": "proposer"},
                    {"provider": "kimi", "model": "kimi-k2.5", "role": "reviewer"},
                ],
            },
            local_model="gemma4:12b",
        )
        synthesis_text = "Standalone prompt combining all validated proposals."
        verification = json.dumps({"assessments": [
            {"target_id": "task", "status": "covered", "reason": "Covered.", "quote": synthesis_text},
        ]})
        local = RecordingProvider(
            "Local proposal text.",
            json.dumps({"findings": [{
                "category": "assumption", "severity": "minor", "requirement_ids": [],
                "source": "cloud_proposal:codex", "quote": "Codex proposal text",
                "summary": "Check assumption.", "recommendation": "Verify assumption.",
            }]}),
            synthesis_text,
        )
        # No rebuttal call needed because finding targets cloud_proposal:codex; no accepted findings -> revision skipped
        local = RecordingProvider(
            "Local proposal text.",
            json.dumps({"findings": [{
                "category": "assumption", "severity": "minor", "requirement_ids": [],
                "source": "cloud_proposal:codex", "quote": "Codex proposal text",
                "summary": "Check assumption.", "recommendation": "Verify assumption.",
            }]}),
            verification,
        )
        cloud_calls = []

        def cloud_factory(stage, provider, model, _effort):
            class Fake:
                def generate(self, prompt, *, format_schema=None):
                    cloud_calls.append((stage, provider, model, format_schema is not None))
                    if stage == "cloud_proposal:codex":
                        return Generation("Codex proposal text.", model, {"output_tokens": 5})
                    if stage == "cloud_review:kimi":
                        return Generation('{"findings":[]}', model, {"output_tokens": 3})
                    return Generation(synthesis_text, model, {"output_tokens": 12})
            return Fake()

        previews = []
        result = run_council(
            "Build an offline CSV tool.", local, None, previews.append,
            workflow_version=CONFIGURABLE_COUNCIL_WORKFLOW, council_config=config,
            cloud_factory=cloud_factory,
        )
        self.assertEqual(result["final"], synthesis_text)
        self.assertEqual(len(previews), 3)
        self.assertEqual([c[:3] for c in cloud_calls], [
            ("cloud_proposal:codex", "codex", "gpt-6.2-sol"),
            ("cloud_review:kimi", "kimi", "kimi-k2.5"),
            ("synthesis", "claude", "sonnet"),
        ])
        self.assertEqual([step["stage"] for step in result["steps"]], [
            "ollama_proposal", "cloud_proposal:codex", "cross_examination", "cloud_review:kimi",
            "rebuttal", "revision", "synthesis", "final_verification",
        ])
        self.assertEqual(result["rebuttals"][0]["proposal_author"], "codex")
        self.assertEqual(result["rebuttals"][0]["decision"], "unresolved")

    def test_five_specialized_templates_enforce_distinct_objectives_and_export_headings(self):
        from ai_council.exports import render_export
        from ai_council.workflow import WORKFLOW_TEMPLATES

        expected_phrases = {
            "prompt_improvement": ("ambiguity", "change summary", "Improved prompt"),
            "architecture_design": ("architectural alternatives", "Architecture Decision Records", "Architecture design"),
            "implementation_planning": ("dependency-aware", "milestones", "Implementation plan"),
            "code_review": ("read-only code review", "severity", "Code review report"),
            "research_analysis": ("Never claim web research", "model knowledge", "Research analysis"),
        }
        for template, (proposal_phrase, synthesis_phrase, heading) in expected_phrases.items():
            with self.subTest(template=template):
                cfg = normalize_council_config(
                    {"template": template, "main_brain": {"provider": "ollama", "model": "fixture"}},
                    local_model="fixture",
                )
                output = f"{heading} result text."
                verification = json.dumps({"assessments": [
                    {"target_id": "task", "status": "covered", "reason": "ok", "quote": output},
                ]})
                local = RecordingProvider("draft", '{"findings":[]}', output, verification)
                result = run_council(
                    "Analyze the supplied specification.", local,
                    workflow_version=CONFIGURABLE_COUNCIL_WORKFLOW, council_config=cfg,
                )
                self.assertIn(proposal_phrase.casefold(), local.prompts[0]["instructions"].casefold())
                self.assertIn(synthesis_phrase.casefold(), local.prompts[2]["instructions"].casefold())
                self.assertEqual(result["template"], template)
                self.assertEqual(WORKFLOW_TEMPLATES[template]["output_heading"], heading)
                rendered = render_export({
                    "id": "a" * 32, "task": "t", "mode": "local", "status": "complete", "created_at": "now",
                    "workflow_version": CONFIGURABLE_COUNCIL_WORKFLOW, "local_model": "fixture", "codex_model": None,
                    "requirements_revision": None, "requirement_history": [], "stale_stages": [], "final": output,
                    "template": template, "steps": result["steps"], "findings": [], "rebuttals": [],
                    "debate_summary": {}, "unresolved_disagreements": [], "unresolved_assumptions": [],
                    "final_verification": result["final_verification"], "evidence_report": None,
                    "cloud_usage": None, "local_usage": None,
                }, "markdown")
                self.assertIn(f"## {heading}", rendered)

    def test_agent_catalog_injects_role_instructions_and_generation_options(self):
        from ai_council.agents import default_agents

        catalog = [
            {
                **entry,
                "instructions": "Cite edge cases explicitly.",
                "generation": {"temperature": 0.1},
            } if entry["id"] == "lead-architect" else (
                {**entry, "instructions": "Include concrete acceptance checks."} if entry["id"] == "synthesis-agent"
                else entry
            )
            for entry in default_agents()
        ]
        captured_options = []
        captured_prompts = []

        class OptionsProvider:
            def __init__(self, *outputs):
                self._outputs = iter(outputs)

            def generate(self, prompt, *, format_schema=None, options=None):
                captured_prompts.append(json.loads(prompt))
                captured_options.append(options)
                return Generation(next(self._outputs), "fixture", {})

        local = OptionsProvider("draft", '{"findings":[]}', "final prompt")
        run_council("Design a CSV checker.", local, agent_catalog=catalog)
        self.assertIn("Cite edge cases explicitly.", captured_prompts[0]["instructions"])
        self.assertEqual(captured_options[0], {"temperature": 0.1})
        self.assertIsNone(captured_options[1])
        self.assertIn("Include concrete acceptance checks.", captured_prompts[2]["instructions"])
