# OpenTofu / Terraform Module

Provisions a hardened Kubernetes namespace for AI Council with:

- Pod Security Standards (`restricted`)
- `ResourceQuota` and `LimitRange` guardrails
- Platform `ConfigMap` (`AI_COUNCIL_OLLAMA_URL`, `AI_COUNCIL_MAX_CLOUD_CALLS`, `OTEL_EXPORTER_OTLP_ENDPOINT`)
- Optional sensitive OTLP auth `Secret`
- `NetworkPolicy` blocking cloud HTTPS egress unless `enable_cloud_codex = true`
- Optional lightweight `kube-prometheus-stack` Helm release

Zero cloud GPU billing required: validates completely offline and deploys cleanly to local `kind` clusters.

```bash
cd infra/opentofu
tofu init -backend=false
tofu fmt -check -recursive
tofu validate
```
