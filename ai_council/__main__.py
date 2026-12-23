import argparse
import json
import sqlite3
import sys
import unicodedata

from .benchmark import benchmark
from .evidence import CLAIM_CLASSES, EVIDENCE_KINDS, VERIFICATION_STATUSES
from .benchmark_dataset import LOCALES
from .local_model_schedule import local_model_session
from .providers import (
    ALL_PROVIDERS, CLOUD_PROVIDERS, CLOUD_PROVIDER_SPECS, CODEX_DEFAULT_MODEL, Codex, Ollama, ProviderError,
    check_cloud_provider_health, create_cloud_provider, find_codex,
)
from .requirements import PRIORITIES, REVIEW_STATUSES, extract_requirements, manual_requirements
from .sessions import open_store
from .workflow import (
    ALL_WORKFLOW_TEMPLATES, CONFIGURABLE_COUNCIL_WORKFLOW, TEMPLATE_WORKFLOWS, council_uses_cloud,
    normalize_council_config, run_council, validate_task, workflow_preset,
)
from .workload import WorkloadBusy, local_workload


def _preview_cloud(prompt):
    print("Cloud-bound payload for Codex (JSON):", file=sys.stderr)
    print(json.dumps(json.loads(prompt), indent=2), file=sys.stderr, flush=True)


def _terminal_text(value):
    return "".join(
        character for character in value
        if character in "\n\t" or unicodedata.category(character) not in {"Cc", "Cf"}
    )


def _read_task(value):
    task = sys.stdin.read(3001) if value == "-" else value
    validate_task(task)
    return task


def _add_run_metadata(store, result, session_id, revision, entries):
    result["session_id"] = session_id
    coverage = result.get("final_verification")
    if coverage is not None:
        print(f"Final coverage: {coverage['status']}", file=sys.stderr)
        if coverage["unresolved_targets"]:
            print(f"Open verification targets: {', '.join(coverage['unresolved_targets'])}", file=sys.stderr)
    saved = store.get(session_id)
    result["local_usage"] = saved["local_usage"]
    if saved["cloud_usage"] is not None:
        result["cloud_usage"] = saved["cloud_usage"]
    if entries is not None:
        latest = saved["registry"]["revision"]
        result.update(
            requirements_revision=revision, requirements=entries,
            latest_requirements_revision=latest, stale_stages=saved["stale_stages"],
        )
        if saved["stale_stages"]:
            print(f"Result used revision {revision}. Requirements are now at revision {latest}.", file=sys.stderr)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run a local or hybrid prompt-engineering council.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("models", help="List installed local Ollama models.")
    commands.add_parser("providers", help="List local and subscription CLI providers and their status.")
    commands.add_parser("history", help="List recent sessions from the local database.")
    show = commands.add_parser("show", help="Read a session and its completed stages.")
    show.add_argument("session_id")
    prepare = commands.add_parser("prepare", help="Save a requirements draft for review before running.")
    prepare.add_argument("task", help="Task text. Pass '-' to read the task from stdin.")
    prepare.add_argument("--model", required=True, help="Local model for extraction and subsequent workflow.")
    prepare.add_argument("--requirement", action="append", help="Enter an explicit requirement. Repeat for more.")
    prepare.add_argument("--timeout", type=int, default=120, help="Provider timeout in seconds (default: 120).")
    revise = commands.add_parser("revise", help="Apply a user correction as a new requirements revision.")
    revise.add_argument("session_id")
    revise.add_argument("--revision", type=int, required=True, help="Current revision shown by prepare or show.")
    edit = revise.add_mutually_exclusive_group(required=True)
    edit.add_argument("--requirement-id", help="Requirement to correct, for example R001.")
    edit.add_argument("--add", help="Original text of a requirement to add.")
    revise.add_argument("--interpretation")
    revise.add_argument("--priority", choices=PRIORITIES)
    revise.add_argument("--acceptance-criterion")
    revise.add_argument("--status", choices=REVIEW_STATUSES)
    revise.add_argument("--conflict-with", help="ID of the other requirement in a conflict.")
    revise.add_argument("--conflict-action", choices=("add", "resolve"))
    revise.add_argument("--conflict-note", help="Describe the conflict or its resolution.")
    evidence = commands.add_parser("evidence", help="Record and review local evidence.")
    evidence_commands = evidence.add_subparsers(dest="action", required=True)
    references = evidence_commands.add_parser("list", help="Recheck evidence for a requirements revision.")
    attach = evidence_commands.add_parser("add", help="Attach a local file and line range to a requirement.")
    decision = evidence_commands.add_parser("verify", help="Record a human verification decision.")
    claim = evidence_commands.add_parser("claim", help="Classify a claim for a requirement revision.")
    for action in (references, attach, decision, claim):
        action.add_argument("session_id")
        action.add_argument("--revision", type=int, required=action is not references)
    attach.add_argument("--requirement-id", required=True)
    attach.add_argument("--file", required=True, help="UTF-8 file path relative to the project root.")
    attach.add_argument("--start-line", required=True, type=int)
    attach.add_argument("--end-line", type=int, help="Inclusive ending line. Defaults to the starting line.")
    attach.add_argument("--kind", choices=EVIDENCE_KINDS, default="file")
    attach.add_argument("--label", help="Identify the saved test report, command result or document.")
    attach.add_argument("--source-url", help="HTTPS provenance for a saved external source.")
    attach.add_argument("--approve-external", action="store_true", help="Approve this exact saved external reference.")
    decision.add_argument("--requirement-id", required=True)
    decision.add_argument("--status", choices=VERIFICATION_STATUSES, required=True)
    decision.add_argument("--evidence", action="append", default=[], help="Evidence ID. Repeat to cite more.")
    decision.add_argument("--note", required=True, help="Why the selected status applies to this requirement.")
    claim.add_argument("--requirement-id", required=True)
    claim.add_argument("--classification", choices=CLAIM_CLASSES, required=True)
    claim.add_argument("--evidence", action="append", default=[])
    claim.add_argument("--text", required=True)
    bench = commands.add_parser("benchmark", help="Benchmark selected local models sequentially.")
    bench.add_argument("--model", action="append", required=True, help="Ollama model. Repeat for more models.")
    bench.add_argument("--context", type=int, action="append", choices=(4096, 8192, 16384, 32768),
                       help="Context size. Repeat for multiple sizes. Defaults to 4096, 8192, and 16384.")
    bench.add_argument("--vram-capacity-bytes", type=int,
                       help="Measured dedicated capacity used to assess an explicitly requested 32K context.")
    bench.add_argument("--timeout", type=int, default=180, help="Provider timeout in seconds (default: 180).")
    quality = commands.add_parser("quality-benchmark", help="Run the versioned SK/EN quality fixtures locally.")
    quality.add_argument("--model", action="append", required=True, help="Installed Ollama model. Repeat for more models.")
    quality.add_argument("--context", type=int, choices=(4096, 8192, 16384), default=8192)
    quality.add_argument("--timeout", type=int, default=180)
    quality.add_argument("--fixture", action="append", help="Select a fixture ID. Repeat to select more fixtures.")
    quality.add_argument("--locale", choices=LOCALES, action="append", help="Repeat to specify multiple languages.")
    quality.add_argument("--distractor-rows", type=int, default=0, help="Archive rows to insert into the long-context fixture.")
    quality.add_argument("--warm", action="store_true", help="Replay each cold case with its model still loaded.")
    run = commands.add_parser("run", help="Start a Master Prompt Engineering or General Problem Solving session.")
    run.add_argument("task", nargs="?", help="Task text for a direct run. Pass '-' to read the task from stdin.")
    run.add_argument("--session-id", help="Run a prepared session.")
    run.add_argument("--revision", type=int, help="Approve this exact revision of the prepared session.")
    run.add_argument("--model", help="Ollama model. Defaults to the saved model for a prepared session.")
    run.add_argument("--template", choices=ALL_WORKFLOW_TEMPLATES, default="master_prompt",
                     help="Council output template. Resume uses the saved template.")
    run.add_argument("--allow-cloud", action="store_true", help=(
        "Send the task, approved requirement entries if present, and local model outputs through Codex. "
        "Each payload is shown on stderr before it is sent. Up to two Codex calls."
    ))
    run.add_argument("--codex-exe", help="Path to the native Codex executable, if it is not found automatically.")
    run.add_argument("--claude-exe", help="Path to the Claude Code CLI executable, if not on PATH.")
    run.add_argument("--gemini-exe", help="Path to the Gemini CLI executable, if not on PATH.")
    run.add_argument("--kimi-exe", help="Path to the Kimi CLI executable, if not on PATH.")
    run.add_argument("--codex-model", help=f"Select a supported Codex model (default: {CODEX_DEFAULT_MODEL}).")
    run.add_argument("--codex-effort", choices=("low", "medium", "high", "xhigh", "max", "ultra"),
                     help="Reasoning effort supported by the selected Codex model.")
    run.add_argument("--main-brain-provider", choices=ALL_PROVIDERS,
                     help="Provider that performs final synthesis (default: codex when --allow-cloud, else ollama).")
    run.add_argument("--main-brain-model", help="Model for the main brain provider.")
    run.add_argument("--council-member", action="append", default=[],
                     help="Add a paid cloud model to the council as provider:model:role (role: proposer or reviewer).")
    run.add_argument("--timeout", type=int, default=120, help="Provider timeout in seconds (default: 120).")
    run.add_argument("--json", action="store_true", help="Print the entire workflow result as JSON.")
    resume = commands.add_parser("resume", help="Continue a session from its stored checkpoints.")
    resume.add_argument("session_id")
    resume.add_argument("--allow-cloud", action="store_true", help=(
        "Authorize sending the original task, approved requirements, and saved model outputs to Codex "
        "for outstanding stages within the saved cloud budget. Each cloud payload is previewed."
    ))
    resume.add_argument("--codex-exe", help="Path to the native Codex executable, if it is not found automatically.")
    resume.add_argument("--claude-exe", help="Path to the Claude Code CLI executable, if not on PATH.")
    resume.add_argument("--gemini-exe", help="Path to the Gemini CLI executable, if not on PATH.")
    resume.add_argument("--kimi-exe", help="Path to the Kimi CLI executable, if not on PATH.")
    resume.add_argument("--timeout", type=int, help="Provider timeout for legacy runs without a saved timeout.")
    resume.add_argument("--json", action="store_true", help="Print all stages and identify reused stages.")
    for execution in (run, resume):
        execution.add_argument("--context", type=int, choices=(8192, 16384), default=8192 if execution is run else None,
                               help="Ollama context size. Resume uses the saved context when available.")
    options = parser.parse_args(argv)
    try:
        if options.command == "models":
            models = Ollama(timeout=5).models()
            print(json.dumps(models, indent=2))
            return 0
        if options.command == "providers":
            entries = []
            try:
                ollama_version = Ollama(timeout=5).health().version
                entries.append({"id": "ollama", "display_name": "Ollama", "kind": "local",
                                "status": "available", "version": ollama_version})
            except ProviderError as error:
                entries.append({"id": "ollama", "display_name": "Ollama", "kind": "local",
                                "status": error.code, "version": None})
            for pid in CLOUD_PROVIDERS:
                spec = CLOUD_PROVIDER_SPECS[pid]
                try:
                    health = check_cloud_provider_health(pid, timeout=5)
                    status, version = "available", health.version
                except ProviderError as error:
                    status, version = error.code, None
                entries.append({
                    "id": pid, "display_name": spec.display_name, "kind": "cloud",
                    "destination": spec.destination, "default_model": spec.default_model,
                    "models": list(spec.models), "status": status, "version": version,
                })
            print(json.dumps(entries, indent=2))
            return 0
        if options.command in ("history", "show"):
            with open_store() as store:
                try:
                    with local_workload():
                        store.mark_interrupted()
                except WorkloadBusy:
                    pass
                result = store.recent() if options.command == "history" else store.get(options.session_id)
                if options.command == "show" and result is not None and result["registry"] is not None:
                    result["verification"] = store.evidence.report(options.session_id, result["registry"]["revision"])
            if result is None:
                raise ValueError("Session not found.")
            print(json.dumps(result, indent=2))
            return 0
        if options.command == "evidence":
            with open_store() as store:
                registry = store.evidence
                if options.action == "add":
                    end_line = options.start_line if options.end_line is None else options.end_line
                    result = {"id": registry.add_file(
                        options.session_id, options.revision, options.requirement_id,
                        options.file, options.start_line, end_line,
                        kind=options.kind, label=options.label, locator=options.source_url,
                        external_approved=options.approve_external,
                    )}
                elif options.action == "claim":
                    result = {"id": registry.add_claim(
                        options.session_id, options.revision, options.requirement_id, options.text,
                        options.classification, options.evidence,
                    )}
                else:
                    if options.action == "verify":
                        registry.verify(
                            options.session_id, options.revision, options.requirement_id,
                            options.status, options.evidence, options.note,
                        )
                    result = registry.report(options.session_id, options.revision)
            print(json.dumps(result, indent=2))
            return 0
        if options.command == "revise":
            with open_store() as store:
                store.revise_requirements(
                    options.session_id, options.revision, requirement_id=options.requirement_id,
                    addition=options.add, interpretation=options.interpretation, priority=options.priority,
                    acceptance_criterion=options.acceptance_criterion, status=options.status,
                    conflict_with=options.conflict_with, conflict_action=options.conflict_action,
                    conflict_note=options.conflict_note,
                )
                result = store.get(options.session_id)
            print(json.dumps(result, indent=2))
            return 0
        if options.timeout is not None and not 1 <= options.timeout <= 900:
            parser.error("--timeout must be between 1 and 900 seconds")
        if options.command == "prepare":
            task = _read_task(options.task)
            if options.requirement:
                entries = manual_requirements(options.requirement)
            else:
                with local_workload():
                    entries = extract_requirements(task, Ollama(options.model, options.timeout))
            with open_store() as store:
                result = store.get(store.prepare(task, options.model, entries))
            print(json.dumps(result, indent=2))
            return 0
        if options.command == "benchmark":
            with local_workload():
                result = benchmark(options.model, options.context or [4096, 8192, 16384], options.timeout,
                                   vram_capacity_bytes=options.vram_capacity_bytes)
            print(json.dumps(result, indent=2))
            return 0 if result["complete"] else 1
        if options.command == "quality-benchmark":
            from .quality_benchmark import quality_benchmark
            result = quality_benchmark(
                options.model, options.context, options.timeout, fixture_ids=options.fixture,
                locales=options.locale, distractor_rows=options.distractor_rows, warm=options.warm,
            )
            print(json.dumps(result, indent=2))
            return 0 if result["complete"] else 1
        if options.command == "resume":
            exe_map = {
                "codex": options.codex_exe, "claude": options.claude_exe,
                "gemini": options.gemini_exe, "kimi": options.kimi_exe,
            }
            if any(exe_map.values()) and not options.allow_cloud:
                parser.error("Cloud executable flags require --allow-cloud")
            with local_workload(), open_store() as store:
                session = store.get(options.session_id)
                preset = None if session is None else workflow_preset(session["workflow_version"])
                if preset is not None:
                    name = "Local Only" if preset == "local_only" else "Quick"
                    raise ValueError(f"Resume the {name} preset from Session History in the browser.")
                store.mark_interrupted()
                with store.resume(options.session_id, allow_cloud=options.allow_cloud, context=options.context,
                                  timeout=options.timeout, record_defaults=True) as (saved, checkpoint):
                    entries = saved["registry"]["entries"] if saved["registry"] is not None else None
                    timeout = saved["execution"]["timeout"] or options.timeout or 120
                    context = saved["execution"]["context"] or options.context or 8192
                    model = Ollama(saved["local_model"], timeout, context=context)
                    council_config = saved.get("council_config")
                    cloud = None
                    cloud_factory = None
                    if saved["pending_cloud_stages"]:
                        if saved["workflow_version"] == CONFIGURABLE_COUNCIL_WORKFLOW:
                            def cloud_factory(_stage, provider, model_name, reasoning_effort):
                                return create_cloud_provider(
                                    provider, model=model_name, executable=exe_map.get(provider),
                                    timeout=timeout, reasoning_effort=reasoning_effort,
                                )
                        else:
                            cloud = Codex(
                                find_codex(options.codex_exe), saved["codex_model"], timeout,
                                saved["cloud_usage"]["codex_effort"],
                            )
                    has_cloud = cloud is not None or cloud_factory is not None
                    with local_model_session(model, defer_residency=True) as scheduled:
                        result = run_council(
                            saved["task"], scheduled, cloud, _preview_cloud if has_cloud else None,
                            checkpoint=checkpoint, requirements=entries,
                            completed_steps=saved["steps"],
                            before_cloud=checkpoint.reserve_cloud if has_cloud else None,
                            before_local=checkpoint.reserve_local,
                            workflow_version=saved["workflow_version"],
                            hybrid=saved["mode"] == "hybrid",
                            project_context=store.context_for_session(options.session_id),
                            council_config=council_config,
                            cloud_factory=cloud_factory,
                        )
                result["reused_stages"] = [step["stage"] for step in saved["steps"]]
                _add_run_metadata(store, result, options.session_id, saved["requirements_revision"], entries)
            print(json.dumps(result, indent=2) if options.json else _terminal_text(result["final"]))
            return 0
        exe_map = {
            "codex": options.codex_exe, "claude": options.claude_exe,
            "gemini": options.gemini_exe, "kimi": options.kimi_exe,
        }
        if (options.codex_exe or options.codex_model or options.codex_effort
                or options.claude_exe or options.gemini_exe or options.kimi_exe) and not options.allow_cloud:
            parser.error("Cloud provider options require --allow-cloud")
        if options.session_id is None:
            if options.task is None or not options.model or options.revision is not None:
                parser.error("A direct run requires task text and --model. Use --revision with --session-id.")
            task = _read_task(options.task)
        elif options.task is not None or options.revision is None or options.revision < 1:
            parser.error("A prepared run requires --session-id and a positive --revision, without task text.")
        entries = None
        model = options.model
        use_configurable = (
            options.main_brain_provider is not None
            or bool(options.council_member)
            or options.template not in TEMPLATE_WORKFLOWS
        )
        cloud = None
        cloud_factory = None
        codex_model = None
        council_config = None
        workflow_version = TEMPLATE_WORKFLOWS.get(options.template, CONFIGURABLE_COUNCIL_WORKFLOW)
        with local_workload(), open_store() as store:
            store.mark_interrupted()
            if options.session_id is not None:
                saved = store.get(options.session_id)
                if saved is None or saved["status"] != "draft" or saved["registry"] is None:
                    raise ValueError("Prepared draft session not found.")
                if saved["registry"]["revision"] != options.revision:
                    raise ValueError("The requirements revision changed. Review the current intake before running.")
                task = saved["task"]
                model = options.model or saved["local_model"]
                entries = saved["registry"]["entries"]
            if use_configurable:
                parsed_members = []
                for spec in options.council_member:
                    parts = spec.split(":")
                    if len(parts) != 3:
                        raise ValueError("Format --council-member as provider:model:role.")
                    m_provider, m_model, m_role = parts
                    parsed_members.append({
                        "provider": m_provider, "model": m_model or None, "role": m_role,
                        "reasoning_effort": options.codex_effort if m_provider == "codex" else None,
                    })
                if not parsed_members and options.allow_cloud and options.main_brain_provider is None:
                    parsed_members.append({
                        "provider": "codex", "model": options.codex_model or None, "role": "proposer",
                        "reasoning_effort": options.codex_effort,
                    })
                brain_provider = options.main_brain_provider or ("codex" if options.allow_cloud else "ollama")
                brain_model = options.main_brain_model or (
                    options.codex_model if brain_provider == "codex" else (model if brain_provider == "ollama" else None)
                )
                council_config = normalize_council_config(
                    {
                        "template": options.template,
                        "main_brain": {
                            "provider": brain_provider, "model": brain_model,
                            "reasoning_effort": options.codex_effort if brain_provider == "codex" else None,
                        },
                        "council_members": parsed_members,
                    },
                    local_model=model, template=options.template,
                )
                workflow_version = CONFIGURABLE_COUNCIL_WORKFLOW
                is_hybrid = council_uses_cloud(council_config)
                if is_hybrid and not options.allow_cloud:
                    parser.error("Cloud main brain or council members require --allow-cloud.")
                if is_hybrid:
                    def cloud_factory(_stage, provider, model_name, reasoning_effort):
                        return create_cloud_provider(
                            provider, model=model_name, executable=exe_map.get(provider),
                            timeout=options.timeout, reasoning_effort=reasoning_effort,
                        )
            else:
                if options.allow_cloud:
                    codex_model = options.codex_model or CODEX_DEFAULT_MODEL
                    cloud = Codex(find_codex(options.codex_exe), codex_model, options.timeout, options.codex_effort)
                is_hybrid = cloud is not None
            has_cloud = cloud is not None or cloud_factory is not None
            local = Ollama(model, options.timeout, context=options.context)
            with store.session(
                task, model, codex_model, hybrid=is_hybrid,
                prepared_id=options.session_id, revision=options.revision, codex_effort=options.codex_effort,
                workflow_version=workflow_version, context=options.context, timeout=options.timeout,
                pin_local_budget=True, council_config=council_config,
            ) as session:
                session_id, save = session
                print(f"Session {session_id}", file=sys.stderr)
                with local_model_session(local, defer_residency=True) as scheduled:
                    result = run_council(
                        task, scheduled, cloud, _preview_cloud if has_cloud else None, checkpoint=save,
                        requirements=entries, before_cloud=save.reserve_cloud if has_cloud else None,
                        before_local=save.reserve_local, workflow_version=workflow_version,
                        council_config=council_config, cloud_factory=cloud_factory,
                    )
            _add_run_metadata(store, result, session_id, options.revision, entries)
        print(json.dumps(result, indent=2) if options.json else _terminal_text(result["final"]))
        return 0
    except (ProviderError, ValueError) as error:
        print(f"AI Council: {error}", file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error):
        print("AI Council: Could not access the local session store or workload lock.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("AI Council cancelled.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
