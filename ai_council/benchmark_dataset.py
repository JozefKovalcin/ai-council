"""Provider-independent quality fixtures and deterministic output checks."""

import json
from dataclasses import dataclass
from hashlib import sha256
from importlib.resources import files


QUALITY_VERSION = "quality-v1"
LOCALES = ("en", "sk")
_OUTPUT_INSTRUCTIONS = {
    "en": 'Return only a JSON object with exactly two keys: "ids" (an array of unique strings) '
    'and "answer" (a nonempty string, which can contain escaped newlines). Answer in English.',
    "sk": 'Vráť iba objekt JSON s presne dvoma kľúčmi: "ids" (pole jedinečných reťazcov) '
    'a "answer" (neprázdny reťazec, ktorý môže obsahovať zapísané znaky nového riadka). '
    'Odpovedz po slovensky.',
}
_DISTRACTOR_LIMIT = 4096


@dataclass(frozen=True)
class QualityFixture:
    id: str
    expected_ids: tuple[str, ...]
    distractor_ids: tuple[str, ...]
    rubric: tuple[str, ...]
    prompts: dict[str, tuple[str, ...]]
    expected_answer: dict[str, str] | None = None


@dataclass(frozen=True)
class QualityScore:
    json_valid: bool
    shape_valid: bool
    matched_ids: tuple[str, ...]
    missing_ids: tuple[str, ...]
    unexpected_ids: tuple[str, ...]
    answer_matches: bool | None

    @property
    def deterministic_pass(self) -> bool:
        return (
            self.shape_valid
            and not self.missing_ids
            and not self.unexpected_ids
            and self.answer_matches is not False
        )


def _unique_keys(pairs: list[tuple]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Repeated JSON key {key!r}")
        result[key] = value
    return result


def _reject_constant(_value: str):
    raise ValueError("Invalid JSON constant")


def _decode_json(raw: str):
    return json.loads(raw, object_pairs_hook=_unique_keys, parse_constant=_reject_constant)


def _nonempty_string(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _string_list(values) -> bool:
    return isinstance(values, list) and all(_nonempty_string(value) for value in values)


def _unique_strings(values) -> bool:
    return _string_list(values) and len(values) == len(set(values))


def _localized(values) -> bool:
    return isinstance(values, dict) and set(values) == set(LOCALES)


def _read_fixture(value) -> QualityFixture:
    required_keys = {"id", "expected_ids", "distractor_ids", "rubric", "prompts"}
    if not isinstance(value, dict) or set(value) - {"expected_answer"} != required_keys:
        raise ValueError("Invalid quality fixture fields")
    fixture_id = value["id"]
    expected = value["expected_ids"]
    distractors = value["distractor_ids"]
    rubric = value["rubric"]
    prompts = value["prompts"]
    expected_answer = value.get("expected_answer")
    part_count = 3 if fixture_id == "long-context" else 1
    if (
        not _nonempty_string(fixture_id)
        or not expected or not _unique_strings(expected)
        or not _unique_strings(distractors)
        or set(expected) & set(distractors)
        or not rubric or not _unique_strings(rubric)
        or not _localized(prompts)
        or any(not _string_list(parts) or len(parts) != part_count for parts in prompts.values())
        or ("expected_answer" in value and (
            not _localized(expected_answer)
            or not all(_nonempty_string(answer) for answer in expected_answer.values())
        ))
    ):
        raise ValueError(f"Invalid quality fixture {fixture_id!r}")
    return QualityFixture(
        fixture_id, tuple(expected), tuple(distractors), tuple(rubric),
        {locale: tuple(parts) for locale, parts in prompts.items()}, expected_answer,
    )


def load_quality_suite() -> tuple[QualityFixture, ...]:
    """Load the bundled versioned suite without contacting a provider."""
    data = files("ai_council").joinpath("benchmark_data", f"{QUALITY_VERSION}.json")
    suite = _decode_json(data.read_text(encoding="utf-8"))
    if (
        not isinstance(suite, dict) or set(suite) != {"version", "fixtures"}
        or suite["version"] != QUALITY_VERSION
        or not isinstance(suite["fixtures"], list) or not suite["fixtures"]
    ):
        raise ValueError("Invalid quality suite manifest")
    fixtures = tuple(_read_fixture(value) for value in suite["fixtures"])
    if len({fixture.id for fixture in fixtures}) != len(fixtures):
        raise ValueError("Duplicate quality fixture IDs")
    return fixtures


def _archive_row(locale: str, index: int) -> str:
    room, box = (index * 17) % 97 + 1, (index * 23) % 53 + 1
    if locale == "sk":
        return f"ARCHÍV ARC-{index:04d} | miestnosť {room:02d} | krabica {box:02d} | presun dokončený."
    return f"ARCHIVE ARC-{index:04d} | room {room:02d} | box {box:02d} | transfer completed."


def render_quality_prompt(
    fixture: QualityFixture, locale: str, *, distractor_rows: int = 0,
) -> str:
    """Render a provider payload with no reference IDs or rubric added to it."""
    if locale not in LOCALES:
        raise ValueError(f"Unsupported quality fixture locale {locale!r}")
    if type(distractor_rows) is not int or not 0 <= distractor_rows <= _DISTRACTOR_LIMIT:
        raise ValueError(f"distractor_rows must be an integer from 0 to {_DISTRACTOR_LIMIT}")
    parts = fixture.prompts[locale]
    if fixture.id == "long-context":
        midpoint = distractor_rows // 2
        parts = (
            parts[0],
            *(_archive_row(locale, index) for index in range(1, midpoint + 1)),
            parts[1],
            *(_archive_row(locale, index) for index in range(midpoint + 1, distractor_rows + 1)),
            parts[2],
        )
    elif distractor_rows:
        raise ValueError("Only the long-context fixture accepts distractor rows")
    return "\n\n".join((*parts, _OUTPUT_INSTRUCTIONS[locale]))


def quality_prompt_sha256(prompt: str) -> str:
    return sha256(prompt.encode("utf-8")).hexdigest()


def score_quality_output(fixture: QualityFixture, locale: str, output: str) -> QualityScore:
    """Check JSON and reference IDs. Prose criteria require a human reviewer."""
    if locale not in LOCALES:
        raise ValueError(f"Unsupported quality fixture locale {locale!r}")
    try:
        value = _decode_json(output)
    except (ValueError, RecursionError):
        return QualityScore(False, False, (), fixture.expected_ids, (), None)
    if (
        not isinstance(value, dict) or set(value) != {"ids", "answer"}
        or not _unique_strings(value["ids"]) or not _nonempty_string(value["answer"])
    ):
        return QualityScore(True, False, (), fixture.expected_ids, (), None)

    actual = set(value["ids"])
    expected = set(fixture.expected_ids)
    return QualityScore(
        True, True,
        tuple(identifier for identifier in fixture.expected_ids if identifier in actual),
        tuple(identifier for identifier in fixture.expected_ids if identifier not in actual),
        tuple(identifier for identifier in value["ids"] if identifier not in expected),
        None if fixture.expected_answer is None else value["answer"] == fixture.expected_answer[locale],
    )
