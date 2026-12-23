import json

from .providers import ProviderError


_CATEGORIES = ("requirement_gap", "contradiction", "assumption", "unsupported_claim", "technical_risk", "tradeoff")
_SEVERITIES = ("critical", "important", "minor")
_SOURCES = ("task", "ollama_proposal", "codex_proposal")
_MAX_FINDINGS = 6
_PROPERTIES = {
    "category": {"type": "string", "enum": list(_CATEGORIES)},
    "severity": {"type": "string", "enum": list(_SEVERITIES)},
    "requirement_ids": {"type": "array", "items": {"type": "string"}},
    "source": {"type": "string", "enum": list(_SOURCES)},
    "quote": {"type": "string"},
    "summary": {"type": "string"},
    "recommendation": {"type": "string"},
}
REVIEW_SCHEMA = {
    "type": "object",
    "properties": {"findings": {
        "type": "array", "maxItems": _MAX_FINDINGS,
        "items": {
            "type": "object", "properties": _PROPERTIES,
            "required": list(_PROPERTIES), "additionalProperties": False,
        },
    }},
    "required": ["findings"],
    "additionalProperties": False,
}


class _DuplicateKey(ValueError):
    pass


def _unique_keys(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise _DuplicateKey()
        value[key] = item
    return value


def _parse_dialogue_json(raw, invalid_message):
    try:
        return json.loads(raw, object_pairs_hook=_unique_keys)
    except _DuplicateKey:
        raise ProviderError("The model response contains a duplicate JSON key.", code="invalid_output",
                            outcome="failed") from None
    except (ValueError, RecursionError):
        raise ProviderError(invalid_message) from None


def parse_review(raw, inputs, *, sources=_SOURCES, citation_rejections=None):
    known_ids = {entry["id"] for entry in inputs.get("requirements", ())}
    body = _parse_dialogue_json(raw, "The reviewer returned invalid JSON.")
    if not isinstance(body, dict) or set(body) != {"findings"}:
        raise ProviderError("The reviewer returned an invalid findings report.")
    findings = body["findings"]
    if not isinstance(findings, list) or len(findings) > _MAX_FINDINGS:
        raise ProviderError("The reviewer returned an invalid findings list.")

    validated = []
    seen = set()
    for item in findings:
        if not isinstance(item, dict) or set(item) != set(_PROPERTIES):
            raise ProviderError("The reviewer returned an invalid finding.")
        if item["category"] not in _CATEGORIES or item["severity"] not in _SEVERITIES:
            raise ProviderError("The reviewer returned an unknown category or severity.")
        for field in ("quote", "summary", "recommendation"):
            value = item[field]
            try:
                valid = isinstance(value, str) and value.strip() and len(value.encode("utf-8")) <= 500
            except UnicodeEncodeError:
                valid = False
            if not valid:
                raise ProviderError("A finding has missing or oversized text.")
        source = item["source"]
        ids = item["requirement_ids"]
        if not isinstance(ids, list) or not all(isinstance(value, str) and value in known_ids for value in ids):
            raise ProviderError("A finding cites an unknown requirement.")
        if source not in sources or item["quote"] not in inputs.get(source, ""):
            reason = "A finding quote does not match an available task or proposal."
            if citation_rejections is None:
                raise ProviderError(reason)
            citation_rejections.append({"summary": item["summary"], "reason": reason})
            continue
        key = (
            item["category"], item["severity"], source, item["quote"], frozenset(ids),
            item["summary"], item["recommendation"],
        )
        if key in seen:
            continue
        seen.add(key)
        validated.append({
            **item, "requirement_ids": list(dict.fromkeys(ids)), "id": f"F{len(validated) + 1:03}",
            "classification": "assumption" if item["category"] == "assumption" else "unverified",
        })
    return validated


def review_details(raw, inputs, *, quarantine=False, sources=_SOURCES):
    rejected = [] if quarantine else None
    valid = parse_review(raw, inputs, sources=sources, citation_rejections=rejected)
    return {
        "findings": valid,
        **({"rejected_findings": [{**item, "round": 1} for item in rejected]} if rejected else {}),
    }


def findings_report(steps, task, requirements, *, quarantine=False, council_config=None):
    if council_config is not None:
        proposal_stages = tuple(
            step["stage"] for step in steps
            if step["stage"] == "ollama_proposal" or step["stage"].startswith("cloud_proposal:")
        )
        review_steps = [
            step for step in steps
            if (step["stage"] == "cross_examination" or step["stage"].startswith("cloud_review:"))
            and "findings" in step
        ]
        if not review_steps:
            return {}
        if requirements is None:
            raise ProviderError("The approved revision for the stored review is missing.")
        sources = ("task", *proposal_stages)
        inputs = {"task": task, "requirements": requirements}
        inputs.update({step["stage"]: step["text"] for step in steps if step["stage"] in proposal_stages})
        all_findings = []
        all_rejected = []
        seen = set()
        for review in review_steps:
            try:
                details = review_details(review["text"], inputs, quarantine=True, sources=sources)
            except ProviderError as error:
                raise ProviderError(f"The stored review is invalid. {error}") from None
            if details["findings"] != review["findings"] or details.get("rejected_findings") != review.get("rejected_findings"):
                raise ProviderError("The stored review does not match its saved findings.")
            for item in details["findings"]:
                key = (
                    item["category"], item["severity"], item["source"], item["quote"],
                    frozenset(item["requirement_ids"]), item["summary"], item["recommendation"],
                )
                if key in seen:
                    continue
                seen.add(key)
                all_findings.append({**item, "id": f"F{len(all_findings) + 1:03}"})
            if details.get("rejected_findings"):
                all_rejected.extend(details["rejected_findings"])
        return {
            "findings": all_findings,
            **({"rejected_findings": all_rejected} if all_rejected else {}),
            "unresolved_assumptions": [item for item in all_findings if item["classification"] == "assumption"],
        }
    review = next((step for step in steps if step["stage"] == "cross_examination" and "findings" in step), None)
    if review is None:
        return {}
    if requirements is None:
        raise ProviderError("The approved revision for the stored review is missing.")
    inputs = {"task": task, "requirements": requirements}
    inputs.update({step["stage"]: step["text"] for step in steps if step["stage"] in _SOURCES[1:]})
    try:
        details = review_details(review["text"], inputs, quarantine=quarantine)
    except ProviderError as error:
        raise ProviderError(f"The stored review is invalid. {error}") from None
    if details["findings"] != review["findings"] or details.get("rejected_findings") != review.get("rejected_findings"):
        raise ProviderError("The stored review does not match its saved findings.")
    return {
        **details,
        "unresolved_assumptions": [item for item in details["findings"] if item["classification"] == "assumption"],
    }
