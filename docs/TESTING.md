# Testing and Verification Guide

AI Council separates **offline deterministic tests**, **live local Ollama checks**, and **authorized live cloud checks**. Never count a mocked or simulated check as a live provider run.

## Verification Categories

| Category | Suites | Network / Provider Calls | Default Status |
| --- | --- | --- | --- |
| Offline core & state machine | `tests/` | None (fixtures / subprocess stubs) | Runs on every milestone |
| Offline Web API | `tests/web/` | None (FastAPI `TestClient`, disposable SQLite) | Runs on every milestone |
| Offline platform & observability | `tests/platform/` | None (mock Ollama + manifest checks) | Runs on every milestone |
| LLM guardrail & pipeline evals | `evals/run_evals.py` | None (`golden_dataset.jsonl`) | Runs on every milestone |
| Browser E2E (Chrome) | `web/tests/*.spec.ts` | None (`web.tests.serve` simulated providers) | Runs on every milestone |
| Live local Ollama | `benchmark`, `smoke` | Loopback `127.0.0.1:11434` only | One local workload at a time |
| Live cloud CLI | `codex`, `claude`, `gemini`, `kimi` | External cloud via subscription CLI | Only with fresh explicit authorization |

## Standard Offline Verification Commands (Windows PowerShell 5.1)

Run all commands from the repository root. Point `TMP`/`TEMP` at `.council-local` so Python temporary directories stay inside the workspace:

```powershell
$env:TMP = $env:TEMP = (Resolve-Path .council-local).Path

# 1. Core unit tests (stdlib + workflow, providers, capacity, sessions, benchmark store)
.\.venv\Scripts\python.exe -m unittest discover -s tests -v

# 2. FastAPI Web API tests
.\.venv\Scripts\python.exe -m unittest discover -s tests/web -v

# 3. Platform, metrics, mock Ollama, and eval gate tests
.\.venv\Scripts\python.exe -m unittest discover -s tests/platform -v

# 4. Deterministic LLM eval regression gate (46/46 golden cases)
.\.venv\Scripts\python.exe evals/run_evals.py

# 5. Bytecode compilation check
.\.venv\Scripts\python.exe -m compileall -q ai_council observability evals tests

# 6. Frontend TypeScript check and Vite production build
npm --prefix web run build

# 7. Whitespace and patch hygiene
git diff --check
```

### 8. Chrome Playwright E2E Suite (PowerShell 5.1)

In Windows PowerShell 5.1, always pass `-UseBasicParsing` to `Invoke-WebRequest` when probing the fixture server so PowerShell does not block on the legacy IE parser:

```powershell
$ErrorActionPreference = 'Stop'
$root = $PWD.Path
$local = (Resolve-Path .council-local).Path
$env:TMP = $env:TEMP = $local
$site = (Resolve-Path .venv/Lib/site-packages).Path
$venv = (Resolve-Path .venv/Scripts/python.exe).Path
$basePython = (& $venv -c 'import sys; print(sys._base_executable)').Trim()
$env:PYTHONPATH = "$root;$site"

$server = Start-Process -FilePath $basePython -ArgumentList '-m','web.tests.serve' -WindowStyle Hidden -PassThru
try {
    $ready = $false
    for ($probe = 0; $probe -lt 25; $probe++) {
        if ($server.HasExited) { throw "Fixture server exited with code $($server.ExitCode)." }
        try {
            $resp = Invoke-WebRequest -Uri 'http://127.0.0.1:8766/' -UseBasicParsing -TimeoutSec 2
            if ($resp.StatusCode -eq 200) { $ready = $true; break }
        } catch {
            Start-Sleep -Milliseconds 500
        }
    }
    if (-not $ready) { throw 'Fixture server did not start.' }
    & npm --prefix web test -- --workers 1 --reporter=line --config ../.council-local/playwright-external.config.ts
    exit $LASTEXITCODE
} finally {
    if ($server -and -not $server.HasExited) {
        Stop-Process -Id $server.Id -Force -ErrorAction SilentlyContinue
    }
}
```

## Database Safety

- Tests create disposable databases inside `TemporaryDirectory(dir=...)`.
- The canonical workspace database `.council-local/council.sqlite3` is never modified by unit, API, eval, or Playwright tests.
- Sidecar stores (`*.model-settings.sqlite3`, `*.benchmarks.sqlite3`) follow the same disposable-directory rule.

## Optional / Host-Specific Checks

- `tests/test_windows_scripts.py` runs under PowerShell 7 (`pwsh`) and is skipped when only Windows PowerShell 5.1 is installed.
- POSIX `O_NOFOLLOW` symlink checks are skipped on Windows, where Windows `GetFinalPathNameByHandleW` checks run instead.
- Live hardware benchmarks require a single local inference workload at a time. See [BENCHMARKS.md](BENCHMARKS.md) and [HARDWARE_COMPATIBILITY.md](HARDWARE_COMPATIBILITY.md).
- Live cloud tests require the target CLI to be installed, signed in via subscription, and explicitly authorized for the exact payload. Record live results separately in [DEVELOPMENT_STATUS.md](DEVELOPMENT_STATUS.md).
