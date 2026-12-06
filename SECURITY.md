# Security Policy

AI Council is designed as a **local-first deliberation workspace** with explicit boundaries between local inference, filesystem evidence, and optional cloud model calls.

## Security Boundaries & Controls

### 1. Local-Only Default & Explicit Cloud Consent
- By default, all workflow stages execute locally against the loopback Ollama daemon (`127.0.0.1:11434`).
- Hybrid execution with Codex is disabled unless `--allow-cloud` is explicitly passed on the command line for that specific `run` or `resume` invocation.
- Every cloud-bound payload is printed to `stderr` immediately prior to dispatch, and SQLite records durable dispatch attempts (capped at two Codex calls per hybrid session: independent proposal and synthesis) before invoking the provider.
- The Codex adapter executes in an isolated temporary directory with read-only sandboxing, approval escalation disabled, and model tool execution rejected.

### 2. Web Interface Isolation
- The FastAPI server binds exclusively to `127.0.0.1:8765` with `proxy_headers=False` and `TrustedHostMiddleware` enforced.
- Session creation (`POST /api/sessions`), cancellation (`POST /api/sessions/{id}/cancel`), and Server-Sent Event streams (`GET /api/sessions/{id}/events`) enforce strict same-origin (`Origin` / `Sec-Fetch-Site`) validation and bounded request body limits.
- Model outputs and persisted task inputs are rendered strictly as plain text (never injected as raw HTML) and API responses filter internal provider diagnostics and local filesystem paths.

### 3. Filesystem Evidence Hardening
- Local file evidence (`ai_council evidence`) accepts only project-relative UTF-8 text files up to 1 MiB and stores SHA-256 digests + line ranges rather than copying file contents into prompts or exports.
- Sensitive credential paths, symbolic links, Windows reparse points, and NTFS alternate data streams are rejected prior to reading (`GetFinalPathNameByHandleW` handle verification on Windows and directory-relative `O_NOFOLLOW` descriptors on POSIX).

### 4. Local Data Protection
- Session transcripts, requirements, and checkpoints are stored unencrypted in `.council-local/council.sqlite3`. Treat this database with the same sensitivity as your task inputs.

## Reporting a Vulnerability

Please do **not** open public GitHub issues for security vulnerabilities. Report suspected vulnerabilities privately via GitHub's **Report a vulnerability** advisory tab or by emailing `jozefkovalcin@gmail.com` with reproduction steps and affected components.
