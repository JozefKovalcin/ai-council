import json
from io import BytesIO
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_council.providers import (
    CODEX_DEFAULT_MODEL, MAX_PROVIDER_RESPONSE_BYTES, Codex, Ollama, ProviderError, _codex_result, _execute_codex,
)
from ai_council.sessions import SessionCancelled


LOCAL_MODEL = {"name": "demo:8b", "size": 1_000_000}
CODEX_PATH = Path("codex.exe").resolve()


def jsonl(*events):
    return b"\n".join(json.dumps(event).encode() for event in events)


class OllamaTests(unittest.TestCase):
    def test_expired_deadline_after_model_preflight_prevents_generation_dispatch(self):
        ollama = Ollama("demo:8b")
        ollama.request_deadline = 10
        with (
            patch.object(ollama, "_installed_model", return_value=LOCAL_MODEL) as preflight,
            patch("ai_council.providers.monotonic", return_value=11),
            patch("ai_council.providers.http.client.HTTPConnection") as connect,
        ):
            with self.assertRaises(ProviderError) as raised:
                ollama.generate("sample prompt")
        preflight.assert_called_once_with()
        connect.assert_not_called()
        self.assertEqual(raised.exception.outcome, "not_dispatched")

    def test_health_and_capabilities_use_loopback_metadata_without_generation(self):
        model = {"model_info": {"general.architecture": "demo", "demo.context_length": 16384}}
        with patch.object(Ollama, "_request", side_effect=[{"version": "0.40.21"}, {"models": [LOCAL_MODEL]}, model]) as request:
            ollama = Ollama("demo:8b")
            health = ollama.health()
            capabilities = ollama.capabilities()
        self.assertEqual(health.version, "0.40.21")
        self.assertIsNone(health.authenticated)
        self.assertTrue(capabilities.streaming_text)
        self.assertTrue(capabilities.structured_output)
        self.assertEqual(capabilities.context_limit, 16384)
        self.assertEqual(
            [call.args for call in request.call_args_list],
            [("GET", "/api/version"), ("GET", "/api/tags"), ("POST", "/api/show", {"model": "demo:8b:local"})],
        )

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
        self.assertEqual(result.metrics, {"output_tokens": 12, "generation_duration_ns": 101})

    def test_settings_keep_context_and_routing_guards(self):
        with patch.object(Ollama, "_request", side_effect=[
            {"models": [LOCAL_MODEL]}, {"done": True, "response": "ok", "model": "demo:8b:local"},
        ]) as request:
            ollama = Ollama("demo:8b")
            self.assertEqual(ollama.max_prompt_bytes, 8192 - 2700)
            ollama.generate("request", options={"temperature": 0.1, "seed": 12}, keep_alive="5m")
            body = request.call_args.args[2]
        self.assertEqual(body["options"], {"num_ctx": 8192, "num_predict": 2048, "temperature": 0.1, "seed": 12})
        self.assertEqual(body["keep_alive"], "5m")
        self.assertIs(body["truncate"], False)
        for kwargs in ({"options": {"num_ctx": 1}}, {"options": {"seed": True}}, {"keep_alive": -1}):
            with self.subTest(kwargs=kwargs), patch.object(Ollama, "_request") as request:
                with self.assertRaises(ProviderError) as raised:
                    ollama.generate("request", **kwargs)
                self.assertEqual(raised.exception.code, "invalid_input")
                self.assertEqual(raised.exception.outcome, "not_dispatched")
                request.assert_not_called()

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
        self.assertEqual(error.exception.code, "provider_timeout")
        self.assertEqual(error.exception.outcome, "not_dispatched")

    def test_reported_unavailable_daemon_is_typed_and_redacted(self):
        with patch("ai_council.providers.http.client.HTTPConnection") as connect:
            connect.return_value.request.side_effect = ConnectionRefusedError("private diagnostic")
            with self.assertRaises(ProviderError) as raised:
                Ollama().health()
        self.assertEqual(raised.exception.code, "provider_unavailable")
        self.assertTrue(raised.exception.retryable)
        self.assertEqual(raised.exception.outcome, "not_dispatched")
        self.assertNotIn("private diagnostic", str(raised.exception))

    def test_rejects_malformed_response_json(self):
        with patch("ai_council.providers.http.client.HTTPConnection") as connect:
            response = connect.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b"invalid json"
            with self.assertRaisesRegex(ProviderError, "Ollama returned invalid JSON"):
                Ollama().models()


class CodexTests(unittest.TestCase):
    version = subprocess.CompletedProcess([], 0, b"codex-cli 0.172.0\n", b"")
    authentication = subprocess.CompletedProcess([], 0, b"", b"Logged in using ChatGPT\n")
    completed_turn = jsonl(
        {"type": "item.completed", "item": {"type": "agent_message", "text": "Draft"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "Final answer"}},
        {"type": "turn.completed", "usage": {"output_tokens": 23, "input_tokens": 47}},
    )

    def setUp(self):
        self.enterContext(patch(
            "ai_council.providers.TemporaryDirectory",
            side_effect=lambda **kwargs: TemporaryDirectory(dir=Path.cwd(), **kwargs),
        ))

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

    def test_rejects_unknown_top_level_event_or_duplicate_json_key(self):
        for line, code in (
            (b'{"type":"unexpected"}', "unsupported_capability"),
            (b'{"type":"unexpected","type":"thread.started"}', "invalid_output"),
        ):
            with self.subTest(line=line), self.assertRaises(ProviderError) as raised:
                _codex_result(line + b"\n" + self.completed_turn, b"", 0, None)
            self.assertEqual(raised.exception.code, code)

    def test_reports_limit_and_auth_failures_without_raw_diagnostics(self):
        for raw, error, code in (
            ("usage limit", "usage or rate limit", "provider_quota"),
            ("401 Unauthorized", "authenticate", "provider_authentication"),
        ):
            event = jsonl({"type": "turn.failed", "error": {"message": raw + " private diagnostic detail"}})
            with self.subTest(raw=raw):
                with self.assertRaisesRegex(ProviderError, error) as raised:
                    _codex_result(event, b"", 1, None)
                self.assertNotIn("private diagnostic", str(raised.exception))
                self.assertEqual(raised.exception.code, code)
                self.assertEqual(raised.exception.outcome, "failed")

    def test_does_not_accept_messages_from_an_unfinished_turn(self):
        events = jsonl({"type": "item.completed", "item": {"type": "agent_message", "text": "partial"}})
        with self.assertRaisesRegex(ProviderError, "exec failed"):
            _codex_result(events, b"", 0, None)

    def test_builds_read_only_command_and_sends_prompt_only_on_stdin(self):
        completed = subprocess.CompletedProcess([], 0, self.completed_turn, b"")
        credential_variables = {
            "OPENAI_API_KEY": "unused-api-key",
            "CODEX_API_KEY": "another-unused-key",
            "OPENAI_BASE_URL": "https://provider.invalid",
        }
        self.enterContext(patch.dict("os.environ", credential_variables))
        with (
            patch("ai_council.providers.subprocess.run", side_effect=[self.version, self.authentication]) as run,
            patch("ai_council.providers._execute_codex", return_value=completed) as execute,
        ):
            result = Codex(CODEX_PATH).generate("sample prompt")
        self.assertEqual(result.model, CODEX_DEFAULT_MODEL)
        self.assertEqual(run.call_args_list[0].args[0][-1], "--version")
        login_args = run.call_args_list[1].args[0]
        self.assertEqual(login_args[-2:], ["login", "status"])
        self.assertNotIn('forced_login_method="chatgpt"', login_args)
        (args, prompt), kwargs = execute.call_args.args, execute.call_args.kwargs
        for flag, value in (
            ("--ask-for-approval", "never"), ("--sandbox", "read-only"), ("--model", CODEX_DEFAULT_MODEL),
        ):
            with self.subTest(flag=flag):
                self.assertEqual(args[args.index(flag) + 1], value)
        self.assertIn('forced_login_method="chatgpt"', args)
        self.assertIn("--ignore-user-config", args)
        self.assertIn("--strict-config", args)
        self.assertNotIn("sample prompt", args)
        self.assertEqual(args[-1], "-")
        self.assertEqual(prompt, b"sample prompt")
        self.assertFalse(kwargs.get("shell", False))
        self.assertTrue(Path(kwargs["cwd"]).name.startswith("ai-council-"))
        for call in [*run.call_args_list, execute.call_args]:
            self.assertTrue(credential_variables.keys().isdisjoint(call.kwargs["env"]))

    def test_rejects_unreviewed_version_before_login_or_generation(self):
        for raw in (b"codex-cli 0.172.0-alpha.1", b"codex-cli 0.173.0", b"codex-cli 0.177.4-alpha.1", b"codex-cli 0.178.0", b"invalid"):
            version = subprocess.CompletedProcess([], 0, raw, b"private diagnostic")
            with (
                self.subTest(raw=raw),
                patch("ai_council.providers.subprocess.run", return_value=version) as run,
                patch("ai_council.providers._execute_codex") as execute,
                self.assertRaises(ProviderError) as raised,
            ):
                Codex(CODEX_PATH).generate("sample prompt")
            self.assertEqual(raised.exception.code, "unsupported_capability")
            self.assertEqual(raised.exception.outcome, "not_dispatched")
            self.assertNotIn("private diagnostic", str(raised.exception))
            self.assertEqual(run.call_args.args[0][-1], "--version")
            run.assert_called_once()
            execute.assert_not_called()

    def test_supports_reviewed_0_177_4_policy_flags_and_features(self):
        version = subprocess.CompletedProcess([], 0, b"codex-cli 0.177.4\n", b"")
        completed = subprocess.CompletedProcess([], 0, self.completed_turn, b"")
        with (
            patch("ai_council.providers.subprocess.run", side_effect=[version, self.authentication]),
            patch("ai_council.providers._execute_codex", return_value=completed) as execute,
        ):
            result = Codex(CODEX_PATH).generate("sample prompt")
        self.assertEqual(result.text, "Final answer")
        args = execute.call_args.args[0]
        self.assertIn("--ignore-rules", args)
        self.assertNotIn("skill_search", args)
        for feature in (
            "goals", "sleep_tool", "browser_use_full_cdp_access",
            "in_app_local_automation", "skill_mcp_dependency_install", "tool_call_mcp_elicitation",
        ):
            index = args.index(feature)
            self.assertEqual(args[index - 1], "--disable")

    def test_rejects_unreviewed_models_without_running_preflight(self):
        with patch("ai_council.providers.subprocess.run") as run:
            for model in ("gpt-6.3-astra", "gpt-6.3", "default", ""):
                with self.subTest(model=model), self.assertRaises(ProviderError) as raised:
                    Codex(CODEX_PATH, model)
                self.assertEqual(raised.exception.code, "unsupported_capability")
            run.assert_not_called()

    def test_health_uses_only_prompt_free_version_and_login_checks(self):
        with (
            patch("ai_council.providers.subprocess.run", side_effect=[self.version, self.authentication]) as run,
            patch("ai_council.providers._execute_codex") as execute,
        ):
            codex = Codex(CODEX_PATH)
            health = codex.health()
        self.assertEqual(health.version, "0.172.0")
        self.assertTrue(health.authenticated)
        self.assertEqual(codex.models(), [{"name": CODEX_DEFAULT_MODEL}])
        self.assertFalse(codex.capabilities().streaming_text)
        self.assertTrue(codex.capabilities().structured_output)
        self.assertEqual(run.call_count, 2)
        execute.assert_not_called()

    def test_passes_a_structured_schema_file_and_only_emits_final_text(self):
        schema = {"type": "object", "additionalProperties": False}
        seen = []

        def finish(args, prompt, **_kwargs):
            self.assertEqual(prompt, b"sample prompt")
            path = Path(args[args.index("--output-schema") + 1])
            self.assertEqual(json.loads(path.read_bytes()), schema)
            return subprocess.CompletedProcess(args, 0, self.completed_turn, b"")

        with (
            patch("ai_council.providers.subprocess.run", side_effect=[self.version, self.authentication]),
            patch("ai_council.providers._execute_codex", side_effect=finish),
        ):
            Codex(CODEX_PATH).generate("sample prompt", format_schema=schema, on_text=seen.append)
        self.assertEqual(seen, ["Final answer"])

    def test_rejects_api_key_login_before_exec(self):
        authentication = subprocess.CompletedProcess([], 0, b"Logged in using an API key\n", b"")
        with (
            patch("ai_council.providers.subprocess.run", side_effect=[self.version, authentication]) as run,
            patch("ai_council.providers._execute_codex") as execute,
        ):
            with self.assertRaisesRegex(ProviderError, "ChatGPT") as raised:
                Codex(CODEX_PATH).generate("sample prompt")
        self.assertEqual(raised.exception.code, "provider_authentication")
        self.assertEqual(raised.exception.outcome, "not_dispatched")
        self.assertEqual(run.call_count, 2)
        execute.assert_not_called()

    def test_cancellation_during_login_check_prevents_exec(self):
        cancelled = False

        def check_cancelled():
            if cancelled:
                raise SessionCancelled()

        def login(*_args, **_kwargs):
            nonlocal cancelled
            cancelled = True
            return subprocess.CompletedProcess([], 0, b"Logged in using ChatGPT\n", b"")

        with (
            patch.object(Codex, "_policy_version", return_value="0.172.0"),
            patch("ai_council.providers.subprocess.run", side_effect=login) as run,
            patch("ai_council.providers._execute_codex") as execute,
        ):
            with self.assertRaises(SessionCancelled):
                Codex(CODEX_PATH, check_cancelled=check_cancelled).generate("approved prompt")
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0][-2:], ["login", "status"])
            self.assertNotIn("input", run.call_args.kwargs)
            execute.assert_not_called()

    def test_cloud_deadline_after_preflight_prevents_exec(self):
        codex = Codex(CODEX_PATH)
        codex.request_deadline = 10
        authentication = subprocess.CompletedProcess([], 0, b"Logged in using ChatGPT\n", b"")
        with (
            patch("ai_council.providers.monotonic", side_effect=[1, 2, 10]),
            patch("ai_council.providers.subprocess.run", side_effect=[self.version, authentication]) as preflight,
            patch("ai_council.providers.subprocess.Popen") as launch,
            self.assertRaises(ProviderError) as expired,
        ):
            codex.generate("approved prompt")
        self.assertEqual(preflight.call_count, 2)
        self.assertEqual(expired.exception.code, "provider_timeout")
        self.assertEqual(expired.exception.outcome, "not_dispatched")
        launch.assert_not_called()

    def test_exec_transport_uses_stdin_and_bounds_output_and_time(self):
        with TemporaryDirectory(dir=Path.cwd()) as directory:
            def execute(script, timeout=5):
                return _execute_codex([sys.executable, "-c", script], b"sample", cwd=directory, env=None, timeout=timeout)

            result = execute("import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())")
            self.assertEqual(result.stdout, b"sample")
            with self.assertRaises(ProviderError) as oversized:
                execute(f"import sys; sys.stderr.buffer.write(b'x' * {MAX_PROVIDER_RESPONSE_BYTES + 1})")
            self.assertEqual(oversized.exception.code, "invalid_output")
            with self.assertRaises(ProviderError) as expired:
                execute("import time; time.sleep(2)", timeout=0.1)
            self.assertEqual(expired.exception.code, "provider_timeout")
            self.assertEqual(expired.exception.outcome, "ambiguous")


class SubscriptionCLIProviderTests(unittest.TestCase):
    def test_claude_cli_builds_text_only_args_strips_api_keys_and_parses_result(self):
        from ai_council.providers import ClaudeCLI, _claude_result

        version = subprocess.CompletedProcess([], 0, b"2.1.4 (Claude Code)\n", b"")
        captured = {}

        def fake_exec(args, prompt, **kwargs):
            captured["args"] = args
            captured["prompt"] = prompt
            captured["env"] = kwargs["env"]
            stdout = json.dumps({
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": "Claude synthesis output.",
                "usage": {"input_tokens": 120, "output_tokens": 45},
            }).encode()
            return subprocess.CompletedProcess(args, 0, stdout, b"")

        adapter = ClaudeCLI(Path("claude.exe").resolve(), "sonnet", timeout=30)
        with (
            patch.dict("os.environ", {"ANTHROPIC_API_KEY": "sk-ant-secret", "CLAUDE_CONFIG_DIR": "C:/cfg"}, clear=False),
            patch("ai_council.providers.subprocess.run", return_value=version),
            patch("ai_council.providers._execute_cli", side_effect=fake_exec),
        ):
            gen = adapter.generate("Hello Claude")
        self.assertEqual(gen.text, "Claude synthesis output.")
        self.assertEqual(gen.model, "sonnet")
        self.assertEqual(gen.usage, {"input_tokens": 120, "output_tokens": 45})
        self.assertEqual(captured["prompt"], b"Hello Claude")
        self.assertNotIn("ANTHROPIC_API_KEY", captured["env"])
        self.assertIn("--bare", captured["args"])
        self.assertIn("--disallowedTools", captured["args"])
        self.assertIn("--no-session-persistence", captured["args"])

        with self.assertRaises(ProviderError) as tool_err:
            _claude_result(json.dumps({"result": "ok", "tool_uses": [{"name": "Bash"}]}).encode(), b"", 0, "sonnet")
        self.assertEqual(tool_err.exception.code, "unsupported_capability")

        with self.assertRaises(ProviderError) as quota_err:
            _claude_result(json.dumps({"is_error": True, "result": "Rate limit reached"}).encode(), b"", 1, "sonnet")
        self.assertEqual(quota_err.exception.code, "provider_quota")

    def test_gemini_cli_writes_no_tools_settings_and_rejects_tool_calls(self):
        from ai_council.providers import GeminiCLI, _gemini_result

        version = subprocess.CompletedProcess([], 0, b"0.4.2\n", b"")
        settings_seen = {}

        def fake_exec(args, prompt, **kwargs):
            settings_path = Path(kwargs["cwd"]) / ".gemini" / "settings.json"
            settings_seen["exists"] = settings_path.is_file()
            settings_seen["data"] = json.loads(settings_path.read_text(encoding="utf-8"))
            settings_seen["args"] = args
            settings_seen["env"] = kwargs["env"]
            stdout = json.dumps({
                "response": "Gemini draft.",
                "stats": {"tools": {"totalCalls": 0}, "tokens": {"input": 80, "output": 30}},
            }).encode()
            return subprocess.CompletedProcess(args, 0, stdout, b"")

        adapter = GeminiCLI(Path("gemini.exe").resolve(), "gemini-2.5-pro", timeout=30)
        with (
            patch.dict("os.environ", {
                "GEMINI_API_KEY": "gm-secret",
                "GOOGLE_API_KEY": "g-secret",
                "GOOGLE_CLOUD_PROJECT": "demo-gcp-project",
            }, clear=False),
            patch("ai_council.providers.subprocess.run", return_value=version),
            patch("ai_council.providers._execute_cli", side_effect=fake_exec),
        ):
            gen = adapter.generate("Hello Gemini")
        self.assertTrue(settings_seen["exists"])
        self.assertEqual(settings_seen["data"], {"tools": {"core": [], "exclude": ["*"]}, "mcpServers": {}})
        self.assertIn("-p", settings_seen["args"])
        self.assertIn("plan", settings_seen["args"])
        self.assertEqual(settings_seen["env"].get("GOOGLE_CLOUD_PROJECT"), "demo-gcp-project")
        self.assertNotIn("GEMINI_API_KEY", settings_seen["env"])
        self.assertNotIn("GOOGLE_API_KEY", settings_seen["env"])
        self.assertEqual(gen.text, "Gemini draft.")
        self.assertEqual(gen.usage, {"input": 80, "output": 30})

        with self.assertRaises(ProviderError) as sunset_err:
            _gemini_result(
                b"",
                b"This client is no longer supported for Gemini Code Assist for individuals. "
                b"See /docs/get-started/authentication/",
                1, "gemini-2.5-pro",
            )
        self.assertEqual(sunset_err.exception.code, "unsupported_capability")

        with self.assertRaises(ProviderError) as tool_err:
            _gemini_result(json.dumps({
                "response": "done", "stats": {"tools": {"totalCalls": 1}},
            }).encode(), b"", 0, "gemini-2.5-pro")
        self.assertEqual(tool_err.exception.code, "unsupported_capability")

    def test_kimi_cli_parses_stream_json_and_rejects_tool_events(self):
        from ai_council.providers import KimiCLI, _kimi_result

        version = subprocess.CompletedProcess([], 0, b"1.2.0\n", b"")
        stdout = b"\n".join([
            json.dumps({"type": "status", "message": "thinking"}).encode(),
            json.dumps({"type": "message", "role": "assistant", "content": "Kimi answer.",
                        "usage": {"input_tokens": 55, "output_tokens": 19}}).encode(),
        ])
        captured = {}

        def fake_exec(args, prompt, **kwargs):
            captured["args"] = args
            captured["env"] = kwargs["env"]
            return subprocess.CompletedProcess(args, 0, stdout, b"")

        adapter = KimiCLI(Path("kimi.exe").resolve(), "kimi-k2.5", timeout=30)
        with (
            patch.dict("os.environ", {"MOONSHOT_API_KEY": "ms-secret", "KIMI_API_KEY": "k-secret"}, clear=False),
            patch("ai_council.providers.subprocess.run", return_value=version),
            patch("ai_council.providers._execute_cli", side_effect=fake_exec),
        ):
            gen = adapter.generate("Hello Kimi")
        self.assertEqual(gen.text, "Kimi answer.")
        self.assertEqual(gen.usage, {"input_tokens": 55, "output_tokens": 19})
        self.assertNotIn("MOONSHOT_API_KEY", captured["env"])
        self.assertNotIn("KIMI_API_KEY", captured["env"])
        self.assertIn("--final-message-only", captured["args"])

        with self.assertRaises(ProviderError) as tool_err:
            _kimi_result(json.dumps({"type": "tool_call", "name": "shell"}).encode(), b"", 0, "kimi-k2.5")
        self.assertEqual(tool_err.exception.code, "unsupported_capability")

    def test_factory_rejects_unsupported_provider_and_model(self):
        from ai_council.providers import create_cloud_provider

        with self.assertRaises(ProviderError) as unknown:
            create_cloud_provider("unknown")
        self.assertEqual(unknown.exception.code, "unsupported_capability")
        with patch("ai_council.providers.find_claude", return_value=Path("claude.exe").resolve()):
            with self.assertRaises(ProviderError) as bad_model:
                create_cloud_provider("claude", model="not-a-model")
            self.assertEqual(bad_model.exception.code, "unsupported_capability")
            with self.assertRaises(ProviderError) as bad_effort:
                create_cloud_provider("claude", model="sonnet", reasoning_effort="high")
            self.assertEqual(bad_effort.exception.code, "unsupported_capability")

    def test_ollama_detects_oom_in_stream_error_packet(self):
        ollama = Ollama("demo:8b")
        stream_line = json.dumps({"error": "llama runner process out of memory"}).encode() + b"\n"

        class FakeResponse:
            def __init__(self):
                self._buf = BytesIO(stream_line)

            def readline(self, size=-1):
                return self._buf.readline(size)

        from time import monotonic_ns

        with self.assertRaises(ProviderError) as raised:
            ollama._stream(FakeResponse(), monotonic_ns(), None)
        self.assertEqual(raised.exception.code, "resource_exhausted")
