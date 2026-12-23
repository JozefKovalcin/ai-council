# AI Council — Production / AI Platform Layer

This layer packages **AI Council** as an observable, containerized, CI-gated AI platform without altering the core deliberation state machine or requiring a GPU to run the demo stack.

## Architecture

```mermaid
flowchart LR
    U[Browser / API Client] --> W["AI Council Platform ASGI Wrapper (:8765)"]
    W -->|"UI & /api/*"| F["FastAPI + SQLite (ai_council.web)"]
    W -->|"/healthz, /readyz, /metrics"| P["Prometheus (:9090)"]
    P --> G["Grafana (:3000) — Provisioned Dashboard"]
    F -->|"Local inference"| M["mock-ollama or Host Ollama (:11434)"]
    F -.->|"Optional OTLP"| O["OpenTelemetry Collector"]
```

## 1-Command Local Platform Stack

### GPU-free demo mode (default, includes `mock-ollama`)

```bash
docker compose up -d --build
```

- **AI Council UI:** http://127.0.0.1:8765
- **Readiness / Liveness:** http://127.0.0.1:8765/readyz · `/healthz`
- **Prometheus Metrics:** http://127.0.0.1:8765/metrics
- **Prometheus UI:** http://127.0.0.1:9090
- **Grafana Dashboard (anonymous viewer):** http://127.0.0.1:3000

Select **`mock-guardrail-fail:demo`** in New Session to watch the verbatim citation guardrail reject a paraphrased quote and increment `ai_council_guardrail_failures_total{guardrail="citation_verbatim"}` in Prometheus and Grafana.

### Host Ollama mode (real local GPU inference)

```bash
docker compose -f docker-compose.yml -f docker-compose.ollama.yml up -d --build
```

## AI-Specific Observability Metrics

| Metric | Type | Purpose |
| --- | --- | --- |
| `ai_council_ttft_seconds` | Histogram | Time to First Token by `provider`, `model`, `source` |
| `ai_council_tokens_per_second` / `ai_council_last_tokens_per_second` | Histogram / Gauge | Decode throughput by `provider` and `model` |
| `ai_council_stage_duration_seconds` | Histogram | Latency per provider stage and model. Local Only review rounds share the same stage label, and system skips have no provider duration. |
| `ai_council_guardrail_failures_total` / `ai_council_guardrail_failure_ratio` | Counter / Gauge | Failures by `model`, `stage`, and `guardrail` (`citation_verbatim`, `json_schema`, `duplicate_key`, etc.) |
| `ai_council_review_citation_rejections_total` | Counter | Review claims excluded for unmatched citations, by stage, provider and model. These cases are separate from failed stages. |
| `ai_council_stage_retries_total` | Counter | Local stage retry attempts (`ordinal > 1`) |
| `ai_council_routing_calls_total` / `ai_council_local_routing_ratio` | Counter / Gauge | Local Ollama vs. Cloud Codex routing ratio |
| `ai_council_tokens_total` / `ai_council_estimated_cost_usd_total` | Counter | Token counts and estimated USD cloud spend (`$0` local) |
| `ai_council_budget_utilization_ratio` | Gauge | Peak session consumption of cloud/local call limits |
| `ai_council_sessions_total` / `ai_council_findings_total` / `ai_council_requirement_coverage_total` | Gauge / Counter | Session health, finding severity, and coverage verification |
| `ai_council_http_requests_total` / `ai_council_http_request_duration_seconds` | Counter / Histogram | Bounded-label HTTP RED metrics |

Optional distributed tracing activates automatically when `OTEL_EXPORTER_OTLP_ENDPOINT` is set. Alert rules live in `observability/alerts.yml` with runbooks under `docs/runbooks/`.

## Automated LLM Evals & CI Regression Gate

```bash
python evals/run_evals.py --json-out eval-report.json --markdown-out eval-summary.md
```

Runs automatically on PRs via `.github/workflows/evals.yml` alongside Docker build, Compose validation, `kubectl kustomize`, `promtool`, and `tofu validate`. The Local Only eval checks blind input, the SQLite call ledger, convergence and coverage. The Compose smoke also starts the preset through the web API and checks metrics for both proposal models.

## Kubernetes & OpenTofu IaC

- **Kustomize:** `deploy/k8s/overlays/local` (with `mock-ollama`) and `deploy/k8s/overlays/production`. See [deploy/k8s/README.md](../deploy/k8s/README.md) for the SQLite single-writer constraint and horizontal-scaling architecture.
- **OpenTofu:** `infra/opentofu/` provisions a `restricted` namespace, `ResourceQuota`, `LimitRange`, `NetworkPolicy` (cloud egress off by default), budget `ConfigMap`, and optional `kube-prometheus-stack` Helm release.
