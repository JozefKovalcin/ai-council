from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ai_council import __main__ as cli
from ai_council.local_model_schedule import local_model_session
from ai_council.local_runs import LocalRuns
from ai_council.providers import Generation, Ollama, ProviderError
from ai_council.sessions import LocalBudgetExhausted, open_history, open_store
from ai_council.workflow import run_council
from ai_council.workload import WorkloadBusy, workspace_workload


TASK = "Review a local fixture."
FINAL = "Preserve the local source file."
ASSESSMENT = json.dumps({"assessments": [
    {"target_id": "task", "status": "covered", "reason": "The task is addressed.", "quote": FINAL},
]})


class FixtureModel:
    def __init__(self, *outputs):
        self.outputs = iter(outputs)

    def models(self):
        return [{"name": "fixture"}]

    def generate(self, prompt, *, format_schema=None, on_text=None):
        output = next(self.outputs)
        if isinstance(output, Exception):
            raise output
        return Generation(output, "fixture", {"output_tokens": 9})


class LocalAttemptTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd()))) / "council.sqlite3"

    def test_browser_worker_persists_success_and_system_skips_consume_no_calls(self):
        runs = LocalRuns(self.path, lambda *args, **kwargs: FixtureModel("draft", '{"findings":[]}', FINAL, ASSESSMENT))
        with patch("ai_council.local_runs.local_workload", workspace_workload):
            try:
                session_id = runs.start(TASK, "fixture", 8192).result(timeout=5)
                with runs.slot:
                    pass
            finally:
                runs.shutdown()
        with open_history(self.path) as history:
            saved = history.get(session_id)
        self.assertEqual(saved["status"], "complete")
        local = saved["local_usage"]
        self.assertEqual((local["limit"], local["charged"], local["remaining"]), (7, 4, 3))
        attempts = local["attempts"]
        generated = [step for step in saved["steps"] if step["provider"] == "ollama"]
        self.assertEqual([attempt["id"] for attempt in attempts], [step["local_attempt_id"] for step in generated])
        self.assertEqual([attempt["outcome"] for attempt in attempts], ["succeeded"] * 4)
        self.assertEqual([step["stage"] for step in saved["steps"] if step["provider"] == "system"], ["rebuttal", "revision"])

    def test_cli_charges_reservation_before_call_and_reports_it(self):
        path = self.path

        class ObservedFixture(FixtureModel):
            def generate(self, prompt, *, format_schema=None, on_text=None):
                with open_history(path) as observer:
                    session = observer.get(observer.recent()[0]["id"])
                    attempts = session["local_usage"]["attempts"]
                    if not attempts or attempts[-1]["outcome"] != "reserved":
                        raise AssertionError("Generation entered without a committed reservation.")
                return super().generate(prompt, format_schema=format_schema, on_text=on_text)

        stdout = StringIO()
        fixture = ObservedFixture("draft", '{"findings":[]}', FINAL, ASSESSMENT)
        with (
            patch.object(cli, "open_store", side_effect=lambda: open_store(path)),
            patch.object(cli, "local_workload", side_effect=lambda: workspace_workload(path.with_suffix(".lock"))),
            patch.object(cli, "Ollama", return_value=fixture),
            redirect_stdout(stdout), redirect_stderr(StringIO()),
        ):
            self.assertEqual(cli.main(["run", TASK, "--model", "fixture", "--json"]), 0)
        self.assertEqual(json.loads(stdout.getvalue())["local_usage"]["charged"], 4)

    def test_browser_schedules_genuine_provider_under_workspace_lease(self):
        outputs = iter(("draft", '{"findings":[]}', FINAL, ASSESSMENT))
        events = []
        resident = []

        def running(controller):
            self.assertEqual(controller.timeout, 5)
            self.assertIsNone(controller.check_cancelled)
            return resident

        def generate(provider, prompt, **kwargs):
            events.append("generate")
            resident[:] = [{"name": "fixture", "digest": "d", "context_length": 8192, "expires_at": str(len(events))}]
            return Generation(next(outputs), "fixture", {})

        def unload(controller):
            with self.assertRaises(WorkloadBusy), workspace_workload(self.path.with_suffix(".lock")):
                self.fail("Residency cleanup ran after releasing the workspace lease.")
            events.append("unload")
            resident.clear()

        runs = LocalRuns(self.path, Ollama)
        with (
            patch("ai_council.local_runs.local_workload", workspace_workload),
            patch.object(Ollama, "models", return_value=[{"name": "fixture"}]),
            patch.object(Ollama, "running_models", running),
            patch.object(Ollama, "generate", generate),
            patch.object(Ollama, "unload", unload),
        ):
            try:
                session_id = runs.start(TASK, "fixture", 8192).result(timeout=5)
                with runs.slot:
                    pass
            finally:
                runs.shutdown()
        with open_history(self.path) as store:
            self.assertEqual(store.get(session_id)["status"], "complete")
        self.assertEqual(events, ["generate"] * 4 + ["unload"])

    def test_residency_is_not_probed_if_legacy_session_needs_no_local_generation(self):
        with patch.object(Ollama, "running_models") as running:
            with local_model_session(Ollama("fixture"), defer_residency=True):
                pass
        running.assert_not_called()

    def test_pre_dispatch_failure_releases_charge_and_retains_attempt_id(self):
        refusal = ProviderError("Fixture preflight failed.", outcome="not_dispatched")
        with open_store(self.path) as store:
            with self.assertRaises(ProviderError):
                with store.session(TASK, "fixture", None, hybrid=False, pin_local_budget=True) as (session, save):
                    run_council(TASK, FixtureModel(refusal), checkpoint=save, before_local=save.reserve_local)
            usage = store.get(session)["local_usage"]
            self.assertEqual((usage["charged"], usage["remaining"]), (0, 4))
            self.assertEqual(usage["attempts"][0]["outcome"], "not_dispatched")
            with store.resume(session) as (saved, save):
                run_council(TASK, FixtureModel("draft", '{"findings":[]}', FINAL), checkpoint=save,
                            before_local=save.reserve_local, completed_steps=saved["steps"])
            attempts = store.get(session)["local_usage"]["attempts"]
            self.assertEqual([row["ordinal"] for row in attempts], [1, 2, 1, 1])
            self.assertEqual(len({row["id"] for row in attempts}), len(attempts))

    def test_invalid_provider_output_is_charged_and_resume_checks_remaining_budget(self):
        with open_store(self.path) as store:
            with self.assertRaises(ProviderError):
                with store.session(TASK, "fixture", None, hybrid=False, pin_local_budget=True) as (session, save):
                    run_council(TASK, FixtureModel("draft", "not JSON"), checkpoint=save)
            with self.assertRaises(ProviderError), store.resume(session) as (saved, save):
                run_council(TASK, FixtureModel("still not JSON"), checkpoint=save, before_local=save.reserve_local,
                            completed_steps=saved["steps"])
            usage = store.get(session)["local_usage"]
            self.assertEqual([row["outcome"] for row in usage["attempts"]], ["succeeded", "failed", "failed"])
            self.assertEqual((usage["charged"], usage["remaining"]), (3, 1))
            with self.assertRaises(LocalBudgetExhausted), store.resume(session):
                self.fail("An insufficient budget was allowed to claim execution.")

    def test_hybrid_preserves_the_final_local_slot_before_codex_synthesis(self):
        proposal = "Use an external service."
        review = json.dumps({"findings": [{
            "category": "contradiction", "severity": "critical", "requirement_ids": [],
            "source": "ollama_proposal", "quote": "external service", "summary": "The proposal calls an external service.",
            "recommendation": "Review the fixture locally.",
        }]})
        rebuttal = json.dumps({"responses": [{
            "finding_id": "F001", "decision": "accept", "reason": "The requested review is local.",
            "source": "task", "quote": "local fixture",
        }]})
        failure = ProviderError("Fixture failed after dispatch.", outcome="failed")
        previews = []
        cloud = FixtureModel("Use the fixture as input.")
        with open_store(self.path) as store:
            with self.assertRaises(ProviderError):
                with store.session(TASK, "fixture", "cloud", hybrid=True, workflow_version=3,
                                   pin_local_budget=True) as (session, save):
                    run_council(TASK, FixtureModel(failure), cloud, previews.append, checkpoint=save,
                                before_cloud=save.reserve_cloud, workflow_version=3)
            with self.assertRaises(ProviderError), store.resume(session, allow_cloud=True) as (_, save):
                run_council(TASK, FixtureModel(failure), cloud, previews.append, checkpoint=save,
                            before_cloud=save.reserve_cloud, workflow_version=3)
            with self.assertRaises(LocalBudgetExhausted), store.resume(session, allow_cloud=True) as (_, save):
                run_council(TASK, FixtureModel(proposal, review, rebuttal), cloud, previews.append, checkpoint=save,
                            before_cloud=save.reserve_cloud, workflow_version=3)
            saved = store.get(session)
            self.assertEqual(len(previews), 1)
            self.assertEqual(saved["cloud_usage"]["attempted_stages"], ["codex_proposal"])
            self.assertEqual(saved["local_usage"]["remaining"], 1)
            self.assertEqual(saved["local_usage"]["attempts"][-1]["stage"], "rebuttal")
            with self.assertRaises(LocalBudgetExhausted), store.resume(session, allow_cloud=True):
                self.fail("An accepted revision and final verification require two local calls.")

    def test_recovery_keeps_ambiguous_charge_and_fences_old_owner(self):
        with open_store(self.path) as original, open_store(self.path) as recovered:
            with original.session(TASK, "fixture", None, hybrid=False, pin_local_budget=True) as (session, old):
                orphan = old.reserve_local("ollama_proposal")
                recovered.mark_interrupted()
                usage = recovered.get(session)["local_usage"]
                self.assertEqual(usage["charged"], 1)
                self.assertEqual(usage["attempts"][0]["outcome"], "ambiguous")
                with recovered.resume(session) as (_, current):
                    with self.assertRaisesRegex(ValueError, "active session"):
                        old.reserve_local("ollama_proposal")
                    current_id = current.reserve_local("ollama_proposal")
                    self.assertNotEqual(current_id, orphan)
                    with self.assertRaisesRegex(ValueError, "matching recorded local attempt"):
                        current({"stage": "ollama_proposal", "provider": "ollama", "text": "stale", "local_attempt_id": orphan})
                    current({"stage": "ollama_proposal", "provider": "ollama", "text": "current", "local_attempt_id": current_id})
                self.assertEqual(recovered.get(session)["local_usage"]["charged"], 2)

    def test_historical_totals_stay_unknown_when_new_attempts_are_recorded(self):
        with open_store(self.path) as store:
            with store.session(TASK, "fixture", None, hybrid=False) as (session, save):
                save({"stage": "ollama_proposal", "provider": "ollama", "text": "historical draft"})
            store.mark_interrupted()
            with store.resume(session) as (saved, save):
                run_council(TASK, FixtureModel('{"findings":[]}', FINAL), checkpoint=save,
                            before_local=save.reserve_local, completed_steps=saved["steps"])
            usage = store.get(session)["local_usage"]
            self.assertEqual((usage["limit"], usage["charged"], usage["remaining"]), (None, None, None))
            self.assertEqual([row["stage"] for row in usage["attempts"]], ["cross_examination", "synthesis"])
