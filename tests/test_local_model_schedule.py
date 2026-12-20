import unittest
from unittest.mock import Mock, call

from ai_council.local_model_schedule import local_model_session
from ai_council.providers import Generation, ProviderError
from ai_council.workload import WorkloadBusy


MODEL = "gemma4:12b"


def resident(*, name=f"{MODEL}:local", expires="2026-12-16T13:05:00Z", context=8192, digest="a" * 64):
    return [{"name": name, "model": name, "digest": digest, "context_length": context, "expires_at": expires}]


class LocalModelScheduleTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock(model=MODEL, max_prompt_bytes=5492)
        self.client.generate.return_value = Generation("answer", MODEL, {})
        self.controller = Mock(model=MODEL)

    def session(self, *snapshots):
        self.controller.running_models.side_effect = snapshots
        return local_model_session(self.client, controller=self.controller)

    def test_reuses_model_between_calls_and_unloads_after_clean_owned_exit(self):
        first = resident()
        second = resident(expires="2026-12-16T13:06:00Z")
        with self.session([], [], first, first, second, second, []) as scheduled:
            self.assertEqual(scheduled.max_prompt_bytes, 5492)
            self.assertEqual(scheduled.generate("one", format_schema={}).text, "answer")
            self.assertEqual(scheduled.generate("two").text, "answer")
        self.controller.unload.assert_called_once_with()
        self.assertEqual(self.client.generate.call_args_list, [call("one", format_schema={}), call("two")])
        self.assertEqual(self.controller.mock_calls[-3:], [call.running_models(), call.unload(), call.running_models()])

    def test_leaves_the_same_preloaded_model_available_after_reuse(self):
        with self.session(resident(), resident()) as scheduled:
            scheduled.generate("prompt")
        self.controller.unload.assert_not_called()

    def test_refuses_a_competing_model_before_session_or_before_dispatch(self):
        foreign = resident(name="other:7b")
        for snapshots in ([foreign], [[], foreign], [resident() + foreign]):
            with self.subTest(snapshots=snapshots):
                with self.assertRaises(WorkloadBusy) as error:
                    with self.session(*snapshots) as scheduled:
                        scheduled.generate("prompt")
                self.assertEqual(error.exception.outcome, "not_dispatched")
        self.client.generate.assert_not_called()
        self.controller.unload.assert_not_called()

    def test_residency_read_failure_is_a_confirmed_non_dispatch(self):
        error = ProviderError("list failed", retryable=True, outcome="ambiguous")
        with self.session([], error) as scheduled:
            with self.assertRaises(ProviderError) as caught:
                scheduled.generate("prompt")
        self.assertEqual(caught.exception.outcome, "not_dispatched")
        self.assertTrue(caught.exception.retryable)
        self.client.generate.assert_not_called()
        self.controller.unload.assert_not_called()

    def test_preserves_model_if_an_ambiguous_generation_was_swallowed(self):
        self.client.generate.side_effect = ProviderError("timeout", outcome="ambiguous")
        with self.session([], []) as scheduled:
            with self.assertRaises(ProviderError):
                scheduled.generate("prompt")
        self.controller.unload.assert_not_called()

    def test_does_not_unload_on_exceptional_session_exit(self):
        with self.assertRaisesRegex(RuntimeError, "session failed"):
            with self.session([], [], resident()) as scheduled:
                scheduled.generate("prompt")
                raise RuntimeError("session failed")
        self.controller.unload.assert_not_called()

    def test_does_not_unload_a_stale_or_unverifiable_load(self):
        changed_models = (
            resident(expires="2026-12-16T13:06:00Z"),
            resident(context=4096),
            resident(digest="b" * 64),
            resident(expires=""),
            [],
        )
        for current in changed_models:
            with self.subTest(current=current):
                with self.session([], [], resident(), current) as scheduled:
                    scheduled.generate("prompt")
                self.controller.unload.assert_not_called()

    def test_skips_cleanup_without_an_observed_load(self):
        with self.session([]):
            pass
        self.controller.unload.assert_not_called()

    def test_reports_unconfirmed_cleanup_without_losing_completed_generation(self):
        loaded = resident()
        with self.assertLogs("ai_council.local_model_schedule", "WARNING") as logs:
            with self.session([], [], loaded, loaded, loaded) as scheduled:
                self.assertEqual(scheduled.generate("prompt").text, "answer")
        self.controller.unload.assert_called_once_with()
        self.assertIn("still lists the session model", logs.output[0])

    def test_rejects_a_controller_bound_to_another_model(self):
        self.controller.model = "other:7b"
        with self.assertRaises(ValueError):
            with local_model_session(self.client, controller=self.controller):
                self.fail("An unrelated Ollama controller was accepted.")
        self.controller.running_models.assert_not_called()
