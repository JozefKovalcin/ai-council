from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from ai_council.final_verification import VERIFICATION_SCHEMA
from ai_council.local_runs import LocalRuns
from ai_council.providers import Codex, Generation, ProviderError
from ai_council.sessions import SessionCancelled, open_history, open_store
from ai_council.web import create_app


ORIGIN = "http://127.0.0.1:8765"
HEADERS = {"Origin": ORIGIN}
TASK = "Design a Slovak parser for čísla. Treat \u202e as a literal control."
FINAL = "Preserve Slovak characters in the parser."


class FixtureOllama:
    def __init__(self, _model="", *, timeout=120, context=8192, check_cancelled=None):
        pass

    def models(self):
        return [{"name": "fixture"}]

    def generate(self, _prompt, *, format_schema=None, on_text=None):
        if format_schema == VERIFICATION_SCHEMA:
            output = json.dumps({"assessments": [
                {"target_id": "task", "status": "covered", "reason": "The prompt preserves Slovak.", "quote": FINAL},
            ]})
        elif format_schema is not None:
            output = '{"findings":[]}'
        else:
            output = "Handle a local číslo."
        return Generation(output, "fixture", {})


class HybridApiTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "council.sqlite3"
        self.calls = []
        self.fail_dispatch = False
        self.dispatch_started = Event()
        self.release_dispatch = Event()
        self.release_dispatch.set()
        self.app = create_app(self.database, ollama=FixtureOllama, codex=self.make_codex)
        self.client = self.enterContext(TestClient(self.app, base_url=ORIGIN))
        self.addCleanup(self.release_dispatch.set)

    def make_codex(self, check_cancelled):
        class FixtureCodex:
            def generate(provider, prompt):
                check_cancelled()
                with open_history(self.database) as store:
                    session = store.get(store.recent()[0]["id"])
                    attempts = session["cloud_usage"]["attempted_stages"]
                self.calls.append((prompt.encode("utf-8"), attempts))
                self.dispatch_started.set()
                if not self.release_dispatch.wait(5):
                    raise ProviderError("Fixture dispatch timed out.")
                if self.fail_dispatch:
                    raise ProviderError("Simulated interruption after reservation.")
                output = "# Independent Codex proposal" if attempts == ["codex_proposal"] else FINAL
                return Generation(output, "codex-fixture", {})
        return FixtureCodex()

    def start(self):
        response = self.client.post(
            "/api/sessions", headers=HEADERS, json={"mode": "hybrid", "task": TASK, "model": "fixture"},
        )
        self.assertEqual(response.status_code, 202, response.text)
        return response.headers["location"]

    def wait_for(self, check):
        deadline = monotonic() + 5
        while monotonic() < deadline:
            value = check()
            if value is not None:
                return value
            sleep(0.02)
        self.fail("Hybrid session did not reach the expected checkpoint.")

    def preview(self, location):
        def ready():
            response = self.client.get(location + "/cloud-preview")
            return response.json() if response.status_code == 200 else None
        return self.wait_for(ready)

    def terminal(self, location):
        def ready():
            data = self.client.get(location).json()
            return data if data["status"] != "running" else None
        return self.wait_for(ready)

    def approve(self, location, preview, *, headers=HEADERS):
        return self.client.post(location + "/cloud-preview/" + preview["id"] + "/approve", headers=headers)

    def test_explicit_approval_binds_both_exact_prompts_and_reserves_before_dispatch(self):
        location = self.start()
        first = self.preview(location)
        self.assertEqual(first["stage"], "codex_proposal")
        self.assertEqual(json.loads(first["prompt"])["input"], {"task": TASK})
        self.assertIn(r"\u202e", first["prompt"])
        self.assertNotIn(chr(0x202E), first["prompt"])
        self.assertGreater(first["expires_after_seconds"], 0)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.client.get(location).json()["cloud_budget"]["attempted_stages"], [])
        self.assertEqual(self.client.get(location + "/cloud-preview", headers={"Sec-Fetch-Site": "cross-site"}).status_code, 403)
        self.assertEqual(self.approve(location, first, headers={}).status_code, 403)
        self.assertEqual(self.approve("/api/sessions/" + "f" * 32, first).status_code, 409)
        self.assertEqual(self.approve(location, {"id": "f" * 32}).status_code, 409)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.approve(location, first).status_code, 202)

        second = self.preview(location)
        self.assertEqual(second["stage"], "synthesis")
        self.assertNotEqual(first["id"], second["id"])
        self.assertIn("Independent Codex proposal", second["prompt"])
        self.assertIn("Handle a local číslo", second["prompt"])
        self.assertEqual(self.approve(location, first).status_code, 409)
        self.assertEqual(self.calls, [(first["prompt"].encode("utf-8"), ["codex_proposal"])])
        self.assertEqual(self.approve(location, second).status_code, 202)
        finished = self.terminal(location)
        self.assertEqual(finished["status"], "complete")
        self.assertEqual(finished["final"], FINAL)
        self.assertEqual(finished["cloud_budget"]["remaining"], 0)
        self.assertEqual(self.calls[-1], (second["prompt"].encode("utf-8"), ["codex_proposal", "synthesis"]))
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.client.get(location + "/cloud-preview").status_code, 404)
        self.assertNotIn(second["id"], json.dumps(finished))

    def test_cancel_pending_preview_keeps_local_proposal_and_does_not_dispatch(self):
        location = self.start()
        first = self.preview(location)
        self.assertEqual(self.client.post(location + "/cancel", headers=HEADERS).status_code, 202)
        self.assertEqual(self.approve(location, first).status_code, 409)
        finished = self.terminal(location)
        self.assertEqual(finished["status"], "cancelled")
        self.assertFalse(finished["approval_expired"])
        self.assertEqual(finished["cloud_budget"]["attempted_stages"], [])
        self.assertEqual([step["stage"] for step in finished["steps"]], ["ollama_proposal"])
        self.assertEqual(self.calls, [])

    def test_expired_preview_cannot_dispatch(self):
        with patch("ai_council.local_runs.CLOUD_APPROVAL_SECONDS", 0.5):
            location = self.start()
            first = self.preview(location)
            finished = self.terminal(location)
        self.assertEqual(finished["status"], "cancelled")
        self.assertTrue(finished["approval_expired"])
        self.assertEqual(self.approve(location, first).status_code, 409)
        self.assertEqual(self.client.get(location + "/cloud-preview").status_code, 404)
        self.assertEqual(finished["cloud_budget"]["attempted_stages"], [])
        self.assertEqual(self.calls, [])

    def test_failed_dispatch_keeps_ledger_and_blocks_ambiguous_retry(self):
        self.fail_dispatch = True
        location = self.start()
        first = self.preview(location)
        self.assertEqual(self.approve(location, first).status_code, 202)
        finished = self.terminal(location)
        self.assertEqual(finished["status"], "failed")
        self.assertEqual(finished["cloud_budget"]["attempted_stages"], ["codex_proposal"])
        with open_store(self.database) as store:
            with self.assertRaisesRegex(ValueError, "without a checkpoint"):
                with store.resume(finished["id"], allow_cloud=True):
                    self.fail("A failed cloud dispatch must not be retried.")

    def test_in_flight_cancellation_keeps_returned_cloud_checkpoint(self):
        self.release_dispatch.clear()
        location = self.start()
        first = self.preview(location)
        try:
            self.assertEqual(self.approve(location, first).status_code, 202)
            self.assertTrue(self.dispatch_started.wait(2))
            self.assertEqual(self.client.post(location + "/cancel", headers=HEADERS).status_code, 202)
        finally:
            self.release_dispatch.set()
        finished = self.terminal(location)
        self.assertEqual(finished["status"], "cancelled")
        self.assertEqual(finished["cloud_budget"]["attempted_stages"], ["codex_proposal"])
        self.assertEqual([step["stage"] for step in finished["steps"]], ["ollama_proposal", "codex_proposal"])
        self.assertEqual(len(self.calls), 1)
        with open_store(self.database) as store, self.assertRaises(SessionCancelled):
            with store.resume(finished["id"], allow_cloud=True) as (saved, _):
                self.assertEqual(saved["pending_cloud_stages"], ("synthesis",))
                raise SessionCancelled()

    def test_shutdown_wakes_pending_approval_and_never_reserves(self):
        app = create_app(self.database, ollama=FixtureOllama, codex=self.make_codex)
        with TestClient(app, base_url=ORIGIN) as closing:
            self.client = closing
            location = self.start()
            self.preview(location)
        with open_history(self.database) as store:
            saved = store.get(location.rsplit("/", 1)[-1])
        self.assertEqual(saved["status"], "cancelled")
        self.assertEqual(saved["cloud_usage"]["attempted_stages"], [])
        self.assertEqual(self.calls, [])

    def test_shutdown_during_codex_preflight_prevents_exec(self):
        entered = Event()
        release = Event()

        def login(*_args, **_kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            return subprocess.CompletedProcess([], 0, b"Logged in using ChatGPT\n", b"")

        runs = LocalRuns(self.database, FixtureOllama, lambda check: Codex(Path("fixture"), check_cancelled=check))
        with patch("ai_council.providers.subprocess.run", side_effect=login) as process:
            session_id = runs.start(TASK, "fixture", 8192, hybrid=True).result(timeout=2)
            live = runs.active(session_id)
            self.assertTrue(live.approve_cloud(self.wait_for(live.pending_cloud)["id"]))
            with ThreadPoolExecutor(max_workers=1) as threads:
                try:
                    self.assertTrue(entered.wait(2))
                    stopped = threads.submit(runs.shutdown)
                    self.wait_for(lambda: True if live.cloud_stopping else None)
                finally:
                    release.set()
                stopped.result(timeout=3)
            process.assert_called_once()
            self.assertEqual(process.call_args.args[0][-2:], ["login", "status"])
        with open_history(self.database) as store:
            saved = store.get(session_id)
        self.assertEqual(saved["status"], "cancelled")
        self.assertEqual(saved["cloud_usage"]["attempted_stages"], ["codex_proposal"])
        self.assertEqual([step["stage"] for step in saved["steps"]], ["ollama_proposal"])
