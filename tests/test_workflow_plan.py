from dataclasses import asdict, FrozenInstanceError
import json
import unittest

from ai_council.providers import CODEX_DEFAULT_MODEL
from ai_council.workflow_plan import PRESETS, resolve_workflow_plan


def custom_recipe():
    def agent(role, *, cloud=False):
        return {
            "role": role,
            "provider": "codex" if cloud else "ollama",
            "model": CODEX_DEFAULT_MODEL if cloud else "gemma4:12b",
            "context_budget": 8192,
            "timeout": 30,
            "max_retries": 0,
        }

    return {
        "agents": {
            "lead": agent("lead-architect"),
            "alternate": agent("independent-analyst", cloud=True),
            "reviewer": agent("technical-reviewer"),
            "reviser": agent("prompt-engineer"),
            "synthesizer": agent("synthesis-agent", cloud=True),
            "judge": agent("final-judge"),
        },
        "proposals": ["lead", "alternate"],
        "rounds": [{"reviewer": "reviewer", "rebuttal": "alternate", "reviser": "reviser"}],
        "synthesis": "synthesizer",
        "verification": ["judge"],
        "limits": {"local_calls": 4, "cloud_calls": 3, "session_timeout": 210},
    }


class WorkflowPlanTests(unittest.TestCase):
    def test_presets_resolve_deterministically_with_distinct_roles_and_budgets(self):
        expected = {
            "quick": (1, 1, 1, {"gemma4:12b"}),
            "balanced": (2, 1, 2, {"gpt-oss:20b", "gemma4:12b"}),
            "deep": (3, 2, 2, {"qwen3.8:27b", "gpt-oss:20b", "gemma4:12b"}),
            "technical": (2, 1, 2, {"qwen3.8:27b", "mimo-v2.6:9b"}),
            "local_only": (2, 1, 0, {"gpt-oss:20b", "gemma4:12b"}),
        }
        self.assertEqual(set(PRESETS), {*expected, "custom"})
        for preset, (rounds, verifiers, calls, local_models) in expected.items():
            with self.subTest(preset=preset):
                plan = resolve_workflow_plan(preset)
                self.assertEqual(plan, resolve_workflow_plan(preset))
                self.assertEqual(plan.definition_version, 1)
                self.assertEqual(len([s for s in plan.stages if s.node == "cross_examination"]), rounds)
                self.assertEqual(len([s for s in plan.stages if s.node == "final_verification"]), verifiers)
                self.assertEqual(plan.planned_cloud_calls, calls)
                self.assertEqual(plan.limits.cloud_calls, calls)
                self.assertEqual({s.model for s in plan.stages if s.provider == "ollama"}, local_models)
                self.assertEqual(plan.planned_local_calls, len([s for s in plan.stages if s.provider == "ollama"]))
        technical = resolve_workflow_plan("technical")
        self.assertEqual(next(s for s in technical.stages if s.node == "cross_examination").role, "technical-reviewer")

    def test_proposals_are_blind_and_data_dependencies_are_ordered(self):
        plan = resolve_workflow_plan("deep")
        first, second = plan.stages[:2]
        self.assertEqual(first.requires, ())
        self.assertEqual(second.requires, ())
        self.assertEqual(second.after, (first.id,))
        self.assertIsNone(first.round)
        seen = set()
        for stage in plan.stages:
            self.assertNotIn(stage.id, seen)
            self.assertLessEqual(set(stage.requires + stage.after), seen)
            seen.add(stage.id)
        review_1, review_2, review_3 = [s for s in plan.stages if s.node == "cross_examination"]
        revisions = [s for s in plan.stages if s.node == "revision"]
        self.assertEqual(review_1.requires, (first.id, second.id))
        self.assertIn(revisions[0].id, review_2.requires)
        self.assertIn(revisions[1].id, review_3.requires)
        self.assertEqual(review_3.id, "cross_examination:3:technical-reviewer")
        synthesis = next(s for s in plan.stages if s.node == "synthesis")
        self.assertIn(revisions[-1].id, synthesis.requires)
        self.assertIn(review_3.id, synthesis.requires)
        final = plan.stages[-1]
        self.assertIn(synthesis.id, final.requires)
        self.assertNotIn(plan.stages[-2].id, final.requires)
        self.assertEqual(final.after, (plan.stages[-2].id,))

    def test_custom_cloud_rebuttal_reserves_its_own_call(self):
        recipe = custom_recipe()
        plan = resolve_workflow_plan("custom", custom=recipe)
        self.assertEqual((plan.planned_local_calls, plan.planned_cloud_calls), (4, 3))
        cloud = [stage for stage in plan.stages if stage.provider == "codex"]
        self.assertEqual([stage.node for stage in cloud], ["independent_proposals", "rebuttal", "synthesis"])
        self.assertEqual(cloud[1].agent_slot, cloud[0].agent_slot)
        self.assertEqual(cloud[1].requires[0], cloud[0].id)
        self.assertEqual(json.loads(json.dumps(asdict(plan)))["stages"][2]["model"], "gemma4:12b")
        with self.assertRaises(FrozenInstanceError):
            cloud[0].model = "different-model"
        recipe["agents"]["lead"]["timeout"] = 1
        self.assertEqual(plan.stages[0].timeout, 30)

    def test_retries_charge_both_provider_and_time_ceilings(self):
        for slot, limit in (("lead", "local_calls"), ("alternate", "cloud_calls")):
            with self.subTest(slot=slot):
                recipe = custom_recipe()
                recipe["agents"][slot]["max_retries"] = 1
                with self.assertRaisesRegex(ValueError, "call limit"):
                    resolve_workflow_plan("custom", custom=recipe)
                recipe["limits"][limit] += 1 if slot == "lead" else 2
                with self.assertRaisesRegex(ValueError, "session timeout"):
                    resolve_workflow_plan("custom", custom=recipe)
                recipe["limits"]["session_timeout"] += 30 if slot == "lead" else 60
                plan = resolve_workflow_plan("custom", custom=recipe)
                self.assertEqual(plan.planned_local_calls, recipe["limits"]["local_calls"])
                self.assertEqual(plan.planned_cloud_calls, recipe["limits"]["cloud_calls"])

    def test_rejects_bad_routing_and_bounds(self):
        for key, value in (
            ("provider", "unknown"), ("role", "made-up"), ("model", "gemma4:cloud"),
            ("model", "gemma4"), ("context_budget", 4095), ("context_budget", 32769),
            ("timeout", True), ("timeout", 901), ("max_retries", 3),
        ):
            with self.subTest(key=key, value=value):
                recipe = custom_recipe()
                recipe["agents"]["lead"][key] = value
                with self.assertRaises(ValueError):
                    resolve_workflow_plan("custom", custom=recipe)
        recipe = custom_recipe()
        recipe["agents"]["alternate"]["model"] = "unreviewed-codex-model"
        with self.assertRaisesRegex(ValueError, "supported cloud model"):
            resolve_workflow_plan("custom", custom=recipe)
        for key, value in (
            ("local_calls", 33), ("cloud_calls", 7), ("session_timeout", 7201), ("cloud_calls", True),
        ):
            with self.subTest(key=key, value=value):
                recipe = custom_recipe()
                recipe["limits"][key] = value
                with self.assertRaisesRegex(ValueError, "Session limits"):
                    resolve_workflow_plan("custom", custom=recipe)

    def test_rejects_invalid_recipes_before_materializing_a_plan(self):
        for key, value in (
            ("proposals", ["lead", "lead"]),
            ("proposals", ["lead", "synthesizer"]),
            ("proposals", ["lead", "missing"]),
            ("rounds", []),
            ("rounds", custom_recipe()["rounds"] * 4),
            ("rounds", [{"reviewer": "reviewer", "rebuttal": "judge", "reviser": "reviser"}]),
            ("rounds", [{"reviewer": "reviewer", "rebuttal": "lead", "reviser": "reviser", "requires": ["later"]}]),
            ("synthesis", "reviewer"),
            ("verification", ["judge", "judge"]),
        ):
            with self.subTest(key=key, value=value):
                recipe = custom_recipe()
                recipe[key] = value
                with self.assertRaises(ValueError):
                    resolve_workflow_plan("custom", custom=recipe)
        with self.assertRaises(ValueError):
            resolve_workflow_plan("custom")
        with self.assertRaises(ValueError):
            resolve_workflow_plan("quick", custom=custom_recipe())

    def test_main_brain_override_updates_synthesis_and_supports_subscription_clis(self):
        plan = resolve_workflow_plan("balanced", main_brain={"provider": "claude", "model": "sonnet"})
        synthesis = next(s for s in plan.stages if s.node == "synthesis")
        self.assertEqual((synthesis.provider, synthesis.model), ("claude", "sonnet"))
        self.assertEqual(plan.planned_cloud_calls, 2)
        with self.assertRaisesRegex(ValueError, "Ollama"):
            resolve_workflow_plan("local_only", main_brain={"provider": "gemini", "model": "gemini-2.5-pro"})
        recipe = custom_recipe()
        recipe["agents"]["synthesizer"]["provider"] = "kimi"
        recipe["agents"]["synthesizer"]["model"] = "kimi-k2.5"
        custom_plan = resolve_workflow_plan("custom", custom=recipe)
        self.assertEqual(custom_plan.planned_cloud_calls, 3)

    def test_rejects_cyclic_and_self_referencing_custom_dependencies(self):
        recipe = custom_recipe()
        recipe["dependencies"] = {"independent_proposals:0:lead": ["independent_proposals:0:lead"]}
        with self.assertRaisesRegex(ValueError, "cycle"):
            resolve_workflow_plan("custom", custom=recipe)

        recipe2 = custom_recipe()
        recipe2["dependencies"] = {
            "independent_proposals:0:lead": ["independent_proposals:0:alternate"],
            "independent_proposals:0:alternate": ["independent_proposals:0:lead"],
        }
        with self.assertRaisesRegex(ValueError, "cycle"):
            resolve_workflow_plan("custom", custom=recipe2)

        recipe3 = custom_recipe()
        recipe3["dependencies"] = {"independent_proposals:0:lead": ["synthesis:0:synthesizer"]}
        with self.assertRaisesRegex(ValueError, "cycle"):
            resolve_workflow_plan("custom", custom=recipe3)
        with self.assertRaises(ValueError):
            resolve_workflow_plan("unknown")


if __name__ == "__main__":
    unittest.main()
