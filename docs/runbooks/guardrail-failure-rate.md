# Runbook: High Guardrail Failure Rate

**Means:** A model is repeatedly failing deterministic output validation (`citation_verbatim`, `json_schema`, `duplicate_key`, or `unknown_requirement`).

**First check:**
1. Query Prometheus: `sum by (model, stage, guardrail) (ai_council_guardrail_failures_total)`
2. Inspect structured logs for `event="ollama_generation_failed"` filtered by `model`.
3. Re-run `python evals/run_evals.py --ollama-url <url> --model <model>` to isolate prompt regression vs. model drift.

**Escalate to:** AI Council maintainer if the model fails after confirming unchanged prompt templates.
