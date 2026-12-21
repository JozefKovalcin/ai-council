# Runbook: Pipeline Stage Latency SLO

**Means:** One or more stages of the 6-stage deliberation pipeline exceeded p95 > 90s over the past 10 minutes.

**First check:**
1. Query Prometheus: `histogram_quantile(0.95, sum by (le, stage, model) (rate(ai_council_stage_duration_seconds_bucket[5m])))`
2. Check TTFT vs. decode throughput (`ai_council_ttft_seconds_bucket` and `ai_council_last_tokens_per_second`) to distinguish cold model loads from CPU offloading.
3. Confirm only one local inference workload holds the GPU lock.

**Escalate to:** Platform / GPU host owner if VRAM offloading or daemon contention persists.
