from contextlib import contextmanager, redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ai_council.__main__ import main
from ai_council.evidence import inspect_file
from ai_council.requirements import manual_requirements
from ai_council.sessions import SCHEMA_VERSION, open_store


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd()))).resolve()
        self.database = self.root / "test.sqlite3"
        self.source = self.root / "example.txt"
        self.data = b"setup\r\nThe asserted result.\r\n"
        self.source.write_bytes(self.data)
        with open_store(self.database, project_root=self.root) as store:
            self.session = store.prepare(
                "Check the output.", "fixture", manual_requirements(["Output is correct.", "Keep source intact."]),
            )

    def attach(self, registry, requirement="R001"):
        return registry.add_file(self.session, 1, requirement, "example.txt", 2, 2)

    def test_typed_references_and_claims_preserve_provenance_and_recheck_drift(self):
        with open_store(self.database, project_root=self.root) as store:
            registry = store.evidence
            refs = []
            for kind in ("file", "test", "command", "document"):
                refs.append(registry.add_file(self.session, 1, "R001", "example.txt", 2, 2, kind=kind, label="Saved result"))
            with self.assertRaisesRegex(ValueError, "Approve"):
                registry.add_file(self.session, 1, "R001", "example.txt", 1, 2, kind="external",
                                  label="Saved manual", locator="https://example.test/manual")
            with self.assertRaisesRegex(ValueError, "HTTPS"):
                registry.add_file(self.session, 1, "R001", "example.txt", 1, 2, kind="external",
                                  label="Saved manual", locator="https://secret@example.test/manual", external_approved=True)
            refs.append(registry.add_file(self.session, 1, "R001", "example.txt", 1, 2, kind="external",
                                          label="Saved manual", locator="https://example.test/manual", external_approved=True))
            with self.assertRaisesRegex(ValueError, "current evidence"):
                registry.add_claim(self.session, 1, "R001", "An unsupported fact.", "verified", [])
            for classification in ("verified", "supported_inference", "assumption", "unverified", "contradicted"):
                registry.add_claim(self.session, 1, "R001", "A saved claim.", classification, refs)
            report = registry.report(self.session)
            self.assertEqual([item["kind"] for item in report["evidence"]], ["file", "test", "command", "document", "external"])
            self.assertEqual(report["evidence"][-1]["locator"], "https://example.test/manual")
            self.assertEqual(report["requirements"][0]["verification_status"], "pending")
            self.source.write_bytes(b"new facts\r\nnew result\r\n")
            drift = registry.report(self.session)
            self.assertEqual([claim["effective_classification"] for claim in drift["claims"]],
                             ["unverified", "unverified", "assumption", "unverified", "unverified"])
            self.assertEqual(drift["claims"][0]["classification"], "verified")

    def test_file_fingerprint_and_line_range_are_persisted_without_excerpts(self):
        with open_store(self.database, project_root=self.root) as store:
            evidence_id = self.attach(store.evidence)
        with open_store(self.database, project_root=self.root) as store:
            report = store.evidence.report(self.session)
        evidence = report["evidence"][0]
        self.assertEqual(evidence["id"], evidence_id)
        self.assertEqual(evidence["path"], "example.txt")
        self.assertEqual((evidence["start_line"], evidence["end_line"]), (2, 2))
        self.assertEqual(evidence["sha256"], sha256(self.data).hexdigest())
        self.assertEqual(evidence["source_status"], "current")
        self.assertNotIn("The asserted result", json.dumps(report))
        self.assertEqual(report["requirements"][0]["verification_status"], "pending")

    def test_only_current_references_from_the_same_requirement_can_verify(self):
        with open_store(self.database, project_root=self.root) as store:
            registry = store.evidence
            good = self.attach(registry)
            other = self.attach(registry, "R002")
            for refs in ([], [other], ["E99999"]):
                with self.subTest(refs=refs), self.assertRaisesRegex(ValueError, "evidence"):
                    registry.verify(self.session, 1, "R001", "verified", refs, "I reviewed the output.")
            registry.verify(self.session, 1, "R001", "verified", [good], "I reviewed the output.")
            item = registry.report(self.session)["requirements"][0]
            self.assertEqual(item["verification_status"], "verified")
            self.assertEqual(item["evidence_refs"], [good])
            self.source.write_bytes(b"changed setup\r\nThe asserted result.\r\n")
            drift = registry.report(self.session)
            self.assertEqual(drift["evidence"][0]["source_status"], "changed")
            self.assertEqual(drift["requirements"][0]["verification_status"], "unresolved")
            self.assertEqual(drift["requirements"][0]["recorded_status"], "verified")
            with self.assertRaisesRegex(ValueError, "current"):
                registry.verify(self.session, 1, "R001", "verified", [good], "Old evidence.")

    def test_does_not_inherit_decisions_into_a_new_revision(self):
        with open_store(self.database, project_root=self.root) as store:
            registry = store.evidence
            item = self.attach(registry)
            registry.verify(self.session, 1, "R001", "verified", [item], "I reviewed it.")
            store.revise_requirements(self.session, 1, requirement_id="R001", interpretation="Stronger requirement.")
            self.assertEqual(registry.report(self.session, 1)["requirements"][0]["verification_status"], "verified")
            latest = registry.report(self.session)
            self.assertEqual(latest["revision"], 2)
            self.assertEqual(latest["requirements"][0]["verification_status"], "pending")
            self.assertEqual(latest["evidence"], [])
            with self.assertRaisesRegex(ValueError, "evidence"):
                registry.verify(self.session, 2, "R001", "verified", [item], "Uses the old revision.")

    def test_coverage_can_be_recorded_without_claiming_verification(self):
        with open_store(self.database, project_root=self.root) as store:
            registry = store.evidence
            registry.verify(self.session, 1, "R001", "covered", [], "The draft addresses this item.")
            report = registry.report(self.session)
            self.assertEqual(report["requirements"][0]["verification_status"], "covered")
            self.assertEqual(report["requirements"][0]["evidence_refs"], [])
            self.assertEqual(report["requirements"][1]["verification_status"], "pending")

    def test_invalid_paths_ranges_and_binary_sources_are_rejected(self):
        (self.root / ".env").write_text("PRIVATE", encoding="utf-8")
        (self.root / ".npmrc").write_text("PRIVATE", encoding="utf-8")
        (self.root / ".kube").mkdir()
        (self.root / ".kube" / "config").write_text("PRIVATE", encoding="utf-8")
        (self.root / "binary.txt").write_bytes(b"control\x00")
        (self.root / "one-line.txt").write_text("one\u2028line", encoding="utf-8")
        for path, start, end in (
            (str(self.source), 1, 1), ("../example.txt", 1, 1),
            ("example.txt:stream", 1, 1), (".env", 1, 1), (".git/config", 1, 1),
            (".npmrc", 1, 1), (".kube/config", 1, 1), ("one-line.txt", 2, 2),
            ("binary.txt", 1, 1), ("example.txt", 0, 1), ("example.txt", 2, 3),
        ):
            with self.subTest(path=path, start=start, end=end), self.assertRaises(ValueError):
                inspect_file(self.root, path, start, end)

    @unittest.skipUnless(os.name == "nt", "Windows handle verification")
    def test_handle_redirected_to_an_outside_or_private_file_is_rejected_before_reading(self):
        for target in (self.root.parent / "outside.txt", self.root / ".netrc"):
            with (
                self.subTest(target=target),
                patch("ai_council.evidence._windows_handle_path", return_value=target),
                patch("ai_council.evidence._read_regular_file") as read,
                self.assertRaises(ValueError),
            ):
                inspect_file(self.root, "example.txt", 1, 1)
            read.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "POSIX directory descriptors")
    def test_parent_symlink_is_rejected_by_directory_relative_open(self):
        with TemporaryDirectory(dir=self.root.parent) as outside:
            (Path(outside) / "outside.txt").write_text("outside", encoding="utf-8")
            (self.root / "alias").symlink_to(outside, target_is_directory=True)
            with self.assertRaises(ValueError):
                inspect_file(self.root, "alias/outside.txt", 1, 1)

    def test_cli_shows_verification_without_changing_workflow_inputs(self):
        @contextmanager
        def db():
            with open_store(self.database, project_root=self.root) as store:
                yield store

        def command(*args):
            with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()):
                self.assertEqual(main(args), 0)
            return json.loads(out.getvalue())

        with patch("ai_council.__main__.open_store", db):
            proof = command(
                "evidence", "add", self.session, "--revision", "1", "--requirement-id", "R001",
                "--file", "example.txt", "--start-line", "2",
            )
            command(
                "evidence", "verify", self.session, "--revision", "1", "--requirement-id", "R001",
                "--status", "verified", "--evidence", proof["id"], "--note", "I checked the cited line.",
            )
            shown = command("show", self.session)
        self.assertEqual(shown["verification"]["requirements"][0]["verification_status"], "verified")
        self.assertEqual(shown["registry"]["entries"][0]["verification_status"], "pending")

    def test_unrelated_v2_database_is_not_migrated(self):
        foreign = self.root / "other.sqlite3"
        with sqlite3.connect(foreign) as conn:
            conn.executescript("CREATE TABLE unrelated(a); PRAGMA user_version=2;")
        try:
            with self.assertRaisesRegex(ValueError, "schema"):
                with open_store(foreign, project_root=self.root):
                    self.fail("An unrelated database was opened.")
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 2)
        finally:
            conn.close()

    def test_existing_v2_draft_preserves_version_history_when_migrating(self):
        with sqlite3.connect(self.database) as conn:
            previous = conn.execute("SELECT * FROM requirement_versions").fetchall()
            conn.executescript("""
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
                DROP TABLE verification_events; DROP TABLE file_evidence;
                ALTER TABLE sessions DROP COLUMN workflow_version;
                PRAGMA user_version=2;
            """)
        conn.close()
        with open_store(self.database, project_root=self.root) as store:
            self.assertEqual(store.connection.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            self.assertEqual([tuple(row) for row in store.connection.execute("SELECT * FROM requirement_versions")],
                             previous)
            self.assertEqual(store.evidence.report(self.session)["evidence"], [])
