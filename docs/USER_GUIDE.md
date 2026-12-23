# AI Council User Guide

AI Council is a local-first deliberation workspace that coordinates independent proposals, grounded cross-examination, rebuttal, revision, synthesis, and coverage verification across local **Ollama** models and optional subscription-authenticated cloud CLIs.

## Prerequisites

- **Python 3.12+** (zero third-party packages required for the CLI; `requirements-web.txt` for the web UI)
- **Node.js 20.19+ / 22.12+** (to build and run Playwright tests for the React frontend)
- **Ollama** running locally on `http://127.0.0.1:11434` with one or more local models installed
- **Optional subscription CLIs** (signed in with your own subscription; no API keys used):
  - `codex` (ChatGPT login; reviewed policy pins CLI `0.172.0` / `gpt-6.2-sol`)
  - `claude` (Claude Code CLI)
  - `gemini` (Gemini CLI)
  - `kimi` (Kimi CLI)

## Quickstart: Launch the Web Workspace

```powershell
python -m venv .venv
python -m pip --python .venv install -r requirements-web.txt
npm --prefix web ci
npm --prefix web run build
.\.venv\Scripts\python.exe -m ai_council.web
```

Open **`http://127.0.0.1:8765/`**. The server binds strictly to loopback.

## Choosing Main Brain and Paid Council Members

In **New session** (`#new`):

- **Local model & context:** choose an installed local Ollama model and `8,192` (default) or `16,384` tokens.
- **Opt-in smaller-model fallback:** unchecked by default. When enabled, preflight `exceeds_capacity` or runtime OOM can fall back to a smaller installed local model while keeping the full selected context.
- **Main Brain (synthesizer):** keep **Ollama (Local)** or select **Codex**, **Claude**, **Gemini**, or **Kimi** (availability is read from `GET /api/providers`).
- **Council members:** optionally add paid cloud CLIs as independent `proposer` or `reviewer` members. Every cloud request pauses in the browser, displays the exact JSON payload, destination, and model, and requires explicit per-request approval (`Approve and send to <Provider>`).

## Workflow Templates

AI Council supports seven specialized templates across CLI, API, Web UI, and exports:

1. **Master Prompt Engineering (`master_prompt`)** — standalone implementation prompt
2. **General Problem Solving (`problem_solving`)** — direct reasoned answer
3. **Prompt Improvement (`prompt_improvement`)** — improved prompt preserving original intent with change summary
4. **Architecture Design (`architecture_design`)** — architecture decisions, boundaries, and trade-offs
5. **Implementation Planning (`implementation_planning`)** — ordered implementation tasks and verification plan
6. **Code Review (`code_review`)** — read-only findings report (never edits source files)
7. **Research and Analysis (`research_analysis`)** — evidence-grounded analysis without fabricated web citations

## Built-In Presets and Custom Workflow Editor

### Built-In Executable Presets
Preview any preset inside **New session → Explore workflow presets**:

- **Local Only (v5):** zero cloud calls, up to 10 local calls (`8,192` or `16,384` ctx).
- **Quick (v6):** one review round, one cloud synthesis call (`8,192` ctx).
- **Balanced (v8):** two review rounds with bounded local proposals and cloud synthesis.
- **Deep (v9):** adds an independent evidence verifier stage before final verification.
- **Technical (v10):** prioritizes technical review and verification.

Hybrid presets let you override **Preset main brain** (Codex, Claude, Gemini, or Kimi).

### Custom Workflow Editor (`#workflows`)
Open **Workflows** in the top bar to build and execute custom workflows (`preset: "custom"`):

- Start from **Local Only**, **Balanced**, or **Multi-Cloud** templates.
- Edit call limits, agent slots, and JSON recipes including optional top-level `dependencies`.
- Click **Validate & preview plan** to verify budget limits, reject cycles (Kahn topological check), and reject forward references before any model call runs.
- Click **Start custom workflow** to run the compiled plan with full checkpointing and per-request cloud approval.

## Workspace Pages

- **Dashboard (`#dashboard`):** groups recent sessions by status (active, failed, drafts, complete).
- **Session detail (`#session/<id>`):** shows final output, coverage report, grounded findings and rebuttal decisions, saved checkpoints, live SSE streaming, **Pause**, **Resume**, **Cancel**, **Preview stage rerun** (for completed Local Only sessions), **Replace failed agent** (for failed original Local Only executions), **Copy prompt**, and **Export session** (Markdown, plain text, JSON).
- **Requirements & Evidence:** inside a session, prepare/revise/exclude requirements, resolve conflicts, compare revisions, attach SHA-256 file/test/command/document/external references, and record human verification separately from model coverage.
- **Project context (`#context`):** browse local files, preview diffs/prompts, exclude secrets automatically, save frozen snapshots, and explicitly mark snapshots eligible for hybrid cloud previews.
- **Models (`#models`):** inspect installed local models, host hardware, 8K/16K capacity status (measured RX 9070 XT baselines vs. disk-size estimates), smoke-test settings, and confirmed pull/remove/unload actions.
- **Agents (`#agents`):** manage and import/export revisioned agent catalogs. New sessions pin the current catalog revision and apply customized role instructions, models, timeouts, retries, and generation settings directly to matching runtime stages (existing sessions stay pinned to their original revision, `Local Only` never escalates to cloud, and explicit per-session **Main Brain** choices override catalog defaults).
- **Benchmarking (`#benchmarks`):** create reproducible **A–E comparisons** on `quality-v1` (12 bilingual EN/SK fixtures), run **Local-only arm (E)** under the shared workload lock, keep cloud arms A–D visibly `pending authorization`, optionally record offline external arm outputs, evaluate **blinded candidates** with human ratings/notes/preferred selection, and click **Reveal models & metrics** to inspect arm identities, timings, call counts, deterministic ID checks, and limitations.
- **Diagnostics (`#diagnostics`):** inspect redacted runtime health, security posture flags, all 5 providers' discovery status/versions, SQLite schema version, active/recent sessions, installed/resident models, and host hardware.

## CLI Quick Reference

```powershell
# Discovery
python -m ai_council models
python -m ai_council providers

# Local and configurable council runs
python -m ai_council run --model 'gemma4:12b' 'Design a CSV validator.'
python -m ai_council run --template architecture_design --model 'gemma4:12b' 'Compare queue vs RPC.'
python -m ai_council run --model 'gemma4:12b' --allow-cloud --main-brain-provider claude --council-member gemini:gemini-2.5-pro:reviewer 'Review this design.'

# Requirements and SHA-256 evidence
python -m ai_council prepare --model 'gemma4:12b' 'Validate CSV offline.'
python -m ai_council revise <session-id> --revision 1 --add 'Preserve source bytes.'
python -m ai_council evidence add <session-id> --revision 2 --requirement-id R001 --file ai_council/workflow.py --start-line 1 --end-line 40
python -m ai_council evidence verify <session-id> --revision 2 --requirement-id R001 --status verified --evidence E001 --note 'Checked.'

# History, recovery, and hardware benchmark
python -m ai_council history
python -m ai_council show <session-id>
python -m ai_council resume <session-id> --json
python -m ai_council benchmark --model 'gemma4:12b' --model 'qwen3.5:9b'
```

## Troubleshooting

- **Ollama unavailable (503):** confirm `ollama serve` is listening on `127.0.0.1:11434`.
- **Workload busy (409):** only one local inference workload runs at a time across CLI and browser. Wait for the active run or smoke test to finish.
- **Cloud provider not detected:** verify the CLI is installed, on `PATH` (or passed via `--{claude,gemini,kimi,codex}-exe`), and signed in. Check `#diagnostics` or `python -m ai_council providers`.
- **Windows scripts / PowerShell 5.1:** see [KNOWN_LIMITATIONS.md](KNOWN_LIMITATIONS.md) and [TESTING.md](TESTING.md).
