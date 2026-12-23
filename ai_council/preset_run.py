"""Execute and replay supported built-in preset workflows."""

from dataclasses import asdict, replace
from datetime import datetime, timezone
from hashlib import sha256
import json
from time import monotonic

from .agents import append_role_instructions, catalog_overrides
from .final_verification import VERIFICATION_SCHEMA, parse_verification, verification_targets
from .findings import REVIEW_SCHEMA, parse_review
from .model_management import _local_tag
from .providers import ProviderError, is_cloud_provider
from .rebuttal import REBUTTAL_SCHEMA, parse_rebuttal
from .sessions import LocalBudgetExhausted
from .workflow import _intake, _stage_prompt, cloud_prompt, validate_task
from .workflow_plan import resolve_workflow_plan


EXECUTABLE_PRESETS = ("local_only", "quick", "balanced", "deep", "technical", "custom")


def preset_plan(context=8192, *, replacement=None, preset="local_only", main_brain=None, custom=None,
                agent_catalog=None):
    if preset == "custom":
        if custom is None or replacement is not None or main_brain is not None:
            raise ValueError("Supply a custom workflow recipe without built-in overrides.")
        return resolve_workflow_plan("custom", custom=custom)
    if custom is not None:
        raise ValueError("Custom settings require the Custom preset.")
    if preset in ("quick", "balanced", "deep", "technical"):
        label = preset.title()
        if type(context) is not int or context != 8192 or replacement is not None:
            raise ValueError(f"{label} requires its reviewed 8,192 token context and agent routing.")
        return resolve_workflow_plan(preset, main_brain=main_brain, agent_catalog=agent_catalog)
    if preset != "local_only":
        raise ValueError("This workflow preset is preview only.")
    if main_brain is not None and (not isinstance(main_brain, dict) or main_brain.get("provider") != "ollama"):
        raise ValueError("Local Only requires an Ollama main brain.")
    if type(context) is not int or context not in (8192, 16384):
        raise ValueError("Select an 8,192 or 16,384 token context for Local Only.")
    plan = resolve_workflow_plan("local_only", agent_catalog=agent_catalog)
    if replacement is not None:
        plan = _replace_preset_agent(plan, replacement)
    # Keep the original recipe and fingerprints stable for saved default runs.
    if context == 8192:
        return plan
    return replace(plan, stages=tuple(replace(stage, context_budget=context) for stage in plan.stages))


def _replace_preset_agent(plan, replacement):
    if not isinstance(replacement, dict) or set(replacement) != {"stage", "model"}:
        raise ValueError("Provide a Local Only stage and replacement model.")
    model = replacement["model"]
    if not _local_tag(model):
        raise ValueError("Select an exact local Ollama model tag for the replacement.")
    target = next(
        ((index, stage) for index, stage in enumerate(plan.stages) if preset_stage_key(stage) == replacement["stage"]),
        None,
    )
    if target is None:
        raise ValueError("Select a saved Local Only stage for replacement.")
    target_index, target_stage = target
    if model == target_stage.model:
        raise ValueError("Select a replacement model different from the stage's configured model.")
    stages = tuple(
        replace(stage, model=model) if index >= target_index and stage.agent_slot == target_stage.agent_slot else stage
        for index, stage in enumerate(plan.stages)
    )
    return replace(plan, stages=stages)


def preset_steps(context=8192, *, replacement=None, preset="local_only", main_brain=None, custom=None,
                 agent_catalog=None):
    return preset_plan(context, replacement=replacement, preset=preset, main_brain=main_brain, custom=custom,
                       agent_catalog=agent_catalog).stages


def preset_seconds_remaining(created_at, *, preset="local_only", main_brain=None, custom=None,
                             agent_catalog=None):
    started = datetime.fromisoformat(created_at).replace(tzinfo=timezone.utc)
    elapsed = max(0, (datetime.now(timezone.utc) - started).total_seconds())
    return preset_plan(preset=preset, main_brain=main_brain, custom=custom,
                       agent_catalog=agent_catalog).limits.session_timeout - elapsed


def preset_stage_key(stage):
    if stage.node == "synthesis":
        return "synthesis"
    if stage.node == "final_verification" and stage.role == "final-judge":
        return "final_verification"
    return stage.id


def preset_rerun_impact(stage_key: str) -> tuple[list[str], list[str]]:
    """Return retained and invalidated checkpoint keys in plan order."""
    plan = preset_steps()
    if not any(preset_stage_key(stage) == stage_key for stage in plan):
        raise ValueError("Select a saved Local Only stage.")
    invalidated_ids = set()
    retained = []
    invalidated = []
    for stage in plan:
        key = preset_stage_key(stage)
        if key == stage_key or not invalidated_ids.isdisjoint(stage.requires):
            invalidated_ids.add(stage.id)
            invalidated.append(key)
        else:
            retained.append(key)
    return retained, invalidated


def _input_fingerprints(stage, prompt, schema):
    definition = json.dumps(
        {"stage": asdict(stage), "output_schema": schema}, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    return {
        "prompt_sha256": sha256(prompt.encode("utf-8")).hexdigest(),
        "stage_definition_sha256": sha256(definition).hexdigest(),
    }


def _validate_stage_output(key, parser, *args, **kwargs):
    try:
        return parser(*args, **kwargs)
    except ProviderError as error:
        raise ProviderError(f"{key}: {error}", code="invalid_output", outcome="failed", stage=key) from None


def _normalized(text):
    return " ".join(text.casefold().split())


def _finding_key(finding):
    return (
        finding["category"], finding["severity"], finding["source"], _normalized(finding["quote"]),
        frozenset(finding["requirement_ids"]), _normalized(finding["summary"]),
    )


def _drafts(steps, identifiers):
    proposals = [key for key in identifiers if steps[key]["node"] == "independent_proposals"]
    revisions = [key for key in identifiers if steps[key]["node"] == "revision"]
    if revisions and steps[revisions[-1]]["text"] != steps[proposals[0]]["text"]:
        proposals[0] = revisions[-1]
    return {key: steps[key]["text"] for key in proposals}


def preset_report(steps, task, requirements, *, context=8192, replacement=None, preset="local_only",
                  main_brain=None, custom=None, agent_catalog=None):
    plan = preset_plan(context, replacement=replacement, preset=preset, main_brain=main_brain, custom=custom,
                       agent_catalog=agent_catalog)
    return _run(plan, task, requirements or (), steps, None, replacement=replacement, agent_catalog=agent_catalog)


def validate_preset_inheritance(task, inherited_steps, *, requirements=(), project_context=None, context=8192,
                                replacement=None, agent_catalog=None):
    """Check all retained inputs before executing any of the invalidated stages."""
    plan = preset_steps(context, replacement=replacement, agent_catalog=agent_catalog)
    stage_by_key = {preset_stage_key(stage): stage for stage in plan}
    if inherited_steps.keys() - stage_by_key.keys():
        raise ValueError("The rerun retains an unknown Local Only stage.")
    retained_ids = {stage_by_key[key].id for key in inherited_steps}
    for key in inherited_steps:
        if not retained_ids.issuperset(stage_by_key[key].requires):
            raise ValueError("A retained checkpoint is missing a retained prerequisite.")
    _run(preset_plan(context, replacement=replacement, agent_catalog=agent_catalog), task, requirements or (), (), None,
         project_context=project_context, inherited_steps=inherited_steps, replacement=replacement,
         agent_catalog=agent_catalog)


def run_local_preset(task, dispatch, *, checkpoint, requirements=(), completed_steps=(), project_context=None,
                     check_cancelled=None, remaining_seconds=None, inherited_steps=None, inherit_checkpoint=None,
                     context=8192, replacement=None, preset="local_only", main_brain=None, custom=None,
                     agent_catalog=None):
    """Run at most one generation per stage through the caller's scheduler and ledger."""
    started = monotonic()
    validate_task(task)
    plan = preset_plan(context, replacement=replacement, preset=preset, main_brain=main_brain, custom=custom,
                       agent_catalog=agent_catalog)
    _run(plan, task, requirements or (), completed_steps, None, replacement=replacement, agent_catalog=agent_catalog)
    if inherited_steps:
        if preset != "local_only":
            raise ValueError("Only Local Only supports retained checkpoints.")
        if inherit_checkpoint is None:
            raise ValueError("Retained checkpoints require an inheritance callback.")
        validate_preset_inheritance(task, inherited_steps, requirements=requirements, project_context=project_context,
                                    context=context, replacement=replacement, agent_catalog=agent_catalog)
    if remaining_seconds is not None:
        remaining_seconds -= monotonic() - started
    return _run(plan, task, requirements or (), completed_steps, dispatch, checkpoint=checkpoint,
                project_context=project_context, check_cancelled=check_cancelled,
                remaining_seconds=remaining_seconds, inherited_steps=inherited_steps,
                inherit_checkpoint=inherit_checkpoint, replacement=replacement, agent_catalog=agent_catalog)


def _run(plan, task, requirements, completed_steps, dispatch, *, checkpoint=None, project_context=None,
         check_cancelled=None, remaining_seconds=None, inherited_steps=None, inherit_checkpoint=None,
         replacement=None, agent_catalog=None):
    overrides = catalog_overrides(agent_catalog)
    replacement_target = replacement["stage"] if replacement is not None else None
    session_timeout = plan.limits.session_timeout if remaining_seconds is None else min(
        plan.limits.session_timeout, remaining_seconds,
    )
    deadline = monotonic() + session_timeout
    intake = _intake(task, requirements)
    context_items = project_context["items"] if project_context is not None else None
    steps = {}
    findings = []
    responses = []
    rejected_findings = []
    seen = set()
    converged = False
    report = {}
    if len(completed_steps) > len(plan.stages):
        raise ValueError("The stored preset has too many checkpoints.")

    for index, stage in enumerate(plan.stages):
        key = preset_stage_key(stage)
        inherited = inherited_steps is not None and key in inherited_steps
        completed = index < len(completed_steps)
        source = inherited_steps[key] if inherited else None
        saved = completed_steps[index] if completed else source
        if (inherited and not isinstance(source, dict)) or (completed and not isinstance(saved, dict)):
            raise ValueError("The stored preset checkpoint is invalid.")
        if inherited and completed and any(
            saved.get(field) != value for field, value in source.items() if field != "inherited_from_revision"
        ):
            raise ValueError("The completed checkpoint does not match the retained source.")
        if saved is None and dispatch is None:
            if inherited_steps is not None:
                continue
            break
        sources = {identifier: steps[identifier]["text"] for identifier in stage.requires}
        inputs = {**intake}
        schema = None
        skip = None
        skip_reason = None
        budget_fallback = None
        node = stage.node

        if node == "independent_proposals":
            instructions = (
                "Independently draft an implementation prompt for the original task. Preserve requirements, "
                "constraints, deliverables and acceptance checks. Identify any unresolved assumptions."
            )
        elif node == "cross_examination":
            sources = _drafts(steps, stage.requires)
            instructions = (
                "Check these drafts against the task. Return a JSON findings report with up to six "
                "specific gaps, risks or contradictions. For source use task or an exact supplied draft key. "
                "Copy a short, exact and contiguous quote from that source. Cite only supplied requirement IDs. "
                "An empty list is valid. Omit issues already listed in prior findings."
            )
            inputs.update(sources, prior_findings=findings)
            schema = {
                **REVIEW_SCHEMA,
                "properties": {"findings": {
                    **REVIEW_SCHEMA["properties"]["findings"],
                    "items": {**REVIEW_SCHEMA["properties"]["findings"]["items"], "properties": {
                        **REVIEW_SCHEMA["properties"]["findings"]["items"]["properties"],
                        "source": {"type": "string", "enum": ["task", *sources]},
                    }},
                }},
            }
            if converged:
                skip = '{"findings":[]}'
                skip_reason = "no_new_findings"
            elif stage.round > 1:
                budget_fallback = '{"findings":[]}'
        elif node == "rebuttal":
            instructions = (
                "As the proposal author respond to every supplied finding ID exactly once. "
                "Choose accept, reject or unresolved and give a reason. For evidence use task or "
                "ollama_proposal with an exact quote. Otherwise use none and an empty quote."
            )
            author_id = next(identifier for identifier in stage.requires if steps[identifier]["node"] == "independent_proposals")
            review_id = next(identifier for identifier in stage.requires if steps[identifier]["node"] == "cross_examination")
            proposal = sources[author_id]
            round_findings = steps[review_id]["findings"]
            assigned = [item for item in round_findings if item["source"] in ("task", author_id)]
            inputs.update(ollama_proposal=proposal, findings=assigned)
            schema = REBUTTAL_SCHEMA
            if not assigned:
                skip = '{"responses":[]}'
                skip_reason = "no_assigned_findings"
            else:
                budget_fallback = '{"responses":[]}'
        elif node == "revision":
            instructions = (
                "Revise the candidate to resolve the accepted findings. Preserve every original "
                "constraint and requirement. Return only the revised implementation prompt."
            )
            draft_ids = stage.requires[:-2]
            draft = sources[draft_ids[-1]] if len(draft_ids) > 2 else sources[draft_ids[0]]
            accepted = {
                item["finding_id"] for item in steps[stage.requires[-1]]["rebuttals"] if item["decision"] == "accept"
            }
            inputs.update(candidate=draft, accepted_findings=[item for item in findings if item["id"] in accepted])
            if not accepted:
                skip = draft
                skip_reason = "no_accepted_findings"
            else:
                budget_fallback = draft
        elif node == "synthesis":
            instructions = (
                "Write one standalone implementation prompt. Preserve the task and approved requirements, "
                "compare candidates, incorporate accepted corrections and identify unresolved issues. "
                "Include concrete acceptance checks. Return only the final prompt."
            )
            inputs.update(
                candidates=_drafts(steps, stage.requires),
                findings=findings, rebuttals=responses,
            )
        else:
            instructions = (
                "Assess coverage of the original task, every target requirement and each critical finding. "
                "Return one JSON assessment per target. Use covered, partial or unresolved. For covered or "
                "partial provide a short exact quote from the synthesized prompt. Keep the reason under 40 words "
                "and the quote under 30 words. This is a text coverage assessment."
            )
            synthesis = next(steps[identifier]["text"] for identifier in stage.requires
                             if steps[identifier]["node"] == "synthesis")
            targets = verification_targets(requirements, findings)
            inputs.update(synthesized_prompt=synthesis, targets=targets)
            schema = VERIFICATION_SCHEMA

        instructions = append_role_instructions(
            instructions, overrides.get(stage.role) or overrides.get(stage.agent_slot),
        )
        budget_skip = saved is not None and saved.get("skip_reason") == "local_budget"
        if key == replacement_target:
            if skip is not None or budget_skip:
                raise ValueError("The replacement stage requires a provider call.")
            budget_fallback = None
        if budget_skip:
            if budget_fallback is None:
                raise ValueError("This preset stage cannot be skipped for local budget.")
            skip = budget_fallback
            skip_reason = "local_budget"
        metadata = {
            "stage": key, "node": node, "provider": stage.provider if skip is None else "system",
            "agent_slot": stage.agent_slot, "round": stage.round, "model": stage.model if skip is None else None,
            "skip_reason": skip_reason,
        }
        if saved is not None:
            if not isinstance(saved, dict) or any(saved.get(field) != value for field, value in metadata.items()):
                raise ValueError("The stored checkpoint does not match the preset plan.")
            if skip is not None and saved.get("text") != skip:
                raise ValueError("The stored preset skip does not match its inputs.")
            if inherited and skip is None:
                prompt = _stage_prompt(instructions, inputs, bool(requirements), context_items)
                fingerprints = _input_fingerprints(stage, prompt, schema)
                if any(saved.get(field) is None for field in fingerprints):
                    raise ValueError("The retained checkpoint has unknown input fingerprints.")
                if any(saved[field] != digest for field, digest in fingerprints.items()):
                    raise ValueError("The retained checkpoint does not match the Local Only inputs.")
            step = saved
        else:
            if check_cancelled is not None:
                check_cancelled()
            started = monotonic()
            if skip is None:
                prompt = _stage_prompt(instructions, inputs, bool(requirements), context_items)
                if is_cloud_provider(stage.provider):
                    prompt = cloud_prompt(prompt)
                timeout = min(started + stage.timeout, deadline) - monotonic()
                if timeout <= 0:
                    raise ProviderError("The preset session time limit expired.", code="timeout", stage=key)
                try:
                    result, attempt_id = dispatch(stage, prompt, schema, timeout)
                except LocalBudgetExhausted:
                    if budget_fallback is None:
                        raise
                    budget_skip = True
                    step = {**metadata, "provider": "system", "model": None, "text": budget_fallback,
                            "usage": {}, "seconds": 0, "skip_reason": "local_budget"}
                except ProviderError as error:
                    raise error.with_stage(key) from None
                else:
                    step = {
                        **asdict(result), **metadata,
                        **({"local_attempt_id": attempt_id} if stage.provider == "ollama" else {}),
                        "seconds": round(monotonic() - started, 3),
                        **_input_fingerprints(stage, prompt, schema),
                    }
            else:
                step = {**metadata, "text": skip, "usage": {}, "seconds": 0}
        text = step.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ProviderError("A preset stage returned empty text.", code="invalid_output", stage=key)

        extra = {}
        if node == "cross_examination":
            new_findings = []
            rejections = []
            reviewed = _validate_stage_output(
                key, parse_review, text, inputs, sources=("task", *sources), citation_rejections=rejections,
            )
            for item in reviewed:
                signature = _finding_key(item)
                if signature not in seen:
                    seen.add(signature)
                    new_findings.append({**item, "id": f"F{len(findings) + len(new_findings) + 1:03}",
                                         "round": stage.round})
            converged = not new_findings and not budget_skip and not rejections
            findings.extend(new_findings)
            extra["findings"] = new_findings
            if rejections:
                extra["rejected_findings"] = [{**item, "round": stage.round} for item in rejections]
                rejected_findings.extend(extra["rejected_findings"])
            if converged and "converged_at_round" not in report:
                report["converged_at_round"] = stage.round
        elif node == "rebuttal":
            decisions = [] if budget_skip else [
                {**item, "proposal_author": stage.agent_slot, "responded_by": stage.agent_slot}
                for item in _validate_stage_output(
                    key, parse_rebuttal, text, assigned, task, proposal, downgrade_invalid_citations=True,
                )
            ]
            answered_ids = {item["finding_id"] for item in decisions}
            decisions.extend({
                "finding_id": item["id"], "proposal_author": (
                    stage.agent_slot if item in assigned else steps[item["source"]]["agent_slot"]
                ), "responded_by": None,
                "decision": "unresolved", "source": "none", "quote": "",
                "reason": ("The local call budget was reserved for required stages." if budget_skip and item in assigned
                           else "The reviewed draft has no assigned rebuttal in this round."),
            } for item in round_findings if item["id"] not in answered_ids)
            responses.extend(decisions)
            extra["rebuttals"] = decisions
        elif node == "final_verification":
            extra["final_verification"] = _validate_stage_output(
                key, parse_verification, text, targets, synthesis, downgrade_invalid_citations=True,
            )
            report.update(extra)

        if saved is None:
            step.update(extra)
            checkpoint(step)
        elif any(step.get(field) != value for field, value in extra.items()):
            raise ValueError("The stored preset report does not match its stage output.")
        elif inherited and not completed and inherit_checkpoint is not None:
            if check_cancelled is not None:
                check_cancelled()
            inherit_checkpoint(step)
        steps[stage.id] = step

    if any(step["node"] == "cross_examination" for step in steps.values()):
        report["findings"] = findings
        report["unresolved_assumptions"] = [item for item in findings if item["classification"] == "assumption"]
    if any(step["node"] == "rebuttal" for step in steps.values()):
        report["rebuttals"] = responses
    if rejected_findings:
        report["rejected_findings"] = rejected_findings
    return report
