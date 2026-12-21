# AI Council

[![CI](https://github.com/JozefKovalcin/ai-council/actions/workflows/ci.yml/badge.svg)](https://github.com/JozefKovalcin/ai-council/actions/workflows/ci.yml)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-127.0.0.1-009688?logo=fastapi&logoColor=white)
![React 19](https://img.shields.io/badge/React_19-TypeScript-61DAFB?logo=react&logoColor=0B132B)
![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)

**AI Council** is a local-first deliberation engine and web workspace for turning complex engineering tasks into verified implementation prompts. Instead of trusting a single unverified model pass, AI Council orchestrates **independent proposals, schema-validated cross-examination, author rebuttal, targeted revision, synthesis, and requirement coverage verification** across local **Ollama** models and optional **Codex** cloud runs.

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
- **Local and cloud routing:** Runs locally against loopback Ollama by default. Hybrid use requires `--allow-cloud` in the CLI or approval of each exact payload in the browser. Both paths use the two-attempt SQLite ledger and run Codex in a read-only sandbox with tool features disabled.
- **Loopback Web Workspace with Live SSE & Safe Cancellation:** Built with FastAPI, React 19, TypeScript, and Tailwind CSS v4. Shares the CLI's cross-process GPU workload lock, streams provisional stage output over Server-Sent Events, and serializes cancellation at checkpoint boundaries.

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

For deep details on SQLite schema migrations, grounding invariants, and concurrency controls, see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and [SECURITY.md](SECURITY.md).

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
- **Models** shows the local provider connection, installed models, host information and local smoke-test settings. **Agents** manages a versioned catalog. New sessions pin that catalog while the current workflow uses its built-in stage assignments.
- Browse the 50 most recent sessions, search tasks, inspect individual stage checkpoints and final coverage assessments, or copy the synthesized implementation prompt.
- Open a completed session and use **Export session** to download Markdown, plain text, or JSON. The report includes the saved stages, requirements revisions, findings, coverage, evidence references, and recorded usage. **Copy prompt** copies the final prompt by itself.

For a hybrid run, sign in to the installed Codex CLI with ChatGPT and choose **Hybrid with Codex**. The browser pauses at each Codex stage and displays the exact JSON for that request. Select **Approve and send to Codex** only for the payload you want to send. The first request contains the task and proposal instructions. The synthesis request can also contain generated proposals, findings, and rebuttals. Approvals expire after two minutes. Cancelling leaves completed stages available. A request already sent to Codex can finish before the session stops.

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
python -m unittest discover -s tests -v

# 2. FastAPI & SSE cancellation suite
.\.venv\Scripts\python.exe -m unittest discover -s tests/web -v

# 3. Frontend TypeScript check, Vite build & Chrome Playwright E2E suite
npm --prefix web run build
$env:NO_PROXY = "127.0.0.1,localhost"
$env:PATH = (Resolve-Path .venv/Scripts).Path + [IO.Path]::PathSeparator + $env:PATH
npm --prefix web test
```

---

## License

Released under the [MIT License](LICENSE).
