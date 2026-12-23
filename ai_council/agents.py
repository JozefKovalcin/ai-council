"""Versioned configuration for agents that can be pinned to a council execution."""

import json
import re

from .providers import (
    ALL_PROVIDERS, CODEX_DEFAULT_MODEL, is_cloud_provider, supported_models_for_provider,
)


ROLES = (
    ("lead-architect", "Lead Architect", "ollama", "qwen3.8:27b", "ollama_proposal", "approved_input"),
    ("independent-analyst", "Independent Analyst", "ollama", "gemma4:12b", "ollama_proposal", "approved_input"),
    ("critical-reviewer", "Critical Reviewer", "ollama", "gpt-oss:20b", "cross_examination", "selected_proposals"),
    ("devils-advocate", "Devil's Advocate", "ollama", "gpt-oss:20b", "cross_examination", "selected_proposals"),
    ("requirements-auditor", "Requirements Auditor", "ollama", "qwen3.5:9b", "requirements_extraction", "approved_input"),
    ("technical-reviewer", "Technical Reviewer", "ollama", "mimo-v2.6:9b", "cross_examination", "selected_proposals"),
    ("evidence-verifier", "Evidence Verifier", "ollama", "qwen3.5:9b", "final_verification", "synthesis_and_findings"),
    ("prompt-engineer", "Prompt Engineer", "ollama", "qwen3.8:27b", "revision", "own_proposal_and_findings"),
    ("synthesis-agent", "Synthesis Agent", "codex", CODEX_DEFAULT_MODEL, "synthesis", "revisions_and_findings"),
    ("final-judge", "Final Judge", "codex", CODEX_DEFAULT_MODEL, "final_verification", "synthesis_and_findings"),
)
STAGES = frozenset({
    "intake", "requirements_extraction", "classification", "context_preparation", "ollama_proposal",
    "codex_proposal", "independent_proposals", "cross_examination", "rebuttal", "revision", "synthesis",
    "final_verification", "export",
})
SCOPES = frozenset({
    "approved_input", "selected_proposals", "own_proposal_and_findings", "revisions_and_findings",
    "synthesis_and_findings",
})
CAPABILITIES = frozenset({"generate", "structured_output", "stream_text"})
_FIELDS = frozenset({
    "id", "display_name", "provider", "model", "role", "instructions", "capabilities", "generation",
    "context_budget", "timeout", "retry_policy", "output_schema", "input_scope", "stages",
})
_ID = re.compile(r"[a-z][a-z0-9-]{0,62}")
_MODEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._/-]*(?::[a-zA-Z0-9][a-zA-Z0-9._-]*)?")
_SCHEMA_TYPES = ("object", "array", "string", "number", "integer", "boolean", "null")
_SCHEMA_COMMON = {"type", "title", "description", "enum"}
CATALOG_LIMIT = 90_000


def default_agents():
    return [
        {"id": slug, "display_name": name, "provider": provider, "model": model, "role": name,
         "instructions": f"Act as the {name}. Preserve the approved task and requirements. Cite evidence for factual claims.",
         "capabilities": ["generate"], "generation": {}, "context_budget": 8192, "timeout": 120,
         "retry_policy": {"max_retries": 0}, "output_schema": None, "input_scope": scope, "stages": [stage]}
        for slug, name, provider, model, stage, scope in ROLES
    ]


def _text(value, maximum):
    return isinstance(value, str) and bool(value.strip()) and len(value.encode("utf-8")) <= maximum


def _ordered_set(value, allowed):
    return (isinstance(value, list) and bool(value) and all(isinstance(item, str) and item in allowed for item in value)
            and len(set(value)) == len(value))


def _bounded_int(value, minimum, maximum):
    return type(value) is int and minimum <= value <= maximum


def _validate_generation(provider, settings):
    if not isinstance(settings, dict):
        raise ValueError("Agent generation settings must be an object.")
    if provider == "codex":
        if settings and (set(settings) != {"reasoning_effort"} or settings["reasoning_effort"] not in (
            "low", "medium", "high", "xhigh", "max", "ultra",
        )):
            raise ValueError("Choose a supported Codex reasoning effort.")
        return
    if is_cloud_provider(provider):
        if settings:
            raise ValueError(f"Unsupported {provider} generation setting.")
        return
    if set(settings) - {"temperature", "top_p", "seed"}:
        raise ValueError("Unsupported Ollama generation setting.")
    for key, maximum in (("temperature", 2), ("top_p", 1)):
        if key in settings and (type(settings[key]) not in (int, float) or not 0 <= settings[key] <= maximum):
            raise ValueError(f"Invalid Ollama {key} value.")
    if "seed" in settings and not _bounded_int(settings["seed"], 0, 2**31 - 1):
        raise ValueError("Invalid Ollama seed.")


def _validate_schema(schema):
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise ValueError("Structured agent outputs require an object JSON Schema.")
    pending = [(schema, 0)]
    while pending:
        value, depth = pending.pop()
        if depth > 12:
            raise ValueError("Agent output schema nesting exceeds the limit.")
        if not isinstance(value, dict) or value.get("type") not in _SCHEMA_TYPES:
            raise ValueError("Every output schema node must specify a supported type.")
        kind = value["type"]
        allowed = _SCHEMA_COMMON | ({"properties", "required", "additionalProperties"} if kind == "object"
                                    else {"items"} if kind == "array" else set())
        if set(value) - allowed:
            raise ValueError("The output schema contains an unsupported keyword or external reference.")
        if any(not isinstance(value[field], str) for field in ("title", "description") if field in value):
            raise ValueError("Schema titles and descriptions must be text.")
        if "enum" in value and (not isinstance(value["enum"], list) or not value["enum"]):
            raise ValueError("Supply at least one enum option.")
        if kind == "object":
            properties = value.get("properties", {})
            required = value.get("required", [])
            if not isinstance(properties, dict) or not isinstance(required, list) or (
                required and not _ordered_set(required, properties)
            ) or type(value.get("additionalProperties", False)) is not bool:
                raise ValueError("Object schema requirements must match declared properties.")
            pending.extend((child, depth + 1) for child in properties.values())
        elif kind == "array":
            pending.append((value.get("items"), depth + 1))


def _validate_agent(agent):
    if not isinstance(agent, dict) or set(agent) != _FIELDS:
        raise ValueError("Provide every agent configuration field.")
    if not isinstance(agent["id"], str) or not _ID.fullmatch(agent["id"]):
        raise ValueError("Use a lower-case agent ID with letters, numbers and hyphens.")
    if not all(_text(agent[field], maximum) for field, maximum in (
        ("display_name", 160), ("role", 160), ("instructions", 4000), ("model", 256),
    )):
        raise ValueError("Check the agent name, role, instructions and model lengths.")
    provider, model = agent["provider"], agent["model"]
    if provider not in ALL_PROVIDERS:
        raise ValueError("Select an Ollama local tag or a supported cloud provider.")
    if is_cloud_provider(provider):
        if model not in supported_models_for_provider(provider):
            raise ValueError(f"Select a supported {provider} model.")
    elif not _MODEL.fullmatch(model) or model.partition(":")[2].casefold() == "cloud":
        raise ValueError("Select an Ollama local tag or a reviewed Codex model.")
    capabilities = agent["capabilities"]
    if not _ordered_set(capabilities, CAPABILITIES) or "generate" not in capabilities or (
        is_cloud_provider(provider) and "stream_text" in capabilities
    ):
        raise ValueError("Unsupported capability for this provider.")
    if not isinstance(agent["input_scope"], str) or agent["input_scope"] not in SCOPES or not _ordered_set(
        agent["stages"], STAGES,
    ):
        raise ValueError("Select a supported input scope and at least one stage.")
    if not _bounded_int(agent["context_budget"], 512, 32768) or not _bounded_int(agent["timeout"], 1, 900):
        raise ValueError("Agent context budget or timeout is outside the supported range.")
    retry = agent["retry_policy"]
    if not isinstance(retry, dict) or set(retry) != {"max_retries"} or not _bounded_int(retry["max_retries"], 0, 2):
        raise ValueError("Agent retry policy permits zero to two retries.")
    _validate_generation(provider, agent["generation"])
    schema = agent["output_schema"]
    if schema is not None:
        if "structured_output" not in capabilities:
            raise ValueError("Enable structured output before assigning an output schema.")
        _validate_schema(schema)


def encode_catalog(agents):
    if not isinstance(agents, list) or not 1 <= len(agents) <= 64:
        raise ValueError("Provide between 1 and 64 profiles.")
    try:
        raw = json.dumps(agents, ensure_ascii=False, allow_nan=False, sort_keys=True)
        if len(raw.encode("utf-8")) > CATALOG_LIMIT:
            raise ValueError("Agent catalog exceeds its storage limit.")
        for agent in agents:
            _validate_agent(agent)
    except (TypeError, RecursionError, UnicodeError) as error:
        raise ValueError("Invalid agent configuration encoding.") from error
    if len({agent["id"] for agent in agents}) != len(agents):
        raise ValueError("Agent IDs must be unique.")
    return raw


class AgentCatalog:
    def __init__(self, connection, persisted):
        self.connection = connection
        self.persisted = persisted

    def get(self, revision=None):
        if not self.persisted:
            if revision not in (None, 1):
                raise ValueError("Agent catalog revision not found.")
            return {"revision": 1, "agents": default_agents()}
        row = self.connection.execute("""
            SELECT revision, agents FROM agent_catalog WHERE (? IS NULL OR revision=?) ORDER BY revision DESC LIMIT 1
        """, (revision, revision)).fetchone()
        if row is None:
            raise ValueError("Agent catalog revision not found.")
        return {"revision": row["revision"], "agents": json.loads(row["agents"])}

    def replace(self, expected_revision, agents):
        raw = encode_catalog(agents)
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            current = self.get()["revision"]
            if current != expected_revision:
                raise ValueError("The agent catalog revision changed. Reload before saving.")
            self.connection.execute("INSERT INTO agent_catalog(revision, agents) VALUES (?, ?)", (current + 1, raw))
            return current + 1


DEFAULT_AGENTS_BY_ID = {entry["id"]: entry for entry in default_agents()}

STAGE_DEFAULT_ROLES = {
    "ollama_proposal": "lead-architect",
    "codex_proposal": "independent-analyst",
    "cross_examination": "critical-reviewer",
    "rebuttal": "lead-architect",
    "revision": "prompt-engineer",
    "synthesis": "synthesis-agent",
    "final_verification": "final-judge",
}


def role_for_stage(stage: str) -> str | None:
    if stage.startswith("cloud_proposal:"):
        return "independent-analyst"
    if stage.startswith("cloud_review:"):
        return "critical-reviewer"
    return STAGE_DEFAULT_ROLES.get(stage)


def catalog_overrides(agents: list[dict] | None) -> dict[str, dict]:
    """Extract only fields that differ from the built-in default agent catalog."""
    if not agents:
        return {}
    overrides: dict[str, dict] = {}
    for entry in agents:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            continue
        agent_id = entry["id"]
        default = DEFAULT_AGENTS_BY_ID.get(agent_id)
        diff: dict = {}
        if default is None or entry.get("instructions") != default["instructions"]:
            if isinstance(entry.get("instructions"), str) and entry["instructions"].strip():
                diff["instructions"] = entry["instructions"]
                diff["display_name"] = entry.get("display_name") or agent_id
        if default is None or entry.get("provider") != default["provider"] or entry.get("model") != default["model"]:
            if isinstance(entry.get("provider"), str) and isinstance(entry.get("model"), str):
                diff["provider"] = entry["provider"]
                diff["model"] = entry["model"]
        if default is None or entry.get("timeout") != default["timeout"]:
            if type(entry.get("timeout")) is int:
                diff["timeout"] = entry["timeout"]
        if default is None or entry.get("context_budget") != default["context_budget"]:
            if type(entry.get("context_budget")) is int:
                diff["context_budget"] = entry["context_budget"]
        retry = entry.get("retry_policy")
        default_retry = default["retry_policy"]["max_retries"] if default is not None else None
        if isinstance(retry, dict) and type(retry.get("max_retries")) is int and (
            default is None or retry["max_retries"] != default_retry
        ):
            diff["max_retries"] = retry["max_retries"]
        generation = entry.get("generation")
        if isinstance(generation, dict) and generation:
            diff["generation"] = dict(generation)
        if diff:
            overrides[agent_id] = diff
    return overrides


def append_role_instructions(base: str, override: dict | None) -> str:
    if not override or "instructions" not in override:
        return base
    name = override.get("display_name") or "Agent"
    return f"{base}\n\nPinned role instructions ({name}): {override['instructions']}"
