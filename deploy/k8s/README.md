# Kubernetes Manifests (Kustomize)

## Overlays

- **`overlays/local`**: Standalone GPU-free deployment including `mock-ollama` on `kind` or local clusters.
- **`overlays/production`**: Targets an external Ollama service (`ollama.ai-inference.svc.cluster.local:11434`) with production resource limits.

```bash
kubectl kustomize deploy/k8s/overlays/local
kubectl kustomize deploy/k8s/overlays/production
kubectl apply -k deploy/k8s/overlays/local
```

## Scaling Architecture: SQLite Today vs. Distributed Target

Because AI Council uses local single-writer **SQLite** and a cross-process workload lock to guarantee deterministic checkpoint ordering and safe crash recovery, the Deployment intentionally pins:

- `replicas: 1`
- `strategy.type: Recreate`
- `PersistentVolumeClaim` with `ReadWriteOnce`

To scale horizontally beyond one replica:

1. **API tier (stateless, N replicas):** FastAPI serves UI, session reads, SSE streaming, `/healthz`, `/readyz`, and `/metrics`.
2. **Database:** Migrate SQLite schema v10 tables (`sessions`, `steps`, `requirement_versions`, `cloud_attempts`, `local_attempts`, `workflow_events`) to **PostgreSQL**.
3. **Job queue & worker pool:** Move workflow execution onto a dedicated GPU worker Deployment consuming jobs from **Redis / NATS**, preserving single-model GPU residency per worker.
4. **Telemetry:** Push OTel spans and scrape Prometheus metrics across API and worker pods using `OTEL_EXPORTER_OTLP_ENDPOINT` and `prometheus.io/*` annotations.
