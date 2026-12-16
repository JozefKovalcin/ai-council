import json
import unittest
from unittest.mock import patch

from ai_council.benchmark_dataset import (
    LOCALES,
    QUALITY_VERSION,
    load_quality_suite,
    quality_prompt_sha256,
    render_quality_prompt,
    score_quality_output,
)


EXPECTED_IDS = {
    "master-prompt": ("MP-READ", "MP-REPORT", "MP-DRY", "MP-RECOVER"),
    "requirement-extraction": ("RE-CHECKSUM", "RE-LOCAL", "RE-EXIT"),
    "missing-requirements": ("MR-ROLLBACK", "MR-IDEMPOTENT"),
    "architecture": ("AR-SQLITE", "AR-SNAPSHOT"),
    "technical-errors": ("TE-FLUSH", "TE-CSV"),
    "logical-reasoning": ("LR-ONE", "LR-THREE"),
    "contradictions": ("CO-RETAIN", "CO-DELETE"),
    "critical-review": ("CR-CANCEL", "CR-RETRY"),
    "hallucination-detection": ("HD-BINARY", "HD-NETWORK"),
    "structured-json": ("JS-17", "JS-24"),
    "long-context": ("LC-183", "LC-402", "LC-791"),
    "language-quality": ("LQ-START", "LQ-ACCESS", "LQ-HELP"),
}
EXACT_ANSWERS = {
    "structured-json": {
        "en": 'Desk says "ready".\nUse the blue tray.',
        "sk": 'Pult hlási "hotovo".\nPouži modrý zásobník.',
    },
    "long-context": {"en": "CEDAR|LANTERN|QUARTZ", "sk": "CEDAR|LANTERN|QUARTZ"},
}
LONG_CONTEXT_HASHES = {
    "en": "d983497b3bb36452c0ba439910f97d558aabcd767ce3cac24ce99b8f823b7218",
    "sk": "f0026afec2f39de5bfb82dd837a01e6251ae9672eaee6fc1f7b2e612cc1ce04f",
}


class BenchmarkDatasetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixtures = {fixture.id: fixture for fixture in load_quality_suite()}

    def test_quality_v1_contains_bilingual_cases_and_human_rubrics(self):
        self.assertEqual(QUALITY_VERSION, "quality-v1")
        self.assertEqual(set(self.fixtures), set(EXPECTED_IDS))
        for case, ids in EXPECTED_IDS.items():
            fixture = self.fixtures[case]
            with self.subTest(case=case):
                self.assertEqual(fixture.expected_ids, ids)
                self.assertEqual(fixture.expected_answer, EXACT_ANSWERS.get(case))
                self.assertGreaterEqual(len(fixture.rubric), 2)
                self.assertNotEqual(fixture.prompts["en"], fixture.prompts["sk"])
                for locale in LOCALES:
                    prompt = render_quality_prompt(fixture, locale)
                    for identifier in (*ids, *fixture.distractor_ids):
                        self.assertIn(identifier, prompt)
                    for criterion in fixture.rubric:
                        self.assertNotIn(criterion, prompt)

    def test_scores_reference_ids_omissions_and_distractors_in_each_locale(self):
        for case, ids in EXPECTED_IDS.items():
            fixture = self.fixtures[case]
            for locale in LOCALES:
                # The answer is a stub for cases with human-scored prose.
                answer = EXACT_ANSWERS.get(case, {}).get(locale, "Test stub.")
                with self.subTest(case=case, locale=locale):
                    good = json.dumps({"ids": ids[::-1], "answer": answer}, ensure_ascii=False)
                    score = score_quality_output(fixture, locale, good)
                    self.assertTrue(score.deterministic_pass)
                    self.assertEqual(score.matched_ids, ids)
                    self.assertEqual(score.answer_matches, True if case in EXACT_ANSWERS else None)

                    distractor = fixture.distractor_ids[0]
                    bad = json.dumps({"ids": [*ids[1:], distractor], "answer": answer})
                    score = score_quality_output(fixture, locale, bad)
                    self.assertTrue(score.json_valid)
                    self.assertTrue(score.shape_valid)
                    self.assertFalse(score.deterministic_pass)
                    self.assertEqual(score.matched_ids, ids[1:])
                    self.assertEqual(score.missing_ids, ids[:1])
                    self.assertEqual(score.unexpected_ids, (distractor,))

    def test_distinguishes_invalid_json_wrong_shape_and_wrong_exact_answer(self):
        fixture = self.fixtures["structured-json"]
        invalid_json = (
            'Here is the result: {"ids":[],"answer":"done"}',
            '```json\n{"ids":[],"answer":"done"}\n```',
            '{"ids":["JS-17",],"answer":"done"}',
            '{"ids":["JS-17"],"ids":["JS-24"],"answer":"done"}',
            '{"ids":[],"answer":NaN}',
        )
        for output in invalid_json:
            with self.subTest(output=output):
                score = score_quality_output(fixture, "sk", output)
                self.assertFalse(score.json_valid)
                self.assertFalse(score.shape_valid)
                self.assertFalse(score.deterministic_pass)

        invalid_shapes = (
            '["JS-17", "JS-24"]',
            '{"ids":["JS-17", "JS-17"],"answer":"done"}',
            '{"ids":["JS-17", 24],"answer":"done"}',
            '{"ids":[],"answer":"   "}',
            '{"ids":[],"answer":"done","extra":false}',
        )
        for output in invalid_shapes:
            with self.subTest(output=output):
                score = score_quality_output(fixture, "sk", output)
                self.assertTrue(score.json_valid)
                self.assertFalse(score.shape_valid)
                self.assertFalse(score.deterministic_pass)

        output = json.dumps({"ids": ["JS-17", "JS-24"], "answer": 'Pult hlasi "hotovo". Pouzi modry zasobnik.'})
        score = score_quality_output(fixture, "sk", output)
        self.assertTrue(score.shape_valid)
        self.assertEqual(score.missing_ids, ())
        self.assertIs(score.answer_matches, False)
        self.assertFalse(score.deterministic_pass)

    def test_long_context_filler_preserves_probes_at_head_middle_and_tail(self):
        fixture = self.fixtures["long-context"]
        for locale in LOCALES:
            with self.subTest(locale=locale):
                control = render_quality_prompt(fixture, locale)
                filled = render_quality_prompt(fixture, locale, distractor_rows=257)
                keys = ("LC-183", "ARC-0001", "ARC-0128", "LC-402", "ARC-0129", "ARC-0257", "LC-791")
                positions = [filled.index(key) for key in keys]
                self.assertEqual(sorted(positions), positions)
                self.assertEqual(filled.count("ARC-"), 257)
                self.assertNotIn("ARC-", control)
                self.assertEqual(quality_prompt_sha256(filled), LONG_CONTEXT_HASHES[locale])
                self.assertNotEqual(quality_prompt_sha256(filled), quality_prompt_sha256(control))

        output = '{"ids":["LC-183", "LC-402", "LC-791"],"answer":"QUARTZ|LANTERN|CEDAR"}'
        score = score_quality_output(fixture, "en", output)
        self.assertTrue(score.shape_valid)
        self.assertIs(score.answer_matches, False)
        self.assertFalse(score.deterministic_pass)

    def test_rejects_unsupported_render_arguments(self):
        fixture = self.fixtures["long-context"]
        for rows in (-1, 4097, True):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                render_quality_prompt(fixture, "en", distractor_rows=rows)
        with self.assertRaises(ValueError):
            render_quality_prompt(fixture, "fr")
        with self.assertRaises(ValueError):
            render_quality_prompt(self.fixtures["architecture"], "en", distractor_rows=4)

    def test_rejects_malformed_dataset_metadata(self):
        fixture = {
            "id": "test",
            "expected_ids": ["T-1"],
            "distractor_ids": ["T-2"],
            "rubric": ["Review each selected ID."],
            "prompts": {"en": ["Prompt."], "sk": ["Zadanie."]},
        }
        cases = (
            ({"version": "unknown", "fixtures": [fixture]}, "manifest"),
            ({"version": QUALITY_VERSION, "fixtures": [fixture, fixture]}, "Duplicate"),
            ({"version": QUALITY_VERSION, "fixtures": [{**fixture, "distractor_ids": ["T-1"]}]}, "fixture"),
            ({"version": QUALITY_VERSION, "fixtures": [{**fixture, "prompts": {"en": ["Prompt."]}}]}, "fixture"),
        )
        for manifest, message in cases:
            with self.subTest(message=message), patch("ai_council.benchmark_dataset.files") as files:
                files.return_value.joinpath.return_value.read_text.return_value = json.dumps(manifest)
                with self.assertRaisesRegex(ValueError, message):
                    load_quality_suite()
