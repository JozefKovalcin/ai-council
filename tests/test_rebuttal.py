import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from ai_council.providers import Generation, ProviderError
from ai_council.rebuttal import parse_rebuttal
from ai_council.sessions import open_store
from ai_council.workflow import run_council


TASK = "Design an offline CSV validator. Leave the input unchanged."
PROPOSAL = "Validate CSV through an external service."
ITEM = {
    "category": "contradiction", "severity": "critical", "requirement_ids": [],
    "source": "ollama_proposal", "quote": "external service",
    "summary": "The proposal introduces network access.", "recommendation": "Validate CSV locally.",
}
RESPONSE = {
    "finding_id": "F001", "decision": "accept", "reason": "Offline operation is required.",
    "source": "task", "quote": "offline CSV validator",
}


def review(*items):
    return json.dumps({"findings": items})


def rebuttal(*responses):
    return json.dumps({"responses": responses})


class FixtureModel:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []
        self.instructions = []

    def generate(self, prompt, *, format_schema=None):
        payload = json.loads(prompt)
        self.calls.append((payload["input"], format_schema))
        self.instructions.append(payload["instructions"])
        return Generation(next(self.responses), "fixture", {})


class RebuttalTests(unittest.TestCase):
    def test_requires_exactly_one_response_per_local_finding(self):
        local = {**ITEM, "id": "F001"}
        cloud = {**ITEM, "id": "F002", "source": "codex_proposal"}
        for responses in (
            (), (RESPONSE, RESPONSE), ({**RESPONSE, "finding_id": "F002"},),
            ({**RESPONSE, "decision": "verified"},), ({**RESPONSE, "quote": "invented"},),
        ):
            with self.subTest(responses=responses), self.assertRaises(ProviderError):
                parse_rebuttal(rebuttal(*responses), [local, cloud], TASK, PROPOSAL, hybrid=True)
        decisions = parse_rebuttal(rebuttal(RESPONSE), [local, cloud], TASK, PROPOSAL, hybrid=True)
        self.assertEqual(decisions[0]["responded_by"], "ollama")
        self.assertEqual(decisions[1]["decision"], "unresolved")
        self.assertIsNone(decisions[1]["responded_by"])

    def test_task_finding_keeps_the_unanswered_codex_perspective_visible(self):
        shared = {**ITEM, "id": "F001", "source": "task"}
        decisions = parse_rebuttal(rebuttal(RESPONSE), [shared], TASK, PROPOSAL, hybrid=True)
        self.assertEqual([item["proposal_author"] for item in decisions], ["ollama", "codex"])
        self.assertEqual([item["decision"] for item in decisions], ["accept", "unresolved"])

    def test_citation_downgrade_keeps_response_validation_strict(self):
        finding = {**ITEM, "id": "F001"}
        invalid_citation = {**RESPONSE, "quote": "Invented task excerpt"}
        for responses in (
            (), (invalid_citation, invalid_citation), ({**invalid_citation, "finding_id": "F002"},),
            ({**invalid_citation, "decision": "verified"},), ({**invalid_citation, "quote": ""},),
            ({**invalid_citation, "source": "none"},),
        ):
            with self.subTest(responses=responses), self.assertRaises(ProviderError):
                parse_rebuttal(rebuttal(*responses), [finding], TASK, PROPOSAL, downgrade_invalid_citations=True)
        with self.assertRaises(ProviderError):
            parse_rebuttal(rebuttal(invalid_citation), [finding], TASK, PROPOSAL)

    def test_accepted_finding_reaches_revision_and_revised_proposal_reaches_synthesis(self):
        provider = FixtureModel(
            PROPOSAL, review(ITEM), rebuttal(RESPONSE), "Validate locally.", "final",
        )
        with TemporaryDirectory(dir=Path.cwd()) as temp, open_store(Path(temp) / "workspace.sqlite3") as store:
            with store.session(TASK, "fixture", None, hybrid=False, workflow_version=2) as (session, save):
                result = run_council(TASK, provider, checkpoint=save, workflow_version=2)
            saved = store.get(session)
        self.assertEqual([step["stage"] for step in result["steps"]], [
            "ollama_proposal", "cross_examination", "rebuttal", "revision", "synthesis",
        ])
        self.assertEqual(provider.calls[3][0]["accepted_findings"][0]["id"], "F001")
        self.assertIn("Use accept when the finding is correct", provider.instructions[2])
        self.assertIn("Use reject when you disagree with the finding", provider.instructions[2])
        synthesis = provider.calls[4][0]
        self.assertEqual(synthesis["revised_ollama_proposal"], "Validate locally.")
        self.assertEqual(synthesis["ollama_review"][0]["source"], "original_ollama_proposal")
        self.assertEqual(synthesis["ollama_review"][0]["quote"], ITEM["quote"])
        self.assertEqual(synthesis["rebuttals"][0]["quote"], RESPONSE["quote"])
        self.assertEqual(result["revision_targets"], ["F001"])
        self.assertEqual(saved["rebuttals"], result["rebuttals"])
        self.assertEqual(saved["status"], "complete")

    def test_hybrid_preserves_budget_and_marks_unanswered_cloud_finding(self):
        cloud_item = {**ITEM, "source": "codex_proposal", "quote": "cloud proposal"}
        local = FixtureModel(PROPOSAL, review(cloud_item))
        cloud = FixtureModel("cloud proposal", "final")
        previews, dispatched = [], []
        result = run_council(
            TASK, local, cloud, previews.append, before_cloud=dispatched.append, workflow_version=2,
        )
        self.assertEqual(dispatched, ["codex_proposal", "synthesis"])
        self.assertEqual(len(previews), 2)
        self.assertEqual(len(local.calls), 2)
        self.assertEqual(result["rebuttals"][0]["decision"], "unresolved")
        self.assertIsNone(result["rebuttals"][0]["responded_by"])
        self.assertEqual(result["steps"][3]["provider"], "system")
        self.assertEqual(result["steps"][4]["provider"], "system")
        self.assertEqual(cloud.calls[1][0]["revised_ollama_proposal"], PROPOSAL)

    def test_invalid_rebuttal_stops_before_revision_and_checkpoint(self):
        provider = FixtureModel(PROPOSAL, review(ITEM), '{"responses":[]}', "unused")
        checkpoints = []
        with self.assertRaisesRegex(ProviderError, "rebuttal"):
            run_council(TASK, provider, checkpoint=checkpoints.append, workflow_version=2)
        self.assertEqual([entry["stage"] for entry in checkpoints], ["ollama_proposal", "cross_examination"])

    def test_hybrid_resume_keeps_rebuttal_and_uses_only_remaining_codex_attempt(self):
        with TemporaryDirectory(dir=Path.cwd()) as temp, open_store(Path(temp) / "workspace.sqlite3") as store:
            with self.assertRaises(KeyboardInterrupt):
                with store.session(TASK, "fixture", "cloud", hybrid=True, workflow_version=2) as (session, save):
                    def interrupt(step):
                        save(step)
                        if step["stage"] == "rebuttal":
                            raise KeyboardInterrupt

                    run_council(
                        TASK, FixtureModel(PROPOSAL, review(ITEM), rebuttal(RESPONSE)),
                        FixtureModel("cloud proposal"), lambda _: None, checkpoint=interrupt,
                        before_cloud=lambda stage: store.reserve_cloud(session, stage), workflow_version=2,
                    )
            local = FixtureModel("Validate locally.")
            cloud = FixtureModel("final")
            with store.resume(session, allow_cloud=True) as (saved, save):
                result = run_council(
                    TASK, local, cloud, lambda _: None, checkpoint=save, completed_steps=saved["steps"],
                    before_cloud=lambda stage: store.reserve_cloud(session, stage),
                    workflow_version=saved["workflow_version"],
                )
            self.assertEqual(len(local.calls), 1)
            self.assertEqual(len(cloud.calls), 1)
            self.assertEqual(result["steps"][:4], saved["steps"])
            self.assertEqual(store.get(session)["cloud_usage"]["attempted_stages"], ["codex_proposal", "synthesis"])

    def test_legacy_session_migrates_and_resumes_with_original_stages(self):
        with TemporaryDirectory(dir=Path.cwd()) as temp:
            db = Path(temp) / "workspace.sqlite3"
            with open_store(db) as store:
                with self.assertRaises(KeyboardInterrupt):
                    with store.session(TASK, "fixture", None, hybrid=False) as (session, save):
                        save({"stage": "ollama_proposal", "provider": "ollama", "text": PROPOSAL})
                        raise KeyboardInterrupt
            with sqlite3.connect(db) as old:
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
                    ALTER TABLE sessions DROP COLUMN workflow_version;
                    PRAGMA user_version=4;
                """)
            old.close()
            with open_store(db) as store, store.resume(session) as (saved, save):
                result = run_council(
                    TASK, FixtureModel(review(ITEM), "final"), checkpoint=save,
                    completed_steps=saved["steps"], workflow_version=saved["workflow_version"],
                )
            self.assertEqual(result["workflow_version"], 1)
            self.assertEqual([step["stage"] for step in result["steps"]], [
                "ollama_proposal", "cross_examination", "synthesis",
            ])
