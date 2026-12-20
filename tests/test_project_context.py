from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ai_council.project_context import ContextSelectionError, ProjectFiles
from ai_council.providers import Generation
from ai_council.sessions import open_store
from ai_council.workflow import run_council


class ProjectContextTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd()))).resolve()
        self.files = ProjectFiles(self.root)
        self.files._git_available = False
        (self.root / "docs").mkdir()
        (self.root / "docs" / "single.md").write_text("First saved fact.", encoding="utf-8")
        (self.root / "docs" / "duplicate.md").write_text("First saved fact.", encoding="utf-8")
        (self.root / "private").mkdir()
        (self.root / "private" / "candidate.md").write_text("Private sample.", encoding="utf-8")
        (self.root / ".env").write_text("FAKE_SECRET=irrelevant", encoding="utf-8")

    def test_allowed_tree_deduplicates_and_rejects_exclusions_and_credentials(self):
        tree = self.files.tree(patterns=("private",))
        self.assertEqual([entry["path"] for entry in tree["entries"]], ["docs"])
        selection = [{"kind": "directory", "path": "docs"}]
        preview = self.files.preview(selection)
        self.assertEqual(len(preview["items"]), 1)
        with self.assertRaisesRegex(ValueError, "budget"):
            self.files.preview(selection, budget=3)
        for path in (".env", "../hidden.md", "private/candidate.md"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.files.preview([{"kind": "file", "path": path}], patterns=("private",))
        with self.assertRaisesRegex(ValueError, "credentials"):
            self.files.preview([{"kind": "prompt", "text": "-----BEGIN PRIVATE KEY-----\nSynthetic fixture"}])

    def test_changed_files_require_review_and_saved_context_stays_immutable(self):
        selection = [{"kind": "file", "path": "docs/single.md"}]
        original = self.files.preview(selection)
        path = self.root / "council.sqlite3"
        with open_store(path) as store:
            local = store.save_context(original, expected_sha256=original["sha256"], scope="local_only")
            self.assertEqual(store.save_context(original, expected_sha256=original["sha256"], scope="local_only"), local)
            (self.root / "docs" / "single.md").write_text("Changed fact.", encoding="utf-8")
            changed = self.files.preview(selection)
            with self.assertRaisesRegex(ValueError, "changed"):
                store.save_context(changed, expected_sha256=original["sha256"], scope="cloud_allowed")
            with self.assertRaises(ContextSelectionError), store.session(
                "Review facts.", "local", "cloud", hybrid=True, context_snapshot_id=local["id"],
            ):
                self.fail("A private context snapshot was attached to a hybrid session.")
            with store.session("Read.", "local", None, hybrid=False, context_snapshot_id=local["id"]) as (session, _):
                self.assertEqual(store.context_for_session(session)["items"][0]["text"], "First saved fact.")

    def test_preview_counts_ignored_entries_across_directory_selections(self):
        (self.root / "docs" / "ignored.tmp").touch()
        (self.root / "private" / "ignored.tmp").touch()
        selections = [{"kind": "directory", "path": path} for path in ("docs", "private")]
        with patch("ai_council.project_context._MAX_VISITED", 4):
            for selection in selections:
                self.assertEqual(len(self.files.preview([selection], patterns=("*.tmp",))["items"]), 1)
            with self.assertRaisesRegex(ValueError, "listing limit"):
                self.files.preview(selections, patterns=("*.tmp",))

    def test_only_approved_snapshot_can_enter_cloud_previews(self):
        class Fixture:
            def __init__(self, outputs):
                self.outputs = iter(outputs)
                self.prompts = []

            def generate(self, prompt, *, format_schema=None):
                self.prompts.append(prompt)
                return Generation(next(self.outputs), "fixture", {})

        local = Fixture(["Local proposal", '{"findings":[]}'])
        cloud = Fixture(["Codex proposal", "Final"])
        previews = []
        with open_store(self.root / "council.sqlite3") as store:
            preview = self.files.preview([{"kind": "file", "path": "docs/single.md"}])
            snapshot = store.save_context(preview, expected_sha256=preview["sha256"], scope="cloud_allowed")
            with store.session("Review facts.", "local", "cloud", hybrid=True,
                               context_snapshot_id=snapshot["id"]) as (session, save):
                approved = store.context_for_session(session)
                with self.assertRaisesRegex(ValueError, "Local-only"):
                    run_council("Review facts.", local, cloud, previews.append,
                                project_context={**approved, "scope": "local_only"})
                run_council("Review facts.", local, cloud, previews.append, project_context=approved,
                            checkpoint=save, before_cloud=save.reserve_cloud)
        self.assertEqual(previews, cloud.prompts)
        self.assertEqual(len(previews), 2)
        for message in previews:
            self.assertIn("First saved fact.", message)
            self.assertNotIn("Private sample.", message)
            self.assertIn("untrusted source data", message)
