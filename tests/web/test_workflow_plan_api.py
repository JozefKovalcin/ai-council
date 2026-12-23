from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import Mock

from fastapi.testclient import TestClient

from ai_council.providers import Generation, ProviderError
from ai_council.sessions import open_store
from ai_council.web import create_app
from ai_council.workflow import LOCAL_ONLY_PRESET_WORKFLOW


ORIGIN = "http://127.0.0.1:8765"
ENDPOINT = "/api/workflow-plans/preview"
START = "/api/sessions/preset"


class WorkflowPlanApiTests(unittest.TestCase):
    def test_failed_agent_replacement_reuses_prefix_and_keeps_attempts_charged(self):
        root = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        database = root / "council.sqlite3"
        review_prompts = []
        release_replacement = Event()
        codex = Mock()
        headers = {"Origin": ORIGIN}

        def ollama(model="", **_kwargs):
            provider = Mock()
            provider.models.return_value = [{"name": "gemma4:12b"}, {"name": "gpt-oss:20b"}]

            def generate(prompt, *, format_schema, **_kwargs):
                fields = (format_schema or {}).get("properties", {})
                if "findings" in fields:
                    review_prompts.append((model, prompt))
                    if model == "gpt-oss:20b":
                        raise ProviderError("Fixture review failed.", outcome="failed")
                    if not release_replacement.wait(5):
                        raise ProviderError("Fixture replacement timed out.", outcome="failed")
                    output = '{"findings":[]}'
                elif "assessments" in fields:
                    output = ('{"assessments":[{"target_id":"task","status":"covered",'
                              '"reason":"Checked.","quote":"Validate CSV offline."}]}')
                else:
                    output = "Validate CSV offline."
                return Generation(output, model, {})

            provider.generate.side_effect = generate
            return provider

        def wait_for_terminal(client, location):
            deadline = monotonic() + 5
            while True:
                details = client.get(location)
                self.assertEqual(details.status_code, 200, details.text)
                result = details.json()
                if result["status"] not in ("running", "pausing") or monotonic() >= deadline:
                    return result
                sleep(0.02)

        with TestClient(create_app(database, ollama=ollama, codex=codex), base_url=ORIGIN) as client:
            started = client.post(START, headers=headers,
                                  json={"preset": "local_only", "task": "Design a local CSV validator."})
            self.assertEqual(started.status_code, 202, started.text)
            location = started.headers["Location"]
            original = wait_for_terminal(client, location)
            self.assertEqual(original["status"], "failed", original)
            self.assertEqual(original["local_budget"]["charged"], 3)
            endpoint = location + "/failed-agent-replacement"
            before = database.read_bytes()
            reviewed = client.get(endpoint)
            self.assertEqual(reviewed.status_code, 200, reviewed.text)
            target = reviewed.json()
            self.assertEqual(target["stage"], "cross_examination:1:critical-reviewer")
            self.assertEqual(target["model"], "gpt-oss:20b")
            body = {key: target[key] for key in ("stage", "attempt_id", "state_revision", "execution_revision")}
            body["model"] = "gemma4:12b"
            self.assertEqual(client.post(endpoint, json=body, headers={"Origin": "http://foreign.test"}).status_code, 403)
            self.assertEqual(client.post(endpoint, json={**body, "attempt_id": target["attempt_id"] - 1},
                                         headers=headers).status_code, 409)
            self.assertEqual(client.post(endpoint, json={**body, "model": "unavailable:local"},
                                         headers=headers).status_code, 422)
            self.assertEqual(database.read_bytes(), before)
            activated = client.post(endpoint, json=body, headers=headers)
            self.assertEqual(activated.status_code, 202, activated.text)
            self.assertEqual(activated.headers["Location"], location)
            try:
                self.assertEqual(client.post(location + "/pause?execution_revision=1", headers=headers).status_code, 409)
                self.assertEqual(client.post(location + "/cancel", headers=headers).status_code, 409)
            finally:
                release_replacement.set()
            successor = wait_for_terminal(client, location)
            self.assertEqual(successor["status"], "complete", successor)
            self.assertEqual(successor["execution"]["execution_revision"], 2)
            self.assertEqual(successor["replacement"], {"stage": target["stage"], "model": "gemma4:12b"})
            self.assertEqual(successor["local_budget"]["charged"], 6)
            self.assertEqual([step["inherited_from_revision"] for step in successor["steps"]], [1, 1] + [None] * 8)
            self.assertEqual(client.get(location, params={"execution_revision": 1}).json(),
                             {**original, "resumable": False})
            self.assertEqual(client.get(location + "/export", params={"execution_revision": 1}).status_code, 409)
            self.assertEqual(client.get(location + "/export").json()["replacement"], successor["replacement"])
            self.assertEqual(client.post(endpoint, json=body, headers=headers).status_code, 409)
            drafts = location + "/rerun-drafts"
            revisions = {key: successor["execution"][key] for key in ("state_revision", "execution_revision")}
            blocked = client.get(location + "/rerun-preview", params={"stage": target["stage"]})
            self.assertFalse(blocked.json()["execution_available"])
            blocked_draft = client.post(drafts, json={**revisions, "stage": target["stage"]}, headers=headers)
            blocked_start = client.post(f"{drafts}/{blocked_draft.json()['id']}/start", json=revisions,
                                        headers=headers)
            self.assertEqual(blocked_start.status_code, 409)
            self.assertEqual(blocked_start.json()["detail"], blocked.json()["execution_blocker"])

            old_export = client.get(location + "/export").content
            draft = client.post(drafts, json={**revisions, "stage": "final_verification"}, headers=headers)
            self.assertEqual(draft.status_code, 200, draft.text)
            activated = client.post(f"{drafts}/{draft.json()['id']}/start", json=revisions, headers=headers)
            self.assertEqual(activated.status_code, 202, activated.text)
            third = wait_for_terminal(client, location)
            self.assertEqual(third["status"], "complete", third)
            self.assertEqual(third["execution"]["execution_revision"], 3)
            self.assertEqual(third["replacement"], successor["replacement"])
            self.assertEqual(third["local_budget"]["charged"], 7)
            self.assertEqual(client.get(location + "/export", params={"execution_revision": 2}).content, old_export)
        self.assertEqual([model for model, _prompt in review_prompts], ["gpt-oss:20b", "gemma4:12b"])
        self.assertEqual(review_prompts[0][1], review_prompts[1][1])
        codex.assert_not_called()

    def test_preview_reads_no_provider_and_creates_no_session(self):
        root = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        database = root / "council.sqlite3"
        ollama = Mock()
        codex = Mock()
        app = create_app(database, ollama=ollama, codex=codex)
        with TestClient(app, base_url=ORIGIN) as client:
            response = client.post(ENDPOINT, headers={"Origin": ORIGIN}, json={"preset": "balanced"})
            self.assertEqual(response.status_code, 200, response.text)
            preview = response.json()
            self.assertTrue(preview["execution_available"])
            self.assertEqual(preview["plan"]["preset"], "balanced")
            self.assertGreater(preview["plan"]["planned_cloud_calls"], 0)
            self.assertLessEqual(preview["plan"]["planned_cloud_calls"], preview["plan"]["limits"]["cloud_calls"])
            custom = client.post(
                ENDPOINT, headers={"Origin": ORIGIN},
                json={
                    "preset": "custom",
                    "custom": {
                        "agents": {
                            "lead": {"role": "lead-architect", "provider": "ollama", "model": "gemma4:12b",
                                     "context_budget": 8192, "timeout": 30, "max_retries": 0},
                            "alt": {"role": "independent-analyst", "provider": "ollama", "model": "gpt-oss:20b",
                                    "context_budget": 8192, "timeout": 30, "max_retries": 0},
                            "rev": {"role": "critical-reviewer", "provider": "ollama", "model": "gpt-oss:20b",
                                    "context_budget": 8192, "timeout": 30, "max_retries": 0},
                            "fix": {"role": "prompt-engineer", "provider": "ollama", "model": "gemma4:12b",
                                    "context_budget": 8192, "timeout": 30, "max_retries": 0},
                            "syn": {"role": "synthesis-agent", "provider": "ollama", "model": "gemma4:12b",
                                    "context_budget": 8192, "timeout": 30, "max_retries": 0},
                            "judge": {"role": "final-judge", "provider": "ollama", "model": "gpt-oss:20b",
                                      "context_budget": 8192, "timeout": 30, "max_retries": 0},
                        },
                        "proposals": ["lead", "alt"],
                        "rounds": [{"reviewer": "rev", "rebuttal": "lead", "reviser": "fix"}],
                        "synthesis": "syn",
                        "verification": ["judge"],
                        "limits": {"local_calls": 7, "cloud_calls": 0, "session_timeout": 210},
                    },
                },
            ).json()
            self.assertTrue(custom["execution_available"])
            quick = client.post(ENDPOINT, headers={"Origin": ORIGIN}, json={"preset": "quick"}).json()
            self.assertTrue(quick["execution_available"])
            self.assertEqual(quick["plan"]["planned_cloud_calls"], 1)
            local = client.post(ENDPOINT, headers={"Origin": ORIGIN}, json={"preset": "local_only"}).json()
            self.assertTrue(local["execution_available"])
            self.assertEqual(local["plan"]["planned_cloud_calls"], 0)
            self.assertEqual({stage["context_budget"] for stage in local["plan"]["stages"]}, {8192})
            extended = client.post(ENDPOINT, headers={"Origin": ORIGIN},
                                   json={"preset": "local_only", "context": 16384})
            self.assertEqual(extended.status_code, 200, extended.text)
            self.assertEqual({stage["context_budget"] for stage in extended.json()["plan"]["stages"]}, {16384})
            self.assertEqual(client.post(ENDPOINT, headers={"Origin": ORIGIN},
                                         json={"preset": "balanced", "context": 16384}).status_code, 422)
            self.assertEqual(client.get("/api/sessions").json(), [])
        self.assertFalse(database.exists())
        ollama.assert_not_called()
        codex.assert_not_called()

    def test_expired_preset_is_not_resumable(self):
        root = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        database = root / "council.sqlite3"
        with open_store(database) as store:
            with self.assertRaises(ProviderError):
                with store.session(
                    "Design a local CSV validator.", "gemma4:12b", None, hybrid=False,
                    workflow_version=LOCAL_ONLY_PRESET_WORKFLOW, pin_local_budget=True, context=8192,
                ) as (session_id, _save):
                    raise ProviderError("Fixture stopped before generation.")

        ollama = Mock()
        with TestClient(create_app(database, ollama=ollama), base_url=ORIGIN) as client:
            location = f"/api/sessions/{session_id}"
            before = client.get(location).json()
            self.assertTrue(before["resumable"])
            preview = client.get(location + "/rerun-preview", params={"stage": "synthesis"})
            self.assertEqual(preview.status_code, 409)
            with open_store(database) as store, store.connection:
                store.connection.execute(
                    "UPDATE sessions SET created_at=? WHERE id=?", ("2000-01-01 00:00:00", session_id),
                )
            after = client.get(location).json()
            self.assertFalse(after["resumable"])
            self.assertTrue(after["preset_expired"])
            resume = client.post(location + "/resume", headers={"Origin": ORIGIN}, json={
                key: after["execution"][key] for key in ("state_revision", "execution_revision")
            })
            self.assertEqual(resume.status_code, 409, resume.text)
            self.assertIn("time limit expired", resume.json()["detail"])
        ollama.assert_not_called()

    def test_rejects_foreign_origin_invalid_recipe_and_oversized_body(self):
        root = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        app = create_app(root / "council.sqlite3")
        with TestClient(app, base_url=ORIGIN) as client:
            def preview(origin, payload):
                return client.post(ENDPOINT, headers={"Origin": origin}, json=payload)

            self.assertEqual(preview("http://foreign.test", {"preset": "quick"}).status_code, 403)
            self.assertEqual(preview(ORIGIN, {"preset": "custom", "custom": {}}).status_code, 422)
            self.assertEqual(preview(ORIGIN, {"preset": "x" * 20_000}).status_code, 413)

    def test_preset_start_requires_local_only_and_installed_models(self):
        root = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        database = root / "council.sqlite3"
        ollama = Mock()
        ollama.return_value.models.return_value = [{"name": "gemma4:12b"}]
        codex = Mock()
        with TestClient(create_app(database, ollama=ollama, codex=codex), base_url=ORIGIN) as client:
            payload = {"preset": "local_only", "task": "Design a local CSV validator."}
            self.assertEqual(client.post(START, json=payload).status_code, 403)
            for fields in ({"mode": "hybrid"}, {"model": "gemma4:12b"}, {"preset": "custom"},
                           {"task": " "}, {"context": 32768}, {"preset": "quick", "context": 16384},
                           {"preset": "quick", "context_snapshot_id": 1},
                           {"preset": "local_only", "main_brain": {"provider": "claude", "model": "sonnet"}}):
                result = client.post(START, headers={"Origin": ORIGIN}, json={**payload, **fields})
                self.assertEqual(result.status_code, 422, result.text)
            ollama.assert_not_called()
            missing = client.post(START, headers={"Origin": ORIGIN}, json=payload)
            self.assertEqual(missing.status_code, 422, missing.text)
            self.assertIn("gpt-oss:20b", missing.json()["detail"])
            self.assertEqual(client.get("/api/sessions").json(), [])
        ollama.return_value.generate.assert_not_called()
        codex.assert_not_called()

    def test_balanced_preset_executes_with_claude_main_brain_and_two_approvals(self):
        from ai_council.providers import ProviderHealth

        root = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        database = root / "council.sqlite3"
        headers = {"Origin": ORIGIN}
        claude_calls = []

        def ollama(model="", **_kwargs):
            provider = Mock()
            provider.models.return_value = [{"name": "gemma4:12b"}, {"name": "gpt-oss:20b"}]

            def generate(prompt, *, format_schema, **_kwargs):
                fields = (format_schema or {}).get("properties", {})
                if "findings" in fields:
                    return Generation('{"findings":[]}', model, {})
                if "assessments" in fields:
                    return Generation(
                        '{"assessments":[{"target_id":"task","status":"covered",'
                        '"reason":"Checked.","quote":"Validate CSV offline."}]}',
                        model, {},
                    )
                return Generation("Validate CSV offline.", model, {})

            provider.generate.side_effect = generate
            return provider

        def claude_factory(check_cancelled, *, model=None, **_kwargs):
            class FakeClaude:
                def generate(self, prompt, *, format_schema=None):
                    check_cancelled()
                    claude_calls.append(model)
                    return Generation("Validate CSV offline.", model, {})
            return FakeClaude()

        app = create_app(
            database, ollama=ollama,
            cloud_providers={"claude": claude_factory},
            cloud_health={"claude": lambda: ProviderHealth("1.0.0", True)},
        )
        with TestClient(app, base_url=ORIGIN) as client:
            started = client.post(
                START, headers=headers,
                json={
                    "preset": "balanced",
                    "task": "Design a balanced CSV validator.",
                    "main_brain": {"provider": "claude", "model": "sonnet"},
                },
            )
            self.assertEqual(started.status_code, 202, started.text)
            location = started.headers["Location"]
            for stage, attempt in (("independent_proposals:0:independent-analyst", 1), ("synthesis", 2)):
                deadline = monotonic() + 5
                preview = None
                while monotonic() < deadline:
                    resp = client.get(location + "/cloud-preview")
                    if resp.status_code == 200 and resp.json()["stage"] == stage:
                        preview = resp.json()
                        break
                    sleep(0.02)
                self.assertIsNotNone(preview, f"Missing preview for {stage}")
                self.assertEqual(preview["provider"], "claude")
                self.assertEqual(preview["destination"], "Claude via Claude Code CLI")
                self.assertEqual((preview["attempt"], preview["limit"]), (attempt, 2))
                self.assertEqual(
                    client.post(f"{location}/cloud-preview/{preview['id']}/approve", headers=headers).status_code, 202,
                )
            deadline = monotonic() + 5
            detail = None
            while monotonic() < deadline:
                detail = client.get(location).json()
                if detail["status"] not in ("running", "pausing"):
                    break
                sleep(0.02)
            self.assertEqual(detail["status"], "complete", detail)
            self.assertEqual(detail["preset"], "balanced")
            self.assertEqual(detail["cloud_budget"]["attempted_stages"], [
                "independent_proposals:0:independent-analyst", "synthesis",
            ])
            self.assertEqual(claude_calls, ["sonnet", "sonnet"])

    def test_custom_workflow_rejects_cycles_and_over_budget_and_executes_valid_plan(self):
        root = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        database = root / "council.sqlite3"
        headers = {"Origin": ORIGIN}

        def custom_recipe(*, local_limit=7, deps=None):
            recipe = {
                "agents": {
                    "lead": {"role": "lead-architect", "provider": "ollama", "model": "gemma4:12b",
                             "context_budget": 8192, "timeout": 30, "max_retries": 0},
                    "alt": {"role": "independent-analyst", "provider": "ollama", "model": "gpt-oss:20b",
                            "context_budget": 8192, "timeout": 30, "max_retries": 0},
                    "rev": {"role": "critical-reviewer", "provider": "ollama", "model": "gpt-oss:20b",
                            "context_budget": 8192, "timeout": 30, "max_retries": 0},
                    "fix": {"role": "prompt-engineer", "provider": "ollama", "model": "gemma4:12b",
                            "context_budget": 8192, "timeout": 30, "max_retries": 0},
                    "syn": {"role": "synthesis-agent", "provider": "ollama", "model": "gemma4:12b",
                            "context_budget": 8192, "timeout": 30, "max_retries": 0},
                    "judge": {"role": "final-judge", "provider": "ollama", "model": "gpt-oss:20b",
                              "context_budget": 8192, "timeout": 30, "max_retries": 0},
                },
                "proposals": ["lead", "alt"],
                "rounds": [{"reviewer": "rev", "rebuttal": "lead", "reviser": "fix"}],
                "synthesis": "syn",
                "verification": ["judge"],
                "limits": {"local_calls": local_limit, "cloud_calls": 0, "session_timeout": 210},
            }
            if deps is not None:
                recipe["dependencies"] = deps
            return recipe

        def ollama(model="", **_kwargs):
            provider = Mock()
            provider.models.return_value = [{"name": "gemma4:12b"}, {"name": "gpt-oss:20b"}]

            def generate(prompt, *, format_schema, **_kwargs):
                fields = (format_schema or {}).get("properties", {})
                if "findings" in fields:
                    return Generation('{"findings":[]}', model, {})
                if "assessments" in fields:
                    return Generation(
                        '{"assessments":[{"target_id":"task","status":"covered",'
                        '"reason":"Checked.","quote":"Custom output."}]}',
                        model, {},
                    )
                return Generation("Custom output.", model, {})

            provider.generate.side_effect = generate
            return provider

        with TestClient(create_app(database, ollama=ollama), base_url=ORIGIN) as client:
            cyclic = client.post(
                START, headers=headers,
                json={"preset": "custom", "task": "Test cycle.", "custom": custom_recipe(
                    deps={"independent_proposals:0:lead": ["independent_proposals:0:lead"]},
                )},
            )
            self.assertEqual(cyclic.status_code, 422)
            self.assertIn("cycle", cyclic.json()["detail"].casefold())

            over_budget = client.post(
                START, headers=headers,
                json={"preset": "custom", "task": "Test budget.", "custom": custom_recipe(local_limit=1)},
            )
            self.assertEqual(over_budget.status_code, 422)
            self.assertIn("limit", over_budget.json()["detail"].casefold())

            started = client.post(
                START, headers=headers,
                json={"preset": "custom", "task": "Run valid custom workflow.", "custom": custom_recipe()},
            )
            self.assertEqual(started.status_code, 202, started.text)
            location = started.headers["Location"]
            deadline = monotonic() + 5
            detail = None
            while monotonic() < deadline:
                detail = client.get(location).json()
                if detail["status"] not in ("running", "pausing"):
                    break
                sleep(0.02)
            self.assertEqual(detail["status"], "complete", detail)
            self.assertEqual(detail["preset"], "custom")
            self.assertEqual(detail["final"], "Custom output.")

            arch = client.post(
                "/api/sessions", headers=headers,
                json={
                    "task": "Design modular service boundaries.",
                    "model": "gemma4:12b",
                    "mode": "local",
                    "template": "architecture_design",
                },
            )
            self.assertEqual(arch.status_code, 202, arch.text)
            arch_loc = arch.headers["Location"]
            deadline = monotonic() + 5
            arch_detail = None
            while monotonic() < deadline:
                arch_detail = client.get(arch_loc).json()
                if arch_detail["status"] not in ("running", "pausing"):
                    break
                sleep(0.02)
            self.assertEqual(arch_detail["status"], "complete", arch_detail)
            self.assertEqual(arch_detail["template"], "architecture_design")

    def test_preset_starts_and_exposes_a_completed_local_session(self):
        root = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        outputs = iter([
            "First independent draft.", "Second independent draft.",
            '{"findings":[{"category":"assumption","severity":"important","requirement_ids":[],'
            '"source":"independent_proposals:0:independent-analyst","quote":"Second independent draft.",'
            '"summary":"The alternative makes an unsupported assumption.",'
            '"recommendation":"Confirm how the validator handles quoted fields."}]}',
            '{"findings":[]}',
            "Validate CSV without a network connection.",
            '{"assessments":[{"target_id":"task","status":"covered","reason":"The solution is local.",'
            '"quote":"Validate CSV without a network connection."}]}',
            "Validate CSV offline and report malformed rows.",
            '{"assessments":[{"target_id":"task","status":"covered","reason":"The solution is local.",'
            '"quote":"Validate CSV offline and report malformed rows."}]}',
            "Validate CSV offline with explicit row diagnostics.",
            '{"assessments":[{"target_id":"task","status":"covered","reason":"The solution is local.",'
            '"quote":"Validate CSV offline with explicit row diagnostics."}]}',
        ])

        def ollama(model="", **_kwargs):
            provider = Mock()
            provider.models.return_value = [{"name": "gemma4:12b"}, {"name": "gpt-oss:20b"}]
            provider.generate.side_effect = lambda *_args, **_kwargs: Generation(next(outputs), model, {})
            return provider

        codex = Mock()
        database = root / "council.sqlite3"
        provider_factory = Mock(wraps=ollama)
        app = create_app(database, ollama=provider_factory, codex=codex)
        with TestClient(app, base_url=ORIGIN) as client:
            response = client.post(START, headers={"Origin": ORIGIN},
                                   json={"preset": "local_only", "task": "Design a local CSV validator.", "context": 16384})
            self.assertEqual(response.status_code, 202, response.text)
            location = response.headers["Location"]
            deadline = monotonic() + 5
            while True:
                details = client.get(location)
                self.assertEqual(details.status_code, 200, details.text)
                result = details.json()
                if result["status"] != "running" or monotonic() >= deadline:
                    break
                sleep(0.02)

            self.assertEqual(result["status"], "complete", result)
            self.assertGreaterEqual(result["execution_elapsed_seconds"], 0)
            self.assertEqual(result["template"], "master_prompt")
            self.assertEqual(result["preset"], "local_only")
            self.assertEqual(result["execution"]["context"], 16384)
            self.assertIsNone(result["cloud_budget"])
            self.assertEqual(result["local_budget"]["charged"], 6)
            self.assertEqual(result["final"], "Validate CSV without a network connection.")
            self.assertEqual(result["steps"][0]["agent_slot"], "lead-architect")
            self.assertEqual(result["steps"][2]["round"], 1)
            self.assertEqual(result["converged_at_round"], 2)
            self.assertEqual(result["steps"][3]["provider"], "system")
            self.assertEqual(result["findings"][0]["round"], 1)
            self.assertEqual(result["findings"][0]["classification"], "assumption")
            self.assertEqual(result["rebuttals"][0]["decision"], "unresolved")
            self.assertEqual(result["rebuttals"][0]["proposal_author"], "independent-analyst")
            self.assertIsNone(result["rebuttals"][0]["responded_by"])
            self.assertEqual(client.get("/api/sessions").json()[0]["preset"], "local_only")
            export = client.get(location + "/export")
            self.assertEqual(export.status_code, 200)
            original_db = database.read_bytes()
            provider_calls = provider_factory.call_count
            stages = [step["stage"] for step in result["steps"]]
            preview_url = location + "/rerun-preview"
            requested = {"stage": stages[0]}
            preview = client.get(preview_url, params=requested)
            self.assertEqual(preview.status_code, 200, preview.text)
            self.assertEqual(preview.json(), {
                **requested, "retained": [stages[1]], "invalidated": [stages[0], *stages[2:]],
                "execution_available": True,
            })
            self.assertEqual(client.get(preview_url, params=requested, headers={"Origin": "http://foreign.test"}).status_code, 403)
            self.assertEqual(client.get(preview_url, params=requested, headers={"Sec-Fetch-Site": "cross-site"}).status_code, 403)
            self.assertEqual(client.get(preview_url, params={"stage": "not-a-stage"}).status_code, 422)
            self.assertEqual(client.get("/api/sessions/" + "f" * 32 + "/rerun-preview", params=requested).status_code, 404)
            self.assertEqual(client.get(location + "/export").content, export.content)
            self.assertEqual(database.read_bytes(), original_db)
            drafts = location + "/rerun-drafts"
            body = {key: result["execution"][key] for key in ("state_revision", "execution_revision")}
            body["stage"] = "synthesis"
            self.assertEqual(client.get(drafts).json(), [])
            self.assertEqual(client.post(drafts, json=body, headers={"Origin": "http://foreign.test"}).status_code, 403)
            self.assertEqual(client.post(drafts, json={**body, "state_revision": body["state_revision"] + 1},
                                         headers={"Origin": ORIGIN}).status_code, 409)
            saved = client.post(drafts, json=body, headers={"Origin": ORIGIN})
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(saved.json()["id"], 2)
            self.assertEqual(saved.json()["stage"], "synthesis")
            self.assertEqual(client.post(drafts, json=body, headers={"Origin": ORIGIN}).json(), saved.json())
            self.assertEqual(client.get(drafts).json(), [saved.json()])
            self.assertEqual(client.get(location).json(), result)
            self.assertEqual(client.get(location + "/export").content, export.content)
            self.assertEqual(provider_factory.call_count, provider_calls)
        legacy_v11 = root / "legacy-v11.sqlite3"
        with closing(sqlite3.connect(database)) as source, closing(sqlite3.connect(legacy_v11)) as target, target:
            source.backup(target)
            target.executescript("""
                DROP TABLE session_council_configs;
                DROP TABLE archived_steps;
                DROP TABLE archived_executions;
                ALTER TABLE execution_state DROP COLUMN rerun_started_at;
                ALTER TABLE execution_state DROP COLUMN rerun_draft_id;
                ALTER TABLE execution_state DROP COLUMN execution_revision;
                ALTER TABLE workflow_events DROP COLUMN execution_revision;
                CREATE TABLE attempts_v10 AS
                    SELECT id, session_id, stage, ordinal, owner, outcome, created_at, finished_at FROM local_attempts;
                DROP TABLE local_attempts;
                ALTER TABLE attempts_v10 RENAME TO local_attempts;
                UPDATE execution_state SET local_call_limit=6;
                PRAGMA user_version=11;
            """)
        legacy = root / "legacy-v10.sqlite3"
        with closing(sqlite3.connect(legacy_v11)) as source, closing(sqlite3.connect(legacy)) as target, target:
            source.backup(target)
            target.executescript("DROP TABLE rerun_drafts; PRAGMA user_version=10;")
        before = legacy.read_bytes()
        with TestClient(create_app(legacy, ollama=provider_factory, codex=codex), base_url=ORIGIN) as old_client:
            self.assertEqual(old_client.get(drafts).json(), [])
            rejected = old_client.post(drafts, json={**body, "state_revision": body["state_revision"] + 1},
                                       headers={"Origin": ORIGIN})
            self.assertEqual(rejected.status_code, 409)
            self.assertEqual(legacy.read_bytes(), before)
            self.assertEqual(list(root.glob("legacy-v10.before-*.sqlite3")), [])
        start = f"{drafts}/{saved.json()['id']}/start"
        revisions = {key: body[key] for key in ("state_revision", "execution_revision")}
        headers = {"Origin": ORIGIN}
        before = legacy_v11.read_bytes()
        with TestClient(create_app(legacy_v11, ollama=provider_factory, codex=codex), base_url=ORIGIN) as old_client:
            rejected = old_client.post(start, json=revisions, headers=headers)
            self.assertEqual(rejected.status_code, 409, rejected.text)
            self.assertIn("local call budget", rejected.json()["detail"])
            self.assertEqual(legacy_v11.read_bytes(), before)
            self.assertEqual(list(root.glob("legacy-v11.before-*.sqlite3")), [])
        with TestClient(app, base_url=ORIGIN) as client:
            before = database.read_bytes()
            self.assertEqual(client.post(start, json=revisions, headers={"Origin": "http://foreign.test"}).status_code, 403)
            self.assertEqual(client.post(f"{drafts}/999/start", json=revisions, headers=headers).status_code, 404)
            self.assertEqual(client.post(start, json={**revisions, "state_revision": 0}, headers=headers).status_code, 409)
            self.assertEqual(database.read_bytes(), before)
            self.assertEqual(provider_factory.call_count, provider_calls)
            activated = client.post(start, json=revisions, headers=headers)
            self.assertEqual(activated.status_code, 202, activated.text)
            self.assertEqual(activated.headers["Location"], location)
            deadline = monotonic() + 5
            while True:
                details = client.get(location)
                self.assertEqual(details.status_code, 200, details.text)
                rerun = details.json()
                if rerun["status"] != "running" or monotonic() >= deadline:
                    break
                sleep(0.02)
            self.assertEqual(rerun["status"], "complete", rerun)
            self.assertEqual(rerun["execution"]["execution_revision"], 2)
            self.assertEqual(rerun["execution"]["context"], 16384)
            self.assertEqual(rerun["local_budget"]["charged"], 8)
            self.assertEqual([step["inherited_from_revision"] for step in rerun["steps"]], [1] * 8 + [None] * 2)
            self.assertEqual(rerun["final"], "Validate CSV offline and report malformed rows.")
            self.assertEqual(client.get(location, params={"execution_revision": 1}).json(), result)
            self.assertEqual(client.get(location + "/export", params={"execution_revision": 1}).content, export.content)
            self.assertEqual(client.get(location + "/export").json()["execution_revision"], 2)
            self.assertEqual(client.get(location + "/export", params={"execution_revision": 3}).status_code, 404)
            self.assertEqual(client.post(start, json=revisions, headers=headers).status_code, 409)
            preview = client.get(preview_url, params={"stage": "synthesis"})
            self.assertTrue(preview.json()["execution_available"], preview.text)
            second = {key: rerun["execution"][key] for key in revisions}
            revised_draft = client.post(drafts, json={**second, "stage": "synthesis"}, headers=headers)
            self.assertEqual(revised_draft.status_code, 200, revised_draft.text)
            self.assertEqual(revised_draft.json()["execution_revision"], 2)
            revised_id = revised_draft.json()["id"]
            self.assertNotEqual(revised_id, saved.json()["id"])
            self.assertEqual(client.post(start, json=second, headers=headers).status_code, 409)
            revision_two_export = client.get(location + "/export").content
            activated = client.post(f"{drafts}/{revised_id}/start", json=second, headers=headers)
            self.assertEqual(activated.status_code, 202, activated.text)
            deadline = monotonic() + 5
            while True:
                details = client.get(location)
                self.assertEqual(details.status_code, 200, details.text)
                third = details.json()
                if third["status"] != "running" or monotonic() >= deadline:
                    break
                sleep(0.02)
            self.assertEqual(third["status"], "complete", third)
            self.assertEqual(third["execution"]["execution_revision"], 3)
            self.assertEqual(third["local_budget"]["charged"], 10)
            self.assertEqual([step["inherited_from_revision"] for step in third["steps"]], [2] * 8 + [None] * 2)
            self.assertEqual(third["final"], "Validate CSV offline with explicit row diagnostics.")
            self.assertEqual(client.get(location + "/export", params={"execution_revision": 2}).content,
                             revision_two_export)
            self.assertEqual(client.get(location + "/export", params={"execution_revision": 1}).content,
                             export.content)
        self.assertEqual({call.kwargs["context"] for call in provider_factory.call_args_list if call.args}, {16384})
        codex.assert_not_called()
