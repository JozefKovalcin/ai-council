import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from ai_council.findings import parse_review
from ai_council.providers import Generation, ProviderError
from ai_council.requirements import manual_requirements
from ai_council.sessions import open_store
from ai_council.workflow import run_council


TASK = "Create an offline CSV validator. Preserve the input."
PROPOSAL = "Use a network service for validation."
ITEM = {
    "category": "contradiction", "severity": "critical", "requirement_ids": ["R001"],
    "source": "ollama_proposal", "quote": "Use a network service",
    "summary": "The proposal introduces a network dependency.",
    "recommendation": "Validate CSV locally.",
}


def review(*items):
    return json.dumps({"findings": items})


class FixtureModel:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []

    def generate(self, prompt, *, format_schema=None):
        self.calls.append((json.loads(prompt), format_schema))
        return Generation(next(self.responses), "fixture", {})


class FindingsTests(unittest.TestCase):
    def setUp(self):
        self.requirements = manual_requirements(["Validate offline."])
        self.inputs = {"task": TASK, "requirements": self.requirements, "ollama_proposal": PROPOSAL}

    def test_validated_findings_use_stable_ids_and_unverified_classification(self):
        assumption = {
            **ITEM, "category": "assumption", "severity": "important", "source": "task",
            "quote": "offline CSV validator", "summary": "CSV dialect is unspecified.",
        }
        items = parse_review(review(ITEM, ITEM, assumption), self.inputs)
        self.assertEqual([item["id"] for item in items], ["F001", "F002"])
        self.assertEqual([item["classification"] for item in items], ["unverified", "assumption"])
        self.assertEqual(items[0]["quote"], "Use a network service")

    def test_rejects_bad_sources_quotes_ids_and_verification_claims(self):
        for item in (
            {**ITEM, "quote": "A quote not in the proposal."},
            {**ITEM, "source": "codex_proposal"},
            {**ITEM, "requirement_ids": ["R999"]},
            {**ITEM, "summary": "\ud800"},
            {**ITEM, "classification": "verified"},
        ):
            with self.subTest(item=item), self.assertRaises(ProviderError):
                parse_review(review(item), self.inputs)

    def test_duplicate_json_keys_cannot_erase_a_critical_finding(self):
        raw = json.dumps(ITEM)
        for duplicated in (
            '{"findings":[' + raw + '],"findings":[]}',
            '{"findings":[' + raw[:-1] + ',"severity":"minor"}]}',
        ):
            with self.subTest(duplicated=duplicated), self.assertRaisesRegex(ProviderError, "duplicate JSON key"):
                parse_review(duplicated, self.inputs)

    def test_review_is_persisted_and_used_in_synthesis(self):
        assumption = {**ITEM, "category": "assumption", "summary": "CSV dialect is unknown."}
        provider = FixtureModel(PROPOSAL, review(ITEM, assumption), "offline final")
        with TemporaryDirectory(dir=Path.cwd()) as temp:
            path = Path(temp) / "workspace.sqlite3"
            with open_store(path) as store:
                session = store.prepare(TASK, "fixture", self.requirements)
                with store.session(TASK, "fixture", None, hybrid=False, prepared_id=session, revision=1) as (_, save):
                    result = run_council(TASK, provider, checkpoint=save, requirements=self.requirements)
                saved = store.get(session)
        self.assertIsNotNone(provider.calls[1][1])
        instructions = provider.calls[1][0]["instructions"]
        self.assertIn("one contiguous phrase", instructions)
        self.assertIn("omit the finding", instructions)
        self.assertEqual([item["id"] for item in result["findings"]], ["F001", "F002"])
        self.assertEqual([item["id"] for item in result["unresolved_assumptions"]], ["F002"])
        self.assertEqual(saved["findings"], result["findings"])
        self.assertEqual(saved["unresolved_assumptions"], result["unresolved_assumptions"])
        carried = provider.calls[2][0]["input"]["ollama_review"]
        self.assertEqual(carried[0]["recommendation"], "Validate CSV locally.")
        self.assertEqual(carried[0]["requirement_ids"], ["R001"])

    def test_invalid_review_does_not_checkpoint_or_call_synthesis(self):
        provider = FixtureModel(PROPOSAL, review({**ITEM, "quote": "Invented"}), "unexpected final")
        saved = []
        with self.assertRaisesRegex(ProviderError, "cross_examination"):
            run_council(TASK, provider, checkpoint=saved.append, requirements=self.requirements)
        self.assertEqual(len(provider.calls), 2)
        self.assertEqual([step["stage"] for step in saved], ["ollama_proposal"])

    def test_resume_reuses_legacy_plain_text_review(self):
        checkpoints = [
            {"stage": "ollama_proposal", "provider": "ollama", "text": PROPOSAL},
            {"stage": "cross_examination", "provider": "ollama", "text": "old review"},
        ]
        provider = FixtureModel("final")
        result = run_council(TASK, provider, completed_steps=checkpoints)
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(provider.calls[0][0]["input"]["ollama_review"], "old review")
        self.assertNotIn("findings", result)

    def test_resume_refuses_modified_structured_metadata_before_synthesis(self):
        checkpoints = [
            {"stage": "ollama_proposal", "provider": "ollama", "text": PROPOSAL},
            {"stage": "cross_examination", "provider": "ollama", "text": review(ITEM), "findings": []},
        ]
        provider = FixtureModel("unexpected")
        with self.assertRaisesRegex(ProviderError, "stored review"):
            run_council(TASK, provider, completed_steps=checkpoints, requirements=self.requirements)
        self.assertEqual(provider.calls, [])

    def test_saved_findings_are_read_using_the_pinned_revision_and_validated_again(self):
        with TemporaryDirectory(dir=Path.cwd()) as temp, open_store(Path(temp) / "workspace.sqlite3") as store:
            session = store.prepare(TASK, "fixture", self.requirements)
            provider = FixtureModel(PROPOSAL, review(ITEM), "final")
            with store.session(TASK, "fixture", None, hybrid=False, prepared_id=session, revision=1) as (_, save):
                result = run_council(TASK, provider, checkpoint=save, requirements=self.requirements)
            store.revise_requirements(session, 1, addition="Preserve the output file.")
            self.assertEqual(store.get(session)["findings"], result["findings"])
            checkpoint = result["steps"][1]
            for corrupted in ([{**result["findings"][0], "classification": "verified"}], [{}]):
                with store.connection:
                    store.connection.execute(
                        "UPDATE steps SET data=? WHERE session_id=? AND stage='cross_examination'",
                        (json.dumps({**checkpoint, "findings": corrupted}), session),
                    )
                with self.assertRaisesRegex(ProviderError, "stored review"):
                    store.get(session)
            newer = {**ITEM, "requirement_ids": ["R002"]}
            latest = [*self.requirements, {"id": "R002"}]
            forged = {
                **checkpoint, "text": review(newer),
                "findings": parse_review(review(newer), {**self.inputs, "requirements": latest}),
            }
            with store.connection:
                store.connection.execute(
                    "UPDATE steps SET data=? WHERE session_id=? AND stage='cross_examination'",
                    (json.dumps(forged), session),
                )
            with self.assertRaisesRegex(ProviderError, "unknown requirement"):
                store.get(session)
