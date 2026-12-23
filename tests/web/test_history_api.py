from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from fastapi.testclient import TestClient

from ai_council.providers import Generation, ProviderError
from ai_council.requirements import manual_requirements
from ai_council.sessions import open_store
from ai_council.web import create_app
from ai_council.workflow import run_council


class FixtureModel:
    def __init__(self, *outputs):
        self.outputs = iter(outputs)

    def generate(self, prompt, *, format_schema=None):
        output = next(self.outputs)
        if isinstance(output, Exception):
            raise output
        return Generation(output, "browser-test-model", {})


class HistoryApiTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / "missing-parent" / "test.sqlite3"
        self.client = TestClient(create_app(self.database), base_url="http://127.0.0.1")
        self.addCleanup(self.client.close)

    def test_missing_database_serves_empty_history_without_initializing_store(self):
        history = self.client.get("/api/sessions")
        self.assertEqual(history.status_code, 200)
        self.assertEqual(history.json(), [])
        self.assertEqual(self.client.get("/api/sessions/" + "a" * 32).status_code, 404)
        self.assertFalse(self.database.parent.exists())

    def test_lists_recent_sessions_and_shows_legacy_and_v3_checkpoint_snapshots(self):
        with open_store(self.database) as store:
            with store.session("Old task", "fixture", None, hybrid=False) as (old, save):
                run_council("Old task", FixtureModel("Proposal", '{"findings":[]}', "Old synthesis"), checkpoint=save)
            with store.session("New task", "fixture", None, hybrid=False, workflow_version=3) as (new, save):
                run_council(
                    "New task", FixtureModel(
                        "Proposal", '{"findings":[]}', "New synthesis",
                        '{"assessments":[{"target_id":"task","status":"unresolved","reason":"Gap","quote":""}]}',
                    ),
                    checkpoint=save, workflow_version=3,
                )
            with self.assertRaises(ProviderError):
                with store.session("Failed task", "fixture", None, hybrid=False, workflow_version=3) as (failed, save):
                    run_council(
                        "Failed task", FixtureModel(
                            "Proposal", '{"findings":[]}', "Saved draft", ProviderError("Sensitive diagnostic"),
                        ),
                        checkpoint=save, workflow_version=3,
                    )

        before = self.database.read_bytes()
        history = self.client.get("/api/sessions")
        self.assertEqual(history.headers["cache-control"], "no-store")
        self.assertEqual([row["id"] for row in history.json()], [failed, new, old])
        self.assertTrue(all("error" not in row for row in history.json()))
        legacy = self.client.get(f"/api/sessions/{old}").json()
        self.assertEqual(legacy["final"], "Old synthesis")
        self.assertIsNone(legacy["final_verification"])
        self.assertEqual(legacy["findings"], [])
        self.assertEqual(legacy["rebuttals"], [])
        latest = self.client.get(f"/api/sessions/{new}").json()
        self.assertEqual(latest["final"], "New synthesis")
        self.assertEqual(latest["final_verification"]["unresolved_targets"], ["task"])
        self.assertEqual(latest["steps"][-1]["stage"], "final_verification")
        partial = self.client.get(f"/api/sessions/{failed}").json()
        self.assertIsNone(partial["final"])
        self.assertEqual(partial["steps"][-1]["text"], "Saved draft")
        self.assertNotIn("error", partial)
        self.assertEqual(self.database.read_bytes(), before)

    def test_detail_includes_validated_review_and_rebuttal(self):
        task = "Validate literal <tag> CSV values."
        review = json.dumps({"findings": [{
            "category": "requirement_gap", "severity": "critical", "requirement_ids": [], "source": "task",
            "quote": "literal <tag>", "summary": "The treatment of <tag> is unclear.",
            "recommendation": "Define how the validator handles literal tags.",
        }]})
        rebuttal = json.dumps({"responses": [{
            "finding_id": "F001", "decision": "unresolved", "reason": "The CSV rules still need clarification.",
            "source": "none", "quote": "",
        }]})
        coverage = json.dumps({"assessments": [
            {"target_id": target, "status": "unresolved", "reason": "Gap", "quote": ""}
            for target in ("task", "F001")
        ]})
        with open_store(self.database) as store:
            with store.session(task, "fixture", None, hybrid=False, workflow_version=3) as (session_id, save):
                run_council(task, FixtureModel("Proposal", review, rebuttal, "Saved prompt", coverage),
                            checkpoint=save, workflow_version=3)

        response = self.client.get(f"/api/sessions/{session_id}")
        self.assertEqual(response.status_code, 200, response.text)
        detail = response.json()
        self.assertEqual(detail["findings"], [{
            "id": "F001", "category": "requirement_gap", "severity": "critical", "classification": "unverified",
            "summary": "The treatment of <tag> is unclear.", "recommendation": "Define how the validator handles literal tags.",
            "source": "task", "quote": "literal <tag>", "requirement_ids": [], "round": None,
        }])
        self.assertEqual(detail["rebuttals"], [{
            "finding_id": "F001", "decision": "unresolved", "reason": "The CSV rules still need clarification.",
            "source": "none", "quote": "", "proposal_author": "ollama", "responded_by": "ollama",
        }])
        self.assertEqual(detail["final_verification"]["unresolved_targets"], ["task", "F001"])

    def test_incompatible_database_is_distinct_from_empty_history(self):
        self.database.parent.mkdir()
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("PRAGMA user_version=1")
        result = self.client.get("/api/sessions")
        self.assertEqual(result.status_code, 503)
        self.assertNotIn(str(self.database), result.text)

    def test_complete_session_downloads_in_each_format(self):
        task = "Handle a literal <script> and preserve čísla."
        prompt = "Saved prompt. 👩‍💻\n```\n<script>literal</script>"
        with open_store(self.database) as store:
            with store.session(task, "fixture", None, hybrid=False) as (session_id, save):
                run_council(task, FixtureModel("Proposal", '{"findings":[]}', prompt), checkpoint=save)
        url = f"/api/sessions/{session_id}/export"
        for kind, extension in [("json", "json"), ("markdown", "md"), ("text", "txt")]:
            with self.subTest(format=kind):
                response = self.client.get(url, params={"format": kind})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["content-disposition"],
                                 f'attachment; filename="ai-council-{session_id}.{extension}"')
                self.assertEqual(response.headers["cache-control"], "no-store")
                if kind == "json":
                    data = response.json()
                    self.assertEqual(data["final"], prompt)
                    self.assertEqual(data["task"], task)
                    self.assertIn("steps", data)
                    self.assertEqual(data["debate_summary"]["finding_count"], 0)
                    self.assertNotIn("error", data)
                else:
                    self.assertIn("Execution metrics", response.text)
                    self.assertIn("Debate summary", response.text)
                    self.assertIn(prompt, response.text)
                    if kind == "markdown":
                        self.assertIn("\n````\n" + prompt + "\n````\n", response.text)
        self.assertEqual(self.client.get(url + "?format=html").status_code, 422)
        self.assertEqual(self.client.get(url, headers={"Origin": "http://example.test"}).status_code, 403)
        self.assertEqual(self.client.get(url, headers={"Sec-Fetch-Site": "cross-site"}).status_code, 403)

    def test_export_rejects_missing_and_incomplete_sessions(self):
        with open_store(self.database) as store:
            session_id = store.prepare("Draft", "fixture", [])
        self.assertEqual(self.client.get(f"/api/sessions/{session_id}/export").status_code, 409)
        self.assertEqual(self.client.get("/api/sessions/" + "f" * 32 + "/export").status_code, 404)

    def test_export_keeps_pinned_evidence_and_excludes_file_contents(self):
        source = self.database.parent.parent / "evidence.txt"
        source.write_text("Evidence contents stay local.", encoding="utf-8")
        relative = source.relative_to(Path.cwd()).as_posix()
        task = "Work offline."
        entries = manual_requirements([task])
        with open_store(self.database) as store:
            session = store.prepare(task, "fixture", entries)
            with store.session(task, "fixture", None, hybrid=False, prepared_id=session, revision=1) as (_, save):
                run_council(task, FixtureModel("Proposal", '{"findings":[]}', "Offline prompt"),
                            checkpoint=save, requirements=entries)
            evidence = store.evidence.add_file(session, 1, "R001", relative, 1, 1)
            store.evidence.verify(session, 1, "R001", "verified", [evidence], "Checked the source.")
            store.revise_requirements(session, 1, requirement_id="R001", interpretation="Keep it offline.")
        source.write_text("Changed evidence contents stay local.", encoding="utf-8")

        before = self.database.read_bytes()
        response = self.client.get(f"/api/sessions/{session}/export")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["requirements_revision"], 1)
        self.assertEqual(len(data["requirement_history"]), 2)
        self.assertIn("synthesis", data["stale_stages"])
        self.assertEqual(data["evidence_report"]["revision"], 1)
        self.assertEqual(data["evidence_report"]["evidence"][0]["source_status"], "changed")
        self.assertEqual(data["evidence_report"]["requirements"][0]["verification_status"], "unresolved")
        self.assertNotIn("contents stay local", response.text)
        self.assertEqual(self.database.read_bytes(), before)

    def test_invalid_checkpoint_returns_a_generic_error(self):
        with open_store(self.database) as store:
            with store.session("Task", "fixture", None, hybrid=False) as (session, save):
                save({"stage": "ollama_proposal", "text": "Draft", "usage": {"input_tokens": "Private diagnostic"}})
        result = self.client.get(f"/api/sessions/{session}")
        self.assertEqual(result.status_code, 503)
        self.assertNotIn("Private diagnostic", result.text)

    def test_reading_a_running_session_preserves_its_status_and_synthesis(self):
        task = "Test an active verification."
        with open_store(self.database) as store:
            with store.session(task, "fixture", None, hybrid=False, workflow_version=3) as (session, save):
                with self.assertRaises(ProviderError):
                    run_council(
                        task, FixtureModel("Proposal", '{"findings":[]}', "Saved draft", ProviderError("Paused")),
                        checkpoint=save, workflow_version=3,
                    )
                result = self.client.get(f"/api/sessions/{session}").json()
                self.assertEqual(result["status"], "running")
                self.assertIsNone(result["final"])
                self.assertEqual(result["steps"][-1]["text"], "Saved draft")
                self.assertEqual(store.recent()[0]["status"], "running")

    def test_rejects_foreign_host_and_unsafe_cross_origin_embedding(self):
        foreign = self.client.get("/api/sessions", headers={"Host": "example.invalid"})
        self.assertEqual(foreign.status_code, 400)
        cross_origin = self.client.get("/api/sessions", headers={"Origin": "https://example.invalid"})
        self.assertNotIn("access-control-allow-origin", cross_origin.headers)
        self.assertEqual(cross_origin.headers["cross-origin-resource-policy"], "same-origin")
        self.assertIn("frame-ancestors 'none'", cross_origin.headers["content-security-policy"])

    def test_sessions_and_models_reject_cross_site_and_set_security_headers(self):
        for path in ("/api/sessions", "/api/models"):
            self.assertEqual(self.client.get(path, headers={"Sec-Fetch-Site": "cross-site"}).status_code, 403)
            self.assertEqual(self.client.get(path, headers={"Origin": "http://evil.example"}).status_code, 403)
        for path in ("/api/sessions", "/api/diagnostics"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertEqual(response.headers["x-content-type-options"], "nosniff")
            self.assertEqual(response.headers["referrer-policy"], "no-referrer")
            self.assertEqual(response.headers["cross-origin-resource-policy"], "same-origin")
            self.assertIn("default-src 'self'", response.headers["content-security-policy"])


if __name__ == "__main__":
    unittest.main()
