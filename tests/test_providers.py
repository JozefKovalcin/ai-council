import json
from io import BytesIO
import socket
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_council.providers import Codex, Ollama, ProviderError, _codex_result
from ai_council.sessions import SessionCancelled


LOCAL_MODEL = {"name": "demo:8b", "size": 1_000_000}
CODEX_PATH = Path("codex.exe").resolve()


def jsonl(*events):
    return b"\n".join(json.dumps(event).encode() for event in events)


class OllamaTests(unittest.TestCase):
    def test_models_filter_cloud_names_and_renamed_cloud_models(self):
        models = [
            LOCAL_MODEL,
            {"name": "demo:cloud"},
            {"name": "alias:latest", "remote_model": "cloud-model"},
            {"name": "another:latest", "remote_host": "https://provider.invalid"},
        ]
        with patch.object(Ollama, "_request", return_value={"models": models}):
            self.assertEqual(Ollama().models(), [LOCAL_MODEL])

    def test_refuses_to_submit_prompt_for_cloud_model_alias(self):
        models = [{"name": "demo:8b", "remote_model": "cloud-model"}]
        with patch.object(Ollama, "_request", return_value={"models": models}) as request:
            with self.assertRaisesRegex(ProviderError, "installed local model"):
                Ollama("demo:8b").generate("sample prompt")
        request.assert_called_once_with("GET", "/api/tags")

    def test_uses_explicit_local_routing_and_reports_measured_usage(self):
        response = {
            "done": True,
            "response": "A proposal",
            "eval_count": 12,
            "eval_duration": 101,
            "prompt_eval_count": True,
            "total_duration": -1,
        }
        with patch.object(Ollama, "_request", side_effect=[{"models": [LOCAL_MODEL]}, response]) as request:
            result = Ollama("demo:8b").generate("sample prompt")
        method, path, body = request.call_args.args
        self.assertEqual((method, path), ("POST", "/api/generate"))
        self.assertEqual(body["model"], "demo:8b:local")
        self.assertEqual(body["prompt"], "sample prompt")
        self.assertIs(body["truncate"], False)
        self.assertIs(body["shift"], False)
        self.assertEqual(result.model, "demo:8b")
        self.assertEqual(result.text, "A proposal")
        self.assertEqual(result.usage, {"eval_count": 12, "eval_duration": 101})

    def test_selects_lowest_supported_reasoning_control(self):
        tagged = {**LOCAL_MODEL, "capabilities": ["completion", "thinking"]}
        for values, expected in ((["low", "medium", "high"], "low"), ([True, False], False)):
            with self.subTest(values=values), patch.object(Ollama, "_request", side_effect=[
                {"models": [tagged]}, {"thinking": {"values": values}}, {"done": True, "response": "ok"},
            ]) as request:
                Ollama("demo:8b").generate("sample prompt")
                self.assertEqual(request.call_args_list[1].args[2], {"model": "demo:8b:local"})
                self.assertEqual(request.call_args.args[2]["think"], expected)

    def test_streams_only_response_text_and_keeps_provider_metrics(self):
        seen = []
        with patch("ai_council.providers.http.client.HTTPConnection") as connect:
            response = connect.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.readline.side_effect = BytesIO(jsonl(
                {"thinking": "private reasoning"},
                {"response": "one "},
                {"response": "two", "done": True, "eval_count": 5},
            )).readline
            result = Ollama()._request("POST", "/api/generate", {"stream": True}, on_text=seen.append)
        self.assertEqual(seen, ["one ", "two"])
        self.assertEqual(result["response"], "one two")
        self.assertEqual(result["eval_count"], 5)
        self.assertLessEqual(result["first_token_ms"], result["first_response_token_ms"])

    def test_cancellation_after_model_lookup_prevents_a_generation_request(self):
        cancelled = False

        def check_cancelled():
            if cancelled:
                raise SessionCancelled()

        def inventory(_limit):
            nonlocal cancelled
            cancelled = True
            return json.dumps({"models": [LOCAL_MODEL]}).encode()

        with patch("ai_council.providers.http.client.HTTPConnection") as connect:
            response = connect.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.read.side_effect = inventory
            with self.assertRaises(SessionCancelled):
                Ollama("demo:8b", check_cancelled=check_cancelled).generate("sample prompt")
            requests = [call.args[:2] for call in connect.return_value.request.call_args_list]
        self.assertEqual(requests, [("GET", "/api/tags")])

    def test_cancellation_on_thinking_packet_closes_stream_without_forwarding_content(self):
        cancelled = False
        visible = []

        def check_cancelled():
            if cancelled:
                raise SessionCancelled()

        def reasoning_packet(_limit):
            nonlocal cancelled
            cancelled = True
            return b'{"thinking":"private reasoning"}\n'

        with patch("ai_council.providers.http.client.HTTPConnection") as connect:
            response = connect.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.readline.side_effect = reasoning_packet
            with self.assertRaises(SessionCancelled):
                Ollama(check_cancelled=check_cancelled)._request(
                    "POST", "/api/generate", {"stream": True}, on_text=visible.append,
                )
            connect.return_value.close.assert_called_once_with()
        self.assertEqual(visible, [])

    def test_deadline_interrupts_read_even_when_socket_does_not_time_out(self):
        with (
            patch("ai_council.providers.http.client.HTTPConnection") as connect,
            patch("ai_council.providers.Timer") as timer,
        ):
            timer.return_value.start.side_effect = lambda: timer.call_args.args[1]()
            response = connect.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b'{"models":[]}'
            with self.assertRaisesRegex(ProviderError, "timed out after 3s"):
                Ollama(timeout=3).models()
            connect.return_value.sock.shutdown.assert_called_once_with(socket.SHUT_RDWR)
            connect.return_value.close.assert_called_once_with()

    def test_rejects_incomplete_truncated_or_empty_generation(self):
        for response, error in (
            ({"response": "partial", "done": False}, "did not complete"),
            ({"response": "truncated", "done": True, "done_reason": "length"}, "did not complete"),
            ({"response": "", "done": True}, "returned no text"),
        ):
            with self.subTest(response=response):
                with patch.object(Ollama, "_request", side_effect=[{"models": [LOCAL_MODEL]}, response]):
                    with self.assertRaisesRegex(ProviderError, error):
                        Ollama("demo:8b").generate("sample prompt")

    def test_reports_socket_timeout_and_closes_connection(self):
        with patch("ai_council.providers.http.client.HTTPConnection") as connect:
            connection = connect.return_value
            connection.getresponse.side_effect = TimeoutError("private diagnostic detail")
            with self.assertRaisesRegex(ProviderError, r"Ollama /api/tags timed out after 3s") as error:
                Ollama(timeout=3).models()
        connect.assert_called_once_with("127.0.0.1", 11434, timeout=3)
        connection.close.assert_called_once_with()
        self.assertNotIn("private diagnostic", str(error.exception))

    def test_rejects_malformed_response_json(self):
        with patch("ai_council.providers.http.client.HTTPConnection") as connect:
            response = connect.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b"invalid json"
            with self.assertRaisesRegex(ProviderError, "Ollama returned invalid JSON"):
                Ollama().models()


class CodexTests(unittest.TestCase):
    completed_turn = jsonl(
        {"type": "item.completed", "item": {"type": "agent_message", "text": "Draft"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "Final answer"}},
        {"type": "turn.completed", "usage": {"output_tokens": 23, "input_tokens": 47}},
    )

    def setUp(self):
        scratch = self.enterContext(patch("ai_council.providers.TemporaryDirectory"))
        scratch.return_value.__enter__.return_value = "mock-scratch-directory"

    def test_collects_only_final_text_and_measured_usage(self):
        result = _codex_result(self.completed_turn, b"", 0, "demo-model")
        self.assertEqual(result.text, "Final answer")
        self.assertEqual(result.usage, {"output_tokens": 23, "input_tokens": 47})
        self.assertEqual(result.model, "demo-model")

    def test_rejects_unexpected_tool_activity(self):
        for kind in ("command_execution", "mcp_tool_call", "file_change", "web_search"):
            with self.subTest(kind=kind):
                tool = jsonl({"type": "item.started", "item": {"type": kind}})
                with self.assertRaisesRegex(ProviderError, "tool event"):
                    _codex_result(tool + b"\n" + self.completed_turn, b"", 0, None)

    def test_reports_limit_and_auth_failures_without_raw_diagnostics(self):
        for raw, error in ((b"usage limit", "usage or rate limit"), (b"401 Unauthorized", "authenticate")):
            with self.subTest(raw=raw):
                with self.assertRaisesRegex(ProviderError, error) as raised:
                    _codex_result(b"", raw + b" private diagnostic detail", 1, None)
                self.assertNotIn("private diagnostic", str(raised.exception))

    def test_does_not_accept_messages_from_an_unfinished_turn(self):
        events = jsonl({"type": "item.completed", "item": {"type": "agent_message", "text": "partial"}})
        with self.assertRaisesRegex(ProviderError, "exec failed"):
            _codex_result(events, b"", 0, None)

    def test_builds_read_only_command_and_sends_prompt_only_on_stdin(self):
        authentication = subprocess.CompletedProcess([], 0, b"", b"Logged in using ChatGPT\n")
        completed = subprocess.CompletedProcess([], 0, self.completed_turn, b"")
        credential_variables = {
            "OPENAI_API_KEY": "unused-api-key",
            "CODEX_API_KEY": "another-unused-key",
            "OPENAI_BASE_URL": "https://provider.invalid",
        }
        self.enterContext(patch.dict("os.environ", credential_variables))
        with patch("ai_council.providers.subprocess.run", side_effect=[authentication, completed]) as run:
            Codex(CODEX_PATH, "demo-model").generate("sample prompt")
        login_args = run.call_args_list[0].args[0]
        self.assertEqual(login_args[-2:], ["login", "status"])
        self.assertNotIn('forced_login_method="chatgpt"', login_args)
        args, kwargs = run.call_args.args[0], run.call_args.kwargs
        for flag, value in (("--ask-for-approval", "never"), ("--sandbox", "read-only"), ("--model", "demo-model")):
            with self.subTest(flag=flag):
                self.assertEqual(args[args.index(flag) + 1], value)
        self.assertIn('forced_login_method="chatgpt"', args)
        self.assertIn("--ignore-user-config", args)
        self.assertNotIn("sample prompt", args)
        self.assertEqual(args[-1], "-")
        self.assertEqual(kwargs["input"], b"sample prompt")
        self.assertFalse(kwargs.get("shell", False))
        self.assertEqual(kwargs["cwd"], "mock-scratch-directory")
        for call in run.call_args_list:
            self.assertTrue(credential_variables.keys().isdisjoint(call.kwargs["env"]))

    def test_rejects_api_key_login_before_exec(self):
        authentication = subprocess.CompletedProcess([], 0, b"Logged in using an API key\n", b"")
        with patch("ai_council.providers.subprocess.run", return_value=authentication) as run:
            with self.assertRaisesRegex(ProviderError, "ChatGPT"):
                Codex(CODEX_PATH).generate("sample prompt")
        run.assert_called_once()

    def test_cancellation_during_login_check_prevents_exec(self):
        cancelled = False

        def check_cancelled():
            if cancelled:
                raise SessionCancelled()

        def login(*_args, **_kwargs):
            nonlocal cancelled
            cancelled = True
            return subprocess.CompletedProcess([], 0, b"Logged in using ChatGPT\n", b"")

        with patch("ai_council.providers.subprocess.run", side_effect=login) as run:
            with self.assertRaises(SessionCancelled):
                Codex(CODEX_PATH, check_cancelled=check_cancelled).generate("approved prompt")
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0][-2:], ["login", "status"])
            self.assertNotIn("input", run.call_args.kwargs)

    def test_reports_exec_deadline_without_raw_diagnostics(self):
        authentication = subprocess.CompletedProcess([], 0, b"", b"Logged in using ChatGPT\n")
        expired = subprocess.TimeoutExpired(["codex"], 3, stderr=b"private diagnostic detail")
        with patch("ai_council.providers.subprocess.run", side_effect=[authentication, expired]):
            with self.assertRaisesRegex(ProviderError, r"exceeded its 3s deadline") as raised:
                Codex(CODEX_PATH, timeout=3).generate("sample prompt")
        self.assertNotIn("private diagnostic", str(raised.exception))
