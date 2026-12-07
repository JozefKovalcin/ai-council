# Architecture Overview

AI Council is a local-first deliberation engine and web workspace designed to turn underspecified engineering prompts into audited, requirement-traceable implementation specifications. Rather than relying on unconstrained multi-chat transcripts, AI Council enforces a deterministic **state machine** backed by SQLite checkpoints, schema-validated critiques, verbatim quotation checks, and cross-process workload locking.

---

## 1. System Components

| Module | Responsibility |
| --- | --- |
| `ai_council/__main__.py` | Zero-dependency Python 3.12+ CLI (`models`, `prepare`, `revise`, `run`, `resume`, `history`, `show`, `evidence`, `benchmark`). |
| `ai_council/workflow.py` | Orchestrates workflow versions 1–3 across local-only (Ollama) and hybrid (Ollama + Codex) execution modes. |
| `ai_council/requirements.py` | Extracts, versions, and snapshots structured requirements (`R001`, `R002`, ...) with verbatim source quotes and acceptance criteria. |
| `ai_council/findings.py` | Validates JSON-schema cross-examination outputs, rejecting duplicate JSON keys, hallucinated quotes, or unknown requirement IDs. |
| `ai_council/rebuttal.py` | Executes author rebuttal (`accept` / `reject` / `unresolved`) and targeted proposal revision prior to synthesis. |
| `ai_council/final_verification.py` | Assesses post-synthesis coverage of the original task, approved requirements, and critical review findings. |
| `ai_council/evidence.py` | Stores revision-scoped local file + line-range references with full-file SHA-256 drift detection and path traversal guards. |
| `ai_council/sessions.py` | Manages SQLite schema v1–v5 migrations, durable stage checkpoints, stale-stage tracking, and Codex dispatch accounting. |
| `ai_council/workload.py` | Cross-process file lock serializing local GPU inference across CLI invocations and background FastAPI workers. |
| `ai_council/local_runs.py` & `web.py` | Loopback FastAPI server (`127.0.0.1:8765`) providing session history, local run execution, SSE live progress snapshots, and safe cancellation. |
| `web/` | React 19, TypeScript, Vite, and Tailwind CSS v4 single-page client verified with Playwright end-to-end tests. |

---

## 2. Six-Stage Deliberation Pipeline (Workflow v3)

```mermaid
flowchart TD
    Intake["Requirement Intake & Versioning (prepare / revise)"] --> Prop["1. Independent Proposal(s)"]
    Prop -->|"Local: Ollama"| Review["2. Structured Cross-Examination (JSON Schema)"]
    Prop -->|"Hybrid: Ollama + Codex (#1)"| Review
    Review -->|"Exact-quote & ID validation"| Rebuttal["3. Proposer Rebuttal"]
    Rebuttal -->|"Accepted findings"| Revision["4. Targeted Proposal Revision"]
    Rebuttal -->|"No accepted findings"| Synth["5. Master Prompt Synthesis (Ollama or Codex #2)"]
    Revision --> Synth
    Synth -->|"Checkpoint saved"| Verify["6. Final Coverage Verification (Local Ollama)"]
    Verify --> Evidence["Optional: Human Verification & SHA-256 File Evidence"]
```

### Anti-Hallucination & Grounding Invariants
1. **Contiguous Verbatim Quotations:** Every review finding, rebuttal citation, and `covered` / `partial` final-verification claim must quote contiguous verbatim text from its declared source (`task`, `ollama_proposal`, `codex_proposal`, or `synthesis`). Altered or fabricated quotes fail validation before checkpointing, allowing `resume` to retry from the last valid stage.
2. **Duplicate-Key JSON Rejection:** Structured model responses are parsed with a custom `object_pairs_hook` that rejects duplicate keys so malformed JSON cannot silently overwrite critical findings or coverage statuses.
3. **Immutable Requirement Revisions:** Editing an extracted requirement (`revise`) creates a new revision snapshot (`revision + 1`) rather than mutating history. Checkpoints produced under an older revision are automatically flagged as stale, and human verification decisions never carry over across revisions or file hash changes.

---

## 3. Persistence, Recovery & Concurrency

- **Transactional SQLite Checkpoints (`.council-local/council.sqlite3`):** Each completed stage is committed immediately. Interrupted, failed, or cancelled runs preserve all prior stages and can be resumed via `python -m ai_council resume <session-id>`.
- **Schema Evolution (v1 → v5):** Forward migrations verify database ownership and schema integrity inside a single transaction and refuse to modify unrecognized or newer databases.
- **Guarded Cloud Budget:** Hybrid sessions record each Codex dispatch attempt in SQLite *before* spawning the CLI subprocess (maximum 2 dispatches per session). If a process crashes mid-dispatch without a saved checkpoint, `resume` fails closed rather than silently double-spending cloud quota. Post-synthesis final verification executes locally without requiring `--allow-cloud`.
- **Browser Cloud Consent:** The local worker holds one pending Codex payload and one approval token in memory. The browser fetches the exact outgoing JSON through the loopback preview endpoint. Approval is single-use, bound to the session and stage, and expires after two minutes. The worker rechecks cancellation before reserving the attempt and starting Codex. Restart discards pending approvals while the SQLite attempt ledger and checkpoints remain available.
- **Shared Workload Lock & Live Cancellation:** Both the CLI and FastAPI background runner acquire `.council-local/council.lock` so concurrent local runs cannot thrash GPU VRAM on single-GPU workstations. Browser cancellation (`POST /api/sessions/{id}/cancel`) serializes with stage checkpointing so earlier stages remain intact.
- **Provisional Browser Output:** `GET /api/sessions/{id}/events` streams bounded snapshots of the active local stage and visible prose. Reconnecting restores the current preview from memory. SQLite contains completed stage outputs and terminal status. Structured model outputs appear after checkpoint validation.
- **Recovery After a Terminal Write Failure:** A busy SQLite terminal write gets one retry. If the write still fails, the browser shows a recovery notice and keeps checking the session. CLI resume reconciles the interrupted run under the workload lock before reusing its saved stages.
