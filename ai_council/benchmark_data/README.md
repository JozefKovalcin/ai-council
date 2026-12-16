# Quality evaluation dataset v1

The suite contains 12 synthetic cases with equivalent English (`en`) and Slovak (`sk`) prompts. Case IDs follow Hardware Addendum §4. Use the same rendered prompt for each compared model or council configuration. Render prompts with `load_quality_suite()` and `render_quality_prompt()` in `ai_council.benchmark_dataset`. Pass only the rendered prompt to inference. Keep expected IDs, exact answers and rubric criteria with the evaluator.

| Case ID | Task | Reference check |
| --- | --- | --- |
| `master-prompt` | Complex master prompt creation | Preserve all mandatory constraints |
| `requirement-extraction` | Requirement extraction | Exclude optional and deferred items |
| `missing-requirements` | Missing requirement detection | Detect both deliberate omissions |
| `architecture` | Technical architecture design | Select local persistence and snapshot reads |
| `technical-errors` | Technical error detection | Detect both erroneous technical claims |
| `logical-reasoning` | Logical reasoning | Apply the supplied release conditions |
| `contradictions` | Contradiction detection | Identify both sides of the retention conflict |
| `critical-review` | Critical review | Select the two release blockers |
| `hallucination-detection` | Hallucination detection | Identify unsupported and contradicted claims |
| `structured-json` | Structured JSON generation | Match open tickets and exact multiline value |
| `long-context` | Long-context instruction following | Retrieve head, middle and tail records and order their codes |
| `language-quality` | Slovak and English language quality | Preserve notice facts and evaluate language with the rubric |

Use `score_quality_output()` on the raw answer. It checks strict JSON decoding, shape, unique IDs, missing IDs, unexpected IDs and exact text where the fixture defines it. A passing ID check demonstrates successful selection. Assess substantive coverage, correctness and prose with the rubric. To compare blindly, remove model and configuration labels, then mark each rubric criterion met or unmet using evidence from the answer. Save the observation with each mark and report it alongside the deterministic checks. Retain the case ID and locale with both results.

For `long-context`, set `distractor_rows` when rendering. Each row is a stable archive record, split before and after the middle probe. A zero-row render is a short control. Record the row count, version, locale and `quality_prompt_sha256()` of the exact rendered UTF-8 prompt. Record the actual prompt token count observed in the run separately from the row count and configured context limit. Run each comparison against the same prompt hash.

Run the offline checks from the repository root.

```powershell
python -m unittest discover -s tests -p test_benchmark_dataset.py -v
```

The suite and scorer run without a provider. The existing operational Ollama benchmark continues to use its original allocation fixture. Save any changed fixture semantics, prompt text, rubric or rendering algorithm as a new suite version to keep saved comparisons reproducible.
