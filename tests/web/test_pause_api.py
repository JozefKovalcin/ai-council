import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest

from fastapi.testclient import TestClient

from ai_council.final_verification import VERIFICATION_SCHEMA
from ai_council.providers import CODEX_DEFAULT_MODEL, Generation, ProviderError
from ai_council.requirements import manual_requirements
from ai_council.sessions import open_store
from ai_council.web import create_app
from ai_council.workload import workspace_workload


ORIGIN = "http://127.0.0.1:8765"
HEADERS = {"Origin": ORIGIN}
TASK = "Validate the input CSV offline."
FINAL = "Check CSV records locally."


class PauseApiTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory(dir=Path.cwd()))
        self.database = Path(directory) / "council.sqlite3"
        self.started = Event()
        self.release = Event()
        self.block_proposal = False
        self.block_cloud = False
        self.fail_verify = False
        self.fail_cloud = False
        self.local_calls = []
        self.cloud_calls = []
        self.cloud_initializations = 0

    def client(self):
        return TestClient(create_app(self.database, ollama=self.ollama, codex=self.codex), base_url=ORIGIN)

    def ollama(self, _model="", *, timeout=120, context=8192, check_cancelled=None):
        owner = self

        class Fixture:
            def models(self):
                return [{"name": "fixture"}]

            def generate(self, prompt, *, format_schema=None, on_text=None):
                inputs = json.loads(prompt)["input"]
                if format_schema == VERIFICATION_SCHEMA:
                    stage = "final_verification"
                    if owner.fail_verify:
                        raise ProviderError("Fixture interrupted final verification.")
                    output = json.dumps({"assessments": [
                        {"target_id": "task", "status": "covered", "reason": "Local work is explicit.", "quote": FINAL},
                    ]})
                elif format_schema is not None:
                    stage, output = "cross_examination", '{"findings":[]}'
                elif "ollama_review" in inputs:
                    stage, output = "synthesis", FINAL
                else:
                    stage, output = "ollama_proposal", "Use a local parser."
                owner.local_calls.append((stage, context, timeout))
                if stage == "ollama_proposal" and owner.block_proposal:
                    owner.started.set()
                    if not owner.release.wait(5):
                        raise ProviderError("Fixture did not leave its blocked stage.")
                return Generation(output, "fixture", {})

        return Fixture()

    def codex(self, check_cancelled):
        self.cloud_initializations += 1
        owner = self

        class Fixture:
            def generate(self, prompt):
                check_cancelled()
                owner.cloud_calls.append(prompt)
                if owner.block_cloud:
                    owner.started.set()
                    if not owner.release.wait(5):
                        raise ProviderError("Fixture cloud response was never released.")
                if owner.fail_cloud:
                    raise ProviderError("Fixture error after reservation.")
                output = FINAL if "revised_ollama_proposal" in json.loads(prompt)["input"] else "Independent fixture proposal."
                return Generation(output, "codex-fixture", {})

        return Fixture()

    def start(self, client, mode="local"):
        response = client.post("/api/sessions", json={
            "task": TASK, "model": "fixture", "mode": mode, "context": 16384,
        }, headers=HEADERS)
        self.assertEqual(response.status_code, 202, response.text)
        return response.headers["location"]

    def wait(self, fetch, predicate):
        deadline = monotonic() + 5
        while monotonic() < deadline:
            response = fetch()
            if predicate(response):
                return response.json()
            sleep(0.02)
        self.fail(f"Session did not reach expected state. Last response: {response.text}")

    def status(self, client, location, status):
        return self.wait(lambda: client.get(location), lambda response: response.json().get("status") == status)

    def preview(self, client, location):
        return self.wait(lambda: client.get(location + "/cloud-preview"), lambda response: response.status_code == 200)

    def approve(self, client, location, preview):
        return client.post(f"{location}/cloud-preview/{preview['id']}/approve", headers=HEADERS)

    def resume(self, client, location, detail, *, headers=HEADERS, state_revision=None):
        execution = detail["execution"]
        body = {
            "execution_revision": execution["execution_revision"],
            "state_revision": execution["state_revision"] if state_revision is None else state_revision,
        }
        return client.post(location + "/resume", json=body, headers=headers)

    def test_pauses_after_checkpoint_and_resumes_after_server_restart(self):
        self.block_proposal = True
        with self.client() as client:
            location = self.start(client)
            try:
                self.assertTrue(self.started.wait(2))
                self.assertEqual(client.post(location + "/pause").status_code, 403)
                self.assertEqual(client.post(location + "/pause", headers=HEADERS).status_code, 202)
                self.assertEqual(client.get(location).json()["status"], "pausing")
                self.assertEqual(client.post(location + "/pause", headers=HEADERS).status_code, 409)
            finally:
                self.release.set()
            paused = self.status(client, location, "paused")
            self.assertEqual([step["stage"] for step in paused["steps"]], ["ollama_proposal"])
            self.assertEqual(self.local_calls, [("ollama_proposal", 16384, 120)])
            self.assertTrue(paused["resumable"])
            self.assertFalse(paused["live"])

        with self.client() as restarted:
            self.assertEqual(restarted.get(location).json()["execution"], paused["execution"])
            cursor = paused["execution"]["state_revision"] - 1
            stream = restarted.get(location + "/events", headers={"Last-Event-ID": str(cursor)})
            self.assertIn(f"id: {cursor + 1}", stream.text)
            data = [json.loads(line.removeprefix("data: ")) for line in stream.text.splitlines() if line.startswith("data: ")]
            self.assertEqual([event["kind"] for event in data if event], ["session_paused"])
            self.assertNotIn(TASK, stream.text)
            self.assertEqual(self.resume(restarted, location, paused, headers={}).status_code, 403)
            self.assertEqual(self.resume(restarted, location, paused, state_revision=cursor).status_code, 409)
            accepted = self.resume(restarted, location, paused)
            self.assertEqual(accepted.status_code, 202, accepted.text)
            self.assertEqual(accepted.headers["location"], location)
            self.assertEqual(self.resume(restarted, location, paused).status_code, 409)
            self.assertEqual(self.status(restarted, location, "complete")["final"], FINAL)
        self.assertEqual([call[0] for call in self.local_calls], [
            "ollama_proposal", "cross_examination", "synthesis", "final_verification",
        ])
        self.assertTrue(all(call[1:] == (16384, 120) for call in self.local_calls))
        self.assertEqual(self.cloud_initializations, 0)

    def test_pause_discards_preview_and_resume_requires_fresh_exact_approval(self):
        with self.client() as client:
            location = self.start(client, "hybrid")
            first = self.preview(client, location)
            self.assertEqual(first["model"], CODEX_DEFAULT_MODEL)
            self.assertEqual(client.post(location + "/pause", headers=HEADERS).status_code, 202)
            self.assertEqual(self.approve(client, location, first).status_code, 409)
            paused = self.status(client, location, "paused")
            self.assertEqual(paused["cloud_budget"]["attempted_stages"], [])
            self.assertEqual(self.cloud_calls, [])
            self.assertEqual(client.get(location + "/cloud-preview").status_code, 404)

        with self.client() as restarted:
            accepted = self.resume(restarted, location, paused)
            self.assertEqual(accepted.status_code, 202, accepted.text)
            fresh = self.preview(restarted, location)
            self.assertNotEqual(fresh["id"], first["id"])
            self.assertEqual(fresh["prompt"], first["prompt"])
            self.assertEqual(self.approve(restarted, location, first).status_code, 409)
            self.assertEqual(self.approve(restarted, location, fresh).status_code, 202)
            synthesis = self.preview(restarted, location)
            self.assertEqual(synthesis["stage"], "synthesis")
            self.assertEqual(self.cloud_calls, [fresh["prompt"]])
            self.assertEqual(self.approve(restarted, location, synthesis).status_code, 202)
            completed = self.status(restarted, location, "complete")
        self.assertEqual(self.cloud_calls, [fresh["prompt"], synthesis["prompt"]])
        self.assertEqual(completed["cloud_budget"]["attempted_stages"], ["codex_proposal", "synthesis"])

    def test_in_flight_cloud_attempt_checkpoints_before_pause(self):
        self.block_cloud = True
        with self.client() as client:
            location = self.start(client, "hybrid")
            proposal = self.preview(client, location)
            try:
                self.assertEqual(self.approve(client, location, proposal).status_code, 202)
                self.assertTrue(self.started.wait(2))
                self.assertEqual(client.post(location + "/pause", headers=HEADERS).status_code, 202)
                self.assertEqual(client.get(location).json()["status"], "pausing")
            finally:
                self.release.set()
            paused = self.status(client, location, "paused")
            self.assertEqual([step["stage"] for step in paused["steps"]], ["ollama_proposal", "codex_proposal"])
            self.assertEqual(paused["cloud_budget"]["attempted_stages"], ["codex_proposal"])
            self.assertEqual(self.resume(client, location, paused).status_code, 202)
            synthesis = self.preview(client, location)
            self.assertEqual(synthesis["stage"], "synthesis")
            self.assertEqual(self.cloud_calls, [proposal["prompt"]])
            self.assertEqual(self.approve(client, location, synthesis).status_code, 202)
            self.assertEqual(self.status(client, location, "complete")["final"], FINAL)
        self.assertEqual(self.cloud_calls, [proposal["prompt"], synthesis["prompt"]])

    def test_resume_after_saved_hybrid_synthesis_never_initializes_codex(self):
        self.fail_verify = True
        with self.client() as client:
            location = self.start(client, "hybrid")
            for _ in range(2):
                self.assertEqual(self.approve(client, location, self.preview(client, location)).status_code, 202)
            failed = self.status(client, location, "failed")
            self.assertTrue(failed["resumable"])
            self.fail_verify = False
            accepted = self.resume(client, location, failed)
            self.assertEqual(accepted.status_code, 202, accepted.text)
            self.assertEqual(self.status(client, location, "complete")["final"], FINAL)
            self.assertEqual(client.get(location + "/cloud-preview").status_code, 404)
        self.assertEqual(self.cloud_initializations, 1)
        self.assertEqual(len(self.cloud_calls), 2)

    def test_resume_refuses_ambiguous_dispatch_before_initializing_provider(self):
        self.fail_cloud = True
        with self.client() as client:
            location = self.start(client, "hybrid")
            self.assertEqual(self.approve(client, location, self.preview(client, location)).status_code, 202)
            failed = self.status(client, location, "failed")
            self.assertFalse(failed["resumable"])
            response = self.resume(client, location, failed)
            self.assertEqual(response.status_code, 409, response.text)
            self.assertIn("uncertain", response.json()["detail"])
        self.assertEqual(self.cloud_initializations, 1)
        self.assertEqual(len(self.cloud_calls), 1)

    def test_startup_reconciles_an_abandoned_worker_before_browser_resume(self):
        with open_store(self.database) as store:
            with store.session(TASK, "fixture", None, hybrid=False, workflow_version=3,
                               context=16384, timeout=120) as (session, checkpoint):
                checkpoint({"stage": "ollama_proposal", "provider": "ollama", "text": "Use a local parser."})
        with self.client() as client:
            location = f"/api/sessions/{session}"
            interrupted = client.get(location).json()
            self.assertEqual(interrupted["status"], "interrupted")
            self.assertTrue(interrupted["resumable"])
            self.assertEqual(self.local_calls, [])
            accepted = self.resume(client, location, interrupted)
            self.assertEqual(accepted.status_code, 202, accepted.text)
            self.assertEqual(self.status(client, location, "complete")["final"], FINAL)
        self.assertEqual([call[0] for call in self.local_calls], ["cross_examination", "synthesis", "final_verification"])

    def test_browser_can_resume_after_external_worker_disappears_post_startup(self):
        with open_store(self.database) as store:
            with store.session(TASK, "fixture", None, hybrid=False, workflow_version=3,
                               context=16384, timeout=120) as (session, checkpoint):
                checkpoint({"stage": "ollama_proposal", "provider": "ollama", "text": "Use a local parser."})
        location = f"/api/sessions/{session}"
        with workspace_workload(self.database.with_suffix(".lock")):
            client = self.enterContext(self.client())
            active = client.get(location).json()
            self.assertFalse(active["recovery_required"])
            self.assertFalse(active["resumable"])
        abandoned = client.get(location).json()
        self.assertEqual(abandoned["status"], "running")
        self.assertTrue(abandoned["recovery_required"])
        self.assertTrue(abandoned["resumable"])
        response = self.resume(client, location, abandoned)
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(self.status(client, location, "complete")["final"], FINAL)

    def test_stale_requirements_block_resume_even_before_any_checkpoint(self):
        with open_store(self.database) as store:
            session = store.prepare(TASK, "fixture", manual_requirements([TASK]))
            with self.assertRaises(ProviderError):
                with store.session(TASK, "fixture", None, hybrid=False, prepared_id=session, revision=1,
                                   context=16384, timeout=120):
                    raise ProviderError("Fixture failed before its first checkpoint.")
            store.revise_requirements(session, 1, requirement_id="R001", interpretation="Make no network calls.")
        with self.client() as client:
            location = f"/api/sessions/{session}"
            failed = client.get(location).json()
            self.assertFalse(failed["resumable"])
            self.assertEqual(self.resume(client, location, failed).status_code, 409)
        self.assertEqual(self.local_calls, [])

    def test_cancel_paused_discards_no_saved_checkpoint(self):
        with self.client() as client:
            location = self.start(client, "hybrid")
            self.preview(client, location)
            self.assertEqual(client.post(location + "/pause", headers=HEADERS).status_code, 202)
            self.status(client, location, "paused")
            self.assertEqual(client.post(location + "/cancel", headers=HEADERS).status_code, 202)
            cancelled = self.status(client, location, "cancelled")
            self.assertEqual([step["stage"] for step in cancelled["steps"]], ["ollama_proposal"])
            self.assertEqual(cancelled["cloud_budget"]["attempted_stages"], [])
        self.assertEqual(self.cloud_calls, [])
