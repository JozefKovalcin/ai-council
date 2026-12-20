from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fastapi.testclient import TestClient

from ai_council.web import create_app


class AgentApiTests(unittest.TestCase):
    def test_revision_reads_validation_origin_and_atomic_import(self):
        root = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        database = root / "test.sqlite3"
        origin = "http://127.0.0.1"
        client = self.enterContext(TestClient(create_app(database), base_url=origin))
        url = "/api/agents"
        baseline = client.get(url).json()
        self.assertEqual(len(baseline["agents"]), 10)
        self.assertFalse(database.exists())
        self.assertEqual(client.get(url, headers={"Origin": "http://example.test"}).status_code, 403)
        self.assertEqual(client.post(url, json=baseline).status_code, 403)
        invalid = {**baseline, "agents": [*baseline["agents"], baseline["agents"][0]]}
        self.assertEqual(client.post(url, json=invalid, headers={"Origin": origin}).status_code, 422)
        self.assertEqual(client.get(url).json(), baseline)
        candidate = {**baseline["agents"][0], "id": "new-architect", "display_name": "New Architect"}
        change = {**baseline, "agents": [*baseline["agents"], candidate]}
        stored = client.post(url, json=change, headers={"Origin": origin})
        self.assertEqual(stored.status_code, 200)
        self.assertEqual(stored.json()["revision"], 2)
        self.assertEqual(client.get(url + "?revision=1").json(), baseline)
        self.assertEqual(client.post(url, json=change, headers={"Origin": origin}).status_code, 409)
        self.assertEqual(client.get(url).json()["agents"][-1], candidate)
