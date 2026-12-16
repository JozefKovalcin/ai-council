# Providers

AI Council routes each generation request to the provider and model selected for its stage. The workflow owns the workload lock, attempt budget and cloud consent. The adapter handles connection, cancellation checks, response bounds and public errors.

| Capability | Ollama | Codex CLI |
| --- | --- | --- |
| Health | Loopback version probe | Local CLI version and ChatGPT login status |
| Models | Installed local tags from the running daemon | Exact reviewed model IDs for this adapter |
| Output | Streaming text and optional JSON Schema | Final text from JSONL and optional JSON Schema |
| Generation controls | Context, temperature, top-p, seed and keep-alive | Model and reasoning effort |
| Cancellation | Before dispatch and between streamed packets | Before dispatch. An in-flight result may finish and be checkpointed within the deadline. |
| Usage | Provider nanoseconds and token counts, plus client stream timing | Token counts reported by the completed turn |

## Ollama

Run Ollama on `127.0.0.1:11434`. Use `python -m ai_council models` to discover available local tags. The adapter rejects known cloud tags and remote aliases, requests the local variant explicitly and disables truncation and context shifting. Model capabilities can report a declared context ceiling when metadata provides one. The adapter enforces its configured context by checking a conservative UTF-8 byte budget before sending the prompt. The benchmark report separately tracks model memory fit. [Ollama generate](https://docs.ollama.com/api/generate) · [Hardware compatibility](HARDWARE_COMPATIBILITY.md)

The adapter passes JSON Schema through when requested. It streams visible response fragments and captures usage from the terminal packet. Silent requests remain subject to the configured timeout. A completed response must contain nonempty text and must fit the response limit. The adapter accepts bounded generation controls and a keep-alive of zero to one hour. Explicit unload requests use zero keep-alive. [Ollama streaming](https://docs.ollama.com/api/streaming) · [Ollama usage fields](https://docs.ollama.com/api/usage)

## Codex CLI

Use the native executable and an existing ChatGPT login. The current reviewed policy supports CLI `0.172.0` and the exact model ID `gpt-6.2-sol`. The app passes that model explicitly even when no override is supplied. The adapter rejects unreviewed versions and model identifiers before sending a prompt. Review the CLI flags, feature keys and text-only event grammar before adding a release or model to the policy. Account access for a reviewed model is checked by Codex when the request runs. [CLI reference](https://developers.openai.com/codex/cli/reference/) · [CLI release](https://github.com/openai/codex/releases/tag/rust-v0.172.0)

Each generation runs in a temporary directory, sends the task on stdin and sets read-only, strict, ephemeral execution. The adapter uses ChatGPT authentication, excludes alternate credential and endpoint variables, disables tool features and rejects unrecognized or tool activity events. It uses only the completed user-visible answer after parsing. There is no automatic provider or model fallback. Current browser workflows preview each exact task payload and receive separate approval. A future cloud stage that supplies a separate output schema must include that schema in its consent manifest. [Non-interactive mode](https://developers.openai.com/codex/noninteractive/)

The approval, version and authentication checks take place before generation. Once the subprocess starts, the current worker can retain a valid returned checkpoint even if cancellation arrives. On timeout, transport failure or process loss the ledger may record an ambiguous attempt and block recovery of that operation.

## Codex App Server compatibility

The optional App Server integration remains disabled. On this Windows host, the native CLI selected by `find_codex(None)` reported `0.177.4`, outside the current CLI adapter's allowlist. The offline protocol probe explicitly used a separate, already installed native `0.172.0` executable from the local App Server daemon release directory. It launched a standalone stdio process, with an empty workspace, a fresh credential store under a disposable `CODEX_HOME`, an allowlisted child environment, disabled plugins and telemetry, and HTTP proxies set to a closed loopback port. [App Server guide](https://learn.chatgpt.com/docs/app-server#protocol) · [Pinned protocol](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/app-server/README.md)

To reproduce, use the native pinned executable as `$pinnedAppServer` in PowerShell, with the isolated home and working directory described above. Run `& $pinnedAppServer --version`, `& $pinnedAppServer app-server generate-json-schema --out .\schemas` and `& $pinnedAppServer app-server --listen stdio:// --strict-config`. Send an `initialize` request with synthetic `clientInfo` and experimental APIs disabled, wait for the response, send the `initialized` notification, then request `thread/list` with `limit: 1`. The pinned process reported Windows, returned an empty list and a null next cursor, and exited with code 0 after stdin closed. It created local databases under the disposable home. No auth file or session directory was created. The probe sent no login, model, or turn requests. [Initialization protocol](https://learn.chatgpt.com/docs/app-server#initialization)

The local checkout's ignored probe script reproduces the isolated setup and validates the approval and interruption schemas. Run `python .council-local/t17_app_server_probe.py $pinnedAppServer` from the repository root.

Generated schemas for `0.172.0` expose ephemeral threads, a sandbox policy, an approval policy, explicit model selection, and a turn output schema. They also expose text delta and token-usage notifications tied to a turn. A `turn/interrupt` request carries `threadId` and `turnId`. The empty acknowledgment confirms the request, while the subsequent `turn/completed` notification reports the final outcome, including `interrupted`. No in-flight interruption was exercised. A future adapter must resolve cancellation and checkpoint races using terminal events and classify transport loss without a terminal result as ambiguous. [Turns and streaming](https://learn.chatgpt.com/docs/app-server#turns)

The command, file-change and permission approval schemas describe server requests during execution. AI Council's consent remains a separate decision before any cloud dispatch, covering the exact payload, destination, model, and any supplied output schema. A future adapter must prove that tool calls, permission grants, project and user context, persistent session data, and raw diagnostics are excluded under the same privacy policy as the CLI. This offline probe verified only transport, empty history and protocol shapes. Enabling App Server requires separate authorization for a specified synthetic ChatGPT-backed acceptance run to test startup privacy, text-only output, usage, approval handling, and in-flight interruption. LM Studio and llama.cpp remain disabled. Provider selection never switches automatically. [Execution approvals](https://learn.chatgpt.com/docs/app-server#approvals)

## Adapter errors and measurements

`ProviderError` exposes a public message, a typed `code`, a `retryable` hint and an attempt `outcome`. A pre-dispatch failure can be reported as `not_dispatched`. A confirmed failure after dispatch can be recorded as `failed`. An unsettled generation is `ambiguous`. The ledger and consent policy determine whether a future attempt can proceed. Provider stderr, raw HTTP response errors and credential details stay out of public errors.

`Generation.usage` retains provider-specific counters for existing exports and benchmarks. `Generation.metrics` gives the same observed values common names where available, including `input_tokens`, `output_tokens` and durations in nanoseconds. Missing counters are omitted. Ollama client timing fields end in `_ms`. A Codex model recorded on a result is the exact requested model ID. The CLI's JSONL result supplies no audited model version or separate provider timing.

## Verification

`python -m unittest discover -s tests -p test_providers.py -v` checks the adapters with provider fixtures and a local Python subprocess for the transport. Version and help commands were also checked against the installed Codex CLI. A live cloud smoke test for this adapter revision requires fresh authorization. Earlier live provider results are recorded in [development status](DEVELOPMENT_STATUS.md).
