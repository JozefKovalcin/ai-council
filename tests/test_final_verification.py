from contextlib import contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ai_council.__main__ import main
from ai_council.final_verification import parse_verification, verification_targets
from ai_council.providers import Generation, ProviderError
from ai_council.requirements import manual_requirements
from ai_council.sessions import open_store
from ai_council.workflow import run_council


TASK = "Design an offline CSV validator. Leave the input unchanged."
FINAL = "Validate CSV offline."
COVERED = {"target_id": "task", "status": "covered", "reason": "The prompt calls for offline validation.",
           "quote": FINAL}


def assessment(*items):
    return json.dumps({"assessments": items})


class FixtureModel:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []

    def generate(self, prompt, *, format_schema=None):
        self.calls.append((json.loads(prompt)["input"], format_schema))
        value = next(self.responses)
        if isinstance(value, Exception):
            raise value
        return Generation(value, "fixture", {})


class FinalVerificationTests(unittest.TestCase):
    def test_checks_every_applicable_requirement_and_critical_finding(self):
        entries = manual_requirements(["Work offline.", "Optional draft item."])
        entries[1]["verification_status"] = "not_applicable"
        findings = [
            {"id": "F001", "severity": "critical", "summary": "Input safety is unspecified.",
             "recommendation": "Leave the source unchanged."},
            {"id": "F002", "severity": "minor", "summary": "A style preference.", "recommendation": "Prefer CSV."},
        ]
        targets = verification_targets(entries, findings)
        self.assertEqual([item["id"] for item in targets], ["task", "R001", "F001"])
        report = parse_verification(assessment(
            COVERED,
            {**COVERED, "target_id": "R001"},
            {"target_id": "F001", "status": "unresolved", "reason": "The draft omits input preservation.", "quote": ""},
        ), targets, FINAL)
        self.assertEqual(report["status"], "unresolved")
        self.assertEqual(report["unresolved_targets"], ["F001"])

    def test_rejects_missing_duplicate_unknown_and_invented_coverage(self):
        targets = verification_targets([], [])
        for items in (
            (), (COVERED, COVERED), ({**COVERED, "target_id": "R001"},),
            ({**COVERED, "status": "verified"},), ({**COVERED, "quote": "Invented evidence."},),
            ({**COVERED, "quote": ""},),
        ):
            with self.subTest(items=items), self.assertRaises(ProviderError):
                parse_verification(assessment(*items), targets, FINAL)

    def test_hybrid_resume_after_synthesis_never_needs_codex_or_cloud_consent(self):
        with TemporaryDirectory(dir=Path.cwd()) as temp:
            path = Path(temp) / "workspace.sqlite3"
            with open_store(path) as store:
                with self.assertRaisesRegex(ProviderError, "final_verification"):
                    with store.session(TASK, "fixture", "cloud", hybrid=True, workflow_version=3) as (session, save):
                        run_council(
                            TASK, FixtureModel("proposal", '{"findings":[]}', ProviderError("local verifier unavailable")),
                            FixtureModel("cloud proposal", FINAL), lambda _: None, checkpoint=save,
                            before_cloud=lambda stage: store.reserve_cloud(session, stage), workflow_version=3,
                        )
                saved = store.get(session)
                self.assertEqual(saved["status"], "failed")
                self.assertIsNone(saved["final"])
                self.assertEqual(saved["steps"][-1]["text"], FINAL)
                self.assertEqual(saved["cloud_usage"]["attempted_stages"], ["codex_proposal", "synthesis"])

            @contextmanager
            def db():
                with open_store(path) as store:
                    yield store

            local = FixtureModel(assessment(COVERED))
            with (
                patch("ai_council.__main__.open_store", db),
                patch("ai_council.__main__.Ollama", return_value=local),
                patch("ai_council.__main__.find_codex") as find_codex,
                patch("ai_council.__main__.Codex") as codex,
                redirect_stdout(StringIO()) as output,
                redirect_stderr(StringIO()),
            ):
                self.assertEqual(main(["resume", session, "--json"]), 0)
            self.assertEqual(len(local.calls), 1)
            self.assertIsNotNone(local.calls[0][1])
            self.assertEqual(local.calls[0][0]["synthesized_prompt"], FINAL)
            find_codex.assert_not_called()
            codex.assert_not_called()
            exported = json.loads(output.getvalue())
            self.assertEqual(exported["final"], FINAL)
            self.assertEqual(exported["final_verification"]["status"], "covered")
            self.assertEqual(exported["cloud_usage"], saved["cloud_usage"])
            with open_store(path) as store:
                shown = store.get(session)
            self.assertEqual(shown["final"], FINAL)
            self.assertEqual(shown["final_verification"], exported["final_verification"])

    def test_invalid_assessment_leaves_synthesis_saved_and_final_pending(self):
        with TemporaryDirectory(dir=Path.cwd()) as temp, open_store(Path(temp) / "workspace.sqlite3") as store:
            with self.assertRaisesRegex(ProviderError, "final_verification"):
                with store.session(TASK, "fixture", None, hybrid=False, workflow_version=3) as (session, save):
                    run_council(
                        TASK, FixtureModel("proposal", '{"findings":[]}', FINAL, '{"assessments":[]}'),
                        checkpoint=save, workflow_version=3,
                    )
            result = store.get(session)
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["steps"][-1]["stage"], "synthesis")
            self.assertNotIn("final_verification", result)

    def test_legacy_workflow_still_finishes_at_synthesis(self):
        output = run_council(
            TASK, FixtureModel("proposal", '{"findings":[]}', FINAL), workflow_version=2,
        )
        self.assertEqual(output["steps"][-1]["stage"], "synthesis")
        self.assertNotIn("final_verification", output)

    def test_verifier_receives_approved_exclusion_even_though_it_is_not_a_target(self):
        entries = manual_requirements(["Leave the input unchanged."])
        entries[0]["verification_status"] = "not_applicable"
        provider = FixtureModel("proposal", '{"findings":[]}', FINAL, assessment(COVERED))
        run_council(TASK, provider, requirements=entries, workflow_version=3)
        review = provider.calls[-1][0]
        self.assertEqual([item["id"] for item in review["targets"]], ["task"])
        self.assertEqual(review["approved_exclusions"][0]["id"], "R001")
        self.assertEqual(review["approved_exclusions"][0]["original_text"], "Leave the input unchanged.")

    def test_completed_v3_archive_rejects_missing_stages_and_changed_assessment(self):
        with TemporaryDirectory(dir=Path.cwd()) as temp, open_store(Path(temp) / "workspace.sqlite3") as store:
            with store.session(TASK, "fixture", None, hybrid=False, workflow_version=3) as (session, save):
                result = run_council(TASK, FixtureModel("proposal", '{"findings":[]}', FINAL, assessment(COVERED)),
                                     checkpoint=save, workflow_version=3)
            final_step = result["steps"][-1]
            with store.connection:
                store.connection.execute(
                    "UPDATE steps SET data=? WHERE session_id=? AND stage='final_verification'",
                    (json.dumps({**final_step, "final_verification": {"status": "verified"}}), session),
                )
            with self.assertRaisesRegex(ProviderError, "saved report"):
                store.get(session)
            with store.connection:
                store.connection.execute("UPDATE steps SET data=? WHERE session_id=? AND stage='final_verification'",
                                         (json.dumps(final_step), session))
                store.connection.execute("DELETE FROM steps WHERE session_id=? AND stage='revision'", (session,))
            with self.assertRaisesRegex(ValueError, "checkpoint"):
                store.get(session)

    def test_oversized_saved_prompt_can_resume_with_explicit_extended_context(self):
        long_final = FINAL + " additional" * 550
        with TemporaryDirectory(dir=Path.cwd()) as temp:
            path = Path(temp) / "workspace.sqlite3"
            with open_store(path) as store:
                with self.assertRaisesRegex(ProviderError, "fixture interruption"):
                    with store.session(TASK, "fixture", None, hybrid=False, workflow_version=3) as (session, save):
                        run_council(
                            TASK,
                            FixtureModel("proposal", '{"findings":[]}', long_final, ProviderError("fixture interruption")),
                            checkpoint=save, workflow_version=3,
                        )

            @contextmanager
            def db():
                with open_store(path) as store:
                    yield store

            requests = []

            def transport(method, path, payload=None):
                if path == "/api/tags":
                    return {"models": [{"name": "fixture"}]}
                if path == "/api/ps":
                    return {"models": []}
                requests.append(payload)
                return {"done": True, "response": assessment(COVERED)}

            with (
                patch("ai_council.__main__.open_store", db),
                patch("ai_council.providers.Ollama._request", side_effect=transport),
                redirect_stdout(StringIO()) as output,
                redirect_stderr(StringIO()) as notices,
            ):
                self.assertEqual(main(["resume", session, "--json"]), 1)
                self.assertIn("context", notices.getvalue())
                self.assertEqual(main(["resume", session, "--json", "--context", "16384"]), 0)
            self.assertEqual(len(requests), 1)
            self.assertEqual(requests[0]["options"]["num_ctx"], 16384)
            self.assertEqual(json.loads(requests[0]["prompt"])["input"]["synthesized_prompt"], long_final)
            self.assertEqual(json.loads(output.getvalue())["final"], long_final)
