import json
import re
import unicodedata

from .workflow import WORKFLOW_TEMPLATES, workflow_template

_SESSION_FIELDS = (
    "id", "task", "mode", "status", "created_at", "workflow_version", "local_model",
    "codex_model", "requirements_revision", "requirement_history", "stale_stages", "final",
)


def build_export(session, checkpoints):
    rebuttals = session.get("rebuttals", [])
    findings = session.get("findings", [])
    answered_ids = {entry["finding_id"] for entry in rebuttals}
    execution_revision = session.get("execution", {}).get("execution_revision", 1)
    return {
        **{field: session[field] for field in _SESSION_FIELDS},
        "template": workflow_template(session["workflow_version"], session.get("council_config")),
        **({"preset": session["preset"]} if "preset" in session else {}),
        **({"council_config": session["council_config"]} if session.get("council_config") else {}),
        **({"execution_revision": execution_revision} if execution_revision > 1 else {}),
        **({"replacement": session["replacement"]} if session.get("replacement") else {}),
        "steps": checkpoints,
        "findings": findings,
        "rebuttals": rebuttals,
        "debate_summary": {
            **({"converged_at_round": session["converged_at_round"]} if "converged_at_round" in session else {}),
            **({"rejected_findings": session["rejected_findings"]} if "rejected_findings" in session else {}),
            "structured_review_saved": "findings" in session,
            "finding_count": len(findings),
            "decisions": {
                decision: [{"finding_id": entry["finding_id"], "proposal_author": entry["proposal_author"]}
                           for entry in rebuttals if entry["decision"] == decision]
                for decision in ("accept", "reject", "unresolved")
            },
            "findings_without_rebuttal": [entry["id"] for entry in findings if entry["id"] not in answered_ids],
        },
        "unresolved_disagreements": [entry for entry in rebuttals if entry["decision"] == "unresolved"],
        "unresolved_assumptions": session.get("unresolved_assumptions", []),
        "final_verification": session.get("final_verification"),
        "evidence_report": session["evidence_report"],
        "cloud_usage": session["cloud_usage"],
        "local_usage": session["local_usage"],
    }


def _json(value):
    return json.dumps(value, ensure_ascii=False, indent=2)


def _safe_text(value):
    return "".join(
        json.dumps(char)[1:-1] if char not in "\r\n\t\u200c\u200d" and unicodedata.category(char) in {"Cc", "Cf", "Cs"}
        else char for char in value
    )


def render_export(data, format):
    if format == "json":
        return _json(data) + "\n"
    info = {"template": data["template"],
            **({"preset": data["preset"]} if "preset" in data else {}),
            **({"council_config": data["council_config"]} if "council_config" in data else {}),
            **({"execution_revision": data["execution_revision"]} if "execution_revision" in data else {}),
            **({"replacement": data["replacement"]} if "replacement" in data else {}),
            **{field: data[field] for field in _SESSION_FIELDS if field not in ("task", "final", "requirement_history")}}
    output_heading = WORKFLOW_TEMPLATES.get(data["template"], WORKFLOW_TEMPLATES["master_prompt"])["output_heading"]
    sections = [
        (output_heading, data["final"]),
        ("Original task", data["task"]),
        ("Session", _json(info)),
        ("Requirements and revisions", _json(data["requirement_history"])),
        ("Final coverage", _json(data["final_verification"])),
        ("Debate summary", _json(data["debate_summary"])),
        ("Findings and rebuttals", _json({"findings": data["findings"], "rebuttals": data["rebuttals"]})),
        ("Unresolved disagreements and assumptions", _json({
            "disagreements": data["unresolved_disagreements"], "assumptions": data["unresolved_assumptions"],
        })),
        ("Evidence report", _json(data["evidence_report"])),
        ("Execution metrics", _json({
            "stages": [{key: value for key, value in step.items() if key != "text"} for step in data["steps"]],
            "cloud_usage": data["cloud_usage"],
            "local_usage": data["local_usage"],
        })),
        *((f"Stage {number}", step["stage"] + "\n\n" + step["text"])
          for number, step in enumerate(data["steps"], 1)),
    ]
    report = ["# AI Council session" if format == "markdown" else "AI Council session"]
    for heading, content in sections:
        content = _safe_text(content)
        if format == "markdown":
            # Treat generated output as literal text even when it contains Markdown or HTML.
            fence = "`" * max(3, 1 + max((len(run) for run in re.findall(r"`+", content)), default=0))
            report.append(f"## {heading}\n\n{fence}\n{content}\n{fence}")
        else:
            report.append(f"{heading}\n{content}")
    return "\n\n".join(report) + "\n"
