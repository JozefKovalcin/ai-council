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
