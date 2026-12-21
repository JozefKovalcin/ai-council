from contextlib import closing
import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from ai_council.preset_run import preset_stage_key, run_local_preset
from ai_council.providers import Generation, ProviderError
from ai_council.sessions import DATABASE, SCHEMA_VERSION, SessionPaused, open_history, open_store
from ai_council.workflow import LOCAL_ONLY_PRESET_WORKFLOW, PROBLEM_SOLVING_WORKFLOW, run_council, stage_order


class FixtureProvider:
    def __init__(self, *outputs):
        self.outputs = iter(outputs)

    def generate(self, prompt, *, format_schema=None):
        output = next(self.outputs)
        if isinstance(output, Exception):
            raise output
        return Generation(output, "fixture", {})


class SessionTests(unittest.TestCase):
    def test_problem_solving_keeps_unsupported_citations_separate_in_history(self):
        path = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd()))) / "council.db"
        task = "Compare offline validation options."
        review = json.dumps({"findings": [{
            "category": "requirement_gap", "severity": "critical", "requirement_ids": [],
            "source": "task", "quote": "Invented task excerpt", "summary": "Check the offline path.",
            "recommendation": "Test with no network.",
        }]})
        assessment = '{"assessments":[{"target_id":"task","status":"covered",' \
                     '"reason":"Included.","quote":"Invented coverage excerpt"}]}'
        model = FixtureProvider("Draft", review, "Prefer streaming validation.", assessment)
        with open_store(path) as store:
            with store.session(
                task, "gpt-oss:20b", None, hybrid=False, workflow_version=PROBLEM_SOLVING_WORKFLOW,
                pin_local_budget=True,
            ) as (session_id, save):
                result = run_council(task, model, checkpoint=save, workflow_version=PROBLEM_SOLVING_WORKFLOW)
            saved = store.get(session_id)
        self.assertEqual(saved["status"], "complete")
        self.assertEqual(saved["findings"], [])
        self.assertEqual(saved["rejected_findings"], result["rejected_findings"])
        self.assertEqual(saved["final_verification"]["status"], "unresolved")
        self.assertEqual(saved["final"], "Prefer streaming validation.")

    def test_local_only_preset_checkpoints_resume_without_repeating_calls(self):
        path = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd()))) / "council.db"
        task = "Design a parser."
        models = []

        def dispatch_with(save):
            def dispatch(stage, _prompt, _schema, _timeout):
                attempt = save.reserve_local(preset_stage_key(stage))
                models.append(stage.model)
                response = {
                    "cross_examination": '{"findings":[]}',
                    "final_verification": '{"assessments":[{"target_id":"task","status":"covered",'
                                          '"reason":"Parser specified.","quote":"Write a parser."}]}',
                }.get(stage.node, "Write a parser.")
                return Generation(response, stage.model, {}), attempt
            return dispatch

        with open_store(path) as store, self.assertRaises(SessionPaused):
            with store.session(
                task, "gemma4:12b", None, hybrid=False, workflow_version=LOCAL_ONLY_PRESET_WORKFLOW,
                pin_local_budget=True,
            ) as (session_id, save):
                def pause_after_dispatch(stage, prompt, schema, timeout):
                    result = dispatch_with(save)(stage, prompt, schema, timeout)
                    with open_store(path) as control:
                        self.assertTrue(control.request_pause(session_id))
                    return result

                run_local_preset(task, pause_after_dispatch, checkpoint=save)

        with open_store(path) as store:
            paused = store.get(session_id)
            self.assertEqual(paused["status"], "paused")
            self.assertEqual(paused["local_usage"]["remaining"], 9)
            with store.resume(session_id) as (saved, save):
                run_local_preset(task, dispatch_with(save), checkpoint=save, completed_steps=saved["steps"])
            completed = store.get(session_id)
            self.assertEqual(completed["status"], "complete")
            self.assertEqual(completed["template"], "master_prompt")
            self.assertEqual(completed["preset"], "local_only")
            self.assertEqual(completed["final"], "Write a parser.")
            self.assertEqual(completed["final_verification"]["status"], "covered")
            self.assertEqual(completed["converged_at_round"], 1)
            self.assertEqual(tuple(step["stage"] for step in completed["steps"]),
                             stage_order(False, LOCAL_ONLY_PRESET_WORKFLOW))
            self.assertEqual(completed["local_usage"]["remaining"], 5)
        self.assertEqual(models, ["gemma4:12b", "gpt-oss:20b", "gpt-oss:20b", "gemma4:12b", "gpt-oss:20b"])

    def test_pause_commits_checkpoint_and_resumes_once_with_pinned_context(self):
        path = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd()))) / "council.db"
        with open_store(path) as store, self.assertRaises(SessionPaused):
            with store.session("task", "fixture", None, hybrid=False, context=16384) as (session_id, old_save):
                with open_store(path) as control:
                    self.assertTrue(control.request_pause(session_id))
                    self.assertEqual(control.get(session_id)["status"], "pausing")
                old_save({"stage": "ollama_proposal", "provider": "ollama", "text": "saved"})

        with open_store(path) as resumed, open_store(path) as competitor:
            resumed.mark_interrupted()
            previous = resumed.get(session_id)
            self.assertEqual(previous["status"], "paused")
            self.assertEqual(previous["execution"]["context"], 16384)
            revision = previous["execution"]["state_revision"]
            with resumed.resume(session_id, expected_state_revision=revision, expected_execution_revision=1) as (saved, save):
                with self.assertRaisesRegex(ValueError, "state changed"), competitor.resume(
                    session_id, expected_state_revision=revision,
                ):
                    self.fail("A competing resume obtained the same execution.")
                run_council("task", FixtureProvider('{"findings":[]}', "final"), checkpoint=save,
                            completed_steps=saved["steps"])
            self.assertEqual(resumed.get(session_id)["status"], "complete")
            self.assertEqual([event["kind"] for event in resumed.workflow_events(session_id)], [
                "session_started", "pause_requested", "stage_completed", "session_paused", "session_resumed",
                "stage_completed", "stage_completed",
            ])
            self.assertEqual([event["sequence"] for event in resumed.workflow_events(session_id, after=4)], [5, 6, 7])

    def test_legacy_resume_records_settings_and_fences_old_callback_on_the_same_store(self):
        path = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd()))) / "council.db"
        with open_store(path) as store:
            with store.session("task", "fixture", None, hybrid=False) as (session_id, old_save):
                old_save({"stage": "ollama_proposal", "provider": "ollama", "text": "saved"})
            store.mark_interrupted()
            with self.assertRaises(ProviderError), store.resume(session_id, context=16384, timeout=33) as (saved, _):
                self.assertEqual(saved["execution"]["context"], 16384)
                with self.assertRaisesRegex(ValueError, "active session"):
                    old_save({"stage": "cross_examination", "provider": "ollama", "text": "stale"})
                raise ProviderError("fixture failure")
            self.assertEqual(store.get(session_id)["execution"]["timeout"], 33)
            with store.resume(session_id, context=8192) as (saved, _):
                self.assertEqual(saved["execution"]["context"], 8192)
                self.assertEqual(saved["execution"]["timeout"], 33)

    def test_recovery_fences_an_old_worker_and_keeps_unmatched_cloud_reservation(self):
        path = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd()))) / "council.db"
        with open_store(path) as old, old.session("task", "fixture", "cloud", hybrid=True) as (session_id, save):
            save({"stage": "ollama_proposal", "provider": "ollama", "text": "local"})
            old.reserve_cloud(session_id, "codex_proposal")
            with open_store(path) as recovered:
                recovered.mark_interrupted()
                with self.assertRaisesRegex(ValueError, "without a checkpoint"), recovered.resume(session_id, allow_cloud=True):
                    self.fail("An ambiguous cloud attempt was retried.")
            with self.assertRaisesRegex(ValueError, "active session"):
                save({"stage": "codex_proposal", "provider": "codex", "text": "late"})
        with open_history(path) as history:
            session = history.get(session_id)
            self.assertEqual(session["status"], "interrupted")
            self.assertEqual(session["cloud_usage"]["attempted_stages"], ["codex_proposal"])

    def test_v5_remains_readable_and_migration_preserves_recoverable_backup(self):
        directory = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        path = directory / "council.db"
        with open_store(path) as store, store.session("task", "fixture", None, hybrid=False) as (session_id, save):
            run_council("task", FixtureProvider("proposal", '{"findings":[]}', "legacy final"), checkpoint=save)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("DROP TABLE local_attempts")
            db.execute("DROP TABLE session_contexts")
            db.execute("DROP TABLE project_contexts")
            db.execute("DROP TABLE session_agent_catalog")
            db.execute("DROP TABLE agent_catalog")
            db.execute("DROP TABLE evidence_sources")
            db.execute("DROP TABLE evidence_claims")
            db.execute("DROP TABLE workflow_events")
            db.execute("DROP TABLE execution_state")
            db.execute("PRAGMA user_version=5")
        untouched = path.read_bytes()
        with open_history(path) as history:
            self.assertEqual(history.get(session_id)["final"], "legacy final")
        self.assertEqual(path.read_bytes(), untouched)

        with open_store(path) as migrated:
            self.assertEqual(migrated.connection.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            self.assertEqual(migrated.get(session_id)["final"], "legacy final")
            self.assertIsNone(migrated.get(session_id)["execution"]["context"])
        [backup] = directory.glob(f"council.before-v5-to-v{SCHEMA_VERSION}-*.sqlite3")
        restored = directory / "restore.sqlite3"
        with closing(sqlite3.connect(backup)) as source, closing(sqlite3.connect(restored)) as target:
            source.backup(target)
            self.assertEqual(target.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(target.execute("PRAGMA foreign_key_check").fetchall(), [])
        with open_history(restored) as history:
            self.assertEqual(history.schema_version, 5)
            self.assertEqual(history.get(session_id)["final"], "legacy final")

    def test_completed_session_reopens_with_ordered_stages(self):
        with TemporaryDirectory(dir=Path.cwd()) as directory:
            path = Path(directory) / "council.db"
            with open_store(path) as store, store.session("task", "fixture", None, hybrid=False) as session:
                session_id, save = session
                result = run_council("task", FixtureProvider("proposal", '{"findings":[]}', "final"), checkpoint=save)
            with open_store(path) as store:
                recorded = store.get(session_id)
                self.assertEqual(store.recent()[0]["id"], session_id)
            self.assertEqual(recorded["status"], "complete")
            self.assertEqual(recorded["steps"], result["steps"])
            self.assertEqual(recorded["final"], "final")

    def test_failed_or_cancelled_session_preserves_completed_stage(self):
        with TemporaryDirectory(dir=Path.cwd()) as directory:
            path = Path(directory) / "council.db"
            cases = [
                (ProviderError("failed"), "failed"),
                (KeyboardInterrupt(), "cancelled"),
                (OSError("private filesystem path"), "failed"),
            ]
            for error, status in cases:
                with self.subTest(status=status), open_store(path) as store:
                    with self.assertRaises(type(error)):
                        with store.session("task", "fixture", None, hybrid=False) as session:
                            session_id, save = session
                            save({"stage": "ollama_proposal", "text": "first stage"})
                            raise error
                    saved = store.get(session_id)
                    self.assertEqual(saved["status"], status)
                    self.assertEqual(len(saved["steps"]), 1)
                    self.assertIsNone(saved["final"])
                    self.assertNotIn("private filesystem path", saved["error"] or "")

    def test_interrupted_session_keeps_saved_work(self):
        with TemporaryDirectory(dir=Path.cwd()) as directory:
            path = Path(directory) / "council.db"
            with open_store(path) as store, store.session("task", "fixture", None, hybrid=False) as session:
                session_id, save = session
                save({"stage": "ollama_proposal", "text": "first stage"})
            with open_store(path) as store:
                store.mark_interrupted()
                saved = store.get(session_id)
            self.assertEqual(saved["status"], "interrupted")
            self.assertEqual(len(saved["steps"]), 1)

    def test_default_database_stays_inside_repository_storage(self):
        self.assertEqual(DATABASE, Path(__file__).resolve().parents[1] / ".council-local" / "council.sqlite3")

    def test_declines_to_modify_newer_database(self):
        with TemporaryDirectory(dir=Path.cwd()) as directory:
            path = Path(directory) / "council.db"
            conn = sqlite3.connect(path)
            try:
                newer_version = SCHEMA_VERSION + 1
                conn.execute(f"PRAGMA user_version={newer_version}")
                with self.assertRaisesRegex(ValueError, "schema"):
                    with open_store(path):
                        self.fail("Opened an unsupported schema.")
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], newer_version)
            finally:
                conn.close()

    def test_declines_to_initialize_an_unrelated_unversioned_database(self):
        with TemporaryDirectory(dir=Path.cwd()) as directory:
            path = Path(directory) / "other.db"
            conn = sqlite3.connect(path)
            try:
                with conn:
                    conn.execute("CREATE TABLE unrelated (message TEXT)")
                    conn.execute("INSERT INTO unrelated VALUES ('data')")
                with self.assertRaisesRegex(ValueError, "schema"):
                    with open_store(path):
                        self.fail("Opened an unrelated database.")
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)
                self.assertEqual(conn.execute("SELECT message FROM unrelated").fetchone()[0], "data")
            finally:
                conn.close()
