from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from unittest.mock import Mock

from fastapi.testclient import TestClient

from ai_council.providers import Generation, ProviderError
from ai_council.sessions import open_store
from ai_council.web import create_app
from ai_council.workflow import LOCAL_ONLY_PRESET_WORKFLOW


ORIGIN = "http://127.0.0.1:8765"
ENDPOINT = "/api/workflow-plans/preview"
START = "/api/sessions/preset"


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
            local = client.post(ENDPOINT, headers={"Origin": ORIGIN}, json={"preset": "local_only"}).json()
            self.assertTrue(local["execution_available"])
            self.assertEqual(local["plan"]["planned_cloud_calls"], 0)
            self.assertEqual(client.get("/api/sessions").json(), [])
        self.assertFalse(database.exists())
        ollama.assert_not_called()
        codex.assert_not_called()

    def test_expired_preset_is_not_resumable(self):
        root = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        database = root / "council.sqlite3"
        with open_store(database) as store:
            with self.assertRaises(ProviderError):
                with store.session(
                    "Design a local CSV validator.", "gemma4:12b", None, hybrid=False,
                    workflow_version=LOCAL_ONLY_PRESET_WORKFLOW, pin_local_budget=True, context=8192,
                ) as (session_id, _save):
                    raise ProviderError("Fixture stopped before generation.")

        ollama = Mock()
        with TestClient(create_app(database, ollama=ollama), base_url=ORIGIN) as client:
            location = f"/api/sessions/{session_id}"
            before = client.get(location).json()
            self.assertTrue(before["resumable"])
            with open_store(database) as store, store.connection:
                store.connection.execute(
                    "UPDATE sessions SET created_at=? WHERE id=?", ("2000-01-01 00:00:00", session_id),
                )
            after = client.get(location).json()
            self.assertFalse(after["resumable"])
            self.assertTrue(after["preset_expired"])
            resume = client.post(location + "/resume", headers={"Origin": ORIGIN}, json={
                key: after["execution"][key] for key in ("state_revision", "execution_revision")
            })
            self.assertEqual(resume.status_code, 409, resume.text)
            self.assertIn("time limit expired", resume.json()["detail"])
        ollama.assert_not_called()

    def test_rejects_foreign_origin_invalid_recipe_and_oversized_body(self):
        root = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        app = create_app(root / "council.sqlite3")
        with TestClient(app, base_url=ORIGIN) as client:
            def preview(origin, payload):
                return client.post(ENDPOINT, headers={"Origin": origin}, json=payload)

            self.assertEqual(preview("http://foreign.test", {"preset": "quick"}).status_code, 403)
            self.assertEqual(preview(ORIGIN, {"preset": "custom", "custom": {}}).status_code, 422)
            self.assertEqual(preview(ORIGIN, {"preset": "x" * 20_000}).status_code, 413)

    def test_preset_start_requires_local_only_and_installed_models(self):
        root = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        database = root / "council.sqlite3"
        ollama = Mock()
        ollama.return_value.models.return_value = [{"name": "gemma4:12b"}]
        codex = Mock()
        with TestClient(create_app(database, ollama=ollama, codex=codex), base_url=ORIGIN) as client:
            payload = {"preset": "local_only", "task": "Design a local CSV validator."}
            self.assertEqual(client.post(START, json=payload).status_code, 403)
            for fields in ({"mode": "hybrid"}, {"model": "gemma4:12b"}, {"preset": "balanced"}, {"task": " "}):
                result = client.post(START, headers={"Origin": ORIGIN}, json={**payload, **fields})
                self.assertEqual(result.status_code, 422, result.text)
            ollama.assert_not_called()
            missing = client.post(START, headers={"Origin": ORIGIN}, json=payload)
            self.assertEqual(missing.status_code, 422, missing.text)
            self.assertIn("gpt-oss:20b", missing.json()["detail"])
            self.assertEqual(client.get("/api/sessions").json(), [])
        ollama.return_value.generate.assert_not_called()
        codex.assert_not_called()

    def test_preset_starts_and_exposes_a_completed_local_session(self):
        root = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        outputs = iter([
            "First independent draft.", "Second independent draft.",
            '{"findings":[{"category":"assumption","severity":"important","requirement_ids":[],'
            '"source":"independent_proposals:0:independent-analyst","quote":"Second independent draft.",'
            '"summary":"The alternative makes an unsupported assumption.",'
            '"recommendation":"Confirm how the validator handles quoted fields."}]}',
            '{"findings":[]}',
            "Validate CSV without a network connection.",
            '{"assessments":[{"target_id":"task","status":"covered","reason":"The solution is local.",'
            '"quote":"Validate CSV without a network connection."}]}',
        ])

        def ollama(model="", **_kwargs):
            provider = Mock()
            provider.models.return_value = [{"name": "gemma4:12b"}, {"name": "gpt-oss:20b"}]
            provider.generate.side_effect = lambda *_args, **_kwargs: Generation(next(outputs), model, {})
            return provider

        codex = Mock()
        app = create_app(root / "council.sqlite3", ollama=ollama, codex=codex)
        with TestClient(app, base_url=ORIGIN) as client:
            response = client.post(START, headers={"Origin": ORIGIN},
                                   json={"preset": "local_only", "task": "Design a local CSV validator."})
            self.assertEqual(response.status_code, 202, response.text)
            location = response.headers["Location"]
            deadline = monotonic() + 5
            while True:
                details = client.get(location)
                self.assertEqual(details.status_code, 200, details.text)
                result = details.json()
                if result["status"] != "running" or monotonic() >= deadline:
                    break
                sleep(0.02)

            self.assertEqual(result["status"], "complete", result)
            self.assertEqual(result["template"], "master_prompt")
            self.assertEqual(result["preset"], "local_only")
            self.assertIsNone(result["cloud_budget"])
            self.assertEqual(result["local_budget"]["charged"], 6)
            self.assertEqual(result["final"], "Validate CSV without a network connection.")
            self.assertEqual(result["steps"][0]["agent_slot"], "lead-architect")
            self.assertEqual(result["steps"][2]["round"], 1)
            self.assertEqual(result["converged_at_round"], 2)
            self.assertEqual(result["steps"][3]["provider"], "system")
            self.assertEqual(result["findings"][0]["round"], 1)
            self.assertEqual(result["findings"][0]["classification"], "assumption")
            self.assertEqual(result["rebuttals"][0]["decision"], "unresolved")
            self.assertEqual(result["rebuttals"][0]["proposal_author"], "independent-analyst")
            self.assertIsNone(result["rebuttals"][0]["responded_by"])
            self.assertEqual(client.get("/api/sessions").json()[0]["preset"], "local_only")
            self.assertEqual(client.get(location + "/export").status_code, 200)
        codex.assert_not_called()
