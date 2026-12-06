from contextlib import contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ai_council.__main__ import main
from ai_council.providers import Generation, ProviderError
from ai_council.requirements import manual_requirements
from ai_council.sessions import open_store
from ai_council.workflow import run_council


class FixtureModel:
    def __init__(self, *outputs):
        self.prompts = []
        self.outputs = iter(outputs)

    def generate(self, prompt):
        self.prompts.append(json.loads(prompt)["input"])
        output = next(self.outputs)
        if isinstance(output, Exception):
            raise output
        return Generation(output, "fixture", {"eval_count": 1})


class ResumeTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        self.path = directory / "sessions.sqlite3"

    def interrupt(self, store, *, hybrid=False, prepared=False):
        session_id = None
        if prepared:
            session_id = store.prepare("task", "fixture", manual_requirements(["Keep the original."]))
        with self.assertRaises(ProviderError):
            with store.session(
                "task", "fixture", None, hybrid=hybrid, prepared_id=session_id, revision=1 if prepared else None,
            ) as (session_id, save):
                local = FixtureModel("saved proposal", ProviderError("fixture failure"))
                cloud = FixtureModel("saved cloud proposal") if hybrid else None
                run_council("task", local, cloud, lambda prompt: None, checkpoint=save)
        return session_id

    def test_cli_resumes_from_checkpoint_without_replaying_completed_stage(self):
        with open_store(self.path) as store:
            session_id = self.interrupt(store, prepared=True)
            old_steps = store.get(session_id)["steps"]

        @contextmanager
        def db():
            with open_store(self.path) as store:
                yield store

        model = FixtureModel("new review", "final response")
        with (
            patch("ai_council.__main__.open_store", db),
            patch("ai_council.__main__.Ollama", return_value=model),
            patch("ai_council.__main__.Codex") as codex,
            redirect_stdout(StringIO()) as output,
            redirect_stderr(StringIO()),
        ):
            self.assertEqual(main(["resume", session_id, "--json"]), 0)
        summary = json.loads(output.getvalue())
        self.assertEqual(summary["reused_stages"], ["ollama_proposal"])
        self.assertEqual(summary["requirements_revision"], 1)
        self.assertEqual(summary["steps"][0:1], old_steps)
        self.assertEqual(len(model.prompts), 2)
        self.assertEqual(model.prompts[0]["ollama_proposal"], "saved proposal")
        self.assertEqual(model.prompts[1]["ollama_review"], "new review")
        self.assertEqual(model.prompts[1]["requirements"][0]["id"], "R001")
        codex.assert_not_called()
        with open_store(self.path) as store:
            last = store.get(session_id)
        self.assertEqual(last["status"], "complete")
        self.assertEqual(last["final"], "final response")
        self.assertEqual(last["steps"], summary["steps"])

    def test_hybrid_and_stale_prepared_session_cannot_resume(self):
        with open_store(self.path) as store:
            hybrid = self.interrupt(store, hybrid=True)
            stale = self.interrupt(store, prepared=True)
            store.revise_requirements(stale, 1, requirement_id="R001", interpretation="Different scope.")
            for session_id, reason in ((hybrid, "Hybrid"), (stale, "revision")):
                with self.subTest(session_id=session_id), self.assertRaisesRegex(ValueError, reason):
                    with store.resume_local(session_id):
                        self.fail("An ineligible session was resumed.")
                self.assertEqual(store.get(session_id)["status"], "failed")

    def test_incomplete_or_unexpected_checkpoint_order_is_rejected(self):
        with open_store(self.path) as store:
            with store.session("task", "fixture", None, hybrid=False) as (session, save):
                save({"stage": "cross_examination", "provider": "ollama", "text": "Missing prerequisite"})
            store.mark_interrupted()
            with self.assertRaisesRegex(ValueError, "checkpoint"):
                with store.resume_local(session):
                    self.fail("A non-prefix checkpoint sequence was resumed.")
            self.assertEqual(store.get(session)["status"], "interrupted")
            with store.connection:
                store.connection.execute("UPDATE steps SET data='[]' WHERE session_id=?", (session,))
            with self.assertRaisesRegex(ValueError, "checkpoint"):
                with store.resume_local(session):
                    self.fail("An invalid checkpoint object was accepted.")

    def test_missing_pinned_revision_is_rejected_before_claiming_the_session(self):
        with open_store(self.path) as store:
            session = self.interrupt(store, prepared=True)
            with store.connection:
                store.connection.execute("DELETE FROM requirement_versions WHERE session_id=?", (session,))
            with self.assertRaisesRegex(ValueError, "revision"):
                with store.resume_local(session):
                    self.fail("A run resumed without its approved requirements.")
            self.assertEqual(store.get(session)["status"], "failed")

    def test_mismatched_checkpoint_keys_are_rejected_before_claiming_the_session(self):
        with open_store(self.path) as store:
            session = self.interrupt(store)
            with store.connection:
                store.connection.execute("UPDATE steps SET stage='cross_examination' WHERE session_id=?", (session,))
            with self.assertRaisesRegex(ValueError, "checkpoint"):
                with store.resume_local(session):
                    self.fail("A resume accepted different SQL and JSON checkpoint keys.")
            self.assertEqual(store.connection.execute(
                "SELECT status FROM sessions WHERE id=?", (session,),
            ).fetchone()[0], "failed")

    def test_two_connections_cannot_claim_the_same_run(self):
        with open_store(self.path) as store, open_store(self.path) as other:
            session_id = self.interrupt(store)
            with self.assertRaises(KeyboardInterrupt):
                with store.resume_local(session_id):
                    with self.assertRaisesRegex(ValueError, "status"):
                        with other.resume_local(session_id):
                            self.fail("A second process claimed a running session.")
                    raise KeyboardInterrupt
            self.assertEqual(store.get(session_id)["status"], "cancelled")
            self.assertEqual(len(store.get(session_id)["steps"]), 1)
