from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from fastapi.testclient import TestClient

from ai_council.web import create_app


ORIGIN = "http://127.0.0.1:8765"
ENDPOINT = "/api/workflow-plans/preview"


class WorkflowPlanApiTests(unittest.TestCase):
    def test_preview_reads_no_provider_and_creates_no_session(self):
        root = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        database = root / "council.sqlite3"
        ollama = Mock()
        codex = Mock()
        app = create_app(database, ollama=ollama, codex=codex)
        with TestClient(app, base_url=ORIGIN) as client:
            response = client.post(ENDPOINT, headers={"Origin": ORIGIN}, json={"preset": "balanced"})
            self.assertEqual(response.status_code, 200, response.text)
            preview = response.json()
            self.assertFalse(preview["execution_available"])
            self.assertEqual(preview["plan"]["preset"], "balanced")
            self.assertGreater(preview["plan"]["planned_cloud_calls"], 0)
            self.assertLessEqual(preview["plan"]["planned_cloud_calls"], preview["plan"]["limits"]["cloud_calls"])
            self.assertEqual(client.get("/api/sessions").json(), [])
        self.assertFalse(database.exists())
        ollama.assert_not_called()
        codex.assert_not_called()

    def test_rejects_foreign_origin_invalid_recipe_and_oversized_body(self):
        root = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        app = create_app(root / "council.sqlite3")
        with TestClient(app, base_url=ORIGIN) as client:
            def preview(origin, payload):
                return client.post(ENDPOINT, headers={"Origin": origin}, json=payload)

            self.assertEqual(preview("http://foreign.test", {"preset": "quick"}).status_code, 403)
            self.assertEqual(preview(ORIGIN, {"preset": "custom", "custom": {}}).status_code, 422)
            self.assertEqual(preview(ORIGIN, {"preset": "x" * 20_000}).status_code, 413)
