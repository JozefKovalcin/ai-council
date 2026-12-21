# Runbook: AI Council Readiness / Provider Unavailable

**Means:** Prometheus cannot scrape `ai-council:8765/metrics`, or `/readyz` is returning `503`.

**First check:**
1. `curl -sf http://127.0.0.1:8765/healthz` (process liveness) and `curl -s http://127.0.0.1:8765/readyz` (database + Ollama reachability).
2. Check container/pod status and logs (`docker compose logs ai-council mock-ollama` or `kubectl -n ai-council logs deploy/ai-council`).
3. Verify `AI_COUNCIL_OLLAMA_URL` resolves from inside the application container and the PVC/volume at `/data` is writable.

**Escalate to:** On-call infrastructure owner if `/healthz` fails continuously after restart.
