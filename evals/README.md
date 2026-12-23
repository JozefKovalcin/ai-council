# Automated LLM Evals & CI Regression Gate

`evals/` verifies AI Council's deterministic reliability guardrails and pipeline behavior on every pull request without requiring a GPU or cloud API key.

## What is evaluated

1. **`golden_dataset.jsonl` (18 bilingual EN/SK cases):**
   - `citation_guard`: exact verbatim quotes, paraphrasing rejection, punctuation drift, unknown requirement IDs, duplicate JSON keys, oversized finding lists, unexpected keys.
   - `rebuttal_guard`: accept/reject decisions, missing finding responses, fabricated quotes, quotes with `source="none"`.
   - `verification_guard`: exact synthesis quote backing, quote-less coverage rejection, fabricated quotes, missing target IDs, and `not_applicable` exclusion handling.
2. **Bundled `quality-v1` suite (24 EN/SK sanity checks):** confirms every bundled fixture accepts its expected IDs and rejects distractors via `score_quality_output`.
3. **End-to-end pipelines (4 cases):** Master Prompt v3, Problem Solving v4, Local Only v5, and a negative control verifying `mock-guardrail-fail:demo` is halted at `cross_examination` with `citation_verbatim`. The Local Only case uses the worker and a temporary SQLite store to check blind proposals, the local attempt ledger, convergence, and final coverage with zero cloud calls.

## Usage

```bash
# Default deterministic CI gate
python evals/run_evals.py --json-out eval-report.json --markdown-out eval-summary.md

# Optional live probe against a local Ollama daemon
python evals/run_evals.py --ollama-url http://127.0.0.1:11434 --model gemma4:12b
```
