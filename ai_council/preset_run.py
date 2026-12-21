"""Execute and replay the version-5 Local Only workflow."""

from dataclasses import asdict
from datetime import datetime, timezone
from time import monotonic

from .final_verification import VERIFICATION_SCHEMA, parse_verification, verification_targets
from .findings import REVIEW_SCHEMA, parse_review
from .providers import ProviderError
from .rebuttal import REBUTTAL_SCHEMA, parse_rebuttal
from .sessions import LocalBudgetExhausted
from .workflow import LOCAL_ONLY_PRESET_WORKFLOW, _intake, _stage_prompt, local_generation_stages, validate_task
from .workflow_plan import resolve_workflow_plan


def preset_plan():
    # Keep this recipe stable for stored version-5 sessions.
    return resolve_workflow_plan("local_only")


def preset_steps():
    return preset_plan().stages


def preset_seconds_remaining(created_at):
    started = datetime.fromisoformat(created_at).replace(tzinfo=timezone.utc)
    elapsed = max(0, (datetime.now(timezone.utc) - started).total_seconds())
    return preset_plan().limits.session_timeout - elapsed


def preset_stage_key(stage):
    return stage.node if stage.node in ("synthesis", "final_verification") else stage.id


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


def preset_report(steps, task, requirements):
    return _run(task, requirements or (), steps, None)


def run_local_preset(task, dispatch, *, checkpoint, requirements=(), completed_steps=(), project_context=None,
                     check_cancelled=None, remaining_seconds=None):
    """Run at most one local generation per stage through the caller's scheduler and ledger."""
    started = monotonic()
    validate_task(task)
    preset_report(completed_steps, task, requirements)
    if remaining_seconds is not None:
        remaining_seconds -= monotonic() - started
    return _run(task, requirements or (), completed_steps, dispatch, checkpoint=checkpoint,
                project_context=project_context, check_cancelled=check_cancelled,
                remaining_seconds=remaining_seconds)


def _run(task, requirements, completed_steps, dispatch, *, checkpoint=None, project_context=None,
         check_cancelled=None, remaining_seconds=None):
    plan = preset_plan()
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
    required = local_generation_stages(False, LOCAL_ONLY_PRESET_WORKFLOW, include_optional=False)
    if len(completed_steps) > len(plan.stages):
        raise ValueError("The stored preset has too many checkpoints.")

    for index, stage in enumerate(plan.stages):
        saved = completed_steps[index] if index < len(completed_steps) else None
        if index < len(completed_steps) and not isinstance(saved, dict):
            raise ValueError("The stored preset checkpoint is invalid.")
        if saved is None and dispatch is None:
            break
        key = preset_stage_key(stage)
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
            elif key not in required:
                budget_fallback = '{"findings":[]}'
        elif node == "rebuttal":
            instructions = (
                "As the proposal author respond to every supplied finding ID exactly once. "
                "Choose accept, reject or unresolved and give a reason. For evidence use task or "
                "ollama_proposal with an exact quote. Otherwise use none and an empty quote."
            )
            author_id, review_id = stage.requires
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

        budget_skip = saved is not None and saved.get("skip_reason") == "local_budget"
        if budget_skip:
            if budget_fallback is None:
                raise ValueError("This preset stage cannot be skipped for local budget.")
            skip = budget_fallback
            skip_reason = "local_budget"
        metadata = {
            "stage": key, "node": node, "provider": "ollama" if skip is None else "system",
            "agent_slot": stage.agent_slot, "round": stage.round, "model": stage.model if skip is None else None,
            "skip_reason": skip_reason,
        }
        if saved is not None:
            if not isinstance(saved, dict) or any(saved.get(field) != value for field, value in metadata.items()):
                raise ValueError("The stored checkpoint does not match the Local Only plan.")
            if skip is not None and saved.get("text") != skip:
                raise ValueError("The stored preset skip does not match its inputs.")
            step = saved
        else:
            if check_cancelled is not None:
                check_cancelled()
            started = monotonic()
            if skip is None:
                prompt = _stage_prompt(instructions, inputs, bool(requirements), context_items)
                timeout = min(started + stage.timeout, deadline) - monotonic()
                if timeout <= 0:
                    raise ProviderError("The Local Only session time limit expired.", code="timeout", stage=key)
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
                        **asdict(result), **metadata, "local_attempt_id": attempt_id,
                        "seconds": round(monotonic() - started, 3),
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
            for item in parse_review(text, inputs, sources=("task", *sources), citation_rejections=rejections):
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
                for item in parse_rebuttal(text, assigned, task, proposal)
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
            extra["final_verification"] = parse_verification(text, targets, synthesis, downgrade_invalid_citations=True)
            report.update(extra)

        if saved is None:
            step.update(extra)
            checkpoint(step)
        elif any(step.get(field) != value for field, value in extra.items()):
            raise ValueError("The stored preset report does not match its stage output.")
        steps[stage.id] = step

    if any(step["node"] == "cross_examination" for step in steps.values()):
        report["findings"] = findings
        report["unresolved_assumptions"] = [item for item in findings if item["classification"] == "assumption"]
    if any(step["node"] == "rebuttal" for step in steps.values()):
        report["rebuttals"] = responses
    if rejected_findings:
        report["rejected_findings"] = rejected_findings
    return report
