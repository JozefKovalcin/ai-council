# AI Council

AI Council is a Windows-first workspace for generating implementation prompts through independent proposals, cross-examination, and synthesis. Run the council from PowerShell and review saved results in the local web interface.

## Open session history in a browser

From the project directory, use Python 3.12 or later and Node 20.19+ in the 20.x series or Node 22.12+. These commands build the React client and start the local FastAPI server.

```powershell
python -m venv .venv
python -m pip --python .venv install -r requirements-web.txt
npm --prefix web ci
npm --prefix web run build
.\.venv\Scripts\python.exe -m ai_council.web
```

Open [AI Council on localhost](http://127.0.0.1:8765/). With Ollama running, select **New session**, enter the task, choose an installed model and context, then select **Start local council**. The browser opens the saved session and updates completed stages automatically. This form runs locally and uses the same workload lock and SQLite database as the CLI.

The page lists up to 50 recent sessions. Search their tasks, open saved stages, inspect final coverage, and copy the prompt. Select **Refresh** to find runs started from PowerShell. Use the CLI to resume interrupted or failed sessions and to migrate older databases before opening their history. Ctrl+C stops the web server after the in-flight provider call finishes or times out. Saved checkpoints remain available for CLI resumption.

## Run the council

Use Python 3.12 or later and start Ollama. Run the following in the project directory.

```powershell
python -m ai_council models
python -m ai_council run --model 'gemma4:12b' 'Design a deterministic CSV validator for inventory imports.'
```

Use a model name returned by `models`. The default run is local. It submits requests sequentially and uses one selected model at an 8,192-token context. On a model and hardware that support it, pass `--context 16384` to `run` or `resume` for larger prompts. The chosen context applies to the current command. If the prompt still exceeds its budget, the command stops and preserves any completed stages. To save the transcript and measured metrics, pass `--json` and redirect stdout. Pass `-` as the task to read up to 3,000 UTF-8 bytes from stdin.

The local reviewer returns up to six structured findings before synthesis. `run --json`, `resume --json`, and `show` include the structured findings and an open-assumptions list for sessions with a structured review. Findings cite the original task or a proposal verbatim and use the registered requirement IDs where applicable. These are review suggestions. File evidence and human verification are recorded separately. If a review contains an invalid citation or identifier, a later `resume` can retry the review while reusing saved proposals.

New sessions ask Ollama to accept, reject, or leave each assigned finding unresolved. The revision stage requests changes for accepted findings and synthesis receives the revised proposal. Reports distinguish the original citations from revised text. In a hybrid run the two Codex calls remain the independent proposal and synthesis. Codex findings that have no author response stay marked unresolved. Existing sessions resume on their original stage order.

After saving synthesis, new sessions ask Ollama to assess the original task, every applicable approved requirement, and every critical finding. The `final_verification` report in `run --json`, `resume --json`, and `show` includes the assessment, supporting quotations, and open targets. A completed session can have open coverage gaps. Human verification remains a separate evidence decision. Plain-text commands keep the copyable prompt on stdout and report coverage on stderr.

## Review requirements before running

Use `prepare` to extract requirements with Ollama and save a draft with stable IDs. Check the original quotes, interpretations, priorities, and acceptance criteria. For a manually entered draft, pass one or more `--requirement` options.

```powershell
$draft = python -m ai_council prepare --model 'gemma4:12b' 'Export a UTF-8 CSV without changing the source.' | ConvertFrom-Json
$draft.registry.entries
$reviewed = python -m ai_council revise $draft.id --revision $draft.registry.revision --requirement-id R001 --acceptance-criterion 'The output parses as UTF-8 CSV.' | ConvertFrom-Json
python -m ai_council run --session-id $reviewed.id --revision $reviewed.registry.revision --json
```

`revise` also accepts `--interpretation`, `--priority`, and `--status pending|not_applicable`. Use `--add` in place of `--requirement-id` to record a requirement the model missed. Each edit creates a new revision. Approval applies to the revision passed to `run`, and a later edit flags outputs from an older revision as stale. `show` includes the revision history and affected completed stages. The original task and quotes stay intact. The CLI currently accepts up to 500 UTF-8 bytes per requirement text field. Execution uses the provider's context budget without truncating the registry.

## Record local evidence

Select a project-relative UTF-8 text file and its inclusive line range. Use the reviewed session ID and revision, the requirement ID, and the path and lines you inspected.

```powershell
$proof = python -m ai_council evidence add $sessionId --revision $revision --requirement-id R001 --file $sourcePath --start-line $startLine --end-line $endLine | ConvertFrom-Json
python -m ai_council evidence verify $sessionId --revision $revision --requirement-id R001 --status verified --evidence $proof.id --note 'I checked the cited lines against the acceptance criterion.'
python -m ai_council evidence list $sessionId --revision $revision
```

The evidence registry stores the path, line range, and SHA-256 of the entire file. It keeps file contents away from prompts and exports. The human verification decision explains why the evidence supports the requirement. `covered` can record coverage before that check. `verified` requires a current reference for the same requirement and revision. If the file changes or becomes unavailable, `list` and `show` report the requirement as `unresolved` and preserve the original decision in history. A new requirements revision has its own evidence and decisions.

## Run a hybrid council

Sign in to the official Codex CLI with ChatGPT. The hybrid run allows two Codex calls, one independent proposal and one synthesis. `--allow-cloud` authorizes sending the original task, any approved requirement interpretations and acceptance criteria, and local model outputs to Codex for this run. The CLI shows each cloud-bound payload on stderr immediately before sending it. Supply only content authorized for cloud use.

```powershell
codex login status
python -m ai_council run --model 'gemma4:12b' --allow-cloud --codex-model 'gpt-6.2-sol' --codex-effort low --json 'Design a deterministic CSV validator for inventory imports.' > council-run.json
```

Use `--codex-exe` to locate the native executable if necessary. Codex runs in a temporary directory with a read-only sandbox, approval escalation disabled, and model tool features disabled where supported. The adapter checks for a ChatGPT login and starts an ephemeral session. Outputs are treated as text. Use Ctrl+C to cancel. Ollama can take time to release the request and its model after the client disconnects.

## Find a saved session

The CLI stores task text, completed stages, results, and usage in the local SQLite database at `.council-local/council.sqlite3`. Both workflow modes save each completed stage. Protect the database as you would the original inputs.

```powershell
python -m ai_council history
python -m ai_council show <session-id>
python -m ai_council resume <session-id> --json
```

Use `resume` for a failed, cancelled, or interrupted session. It reuses completed stages, the saved Ollama model, and the approved requirements revision. JSON lists reused stages. An edited requirements revision requires a new reviewed run.

For a hybrid session with a pending Codex stage, add `--allow-cloud` again. The app preserves any explicit Codex model and reasoning effort and previews the remaining payloads. A workflow version 3 session with synthesis already saved can finish verification locally with plain `resume`. The session tracks up to two Codex dispatch attempts in SQLite. An attempt that has no saved checkpoint has an uncertain outcome. Start a newly authorized run in that case, or if the session predates cloud attempt tracking. `show` includes the recorded attempts and remaining budget.

## Benchmark local models

```powershell
python -m ai_council benchmark --model 'gemma4:12b' --model 'qwen3.5:9b'
.\scripts\measure-benchmark.ps1 -Model 'gemma4:12b','qwen3.5:9b'
```

The benchmark runs one model and context at a time. Start it with an idle Ollama server and let the currently loaded model unload first. The default contexts are 4,096, 8,192, and 16,384 tokens. The Windows wrapper records adapter memory, Ollama engine utilization, and system RAM where available. See [benchmark procedure and results](docs/BENCHMARKS.md).

## Development

```powershell
python -m unittest discover -s tests -v
```

After building the web client, run the web checks from PowerShell with Google Chrome installed.

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests/web -v
$env:PATH = (Resolve-Path .venv/Scripts).Path + [IO.Path]::PathSeparator + $env:PATH
npm --prefix web test
```

See the [master prompt checklist](docs/REQUIREMENTS.md) and [handoff](docs/HANDOFF.md) for what is complete and where to continue.

Read the [project brief](PROJECT_BRIEF.md), [hardware addendum](HARDWARE_ADDENDUM.md), [requirements status](docs/REQUIREMENTS.md), and [development handoff](docs/DEVELOPMENT_STATUS.md).
