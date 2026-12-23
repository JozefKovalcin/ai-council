import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from ai_council.agents import default_agents, encode_catalog
from ai_council.sessions import open_store


class AgentCatalogTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd()))) / "council.sqlite3"

    def test_defaults_roundtrip_and_persist_previous_assignments(self):
        defaults = default_agents()
        self.assertEqual(len(defaults), 10)
        self.assertEqual(json.loads(encode_catalog(defaults)), defaults)
        with open_store(self.path) as store:
            with store.session("first", "fixture", None, hybrid=False) as (first_id, _):
                pass
            catalog = store.agents.get()
            catalog["agents"][0]["model"] = "chosen-local:latest"
            self.assertEqual(store.agents.replace(catalog["revision"], catalog["agents"]), 2)
            with store.session("second", "fixture", None, hybrid=False) as (second_id, _):
                pass
            first = store.get(first_id)["agent_catalog_revision"]
            second = store.get(second_id)["agent_catalog_revision"]
            self.assertEqual((first, second), (1, 2))
            self.assertEqual(store.agents.get(first)["agents"][0]["model"], defaults[0]["model"])
            self.assertEqual(store.agents.get(second)["agents"][0]["model"], "chosen-local:latest")

    def test_rejects_invalid_import_without_advancing_catalog(self):
        with open_store(self.path) as store:
            configured = store.agents.get()["agents"]
            bad = [
                {"provider": "cloud"}, {"model": "unsuitable:cloud"}, {"capabilities": ["shell"]},
                {"stages": ["external-program"]}, {"context_budget": True}, {"retry_policy": {"max_retries": 50}},
                {"output_schema": {"type": "object", "$ref": "https://example.test/x"},
                 "capabilities": ["generate", "structured_output"]},
            ]
            for fields in bad:
                with self.subTest(fields=fields), self.assertRaises(ValueError):
                    store.agents.replace(1, [{**configured[0], **fields}, *configured[1:]])
            with self.assertRaisesRegex(ValueError, "unique"):
                store.agents.replace(1, configured + configured[:1])
            with self.assertRaisesRegex(ValueError, "revision changed"):
                store.agents.replace(2, configured)
            self.assertEqual(store.agents.get(), {"revision": 1, "agents": configured})

    def test_accepts_claude_gemini_and_kimi_profiles(self):
        with open_store(self.path) as store:
            configured = store.agents.get()["agents"]
            updated = [
                {**configured[0], "provider": "claude", "model": "sonnet"},
                {**configured[1], "provider": "gemini", "model": "gemini-2.5-pro"},
                {**configured[2], "provider": "kimi", "model": "kimi-k2.5"},
                *configured[3:],
            ]
            self.assertEqual(store.agents.replace(1, updated), 2)
            with self.assertRaises(ValueError):
                store.agents.replace(2, [{**updated[0], "capabilities": ["generate", "stream_text"]}, *updated[1:]])

    def test_catalog_overrides_empty_for_defaults_and_tracks_changes(self):
        from ai_council.agents import append_role_instructions, catalog_overrides

        defaults = default_agents()
        self.assertEqual(catalog_overrides(None), {})
        self.assertEqual(catalog_overrides(defaults), {})

        modified = [dict(entry) for entry in defaults]
        modified[0] = {
            **modified[0],
            "model": "gpt-oss:20b",
            "instructions": "Always include rollback verification.",
            "timeout": 90,
            "retry_policy": {"max_retries": 1},
            "generation": {"temperature": 0.2},
        }
        overrides = catalog_overrides(modified)
        self.assertEqual(set(overrides), {"lead-architect"})
        self.assertEqual(overrides["lead-architect"]["model"], "gpt-oss:20b")
        self.assertEqual(overrides["lead-architect"]["provider"], "ollama")
        self.assertEqual(overrides["lead-architect"]["timeout"], 90)
        self.assertEqual(overrides["lead-architect"]["max_retries"], 1)
        self.assertEqual(overrides["lead-architect"]["generation"], {"temperature": 0.2})
        self.assertIn(
            "Pinned role instructions (Lead Architect): Always include rollback verification.",
            append_role_instructions("Base prompt.", overrides["lead-architect"]),
        )
        self.assertEqual(append_role_instructions("Base prompt.", None), "Base prompt.")
