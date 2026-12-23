# Security Architecture and Controls

This guide expands on the repository's root [SECURITY.md](../SECURITY.md) policy. Report suspected vulnerabilities privately following the root policy instructions.

## 1. Local-First Default and Cloud Consent

- All deliberation workflows default to local **Ollama** inference on `127.0.0.1:11434`.
- No user content, task text, or project context is sent to any cloud provider (`codex`, `claude`, `gemini`, `kimi`) without explicit authorization:
  - **CLI:** requires `--allow-cloud` for that specific `run` or `resume` invocation and prints each cloud-bound payload to `stderr` before dispatch.
  - **Web UI:** pauses before every cloud call, displays the exact payload, destination, provider, and model, and requires an explicit approval that expires after 120 seconds.
- SQLite records every cloud dispatch attempt in a durable ledger before invoking the subprocess. An ambiguous or unmatched dispatch blocks automatic retry or fallback.
- There is no silent fallback from a failed local or cloud provider to a paid API or alternate model. Opt-in smaller-model fallback (`allow_smaller_fallback`) is disabled by default (`false`), keeps the full configured context window, and only considers installed local Ollama models.

## 2. Subscription CLI Isolation and Credential Handling

Cloud adapters (`Codex`, `ClaudeCLI`, `GeminiCLI`, `KimiCLI`) execute official subscription CLI binaries with the user's existing local sign-in:

- **Allowlisted child environment:** `_cli_environment` passes only essential OS, path, locale, temp, and profile variables (`APPDATA`, `COMSPEC`, `HOME`, `HOMEDRIVE`, `HOMEPATH`, `LANG`, `LOCALAPPDATA`, `LOGNAME`, `PATH`, `PATHEXT`, `SYSTEMDRIVE`, `SYSTEMROOT`, `TEMP`, `TMP`, `TMPDIR`, `USER`, `USERNAME`, `USERPROFILE`, `WINDIR`, plus `CODEX_HOME` for Codex). Alternate API-key variables (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `MOONSHOT_API_KEY`, `KIMI_API_KEY`, etc.) and custom endpoint overrides are excluded by construction.
- **Empty working directory:** every CLI invocation runs inside a fresh `TemporaryDirectory` so repository files are never exposed via cwd.
- **Stdin prompt delivery:** prompts are delivered via `stdin`, bounded by `MAX_CLOUD_PROMPT_BYTES` (64,000 bytes), and never placed on the command line.
- **Text-only tool restriction:** tool features are disabled where flags exist, and parsed CLI output rejects tool-use activity events.
- **Redacted errors:** `ProviderError` surfaces only typed error codes and generic user-facing messages. Raw CLI `stderr`, environment variables, and credentials are excluded from API responses and tracked files.

## 3. Loopback Web API and Browser Isolation

- FastAPI binds exclusively to `127.0.0.1:8765` with `proxy_headers=False` and `TrustedHostMiddleware(allowed_hosts=["127.0.0.1", "localhost"])`.
- Every `/api/*` endpoint enforces same-origin / `Sec-Fetch-Site` checks (`require_local_stream` on GET/SSE routes; strict `Origin` header matching `http://{Host}`, `Content-Type: application/json`, and bounded streaming body limits on all mutating POST/PUT routes).
- Every HTTP response applies:
  - `Cache-Control: no-store`
  - `Content-Security-Policy: default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'`
  - `Cross-Origin-Resource-Policy: same-origin`
  - `Referrer-Policy: no-referrer`
  - `X-Content-Type-Options: nosniff`
- All React components render tasks, prompts, checkpoints, findings, benchmark outputs, and diagnostics strictly as plain text (no `dangerouslySetInnerHTML` or `innerHTML`). Markdown exports wrap generated content as fenced literal text.
- `GET /api/diagnostics` returns only redacted operational metadata (schema version, filename, security flags, provider health/versions, counts, hardware summary) without exposing secrets or full workspace paths.

## 4. Filesystem, Evidence, and Project Context Boundaries

- Local file evidence accepts only project-relative UTF-8 text files up to 1 MiB and stores SHA-256 digests and line ranges rather than copying full file contents into prompts or exports.
- Secret/credential paths, symlinks, Windows reparse points, and NTFS alternate data streams are rejected prior to reading (`GetFinalPathNameByHandleW` on Windows; directory-relative `O_NOFOLLOW` on POSIX).
- Project Context excludes ignored/secret files, tracks SHA-256 digests to detect drift, and marks snapshots explicitly before they can be used in hybrid cloud previews.
- Generated prompts and retrieved context are never auto-executed.

## 5. Blinded Benchmarking Isolation

- Benchmark comparisons store records in a sidecar SQLite database (`*.benchmarks.sqlite3`) separate from `council.sqlite3`.
- Arms A–D (cloud configurations) default to `pending_authorization` and are never invoked automatically.
- While a comparison is unrevealed, the API and UI omit `blind_label` from `arm_matrix` and omit `arm`, `arm_label`, `model_label`, `elapsed_ms`, `local_calls`, `cloud_calls`, `provenance`, `score`, and `limitations` from `blinded_candidates`.

## 6. Local Data Protection

- Session transcripts, requirements, evidence hashes, agent catalogs, model settings, and benchmark results are stored **unencrypted** on local disk under `.council-local/`. Protect this directory with OS account permissions appropriate for your task inputs.
- Automated tests operate exclusively on disposable temporary directories and never write to the canonical `.council-local/council.sqlite3`.
