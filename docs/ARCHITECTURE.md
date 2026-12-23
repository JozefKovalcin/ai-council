# AI Council architecture

AI Council is a local-first workspace for generating, reviewing and verifying deliberation outputs. The CLI and loopback web worker share a deterministic workflow, a SQLite session store and an Ollama workload lock. Provider adapters perform bounded generation. The engine selects inputs, validates outputs and decides when a result becomes a checkpoint.

## Current implementation

| Component | Responsibility |
| --- | --- |
| `ai_council/__main__.py` | CLI intake, execution, resume, history, evidence and benchmarks |
| `ai_council/workflow.py`, `workflow_plan.py`, `preset_run.py` | Workflow definitions, plan preview, provider routing and replay of ordered checkpoints |
| `ai_council/requirements.py`, `evidence.py` | Versioned requirements and revision-scoped file evidence with hash drift detection |
| `ai_council/findings.py`, `rebuttal.py`, `final_verification.py` | Structured review, proposer decisions and final coverage with source validation |
| `ai_council/sessions.py` | SQLite schema v14, schema migration, stage checkpoints, stale stages, rerun drafts, `session_council_configs`, and local/cloud attempt accounting |
| `ai_council/providers.py`, `workload.py` | Ollama HTTP, native Codex CLI, and subscription CLI adapters (Claude, Gemini, Kimi), plus workspace-wide local workload lock |
| `ai_council/local_runs.py`, `web.py`, `exports.py` | Loopback FastAPI worker, exact cloud previews, cancellation, SSE progress, history and read-only export |
| `web/` | React and TypeScript client built with Vite and Tailwind CSS |

The web app binds to loopback and connects to Ollama on loopback. Ollama generation uses installed local model tags with truncation disabled. Codex uses native CLI execution with ChatGPT authentication and a restricted read-only policy. The browser asks for separate approval of each exact Codex JSON payload. Format controls are made visible before preview and dispatch. A preview is held in memory, expires after 120 seconds and can be consumed once. The CLI uses invocation-level authorization with `--allow-cloud` and prints a reformatted JSON rendering before each dispatch.

Requirements edits produce a new revision. History flags older results as stale and reports coverage against their execution revision. Structured reviews and assessments reject duplicate JSON keys, unknown IDs and unsupported exact quotations. Final coverage remains distinct from human verification. The file evidence registry rechecks a whole-file digest. If cited evidence is unavailable or has changed, it reports an effective status of unresolved for a recorded verified decision and preserves the original decision.

### Legacy workflow and SQLite compatibility

Workflow versions and SQLite schema versions are independent. The v4-to-v5 database migration assigned workflow v1 to existing sessions. The default Master Prompt workflow uses v3, General Problem Solving uses v4 and the browser Local Only preset uses v5. Retain the saved stage names and order for resume, history, export and migration fixtures.

| Workflow | Local stage sequence | Hybrid differences | Terminal stage |
| --- | --- | --- | --- |
| v1 | `ollama_proposal` → `cross_examination` → `synthesis` | Insert `codex_proposal` immediately after `ollama_proposal` and route `synthesis` to Codex | `synthesis` |
| v2 | `ollama_proposal` → `cross_examination` → `rebuttal` → `revision` → `synthesis` | Same two Codex stages as v1. The system records unanswered Codex findings as unresolved. | `synthesis` |
| v3 | v2 sequence followed by `final_verification` | Same two Codex stages as v1. Final verification runs locally. | `final_verification` |
| v4 | Same sequence as v3 with General Problem Solving prompts | Same routing as v3 | `final_verification` |
| v5 | Two blind proposals, up to two review rounds, synthesis and final coverage | Local Only preset with Gemma and GPT-OSS | `final_verification` |
| v6 | Two blind local proposals, one review round, synthesis and final coverage | Quick preset with one Codex synthesis approval | `final_verification` |
| v7 | `ollama_proposal` → optional `cloud_proposal:<provider>` → `cross_examination` → optional `cloud_review:<provider>` → `rebuttal` → `revision` → `synthesis` → `final_verification` | Configurable Main Brain (Ollama/Codex/Claude/Gemini/Kimi) and up to 4 paid cloud council members (proposer/reviewer); persisted in `session_council_configs` (schema v14). Every cloud call uses explicit exact-payload preview/approval and the fail-closed `cloud_attempts` ledger. | `final_verification` |
| v8 | Two blind proposals (local + cloud), two review rounds, synthesis and final coverage | Balanced preset (default Codex, overridable Main Brain to Claude/Gemini/Kimi) | `final_verification` |
| v9 | Two blind proposals, three review rounds, synthesis, `evidence-verifier` and `final-judge` | Deep preset (uses distinct stage key `final_verification:0:evidence-verifier` before terminal `final_verification`) | `final_verification` |
| v10 | Two blind proposals, two technical/critical review rounds, synthesis and final coverage | Technical preset (default Codex, overridable Main Brain) | `final_verification` |
| v11 | User-defined DAG of proposals, rounds, synthesis and verification | Custom workflow executed from `#workflows` (`WorkflowEditor`); enforces Kahn cycle detection, forward-reference and over-budget checks before dispatch | `final_verification` |

In v1, archived plain-text reviews remain readable and resumable. Versions 2–3 require a structured review. A system checkpoint can stand in for rebuttal or revision when there are no applicable findings or accepted changes. Both proposals receive the original task and applicable requirement inputs without seeing each other's output. The hybrid sequences spend at most two attempts on the original Codex stages.

The v5 store keys `steps` and `cloud_attempts` by `(session_id, stage)`. Step row order and embedded stage names are validated for resume against the saved workflow version and mode. Keep the saved provider, output and metrics. The absence of `cloud_runs` on older hybrid sessions represents unknown accounting. A reservation without a matching checkpoint represents an unknown outcome, even when a test can show that the subprocess stopped during preflight. Existing v5 rows cannot establish that fact durably.

| Saved v5 example | Compatibility behavior |
| --- | --- |
| Completed local v1 with plain-text review | Read and export its saved synthesis as the final output. |
| Interrupted local v2 after its structured review | Reuse the valid prefix and continue with rebuttal. |
| Interrupted hybrid v3 with a matched `codex_proposal` attempt and checkpoint | Reuse the proposal. Preview and authorize the outstanding Codex synthesis separately when ready. |
| Failed hybrid v3 after a matched Codex synthesis checkpoint | Resume local final verification with zero new cloud attempts. |
| Incomplete hybrid without an accounting row, or with a recorded attempt but no checkpoint | Keep history available and refuse continuation on that ledger. A new run requires a separately reviewed plan and authorization. |
| A cloud checkpoint without its required ledger entry, a malformed prefix, an unsupported workflow, or a stale or missing pinned requirements revision | Refuse resume before provider work. Keep recoverable history available under its original revision and identify the conflict. |

### Local Only preset

Workflow v5 resolves a fixed Local Only graph and model routing. New runs can explicitly select 16,384 context tokens before preview and launch. The 8,192-token recipe remains the default and preserves existing fingerprints. Resume and rerun use the context pinned at launch. Checkpoints retain round and agent-slot metadata, and the final two stage keys use the existing history and export names. The worker runs one Ollama model at a time under the host workload lock. It changes residency after a clean generation and leaves unrelated or ambiguous residency for Ollama to settle.

The Local Only execution window starts when an execution is launched and includes pauses. The ledger caps local attempts at ten across the session and protects remaining calls for required stages. Deterministic system checkpoints record a skipped round, rebuttal or revision. Structured findings keep exact source references and duplicate findings cannot trigger another rebuttal. Coverage claims without an exact matching excerpt are recorded as unresolved. The browser supports pause, resume and export for v5.

The completed-session rerun preview follows transitive data dependencies from the selected v5 stage. Ordering edges serialize execution without feeding data into a later stage. For example, the analyst's blind proposal can be reused after changing the lead proposal. The endpoint is read-only, and the runner materializes retained checkpoints in plan order with their original attempt references.

New v5 provider checkpoints record the SHA-256 digest of the exact UTF-8 prompt passed to the adapter and a separate digest of the canonical stage definition and output schema. These fields contain digests only. Reuse verifies both digests, the source attempt, the requested Ollama model tag, and the retained prerequisites. Resolving model tags to immutable installed artifacts remains open. Provider checkpoints with unknown digests are readable in history and ineligible for reuse.

Schema v11 introduced immutable rerun drafts and v12 introduced successor execution. Schema v13 scopes drafts to a source execution and stage. Under the workload lock, activation checks eligibility read-only and rechecks it in the write transaction that archives the source and claims the next revision. Inherited checkpoints reference their immediate predecessor and trace back to the successful attempt where originally generated. Inheritance charges zero calls. Regenerated attempts have revision-scoped ordinals and draw from the original session budget. Exports select the current execution by default, or a specific completed execution through `execution_revision`.

A failed original Local Only execution with a recorded attempt can instead create its successor by replacing the model of the failed agent. The selected installed tag applies to the failed stage and subsequent stages assigned to the same agent slot. The successfully saved prefix remains eligible for inheritance under its original routing. The failed target remains required until checkpointed, even if it is normally optional. The original partial execution remains readable through its revision. Pause and cancel requests target the displayed execution revision so stale browser controls cannot change the successor.

## Execution contract for new work

The following contract is the design for [T02 and its dependent tasks](IMPLEMENTATION_PLAN.md#dependency-and-acceptance-table). The code paths above describe the current behavior. A storage migration and browser work are required to use this contract.

### Identity and immutable inputs

- Every session keeps its existing `session_id`. An increasing `execution_revision` identifies an immutable execution plan within that session. The plan pins the workflow definition and its ID/version, the execution inputs and the graph for that revision. The requirements registry revision and the database schema version have separate numbering.
- Each stage instance has the composite key `(session_id, execution_revision, stage_id)`. Within a plan, `stage_id` is a deterministic instance identifier derived from the workflow's stable node key, round and agent slot where applicable. These parts are typed fields and the displayed stage name is a label. A retry or restart keeps the same instance key. A rerun or accepted edit creates a new execution revision.
- Each provider attempt has a positive ordinal scoped to its stage instance, enforced by a uniqueness constraint. A stage can have at most one successful checkpoint in an execution revision. The checkpoint identifies its originating attempt or records a deterministic system action. An inherited result points to its original checkpoint and attempt. A planned system skip records a reason and consumes zero calls.
- The immutable execution inputs record the original task, pinned requirements and exclusions, approved context and its permitted destinations, workflow graph and prompt/template versions, agent definitions and settings, provider/model and tool policy, structured output schema, context and response limits, timeouts, retries and session call ceilings. Pin expanded values or references to immutable versions. Record hashes for copied context bytes and definitions, with a canonical encoding and fingerprint version. Record the effective model reported by the provider when observable.
- Materialize a stage's exact input from the plan and validated prerequisites. Persist the stage's input manifest, including the stage definition fingerprint, referenced dependency outputs and the digest of the final outbound bytes and effective settings. Keep sensitive contents out of public events and logs. A path or mutable setting alias alone cannot reproduce a pinned input. Resolve and verify such references before work begins.
- Capture known fields for new executions at launch. Migrated v5 rows retain their original semantics. Mark historical settings such as an unrecorded context size, resolved Codex model, exact payload hash or local call count as unknown. Maintain the legacy resume path where its existing prefix, revision and budget checks pass. Preserve the documented legacy timeout/context override and record settings for subsequent attempts. Unknown legacy inputs rule out cross-revision checkpoint reuse.

### Dependency invalidation

Declare both data prerequisites and ordering constraints. The second proposal in a serial hybrid plan may wait for the first proposal to release its slot. Only the task and approved inputs enter either proposal. This distinction keeps proposal independence and lets a later edit invalidate only the affected checkpoints.

Changing a pinned field or requesting a rerun creates a successor revision with an explicit invalidation set. Start at the edited stage or the nodes that consume changed inputs and propagate through all transitive data dependants. Preserve original checkpoints for history. A checkpoint in the remaining subgraph can be reused only when its stage definition, effective input fingerprint, and referenced prerequisites match. Compare node kind, round and agent slot using the pinned workflow. Rerunning a node invalidates its data dependants even when a later response happens to match the old text. A prerequisite change invalidates any affected preview or approval.

| Change | Effect |
| --- | --- |
| Replace the local proposer | Rerun its proposal and dependent review, rebuttal, revision, synthesis and verification. An independent cloud proposal can be reused if its pinned inputs match. |
| Rerun the reviewer | Preserve both proposals. Invalidate the review and the branches that consume it. |
| Change an approved requirement supplied to both proposals | Invalidate both proposals and their data dependants. Keep the earlier execution and its pinned export readable. |
| Update a human verification decision or discover evidence drift | Update the report for that evidence revision. Invalidate provider stages only when the changed evidence was an explicit input to the execution. |

Validate a plan's ordering and data dependencies before dispatch. Reject cycles and enforce the approved maximum rounds before constructing stage instances. A convergence decision can skip planned future rounds with a recorded reason. Invalid graphs, stale revision claims, missing dependencies and incompatible snapshots fail before model work. Preparation, requirements extraction, classification and export may become explicit nodes in later workflow versions. A download of an existing completed session stays a read-only operation.

### State, checkpointing and recovery

```mermaid
stateDiagram-v2
    draft --> running: Start
    running --> pausing: Request pause
    pausing --> paused: Safe boundary
    paused --> running: Validated resume
    running --> complete: Final checkpoint
    pausing --> complete: Final checkpoint
    running --> interrupted: Worker lost
    pausing --> interrupted: Worker lost
    interrupted --> running: Validated resume
```

- `running` includes the live phase `awaiting_cloud_approval`. `pausing` is a durable request. `paused` records a committed boundary with no work in flight. If a cloud preview has not been reserved, pause discards it immediately and commits the boundary. If generation is in flight, finish or settle the attempt, save its valid result if available, then stop before starting another. A terminal checkpoint can complete a session while it is pausing. A failure during pause is still a failure. Release the worker claim and workload lock at the boundary.
- A cancellation sets a stop intent and prevents new dispatch. Cancellation at an idle boundary, including from paused, can become `cancelled` immediately. An in-flight provider may finish late or acknowledge cancellation. Allow a returned, valid cloud response already in flight to be committed so its charged attempt can be recovered. An accepted stop at the current stage preserves previously saved checkpoints. The final checkpoint and session completion commit atomically. Duplicate or late cancel requests cannot turn a committed completion into cancellation.
- A resume claims the current execution under a short SQLite transaction and the same cross-process workload lock as CLI execution. Acquire the workload lock before opening the claim transaction. An active worker accepts pause and cancel under the state transaction while it owns the workload lock. Check the expected execution and state revision, the valid checkpoint prefix for legacy and validated dependencies for new plans, the immutable input manifest, attempt outcomes and remaining limits. Increment the state revision and issue a new worker ownership token on a successful claim. Each worker write verifies its token and active revision. A competing claim or stale worker cannot reserve or checkpoint.
- On startup, recover abandoned workers under the workload lock. Reconcile durable state, record `interrupted` or retain `paused` as applicable, and leave the session idle until the user resumes. Release the lock after a paused or terminal transition. In-memory previews and approvals expire on worker loss. A restarted browser reads the current state from SQLite and obtains fresh previews for outstanding cloud attempts.
- Reserve attempts and commit outcomes using short transactions. In one transaction record a validated checkpoint, its attempt outcome, saved usage/output reference and stage-completed event, plus terminal or pause state when applicable. Write provisional chunks outside SQLite. If commit fails after generation, recover using the durable reservation and treat dispatch as ambiguous. Recovery never synthesizes a successful checkpoint or records estimated usage as observed.
- Before migration, validate the database identity and supported version and take a recoverable SQLite backup. Exclude all writers from the verified backup snapshot through migration commit. If the backup precedes writer exclusion, detect any intervening committed write and recreate the backup under exclusion before changing the schema. Apply schema changes and backfill in one transaction. Run integrity and foreign-key checks and set the schema version only on success. A history or export request opens storage read-only. Verify that migration preserves v1–3 results, revision histories and tracked attempts, including pre-ledger sessions. Legacy status, steps and exports retain their public meaning.

### Attempt ledger, consent and provider handoff

Budget limits apply to all attempts across a session, including execution revisions. A new revision may consume the remaining budget with an approved plan. A higher limit requires explicit review and a durable policy change that retains prior usage. The legacy hybrid budget remains fixed at two. A separately budgeted new session has its own ledger. Count provider generation calls separately as local and cloud. Discovery, login checks and deterministic system stages consume no generation calls. Bound their own time separately. An unknown historical count stays unknown in reports.

SQLite v10 records local attempts before dispatch and resolves each successful attempt in the checkpoint transaction. Newly started version 3 sessions pin seven local calls for local mode or six for hybrid mode. Both limits include one additional slot above the maximum scheduled calls. A migrated session keeps its unknown historical total and records new attempts on explicit resume. When a saved review or rebuttal makes a later local action necessary, the engine reserves capacity for that action and final verification before another generation or cloud preview. The CLI and JSON exports include the recorded attempts and their checkpoint links. Browser session detail shows the charged count and remaining limit for new executions.

| Durable attempt state | Charge and recovery |
| --- | --- |
| No reservation | No call charged. An eligible stage may start. |
| `reserved` | Charge one slot before any generation request can leave the application. After worker loss, classify a surviving reservation as `ambiguous` unless durable proof establishes another outcome. |
| `not_dispatched` | The live owner durably established that the generation request could not have been issued. Release the slot and retain the audit row. A new attempt requires normal eligibility and fresh cloud approval when applicable. |
| `succeeded` | Keep the charge and reuse the validated checkpoint. |
| `failed` | Keep the charge when dispatch had a known terminal outcome, including output that failed validation. Retry only when the pinned policy and remaining budget allow. Each cloud retry requires fresh, exact approval. |
| `ambiguous` | Keep the charge. Resume and retry cannot issue a replacement cloud call for that stage. For local generation, a later attempt requires the old workload to have stopped, an eligible retry policy and room in the ledger. |

Treat transport timeout, cancellation after dispatch and process loss as ambiguous when delivery or completion cannot be established. A preflight failure can release a reservation only when durably proven pre-dispatch. A legacy v5 reservation stays charged. A successor execution revision inherits unresolved ambiguity for the corresponding logical operation, identified by workflow node, round and agent slot and mapped explicitly across workflow versions. An edit, rerun or node rename cannot turn that operation into eligible cloud work. If correspondence cannot be established or the user wants to repeat the operation, require a separately reviewed and authorized session.

Before each attempt, check provider and mode, stage dependencies, ownership, pause/cancel state, deadlines, remaining attempts, context limits and consent. Reserve provider budget transactionally before dispatch. Set a persisted session deadline at start and bound each stage and attempt by the time remaining. Pauses, approval waits and process restarts preserve the original deadline. A timed-out execution stays readable. Track stage deadlines from first eligible execution so retries cannot reset the stage limit. Preserve required inputs in full or return a context error. Record actual measured usage when the provider supplies it, with unknown values for missing counters.

For browser cloud work, the preview shows exact serialized bytes, destination, pinned model and settings, current attempt and session call cost. Bind the short-lived, single-use token to the worker claim, execution revision, stage instance, request digest and selected routing. Revalidate it at reservation and again immediately before dispatch. Restart, pause, edit, timeout and cancellation invalidate pending tokens. Approval is necessary for each pending cloud request, including retries. CLI recovery keeps an explicit fresh authorization and leaves completed stages out of the preview. Neither entry point changes providers after a failure.

The provider interface accepts a resolved request with a deadline, context limits, cancellation signal and optional structured schema and text sink. It supplies discovery, health and capabilities independently from generation. The adapter reports allowed generation controls and returns public text, effective model when known, normalized measured usage and a typed outcome. The engine validates structured results, owns the ledger and decides on retries. The adapter keeps authentication data, raw diagnostics and hidden reasoning out of public responses. Missing or unsupported Codex tool policy fails closed before dispatch.

### Public errors and workflow events

Expose safe error details as `code`, displayable `message`, and `retryable`, with stage and provider identifiers when applicable. `retryable` identifies eligibility for an explicit reattempt under the pinned policy, with any required approval and budget. Use a typed provider outcome separately to determine if the attempt was dispatched, reached a definitive result or became ambiguous.

| Error code or family | Meaning or HTTP status for a rejected control request |
| --- | --- |
| `invalid_input`, `invalid_plan`, `unsupported_capability`, `context_limit` | Unusable request or execution input, 422 |
| `stale_revision`, `invalid_state`, `workload_busy`, `budget_exhausted`, `ambiguous_dispatch` | Current state prevents the action, 409 |
| `approval_required`, `approval_expired`, `approval_mismatch` | Fresh matching preview required, 409 for a rejected approval |
| `not_found`, `origin_denied` | Missing resource, 404, or request outside the permitted origin, 403 |
| `provider_unavailable`, `storage_unavailable` | Provider or durable store unavailable, 503 when rejecting a command |
| `provider_authentication`, `provider_quota`, `provider_timeout`, `provider_failure`, `invalid_output`, `deadline_exceeded`, `cancelled` | Typed outcome recorded after acceptance and readable from session detail |

Retain same-origin checks, bounded request bodies, response filtering and no-store headers. Extend session detail with the pinned workflow and execution revision, a monotonic state revision, current stage instance/phase, current durable status, saved checkpoints and invalidation/ledger summaries, safe error and allowed actions. Preserve `live`, `recovery_required` and `stale_stages` on session detail and `stage` on SSE progress. Add same-origin `POST /api/sessions/{id}/pause` and `POST /api/sessions/{id}/resume`. Resume checks the caller's expected execution and state revisions before claiming work. For a state-changing action, HTTP 202 acknowledges recorded intent or a durable claim. Detail and events report when the transition takes effect. Continue to require separate approval at the cloud-preview endpoint.

Keep the current SSE endpoint and its compatible `progress` and `finished` notifications. Add a `workflow` event stream on the same connection for durable state changes. Each event has a per-session increasing `sequence` used as the SSE ID, a version, session ID, execution/state revision, event kind, server time and safe typed fields. Persist state changes, `stage_completed` and `stage_invalidated` with their writes. Persist a safe error code for a failed transition or attempt. Approval availability and visible prose remain provisional progress fields. They carry the current stage/claim identity and are discarded when superseded. Events omit raw cloud payloads, approval tokens, credentials, raw provider diagnostics and hidden reasoning.

On reconnect, replay later durable events after `Last-Event-ID` when available. Otherwise the client refetches session detail and accepts a fresh bounded progress snapshot. The client can deduplicate by durable sequence and ignore provisional data for an old revision. A stream end signals the browser to refresh durable detail. A disconnected browser does not cancel the worker.

## Existing evidence for the compatibility contract

The workspace database was opened read-only for a schema, integrity, foreign-key and aggregate checkpoint/attempt check. It reported schema v5, `integrity_check=ok` and zero foreign-key violations. It contains workflow versions 1–3. One completed v1 hybrid has both reservations matched to checkpoints. One failed v3 hybrid has its single recorded reservation matched to a checkpoint. Five selected cases from the [CLI resume tests](../tests/test_resume.py) passed, covering unmatched reservations, pre-ledger hybrids, visibility of a reservation before dispatch, competing claims and budget exhaustion. The [final verification tests](../tests/test_final_verification.py) and [cloud API tests](../tests/web/test_cloud_api.py) supply further fixtures for local-only continuation after a saved synthesis and browser consent. No providers were called for this architecture review.
