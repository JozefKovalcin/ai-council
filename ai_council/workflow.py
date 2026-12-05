from dataclasses import asdict
import json
from time import monotonic

from .providers import ProviderError


def validate_task(task):
    if not task.strip() or len(task.encode("utf-8")) > 3000:
        raise ValueError("Provide a nonempty task of at most 3,000 UTF-8 bytes.")


def run_council(task, local, cloud=None, preview_cloud=None, *, checkpoint=None, requirements=None):
    validate_task(task)
    if cloud is not None and preview_cloud is None:
        raise ValueError("Hybrid runs require a cloud payload preview.")

    steps = []
    intake = {"task": task}
    if requirements is not None:
        intake["requirements"] = [
            {key: entry[key] for key in ("id", "interpretation", "priority", "acceptance_criterion", "verification_status")}
            for entry in requirements
        ]

    def run(stage, instructions, inputs, use_cloud=False):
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
        }, ensure_ascii=False)
        if use_cloud:
            preview_cloud(prompt)
        started = monotonic()
        try:
            response = (cloud if use_cloud else local).generate(prompt)
        except ProviderError as error:
            raise ProviderError(f"{stage}: {error}") from None
        step = {
            "stage": stage,
            "provider": "codex" if use_cloud else "ollama",
            "seconds": round(monotonic() - started, 3),
            **asdict(response),
        }
        if checkpoint is not None:
            checkpoint(step)
        steps.append(step)
        return response.text

    proposal_instructions = (
        "Independently draft an implementation prompt for the original task. "
        "Include objective, requirements, constraints, deliverables, and acceptance checks. "
        "Label unresolved assumptions."
    )
    proposals = {
        **intake,
        "ollama_proposal": run("ollama_proposal", proposal_instructions, intake),
    }
    if cloud is not None:
        proposals["codex_proposal"] = run("codex_proposal", proposal_instructions, intake, True)
    review = run(
        "cross_examination",
        "Review the draft proposals against the original task. Identify missing requirements, unsupported "
        "assumptions, contradictions, and concrete corrections. Refer to the relevant proposal by name.",
        proposals,
    )
    final = run(
        "synthesis",
        "Return a standalone implementation prompt. Preserve the original requirements and use the review "
        "to resolve gaps. State unresolved assumptions and include concrete acceptance checks.",
        {**proposals, "ollama_review": review},
        cloud is not None,
    )
    return {"task": task, "mode": "hybrid" if cloud is not None else "local", "steps": steps, "final": final}
