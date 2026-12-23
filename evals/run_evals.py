"""Automated LLM Guardrails & Pipeline Regression Gate.

Runs offline in CI against golden JSONL cases, the bundled quality-v1 suite,
and end-to-end workflows backed by the deterministic mock Ollama
responder. Optionally accepts --ollama-url and --model to probe a real local
Ollama model without affecting default CI runs.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from typing import Any

# Ensure repo root is importable when invoked as `python evals/run_evals.py`.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from ai_council.benchmark_dataset import load_quality_suite, score_quality_output
from ai_council.final_verification import parse_verification, verification_targets
from ai_council.findings import parse_review
from ai_council.local_runs import LocalRuns
from ai_council.providers import Generation, ProviderError
from ai_council.rebuttal import parse_rebuttal
from ai_council.sessions import open_history
from ai_council.workflow import LOCAL_ONLY_PRESET_WORKFLOW, LATEST_WORKFLOW, PROBLEM_SOLVING_WORKFLOW, run_council
from observability.metrics import classify_guardrail_error
from observability.mock_ollama import MOCK_MODELS, build_mock_response


DEFAULT_DATASET = Path(__file__).resolve().parent / "golden_dataset.jsonl"


class _InProcessMockOllama:
    """In-process deterministic local provider for fast CI pipeline evals."""

    provider_id = "ollama"

    def __init__(self, model: str = "gemma4:12b"):
        self.model = model
        self.calls = 0

    def generate(self, prompt: str, *, format_schema=None, on_text=None, options=None, keep_alive=None):
        self.calls += 1
        text = build_mock_response(self.model, prompt, format_schema)
        if on_text is not None:
            on_text(text)
        return Generation(
            text=text,
            model=self.model,
            usage={
                "prompt_eval_count": max(16, len(prompt.encode("utf-8")) // 4),
                "eval_count": max(8, len(text.encode("utf-8")) // 4),
                "eval_duration": 250_000_000,
                "first_token_ms": 20,
            },
        )


def load_golden_dataset(path: Path = DEFAULT_DATASET) -> list[dict[str, Any]]:
    cases = []
    for line_no, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        item = json.loads(line)
        if not isinstance(item, dict) or "id" not in item or "category" not in item:
            raise ValueError(f"Invalid golden case at line {line_no}")
        cases.append(item)
    return cases


def _evaluate_guardrail_case(case: dict[str, Any]) -> tuple[bool, str]:
    category = case["category"]
    if category == "citation_guard":
        inputs = {"task": case["task"], "requirements": case["requirements"], **case.get("inputs", {})}
        try:
            parse_review(case["raw"], inputs)
            passed = bool(case["expect_pass"])
            return passed, "accepted" if passed else "expected rejection but was accepted"
        except ProviderError as error:
            if case["expect_pass"]:
                return False, f"unexpected rejection: {error}"
            actual = classify_guardrail_error(str(error))
            expected = case.get("expect_guardrail")
            if expected and actual != expected:
                return False, f"expected guardrail={expected}, got {actual} ({error})"
            return True, f"rejected as {actual}"

    if category == "rebuttal_guard":
        try:
            parse_rebuttal(case["raw"], case["findings"], case["task"], case["proposal"])
            passed = bool(case["expect_pass"])
            return passed, "accepted" if passed else "expected rejection but was accepted"
        except ProviderError as error:
            if case["expect_pass"]:
                return False, f"unexpected rejection: {error}"
            actual = classify_guardrail_error(str(error))
            expected = case.get("expect_guardrail")
            if expected and actual != expected:
                return False, f"expected guardrail={expected}, got {actual} ({error})"
            return True, f"rejected as {actual}"

    if category == "verification_guard":
        if "expect_target_ids" in case:
            targets = verification_targets(case["requirements"], case["findings"])
            actual_ids = [item["id"] for item in targets]
            ok = actual_ids == case["expect_target_ids"]
            return ok, f"targets={actual_ids}"
        try:
            parse_verification(case["raw"], case["targets"], case["synthesis"])
            passed = bool(case["expect_pass"])
            return passed, "accepted" if passed else "expected rejection but was accepted"
        except ProviderError as error:
            if case["expect_pass"]:
                return False, f"unexpected rejection: {error}"
            actual = classify_guardrail_error(str(error))
            expected = case.get("expect_guardrail")
            if expected and actual != expected:
                return False, f"expected guardrail={expected}, got {actual} ({error})"
            return True, f"rejected as {actual}"

    return False, f"unknown category: {category}"


def _evaluate_quality_suite() -> list[dict[str, Any]]:
    results = []
    for fixture in load_quality_suite():
        for locale in ("en", "sk"):
            answer = (
                fixture.expected_answer[locale]
                if fixture.expected_answer is not None
                else f"Deterministic reference answer for {fixture.id} ({locale})."
            )
            good_raw = json.dumps({"ids": list(fixture.expected_ids), "answer": answer})
            good_score = score_quality_output(fixture, locale, good_raw)
            bad_ids = list(fixture.distractor_ids[:1]) if fixture.distractor_ids else ["WRONG-ID"]
            bad_raw = json.dumps({"ids": bad_ids, "answer": answer})
            bad_score = score_quality_output(fixture, locale, bad_raw)
            passed = good_score.deterministic_pass and not bad_score.deterministic_pass
            results.append({
                "id": f"qs-{fixture.id}-{locale}",
                "category": "quality_scoring",
                "passed": passed,
                "detail": "good passed & distractor rejected" if passed else f"good={good_score} bad={bad_score}",
            })
    return results


def _evaluate_local_only() -> tuple[bool, str]:
    task = "Design a deterministic CSV validator that preserves input files read-only."
    calls = []

    class PresetMock(_InProcessMockOllama):
        def __init__(self, model="", *, timeout, context=8192, check_cancelled=None):
            super().__init__(model)
            self.check_cancelled = check_cancelled

        def models(self):
            return MOCK_MODELS

        def generate(self, prompt, **kwargs):
            self.check_cancelled()
            calls.append((self.model, json.loads(prompt)["input"]))
            return super().generate(prompt, **kwargs)

    def reject_cloud(*_args, **_kwargs):
        raise AssertionError("Local Only attempted to initialize a cloud provider.")

    with TemporaryDirectory() as directory:
        database = Path(directory) / "preset.sqlite3"
        worker = LocalRuns(database, PresetMock, codex=reject_cloud)
        try:
            session_id = worker.start(task, None, None, workflow_version=LOCAL_ONLY_PRESET_WORKFLOW).result(timeout=10)
            if not worker.slot.acquire(timeout=10):
                raise TimeoutError("The mock Local Only workflow did not finish in time.")
            worker.slot.release()
            with open_history(database) as history:
                session = history.get(session_id)
        finally:
            worker.shutdown()

    usage = session["local_usage"]
    stages = session["steps"]
    coverage = (session.get("final_verification") or {}).get("status")
    convergence = session.get("converged_at_round")
    intake = {"task": task, "requirements": []}
    blind = calls[:2] == [("gemma4:12b", intake), ("gpt-oss:20b", intake)]
    cloud_free = session["cloud_usage"] is None and all(step["provider"] != "codex" for step in stages)
    persisted_calls = [(step["stage"], step["local_attempt_id"]) for step in stages if step["provider"] == "ollama"]
    attempts = [(attempt["stage"], attempt["id"]) for attempt in usage["attempts"] if attempt["outcome"] == "succeeded"]
    skipped = [step["skip_reason"] for step in stages if step["provider"] == "system"]
    passed = (
        session["status"] == "complete"
        and session["preset"] == "local_only"
        and blind and cloud_free
        and len(calls) == usage["recorded"] == usage["charged"] == 8
        and persisted_calls == attempts
        and len(stages) == 10 and skipped == ["no_assigned_findings", "no_accepted_findings"]
        and convergence == 2 and coverage == "covered"
        and session["final"].startswith("Standalone implementation prompt")
    )
    return passed, (
        f"status={session['status']}, checkpoints={len(stages)}, local_calls={usage['charged']}, "
        f"blind_proposals={blind}, cloud_free={cloud_free}, ledger_matches={persisted_calls == attempts}, "
        f"skips={skipped}, converged_at_round={convergence}, coverage={coverage}"
    )


def _evaluate_pipeline_cases() -> list[dict[str, Any]]:
    results = []
    requirements = [
        {
            "id": "R001",
            "original_text": "Preserve source CSV read-only.",
            "interpretation": "Never modify the input CSV file.",
            "priority": "required",
            "acceptance_criterion": "SHA-256 unchanged after execution.",
            "verification_status": "pending",
        },
        {
            "id": "R002",
            "original_text": "Optional legacy XML export.",
            "interpretation": "Explicitly excluded from V1.",
            "priority": "optional",
            "acceptance_criterion": "Not applicable.",
            "verification_status": "not_applicable",
        },
    ]

    # Case 1: Full 6-stage Master Prompt workflow (v3)
    try:
        out = run_council(
            "Build a deterministic CSV validator that preserves source files read-only.",
            _InProcessMockOllama("gemma4:12b"),
            requirements=requirements,
            workflow_version=LATEST_WORKFLOW,
        )
        ok = (
            len(out["steps"]) == 6
            and out["final_verification"]["status"] == "covered"
            and all(a["target_id"] != "R002" for a in out["final_verification"]["assessments"])
        )
        results.append({
            "id": "pipe-01-master-prompt-v3",
            "category": "pipeline_e2e",
            "passed": ok,
            "detail": f"stages={len(out['steps'])}, coverage={out['final_verification']['status']}",
        })
    except Exception as error:
        results.append({"id": "pipe-01-master-prompt-v3", "category": "pipeline_e2e", "passed": False, "detail": str(error)})

    # Case 2: Full 6-stage Problem Solving workflow (v4)
    try:
        out = run_council(
            "Compare SQLite WAL versus PostgreSQL for single-node AI deliberation logs.",
            _InProcessMockOllama("gpt-oss:20b"),
            workflow_version=PROBLEM_SOLVING_WORKFLOW,
        )
        ok = len(out["steps"]) == 6 and out["template"] == "problem_solving"
        results.append({
            "id": "pipe-02-problem-solving-v4",
            "category": "pipeline_e2e",
            "passed": ok,
            "detail": f"stages={len(out['steps'])}, template={out['template']}",
        })
    except Exception as error:
        results.append({"id": "pipe-02-problem-solving-v4", "category": "pipeline_e2e", "passed": False, "detail": str(error)})

    # Case 3: Negative control — hallucinated citation MUST fail closed before synthesis
    try:
        run_council(
            "Design a strict read-only config linter.",
            _InProcessMockOllama("mock-guardrail-fail:demo"),
            workflow_version=LATEST_WORKFLOW,
        )
        results.append({
            "id": "pipe-03-hallucination-blocked",
            "category": "pipeline_e2e",
            "passed": False,
            "detail": "expected citation_verbatim failure but pipeline completed",
        })
    except ProviderError as error:
        guardrail = classify_guardrail_error(str(error))
        ok = error.stage == "cross_examination" and guardrail == "citation_verbatim"
        results.append({
            "id": "pipe-03-hallucination-blocked",
            "category": "pipeline_e2e",
            "passed": ok,
            "detail": f"blocked at stage={error.stage} guardrail={guardrail}",
        })

    try:
        passed, detail = _evaluate_local_only()
    except Exception as error:
        passed, detail = False, str(error)
    results.append({
        "id": "pipe-04-local-only-v5",
        "category": "pipeline_e2e",
        "passed": passed,
        "detail": detail,
    })
    return results


def _evaluate_live_ollama(ollama_url: str, model: str) -> list[dict[str, Any]]:
    from observability.app import make_instrumented_ollama
    from observability.metrics import PlatformMetrics

    ollama_cls = make_instrumented_ollama(ollama_url, PlatformMetrics())
    provider = ollama_cls(model=model, timeout=120, context=8192)
    try:
        out = run_council(
            "Design a deterministic CSV validator that preserves input files read-only.",
            provider,
            workflow_version=LATEST_WORKFLOW,
        )
        ok = len(out["steps"]) == 6 and bool(out.get("final"))
        return [{
            "id": f"live-{model}",
            "category": "live_ollama",
            "passed": ok,
            "detail": f"stages={len(out['steps'])}, coverage={out.get('final_verification', {}).get('status')}",
        }]
    except ProviderError as error:
        return [{
            "id": f"live-{model}",
            "category": "live_ollama",
            "passed": False,
            "detail": f"{error.stage}: {classify_guardrail_error(str(error))} ({error})",
        }]


def run_evals(
    *,
    dataset_path: Path = DEFAULT_DATASET,
    min_guardrail_pass_rate: float = 1.0,
    min_pipeline_pass_rate: float = 1.0,
    ollama_url: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    results: list[dict[str, Any]] = []

    for case in load_golden_dataset(dataset_path):
        passed, detail = _evaluate_guardrail_case(case)
        results.append({
            "id": case["id"],
            "category": case["category"],
            "passed": passed,
            "detail": detail,
        })

    results.extend(_evaluate_quality_suite())
    results.extend(_evaluate_pipeline_cases())
    if ollama_url and model:
        results.extend(_evaluate_live_ollama(ollama_url, model))

    by_category: dict[str, dict[str, Any]] = {}
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in results:
        grouped[item["category"]].append(item)
    for category, items in sorted(grouped.items()):
        passed_count = sum(1 for item in items if item["passed"])
        total = len(items)
        by_category[category] = {
            "passed": passed_count,
            "total": total,
            "pass_rate": round(passed_count / total, 4) if total else 1.0,
        }

    guardrail_cats = ("citation_guard", "rebuttal_guard", "verification_guard", "quality_scoring")
    g_total = sum(by_category.get(c, {}).get("total", 0) for c in guardrail_cats)
    g_pass = sum(by_category.get(c, {}).get("passed", 0) for c in guardrail_cats)
    guardrail_rate = (g_pass / g_total) if g_total else 1.0

    p_total = by_category.get("pipeline_e2e", {}).get("total", 0)
    p_pass = by_category.get("pipeline_e2e", {}).get("passed", 0)
    pipeline_rate = (p_pass / p_total) if p_total else 1.0

    live_failed = any(not item["passed"] for item in results if item["category"] == "live_ollama")
    gate_passed = (
        guardrail_rate >= min_guardrail_pass_rate
        and pipeline_rate >= min_pipeline_pass_rate
        and not live_failed
    )

    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "dataset": str(dataset_path.name),
        "total": len(results),
        "passed": sum(1 for item in results if item["passed"]),
        "failed": sum(1 for item in results if not item["passed"]),
        "guardrail_pass_rate": round(guardrail_rate, 4),
        "pipeline_pass_rate": round(pipeline_rate, 4),
        "thresholds": {
            "min_guardrail_pass_rate": min_guardrail_pass_rate,
            "min_pipeline_pass_rate": min_pipeline_pass_rate,
        },
        "gate_passed": gate_passed,
        "by_category": by_category,
        "cases": results,
    }


def render_markdown_report(report: dict[str, Any]) -> str:
    status = "PASS" if report["gate_passed"] else "FAIL"
    lines = [
        f"## AI Council LLM Eval Regression Gate: **{status}**",
        "",
        f"- **Dataset:** `{report['dataset']}`",
        f"- **Total:** {report['passed']}/{report['total']} passed ({report['failed']} failed)",
        f"- **Guardrail pass rate:** {report['guardrail_pass_rate'] * 100:.1f}% (threshold: {report['thresholds']['min_guardrail_pass_rate'] * 100:.1f}%)",
        f"- **Pipeline E2E pass rate:** {report['pipeline_pass_rate'] * 100:.1f}% (threshold: {report['thresholds']['min_pipeline_pass_rate'] * 100:.1f}%)",
        "",
        "| Category | Passed | Total | Pass Rate |",
        "| --- | ---: | ---: | ---: |",
    ]
    for category, stats in report["by_category"].items():
        lines.append(
            f"| `{category}` | {stats['passed']} | {stats['total']} | {stats['pass_rate'] * 100:.1f}% |"
        )
    failures = [case for case in report["cases"] if not case["passed"]]
    if failures:
        lines.extend(["", "### Failures", ""])
        for case in failures:
            lines.append(f"- `{case['id']}` (`{case['category']}`): {case['detail']}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run AI Council guardrail and pipeline evals.")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--min-guardrail-pass-rate", type=float, default=1.0)
    parser.add_argument("--min-pipeline-pass-rate", type=float, default=1.0)
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument("--markdown-out", type=Path, default=None)
    parser.add_argument("--ollama-url", default=None, help="Optional live Ollama URL for model probing.")
    parser.add_argument("--model", default=None, help="Optional Ollama model tag when --ollama-url is set.")
    args = parser.parse_args(argv)

    report = run_evals(
        dataset_path=args.dataset,
        min_guardrail_pass_rate=args.min_guardrail_pass_rate,
        min_pipeline_pass_rate=args.min_pipeline_pass_rate,
        ollama_url=args.ollama_url,
        model=args.model,
    )
    markdown = render_markdown_report(report)
    if args.json_out is not None:
        args.json_out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if args.markdown_out is not None:
        args.markdown_out.write_text(markdown, encoding="utf-8")
    print(markdown)
    return 0 if report["gate_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
