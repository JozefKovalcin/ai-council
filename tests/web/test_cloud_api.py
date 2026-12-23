from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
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
from ai_council.local_runs import CLOUD_APPROVAL_SECONDS, LocalRuns
from ai_council.providers import Codex, Generation, ProviderError
from ai_council.sessions import CloudApprovalExpired, SessionCancelled, open_history, open_store
from ai_council.web import create_app


ORIGIN = "http://127.0.0.1:8765"
HEADERS = {"Origin": ORIGIN}
TASK = "Design a Slovak parser for čísla. Treat \u202e as a literal control."
FINAL = "Preserve Slovak characters in the parser."


class FixtureOllama:
    def __init__(self, _model="", *, timeout=120, context=8192, check_cancelled=None):
        pass

    def models(self):
        return [{"name": "fixture"}, {"name": "gemma4:12b"}]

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


class FixtureCodexForPreflight:
    def __init__(self, _check_cancelled):
        pass

    def generate(self, _prompt):
        raise AssertionError("This test must inject a preflight failure.")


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

    def make_codex(self, check_cancelled, **_settings):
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

    def start(self, **fields):
        response = self.client.post(
            "/api/sessions", headers=HEADERS,
            json={"mode": "hybrid", "task": TASK, "model": "fixture", **fields},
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
            return data if data["status"] not in {"running", "pausing"} else None
        return self.wait_for(ready)

    def approve(self, location, preview, *, headers=HEADERS):
        return self.client.post(location + "/cloud-preview/" + preview["id"] + "/approve", headers=headers)

    def test_quick_approves_only_synthesis_and_resumes_verification_without_codex(self):
        generate = FixtureOllama.generate

        def stop_verification(ollama, prompt, *, format_schema=None, on_text=None):
            if format_schema == VERIFICATION_SCHEMA:
                raise ProviderError("Simulated local verification interruption.")
            return generate(ollama, prompt, format_schema=format_schema, on_text=on_text)

        with patch.object(FixtureOllama, "generate", stop_verification):
            response = self.client.post("/api/sessions/preset", headers=HEADERS,
                                        json={"preset": "quick", "task": TASK})
            self.assertEqual(response.status_code, 202, response.text)
            location = response.headers["location"]
            payload = self.preview(location)
            self.assertEqual((payload["stage"], payload["attempt"], payload["limit"]), ("synthesis", 1, 1))
            self.assertIn("Handle a local číslo.", payload["prompt"])
            self.assertEqual(self.calls, [])
            before = self.client.get(location).json()
            self.assertEqual(before["preset"], "quick")
            self.assertEqual(before["cloud_budget"]["attempted_stages"], [])
            self.assertEqual(before["local_budget"]["limit"], 6)
            self.assertEqual(self.approve(location, payload).status_code, 202)
            failed = self.terminal(location)

        self.assertEqual(failed["status"], "failed", failed)
        self.assertEqual(self.calls, [(payload["prompt"].encode("utf-8"), ["synthesis"])])
        self.assertNotEqual(self.approve(location, payload).status_code, 202)
        revisions = {key: failed["execution"][key] for key in ("state_revision", "execution_revision")}
        resumed = self.client.post(location + "/resume", headers=HEADERS, json=revisions)
        self.assertEqual(resumed.status_code, 202, resumed.text)
        completed = self.terminal(location)
        self.assertEqual(completed["status"], "complete", completed)
        self.assertEqual(completed["final"], FINAL)
        self.assertEqual(completed["cloud_budget"]["attempted_stages"], ["synthesis"])
        self.assertEqual(len(self.calls), 1)

    def test_quick_cancellation_during_cleanup_keeps_cloud_dispatch_outcome(self):
        for outcome, attempted in (("not_dispatched", []), ("ambiguous", ["synthesis"])):
            with self.subTest(outcome=outcome):
                cleaning = Event()
                release_cleanup = Event()

                @contextmanager
                def pause_cleanup(client, **_settings):
                    try:
                        yield client
                    finally:
                        cleaning.set()
                        self.assertTrue(release_cleanup.wait(5))

                def codex(check_cancelled, **_settings):
                    return FixtureCodexForPreflight(check_cancelled)

                database = self.database.with_name(f"{outcome}.sqlite3")
                app = create_app(database, ollama=FixtureOllama, codex=codex)
                error = ProviderError("Simulated Codex failure.", outcome=outcome)
                with (
                    TestClient(app, base_url=ORIGIN) as client,
                    patch.object(FixtureCodexForPreflight, "generate", side_effect=error),
                    patch("ai_council.local_runs.local_model_session", pause_cleanup),
                ):
                    self.client = client
                    response = client.post("/api/sessions/preset", headers=HEADERS,
                                           json={"preset": "quick", "task": TASK})
                    self.assertEqual(response.status_code, 202, response.text)
                    location = response.headers["location"]
                    try:
                        self.assertEqual(self.approve(location, self.preview(location)).status_code, 202)
                        self.assertTrue(cleaning.wait(2))
                        active = client.get(location).json()
                        self.assertEqual(active["cloud_budget"]["attempted_stages"], ["synthesis"])
                        self.assertEqual(client.post(location + "/cancel", headers=HEADERS).status_code, 202)
                    finally:
                        release_cleanup.set()
                    finished = self.terminal(location)

                self.assertEqual(finished["status"], "cancelled")
                self.assertEqual(finished["cloud_budget"]["attempted_stages"], attempted)
                self.assertEqual(finished["resumable"], outcome == "not_dispatched")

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

    def test_exact_cloud_approvals_include_only_the_selected_frozen_snapshot(self):
        def save_snapshot(text, scope):
            selection = {"selections": [{"kind": "prompt", "text": text}]}
            preview = self.client.post("/api/project-context/preview", headers=HEADERS, json=selection)
            self.assertEqual(preview.status_code, 200, preview.text)
            reviewed = preview.json()
            saved = self.client.post("/api/project-context/snapshots", headers=HEADERS, json={
                **selection, "expected_sha256": reviewed["sha256"], "scope": scope,
            })
            self.assertEqual(saved.status_code, 201, saved.text)
            return saved.json()["id"], reviewed["items"]

        save_snapshot("Private fixture for local use only.", "local_only")
        selected, items = save_snapshot("Reviewed attachment with Slovak text: číslo.", "cloud_allowed")
        location = self.start(context_snapshot_id=selected)
        first = self.preview(location)
        self.assertEqual(self.calls, [])
        self.assertEqual(json.loads(first["prompt"])["input"]["project_context"], items)
        self.assertEqual(self.approve(location, first).status_code, 202)
        second = self.preview(location)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(json.loads(second["prompt"])["input"]["project_context"], items)
        self.assertEqual(self.approve(location, second).status_code, 202)
        self.assertEqual(self.terminal(location)["status"], "complete")
        self.assertEqual([body for body, _ in self.calls], [first["prompt"].encode(), second["prompt"].encode()])
        self.assertTrue(all(b"Private fixture" not in body for body, _ in self.calls))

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

    def test_cancel_supersedes_pause_during_in_flight_codex_call(self):
        self.release_dispatch.clear()
        location = self.start()
        try:
            self.assertEqual(self.approve(location, self.preview(location)).status_code, 202)
            self.assertTrue(self.dispatch_started.wait(2))
            self.assertEqual(self.client.post(location + "/pause", headers=HEADERS).status_code, 202)
            self.assertEqual(self.client.post(location + "/cancel", headers=HEADERS).status_code, 202)
        finally:
            self.release_dispatch.set()
        finished = self.terminal(location)
        self.assertEqual(finished["status"], "cancelled")
        self.assertEqual([step["stage"] for step in finished["steps"]], ["ollama_proposal", "codex_proposal"])

    def test_approval_expires_during_preflight_before_exec(self):
        runs = LocalRuns(self.database, FixtureOllama, lambda check: Codex(Path("fixture"), check_cancelled=check))
        with patch("ai_council.local_runs.monotonic") as clock:
            clock.return_value = 10

            def finish_login(*_args):
                clock.return_value += CLOUD_APPROVAL_SECONDS

            with (
                patch.object(Codex, "_policy_version", return_value="0.172.0"),
                patch.object(Codex, "_check_authentication", side_effect=finish_login),
                patch("ai_council.providers._execute_codex") as execute,
            ):
                session_id = runs.start(TASK, "fixture", 8192, hybrid=True).result(timeout=2)
                try:
                    live = runs.active(session_id)
                    self.assertTrue(live.approve_cloud(self.wait_for(live.pending_cloud)["id"]))
                    self.wait_for(lambda: True if runs.active(session_id) is None else None)
                finally:
                    runs.shutdown()
                execute.assert_not_called()
        with open_history(self.database) as store:
            saved = store.get(session_id)
        self.assertEqual(saved["status"], "cancelled")
        self.assertEqual(saved["error"], str(CloudApprovalExpired()))
        self.assertEqual(saved["cloud_usage"]["attempted_stages"], [])

    def test_definitive_preflight_failure_releases_reservation_and_allows_resume(self):
        error = ProviderError("Login unavailable.", code="provider_authentication", outcome="not_dispatched")
        with patch.object(FixtureCodexForPreflight, "generate", side_effect=error):
            app = create_app(self.database, ollama=FixtureOllama, codex=FixtureCodexForPreflight)
            with TestClient(app, base_url=ORIGIN) as client:
                self.client = client
                location = self.start()
                self.assertEqual(self.approve(location, self.preview(location)).status_code, 202)
                self.assertEqual(self.terminal(location)["status"], "failed")
        with open_store(self.database) as store, self.assertRaises(SessionCancelled):
            with store.resume(location.rsplit("/", 1)[-1], allow_cloud=True) as (saved, _):
                self.assertEqual(saved["cloud_usage"]["attempted_stages"], [])
                self.assertEqual(saved["pending_cloud_stages"], ("codex_proposal", "synthesis"))
                raise SessionCancelled()

    def test_pause_during_preflight_keeps_session_resumable_without_spending_budget(self):
        entered = Event()
        release = Event()

        def finish_login(*_args):
            entered.set()
            self.assertTrue(release.wait(5))

        def codex(check):
            return Codex(Path("fixture"), check_cancelled=check, launch_guard=check)

        with (
            patch.object(Codex, "_policy_version", return_value="0.172.0"),
            patch.object(Codex, "_check_authentication", side_effect=finish_login),
            patch("ai_council.providers.subprocess.Popen") as spawn,
            TestClient(create_app(self.database, ollama=FixtureOllama, codex=codex), base_url=ORIGIN) as client,
        ):
            self.client = client
            location = self.start()
            try:
                self.assertEqual(self.approve(location, self.preview(location)).status_code, 202)
                self.assertTrue(entered.wait(2))
                self.assertEqual(self.client.post(location + "/pause", headers=HEADERS).status_code, 202)
            finally:
                release.set()
            saved = self.terminal(location)
        spawn.assert_not_called()
        self.assertEqual(saved["status"], "paused")
        self.assertEqual(saved["cloud_budget"]["attempted_stages"], [])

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
        with (
            patch.object(Codex, "_policy_version", return_value="0.172.0"),
            patch("ai_council.providers.subprocess.run", side_effect=login) as process,
        ):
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
        self.assertEqual(saved["cloud_usage"]["attempted_stages"], [])
        self.assertEqual([step["stage"] for step in saved["steps"]], ["ollama_proposal"])


class MultiProviderApiTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "council.sqlite3"
        self.dispatched = []

        def make_provider(name):
            dispatched = self.dispatched

            def factory(check_cancelled, *, model=None, **_settings):
                class FakeCloud:
                    def generate(self, prompt, *, format_schema=None):
                        check_cancelled()
                        dispatched.append((name, model, format_schema is not None))
                        if format_schema is not None:
                            return Generation('{"findings":[]}', model, {})
                        text = FINAL if "candidates" in prompt or "revised_ollama_proposal" in prompt else f"{name} proposal."
                        return Generation(text, model, {})
                return FakeCloud()
            return factory

        from ai_council.providers import ProviderHealth

        self.app = create_app(
            self.database,
            ollama=FixtureOllama,
            codex=make_provider("codex"),
            cloud_providers={
                "claude": make_provider("claude"),
                "gemini": make_provider("gemini"),
                "kimi": make_provider("kimi"),
            },
            cloud_health={
                pid: (lambda: ProviderHealth("1.0.0", True))
                for pid in ("codex", "claude", "gemini", "kimi")
            },
        )
        self.client = self.enterContext(TestClient(self.app, base_url=ORIGIN))

    def wait_for(self, check):
        deadline = monotonic() + 5
        while monotonic() < deadline:
            value = check()
            if value is not None:
                return value
            sleep(0.02)
        self.fail("Multi-provider session did not reach expected state.")

    def test_providers_endpoint_lists_ollama_and_subscription_clis(self):
        response = self.client.get("/api/providers")
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual([item["id"] for item in data["providers"]], ["ollama", "codex", "claude", "gemini", "kimi"])
        self.assertIn("gemma4:12b", data["local_models"])

    def test_configurable_council_routes_proposer_reviewer_and_main_brain_with_approvals(self):
        response = self.client.post(
            "/api/sessions", headers=HEADERS,
            json={
                "task": TASK,
                "model": "fixture",
                "mode": "hybrid",
                "main_brain": {"provider": "claude", "model": "sonnet"},
                "council_members": [
                    {"provider": "gemini", "model": "gemini-2.5-pro", "role": "proposer"},
                    {"provider": "kimi", "model": "kimi-k2.5", "role": "reviewer"},
                ],
            },
        )
        self.assertEqual(response.status_code, 202, response.text)
        location = response.headers["location"]

        expected = [
            ("gemini", "Gemini via Gemini CLI", "cloud_proposal:gemini", 1, 3),
            ("kimi", "Kimi via Kimi CLI", "cloud_review:kimi", 2, 3),
            ("claude", "Claude via Claude Code CLI", "synthesis", 3, 3),
        ]
        for provider, destination, stage, attempt, limit in expected:
            def find_preview():
                r = self.client.get(location + "/cloud-preview")
                if r.status_code != 200:
                    return None
                data = r.json()
                return data if data["stage"] == stage else None
            preview = self.wait_for(find_preview)
            self.assertEqual(preview["provider"], provider)
            self.assertEqual(preview["destination"], destination)
            self.assertEqual((preview["attempt"], preview["limit"]), (attempt, limit))
            approve = self.client.post(location + "/cloud-preview/" + preview["id"] + "/approve", headers=HEADERS)
            self.assertEqual(approve.status_code, 202)

        def completed():
            d = self.client.get(location).json()
            return d if d["status"] == "complete" else None
        detail = self.wait_for(completed)
        self.assertEqual(detail["council_config"]["main_brain"]["provider"], "claude")
        self.assertEqual(detail["cloud_budget"]["attempted_stages"], [
            "cloud_proposal:gemini", "cloud_review:kimi", "synthesis",
        ])
        self.assertEqual(self.dispatched, [
            ("gemini", "gemini-2.5-pro", False),
            ("kimi", "kimi-k2.5", True),
            ("claude", "sonnet", False),
        ])
        exported = self.client.get(location + "/export?format=json").json()
        self.assertEqual(exported["council_config"]["main_brain"]["model"], "sonnet")
        self.assertEqual(len(exported["council_config"]["council_members"]), 2)
