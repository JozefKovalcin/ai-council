import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest

from fastapi.testclient import TestClient

from ai_council.final_verification import VERIFICATION_SCHEMA
from ai_council.findings import REVIEW_SCHEMA
from ai_council.providers import Generation
from ai_council.web import create_app


ORIGIN = "http://127.0.0.1:8765"
HEADERS = {"Origin": ORIGIN}
TASK = "Validate the CSV offline. Discuss whether to allow network checks."
FINAL = "Validate the CSV with a local parser."


class RegistryApiTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        self.database = folder / "registry.sqlite3"
        self.source = folder / "saved-result.txt"
        self.source.write_text("Fixture output that should stay local.\nSecond line.", encoding="utf-8")
        self.path = self.source.relative_to(Path.cwd()).as_posix()
        self.calls = []
        self.client = self.enterContext(TestClient(create_app(self.database, ollama=self.ollama), base_url=ORIGIN))

    def ollama(self, _model="", **_settings):
        calls = self.calls

        class Fixture:
            def models(self):
                return [{"name": "fixture"}]

            def generate(self, prompt, *, format_schema=None, on_text=None):
                inputs = json.loads(prompt)["input"]
                calls.append(inputs)
                if format_schema == VERIFICATION_SCHEMA:
                    response = json.dumps({"assessments": [
                        {"target_id": target["id"], "status": "covered", "reason": "Fixture coverage.", "quote": FINAL}
                        for target in inputs["targets"]
                    ]})
                elif format_schema == REVIEW_SCHEMA:
                    response = json.dumps({"findings": [{
                        "category": "assumption", "severity": "minor", "requirement_ids": ["R001"], "source": "task",
                        "quote": "Validate the CSV offline.", "summary": "The input delimiter is unspecified.",
                        "recommendation": "Make the delimiter configurable.",
                    }]})
                elif format_schema is not None:
                    response = json.dumps({
                        "responses": [{"finding_id": "F001", "decision": "unresolved", "reason": "No delimiter was supplied.",
                                       "source": "none", "quote": ""}],
                    })
                else:
                    response = FINAL
                return Generation(response, "fixture", {})

        return Fixture()

    def post(self, url, body):
        return self.client.post(url, json=body, headers=HEADERS)

    def prepare(self):
        response = self.post("/api/sessions/prepare", {
            "task": TASK, "model": "fixture", "requirements": ["Use a local parser.", "Allow network checks."],
        })
        self.assertEqual(response.status_code, 201, response.text)
        location = response.headers["location"]
        self.assertTrue(location.endswith("/requirements"))
        return location.removesuffix("/requirements")

    def revise(self, endpoint, **body):
        return self.post(endpoint + "/requirements/revise", body)

    def reference(self, endpoint, **changes):
        return self.post(endpoint + "/evidence/references", {
            "revision": 1, "requirement_id": "R001", "path": self.path, "start_line": 1, "end_line": 1, **changes,
        })

    def complete(self, endpoint, revision=1):
        response = self.post(endpoint + "/requirements/approve", {"revision": revision})
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.headers["location"], endpoint)
        deadline = monotonic() + 5
        while monotonic() < deadline:
            detail = self.client.get(endpoint).json()
            if detail["status"] != "running":
                self.assertEqual(detail["status"], "complete", detail)
                return detail
            sleep(0.02)
        self.fail("The fixture run did not complete.")

    def test_prepare_edit_exclude_and_resolve_before_starting_the_pinned_revision(self):
        endpoint = self.prepare()
        self.assertEqual(self.calls, [])
        original = self.client.get(endpoint + "/requirements").json()
        self.assertEqual(original["revision"], 1)
        self.assertIsNone(original["pinned_revision"])
        edited = self.revise(endpoint, revision=1, requirement_id="R001", interpretation="Use a local CSV parser.",
                             acceptance_criterion="Run with networking disabled.", priority="preferred")
        self.assertEqual(edited.json(), {"revision": 2})
        conflict = self.revise(endpoint, revision=2, requirement_id="R001", conflict_with="R002",
                               conflict_action="add", conflict_note="Networking conflicts with the offline requirement.")
        self.assertEqual(conflict.json(), {"revision": 3})
        stale = self.revise(endpoint, revision=1, requirement_id="R001", interpretation="Cannot overwrite.")
        self.assertEqual(stale.status_code, 409)
        blocked = self.post(endpoint + "/requirements/approve", {"revision": 3})
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.revise(endpoint, revision=3, requirement_id="R002", status="not_applicable").json(), {"revision": 4})
        resolved = self.revise(endpoint, revision=4, requirement_id="R001", conflict_with="R002",
                               conflict_action="resolve", conflict_note="The optional network checks are excluded.")
        self.assertEqual(resolved.json(), {"revision": 5})
        self.assertEqual(self.post(endpoint + "/requirements/approve", {"revision": 4}).status_code, 409)
        detail = self.complete(endpoint, revision=5)
        self.assertEqual({row["target_id"] for row in detail["final_verification"]["assessments"]}, {"task", "R001"})
        self.assertEqual(self.calls[0]["requirements"][0]["interpretation"], "Use a local CSV parser.")
        self.assertEqual(self.calls[0]["requirements"][1]["verification_status"], "not_applicable")
        self.assertEqual(self.post(endpoint + "/requirements/approve", {"revision": 5}).status_code, 409)
        prior = self.client.get(endpoint + "/requirements?revision=1").json()
        self.assertEqual(prior["entries"], original["entries"])
        current = self.client.get(endpoint + "/requirements").json()
        self.assertEqual(current["pinned_revision"], 5)
        self.assertEqual(current["entries"][0]["conflicts"][0]["status"], "resolved")
        self.assertEqual(current["assumptions"][0]["summary"], "The input delimiter is unspecified.")
        report = self.client.get(endpoint + "/evidence").json()
        self.assertEqual(report["requirements"][0]["verification_status"], "pending")

    def test_typed_references_claims_and_human_verification_recheck_evidence(self):
        endpoint = self.prepare()
        references = []
        for kind in ("file", "test", "command", "document", "external"):
            extra = {"locator": "https://example.test/results#section", "external_approved": True} if kind == "external" else {}
            response = self.reference(endpoint, kind=kind, label="Saved result", **extra)
            self.assertEqual(response.status_code, 201, response.text)
            references.append(response.json()["id"])
        for classification in ("verified", "supported_inference", "assumption", "unverified", "contradicted"):
            claim = self.post(endpoint + "/evidence/claims", {
                "revision": 1, "requirement_id": "R001", "classification": classification,
                "text": f"Fixture claim for {classification}.", "evidence_ids": references[:1],
            })
            self.assertEqual(claim.status_code, 201, claim.text)
        verification = {"revision": 1, "requirement_id": "R001", "status": "verified", "note": "Read saved output."}
        self.assertEqual(self.post(endpoint + "/evidence/verification", verification).status_code, 422)
        verification["evidence_ids"] = references[:1]
        self.assertEqual(self.post(endpoint + "/evidence/verification", verification).status_code, 201)
        report = self.client.get(endpoint + "/evidence")
        self.assertEqual(report.status_code, 200)
        self.assertEqual(report.headers["cache-control"], "no-store")
        self.assertEqual(report.json()["evidence"][-1]["kind"], "external")
        self.assertEqual(report.json()["requirements"][0]["verification_status"], "verified")
        self.assertNotIn("Fixture output that should stay local", report.text)
        self.source.write_text("Changed content.", encoding="utf-8")
        report = self.client.get(endpoint + "/evidence").json()
        self.assertTrue(all(entry["source_status"] == "changed" for entry in report["evidence"]))
        self.assertEqual(report["requirements"][0]["recorded_status"], "verified")
        self.assertEqual(report["requirements"][0]["verification_status"], "unresolved")
        effective = {claim["classification"]: claim["effective_classification"] for claim in report["claims"]}
        self.assertEqual(effective, {
            "verified": "unverified", "supported_inference": "unverified", "assumption": "assumption",
            "unverified": "unverified", "contradicted": "unverified",
        })
        self.assertEqual(self.calls, [])

    def test_rejects_foreign_origins_and_unsaved_or_unauthorized_sources(self):
        endpoint = self.prepare()
        ordinary = {"revision": 1, "requirement_id": "R001", "path": self.path, "start_line": 1, "end_line": 1}
        self.assertEqual(self.client.post(endpoint + "/evidence/references", json=ordinary).status_code, 403)
        self.assertEqual(self.client.get(endpoint + "/evidence", headers={"Sec-Fetch-Site": "cross-site"}).status_code, 403)
        self.assertEqual(self.client.get(endpoint + "/requirements", headers={"Origin": "http://foreign.test"}).status_code, 403)
        self.assertEqual(self.reference(endpoint, path="../private.txt").status_code, 422)
        self.assertEqual(self.reference(endpoint, path=".council-local/auth.json").status_code, 422)
        self.assertEqual(self.reference(endpoint, path="missing-test-output.txt", kind="test", label="Test output").status_code, 422)
        self.assertEqual(self.reference(endpoint, kind="external", label="External", locator="https://example.test").status_code, 422)
        self.assertEqual(self.reference(endpoint, kind="external", label="External",
                                        locator="https://example.test/?token=private", external_approved=True).status_code, 422)
        self.assertEqual(self.reference(endpoint, revision=99).status_code, 404)
        self.assertEqual(self.client.get(endpoint + "/requirements?revision=0").status_code, 422)
        self.assertEqual(self.client.get(endpoint + "/evidence").json()["evidence"], [])

    def test_export_uses_pinned_evidence_after_a_new_requirements_revision(self):
        endpoint = self.prepare()
        recorded = self.reference(endpoint, kind="test", label="Pinned test result").json()["id"]
        self.complete(endpoint)
        revision = self.revise(endpoint, revision=1, requirement_id="R001", interpretation="Use a new strategy.")
        self.assertEqual(revision.json(), {"revision": 2})
        new = self.reference(endpoint, revision=2, kind="test", label="New test result").json()["id"]
        self.assertEqual(self.client.get(endpoint + "/evidence?revision=2").json()["evidence"][0]["id"], new)
        before = self.database.read_bytes()
        export = self.client.get(endpoint + "/export")
        self.assertEqual(export.status_code, 200)
        self.assertEqual(export.json()["requirements_revision"], 1)
        self.assertEqual(export.json()["evidence_report"]["evidence"][0]["id"], recorded)
        self.assertNotIn("New test result", export.text)
        self.assertEqual(self.database.read_bytes(), before)
