from .findings import _parse_dialogue_json
from .providers import ProviderError, cloud_provider_label


_DECISIONS = ("accept", "reject", "unresolved")
_SOURCES = ("task", "ollama_proposal", "none")
_PROPERTIES = {
    "finding_id": {"type": "string"},
    "decision": {"type": "string", "enum": list(_DECISIONS)},
    "reason": {"type": "string"},
    "source": {"type": "string", "enum": list(_SOURCES)},
    "quote": {"type": "string"},
}
REBUTTAL_SCHEMA = {
    "type": "object",
    "properties": {"responses": {
        "type": "array",
        "items": {
            "type": "object", "properties": _PROPERTIES,
            "required": list(_PROPERTIES), "additionalProperties": False,
        },
    }},
    "required": ["responses"],
    "additionalProperties": False,
}


def parse_rebuttal(
    raw, findings, task, proposal, *, hybrid=False, downgrade_invalid_citations=False,
    cloud_proposal_stages=None,
):
    if cloud_proposal_stages is not None:
        cloud_stages = tuple(cloud_proposal_stages)
        expected = {item["id"] for item in findings if item["source"] in ("task", "ollama_proposal")}
    else:
        cloud_stages = ("codex_proposal",) if hybrid else ()
        expected = {item["id"] for item in findings if item["source"] != "codex_proposal"}
    sources = {"task": task, "ollama_proposal": proposal}
    body = _parse_dialogue_json(raw, "The proposer returned invalid rebuttal JSON.")
    if not isinstance(body, dict) or set(body) != {"responses"} or not isinstance(body["responses"], list):
        raise ProviderError("The proposer returned an invalid rebuttal report.")
    responses = {}
    for item in body["responses"]:
        if not isinstance(item, dict) or set(item) != set(_PROPERTIES):
            raise ProviderError("The proposer returned an invalid rebuttal.")
        finding_id = item["finding_id"]
        if not isinstance(finding_id, str) or finding_id not in expected or finding_id in responses:
            raise ProviderError("A rebuttal cites an unknown or duplicate finding.")
        if item["decision"] not in _DECISIONS or item["source"] not in _SOURCES:
            raise ProviderError("A rebuttal has an unknown decision or source.")
        reason, quote = item["reason"], item["quote"]
        try:
            valid = isinstance(reason, str) and reason.strip() and len(reason.encode("utf-8")) <= 500
            valid = valid and isinstance(quote, str) and len(quote.encode("utf-8")) <= 500
        except UnicodeEncodeError:
            valid = False
        if not valid:
            raise ProviderError("A rebuttal has missing or oversized text.")
        if item["source"] == "none":
            if quote:
                raise ProviderError("A rebuttal quote needs a source.")
        elif not quote.strip() or quote not in sources[item["source"]]:
            if not downgrade_invalid_citations or not quote.strip():
                raise ProviderError("A rebuttal quote does not match the selected source.")
            item = {
                **item, "decision": "unresolved", "source": "none", "quote": "",
                "reason": "The rebuttal quote did not match the selected source.",
            }
        responses[finding_id] = {**item, "proposal_author": "ollama", "responded_by": "ollama"}
    if set(responses) != expected:
        raise ProviderError("The proposer must respond exactly once to every assigned finding.")
    result = []
    for finding in findings:
        finding_id = finding["id"]
        if finding_id in responses:
            result.append(responses[finding_id])
        if cloud_proposal_stages is not None:
            source = finding["source"]
            if source in cloud_stages:
                author = source.partition(":")[2] or source
                result.append({
                    "finding_id": finding_id, "decision": "unresolved", "proposal_author": author,
                    "responded_by": None, "source": "none", "quote": "",
                    "reason": f"No {cloud_provider_label(author)} rebuttal was requested within the configured cloud budget.",
                })
            elif source == "task":
                for stage in cloud_stages:
                    author = stage.partition(":")[2] or stage
                    result.append({
                        "finding_id": finding_id, "decision": "unresolved", "proposal_author": author,
                        "responded_by": None, "source": "none", "quote": "",
                        "reason": f"No {cloud_provider_label(author)} rebuttal was requested within the configured cloud budget.",
                    })
        elif hybrid and finding["source"] in ("task", "codex_proposal"):
            result.append({
                "finding_id": finding_id, "decision": "unresolved", "proposal_author": "codex",
                "responded_by": None, "source": "none", "quote": "",
                "reason": "No Codex rebuttal was requested within the two-call budget.",
            })
    return result


def rebuttal_report(steps, task, findings, *, hybrid, cloud_proposal_stages=None):
    stages = {step["stage"]: step for step in steps}
    if "rebuttal" not in stages:
        if "revision" in stages:
            raise ProviderError("The saved revision is missing its rebuttal.")
        return {}
    if findings is None or "ollama_proposal" not in stages:
        raise ProviderError("The stored rebuttal is missing its structured review or original proposal.")
    proposal = stages["ollama_proposal"]["text"]
    response = stages["rebuttal"]
    responses = parse_rebuttal(
        response["text"], findings, task, proposal, hybrid=hybrid,
        cloud_proposal_stages=cloud_proposal_stages,
    )
    generated = any(item["responded_by"] is not None for item in responses)
    if responses != response.get("rebuttals") or response["provider"] != ("ollama" if generated else "system"):
        raise ProviderError("The stored rebuttal does not match its saved responses.")
    report = {"rebuttals": responses}
    if "revision" in stages:
        targets = [item["finding_id"] for item in responses if item["decision"] == "accept"]
        revision = stages["revision"]
        if revision["provider"] != ("ollama" if targets else "system") or (not targets and revision["text"] != proposal):
            raise ProviderError("The saved revision does not match the rebuttal decisions.")
        report["revision_targets"] = targets
    return report
