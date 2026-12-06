from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from fastapi.testclient import TestClient

from ai_council.providers import Generation, ProviderError
from ai_council.sessions import open_store
from ai_council.web import create_app
from ai_council.workflow import run_council


class FixtureModel:
    def __init__(self, *outputs):
        self.outputs = iter(outputs)

    def generate(self, prompt, *, format_schema=None):
        output = next(self.outputs)
        if isinstance(output, Exception):
            raise output
        return Generation(output, "browser-test-model", {})


class HistoryApiTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / "missing-parent" / "test.sqlite3"
        self.client = TestClient(create_app(self.database), base_url="http://127.0.0.1")
        self.addCleanup(self.client.close)

    def test_missing_database_serves_empty_history_without_initializing_store(self):
        history = self.client.get("/api/sessions")
        self.assertEqual(history.status_code, 200)
        self.assertEqual(history.json(), [])
        self.assertEqual(self.client.get("/api/sessions/" + "a" * 32).status_code, 404)
        self.assertFalse(self.database.parent.exists())

    def test_lists_recent_sessions_and_shows_legacy_and_v3_checkpoint_snapshots(self):
        with open_store(self.database) as store:
            with store.session("Old task", "fixture", None, hybrid=False) as (old, save):
                run_council("Old task", FixtureModel("Proposal", '{"findings":[]}', "Old synthesis"), checkpoint=save)
            with store.session("New task", "fixture", None, hybrid=False, workflow_version=3) as (new, save):
                run_council(
                    "New task", FixtureModel(
                        "Proposal", '{"findings":[]}', "New synthesis",
                        '{"assessments":[{"target_id":"task","status":"unresolved","reason":"Gap","quote":""}]}',
                    ),
                    checkpoint=save, workflow_version=3,
                )
            with self.assertRaises(ProviderError):
                with store.session("Failed task", "fixture", None, hybrid=False, workflow_version=3) as (failed, save):
                    run_council(
                        "Failed task", FixtureModel(
                            "Proposal", '{"findings":[]}', "Saved draft", ProviderError("Sensitive diagnostic"),
                        ),
                        checkpoint=save, workflow_version=3,
                    )

        before = self.database.read_bytes()
        history = self.client.get("/api/sessions")
        self.assertEqual(history.headers["cache-control"], "no-store")
        self.assertEqual([row["id"] for row in history.json()], [failed, new, old])
        self.assertTrue(all("error" not in row for row in history.json()))
        legacy = self.client.get(f"/api/sessions/{old}").json()
        self.assertEqual(legacy["final"], "Old synthesis")
        self.assertIsNone(legacy["final_verification"])
        latest = self.client.get(f"/api/sessions/{new}").json()
        self.assertEqual(latest["final"], "New synthesis")
        self.assertEqual(latest["final_verification"]["unresolved_targets"], ["task"])
        self.assertEqual(latest["steps"][-1]["stage"], "final_verification")
        partial = self.client.get(f"/api/sessions/{failed}").json()
        self.assertIsNone(partial["final"])
        self.assertEqual(partial["steps"][-1]["text"], "Saved draft")
        self.assertNotIn("error", partial)
        self.assertEqual(self.database.read_bytes(), before)

    def test_incompatible_database_is_distinct_from_empty_history(self):
        self.database.parent.mkdir()
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("PRAGMA user_version=1")
        result = self.client.get("/api/sessions")
        self.assertEqual(result.status_code, 503)
        self.assertNotIn(str(self.database), result.text)

    def test_invalid_checkpoint_returns_a_generic_error(self):
        with open_store(self.database) as store:
            with store.session("Task", "fixture", None, hybrid=False) as (session, save):
                save({"stage": "ollama_proposal", "text": "Draft", "usage": {"input_tokens": "Private diagnostic"}})
        result = self.client.get(f"/api/sessions/{session}")
        self.assertEqual(result.status_code, 503)
        self.assertNotIn("Private diagnostic", result.text)

    def test_reading_a_running_session_preserves_its_status_and_synthesis(self):
        task = "Test an active verification."
        with open_store(self.database) as store:
            with store.session(task, "fixture", None, hybrid=False, workflow_version=3) as (session, save):
                with self.assertRaises(ProviderError):
                    run_council(
                        task, FixtureModel("Proposal", '{"findings":[]}', "Saved draft", ProviderError("Paused")),
                        checkpoint=save, workflow_version=3,
                    )
                result = self.client.get(f"/api/sessions/{session}").json()
                self.assertEqual(result["status"], "running")
                self.assertIsNone(result["final"])
                self.assertEqual(result["steps"][-1]["text"], "Saved draft")
                self.assertEqual(store.recent()[0]["status"], "running")

    def test_rejects_foreign_host_and_unsafe_cross_origin_embedding(self):
        foreign = self.client.get("/api/sessions", headers={"Host": "example.invalid"})
        self.assertEqual(foreign.status_code, 400)
        cross_origin = self.client.get("/api/sessions", headers={"Origin": "https://example.invalid"})
        self.assertNotIn("access-control-allow-origin", cross_origin.headers)
        self.assertEqual(cross_origin.headers["cross-origin-resource-policy"], "same-origin")
        self.assertIn("frame-ancestors 'none'", cross_origin.headers["content-security-policy"])


if __name__ == "__main__":
    unittest.main()
