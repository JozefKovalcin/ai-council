import json

from .findings import _unique_keys
from .providers import ProviderError


_STATUSES = ("covered", "partial", "unresolved")
_PROPERTIES = {
    "target_id": {"type": "string"},
    "status": {"type": "string", "enum": list(_STATUSES)},
    "reason": {"type": "string"},
    "quote": {"type": "string"},
}
VERIFICATION_SCHEMA = {
    "type": "object",
    "properties": {"assessments": {
        "type": "array",
        "items": {
            "type": "object", "properties": _PROPERTIES,
            "required": list(_PROPERTIES), "additionalProperties": False,
        },
    }},
    "required": ["assessments"],
    "additionalProperties": False,
}


def verification_targets(requirements, findings):
    return [
        {"id": "task", "kind": "task"},
        *(
            {"id": entry["id"], "kind": "requirement", "interpretation": entry["interpretation"],
             "acceptance_criterion": entry["acceptance_criterion"], "priority": entry["priority"]}
            for entry in requirements if entry["verification_status"] != "not_applicable"
        ),
        *(
            {"id": entry["id"], "kind": "finding", "summary": entry["summary"],
             "recommendation": entry["recommendation"]}
            for entry in findings if entry["severity"] == "critical"
        ),
    ]


def parse_verification(raw, targets, synthesis, *, downgrade_invalid_citations=False):
    expected = {target["id"]: target["kind"] for target in targets}
    try:
        body = json.loads(raw, object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError):
        raise ProviderError("The final reviewer returned invalid JSON.") from None
    if not isinstance(body, dict) or set(body) != {"assessments"} or not isinstance(body["assessments"], list):
        raise ProviderError("The final reviewer returned an invalid assessment report.")
    assessments = {}
    for item in body["assessments"]:
        if not isinstance(item, dict) or set(item) != set(_PROPERTIES):
            raise ProviderError("The final reviewer returned an invalid assessment.")
        target = item["target_id"]
        if not isinstance(target, str) or target not in expected or target in assessments:
            raise ProviderError("A final assessment cites an unknown or duplicate target.")
        status, reason, quote = item["status"], item["reason"], item["quote"]
        if status not in _STATUSES:
            raise ProviderError("A final assessment has an unknown coverage status.")
        try:
            valid = isinstance(reason, str) and reason.strip() and len(reason.encode("utf-8")) <= 500
            valid = valid and isinstance(quote, str) and len(quote.encode("utf-8")) <= 500
        except UnicodeEncodeError:
            valid = False
        if not valid and not downgrade_invalid_citations:
            raise ProviderError("A final assessment has missing or oversized text.")
        citation_error = None
        if not valid:
            citation_error = "The final assessment reason or quote was missing or exceeded the text limit."
        elif quote and (not quote.strip() or quote not in synthesis):
            citation_error = "A final assessment quote does not match the synthesized prompt."
        elif status in ("covered", "partial") and not quote:
            citation_error = "A coverage claim needs an exact quote from the synthesized prompt."
        if citation_error:
            if not downgrade_invalid_citations:
                raise ProviderError(citation_error)
            item = {**item, "status": "unresolved", "reason": citation_error, "quote": ""}
        assessments[target] = {**item, "kind": expected[target]}
    if set(assessments) != set(expected):
        raise ProviderError("Every verification target needs exactly one assessment.")
    ordered = [assessments[target] for target in expected]
    unresolved = [item["target_id"] for item in ordered if item["status"] != "covered"]
    return {
        "status": "unresolved" if unresolved else "covered",
        "assessments": ordered,
        "unresolved_targets": unresolved,
    }


def verification_report(steps, requirements, findings, *, downgrade_invalid_citations=False):
    stages = {step["stage"]: step for step in steps}
    if "final_verification" not in stages:
        return {}
    if requirements is None or findings is None or "synthesis" not in stages:
        raise ProviderError("The stored final assessment is missing its input checkpoints.")
    step = stages["final_verification"]
    report = parse_verification(
        step["text"], verification_targets(requirements, findings), stages["synthesis"]["text"],
        downgrade_invalid_citations=downgrade_invalid_citations,
    )
    if step["provider"] != "ollama" or step.get("final_verification") != report:
        raise ProviderError("The stored final assessment does not match its saved report.")
    return {"final_verification": report}
