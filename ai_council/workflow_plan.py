"""Resolve provisional council presets without dispatching provider work."""

from dataclasses import dataclass
import re

from .agents import catalog_overrides
from .model_management import LOCAL_TAG
from .providers import (
    ALL_PROVIDERS, CODEX_DEFAULT_MODEL, is_cloud_provider, supported_models_for_provider,
)


PRESETS = ("quick", "balanced", "deep", "technical", "local_only", "custom")
MAX_ROUNDS = 3
MAX_LOCAL_CALLS = 32
MAX_CLOUD_CALLS = 6
MAX_SESSION_TIMEOUT = 7200

_AGENT_SLOT = re.compile(r"[a-z][a-z0-9-]{0,62}")
_PROPOSERS = {"lead-architect", "independent-analyst"}
_REVIEWERS = {"critical-reviewer", "devils-advocate", "requirements-auditor", "technical-reviewer"}
_VERIFIERS = {"evidence-verifier", "final-judge"}


@dataclass(frozen=True)
class StageInstance:
    """Data dependencies are in `requires`. Entries in `after` only order execution."""

    id: str
    node: str
    round: int | None
    agent_slot: str
    role: str
    provider: str
    model: str
    context_budget: int
    timeout: int
    max_retries: int
    requires: tuple[str, ...]
    after: tuple[str, ...]


@dataclass(frozen=True)
class PlanLimits:
    local_calls: int
    cloud_calls: int
    session_timeout: int


@dataclass(frozen=True)
class WorkflowPlan:
    preset: str
    definition_version: int
    stages: tuple[StageInstance, ...]
    limits: PlanLimits
    planned_local_calls: int
    planned_cloud_calls: int


def _bounded_int(value, minimum, maximum):
    return type(value) is int and minimum <= value <= maximum


def _preset_recipe(preset):
    gemma, gpt, qwen, mimo = "gemma4:12b", "gpt-oss:20b", "qwen3.8:27b", "mimo-v2.6:9b"
    # Candidate role assignments based on H7. A preview never selects a runtime default.
    lead, analyst, reviewers, judge = {
        "quick": (gemma, gemma, [("critical-reviewer", gemma)], gemma),
        "balanced": (gemma, CODEX_DEFAULT_MODEL, [("critical-reviewer", gpt), ("devils-advocate", gemma)], gpt),
        "deep": (qwen, CODEX_DEFAULT_MODEL,
                 [("critical-reviewer", gpt), ("devils-advocate", gemma), ("technical-reviewer", qwen)], gpt),
        "technical": (qwen, CODEX_DEFAULT_MODEL, [("technical-reviewer", mimo), ("critical-reviewer", qwen)], mimo),
        "local_only": (gemma, gpt, [("critical-reviewer", gpt), ("devils-advocate", gemma)], gpt),
    }[preset]
    verifiers = [("final-judge", judge)]
    if preset == "deep":
        verifiers.insert(0, ("evidence-verifier", gemma))
    models = {
        "lead-architect": lead,
        "independent-analyst": analyst,
        "prompt-engineer": lead,
        "synthesis-agent": gemma if preset == "local_only" else CODEX_DEFAULT_MODEL,
        **dict(reviewers),
        **dict(verifiers),
    }
    return {
        "agents": {
            role: {"role": role, "provider": "codex" if model == CODEX_DEFAULT_MODEL else "ollama",
                   "model": model, "context_budget": 8192, "timeout": 120, "max_retries": 0}
            for role, model in models.items()
        },
        "proposals": ["lead-architect", "independent-analyst"],
        "rounds": [{"reviewer": role, "rebuttal": "lead-architect", "reviser": "prompt-engineer"}
                   for role, _ in reviewers],
        "synthesis": "synthesis-agent",
        "verification": [role for role, _ in verifiers],
    }


def _validate_agents(agents):
    if not isinstance(agents, dict) or not 1 <= len(agents) <= 16:
        raise ValueError("Provide 1 to 16 agent slots.")
    roles = _PROPOSERS | _REVIEWERS | _VERIFIERS | {"prompt-engineer", "synthesis-agent"}
    for slot, agent in agents.items():
        if not isinstance(slot, str) or not _AGENT_SLOT.fullmatch(slot):
            raise ValueError("Use lowercase agent slot IDs with letters, numbers and hyphens.")
        if not isinstance(agent, dict) or set(agent) != {
            "role", "provider", "model", "context_budget", "timeout", "max_retries",
        }:
            raise ValueError("Provide routing and bounds for every agent slot.")
        if not isinstance(agent["role"], str) or agent["role"] not in roles:
            raise ValueError("Select a supported workflow role.")
        provider, model = agent["provider"], agent["model"]
        if is_cloud_provider(provider):
            valid_model = model in supported_models_for_provider(provider)
        else:
            valid_model = provider == "ollama" and isinstance(model, str) and LOCAL_TAG.fullmatch(model) and (
                "cloud" not in re.split(r"[^a-z0-9]+", model.casefold())
            )
        if not valid_model:
            raise ValueError("Select an explicit local Ollama tag or a supported cloud model.")
        if not _bounded_int(agent["context_budget"], 4096, 32768):
            raise ValueError("Agent context budget must be between 4,096 and 32,768.")
        if not _bounded_int(agent["timeout"], 1, 900):
            raise ValueError("Agent timeout must be between 1 and 900 seconds.")
        if not _bounded_int(agent["max_retries"], 0, 2):
            raise ValueError("Agent retry limit must be between zero and two.")


def _parse_limits(limits):
    if not isinstance(limits, dict) or set(limits) != {"local_calls", "cloud_calls", "session_timeout"}:
        raise ValueError("Supply local and cloud call limits and a session timeout.")
    if not (
        _bounded_int(limits["local_calls"], 0, MAX_LOCAL_CALLS)
        and _bounded_int(limits["cloud_calls"], 0, MAX_CLOUD_CALLS)
        and _bounded_int(limits["session_timeout"], 1, MAX_SESSION_TIMEOUT)
    ):
        raise ValueError("Session limits exceed the supported call or time bounds.")
    return PlanLimits(**limits)


def _compile_stages(recipe):
    agents = recipe["agents"]
    proposals, rounds, verification = recipe["proposals"], recipe["rounds"], recipe["verification"]
    _validate_agents(agents)
    if not isinstance(rounds, list) or not 1 <= len(rounds) <= MAX_ROUNDS:
        raise ValueError(f"Provide 1 to {MAX_ROUNDS} review rounds.")
    if not isinstance(proposals, list) or not 2 <= len(proposals) <= 4 or (
        not all(isinstance(slot, str) for slot in proposals) or len(set(proposals)) != len(proposals)
    ):
        raise ValueError("Provide 2 to 4 distinct blind proposal slots.")
    if not isinstance(verification, list) or not 1 <= len(verification) <= 2 or (
        not all(isinstance(slot, str) for slot in verification) or len(set(verification)) != len(verification)
    ):
        raise ValueError("Provide 1 or 2 distinct final verification slots.")
    stages = []
    stage_ids = set()

    def append(node, slot, roles, *, round_number=None, requires=()):
        if not isinstance(slot, str) or slot not in agents or agents[slot]["role"] not in roles:
            raise ValueError(f"Choose a declared agent slot with a compatible role for {node}.")
        stage_id = f"{node}:{round_number or 0}:{slot}"
        if stage_id in stage_ids or not stage_ids.issuperset(requires):
            raise ValueError("Workflow stages must have unique IDs and earlier data dependencies.")
        predecessor = stages[-1].id if stages else None
        after = (predecessor,) if predecessor and predecessor not in requires else ()
        stage = StageInstance(stage_id, node, round_number, slot, requires=requires, after=after, **agents[slot])
        stages.append(stage)
        stage_ids.add(stage_id)
        return stage_id

    # Each proposal gets only approved execution inputs. Serialization is an ordering edge.
    originals = {slot: append("independent_proposals", slot, _PROPOSERS) for slot in proposals}
    drafts = tuple(originals.values())
    decisions = []
    for number, review_round in enumerate(rounds, start=1):
        if not isinstance(review_round, dict) or set(review_round) != {"reviewer", "rebuttal", "reviser"}:
            raise ValueError("Each round requires a reviewer, proposal author for rebuttal, and reviser.")
        author = review_round["rebuttal"]
        if not isinstance(author, str) or author not in originals:
            raise ValueError("Each rebuttal must be assigned to an original proposal author.")
        review = append("cross_examination", review_round["reviewer"], _REVIEWERS,
                        round_number=number, requires=drafts)
        rebuttal = append("rebuttal", author, _PROPOSERS,
                          round_number=number, requires=(originals[author], review))
        revised = append("revision", review_round["reviser"], {"prompt-engineer"},
                         round_number=number, requires=(*drafts, review, rebuttal))
        drafts = (*originals.values(), revised)
        decisions.extend((review, rebuttal))

    synthesis = append("synthesis", recipe["synthesis"], {"synthesis-agent"}, requires=(*drafts, *decisions))
    for verifier in verification:
        append("final_verification", verifier, _VERIFIERS, requires=(synthesis, *decisions))
    return tuple(stages)


def _apply_main_brain(recipe, preset, main_brain):
    if not isinstance(main_brain, dict) or not {"provider", "model"} <= set(main_brain) <= {
        "provider", "model", "reasoning_effort",
    }:
        raise ValueError("Provide a main brain provider and model.")
    provider, model = main_brain["provider"], main_brain["model"]
    if provider not in ALL_PROVIDERS:
        raise ValueError("Select a supported main brain provider.")
    if preset == "local_only" and provider != "ollama":
        raise ValueError("Local Only requires an Ollama main brain.")
    if is_cloud_provider(provider):
        if model not in supported_models_for_provider(provider):
            raise ValueError(f"Select a supported {provider} model for the main brain.")
    elif not isinstance(model, str) or not LOCAL_TAG.fullmatch(model) or (
        "cloud" in re.split(r"[^a-z0-9]+", model.casefold())
    ):
        raise ValueError("Select an explicit local Ollama tag for the main brain.")
    agents = dict(recipe["agents"])
    for slot, entry in recipe["agents"].items():
        if slot == "synthesis-agent" or (is_cloud_provider(provider) and is_cloud_provider(entry["provider"])):
            agents[slot] = {**entry, "provider": provider, "model": model}
    return {**recipe, "agents": agents}


def _validate_dependencies(stages, extra_dependencies):
    if extra_dependencies is None:
        return stages
    if not isinstance(extra_dependencies, dict):
        raise ValueError("Workflow dependencies must be an object mapping stage IDs to prerequisite IDs.")
    stage_ids = {stage.id for stage in stages}
    graph = {stage.id: set(stage.requires) for stage in stages}
    for stage_id, prereqs in extra_dependencies.items():
        if stage_id not in stage_ids or not isinstance(prereqs, list) or not all(
            isinstance(dep, str) for dep in prereqs
        ):
            raise ValueError("Workflow dependencies must reference declared stage IDs.")
        for dep in prereqs:
            if dep not in stage_ids:
                raise ValueError("Workflow dependencies must reference declared stage IDs.")
            if dep == stage_id:
                raise ValueError("Workflow dependencies contain a cycle.")
            graph[stage_id].add(dep)
    # Kahn's algorithm detects any cycle in the combined dependency graph.
    indegree = {node: len(deps) for node, deps in graph.items()}
    dependents = {node: [] for node in graph}
    for node, deps in graph.items():
        for dep in deps:
            dependents[dep].append(node)
    ready = [node for node, count in indegree.items() if count == 0]
    visited = 0
    while ready:
        current = ready.pop()
        visited += 1
        for child in dependents[current]:
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
    if visited != len(graph):
        raise ValueError("Workflow dependencies contain a cycle.")
    positions = {stage.id: index for index, stage in enumerate(stages)}
    for stage in stages:
        for dep in graph[stage.id]:
            if positions[dep] >= positions[stage.id]:
                raise ValueError("Workflow dependencies contain a cycle or forward reference.")
    return tuple(
        StageInstance(
            id=stage.id, node=stage.node, round=stage.round, agent_slot=stage.agent_slot,
            role=stage.role, provider=stage.provider, model=stage.model,
            context_budget=stage.context_budget, timeout=stage.timeout, max_retries=stage.max_retries,
            requires=tuple(dict.fromkeys((*stage.requires, *extra_dependencies.get(stage.id, ())))),
            after=stage.after,
        )
        for stage in stages
    )


def _apply_agent_catalog(recipe, preset, agent_catalog):
    overrides = catalog_overrides(agent_catalog)
    if not overrides:
        return recipe
    agents = {}
    for slot, entry in recipe["agents"].items():
        override = overrides.get(entry["role"]) or overrides.get(slot)
        if not override:
            agents[slot] = entry
            continue
        updated = dict(entry)
        if "provider" in override and "model" in override:
            if preset != "local_only" or override["provider"] == "ollama":
                updated["provider"] = override["provider"]
                updated["model"] = override["model"]
        if "timeout" in override:
            updated["timeout"] = override["timeout"]
        if "max_retries" in override:
            updated["max_retries"] = override["max_retries"]
        agents[slot] = updated
    return {**recipe, "agents": agents}


def resolve_workflow_plan(preset: str, *, custom: dict | None = None, main_brain: dict | None = None,
                          agent_catalog: list[dict] | None = None) -> WorkflowPlan:
    """Compile serial stage instances without inspecting the host or invoking providers.

    Custom recipes name agent slots in the proposal, round, synthesis and verification
    assignments. The compiler supplies dependency edges. Call and time ceilings include
    every permitted retry. Context budgets describe per-call settings; the runtime must
    validate the actual serialized payload before dispatch.
    """
    if preset not in PRESETS:
        raise ValueError("Select a supported workflow preset.")
    extra_dependencies = None
    if preset == "custom":
        if main_brain is not None:
            raise ValueError("Configure the synthesis agent directly inside custom recipes.")
        required_keys = {"agents", "proposals", "rounds", "synthesis", "verification", "limits"}
        if not isinstance(custom, dict) or not required_keys <= set(custom) <= (required_keys | {"dependencies"}):
            raise ValueError("Supply a custom workflow recipe with agents, rounds, and limits.")
        extra_dependencies = custom.get("dependencies")
        limits = _parse_limits(custom["limits"])
        recipe = custom
    else:
        if custom is not None:
            raise ValueError("Custom settings require the Custom preset.")
        recipe = _preset_recipe(preset)
        if agent_catalog is not None:
            recipe = _apply_agent_catalog(recipe, preset, agent_catalog)
        if main_brain is not None:
            recipe = _apply_main_brain(recipe, preset, main_brain)
        limits = None

    stages = _compile_stages(recipe)
    stages = _validate_dependencies(stages, extra_dependencies)
    local_calls = sum(1 + stage.max_retries for stage in stages if stage.provider == "ollama")
    cloud_calls = sum(1 + stage.max_retries for stage in stages if is_cloud_provider(stage.provider))
    attempt_seconds = sum(stage.timeout * (1 + stage.max_retries) for stage in stages)
    if limits is None:
        limits = _parse_limits({
            "local_calls": local_calls, "cloud_calls": cloud_calls, "session_timeout": attempt_seconds,
        })
    if local_calls > limits.local_calls or cloud_calls > limits.cloud_calls:
        raise ValueError("The workflow exceeds its local or cloud call limit including retries.")
    if attempt_seconds > limits.session_timeout:
        raise ValueError("Stage timeout allowances including retries exceed the session timeout.")
    return WorkflowPlan(preset, 1, stages, limits, local_calls, cloud_calls)
