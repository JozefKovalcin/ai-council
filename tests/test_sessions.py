import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from ai_council.providers import Generation, ProviderError
from ai_council.sessions import DATABASE, open_store
from ai_council.workflow import run_council


class FixtureProvider:
    def __init__(self, *outputs):
        self.outputs = iter(outputs)

    def generate(self, prompt, *, format_schema=None):
        output = next(self.outputs)
        if isinstance(output, Exception):
            raise output
        return Generation(output, "fixture", {})


class SessionTests(unittest.TestCase):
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
                conn.execute("PRAGMA user_version=9")
                with self.assertRaisesRegex(ValueError, "schema"):
                    with open_store(path):
                        self.fail("Opened an unsupported schema.")
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 9)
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
