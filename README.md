# AI Council

[![CI](https://github.com/JozefKovalcin/ai-council/actions/workflows/ci.yml/badge.svg)](https://github.com/JozefKovalcin/ai-council/actions/workflows/ci.yml)
[![Platform & Evals](https://github.com/JozefKovalcin/ai-council/actions/workflows/evals.yml/badge.svg)](https://github.com/JozefKovalcin/ai-council/actions/workflows/evals.yml)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-127.0.0.1-009688?logo=fastapi&logoColor=white)
![React 19](https://img.shields.io/badge/React_19-TypeScript-61DAFB?logo=react&logoColor=0B132B)
![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)

**AI Council** is a local-first deliberation engine and web workspace for turning complex engineering tasks into verified implementation prompts and structured reviews. It orchestrates **independent proposals, schema-validated cross-examination, author rebuttal, targeted revision, synthesis, and requirement coverage verification** across local **Ollama** models and optional subscription-authenticated cloud CLIs (**Codex `0.172.0`/`0.177.4`**, **Gemini CLI `0.74.1`**, and optional **Claude** / **Kimi** CLIs — zero API keys required).

<p align="center">
  <img src="docs/assets/session-detail.png" alt="AI Council session detail showing synthesized prompt, requirement coverage, and saved stages" width="100%" />
</p>

<p align="center">
  <img src="docs/assets/new-session-dark.png" alt="AI Council dark-mode New Local Session workspace" width="100%" />
</p>

---

## Key Engineering Highlights

- **Deterministic 6-Stage Deliberation State Machine:** Every completed stage commits immediately to local SQLite (`.council-local/council.sqlite3`). Pause and recovery reuse valid checkpoints. Unmatched cloud attempts block automatic redispatch.
- **Anti-Hallucination Citation Guards:** Cross-examination findings, rebuttals, and final coverage assessments are validated against strict JSON schemas, reject duplicate JSON keys, and require **contiguous verbatim quotes** from the task or proposals before a checkpoint is accepted.
- **Versioned Requirements & SHA-256 File Evidence:** Extract or author structured requirements (`R001`, `R002`, ...) with immutable revisions, stale-stage detection, and project-local file evidence backed by full-file SHA-256 drift checks.
- **Local and multi-provider cloud routing:** Runs locally against loopback Ollama by default. Optionally choose **Codex**, **Claude**, **Gemini**, or **Kimi** as **Main Brain** or add paid subscription CLIs as council members (no API keys; allowlisted CLI environment). Hybrid use requires `--allow-cloud` in the CLI or approval of each exact payload in the browser, backed by the durable SQLite dispatch ledger and isolated read-only/text-only execution.
- **All 7 workflow templates, executable presets & Workflow Editor:** Covers `Master Prompt Engineering`, `General Problem Solving`, `Prompt Improvement`, `Architecture Design`, `Implementation Planning`, `Code Review`, and `Research and Analysis`, plus `Local Only`, `Quick`, `Balanced`, `Deep`, `Technical`, and `Custom` DAG workflows (`#workflows`).
- **Loopback Web Workspace with Benchmarking & Diagnostics:** Built with FastAPI, React 19, TypeScript, and Tailwind CSS v4. Includes **Benchmarking** (`#benchmarks`) for reproducible A–E blinded human evaluation, **Diagnostics** (`#diagnostics`) for redacted health and security posture, live SSE streaming, and safe checkpoint cancellation.
- **Production AI Platform Layer:** Ships a multi-stage `Dockerfile` and 1-command `docker-compose.yml` (`mock-ollama` + `ai-council` + Prometheus + Grafana), AI-specific `/metrics` (TTFT, tokens/s, 6-stage pipeline latency, guardrail failure rates, local/cloud routing ratio, estimated USD cost, budget utilization, HTTP RED) with optional OpenTelemetry tracing, an automated PR LLM evals regression gate (`.github/workflows/evals.yml`), hardened Kubernetes Kustomize overlays, and an OpenTofu IaC module.

---

## Deliberation Workflow

```mermaid
flowchart LR
    A["1. Intake & Requirements (R001..R00N)"] --> B["2. Independent Proposals (Ollama / Codex)"]
    B --> C["3. Cross-Examination (Verbatim Quote Check)"]
    C --> D["4. Proposer Rebuttal & Revision"]
    D --> E["5. Master Prompt Synthesis"]
    E --> F["6. Coverage Verification & SHA-256 Evidence"]
```

For deep details on SQLite schema migrations, grounding invariants, and concurrency controls, see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/USER_GUIDE.md](docs/USER_GUIDE.md), [docs/PROVIDERS.md](docs/PROVIDERS.md), [docs/SECURITY.md](docs/SECURITY.md), [docs/TESTING.md](docs/TESTING.md), [docs/KNOWN_LIMITATIONS.md](docs/KNOWN_LIMITATIONS.md), and [SECURITY.md](SECURITY.md).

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

Open **`http://127.0.0.1:8765/`** in your browser:
- Select **New session**, enter a task (up to 3,000 UTF-8 bytes), choose an installed Ollama model and context window (`8,192` or `16,384` tokens), and click **Start local council**.
- In **New session → Explore workflow presets**, preview a plan's stages, models and call limits. To run **Local Only**, install `gemma4:12b` and `gpt-oss:20b` in Ollama, then preview the preset and enter its task. The run allows up to two review rounds and 10 local calls, uses a 20-minute window including pauses, and resumes from Session History.
- Watch live stage progress and provisional streamed output. **Cancel session** stops the current browser run at the next provider packet or request boundary and preserves earlier checkpoints. If Ollama is silent, its request timeout bounds the wait.
- **Pause session** stops after a saved stage or before an unapproved Codex call. Open the paused session and choose **Resume session**. Outstanding Codex calls require new approval.
- Use **Prepare requirements** to review and edit a draft before approving its revision. The **Evidence** view records human decisions, fingerprinted source references and classified claims.
- In **Requirements**, use **Compare with** to see additions, removals and changed fields between saved revisions. In the session overview, selecting a requirement ID from a review finding opens the revision used by that run and focuses the cited requirement.
- **Project context** previews selected local files, directories, Git diffs and pasted prompts. Save the preview and select the snapshot on the session form. Hybrid runs require a snapshot explicitly made eligible for Codex previews, then ask for approval of each actual request.
- **Models** shows the local provider connection, installed models, host information and local smoke-test settings. **Agents** manages a versioned catalog whose customized role instructions, models, timeouts, retries, and generation settings are pinned to each new session and applied directly to matching runtime stages (while preserving existing sessions and `Local Only`'s zero-cloud boundary).
- Browse the 50 most recent sessions, search tasks, inspect individual stage checkpoints and final coverage assessments, or copy the synthesized implementation prompt.
- **Quick** runs two independent Ollama proposals and one review round at 8,192 context tokens. Review the exact payload before its single Codex synthesis request. Ollama verifies the saved synthesis.
- **Local Only** defaults to 8,192 context tokens. Select 16,384 before previewing and starting a new preset for longer inputs. The selected context is fixed for that session and its rerun.
- Open **Dashboard** to find active sessions, failures that need attention, drafts to review, and recent completions. Select a session to open its saved details.
- In a completed **Local Only** session, open **Preview stage rerun**, select a saved stage, and review which results will be regenerated or reused. Select **Save rerun draft**, then **Start rerun** to create a new execution revision under the same session ID. Each revision uses the remaining calls in the shared Ollama budget. After it completes, use **Compare execution outputs** to view an earlier execution alongside the current output and download the saved result.
- After a recorded failure in the original **Local Only** execution, open **Replace failed agent** and choose a different installed Ollama model. The successor reuses eligible saved stages and applies the replacement from the failed stage onward for that agent. It uses the same session call budget.
- Open a completed session and use **Export session** to download Markdown, plain text, or JSON. The report includes the saved stages, requirements revisions, findings, coverage, evidence references, and recorded usage. **Copy prompt** copies the final prompt by itself.

- **Benchmarking (`#benchmarks`):** Create reproducible **A–E comparisons** on the 12 bilingual (`en`/`sk`) `quality-v1` fixtures, run local-only **Arm E**, keep cloud arms A–D visibly `pending authorization`, score outputs deterministically, evaluate **blinded candidates** with human ratings/notes/preferred choice, and click **Reveal models & metrics** to inspect arm identities, latency, call counts, and limitations.
- **Diagnostics (`#diagnostics`):** Inspect redacted runtime health, security boundaries, discovery/versions for all 5 providers, SQLite schema version, active/recent sessions, installed/resident models, and host hardware.

For a hybrid run, sign in to the installed Codex CLI (`0.172.0` or `0.177.4` with ChatGPT — live verified) or Gemini CLI (`0.74.1` — requires a Google Cloud / Enterprise account with `GOOGLE_CLOUD_PROJECT`; individual accounts were sunset upstream by Google) and choose your **Main Brain** or optional council members. The browser pauses at each cloud stage and displays the exact JSON for that request, destination, provider, and model. Select **Approve and send to \<Provider\>** only for the payload you want to send. Approvals expire after two minutes. Cancelling leaves completed stages available. A request already sent can finish before the session stops.

---

## Production Platform Stack (Docker, Observability, Evals, K8s, OpenTofu)

Launch the full GPU-free observability stack in one command (`mock-ollama` + `ai-council` + Prometheus + Grafana):

```bash
docker compose up -d --build
```

- **AI Council UI:** `http://127.0.0.1:8765` (health probes: `/healthz`, `/readyz`; metrics: `/metrics`)
- **Prometheus:** `http://127.0.0.1:9090` (scrapes `ai-council:8765/metrics` + SLO alert rules)
- **Grafana:** `http://127.0.0.1:3000` (anonymous viewer lands on the provisioned **AI Council — AI Platform Observability** dashboard)
- Select **`mock-guardrail-fail:demo`** in **New session** to watch the verbatim citation guardrail reject a paraphrased quote and increment `ai_council_guardrail_failures_total{guardrail="citation_verbatim"}`.

To connect the containerized app to a real local **Ollama** daemon instead of `mock-ollama`:

```bash
docker compose -f docker-compose.yml -f docker-compose.ollama.yml up -d --build
```

Run the automated LLM guardrail and pipeline regression gate offline:

```bash
python evals/run_evals.py --json-out eval-report.json --markdown-out eval-summary.md
```

- Platform architecture & metrics reference: [docs/PLATFORM.md](docs/PLATFORM.md)
- LLM evals dataset & CI gate: [evals/README.md](evals/README.md)
- Kubernetes Kustomize overlays & scaling design: [deploy/k8s/README.md](deploy/k8s/README.md)
- OpenTofu namespace/quota/observability module: [infra/opentofu/README.md](infra/opentofu/README.md)

---

## CLI Usage

### 1. Run a Local Council
```powershell
python -m ai_council models
python -m ai_council run --model 'gemma4:12b' 'Design a deterministic CSV validator for inventory imports.'
python -m ai_council run --template problem_solving --model 'gemma4:12b' 'Compare two rollout strategies for a local CSV validator.'
```
- Uses sequential local inference at `8,192` tokens by default; pass `--context 16384` on capable hardware for larger prompts.
- Pass `--json` to emit the full structured transcript, findings, rebuttal decisions, coverage report, and token/timing metrics (or `-` to read the task from `stdin`).

### 2. Review & Version Requirements Before Running
Extract candidate requirements with Ollama (or pass `--requirement` manually), refine acceptance criteria, and execute against a pinned revision snapshot:

```powershell
$draft = python -m ai_council prepare --model 'gemma4:12b' 'Export a UTF-8 CSV without changing the source.' | ConvertFrom-Json
$reviewed = python -m ai_council revise $draft.id --revision $draft.registry.revision `
  --requirement-id R001 --acceptance-criterion 'The output parses as valid UTF-8 CSV.' | ConvertFrom-Json
python -m ai_council run --session-id $reviewed.id --revision $reviewed.registry.revision --json
```
`revise` also supports `--interpretation`, `--priority`, `--status pending|not_applicable`, and `--add`. Later edits create a new revision and automatically flag checkpoints from older revisions as stale.

### 3. Record SHA-256 Local File Evidence
Attach project-relative UTF-8 file and line-range proof to a requirement without sending file contents to any LLM:

```powershell
$proof = python -m ai_council evidence add $sessionId --revision $revision `
  --requirement-id R001 --file ai_council/workflow.py --start-line 1 --end-line 45 | ConvertFrom-Json
python -m ai_council evidence verify $sessionId --revision $revision `
  --requirement-id R001 --status verified --evidence $proof.id `
  --note 'Verified implementation against acceptance criterion.'
python -m ai_council evidence list $sessionId --revision $revision
```
If the referenced file changes on disk, `list` and `show` automatically downgrade effective status to `unresolved` while preserving the audit history.

### 4. Run a Hybrid Council (Ollama + Codex)
With the official Codex CLI authenticated via ChatGPT, `--allow-cloud` authorizes up to **two** cloud calls (one independent proposal and one final synthesis) after previewing each outbound payload on `stderr`:

```powershell
codex login status
python -m ai_council run --model 'gemma4:12b' --allow-cloud `
  --codex-model 'gpt-6.2-sol' --codex-effort low --json `
  'Design a deterministic CSV validator for inventory imports.' > council-run.json
```

### 5. Inspect History & Resume Interrupted Sessions
```powershell
python -m ai_council history
python -m ai_council show <session-id>
python -m ai_council resume <session-id> --json
```
`resume` reuses all valid checkpoints from SQLite. Workflow v3 hybrid sessions that already saved synthesis complete final coverage verification locally using Ollama alone.

---

## Hardware Benchmarking (AMD Radeon RX 9070 XT)

AI Council includes a sequential model benchmark runner and a Windows GPU/VRAM telemetry wrapper tested across `gemma4:12b`, `gpt-oss:20b`, `qwen3.8:27b`, `mimo-v2.6:9b`, and `qwen3.5:9b` under native ROCm 7.1:

```powershell
python -m ai_council benchmark --model 'gemma4:12b' --model 'qwen3.5:9b'
.\scripts\measure-benchmark.ps1 -Model 'gemma4:12b','qwen3.5:9b'
```

- Measured throughput, load latency, GPU offload residency, and peak VRAM/RAM tables: [docs/BENCHMARKS.md](docs/BENCHMARKS.md)
- Windows 11 ROCm / Vulkan inference backend notes: [docs/HARDWARE_COMPATIBILITY.md](docs/HARDWARE_COMPATIBILITY.md)

---

## Testing & Verification

```powershell
# 1. Core CLI & SQLite state-machine unit suite (stdlib only)
.\.venv\Scripts\python.exe -m unittest discover -s tests -q

# 2. FastAPI, security headers & SSE cancellation suite
.\.venv\Scripts\python.exe -m unittest discover -s tests/web -q

# 3. Platform observability, mock Ollama, evals & manifest tests
.\.venv\Scripts\python.exe -m unittest discover -s tests/platform -q
.\.venv\Scripts\python.exe evals/run_evals.py

# 4. Frontend TypeScript check, Vite build & Chrome Playwright E2E suite (28 scenarios)
npm --prefix web run build
# See docs/TESTING.md for the Windows PowerShell 5.1 Playwright harness command (-UseBasicParsing).
```

See [docs/TESTING.md](docs/TESTING.md) for the exact offline vs. live provider verification breakdown and PowerShell 5.1 reproduction commands.

---

## License

Released under the [MIT License](LICENSE).
