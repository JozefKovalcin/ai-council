<p align="center">
  <img src="docs/assets/banner.svg" alt="AI Council — Local-first deterministic multi-agent deliberation workbench" width="100%" />
</p>

# AI Council

[![CI](https://github.com/JozefKovalcin/ai-council/actions/workflows/ci.yml/badge.svg)](https://github.com/JozefKovalcin/ai-council/actions/workflows/ci.yml)
[![Platform & Evals](https://github.com/JozefKovalcin/ai-council/actions/workflows/evals.yml/badge.svg)](https://github.com/JozefKovalcin/ai-council/actions/workflows/evals.yml)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-127.0.0.1-009688?logo=fastapi&logoColor=white)
![React 19](https://img.shields.io/badge/React_19-TypeScript-61DAFB?logo=react&logoColor=0B132B)
![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)

**AI Council** is a local-first deliberation engine and web workspace for turning complex engineering tasks into verified implementation prompts and structured reviews. Instead of trusting a single unverified model pass, AI Council orchestrates **independent proposals, schema-validated cross-examination, author rebuttal, targeted revision, synthesis, and requirement coverage verification** across local **Ollama** models and optional subscription-authenticated cloud CLIs (**Codex `0.172.0`/`0.177.4`** live verified, **Gemini CLI `0.74.1`** for Google Cloud/Enterprise accounts, and optional **Claude** / **Kimi** CLI adapters — zero API keys required).

<p align="center">
  <img src="docs/assets/session-detail.png" alt="AI Council Swiss workbench session detail showing CouncilLogo navigation, 6-stage deliberation pipeline stepper, final prompt export, 3x2 deliberation provenance, review findings with highlighted spans, and right-side coverage inspector" width="100%" />
</p>

<p align="center">
  <img src="docs/assets/new-session-dark.png" alt="AI Council Neutral Graphite dark-mode New session workspace with workflow templates, model selection, Main Brain, and paid council members" width="100%" />
</p>

---

## Key Engineering Highlights

- **Forensic Swiss Engineering Workbench UI:** Persistent **Warm Paper** (Light) / **Neutral Graphite** (Dark) theme toggle, custom `CouncilLogo` & monochrome SVG icon set (`favicon.svg`), collapsible sticky **Session Index**, interactive **6-stage Deliberation Pipeline Stepper**, **3×2 Deliberation Provenance** grid, sticky **Coverage Inspector**, and CSP-compliant rendering with zero `dangerouslySetInnerHTML` sinks (strictly attribute-less `<mark>...</mark>` highlights in Review findings rendered as React nodes).
- **Deterministic SQLite v14 State Machine:** Every completed stage commits immediately to `.council-local/council.sqlite3`. Supports pause, resume, cancel, completed-stage reruns with dependency invalidation, failed-agent replacement, and strict fail-closed cloud attempt accounting.
- **Anti-Hallucination Citation Guards:** Cross-examination findings, rebuttals, and final coverage assessments are validated against strict JSON schemas, reject duplicate JSON keys, and require **contiguous verbatim quotes** from the task or proposals before a checkpoint is accepted.
- **Versioned Requirements & SHA-256 File Evidence:** Author or extract requirements (`R001`, `R002`, ...) with immutable revisions, stale-stage detection, revision diffs, and project-local file evidence backed by full-file SHA-256 drift checks.
- **Multi-Provider Main Brain & Paid Council Members:** Runs local-only against loopback Ollama by default. Optionally select **Codex**, **Claude**, **Gemini**, or **Kimi** as **Main Brain** or add subscription CLIs as `proposer` / `reviewer` council members through an allowlisted environment (no API keys) with exact-payload 120-second browser approvals.
- **7 Workflow Templates, 5 Built-In Presets & Custom Workflow Editor:** Covers `Master Prompt Engineering`, `General Problem Solving`, `Prompt Improvement`, `Architecture Design`, `Implementation Planning`, `Code Review`, and `Research and Analysis`, plus executable `Local Only`, `Quick`, `Balanced`, `Deep`, `Technical`, and `Custom` DAG recipes (`#workflows`) with Kahn cycle and budget validation.
- **Pinned Agent Manager Runtime Wiring:** Versioned role catalog (`#agents`) pins each new session's revision and applies customized role instructions, models, timeouts, retries, and generation settings directly to matching runtime stages (while preserving existing sessions and `Local Only`'s zero-cloud guarantee).
- **Hardware-Aware Capacity & Opt-In Fallback:** Measures RX 9070 XT reference baselines against installed disk-size estimates, warns on CPU offload, detects Ollama OOM, and supports strictly opt-in smaller-model fallback keeping the full configured context.
- **Blinded A–E Benchmarking & Redacted Diagnostics:** Sidecar SQLite store (`*.benchmarks.sqlite3`) powers reproducible A–E comparisons (`#benchmarks`) with blinded human review, deterministic `quality-v1` scoring, and explicit reveal. Diagnostics (`#diagnostics`) exposes redacted security posture, provider health, schema version, and host hardware.
- **Loopback Security Hardening & AI Platform Stack:** Universal same-origin / `Sec-Fetch-Site` enforcement on every `/api/*` route, CSP/CORP/`nosniff`/`no-referrer` headers, plain-text React rendering (zero XSS sinks), plus Docker Compose (`mock-ollama`, Prometheus, Grafana), OpenTelemetry tracing, an automated PR evals CI gate, Kubernetes Kustomize overlays, and an OpenTofu IaC module.

---

## Deliberation Workflow

```mermaid
flowchart LR
    A["1. Intake, Requirements (R001..R00N) & Pinned Agent Catalog"] --> B["2. Independent Proposals (Ollama + Optional Cloud Proposers)"]
    B --> C["3. Cross-Examination (JSON Schema & Verbatim Quote Check)"]
    C --> D["4. Proposer Rebuttal & Targeted Revision"]
    D --> E["5. Main Brain Synthesis (Ollama / Codex / Claude / Gemini / Kimi)"]
    E --> F["6. Coverage Verification, SHA-256 Evidence & Export"]
```

## Local-First Architecture & Security Boundaries

```mermaid
flowchart TB
    UI["React 19 Web Workspace (127.0.0.1:8765)"] -->|"Same-Origin + CSP + Bounded JSON / SSE"| API["FastAPI Server & Workload Lock"]
    API --> DB["SQLite v14 (council.sqlite3) + Sidecar DBs (*.benchmarks / *.model-settings)"]
    API --> OLL["Local Ollama (127.0.0.1:11434) — Capacity Check & Opt-In Fallback"]
    API --> GATE["Per-Request Cloud Consent Gate (Exact Payload, 120s TTL, Ledger)"]
    GATE -->|"Allowlisted Env (No API Keys) · Empty Temp Dir · Stdin · No Tools"| CLIS["Subscription CLIs (Codex / Gemini / Claude / Kimi)"]
```

---

## Quickstart: Web Workspace

Requires **Python 3.12+** (`0` dependencies for the CLI; FastAPI + Uvicorn for the web server), **Node.js 20.19+ / 22.12+**, and a running local **Ollama** daemon.

```powershell
python -m venv .venv
python -m pip --python .venv install -r requirements-web.txt
npm --prefix web ci
npm --prefix web run build
.\.venv\Scripts\python.exe -m ai_council.web
```

Open **`http://127.0.0.1:8765/`** in your browser.

### Workspace Pages

| Route | Page | What You Can Do |
| --- | --- | --- |
| `#dashboard` | **Dashboard** | Track active runs, failed sessions, drafts awaiting review, and recent completions. |
| `#new` | **New session** | Enter a task (up to 3,000 UTF-8 bytes), pick a template, Ollama model, context (`8,192`/`16,384`), opt-in fallback, **Main Brain**, paid council members, or preview built-in presets. |
| `#workflows` | **Workflow Editor** | Build, validate, preview, and run custom DAG workflows (`preset: "custom"`) with explicit call/time limits and cycle checking. |
| `#session/<id>` | **Session detail** | Inspect the interactive **6-stage Pipeline Stepper**, **3×2 Deliberation Provenance** grid, sticky **Coverage Inspector**, **Overview / Deliberation / Requirements / Evidence** tabs, live SSE output, **Pause** / **Resume** / **Cancel**, pinned `Agent catalog r<N>`, review findings/rebuttals, **Preview stage rerun**, **Replace failed agent**, copy prompt, and export (`md`/`txt`/`json`). |
| `#context` | **Project context** | Browse local files, exclude secrets automatically, preview diffs/prompts, and save frozen snapshots (explicitly flagged before hybrid cloud use). |
| `#models` | **Models** | Inspect installed local models, host RAM/VRAM, 8K/16K capacity status (measured RX 9070 XT vs. estimates), smoke-test settings, and confirmed pull/remove/unload actions. |
| `#agents` | **Agents** | Edit, duplicate, and import/export revisioned role catalogs whose customized instructions, models, timeouts, retries, and generation options apply directly to new sessions. |
| `#benchmarks` | **Benchmarking** | Run reproducible **A–E comparisons** on 12 bilingual (`en`/`sk`) `quality-v1` fixtures with blinded human review, deterministic ID checks, and reveal metrics. |
| `#diagnostics` | **Diagnostics** | Inspect redacted security boundaries, provider discovery/versions, SQLite schema version, installed/resident models, and host hardware. |

### Workflow Editor (`#workflows`)

<p align="center">
  <img src="docs/assets/workflow-editor.png" alt="AI Council Workflow Editor showing starter presets, limits, agent slot table, and compiled DAG validation" width="100%" />
</p>

### Blinded A–E Benchmarking (`#benchmarks`)

<p align="center">
  <img src="docs/assets/benchmarking.png" alt="AI Council Benchmarking page showing the A-E arm status matrix, pending cloud authorization badges, rubric criteria, and human evaluation controls" width="100%" />
</p>

### Workflow Templates & Built-In Presets

| Workflow Templates (CLI / UI / Export) | Built-In Executable Presets |
| --- | --- |
| `master_prompt` — Master Prompt Engineering | `local_only` (v5) — zero cloud calls, up to 10 local calls (`8K`/`16K`) |
| `problem_solving` — General Problem Solving | `quick` (v6) — 1 review round, 1 cloud synthesis (`8K`) |
| `prompt_improvement` — Prompt Improvement | `balanced` (v8) — 2 review rounds with cloud synthesis (`8K`) |
| `architecture_design` — Architecture Design | `deep` (v9) — adds independent `evidence-verifier` stage (`8K`) |
| `implementation_planning` — Implementation Planning | `technical` (v10) — prioritizes technical review (`8K`) |
| `code_review` — Code Review (read-only findings) | `custom` (v11) — user-defined DAG from `#workflows` |
| `research_analysis` — Research and Analysis | All hybrid presets support overriding **Preset main brain** |

### Provider Support & Consent Status

| Provider | Mode | Status on Reference Host | Notes |
| --- | --- | --- | --- |
| **Ollama** | Local (`127.0.0.1:11434`) | **Live verified** (`0.40.21`) | Default for all stages; single sequential workload lock across CLI & web. |
| **Codex CLI** | Subscription (ChatGPT) | **Live verified** (`0.172.0` & `0.177.4`) | Reviewed `gpt-6.2-sol` policy with disabled tools; `AI_COUNCIL_CODEX_OK` (`3.468 s`) and Arm A **PASS** (`4.634 s`). |
| **Gemini CLI** | Subscription (Google) | Installed (`0.74.1`) | Requires Google Cloud / Enterprise account with `GOOGLE_CLOUD_PROJECT`; individual accounts were sunset upstream by Google. |
| **Claude CLI** | Subscription (Claude Code) | Offline-tested only | Adapter implemented and tested with fixtures; awaiting local CLI / subscription. |
| **Kimi CLI** | Subscription (Kimi) | Offline-tested only | Adapter implemented and tested with fixtures; awaiting local CLI / subscription. |

In hybrid browser runs, every cloud call pauses to show the exact JSON payload, destination, provider, and model. Select **Approve and send to \<Provider\>** only for the payload you want to send (approvals expire after 120 seconds). No failed cloud call ever retries automatically or falls back to a paid API.

---

## Production Platform Stack (Docker, Observability, Evals, K8s, OpenTofu)

Launch the full GPU-free observability stack in one command (`mock-ollama` + `ai-council` + Prometheus + Grafana):

```bash
docker compose up -d --build
```

- **AI Council UI:** `http://127.0.0.1:8765` (health probes: `/healthz`, `/readyz`; metrics: `/metrics`)
- **Prometheus:** `http://127.0.0.1:9090` (scrapes `ai-council:8765/metrics` + SLO alert rules)
- **Grafana:** `http://127.0.0.1:3000` (anonymous viewer lands on **AI Council — AI Platform Observability**)
- Select **`mock-guardrail-fail:demo`** in **New session** to watch the verbatim citation guardrail reject a paraphrased quote and increment `ai_council_guardrail_failures_total{guardrail="citation_verbatim"}`.

Connect the containerized app to a real local **Ollama** daemon instead of `mock-ollama`:

```bash
docker compose -f docker-compose.yml -f docker-compose.ollama.yml up -d --build
```

Run the automated LLM guardrail and pipeline regression gate offline:

```bash
python evals/run_evals.py --json-out eval-report.json --markdown-out eval-summary.md
```

---

## CLI Usage

### 1. Discover Local Models & Cloud Providers
```powershell
python -m ai_council models
python -m ai_council providers
```

### 2. Run a Local or Specialized Council
```powershell
python -m ai_council run --model 'gemma4:12b' 'Design a deterministic CSV validator for inventory imports.'
python -m ai_council run --template architecture_design --model 'gemma4:12b' 'Compare queue vs RPC boundaries.'
```
- Uses `8,192` tokens by default; pass `--context 16384` for larger prompts on capable hardware.
- Pass `--json` for structured output (or `-` to read the task from `stdin`).

### 3. Review & Version Requirements Before Running
```powershell
$draft = python -m ai_council prepare --model 'gemma4:12b' 'Export a UTF-8 CSV without changing the source.' | ConvertFrom-Json
$reviewed = python -m ai_council revise $draft.id --revision $draft.registry.revision `
  --requirement-id R001 --acceptance-criterion 'The output parses as valid UTF-8 CSV.' | ConvertFrom-Json
python -m ai_council run --session-id $reviewed.id --revision $reviewed.registry.revision --json
```

### 4. Record SHA-256 Local File Evidence
```powershell
$proof = python -m ai_council evidence add $sessionId --revision $revision `
  --requirement-id R001 --file ai_council/workflow.py --start-line 1 --end-line 45 | ConvertFrom-Json
python -m ai_council evidence verify $sessionId --revision $revision `
  --requirement-id R001 --status verified --evidence $proof.id `
  --note 'Verified implementation against acceptance criterion.'
python -m ai_council evidence list $sessionId --revision $revision
```
If the referenced file changes on disk, `list` and `show` automatically downgrade effective status to `unresolved` while preserving the audit history.

### 5. Run a Hybrid or Multi-Provider Council
```powershell
codex login status
python -m ai_council run --model 'gemma4:12b' --allow-cloud `
  --codex-model 'gpt-6.2-sol' --codex-effort low --json `
  'Design a deterministic CSV validator for inventory imports.' > council-run.json

# Or choose a Main Brain and add a cloud council member:
python -m ai_council run --model 'gemma4:12b' --allow-cloud `
  --main-brain-provider codex --council-member gemini:gemini-2.5-pro:reviewer `
  'Review this distributed lock design.'
```

### 6. Inspect History & Resume Interrupted Sessions
```powershell
python -m ai_council history
python -m ai_council show <session-id>
python -m ai_council resume <session-id> --json
```

---

## Hardware Benchmarking (AMD Radeon RX 9070 XT)

Sequential model benchmark runner and Windows GPU/VRAM telemetry wrapper tested across `gemma4:12b`, `gpt-oss:20b`, `qwen3.8:27b`, `mimo-v2.6:9b`, and `qwen3.5:9b` under native ROCm 7.1:

```powershell
python -m ai_council benchmark --model 'gemma4:12b' --model 'qwen3.5:9b'
.\scripts\measure-benchmark.ps1 -Model 'gemma4:12b','qwen3.5:9b'
```

See [docs/BENCHMARKS.md](docs/BENCHMARKS.md) for measured throughput, cold/warm repeats, RX 9070 XT RAM/VRAM peaks, and the live Codex `0.177.4` Arm A baseline vs. local models.

---

## Testing & Verification

| Check | Command | Current Result |
| --- | --- | --- |
| Core unit suite | `.\.venv\Scripts\python.exe -m unittest discover -s tests -q` | **248 OK** (2 skipped: PS7 / POSIX) |
| Web API & security suite | `.\.venv\Scripts\python.exe -m unittest discover -s tests/web -q` | **74 OK** |
| Platform & manifest suite | `.\.venv\Scripts\python.exe -m unittest discover -s tests/platform -q` | **18 OK** |
| LLM eval regression gate | `.\.venv\Scripts\python.exe evals/run_evals.py` | **46/46 PASS (100%)** |
| Frontend typecheck & build | `npm --prefix web run build` | **exit 0** (`tsc --noEmit` + Vite) |
| Chrome Playwright E2E | See PowerShell 5.1 command in [docs/TESTING.md](docs/TESTING.md) | **28/28 PASS** |

---

## Documentation

| Document | Scope |
| --- | --- |
| [docs/USER_GUIDE.md](docs/USER_GUIDE.md) | Full web workspace and CLI walkthrough |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | SQLite schema, migrations, state machine, and grounding invariants |
| [docs/PROVIDERS.md](docs/PROVIDERS.md) | Ollama, Codex (`0.172.0`/`0.177.4`), Gemini (`0.74.1`), Claude, Kimi, and T17 App Server notes |
| [docs/SECURITY.md](docs/SECURITY.md) & [SECURITY.md](SECURITY.md) | Threat model, loopback/origin guards, allowlisted CLI env, and vulnerability reporting |
| [docs/BENCHMARKS.md](docs/BENCHMARKS.md) | RX 9070 XT measured throughput, VRAM/RAM peaks, quality matrix, and Arm A baseline |
| [docs/HARDWARE_COMPATIBILITY.md](docs/HARDWARE_COMPATIBILITY.md) | Windows 11 ROCm / Vulkan backend compatibility notes |
| [docs/TESTING.md](docs/TESTING.md) | Offline vs. live test separation and PowerShell 5.1 reproduction commands |
| [docs/PLATFORM.md](docs/PLATFORM.md) | Docker Compose, Prometheus/Grafana metrics, and OpenTelemetry tracing |
| [docs/KNOWN_LIMITATIONS.md](docs/KNOWN_LIMITATIONS.md) | Honest inventory of upstream restrictions, disabled adapters, and pending checks |
| [evals/README.md](evals/README.md) · [deploy/k8s/README.md](deploy/k8s/README.md) · [infra/opentofu/README.md](infra/opentofu/README.md) | Eval regression gate, Kubernetes Kustomize overlays, and OpenTofu module |

---

## License

Released under the [MIT License](LICENSE).
