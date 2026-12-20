from pathlib import Path
from subprocess import run
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from ai_council.sessions import open_store
from ai_council.web import create_app


ORIGIN = "http://127.0.0.1:8765"
HEADERS = {"Origin": ORIGIN}
ENDPOINT = "/api/project-context"


class ProjectContextApiTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        run(["git", "init", "--quiet", str(root)], check=True, capture_output=True)
        self.database = root / "state" / "council.sqlite3"
        self.source = root / "source.txt"
        self.source.write_text("Original context.", encoding="utf-8")
        self.enterContext(patch("ai_council.project_routes.PROJECT_ROOT", root))
        self.enterContext(patch("ai_council.local_runs.LocalRuns.models", return_value=["fixture"]))
        self.client = self.enterContext(TestClient(create_app(self.database), base_url=ORIGIN))

    def preview(self, selection):
        response = self.client.post(f"{ENDPOINT}/preview", headers=HEADERS, json=selection)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["sha256"]

    def save(self, selection, digest, scope="local_only"):
        return self.client.post(f"{ENDPOINT}/snapshots", headers=HEADERS, json={
            **selection, "expected_sha256": digest, "scope": scope,
        })

    def test_file_changes_require_new_review_and_snapshot_stays_frozen(self):
        selection = {"selections": [{"kind": "file", "path": "source.txt"}]}
        before = self.preview(selection)
        self.source.write_text("Updated source.", encoding="utf-8")
        self.assertEqual(self.save(selection, before).status_code, 409)
        after = self.preview(selection)
        self.assertNotEqual(before, after)
        result = self.save(selection, after)
        self.assertEqual(result.status_code, 201, result.text)
        snapshot_id = result.json()["id"]
        self.source.write_text("Later source.", encoding="utf-8")
        with open_store(self.database) as store:
            with store.session("Task", "fixture", None, hybrid=False, context_snapshot_id=snapshot_id) as (session_id, _):
                self.assertEqual(store.context_for_session(session_id)["items"][0]["text"], "Updated source.")
        self.assertNotIn("Updated source.", self.client.get(f"{ENDPOINT}/snapshots").text)

    def test_session_rejects_context_scope_and_size_before_generation(self):
        selection = {"selections": [{"kind": "prompt", "text": "é" * 2800}]}
        digest = self.preview(selection)
        snapshot_id = self.save(selection, digest).json()["id"]
        base = {"task": "Synthetic task.", "model": "fixture", "context": 8192, "context_snapshot_id": snapshot_id}
        for mode, detail in [("hybrid", "approved for its Codex previews"), ("local", "exceed the chosen Ollama context")]:
            with self.subTest(mode=mode):
                response = self.client.post("/api/sessions", headers=HEADERS, json={**base, "mode": mode})
                self.assertEqual(response.status_code, 409, response.text)
                self.assertIn(detail, response.json()["detail"])
        with open_store(self.database) as store:
            self.assertEqual(store.recent(), [])
