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

    def test_pinned_agent_catalog_applies_to_preset_preview_and_runtime(self):
        import json
        from time import monotonic, sleep
        from ai_council.providers import Generation

        root = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        database = root / "council.sqlite3"
        origin = "http://127.0.0.1:8765"
        headers = {"Origin": origin}
        seen_calls = []

        def ollama(model="", **_kwargs):
            class FakeOllama:
                def models(self):
                    return [{"name": "gemma4:12b"}, {"name": "gpt-oss:20b"}]

                def running_models(self):
                    return []

                def generate(self, prompt, *, format_schema=None, on_text=None, options=None):
                    parsed = json.loads(prompt)
                    seen_calls.append((model, parsed["instructions"], options))
                    fields = (format_schema or {}).get("properties", {})
                    if "findings" in fields:
                        output = '{"findings":[]}'
                    elif "assessments" in fields:
                        output = json.dumps({"assessments": [{
                            "target_id": "task", "status": "covered",
                            "reason": "Checked.", "quote": "Validate CSV offline.",
                        }]})
                    else:
                        output = "Validate CSV offline."
                    return Generation(output, model, {})

            return FakeOllama()

        with TestClient(create_app(database, ollama=ollama), base_url=origin) as client:
            baseline = client.get("/api/agents").json()
            updated_agents = [
                {
                    **entry,
                    "model": "gpt-oss:20b",
                    "instructions": "Always include rollback steps.",
                    "generation": {"temperature": 0.25},
                } if entry["id"] == "lead-architect" else entry
                for entry in baseline["agents"]
            ]
            saved = client.post("/api/agents", headers=headers, json={"revision": 1, "agents": updated_agents})
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(saved.json()["revision"], 2)

            preview = client.post(
                "/api/workflow-plans/preview", headers=headers,
                json={"preset": "local_only", "context": 8192},
            )
            self.assertEqual(preview.status_code, 200, preview.text)
            self.assertEqual(preview.json()["plan"]["stages"][0]["model"], "gpt-oss:20b")

            started = client.post(
                "/api/sessions/preset", headers=headers,
                json={"preset": "local_only", "task": "Validate CSV offline.", "context": 8192},
            )
            self.assertEqual(started.status_code, 202, started.text)
            location = started.headers["Location"]
            deadline = monotonic() + 5
            while True:
                detail = client.get(location)
                self.assertEqual(detail.status_code, 200, detail.text)
                body = detail.json()
                if body["status"] not in ("running", "pausing") or monotonic() >= deadline:
                    break
                sleep(0.02)

            self.assertEqual(body["status"], "complete", body)
            self.assertEqual(body["agent_catalog_revision"], 2)
            lead_model, lead_instructions, lead_options = seen_calls[0]
            self.assertEqual(lead_model, "gpt-oss:20b")
            self.assertIn("Always include rollback steps.", lead_instructions)
            self.assertEqual(lead_options, {"temperature": 0.25})

            # Advancing catalog to revision 3 must leave earlier session pinned to revision 2.
            rev3_agents = [
                {**entry, "instructions": "New revision three instructions."}
                if entry["id"] == "lead-architect" else entry
                for entry in updated_agents
            ]
            rev3 = client.post("/api/agents", headers=headers, json={"revision": 2, "agents": rev3_agents})
            self.assertEqual(rev3.status_code, 200, rev3.text)
            reloaded = client.get(location)
            self.assertEqual(reloaded.status_code, 200, reloaded.text)
            self.assertEqual(reloaded.json()["agent_catalog_revision"], 2)
            self.assertEqual(reloaded.json()["status"], "complete")
