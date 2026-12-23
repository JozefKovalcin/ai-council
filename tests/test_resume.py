from contextlib import contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sqlite3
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

    def generate(self, prompt, *, format_schema=None):
        self.prompts.append(json.loads(prompt)["input"])
        output = next(self.outputs)
        if isinstance(output, Exception):
            raise output
        return Generation(output, "fixture", {"eval_count": 1})


class ResumeTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        self.path = directory / "sessions.sqlite3"

    def test_cli_resume_keeps_problem_solving_template_after_restart(self):
        @contextmanager
        def db():
            with open_store(self.path) as store:
                yield store

        model = FixtureModel("Proposal saved before interruption.", ProviderError("Interrupted review."))
        with (
            patch("ai_council.__main__.open_store", db),
            patch("ai_council.__main__.Ollama", return_value=model),
            redirect_stderr(StringIO()),
        ):
            self.assertEqual(main(["run", "Compare rollout options.", "--model", "fixture",
                                   "--template", "problem_solving", "--json"]), 1)
        with open_store(self.path) as store:
            session = store.recent()[0]["id"]
            self.assertEqual(store.get(session)["template"], "problem_solving")

        answer = "Pilot first."
        verification = json.dumps({"assessments": [
            {"target_id": "task", "status": "covered", "reason": "The answer chooses a pilot.", "quote": answer},
        ]})
        with (
            patch("ai_council.__main__.open_store", db),
            patch("ai_council.__main__.Ollama", return_value=FixtureModel('{"findings":[]}', answer, verification)),
            redirect_stdout(StringIO()) as output,
            redirect_stderr(StringIO()),
        ):
            self.assertEqual(main(["resume", session, "--json"]), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["template"], "problem_solving")
        self.assertEqual(result["reused_stages"], ["ollama_proposal"])
        self.assertEqual(result["final"], answer)

    def interrupt(self, store, *, hybrid=False, prepared=False):
        session_id = None
        if prepared:
            session_id = store.prepare("task", "fixture", manual_requirements(["Keep the original."]))
        with self.assertRaises(ProviderError):
            with store.session(
                "task", "fixture", "cloud-fixture" if hybrid else None, hybrid=hybrid,
                prepared_id=session_id, revision=1 if prepared else None, codex_effort="low" if hybrid else None,
            ) as (session_id, save):
                local = FixtureModel("saved proposal", ProviderError("fixture failure"))
                cloud = FixtureModel("saved cloud proposal") if hybrid else None
                run_council(
                    "task", local, cloud, lambda prompt: None, checkpoint=save,
                    before_cloud=(lambda stage: store.reserve_cloud(session_id, stage)) if hybrid else None,
                )
        return session_id

    def test_cli_resumes_from_checkpoint_without_replaying_completed_stage(self):
        with open_store(self.path) as store:
            session_id = self.interrupt(store, prepared=True)
            old_steps = store.get(session_id)["steps"]

        @contextmanager
        def db():
            with open_store(self.path) as store:
                yield store

        model = FixtureModel('{"findings":[]}', "final response")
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
        self.assertEqual(model.prompts[1]["ollama_review"], [])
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
            for session_id, reason in ((hybrid, "allow-cloud"), (stale, "revision")):
                with self.subTest(session_id=session_id), self.assertRaisesRegex(ValueError, reason):
                    with store.resume(session_id):
                        self.fail("An ineligible session was resumed.")
                self.assertEqual(store.get(session_id)["status"], "failed")

    def test_incomplete_or_unexpected_checkpoint_order_is_rejected(self):
        with open_store(self.path) as store:
            with store.session("task", "fixture", None, hybrid=False) as (session, save):
                save({"stage": "cross_examination", "provider": "ollama", "text": "Missing prerequisite"})
            store.mark_interrupted()
            with self.assertRaisesRegex(ValueError, "checkpoint"):
                with store.resume(session):
                    self.fail("A non-prefix checkpoint sequence was resumed.")
            self.assertEqual(store.get(session)["status"], "interrupted")
            with store.connection:
                store.connection.execute("UPDATE steps SET data='[]' WHERE session_id=?", (session,))
            with self.assertRaisesRegex(ValueError, "checkpoint"):
                with store.resume(session):
                    self.fail("An invalid checkpoint object was accepted.")

    def test_missing_pinned_revision_is_rejected_before_claiming_the_session(self):
        with open_store(self.path) as store:
            session = self.interrupt(store, prepared=True)
            with store.connection:
                store.connection.execute("DELETE FROM requirement_versions WHERE session_id=?", (session,))
            with self.assertRaisesRegex(ValueError, "revision"):
                with store.resume(session):
                    self.fail("A run resumed without its approved requirements.")
            self.assertEqual(store.get(session)["status"], "failed")

    def test_mismatched_checkpoint_keys_are_rejected_before_claiming_the_session(self):
        with open_store(self.path) as store:
            session = self.interrupt(store)
            with store.connection:
                store.connection.execute("UPDATE steps SET stage='cross_examination' WHERE session_id=?", (session,))
            with self.assertRaisesRegex(ValueError, "checkpoint"):
                with store.resume(session):
                    self.fail("A resume accepted different SQL and JSON checkpoint keys.")
            self.assertEqual(store.connection.execute(
                "SELECT status FROM sessions WHERE id=?", (session,),
            ).fetchone()[0], "failed")

    def test_two_connections_cannot_claim_the_same_run(self):
        with open_store(self.path) as store, open_store(self.path) as other:
            session_id = self.interrupt(store)
            with self.assertRaises(KeyboardInterrupt):
                with store.resume(session_id):
                    with self.assertRaisesRegex(ValueError, "status"):
                        with other.resume(session_id):
                            self.fail("A second process claimed a running session.")
                    raise KeyboardInterrupt
            self.assertEqual(store.get(session_id)["status"], "cancelled")
            self.assertEqual(len(store.get(session_id)["steps"]), 1)

    def test_hybrid_resume_requires_new_approval_and_dispatches_only_remaining_cloud_stage(self):
        with open_store(self.path) as store:
            session = self.interrupt(store, hybrid=True)
            self.assertEqual(store.get(session)["cloud_usage"]["attempted_stages"], ["codex_proposal"])

        @contextmanager
        def db():
            with open_store(self.path) as store:
                yield store

        local = FixtureModel('{"findings":[]}')
        cloud = FixtureModel("new synthesis")
        with (
            patch("ai_council.__main__.open_store", db),
            patch("ai_council.__main__.Ollama", return_value=local),
            patch("ai_council.__main__.find_codex", return_value=Path("fixture.exe")),
            patch("ai_council.__main__.Codex", return_value=cloud) as codex,
            redirect_stdout(StringIO()) as output,
            redirect_stderr(StringIO()) as notices,
        ):
            self.assertEqual(main(["resume", session, "--json"]), 1)
            codex.assert_not_called()
            self.assertEqual(main(["resume", session, "--allow-cloud", "--json"]), 0)
        exported = json.loads(output.getvalue())
        self.assertEqual(exported["reused_stages"], ["ollama_proposal", "codex_proposal"])
        self.assertEqual(cloud.prompts[0]["ollama_review"], [])
        self.assertEqual(len(cloud.prompts), 1)
        self.assertEqual(exported["cloud_usage"]["attempted_stages"], ["codex_proposal", "synthesis"])
        self.assertEqual(exported["cloud_usage"]["remaining"], 0)
        self.assertIn("Cloud-bound payload", notices.getvalue())
        codex.assert_called_once_with(Path("fixture.exe"), "cloud-fixture", 120, "low")

    def test_unknown_cloud_outcome_blocks_resume_without_consuming_another_attempt(self):
        with open_store(self.path) as store:
            with self.assertRaises(ProviderError):
                with store.session("task", "fixture", None, hybrid=True) as (session, save):
                    before_cloud = lambda stage: store.reserve_cloud(session, stage)
                    run_council(
                        "task", FixtureModel("local proposal"), FixtureModel(ProviderError("unknown")), lambda p: None,
                        checkpoint=save, before_cloud=before_cloud,
                    )
            with self.assertRaisesRegex(ValueError, "without a checkpoint"):
                with store.resume(session, allow_cloud=True):
                    self.fail("An uncertain dispatch was replayed.")
            saved = store.get(session)
            self.assertEqual(saved["status"], "failed")
            self.assertEqual(saved["cloud_usage"]["attempted_stages"], ["codex_proposal"])
            self.assertEqual(len(saved["steps"]), 1)

    def test_legacy_hybrid_without_accounting_cannot_resume(self):
        with open_store(self.path) as store:
            session = self.interrupt(store, hybrid=True)
            before = store.get(session)
        with sqlite3.connect(self.path) as old:
            old.executescript("""
                DROP TABLE session_council_configs;
                DROP TABLE archived_steps;
                DROP TABLE archived_executions;
                DROP TABLE rerun_drafts;
                DROP TABLE local_attempts;
                DROP TABLE session_contexts; DROP TABLE project_contexts;
                DROP TABLE session_agent_catalog; DROP TABLE agent_catalog;
                DROP TABLE evidence_sources; DROP TABLE evidence_claims;
                DROP TABLE workflow_events; DROP TABLE execution_state;
                DROP TABLE cloud_attempts; DROP TABLE cloud_runs;
                ALTER TABLE sessions DROP COLUMN workflow_version;
                PRAGMA user_version=3;
            """)
        old.close()
        with open_store(self.path) as store:
            with self.assertRaisesRegex(ValueError, "usage ledger"):
                with store.resume(session, allow_cloud=True):
                    self.fail("An older hybrid run with unknown usage resumed.")
            after = store.get(session)
            self.assertEqual(after["steps"], before["steps"])
            self.assertEqual(after["status"], before["status"])
            self.assertIsNone(after["cloud_usage"])

    def test_cloud_checkpoint_requires_a_matching_reservation(self):
        with open_store(self.path) as store:
            with self.assertRaisesRegex(ValueError, "cloud attempt"):
                with store.session("task", "fixture", None, hybrid=True) as (session, save):
                    save({"stage": "codex_proposal", "provider": "codex", "text": "missing reservation"})
            self.assertEqual(store.get(session)["steps"], [])

    def test_persistent_hybrid_run_without_reservation_callback_calls_no_provider(self):
        local = FixtureModel()
        cloud = FixtureModel()
        with self.assertRaisesRegex(ValueError, "ledger"):
            run_council("task", local, cloud, lambda p: None, checkpoint=lambda step: None)
        self.assertEqual(local.prompts + cloud.prompts, [])

    def test_cloud_attempt_is_visible_to_a_new_connection_before_provider_dispatch(self):
        path = self.path
        with open_store(path) as store:
            with store.session("task", "fixture", "cloud-fixture", hybrid=True) as (session, save):
                attempts_at_preview = []

                def preview(prompt):
                    attempts_at_preview.append(store.get(session)["cloud_usage"]["attempted_stages"])

                class LedgerModel(FixtureModel):
                    def generate(self, prompt):
                        with open_store(path) as other:
                            expected = ["codex_proposal", "synthesis"][:len(self.prompts) + 1]
                            usage = other.get(session)["cloud_usage"]
                            if usage["attempted_stages"] != expected:
                                raise AssertionError("Dispatch started before its reservation was committed.")
                        return super().generate(prompt)

                run_council(
                    "task", FixtureModel("proposal", '{"findings":[]}'), LedgerModel("cloud proposal", "final"),
                    preview, checkpoint=save, before_cloud=lambda stage: store.reserve_cloud(session, stage),
                )
            self.assertEqual(attempts_at_preview, [[], ["codex_proposal"]])
            self.assertEqual(store.get(session)["cloud_usage"]["remaining"], 0)

    def test_hybrid_resume_refuses_when_the_stored_budget_cannot_finish_the_workflow(self):
        with open_store(self.path) as store:
            session = self.interrupt(store, hybrid=True)
            with store.connection:
                store.connection.execute("UPDATE cloud_runs SET max_calls=1 WHERE session_id=?", (session,))
            with self.assertRaisesRegex(ValueError, "ledger"):
                with store.resume(session, allow_cloud=True):
                    self.fail("A hybrid resume accepted an exhausted budget.")
            self.assertEqual(store.get(session)["status"], "failed")
