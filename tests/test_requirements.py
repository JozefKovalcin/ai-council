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
from ai_council.requirements import extract_requirements, manual_requirements
from ai_council.sessions import SCHEMA_VERSION, open_store
from ai_council.workflow import run_council


TASK = "Export a CSV. Never change the input."
UNCOVERED_FINAL = json.dumps({"assessments": [
    {"target_id": target, "status": "unresolved", "reason": "The fixture contains no coverage.", "quote": ""}
    for target in ("task", "R001")
]})


class FixtureModel:
    def __init__(self, *outputs):
        self.prompts = []
        self.outputs = iter(outputs)

    def generate(self, prompt, *, format_schema=None):
        self.prompts.append((json.loads(prompt), format_schema))
        return Generation(next(self.outputs), "fixture", {})


class RequirementExtractionTests(unittest.TestCase):
    def test_exact_quote_is_saved_with_stable_id_and_pending_status(self):
        response = {"requirements": [{
            "quote": "Export a CSV.", "interpretation": "Write a CSV export.",
            "priority": "required", "acceptance_criterion": "The export opens as valid CSV.",
        }]}
        model = FixtureModel(json.dumps(response))
        entries = extract_requirements(TASK, model)
        self.assertEqual(model.prompts[0][0]["task"], TASK)
        self.assertIn("requirements", model.prompts[0][1]["properties"])
        self.assertEqual(entries[0]["id"], "R001")
        self.assertEqual(entries[0]["original_text"], "Export a CSV.")
        self.assertEqual(entries[0]["verification_status"], "pending")
        self.assertEqual(entries[0]["evidence_refs"], [])
        self.assertEqual(extract_requirements(TASK, FixtureModel(json.dumps(response))), entries)

    def test_invented_quote_or_invalid_structure_is_rejected(self):
        for response in ('[]', '{"requirements":[]}', json.dumps({"requirements": [{
            "quote": "Use a public server.", "interpretation": "Publish data.",
            "priority": "required", "acceptance_criterion": "A public endpoint is available.",
        }]})):
            with self.subTest(response=response), self.assertRaises(ProviderError):
                extract_requirements(TASK, FixtureModel(response))

    def test_manual_registry_retains_all_explicit_requirements(self):
        explicit = [f"Requirement number {index}" for index in range(1, 14)]
        entries = manual_requirements(explicit)
        self.assertEqual([entry["original_text"] for entry in entries], explicit)
        self.assertEqual(entries[-1]["id"], "R013")

    def test_approved_registry_is_available_to_each_stage(self):
        local = FixtureModel("local proposal", '{"findings":[]}')
        cloud = FixtureModel("cloud proposal", "final")
        previews = []
        entry = manual_requirements(["Never change the input."])
        run_council(TASK, local, cloud, previews.append, requirements=entry)
        for prompt, _ in local.prompts + cloud.prompts:
            data = prompt["input"]
            self.assertEqual(data["task"], TASK)
            self.assertEqual(data["requirements"][0]["id"], "R001")
            self.assertEqual(data["requirements"][0]["interpretation"], entry[0]["interpretation"])
        self.assertEqual(cloud.prompts[0][0]["input"], local.prompts[0][0]["input"])
        self.assertEqual([json.loads(payload) for payload in previews], [prompt for prompt, _ in cloud.prompts])


class RequirementStoreTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory(dir=Path.cwd()))
        self.path = Path(root) / "registry.sqlite3"

    def test_conflict_requires_resolution_before_start_and_preserves_revision_history(self):
        with open_store(self.path) as store:
            session = store.prepare(TASK, "fixture", manual_requirements(["Offline only.", "Use online validation."]))
            store.revise_requirements(session, 1, requirement_id="R001", conflict_with="R002",
                                      conflict_action="add", conflict_note="The network requirements disagree.")
            with self.assertRaisesRegex(ValueError, "open requirement conflicts"), store.session(
                TASK, "fixture", None, hybrid=False, prepared_id=session, revision=2,
            ):
                self.fail("An unresolved requirements revision was started.")
            store.revise_requirements(session, 2, requirement_id="R002", status="not_applicable",
                                      conflict_with="R001", conflict_action="resolve", conflict_note="Use offline validation.")
            with store.session(TASK, "fixture", None, hybrid=False, prepared_id=session, revision=3):
                saved = store.get(session)
            history = saved["requirement_history"]
            self.assertEqual(history[0]["entries"][0]["conflicts"], [])
            self.assertEqual([entry["conflicts"][0]["status"] for entry in history[1]["entries"]], ["open", "open"])
            self.assertEqual([entry["conflicts"][0]["status"] for entry in history[2]["entries"]], ["resolved", "resolved"])
            self.assertEqual(history[2]["entries"][1]["original_text"], "Use online validation.")

    def test_revisions_preserve_originals_and_pin_a_reviewed_run(self):
        with open_store(self.path) as store:
            session_id = store.prepare(TASK, "fixture", manual_requirements(["Export a CSV."]))
            store.revise_requirements(session_id, 1, requirement_id="R001", interpretation="Write UTF-8 CSV.")
            with self.assertRaisesRegex(ValueError, "revision"):
                store.revise_requirements(session_id, 1, requirement_id="R001", interpretation="Stale edit")
            with self.assertRaisesRegex(ValueError, "revision"):
                with store.session(TASK, "fixture", None, hybrid=False, prepared_id=session_id, revision=1):
                    self.fail("An unapproved revision started executing.")
            with store.session(TASK, "fixture", None, hybrid=False, prepared_id=session_id, revision=2) as session:
                self.assertEqual(session[0], session_id)
                run_council(TASK, FixtureModel("proposal", '{"findings":[]}', "final"), checkpoint=session[1])
            store.revise_requirements(session_id, 2, addition="No network.", priority="required")
        with open_store(self.path) as store:
            recorded = store.get(session_id)
        self.assertEqual(recorded["task"], TASK)
        self.assertEqual(recorded["requirements_revision"], 2)
        self.assertEqual(recorded["registry"]["revision"], 3)
        first, corrected, added = recorded["requirement_history"]
        self.assertEqual(first["entries"][0]["interpretation"], "Export a CSV.")
        self.assertEqual(corrected["entries"][0]["original_text"], "Export a CSV.")
        self.assertEqual(corrected["entries"][0]["interpretation"], "Write UTF-8 CSV.")
        self.assertEqual(added["entries"][1]["id"], "R002")
        self.assertEqual(recorded["stale_stages"], ["ollama_proposal", "cross_examination", "synthesis"])
        self.assertEqual(recorded["final"], "final")

    def test_v1_session_and_stage_survive_upgrade(self):
        with sqlite3.connect(self.path) as conn:
            conn.executescript("""
                CREATE TABLE sessions (id TEXT PRIMARY KEY, task TEXT NOT NULL, mode TEXT NOT NULL,
                    local_model TEXT NOT NULL, codex_model TEXT, status TEXT NOT NULL, error TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
                CREATE TABLE steps (session_id TEXT NOT NULL REFERENCES sessions(id), stage TEXT NOT NULL,
                    data TEXT NOT NULL, PRIMARY KEY (session_id, stage));
                INSERT INTO sessions(id, task, mode, local_model, status)
                    VALUES ('old', 'old task', 'local', 'fixture', 'complete');
                INSERT INTO steps VALUES ('old', 'synthesis', '{"stage":"synthesis","text":"old result"}');
                PRAGMA user_version=1;
            """)
        conn.close()
        with open_store(self.path) as store:
            session = store.get("old")
            self.assertEqual(store.connection.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.assertEqual(session["final"], "old result")
        self.assertIsNone(session["registry"])

    def test_foreign_v1_database_is_not_modified(self):
        with sqlite3.connect(self.path) as conn:
            conn.executescript("""
                CREATE TABLE sessions (id INTEGER PRIMARY KEY, ui_theme TEXT);
                INSERT INTO sessions VALUES (1, 'light');
                PRAGMA user_version=1;
            """)
        try:
            with self.assertRaisesRegex(ValueError, "schema"):
                with open_store(self.path):
                    self.fail("An unrelated database was opened as an AI Council database.")
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT * FROM sessions").fetchall(), [(1, "light")])
            self.assertEqual(conn.execute(
                "SELECT name FROM sqlite_schema WHERE type='table'"
            ).fetchall(), [("sessions",)])
        finally:
            conn.close()

    def test_cli_prepares_edits_and_runs_only_the_reviewed_revision(self):
        @contextmanager
        def db():
            with open_store(self.path) as store:
                yield store

        def command(*argv):
            output = StringIO()
            with redirect_stdout(output), redirect_stderr(StringIO()):
                result = main(argv)
            return result, json.loads(output.getvalue()) if output.getvalue() else None

        with (
            patch("ai_council.__main__.open_store", db),
            patch("ai_council.__main__.Ollama", return_value=FixtureModel(
                "proposal", '{"findings":[]}', "final", UNCOVERED_FINAL,
            )) as factory,
        ):
            status, draft = command("prepare", "--model", "fixture", "--requirement", "Export CSV.", TASK)
            self.assertEqual(status, 0)
            self.assertEqual(draft["status"], "draft")
            factory.assert_not_called()
            session_id = draft["id"]
            status, corrected = command("revise", session_id, "--revision", "1",
                                        "--requirement-id", "R001", "--acceptance-criterion", "Check row count.")
            self.assertEqual(status, 0)
            self.assertEqual(corrected["registry"]["revision"], 2)
            status, _ = command("run", "--session-id", session_id, "--revision", "1", "--json")
            self.assertEqual(status, 1)
            status, result = command("run", "--session-id", session_id, "--revision", "2", "--json")
            self.assertEqual(status, 0)
        self.assertEqual(result["session_id"], session_id)
        self.assertEqual(result["requirements_revision"], 2)
        self.assertEqual(result["final"], "final")

    def test_edit_from_second_connection_does_not_change_approved_prompts(self):
        task = TASK
        path = self.path
        with open_store(path) as store:
            session_id = store.prepare(task, "fixture", manual_requirements(["Export a CSV."]))

        class ConcurrentEditModel(FixtureModel):
            def generate(self, prompt, *, format_schema=None):
                if not self.prompts:
                    with open_store(path) as store:
                        self_revision = store.get(session_id)["requirements_revision"]
                        if self_revision != 1:
                            raise AssertionError("The workflow started before pinning the approved revision.")
                        store.revise_requirements(
                            session_id, 1, requirement_id="R001", interpretation="Write a spreadsheet.",
                        )
                return super().generate(prompt, format_schema=format_schema)

        @contextmanager
        def db():
            with open_store(path) as store:
                yield store

        local = ConcurrentEditModel("proposal", '{"findings":[]}', "final", UNCOVERED_FINAL)
        with (
            patch("ai_council.__main__.open_store", db),
            patch("ai_council.__main__.Ollama", return_value=local),
            redirect_stdout(StringIO()) as output,
            redirect_stderr(StringIO()) as notice,
        ):
            self.assertEqual(main(["run", "--session-id", session_id, "--revision", "1", "--json"]), 0)
        exported = json.loads(output.getvalue())
        self.assertEqual(exported["requirements_revision"], 1)
        self.assertEqual(exported["latest_requirements_revision"], 2)
        self.assertIn("Requirements are now at revision 2", notice.getvalue())
        for prompt, _ in local.prompts[:-1]:
            self.assertEqual(prompt["input"]["requirements"][0]["interpretation"], "Export a CSV.")
        self.assertEqual(local.prompts[-1][0]["input"]["targets"][1]["interpretation"], "Export a CSV.")
        self.assertEqual(exported["final_verification"]["status"], "unresolved")
        self.assertIn("Open verification targets: task, R001", notice.getvalue())
        with open_store(path) as store:
            saved = store.get(session_id)
        self.assertEqual(saved["registry"]["revision"], 2)
        self.assertEqual(saved["stale_stages"], [
            "ollama_proposal", "cross_examination", "rebuttal", "revision", "synthesis", "final_verification",
        ])
        self.assertEqual(exported["stale_stages"], saved["stale_stages"])
