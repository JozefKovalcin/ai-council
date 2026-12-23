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
