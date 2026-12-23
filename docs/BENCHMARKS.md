# Ollama benchmark

The benchmark streams a fixed requirement-extraction fixture with a JSON schema. The reference answer has three mandatory IDs. The validator checks schema shape and exact requirement selection separately. This fixture measures allocation at each configured context size and does not fill the context window.

```powershell
.\scripts\measure-benchmark.ps1 -Model 'gpt-oss:20b','gemma4:12b','qwen3.8:27b','mimo-v2.6:9b','qwen3.5:9b' -Context 4096,8192,16384,32768 -VramCapacityBytes 17095983104
```

Run on an idle Ollama daemon. Each trial unloads its model before the next one. The 32K test requires full GPU residency at 8K and 16K, a supplied VRAM capacity, and at least 1 GiB of projected headroom. The projection is a guard subject to available memory at inference time.

The wrapper saves `benchmark.json` and `hardware-samples.json` in `.council-local`. Each trial includes UTC Unix millisecond timestamps for matching the one-second hardware samples. Ollama's residency data and the Windows adapter counters are separate measurements. Windows adapter memory includes other workloads. Ollama utilization is the busiest sampled engine for an identified Ollama process on that adapter.

The first sweep is an operational and structured-output check. Cold and warm repetitions, context-filling tests, English and Slovak quality tasks, model-to-model comparisons and Codex baselines belong to the full evaluation.

## Initial RX 9070 XT sweep

The 2026-12-05 sweep used native Ollama 0.40.21 with ROCm 7.1 and the installed quantizations. Seventeen trials generated schema-valid JSON. Fourteen selected all and only the mandatory IDs. The initial MiMo 8K trial returned HTTP 500. The 32K guard skipped Qwen 3.8 after CPU offloading at the lower tiers and skipped MiMo because its 8K measurement was missing.

Load, first token, and wall time are in seconds. Throughput is in tokens per second. Memory values are peak observed GiB from approximately one-second Windows samples on the discrete adapter and system-wide. Placement uses Ollama's residency data. The VRAM column includes the Windows desktop and other processes. The initial sampler did not capture per-process GPU engine utilization.

| Model | Context | Placement | Load s | First token s | Wall s | Prompt tok/s | Gen tok/s | Peak VRAM GiB | Peak RAM GiB | IDs match |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| GPT-OSS 20B | 4096 | GPU | 40.24 | 41.08 | 42.61 | 165.25 | 29.79 | 15.54 | 30.67 | Yes |
| GPT-OSS 20B | 8192 | GPU | 37.20 | 37.83 | 39.57 | 230.64 | 32.86 | 15.07 | 30.96 | Yes |
| GPT-OSS 20B | 16384 | GPU | 37.14 | 37.95 | 40.07 | 166.14 | 29.98 | 15.40 | 30.54 | Yes |
| GPT-OSS 20B | 32768 | GPU | 36.54 | 37.25 | 39.21 | 193.04 | 29.17 | 15.34 | 30.91 | Yes |
| Gemma 4 12B | 4096 | GPU | 10.64 | 10.91 | 11.37 | 243.84 | 87.77 | 13.99 | 22.89 | Yes |
| Gemma 4 12B | 8192 | GPU | 10.08 | 10.33 | 10.76 | 288.53 | 85.09 | 15.06 | 22.89 | Yes |
| Gemma 4 12B | 16384 | GPU | 10.56 | 10.87 | 11.40 | 220.86 | 38.64 | 14.93 | 23.51 | Yes |
| Gemma 4 12B | 32768 | GPU | 9.56 | 9.81 | 10.28 | 267.37 | 80.73 | 14.83 | 23.04 | Yes |
| Qwen 3.8 27B | 4096 | GPU + CPU | 55.24 | 56.91 | 61.19 | 36.76 | 7.42 | 15.49 | 31.05 | Yes |
| Qwen 3.8 27B | 8192 | GPU + CPU | 21.25 | 22.79 | 26.57 | 39.49 | 8.36 | 15.19 | 30.90 | Yes |
| Qwen 3.8 27B | 16384 | GPU + CPU | 22.58 | 24.42 | 27.95 | 32.93 | 8.94 | 15.54 | 31.04 | Yes |
| MiMo V2.6 9B | 4096 | GPU | 9.15 | 9.36 | 9.95 | 276.98 | 34.95 | 12.31 | 14.85 | Yes |
| MiMo V2.6 9B | 16384 | GPU | 8.19 | 8.38 | 8.72 | 331.13 | 55.48 | 12.63 | 15.33 | Yes |
| Qwen 3.5 9B | 4096 | GPU | 8.14 | 8.35 | 9.09 | 293.77 | 42.06 | 12.16 | 15.43 | No |
| Qwen 3.5 9B | 8192 | GPU | 7.53 | 7.75 | 8.12 | 276.25 | 51.61 | 12.36 | 15.68 | Yes |
| Qwen 3.5 9B | 16384 | GPU | 8.02 | 8.24 | 8.57 | 278.26 | 45.48 | 13.23 | 15.72 | No |
| Qwen 3.5 9B | 32768 | GPU | 7.99 | 8.19 | 8.47 | 303.74 | 51.88 | 13.38 | 15.72 | No |

Use the native ROCm backend for the next evaluation. Gemma 4 12B at 8K is the initial Quick candidate because it completed the real hybrid workflow and matched the reference IDs in all four trials. GPT-OSS 20B appears suitable as a heavier reviewer when it can stay loaded between stages. Qwen 3.8 27B used CPU offload and nearly all visible system RAM, so leave it out of the default profile until longer-task quality and alternative quantization can justify that cost. Give Qwen 3.5 9B's outputs deterministic validation when using it for requirements. These assignments are provisional.

## MiMo retry

The retry completed at 8K, 16K, and 32K with GPU residency. It selected the exact IDs at 16K. The 8K and 32K responses generated valid JSON and missed the exact requirement check. The initial HTTP 500 remains in the original run artifact.

| Context | First token s | Gen tok/s | Peak VRAM GiB | Peak RAM GiB | Peak Ollama engine |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 8192 | 7.88 | 65.51 | 12.26 | 16.31 | 31.82% |
| 16384 | 8.10 | 71.29 | 12.86 | 16.53 | 24.84% |
| 32768 | 7.95 | 65.46 | 13.26 | 16.67 | 24.61% |

These are peak samples of the busiest Ollama GPU engine on the discrete adapter. The Windows sampler refreshed process instances between samples to capture newly created runners. The direct Available Bytes counter was unavailable, so RAM readings use the Windows operating system's reported free physical memory.

## 8K repeat with GPU utilization

The repeat completed on all five models. Each returned valid JSON and the exact IDs on this trial. Differences from the earlier timings include runtime and system cache state. One trial per context cannot establish repeatability or rank general answer quality.

| Model | Placement | Load s | First token s | Prompt tok/s | Gen tok/s | Peak VRAM GiB | Peak RAM GiB | Peak Ollama engine |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| GPT-OSS 20B | GPU | 15.56 | 16.61 | 123.71 | 28.19 | 15.44 | 27.01 | 93.31% |
| Gemma 4 12B | GPU | 10.43 | 10.66 | 286.92 | 86.01 | 14.61 | 19.73 | 27.31% |
| Qwen 3.8 27B | GPU + CPU | 27.10 | 28.78 | 36.11 | 8.75 | 15.44 | 30.96 | 76.91% |
| MiMo V2.6 9B | GPU | 10.53 | 10.77 | 268.74 | 69.44 | 12.12 | 16.37 | 18.48% |
| Qwen 3.5 9B | GPU | 7.86 | 8.05 | 348.98 | 67.98 | 11.85 | 16.21 | 24.11% |

Raw results and samples are retained locally under `.council-local`, `.council-local/benchmark-retry`, and `.council-local/benchmark-8k-repeat`.

## Quality benchmark preparation

The [quality dataset](../ai_council/benchmark_data/README.md) contains 12 synthetic cases in English and Slovak. Use `quality-benchmark` from the repository root with the project virtual environment active. Start with one installed tag and one case. Reserve the host for benchmarking while any timed trial is active.

```powershell
New-Item -ItemType Directory -Force .council-local | Out-Null
python -m ai_council models
python -m ai_council quality-benchmark --model gemma4:12b --context 8192 --fixture logical-reasoning --locale en --warm > .council-local/quality-reasoning.json
python -m ai_council quality-benchmark --model gemma4:12b --context 16384 --fixture long-context --locale sk --distractor-rows 128 > .council-local/quality-context.json
```

The commands above are reproduction steps for a host with a reachable Ollama daemon. Repeat `--model`, `--fixture` or `--locale` to select more entries. Omitting fixture and locale filters selects the full bilingual suite. Run the quality harness separately at 4096, 8192 and 16384. The existing operational measurement script remains the guarded route for 32768. Its lower-tier residency requirements and VRAM headroom guard still apply.

The quality report includes a run ID, raw trial IDs, suite version, case, locale, archive row count, exact prompt hash, model digest and quantization from the local inventory, engine version, and separate requested and observed context sizes. It records the timeout and requests temperature 0, seed 42, and a 120-second keep-alive. A cold trial starts with an empty list from Ollama's running-models endpoint. This definition allows operating-system file caching. With `--warm`, the harness repeats the same case after observing the same model loaded at the requested context. Each pair releases its model before the next pair. A missing model, unconfirmed warm state and exceeded adapter byte budget produce explicit skipped rows.

The archive row count controls the synthetic input size. The adapter's byte guard bounds the input and may reject prompts before dispatch. Compare context coverage using the provider-reported input token count for each successful trial. Unknown counts remain null. Prompt bytes and configured context are independent report fields. The prompt specifies JSON, and the runner streams the unconstrained response to measure whether a model follows that instruction. Generation completion, deterministic quality checks, and pending human review are recorded independently. Mask model labels before applying the human rubric to the saved answers.

The report records provider timing, throughput and Ollama's post-generation placement when those observations are available. Peak dedicated VRAM, system RAM, GPU utilization and driver fields remain null in the quality harness. The PowerShell hardware sampler above collects those peaks for the operational benchmark. Report the sampler window, observed adapter and driver independently when adding hardware observations to future quality trials. Leave unsupported counters unknown.

### December 16 local quality trials

Ollama 0.40.21 completed 42 generations from 13:15:10 to 13:21:58 UTC, with 21 cold and 21 warm runs and zero cloud attempts. All 42 observed context sizes matched their requested tiers. The four reports recorded the installed model digests and quantizations, with no digest changes between reports for the same tag. The matrix covers three of 12 cases and four of 24 fixture-language combinations.

| Report in `.council-local` | Run ID | Fixture, locale and requested context | Completed | Valid JSON and shape | Deterministic passes |
| --- | --- | --- | ---: | ---: | ---: |
| `t07-quality-gemma-en-8192.json` | `e55065b945f44a4988400ca9c80e722a` | Logical reasoning, EN, 8192 | 2 | 0 | 0 |
| `t07-quality-json-bilingual-8192.json` | `07ed2058c0f34ac4818aba8d24a0d56e` | Structured JSON, SK and EN, 8192 | 20 | 14 | 12 |
| `t07-quality-json-sk-4096.json` | `c8339649f7ea494dbd4bed409403943b` | Structured JSON, SK, 4096 | 10 | 6 | 6 |
| `t07-quality-long-sk-16384.json` | `073a741424544beaaea993969e83b29a` | Long context, SK, 16384 | 10 | 6 | 4 |

Trial IDs append `-0001`, `-0002`, and so on to the run ID in report order. Each cold/warm pair had the same deterministic outcome. All 42 generations await human review.

| Model | Quantization | Cold / warm | Matched context trials at 4096 / 8192 / 16384 | Ollama placement | Valid JSON and shape | Deterministic passes | SK long-context input tokens |
| --- | --- | ---: | ---: | --- | ---: | ---: | ---: |
| `gemma4:12b` | Q4_K_M | 5 / 5 | 2 / 6 / 2 | GPU | 0 / 10 | 0 / 10 | 4076 |
| `gpt-oss:20b` | MXFP4 | 4 / 4 | 2 / 4 / 2 | GPU | 2 / 8 | 2 / 8 | 3489 |
| `mimo-v2.6:9b` | Q4_K_M | 4 / 4 | 2 / 4 / 2 | GPU | 8 / 8 | 6 / 8 | 4082 |
| `qwen3.8:27b` | Q4_K_M | 4 / 4 | 2 / 4 / 2 | GPU + CPU | 8 / 8 | 8 / 8 | 4085 |
| `qwen3.5:9b` | Q4_K_M | 4 / 4 | 2 / 4 / 2 | GPU | 8 / 8 | 6 / 8 | 4085 |

Input counts ranged from 183 to 235 at 4096 and 115 to 235 at 8192. At 16384, the 128-row prompt occupied 3489–4085 provider-reported input tokens, or 21–25% of the observed context. The runs establish coverage for these prompts and leave near-capacity quality and repeatability open. No quality trial requested 32768.

The next table uses the same Slovak structured-JSON fixture at 8192 for each tag. Values are cold / warm for a single pair. First response timing starts at request dispatch and ends at the first visible response token. GPT-OSS reported a first stream token at 16.214 / 0.048 seconds before the visible response at 16.475 / 0.309 seconds. Ollama recorded zero cached input tokens for every cold request and a positive cache count for every warm request. The warm prompt rates include cached tokens in the numerator.

| Model | Trial suffixes | Load s | First response s | Wall s | Prompt tok/s | Gen tok/s |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| `gpt-oss:20b` | `0009` / `0010` | 14.345 / 0.008 | 16.475 / 0.309 | 17.050 / 0.743 | 127.81 / 18163.55 | 131.97 / 130.85 |
| `gemma4:12b` | `0017` / `0018` | 9.069 / 0.004 | 9.249 / 0.076 | 9.784 / 0.595 | 1140.91 / 2686.95 | 130.31 / 130.75 |
| `qwen3.8:27b` | `0013` / `0014` | 17.541 / 0.008 | 18.768 / 0.197 | 21.460 / 2.179 | 155.43 / 1094.63 | 21.80 / 29.02 |
| `mimo-v2.6:9b` | `0005` / `0006` | 6.763 / 0.008 | 6.879 / 0.053 | 7.498 / 0.512 | 1636.37 / 6490.09 | 96.78 / 97.19 |
| `qwen3.5:9b` | `0001` / `0002` | 10.319 / 0.010 | 10.602 / 0.040 | 11.404 / 0.655 | 723.41 / 6727.98 | 82.10 / 88.81 |

The quality artifacts report Ollama placement and post-generation resident bytes. They have no driver version, peak dedicated VRAM, peak system RAM, or GPU engine utilization. The historical December 5 telemetry windows do not overlap these trials. Operational samples from December 16 must also be matched to the trial timestamps before publishing peaks.

### December 16 operational sweep

The `.council-local/t07-hardware-20261216/benchmark.json` report records 20 planned trials with the schema-constrained `mandatory_requirements_v1` fixture. All 19 dispatched trials generated valid JSON at the requested context. Fifteen matched all three reference IDs. The 32768 guard skipped `qwen3.8:27b` because its 8192 and 16384 runs had split GPU/CPU placement. The report marks the full matrix incomplete. Ollama reported GPU placement for every completed trial of the other four models. The fixture used 57–115 input tokens.

The accompanying `hardware-samples.json` records 204 samples from 13:23:13.352 to 13:26:48.519 UTC, with a median spacing of 1.057 seconds. The table joins each trial to samples whose UTC millisecond timestamps fall within its recorded start and finish. The VRAM and engine peaks come from the active adapter instance `luid_0x00000000_0x00011aa3_phys_0`. That instance accounted for the multi-GiB dedicated allocation and all positive Ollama engine readings. The artifact has no adapter-to-device-name map. Dedicated usage includes other processes, and RAM is system-wide. Engine values are the busiest sampled Ollama engine, with 4–16 engine observations per completed trial. A peak of 0.00% means the sampler found no nonzero reading in that window. The short generation segments can occur between samples.

| Model | Context | Samples | Load s | First response s | Wall s | Prompt tok/s | Gen tok/s | Peak VRAM GiB | Peak RAM GiB | Peak engine % | IDs match |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `qwen3.5:9b` | 4096 | 7 | 7.22 | 7.82 | 8.11 | 100.60 | 89.85 | 8.50 | 19.22 | 1.21 | Yes |
| `qwen3.5:9b` | 8192 | 6 | 6.46 | 6.58 | 6.80 | 591.13 | 94.43 | 8.33 | 18.68 | 1.22 | No |
| `qwen3.5:9b` | 16384 | 7 | 6.77 | 6.87 | 7.23 | 635.93 | 91.75 | 8.51 | 18.68 | 2.19 | No |
| `qwen3.5:9b` | 32768 | 6 | 6.69 | 6.79 | 7.27 | 651.32 | 80.64 | 9.05 | 18.61 | 4.18 | Yes |
| `mimo-v2.6:9b` | 4096 | 7 | 7.22 | 7.32 | 7.63 | 563.93 | 88.34 | 8.26 | 18.45 | 2.35 | No |
| `mimo-v2.6:9b` | 8192 | 7 | 6.90 | 7.00 | 7.31 | 567.71 | 85.10 | 8.36 | 19.33 | 1.28 | Yes |
| `mimo-v2.6:9b` | 16384 | 6 | 6.48 | 6.58 | 6.91 | 583.81 | 72.96 | 7.36 | 18.39 | 0.00 | Yes |
| `mimo-v2.6:9b` | 32768 | 7 | 6.68 | 6.78 | 7.06 | 627.64 | 96.77 | 9.30 | 18.61 | 24.00 | No |
| `gemma4:12b` | 4096 | 9 | 9.10 | 9.22 | 9.45 | 533.03 | 141.17 | 10.50 | 21.16 | 3.59 | Yes |
| `gemma4:12b` | 8192 | 9 | 9.24 | 9.37 | 9.61 | 509.99 | 140.93 | 10.95 | 21.26 | 6.48 | Yes |
| `gemma4:12b` | 16384 | 9 | 8.51 | 8.63 | 8.86 | 529.78 | 138.72 | 11.51 | 21.35 | 6.23 | Yes |
| `gemma4:12b` | 32768 | 9 | 8.65 | 8.79 | 9.10 | 532.22 | 143.59 | 11.61 | 21.31 | 3.82 | Yes |
| `gpt-oss:20b` | 4096 | 11 | 11.46 | 11.89 | 12.10 | 1303.34 | 128.97 | 14.27 | 26.41 | 1.90 | Yes |
| `gpt-oss:20b` | 8192 | 13 | 13.08 | 13.42 | 13.69 | 1241.44 | 124.65 | 14.90 | 26.51 | 1.93 | Yes |
| `gpt-oss:20b` | 16384 | 12 | 12.30 | 12.78 | 12.98 | 1367.09 | 125.26 | 14.32 | 26.44 | 0.00 | Yes |
| `gpt-oss:20b` | 32768 | 12 | 12.27 | 12.61 | 12.83 | 1370.06 | 124.46 | 14.18 | 26.10 | 0.00 | Yes |
| `qwen3.8:27b` | 4096 | 18 | 17.23 | 17.91 | 19.04 | 90.41 | 29.79 | 15.41 | 30.56 | 16.99 | Yes |
| `qwen3.8:27b` | 8192 | 17 | 16.52 | 17.16 | 18.35 | 95.92 | 28.24 | 15.44 | 29.97 | 28.22 | Yes |
| `qwen3.8:27b` | 16384 | 17 | 15.77 | 16.48 | 17.75 | 85.06 | 26.00 | 15.26 | 30.11 | 21.66 | Yes |

The sampler captured dedicated adapter bytes, busiest sampled Ollama engine percentage, and system RAM. Its JSON does not identify whether each RAM sample came from Available Bytes or the operating system fallback. Shared GPU memory, per-process VRAM, CPU utilization, and driver and backend versions are absent from this capture. Placement is an Ollama observation. The December 5 driver and backend inventory is documented separately in [Hardware compatibility](HARDWARE_COMPATIBILITY.md).

T07 remains open for near-capacity quality trials, the remaining fixture and locale combinations, independent cold/warm repetitions, and blinded review. The Codex and hybrid comparison requires explicit cloud authorization.

### Bilingual cold-run matrix at 8192

Twenty reports in `.council-local/t07-matrix-*-8192.json` cover 120 model, fixture and locale combinations. The December 21 continuation added 60 attempts starting at Gemma block 3. It completed both remaining Gemma blocks and all four blocks each for GPT-OSS and Qwen 3.8. Across the two batches, 115 generations succeeded and 49 passed strict deterministic scoring. There were zero Codex requests.

| Model | Quantization | Generations completed / attempted | Strict passes / attempted | Placement on successful trials |
| --- | --- | ---: | ---: | --- |
| `gemma4:12b` | Q4_K_M | 24 / 24 | 0 / 24 | GPU |
| `gpt-oss:20b` | MXFP4 | 24 / 24 | 14 / 24 | GPU |
| `mimo-v2.6:9b` | Q4_K_M | 21 / 24 | 6 / 24 | GPU |
| `qwen3.5:9b` | Q4_K_M | 24 / 24 | 9 / 24 | GPU |
| `qwen3.8:27b` | Q4_K_M | 22 / 24 | 20 / 24 | GPU + CPU |

All successful trials reported context 8192. The reports agree on the Ollama 0.40.21 engine version, on the prompt hash across models for each of the 24 fixture-language combinations, and on each model's digest across its blocks. Gemma produced no response that passed the fixture's JSON validity check. Qwen 3.8 exceeded the 100-second timeout on both master-prompt languages. Three MiMo generations failed in the earlier batch. Those five attempts remain in the denominator.

To reproduce Gemma block 3, run the following command against idle local Ollama and save its JSON output to a fresh file.

```powershell
python -m ai_council quality-benchmark --model gemma4:12b --context 8192 --locale sk --locale en --fixture contradictions --fixture critical-review --fixture hallucination-detection --timeout 100
```

Each block groups three consecutive cases in the versioned suite and runs each in Slovak and English. The remaining block groups are `master-prompt`, `requirement-extraction`, `missing-requirements` for block 1, `architecture`, `technical-errors`, `logical-reasoning` for block 2, and `structured-json`, `long-context`, `language-quality` for block 4. The local summary and provenance checks are `python .council-local/summarize-t07-matrix.py` and `python .council-local/check-t07-provenance.py`.

This matrix uses one cold run per combination and no added distractor rows. The reports lack matched hardware peaks. It establishes format-sensitive quality at 8192 on this fixture set. Warm repetitions, near-capacity inputs, blinded evaluation and the Codex/hybrid comparison are pending. The matrix alone cannot establish a memory-safe fallback policy.

### Gemma cold and warm repeats with long Slovak inputs

On December 21, Ollama 0.40.21 ran two sequential cold/warm pairs per context using `gemma4:12b` Q4_K_M and the `long-context` fixture. All eight generations completed at the requested context. All eight failed JSON validation and strict scoring. Each pair used the same prompt hash as its repeat and all reports recorded the same model digest. The runner logged zero truncation on each generation. There were zero Codex requests.

| Context | Archive rows | Prompt bytes / adapter limit | Input tokens / context share | Cached input tokens (warm) | Wall s (cold) | Wall s (warm) | Ollama GPU residency bytes |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 8192 | 70 | 5479 / 5492 | 2336 / 28.5% | 2335 | 11.15–15.48 | 0.631–0.637 | 1454553168 |
| 16384 | 188 | 13621 / 13684 | 5876 / 35.9% | 5875 | 11.53–11.65 | 0.615–0.632 | 1471330384 |

These are the largest archive-row counts the current adapter accepts for this fixture and locale. The next row raises the prompts to 5548 and 13690 bytes respectively. To measure near-capacity quality, the benchmark needs a tokenizer-aware input allowance that preserves output headroom and checks for truncation. The warm timings include reuse of virtually the entire prompt and apply to identical-prompt replay. Ollama reports residency after generation. Peak dedicated VRAM, system RAM and GPU utilization were unmeasured, so the results do not establish memory headroom for a fallback policy.

Raw reports are in `.council-local/t12-gemma-capacity-20261221-130125`. To reproduce, run each command twice against idle local Ollama and save each report to a fresh file. Each command unloads its model after the pair.

```powershell
python -m ai_council quality-benchmark --model gemma4:12b --context 8192 --locale sk --fixture long-context --distractor-rows 70 --warm --timeout 100
python -m ai_council quality-benchmark --model gemma4:12b --context 16384 --locale sk --fixture long-context --distractor-rows 188 --warm --timeout 100
```

### Gemma near-capacity pilot at 8192

The December 21 pilot used the Slovak `long-context` fixture with 232 archive rows and Gemma 4 12B Q4_K_M on Ollama 0.40.21. A one-token calibration request measured 7196 input tokens. After unload, the cold run and identical warm replay reported the same 7196 tokens at context 8192, filling 87.8% with 996 tokens left and a 512-token generation cap. The requests used the exact 16657-byte prompt with truncation and context shifting disabled. The runner logged zero truncation. The fixture-only runner leaves the application's prompt byte limit intact. The tagged Ollama source describes [request handling](https://github.com/ollama/ollama/blob/v0.40.21/server/routes.go#L707-L733) and [runner context enforcement](https://github.com/ollama/ollama/blob/v0.40.21/llm/llama_server.go#L289-L347).

| Trial | Input tokens | Cached input tokens | Output tokens | Wall s | Strict pass |
| --- | ---: | ---: | ---: | ---: | --- |
| Cold | 7196 | 0 | 61 | 12.078 | No |
| Warm | 7196 | 7195 | 61 | 0.554 | No |

Ollama reported GPU placement and 1454553168 resident VRAM bytes after each generation. Windows CIM and performance counters were unavailable, so the hardware sample report is empty. Peak dedicated VRAM, system RAM and GPU utilization remain unknown. The pilot used zero Codex calls, unloaded the model and stopped its temporary Ollama daemon. These observations leave the memory-aware fallback threshold open.

The local reports are in `.council-local/t12-near-capacity-20261221-211619`. The follow-up below adds a RAM sampler, an 8K repeat and a 16K pair.

### Gemma 16K pilot and 8K repeat with system RAM

The next sequential batch used the same Slovak fixture, model digest and Ollama version. Native Windows `GlobalMemoryStatusEx` sampled system-wide physical RAM used approximately every 250 ms inside each generation window. Both contexts completed without truncation. All four responses failed strict scoring. No cloud requests were made.

| Context | Archive rows | Prompt bytes | Input tokens | State | Cached tokens | Wall s | RAM samples | Peak sampled RAM GiB | Ollama GPU residency bytes |
| ---: | ---: | ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: |
| 8192 | 232 | 16657 | 7196 | Cold | 0 | 12.011 | 47 | 22.43 | 1454553168 |
| 8192 | 232 | 16657 | 7196 | Warm | 7195 | 0.514 | 2 | 22.73 | 1454553168 |
| 16384 | 473 | 33286 | 14426 | Cold | 0 | 14.983 | 59 | 22.05 | 1471330384 |
| 16384 | 473 | 33286 | 14426 | Warm | 14425 | 0.528 | 3 | 22.37 | 1471330384 |

Ollama reported GPU placement throughout. The residency bytes are post-generation snapshots. Peak dedicated adapter VRAM and GPU utilization remain unmeasured. RAM samples include other processes, and the shorter warm windows provide fewer observations. This evidence does not set a fallback threshold.

Reports are in `.council-local/t12-near-capacity-8k-20261221-212059` and `.council-local/t12-near-capacity-16k-20261221-212004`. Repeat with `& scripts/measure-near-capacity.ps1 -RunDirectory .council-local/t12-gemma-repeat -Context 16384` using a fresh directory. Set `-Context 8192` for the 8K fixture. Each run unloads the model and stops its temporary daemon.

### GPT-OSS 20B near-capacity at 8192 and 16384

The MXFP4 model with digest beginning `f38aa0c53da5` used 268 Slovak archive rows and a 19141-byte prompt after two calibration probes. The exact prompt occupied 6989 input tokens (85.3% of context). Both scored trials completed without truncation and failed strict scoring. Ollama reported GPU placement and 12743805500 resident VRAM bytes after each generation.

The 16K run used 550 archive rows and a 38599-byte prompt after two calibration probes. It measured 14039 input tokens (85.7%). Both scored trials completed without truncation and passed strict scoring. Ollama recorded GPU placement with 12752194108 resident VRAM bytes after generation.

| Context | State | Cached tokens | Output tokens | Wall s | RAM samples | Peak sampled RAM GiB | Strict pass |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |
| 8192 | Cold | 0 | 90 | 13.430 | 53 | 26.31 | No |
| 8192 | Warm | 6988 | 89 | 0.745 | 3 | 25.53 | No |
| 16384 | Cold | 0 | 75 | 14.845 | 59 | 26.54 | Yes |
| 16384 | Warm | 14038 | 75 | 0.706 | 3 | 25.63 | Yes |

Each context has one cold/warm pair and uses a different input length. The results describe these fixtures and leave broader quality ranking open. The residency values and system-wide RAM samples use the Gemma batch methodology. Dedicated adapter VRAM peaks remain unknown. Reports are in `.council-local/t12-near-capacity-gpt-oss-8k-20261221-212250` and `.council-local/t12-near-capacity-gpt-oss-16k-20261221-212641`.

The 16K run used the tracked Windows entry point. Choose a new report directory for each run. The runner requires local Ollama 0.40.21 and the selected model already installed.

```powershell
& scripts/measure-near-capacity.ps1 -RunDirectory .council-local/t12-gpt-oss-repeat -Context 16384 -Model gpt-oss:20b
```

### Dedicated adapter samples at 16384

Two independent GPT-OSS runs and one Gemma run each calibrated the same Slovak fixture, unloaded after calibration, then ran a cold and a warm generation. All six generations stopped normally with Ollama reporting GPU residency. GPT-OSS used 14039 input tokens and passed all four strict checks. Gemma used 14426 input tokens and failed both strict checks.

| Model | Run | Idle dedicated GiB | Cold samples | Cold peak dedicated GiB | Cold peak system RAM GiB | Warm peak system RAM GiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| GPT-OSS 20B | 1 | 1.40 | 16 | 14.08 | 23.85 | 23.07 |
| GPT-OSS 20B | 2 | 1.38 | 15 | 14.06 | 23.49 | 22.97 |
| Gemma 4 12B | 1 | 1.42–1.57 | 15 | 10.79 | 19.40 | 19.70 |

The Windows `GPU Adapter Memory\Dedicated Usage` samples identified `luid_0x00000000_0x0001271d_phys_0` as the sole adapter with a substantial increase during each cold generation. The increase above the maximum of three idle samples was 12.68 GiB in both GPT-OSS runs and 9.23 GiB in the Gemma run. These adapter-wide measurements include the desktop and other processes. The captures do not map the LUID to a physical device name or provide per-process accounting. The sampler took readings about 1.14 seconds apart. All three warm windows lasted 0.70–0.77 seconds and contained zero readings, so warm and overall dedicated VRAM peaks remain unmeasured.

The engine's post-generation resident VRAM was 12,752,204,594 bytes for GPT-OSS and 1,471,330,384 bytes for Gemma. Those values have a different scope from the Windows adapter peaks. The measurements cover one host, one context and two models. Memory-aware fallback remains open.

Use a new report directory and run one model at a time. On this host the GPU counter required a shell outside the managed sandbox. The command writes the raw Windows samples to `hardware-samples.json` and the joined trial results to `pilot.json`.

```powershell
& scripts/measure-near-capacity.ps1 -RunDirectory .council-local/t12-gpt-oss-vram-repeat -Context 16384 -Model gpt-oss:20b -SampleDedicatedVram
```

Use `-Model gemma4:12b` to reproduce the Gemma trial. The local reports are `.council-local/t12-gpt-oss-16k-vram-20261223-145225`, `.council-local/t12-gpt-oss-20b-16k-vram-20261223-145445` and `.council-local/t12-gemma4-12b-16k-vram-20261223-145610`.

### Subsecond dedicated adapter sampling

The same command now reuses a Windows PDH query and samples approximately every 100 ms. It timestamps reads against the same UTC clock as the generation windows. Both 16K pairs completed on Ollama 0.40.21 with GPU residency. GPT-OSS passed both strict checks, while Gemma missed both.

| Model | Idle dedicated GiB | Cold duration | Cold samples | Cold peak GiB | Warm duration | Warm samples | Warm peak GiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Gemma 4 12B | 1.73 | 16.616 s | 166 | 11.24 | 0.682 s | 7 | 11.18 |
| GPT-OSS 20B | 1.83 | 17.307 s | 172 | 14.51 | 0.755 s | 8 | 14.51 |

These are observed adapter-wide maxima for one cold/warm pair per model with the faster sampler. Query cadence does not establish how often the driver updates its counters. Additional repeats and measurements under a representative desktop load are needed before selecting a runtime admission or fallback threshold. The raw counters could be read from the host shell. When counter access fails, the benchmark records dedicated VRAM as unavailable.

The two reports and raw samples are under `C:/Users/jozef/Documents/Codex/2026-12-23/nad/work/AI-Council/.council-local` in `t12-pdh-utc-gemma-16k-20261223-195825` and `t12-pdh-utc-gpt-oss-16k-20261223-195927`.

A GPT-OSS 20B pair at the default 8K context recorded 15.59 GiB cold and 15.44 GiB warm, with 158 and 12 samples. The idle reading was 3.13 GiB, compared with 1.83 GiB in the 16K run. Relative to the respective idle readings, observed peaks rose by 12.46 GiB at 8K and 12.68 GiB at 16K. Both 8K strict checks passed. The report is in `t12-pdh-utc-gpt-oss-8k-20261223-200855` under the same directory. Repeat 8K with a comparable idle baseline before comparing context sizes.

### December 23 live T07 repeatability & Codex Arm A baseline

Three sequential checks ran on 2026-12-23 on the RX 9070 XT host (one local Ollama workload at a time, clean unload confirmed after each run):

1. **Gemma 4 12B 8K near-capacity repeat** (`.council-local/t07-pdh-gemma-8k-20261223/pilot.json`, `long-context`, SK, 232 archive rows, 7,196 input tokens, Ollama 0.40.21, GPU residency):
   - Cold: `12.698 s` total (`8.830 s` load), `0` cached tokens, peak system RAM `21.13 GiB` (`22,690,766,848` bytes), strict pass = No.
   - Warm: `0.589 s` total (`0.004 s` load), `7,195` cached tokens, peak system RAM `21.40 GiB` (`22,974,881,792` bytes), strict pass = No.
   - Note: Windows PDH counter `\GPU Adapter Memory(*)\Dedicated Usage` returned `counter_unavailable` during this run (`dedicated_vram_samples: 0`), so dedicated VRAM peak remains unrecorded for this repeat.
2. **Three-model bilingual `requirement-extraction` cold/warm quality run** (`.council-local/t07-quality-re-warm-20261223.json`, run ID `2038db162ff04e80aefae9f503939474`, context `8192`, Ollama 0.40.21, unconstrained JSON, 0 cloud calls, clean unload `MODELS_STILL_LOADED:0`):

| Model | Locale | State | Wall s | Load s | Gen tok/s | Input / cached tok | JSON valid | Strict pass | Placement |
| --- | --- | --- | ---: | ---: | ---: | ---: | --- | --- | --- |
| `gemma4:12b` | en | cold / warm | 9.318 / 0.863 | 8.301 / 0.003 | 128.64 / 129.35 | 156 / 0 & 151 | No / No | No / No | GPU |
| `gemma4:12b` | sk | cold / warm | 9.790 / 1.437 | 8.297 / 0.003 | 112.36 / 111.62 | 244 / 0 & 239 | No / No | No / No | GPU |
| `gpt-oss:20b` | en | cold / warm | 13.637 / 0.733 | 12.018 / 0.004 | 112.83 / 118.87 | 207 / 0 & 206 | Yes / Yes | No / No | GPU |
| `gpt-oss:20b` | sk | cold / warm | 13.396 / 1.642 | 11.569 / 0.003 | 115.90 / 116.52 | 298 / 0 & 297 | No / No | No / No | GPU |
| `qwen3.5:9b` | en | cold / warm | 7.754 / 0.703 | 6.832 / 0.004 | 90.43 / 90.64 | 155 / 0 & 151 | Yes / Yes | No / No | GPU |
| `qwen3.5:9b` | sk | cold / warm | 8.546 / 2.489 | 5.998 / 0.003 | 88.24 / 87.87 | 247 / 0 & 243 | Yes / Yes | No / No | GPU |

3. **Live Arm A cloud baseline (`requirement-extraction`, EN)** (`.council-local/t07-codex-re-en-20261223.json`, prompt SHA-256 `90f288dad27f8c6c24c2f59493ba82aaf9c7df9b9d90d607cfa6a8d3578c7af8`):
   - **Codex CLI `0.177.4` (`gpt-6.2-sol`, low reasoning effort):** `4.634 s`, `12,475` input tokens (`0` cached), `96` output tokens, JSON valid = **Yes**, shape valid = **Yes**, matched IDs = `RE-CHECKSUM`, `RE-LOCAL`, `RE-EXIT` (`0` missing, `0` unexpected), strict pass = **PASS**.
   - **Gemini CLI `0.74.1`:** installed and detected, but the live probe failed upstream because Gemini CLI `0.74.1` no longer supports individual Google accounts (`This client is no longer supported for Gemini Code Assist for individuals`; requires a Google Cloud / Enterprise account with `GOOGLE_CLOUD_PROJECT`). Arm A Gemini baseline remains pending an eligible GCP/Enterprise account.
