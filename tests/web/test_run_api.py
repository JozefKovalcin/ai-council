from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from ai_council.local_runs import LiveRun, LocalRuns
from ai_council.providers import Generation, ProviderError
from ai_council.sessions import SCHEMA_VERSION, SessionStore, open_store
from ai_council.web import create_app
from ai_council.workflow import run_council
from ai_council.workload import local_workload


ORIGIN = "http://127.0.0.1:8765"
TASK = "Design a local CSV validator."
BODY = {"task": TASK, "model": "fixture:local-tag"}


class FixtureOllama:
    def __init__(self):
        self.started = Event()
        self.release = Event()
        self.review_started = Event()
        self.release_review = Event()
        self.unavailable = False
        self.fail_review = False
        self.block_review = False
        self.contexts = []
        self.outputs = iter([
            "Draft", '{"findings":[]}', "Validate the CSV locally.",
            '{"assessments":[{"target_id":"task","status":"covered","reason":"Local validation is explicit.",'
            '"quote":"Validate the CSV locally."}]}',
        ])

    def models(self):
        if self.unavailable:
            raise ProviderError("Private diagnostic")
        return [{"name": BODY["model"], "private": "metadata"}]

    def generate(self, prompt, *, format_schema=None, on_text=None):
        output = next(self.outputs)
        if not self.started.is_set():
            if on_text:
                on_text(output[:2])
            self.started.set()
            if not self.release.wait(5):
                raise ProviderError("Fixture timed out.")
        elif output == '{"findings":[]}':
            if self.block_review:
                self.review_started.set()
                if not self.release_review.wait(5):
                    raise ProviderError("Fixture review timed out.")
            if self.fail_review:
                raise ProviderError("Private diagnostic")
        if on_text:
            on_text(output)
        return Generation(output, BODY["model"], {})

    def __call__(self, _model="", _timeout=120, *, context=8192, **_kwargs):
        self.contexts.append(context)
        return self


class RunApiTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / "council.sqlite3"
        self.client_factory = FixtureOllama()
        app = create_app(self.database, ollama=self.client_factory)
        self.client = self.enterContext(TestClient(app, base_url=ORIGIN))
        self.addCleanup(self.client_factory.release.set)
        self.addCleanup(self.client_factory.release_review.set)

    def start(self, body=BODY):
        return self.client.post("/api/sessions", json=body, headers={"Origin": ORIGIN})

    def wait_for_terminal(self, location):
        deadline = monotonic() + 5
        while monotonic() < deadline:
            result = self.client.get(location).json()
            if result["status"] != "running":
                return result
            sleep(0.02)
        self.fail("Browser run did not reach a terminal state.")

    def test_returns_after_durable_start_and_blocks_concurrent_runs(self):
        models = self.client.get("/api/models")
        self.assertEqual(models.json(), [BODY["model"]])
        started = self.start({**BODY, "context": 16384})
        self.assertEqual(started.status_code, 202)
        location = started.headers["location"]
        session_id = started.json()["id"]
        try:
            self.assertTrue(self.client_factory.started.wait(2))
            self.assertEqual(self.client.get(location).json()["status"], "running")
            self.assertEqual(self.start().status_code, 409)
            self.assertEqual(len(self.client.get("/api/sessions").json()), 1)
        finally:
            self.client_factory.release.set()
            result = self.wait_for_terminal(location)
        self.assertIn(16384, self.client_factory.contexts)
        self.assertEqual(result["mode"], "local")
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["final"], "Validate the CSV locally.")
        self.assertEqual(result["final_verification"]["status"], "covered")
        self.assertEqual(result["local_budget"], {"limit": 7, "charged": 4, "remaining": 3, "recorded": 4})
        report = self.client.get(location + "/export").json()
        self.assertEqual(report["local_usage"]["charged"], 4)
        self.assertEqual({attempt["outcome"] for attempt in report["local_usage"]["attempts"]}, {"succeeded"})
        self.assertEqual(
            [step["local_attempt_id"] for step in report["steps"] if step["provider"] == "ollama"],
            [attempt["id"] for attempt in report["local_usage"]["attempts"]],
        )
        with open_store(self.database) as store:
            self.assertIsNone(store.get(session_id)["cloud_usage"])

    def test_existing_cli_lock_prevents_dispatch(self):
        with local_workload(self.database.with_suffix(".lock")):
            self.assertEqual(self.start().status_code, 409)
        self.assertFalse(self.client_factory.started.is_set())
        self.assertFalse(self.database.exists())

    def test_rejects_untrusted_origins_and_bad_json_before_dispatch(self):
        for origin in [None, "http://localhost:8765", "http://127.0.0.1:8766", "https://foreign.invalid"]:
            headers = {} if origin is None else {"Origin": origin}
            result = self.client.post("/api/sessions", json=BODY, headers=headers)
            self.assertEqual(result.status_code, 403, origin)
        for body in [
            {**BODY, "allow_cloud": True}, {**BODY, "context": 4096},
            {**BODY, "task": "ť" * 1501}, {**BODY, "task": "   "},
        ]:
            self.assertEqual(self.start(body).status_code, 422)
        headers = {"Origin": ORIGIN, "Content-Type": "application/json"}
        self.assertEqual(self.client.post("/api/sessions", content=b"{", headers=headers).status_code, 422)
        surrogate = br'{"task":"\ud800","model":"fixture:local-tag"}'
        self.assertEqual(self.client.post("/api/sessions", content=surrogate, headers=headers).status_code, 422)
        self.assertEqual(self.client.post("/api/sessions", content=b" " * 25000, headers=headers).status_code, 413)
        self.assertEqual(self.client.post("/api/sessions", data=BODY, headers={"Origin": ORIGIN}).status_code, 415)
        self.assertFalse(self.client_factory.started.is_set())
        self.assertFalse(self.database.exists())

    def test_unknown_or_unavailable_model_never_creates_a_session(self):
        self.assertEqual(self.start({**BODY, "model": "remote:cloud"}).status_code, 422)
        self.client_factory.unavailable = True
        for response in [self.client.get("/api/models"), self.start()]:
            self.assertEqual(response.status_code, 503)
            self.assertNotIn("Private diagnostic", response.text)
        self.assertFalse(self.database.exists())

    def test_failed_run_keeps_completed_checkpoints(self):
        self.client_factory.fail_review = True
        self.client_factory.release.set()
        started = self.start()
        self.assertEqual(started.status_code, 202)
        result = self.wait_for_terminal(started.headers["location"])
        self.assertEqual(result["status"], "failed")
        self.assertEqual([step["stage"] for step in result["steps"]], ["ollama_proposal"])
        self.assertNotIn("Private diagnostic", str(result))

    def test_startup_recovers_abandoned_session_only_when_cli_lock_is_available(self):
        with open_store(self.database) as store:
            with store.session(TASK, BODY["model"], None, hybrid=False) as (session_id, _):
                pass
        location = f"/api/sessions/{session_id}"
        with local_workload(self.database.with_suffix(".lock")):
            with TestClient(create_app(self.database, ollama=self.client_factory), base_url=ORIGIN) as reopened:
                self.assertEqual(reopened.get(location).json()["status"], "running")
        with TestClient(create_app(self.database, ollama=self.client_factory), base_url=ORIGIN) as restarted:
            self.assertEqual(restarted.get(location).json()["status"], "interrupted")

    def test_submit_does_not_change_foreign_database_at_the_current_schema_version(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            db.execute("CREATE TABLE sessions (status TEXT NOT NULL)")
            db.execute("INSERT INTO sessions VALUES ('running')")
        original = self.database.read_bytes()
        self.assertEqual(self.start().status_code, 503)
        self.assertEqual(self.database.read_bytes(), original)
        self.assertFalse(self.client_factory.started.is_set())

    def test_shutdown_waits_for_current_checkpoint_and_stops_before_review(self):
        runs = LocalRuns(self.database, self.client_factory)
        session_id = runs.start(TASK, BODY["model"], 8192).result(timeout=2)
        self.assertTrue(self.client_factory.started.wait(2))
        with ThreadPoolExecutor(max_workers=1) as runner:
            shutdown = runner.submit(runs.shutdown)
            try:
                self.assertTrue(runs.stopping.wait(2))
                self.assertFalse(shutdown.done())
            finally:
                self.client_factory.release.set()
            shutdown.result(timeout=3)
        with open_store(self.database) as store:
            result = store.get(session_id)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual([step["stage"] for step in result["steps"]], ["ollama_proposal"])

    def test_cancel_is_owned_same_origin_and_preserves_saved_stages(self):
        self.client_factory.block_review = True
        self.client_factory.fail_review = True
        self.client_factory.release.set()
        accepted = self.start()
        location = accepted.headers["location"]
        try:
            self.assertTrue(self.client_factory.review_started.wait(2))
            self.assertTrue(self.client.get(location).json()["live"])
            other_stream = self.client.get("/api/sessions/" + "f" * 32 + "/events")
            self.assertIn("event: finished", other_stream.text)
            self.assertNotIn("event: progress", other_stream.text)
            self.assertEqual(self.client.get(location + "/events", headers={"Sec-Fetch-Site": "cross-site"}).status_code, 403)
            headers = {"Origin": ORIGIN}
            self.assertEqual(self.client.post(location + "/cancel").status_code, 403)
            self.assertEqual(self.client.post(location + "/cancel", headers={"Origin": "http://localhost:8765"}).status_code, 403)
            self.assertEqual(self.client.post("/api/sessions/" + "f" * 32 + "/cancel", headers=headers).status_code, 409)
            self.assertEqual(self.client.post(location + "/cancel", headers=headers).status_code, 202)
            self.assertEqual(self.client.post(location + "/cancel", headers=headers).status_code, 202)
        finally:
            self.client_factory.release_review.set()
        result = self.wait_for_terminal(location)
        self.assertEqual(result["status"], "cancelled")
        self.assertFalse(result["live"])
        self.assertEqual([step["stage"] for step in result["steps"]], ["ollama_proposal"])
        self.assertEqual(self.client.post(location + "/cancel", headers=headers).status_code, 409)
        stream = self.client.get(location + "/events")
        self.assertEqual(stream.status_code, 200)
        self.assertTrue(stream.headers["content-type"].startswith("text/event-stream"))
        self.assertIn("event: finished", stream.text)
        self.assertNotIn("Draft", stream.text)

    def test_cancel_interrupts_generation_at_next_fragment(self):
        accepted = self.start()
        location = accepted.headers["location"]
        try:
            self.assertTrue(self.client_factory.started.wait(2))
            self.assertEqual(self.client.post(location + "/cancel", headers={"Origin": ORIGIN}).status_code, 202)
        finally:
            self.client_factory.release.set()
        outcome = self.wait_for_terminal(location)
        self.assertEqual(outcome["status"], "cancelled")
        self.assertEqual(outcome["steps"], [])

    def test_final_checkpoint_wins_a_concurrent_cancel_request(self):
        live = LiveRun("fixture")
        writing = Event()
        finish = Event()
        cancelling = Event()

        def save(_step):
            writing.set()
            self.assertTrue(finish.wait(2))

        def cancel():
            cancelling.set()
            return live.cancel()

        with ThreadPoolExecutor(max_workers=2) as workers:
            checkpoint = workers.submit(live.checkpoint, save, {"stage": "final_verification"})
            try:
                self.assertTrue(writing.wait(2))
                request = workers.submit(cancel)
                self.assertTrue(cancelling.wait(2))
            finally:
                finish.set()
            checkpoint.result(timeout=2)
            self.assertFalse(request.result(timeout=2))

    def test_live_snapshot_limits_prose_and_withholds_structured_json(self):
        live = LiveRun("fixture")
        live.begin("ollama_proposal")
        live.append("ollama_proposal", "🧪" * 2001)
        self.assertEqual(live.snapshot()["text"], "🧪" * 2000)
        live.begin("cross_examination")
        live.append("cross_examination", '{"private":"unvalidated"}')
        self.assertEqual(live.snapshot()["text"], "")

    def test_cancel_retries_a_busy_terminal_write(self):
        terminal_write = SessionStore._set_terminal_state
        writes = []

        def lock_once(store, session_id, status, detail, *, owner):
            writes.append(status)
            if len(writes) == 1:
                error = sqlite3.OperationalError("database is locked")
                error.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise error
            terminal_write(store, session_id, status, detail, owner=owner)

        with patch.object(SessionStore, "_set_terminal_state", lock_once):
            location = self.start().headers["location"]
            try:
                self.assertTrue(self.client_factory.started.wait(2))
                self.assertEqual(self.client.post(location + "/cancel", headers={"Origin": ORIGIN}).status_code, 202)
            finally:
                self.client_factory.release.set()
            self.assertEqual(self.wait_for_terminal(location)["status"], "cancelled")
        self.assertEqual(writes, ["cancelled", "cancelled"])

    def test_failed_terminal_write_reports_recovery_and_cli_resume_reconciles(self):
        with (
            patch.object(SessionStore, "_set_terminal_state", side_effect=sqlite3.OperationalError("Private path")),
            self.assertLogs("ai_council.local_runs", level="WARNING") as logged,
        ):
            location = self.start().headers["location"]
            try:
                self.assertTrue(self.client_factory.started.wait(2))
                self.assertEqual(self.client.post(location + "/cancel", headers={"Origin": ORIGIN}).status_code, 202)
            finally:
                self.client_factory.release.set()
            deadline = monotonic() + 5
            while monotonic() < deadline:
                detail = self.client.get(location).json()
                if detail["recovery_required"]:
                    break
                sleep(0.02)
            self.assertTrue(detail["recovery_required"])
            self.assertFalse(detail["live"])
        self.assertNotIn("Private path", str(logged.output))
        model = FixtureOllama()
        model.release.set()
        with local_workload(self.database.with_suffix(".lock")), open_store(self.database) as store:
            store.mark_interrupted()
            with store.resume(location.rsplit("/", 1)[-1]) as (saved, checkpoint):
                run_council(TASK, model, checkpoint=checkpoint, before_local=checkpoint.reserve_local,
                            workflow_version=saved["workflow_version"])
        completed = self.client.get(location).json()
        self.assertEqual(completed["status"], "complete")
        self.assertFalse(completed["recovery_required"])

    def test_opt_in_smaller_fallback_recovers_from_oom_and_keeps_full_context(self):
        gib = 2 ** 30
        seen_calls = []

        class OomOllama:
            def __init__(self, model="", *, timeout=120, context=8192, check_cancelled=None):
                self.model = model
                self.context = context

            def models(self):
                return [
                    {"name": "gpt-oss:20b", "size": int(12.85 * gib)},
                    {"name": "gemma4:12b", "size": int(7.47 * gib)},
                ]

            def generate(self, prompt, *, format_schema=None, on_text=None):
                seen_calls.append((self.model, self.context))
                if self.model == "gpt-oss:20b":
                    raise ProviderError(
                        "Ollama ran out of memory for this model and context.",
                        code="resource_exhausted", retryable=False, outcome="failed",
                    )
                if format_schema is not None and "assessments" in format_schema.get("properties", {}):
                    return Generation(
                        '{"assessments":[{"target_id":"task","status":"covered","reason":"ok","quote":"Fallback final."}]}',
                        self.model, {},
                    )
                if format_schema is not None:
                    return Generation('{"findings":[]}', self.model, {})
                return Generation("Fallback final.", self.model, {})

        hw = {
            "ram_bytes": 32 * gib,
            "available_ram_bytes": 24 * gib,
            "display_adapters": [{"name": "RX 9070 XT", "dedicated_vram_bytes": 16 * gib}],
        }
        with patch("ai_council.local_runs.hardware_inventory", return_value=hw):
            app = create_app(self.database, ollama=OomOllama)
            with TestClient(app, base_url=ORIGIN) as client:
                # Without opt-in, OOM must fail closed without switching models.
                r1 = client.post(
                    "/api/sessions", headers={"Origin": ORIGIN},
                    json={"task": TASK, "model": "gpt-oss:20b", "context": 8192},
                )
                self.assertEqual(r1.status_code, 202)
                loc1 = r1.headers["location"]
                deadline = monotonic() + 5
                d1 = None
                while monotonic() < deadline:
                    d1 = client.get(loc1).json()
                    if d1["status"] not in ("running", "pausing"):
                        break
                    sleep(0.02)
                self.assertEqual(d1["status"], "failed")
                self.assertEqual(seen_calls, [("gpt-oss:20b", 8192)])

                seen_calls.clear()
                # With opt-in, OOM switches to gemma4:12b at the exact same 8192 context.
                r2 = client.post(
                    "/api/sessions", headers={"Origin": ORIGIN},
                    json={"task": TASK, "model": "gpt-oss:20b", "context": 8192, "allow_smaller_fallback": True},
                )
                self.assertEqual(r2.status_code, 202)
                loc2 = r2.headers["location"]
                deadline = monotonic() + 5
                d2 = None
                while monotonic() < deadline:
                    d2 = client.get(loc2).json()
                    if d2["status"] not in ("running", "pausing"):
                        break
                    sleep(0.02)
                self.assertEqual(d2["status"], "complete", d2)
                self.assertEqual(seen_calls[0], ("gpt-oss:20b", 8192))
                self.assertTrue(all(ctx == 8192 for _m, ctx in seen_calls))
                self.assertEqual(d2["steps"][0]["model"], "gemma4:12b")
