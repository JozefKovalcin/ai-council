# AI Council

AI Council is a Windows-first workspace for generating an implementation prompt through independent proposals, cross-examination, and synthesis. The current milestone runs from PowerShell and uses Python's standard library.

## Run the council

Use Python 3.12 or later and start Ollama. Run the following in the project directory.

```powershell
python -m ai_council models
python -m ai_council run --model 'gemma4:12b' 'Design a deterministic CSV validator for inventory imports.'
```

Use a model name returned by `models`. The default run is local. It submits requests sequentially and uses one selected model at an 8,192-token context. To save the transcript and measured metrics, pass `--json` and redirect stdout. Pass `-` as the task to read up to 3,000 UTF-8 bytes from stdin.

## Run a hybrid council

Sign in to the official Codex CLI with ChatGPT. The hybrid run allows two Codex calls, one independent proposal and one synthesis. `--allow-cloud` authorizes sending the original task and local model outputs to Codex for this run. The CLI shows each cloud-bound payload on stderr immediately before sending it. Supply only content authorized for cloud use.

```powershell
codex login status
python -m ai_council run --model 'gemma4:12b' --allow-cloud --codex-model 'gpt-6.2-sol' --codex-effort low --json 'Design a deterministic CSV validator for inventory imports.' > council-run.json
```

Use `--codex-exe` to locate the native executable if necessary. Codex runs in a temporary directory with a read-only sandbox, approval escalation disabled, and model tool features disabled where supported. The adapter checks for a ChatGPT login and starts an ephemeral session. Outputs are treated as text. Use Ctrl+C to cancel. Ollama can take time to release the request and its model after the client disconnects.

## Find a saved session

The CLI stores task text, completed stages, results, and usage in the local SQLite database at `.council-local/council.sqlite3`. Both workflow modes save each completed stage. Protect the database as you would the original inputs. An interrupted workflow can be inspected with `show`. Stage re-execution is pending.

```powershell
python -m ai_council history
python -m ai_council show <session-id>
```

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

Read the [project brief](PROJECT_BRIEF.md), [hardware addendum](HARDWARE_ADDENDUM.md), [requirements status](docs/REQUIREMENTS.md), and [development handoff](docs/DEVELOPMENT_STATUS.md).
