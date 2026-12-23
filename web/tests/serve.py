"""Serve a disposable session database to the browser tests."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep

import uvicorn

from ai_council import workload
from ai_council.benchmark_dataset import LOCALES, load_quality_suite, render_quality_prompt
from ai_council.providers import Generation, ProviderError, ProviderHealth
from ai_council.requirements import manual_requirements
from ai_council.sessions import PROJECT_ROOT, open_store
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


def fixture_ollama(model="", *, timeout=120, context=8192, check_cancelled=None):
    class LocalFixture(FixtureModel):
        def health(self):
            return ProviderHealth("0.40.21", True)

        def running_models(self):
            return []

        def models(self):
            return [{"name": tag} for tag in (
                "browser-test-model", "gemma4:12b", "gpt-oss:20b", "qwen3.8:27b", "mimo-v2.6:9b",
            )]

        def generate(self, prompt, *, format_schema=None, on_text=None, **_kwargs):
            try:
                parsed = json.loads(prompt)
                inputs = parsed["input"]
            except (ValueError, KeyError, TypeError):
                for fixture in load_quality_suite():
                    for loc in LOCALES:
                        if prompt == render_quality_prompt(fixture, loc):
                            answer = (
                                fixture.expected_answer[loc]
                                if fixture.expected_answer
                                else "Deterministic browser fixture answer."
                            )
                            return Generation(
                                json.dumps({"ids": list(fixture.expected_ids), "answer": answer}),
                                model or "browser-test-model",
                                {"eval_count": 24},
                            )
                return Generation(
                    '{"ids":[],"answer":"Deterministic browser fixture answer."}',
                    model or "browser-test-model",
                    {"eval_count": 12},
                )
            if inputs["task"] == "Use the saved project snapshot in the browser fixture.":
                context = inputs.get("project_context") or []
                if [item["text"].strip() for item in context] != ["Snapshot fixture: <mark>local CSV</mark>."]:
                    raise ProviderError("The browser fixture received different project context.")
            synthesis = inputs.get("synthesized_answer", inputs.get("synthesized_prompt"))
            if synthesis is not None:
                report = {"assessments": [
                    {"target_id": target["id"], "status": "covered",
                     "reason": "The synthesis preserves the source.", "quote": synthesis}
                    for target in inputs["targets"]
                ]}
                return Generation(json.dumps(report), "browser-test-model", {})
            if model in ("gemma4:12b", "gpt-oss:20b", "qwen3.8:27b", "mimo-v2.6:9b"):
                if (inputs["task"] == "Replace the failed reviewer in the browser fixture."
                        and model == "gpt-oss:20b" and "findings" in (format_schema or {}).get("properties", {})):
                    raise ProviderError("The fixture reviewer failed.", outcome="failed")
                return Generation('{"findings":[]}' if format_schema else "Validate CSV offline.", model, {})
            output = super().generate(prompt, format_schema=format_schema)
            if format_schema is None:
                chunk = len(output.text) // 2
                if on_text:
                    on_text(output.text[:chunk])
                slow = inputs["task"].startswith("Cancel the local fixture")
                sleep(3 if slow and output.text.startswith("Validate") else 0.7)
                if on_text:
                    on_text(output.text[chunk:])
            return output

    return LocalFixture(
        "Local proposal saved.", '{"findings":[]}', "Validate CSV with the local parser.",
    )


def fixture_codex(check_cancelled, **_settings):
    class CodexFixture:
        def generate(self, prompt):
            check_cancelled()
            inputs = json.loads(prompt)["input"]
            synthesis = "revised_ollama_proposal" in inputs or "candidates" in inputs
            result = "Hybrid synthesis keeps the input intact." if synthesis else "Codex draft."
            return Generation(result, "codex-fixture", {})
    return CodexFixture()


def fixture_cloud(provider):
    def make(check_cancelled, *, model=None, **_settings):
        class CloudFixture:
            def generate(self, prompt, *, format_schema=None):
                check_cancelled()
                inputs = json.loads(prompt)["input"]
                if format_schema is not None:
                    return Generation('{"findings":[]}', model or f"{provider}-fixture", {})
                synthesis = "revised_ollama_proposal" in inputs or "candidates" in inputs
                result = (
                    f"{provider.title()} main brain synthesis preserves input."
                    if synthesis else f"{provider.title()} independent proposal."
                )
                return Generation(result, model or f"{provider}-fixture", {})
        return CloudFixture()
    return make


def seed(database: Path):
    with open_store(database) as store:
        legacy = "Recover an older workflow."
        with store.session(legacy, "browser-test-model", None, hybrid=False) as (_, save):
            run_council(legacy, FixtureModel("Proposal", '{"findings":[]}', "Legacy final"), checkpoint=save)
        interrupted = "Review a saved draft."
        try:
            with store.session(interrupted, "browser-test-model", None, hybrid=False, workflow_version=3) as (_, save):
                run_council(
                    interrupted,
                    FixtureModel("Proposal", '{"findings":[]}', "Saved draft", ProviderError("Verifier stopped.")),
                    checkpoint=save, workflow_version=3,
                )
        except ProviderError:
            pass

        task = "Validate CSV offline without changing the source."
        entries = manual_requirements(["Validate CSV offline", "Leave the source unchanged."])
        session_id = store.prepare(task, "browser-test-model", entries)
        prompt = 'Validate CSV offline. Treat <img src=x onerror=alert(1)> as literal input.'
        review = json.dumps({"findings": [{
            "category": "requirement_gap", "severity": "important", "requirement_ids": ["R002"],
            "source": "task", "quote": "without changing the source",
            "summary": "Check the <mark>source preservation</mark> requirement.",
            "recommendation": "Add a read-only fixture.",
        }]})
        rebuttal = json.dumps({"responses": [{
            "finding_id": "F001", "decision": "unresolved", "reason": "Needs a read-only fixture.",
            "source": "none", "quote": "",
        }]})
        assessment = (
            '{"assessments":['
            '{"target_id":"task","status":"partial","reason":"The prompt covers offline validation.",'
            '"quote":"Validate CSV offline."},'
            '{"target_id":"R001","status":"covered","reason":"Offline processing is explicit.",'
            '"quote":"Validate CSV offline."},'
            '{"target_id":"R002","status":"unresolved","reason":"Source preservation is missing.","quote":""}]}'
        )
        with store.session(
            task, "browser-test-model", None, hybrid=False, workflow_version=3, prepared_id=session_id, revision=1,
        ) as (_, save):
            run_council(
                task, FixtureModel("Proposal", review, rebuttal, prompt, assessment),
                checkpoint=save, requirements=entries, workflow_version=3,
            )


def main():
    if os.name == "nt":
        workload._HOST_MUTEX_NAME = r"Local\AI Council Browser Test Workload"
    local = PROJECT_ROOT / ".council-local"
    local.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="browser-fixture-", dir=local) as temporary:
        database = Path(temporary) / "fixture.sqlite3"
        seed(database)
        uvicorn.run(
            create_app(
                database,
                ollama=fixture_ollama,
                codex=fixture_codex,
                cloud_providers={
                    "claude": fixture_cloud("claude"),
                    "gemini": fixture_cloud("gemini"),
                    "kimi": fixture_cloud("kimi"),
                },
                cloud_health={
                    "codex": lambda: ProviderHealth("0.172.0", True),
                    "claude": lambda: ProviderHealth("1.0.0", True),
                    "gemini": lambda: ProviderHealth("0.10.0", True),
                    "kimi": lambda: ProviderHealth("0.5.0", True),
                },
            ),
            host="127.0.0.1", port=8766, access_log=False,
        )


if __name__ == "__main__":
    main()
