# Known Limitations

This document records verified gaps, deferred features, and environment-specific limitations in the current build.

## Cloud Providers and CLI Policies

- **Gemini CLI (`0.74.1`) upstream individual-account restriction:** `@google/gemini-cli` `0.74.1` is installed on this host and detected by AI Council (`python -m ai_council providers`). After interactive Google sign-in, the live probe on 2026-12-23 returned `RC=1`: *"This client is no longer supported for Gemini Code Assist for individuals."* Using Gemini CLI requires a Google Cloud / Enterprise account with `GOOGLE_CLOUD_PROJECT` (or `GOOGLE_CLOUD_PROJECT_ID`) set; the adapter classifies individual-account rejection as `unsupported_capability`. Note: Gemini CLI `0.74.1` also warns that `tools.exclude` in `settings.json` is deprecated ahead of `1.0`.
- **Claude and Kimi live tests not run:** the user does not hold active Claude or Kimi subscriptions on this host; `ClaudeCLI` and `KimiCLI` remain verified via offline unit tests, FastAPI approval tests, and Chrome Playwright fixtures.
- **Codex App Server (`T17`) disabled:** isolated unauthenticated stdio handshake and `thread/list` probes succeeded on both `0.172.0` and `0.177.4`, while approval, privacy, and in-flight interruption parity in an authorized live turn remain unverified.
- **No automatic cloud retries or paid API fallback:** ambiguous/failed cloud dispatches stay blocked to prevent duplicate billing or unapproved sends.

## Local Inference and Hardware Calibration

- **Optional local adapters disabled:** `LM Studio` and `llama.cpp` / `llama-server` adapters remain disabled pending the T07 native Windows ROCm vs. Vulkan engine comparison.
- **Hardware baseline scope:** `MEASURED_PROFILES` in `ai_council/capacity.py` reflect peak dedicated VRAM and system-wide RAM measured on one reference machine (AMD Radeon RX 9070 XT 16 GiB VRAM, Ryzen 7 7800X3D, 32 GiB RAM, Ollama 0.40.21). Unmeasured tags use disk-size estimates, which are heuristic and not guarantees of fit.
- **Single local workload at a time:** the Windows host mutex and workspace file lock enforce sequential Ollama inference across CLI, web sessions, model smoke tests, and local benchmark runs.
- **Pending T07 matrix cells:** broader near-capacity quality trials, completed human blinded scoring across arms A–E, and live authorized cloud baselines remain open.

## Workflow and Agent System

- **Runtime agent catalog assignment:** the revisioned Agent Manager catalog is validated, persisted, and pinned to new sessions, while active stage routing still uses the built-in workflow role assignments and explicit Main Brain / council member overrides.
- **Multi-provider preset execution verified offline:** `Balanced`, `Deep`, `Technical`, and `Custom` workflows are executable end-to-end with offline/simulated providers; live cloud acceptance across multiple providers remains open.

## Platform and Operations

- **PowerShell 5.1 nuances:** Windows PowerShell 5.1 requires `Invoke-WebRequest -UseBasicParsing` for loopback readiness probes to avoid blocking on the legacy IE parser. `tests/test_windows_scripts.py` requires PowerShell 7 (`pwsh`) and is skipped under PS 5.1.
- **Docker Compose runtime:** container manifests and observability configs are verified by static manifest tests; launching the live Docker stack requires a running Docker Engine on the host.
- **Unencrypted local SQLite:** `.council-local/council.sqlite3`, `*.model-settings.sqlite3`, and `*.benchmarks.sqlite3` are stored unencrypted on local disk. Protect them using OS account permissions.
- **No built-in web research tool:** the `research_analysis` template explicitly avoids fabricating external web findings; supplied evidence must be attached through the Evidence registry or Project Context.
