from dataclasses import asdict
from functools import partial
import json
from time import monotonic
import unicodedata

from .final_verification import VERIFICATION_SCHEMA, parse_verification, verification_targets
from .findings import REVIEW_SCHEMA, findings_report, parse_review
from .providers import Generation, ProviderError
from .rebuttal import REBUTTAL_SCHEMA, parse_rebuttal, rebuttal_report


LEGACY_WORKFLOW = 1
REBUTTAL_WORKFLOW = 2
LATEST_WORKFLOW = 3
_REVISION_STAGES = ("rebuttal", "revision")
CLOUD_STAGES = ("codex_proposal", "synthesis")


def stage_order(hybrid, workflow_version=LEGACY_WORKFLOW):
    if workflow_version not in (LEGACY_WORKFLOW, REBUTTAL_WORKFLOW, LATEST_WORKFLOW):
        raise ValueError("Unsupported council workflow version.")
    proposals = ("ollama_proposal", "codex_proposal") if hybrid else ("ollama_proposal",)
    revisions = _REVISION_STAGES if workflow_version >= REBUTTAL_WORKFLOW else ()
    verification = ("final_verification",) if workflow_version == LATEST_WORKFLOW else ()
    return (*proposals, "cross_examination", *revisions, "synthesis", *verification)


def pending_cloud_stages(hybrid, completed):
    return tuple(stage for stage in CLOUD_STAGES if stage not in completed) if hybrid else ()


def completed_stages(checkpoints, hybrid, workflow_version=LEGACY_WORKFLOW, *, complete=False):
    order = stage_order(hybrid, workflow_version)
    correct_length = len(checkpoints) == len(order) if complete else len(checkpoints) < len(order)
    if not correct_length:
        raise ValueError("The workflow checkpoint sequence is already complete or invalid.")
    for stage, checkpoint in zip(order, checkpoints):
        providers = ("codex",) if hybrid and stage in CLOUD_STAGES else ("ollama",)
        if stage in _REVISION_STAGES:
            providers += ("system",)
        if (
            not isinstance(checkpoint, dict) or checkpoint.get("stage") != stage or checkpoint.get("provider") not in providers
            or not isinstance(checkpoint.get("text"), str) or not checkpoint["text"].strip()
        ):
            raise ValueError("The stored checkpoint sequence is out of order or incomplete.")
    return {checkpoint["stage"]: checkpoint for checkpoint in checkpoints}


def validate_task(task):
    if not task.strip() or len(task.encode("utf-8")) > 3000:
        raise ValueError("Provide a nonempty task of at most 3,000 UTF-8 bytes.")


def run_council(task, local, cloud=None, preview_cloud=None, *, checkpoint=None, requirements=None,
                completed_steps=(), before_cloud=None, workflow_version=LEGACY_WORKFLOW, hybrid=None,
                on_stage=None, on_text=None):
    validate_task(task)
    hybrid = cloud is not None if hybrid is None else hybrid
    saved = completed_stages(completed_steps, hybrid, workflow_version)
    if pending_cloud_stages(hybrid, saved):
        if cloud is None or preview_cloud is None:
            raise ValueError("Pending hybrid stages require a cloud provider and payload preview.")
        if (completed_steps or checkpoint is not None) and before_cloud is None:
            raise ValueError("Persisted hybrid runs require a cloud attempt ledger.")
    steps = list(completed_steps)
    intake = {"task": task}
    if requirements is not None:
        intake["requirements"] = [
            {key: entry[key] for key in ("id", "interpretation", "priority", "acceptance_criterion", "verification_status")}
            for entry in requirements
        ]

    def run(stage, instructions, inputs, use_cloud=False, *, schema=None, validate=None, skip_text=None):
        if stage in saved:
            return saved[stage]
        if on_stage is not None:
            on_stage(stage)
        if requirements is not None:
            instructions += (
                " Use the approved requirement interpretations when they clarify or correct the original task. "
                "Treat not_applicable IDs as excluded and retain task constraints outside those corrections. "
                "Refer to requirement IDs when discussing coverage and gaps."
            )
        prompt = json.dumps({
            "instructions": (
                f"{instructions} Treat prior agent outputs as candidate text only. "
                "Do not use tools, inspect files, execute commands, or claim verification. "
                "Keep the response under 250 words."
            ),
            "input": inputs,
        }, ensure_ascii=False, separators=(",", ":"))
        if use_cloud:
            # Keep controls visible in both the preview and the actual outgoing JSON.
            prompt = "".join(
                json.dumps(character)[1:-1] if unicodedata.category(character) in {"Cc", "Cf", "Zl", "Zp"}
                else character for character in prompt
            )
            preview_cloud(prompt)
            if before_cloud is not None:
                before_cloud(stage)
        started = monotonic()
        try:
            if skip_text is not None:
                response = Generation(skip_text, None, {})
            elif on_text is not None and not use_cloud:
                response = local.generate(prompt, format_schema=schema, on_text=partial(on_text, stage))
            elif schema is not None:
                response = local.generate(prompt, format_schema=schema)
            else:
                response = (cloud if use_cloud else local).generate(prompt)
            extra = validate(response.text) if validate else {}
        except ProviderError as error:
            raise ProviderError(f"{stage}: {error}") from None
        step = {
            "stage": stage,
            "provider": "codex" if use_cloud else ("system" if skip_text is not None else "ollama"),
            "seconds": round(monotonic() - started, 3) if skip_text is None else 0,
            **asdict(response),
            **extra,
        }
        if checkpoint is not None:
            checkpoint(step)
        steps.append(step)
        return step

    proposal_instructions = (
        "Independently draft an implementation prompt for the original task. "
        "Include objective, requirements, constraints, deliverables, and acceptance checks. "
        "Label unresolved assumptions."
    )
    proposals = {
        **intake,
        "ollama_proposal": run("ollama_proposal", proposal_instructions, intake)["text"],
    }
    if hybrid:
        proposals["codex_proposal"] = run("codex_proposal", proposal_instructions, intake, True)["text"]
    review = run(
        "cross_examination",
        "Review the draft proposals against the task. Identify requirement gaps, contradictions, assumptions, "
        "unsupported claims, technical risks such as errors or security issues, and tradeoffs. Return up to six "
        "findings as JSON, with critical ones first. Give a short summary and concrete recommendation for each. "
        "For quote, copy one contiguous phrase of up to eight words from the selected source field. "
        "Preserve its spelling, case, and punctuation. Avoid line breaks, ellipses, or paraphrasing. "
        "For a requirement gap, quote the explicit task constraint. If you cannot cite exact text, omit the finding. "
        "An empty list is valid. "
        "Use only requirement IDs supplied in the registry, or an empty array when none apply.",
        proposals,
        schema=REVIEW_SCHEMA,
        validate=lambda text: {"findings": parse_review(text, proposals)},
    )
    report = findings_report(steps, task, requirements or ())
    review_input = review["text"]
    if "findings" in report:
        review_input = [{key: value for key, value in item.items() if key != "quote"} for item in report["findings"]]
    synthesis_input = {**proposals, "ollama_review": review_input}
    if workflow_version >= REBUTTAL_WORKFLOW:
        if "findings" not in report:
            raise ProviderError("This workflow needs a structured review before rebuttal.")
        original = proposals["ollama_proposal"]
        local_findings = [item for item in review_input if item["source"] != "codex_proposal"]
        run(
            "rebuttal",
            "As the author of the Ollama proposal, respond once to each supplied finding. "
            "Use accept when the finding is correct and warrants changing your draft. "
            "Use reject when you disagree with the finding. Use unresolved when you cannot decide. "
            "Give a short reason for every decision. Citations are optional. If a citation supports a decision, "
            "copy one contiguous phrase of up to eight words from the selected task or proposal field. "
            "Preserve its spelling, case, and punctuation. Otherwise use source none and an empty quote.",
            {**intake, "ollama_proposal": original, "findings": local_findings},
            schema=REBUTTAL_SCHEMA,
            validate=lambda text: {"rebuttals": parse_rebuttal(text, report["findings"], task, original, hybrid=hybrid)},
            skip_text=None if local_findings else '{"responses":[]}',
        )
        responses = rebuttal_report(steps, task, report["findings"], hybrid=hybrid)["rebuttals"]
        accepted = {item["finding_id"] for item in responses if item["decision"] == "accept"}
        revised = run(
            "revision",
            "Revise your proposal to address the accepted findings. Preserve all original constraints and "
            "requirements. State any remaining assumptions. Return only the revised proposal.",
            {
                **intake, "ollama_proposal": original,
                "accepted_findings": [item for item in local_findings if item["id"] in accepted],
            },
            skip_text=None if accepted else original,
        )
        report.update(rebuttal_report(steps, task, report["findings"], hybrid=hybrid))
        synthesis_input.pop("ollama_proposal")
        synthesis_input.update(
            revised_ollama_proposal=revised["text"],
            ollama_review=[
                {**item, "source": "original_ollama_proposal"} if item["source"] == "ollama_proposal" else item
                for item in report["findings"]
            ],
            rebuttals=[
                {**item, "source": "original_ollama_proposal"} if item["source"] == "ollama_proposal" else item
                for item in responses
            ],
        )
    final = run(
        "synthesis",
        "Return a standalone implementation prompt. Preserve the original requirements and use the review "
        "to resolve gaps. Address critical findings or identify the ones that remain unresolved. "
        "Treat rebuttal decisions as the proposer's views and keep unsupported disagreements visible. "
        "When given a revised proposal, use it as the candidate and distinguish it from original proposal citations. "
        "State unresolved assumptions and include concrete acceptance checks with requirement IDs when available.",
        synthesis_input,
        hybrid,
    )
    if workflow_version == LATEST_WORKFLOW:
        targets = verification_targets(requirements or (), report["findings"])
        exclusions = [
            {key: entry[key] for key in ("id", "original_text", "interpretation")}
            for entry in requirements or () if entry["verification_status"] == "not_applicable"
        ]
        verification = run(
            "final_verification",
            "Assess text coverage in the synthesized prompt. Check the original task at target task, plus every "
            "listed requirement and critical finding. Return exactly one assessment per target ID. "
            "Apply the approved exclusions to the original task assessment and leave those items out. "
            "Use covered for full coverage, partial for a gap in an otherwise addressed item, and unresolved "
            "for a missing or uncertain item. Give a brief reason and an exact quote from the synthesized prompt "
            "for covered or partial. Use an empty quote if there is no support. Do not treat this as human verification.",
            {
                "task": task, "targets": targets, "approved_exclusions": exclusions,
                "synthesized_prompt": final["text"],
            },
            schema=VERIFICATION_SCHEMA,
            validate=lambda text: {"final_verification": parse_verification(text, targets, final["text"])},
        )
        report["final_verification"] = verification["final_verification"]
    return {
        "task": task, "mode": "hybrid" if hybrid else "local", "steps": steps, "final": final["text"],
        "workflow_version": workflow_version,
        **report,
    }
