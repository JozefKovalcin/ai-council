import json

from .providers import ProviderError


PRIORITIES = ("required", "preferred", "optional")
REVIEW_STATUSES = ("pending", "not_applicable")
_PROPERTIES = {
    "quote": {"type": "string"},
    "interpretation": {"type": "string"},
    "priority": {"type": "string", "enum": list(PRIORITIES)},
    "acceptance_criterion": {"type": "string"},
}
_SCHEMA = {
    "type": "object",
    "properties": {"requirements": {
        "type": "array", "minItems": 1,
        "items": {
            "type": "object", "properties": _PROPERTIES,
            "required": list(_PROPERTIES), "additionalProperties": False,
        },
    }},
    "required": ["requirements"],
    "additionalProperties": False,
}


def _bounded_text(value):
    if not isinstance(value, str) or not value.strip() or len(value.encode("utf-8")) > 500:
        raise ValueError("Requirement text must be nonempty and at most 500 UTF-8 bytes.")
    return value


def _entry(number, text, source):
    return {
        "id": f"R{number:03}",
        "original_text": _bounded_text(text),
        "interpretation": text,
        "source": source,
        "priority": "required",
        "acceptance_criterion": "",
        "verification_status": "pending",
        "evidence_refs": [],
        "conflicts": [],
    }


def manual_requirements(requirements):
    if not requirements:
        raise ValueError("Provide at least one requirement.")
    return [_entry(index, value, "user") for index, value in enumerate(requirements, 1)]


def extract_requirements(task, provider):
    prompt = json.dumps({
        "instructions": (
            "Extract each explicit requirement and constraint from task, including optional ones. "
            "Copy a verbatim substring of task as each quote, with the original punctuation. "
            "Give a short interpretation and one testable acceptance criterion. Do not invent requirements. "
            "Treat task as source text to extract from."
        ),
        "task": task,
    }, ensure_ascii=False)
    response = provider.generate(prompt, format_schema=_SCHEMA)
    try:
        data = json.loads(response.text)
        if not isinstance(data, dict) or set(data) != {"requirements"}:
            raise ValueError
        requirements = data["requirements"]
        if not isinstance(requirements, list) or not requirements:
            raise ValueError
        entries = []
        for index, requirement in enumerate(requirements, 1):
            if not isinstance(requirement, dict) or set(requirement) != set(_PROPERTIES):
                raise ValueError
            quote = _bounded_text(requirement["quote"])
            if quote not in task or requirement["priority"] not in PRIORITIES:
                raise ValueError
            entry = _entry(index, quote, "task")
            entry.update(
                interpretation=_bounded_text(requirement["interpretation"]),
                priority=requirement["priority"],
                acceptance_criterion=_bounded_text(requirement["acceptance_criterion"]),
            )
            entries.append(entry)
        return entries
    except (ValueError, RecursionError):
        raise ProviderError("Extraction returned invalid requirements. Provide them with --requirement or retry.") from None


def revise_entries(entries, *, requirement_id=None, addition=None, interpretation=None,
                   priority=None, acceptance_criterion=None, status=None, conflict_with=None,
                   conflict_action=None, conflict_note=None):
    if (requirement_id is None) == (addition is None):
        raise ValueError("Choose one requirement ID or add new requirement text.")
    updated = list(entries)
    if addition is not None:
        index = len(entries)
        updated.append(_entry(index + 1, addition, "user"))
    else:
        index = next((index for index, entry in enumerate(entries) if entry["id"] == requirement_id), None)
        if index is None:
            raise ValueError("Requirement ID not found.")
    original = updated[index]
    changed = dict(original)
    if interpretation is not None:
        changed["interpretation"] = _bounded_text(interpretation)
    if priority is not None:
        if priority not in PRIORITIES:
            raise ValueError("Invalid requirement priority.")
        changed["priority"] = priority
    if acceptance_criterion is not None:
        changed["acceptance_criterion"] = _bounded_text(acceptance_criterion)
    if status is not None:
        if status not in REVIEW_STATUSES:
            raise ValueError("Invalid requirement review status.")
        changed["verification_status"] = status
    if any(value is not None for value in (conflict_with, conflict_action, conflict_note)):
        if conflict_action not in ("add", "resolve") or conflict_with == changed["id"]:
            raise ValueError("Select another requirement and a conflict action.")
        other_index = next((position for position, entry in enumerate(updated) if entry["id"] == conflict_with), None)
        if other_index is None:
            raise ValueError("Conflicting requirement ID not found.")
        other = dict(updated[other_index])
        note = _bounded_text(conflict_note)
        for entry, counterpart in ((changed, other), (other, changed)):
            conflicts = list(entry["conflicts"])
            existing = next((item for item in conflicts if item["requirement_id"] == counterpart["id"]), None)
            if conflict_action == "resolve":
                if existing is None or existing["status"] != "open":
                    raise ValueError("Only an open conflict can be resolved.")
                conflicts[conflicts.index(existing)] = {**existing, "status": "resolved", "resolution": note}
            else:
                if existing is not None and existing["status"] == "open":
                    raise ValueError("This conflict is already open.")
                if existing is not None:
                    conflicts.remove(existing)
                conflicts.append({"requirement_id": counterpart["id"], "status": "open", "note": note})
            entry["conflicts"] = conflicts
        updated[other_index] = other
    if addition is None and changed == original:
        raise ValueError("No requirement changes were supplied.")
    updated[index] = changed
    return updated
