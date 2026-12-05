import argparse
import json
import sqlite3
import sys
import unicodedata

from .benchmark import benchmark
from .providers import Codex, Ollama, ProviderError, find_codex
from .sessions import open_store
from .workflow import run_council, validate_task
from .workload import WorkloadBusy, local_workload


def _preview_cloud(prompt):
    print("Cloud-bound payload for Codex (JSON):", file=sys.stderr)
    print(json.dumps(json.loads(prompt), indent=2), file=sys.stderr, flush=True)


def _terminal_text(value):
    return "".join(
        character for character in value
        if character in "\n\t" or unicodedata.category(character) not in {"Cc", "Cf"}
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run a local or hybrid prompt-engineering council.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("models", help="List installed local Ollama models.")
    commands.add_parser("history", help="List recent sessions from the local database.")
    show = commands.add_parser("show", help="Read a session and its completed stages.")
    show.add_argument("session_id")
    bench = commands.add_parser("benchmark", help="Benchmark selected local models sequentially.")
    bench.add_argument("--model", action="append", required=True, help="Ollama model. Repeat for more models.")
    bench.add_argument("--context", type=int, action="append", choices=(4096, 8192, 16384, 32768),
                       help="Context size. Repeat for multiple sizes. Defaults to 4096, 8192, and 16384.")
    bench.add_argument("--vram-capacity-bytes", type=int,
                       help="Measured dedicated capacity used to assess an explicitly requested 32K context.")
    bench.add_argument("--timeout", type=int, default=180, help="Provider timeout in seconds (default: 180).")
    run = commands.add_parser("run", help="Generate an implementation prompt.")
    run.add_argument("task", help="Task text. Pass '-' to read the task from stdin.")
    run.add_argument("--model", required=True, help="Exact Ollama model name from the models command.")
    run.add_argument("--allow-cloud", action="store_true", help=(
        "Send the task and local model outputs to ChatGPT through Codex. "
        "Each payload is shown on stderr before it is sent. Up to two Codex calls."
    ))
    run.add_argument("--codex-exe", help="Path to the native Codex executable, if it is not found automatically.")
    run.add_argument("--codex-model", help="Model override for Codex. Otherwise the CLI default is used.")
    run.add_argument("--codex-effort", choices=("low", "medium", "high", "xhigh", "max", "ultra"),
                     help="Reasoning effort supported by the selected Codex model.")
    run.add_argument("--timeout", type=int, default=120, help="Provider timeout in seconds (default: 120).")
    run.add_argument("--json", action="store_true", help="Print the entire workflow result as JSON.")
    options = parser.parse_args(argv)
    try:
        if options.command == "models":
            models = Ollama(timeout=5).models()
            print(json.dumps(models, indent=2))
            return 0
        if options.command in ("history", "show"):
            with open_store() as store:
                try:
                    with local_workload():
                        store.mark_interrupted()
                except WorkloadBusy:
                    pass
                result = store.recent() if options.command == "history" else store.get(options.session_id)
            if result is None:
                raise ValueError("Session not found.")
            print(json.dumps(result, indent=2))
            return 0
        if not 1 <= options.timeout <= 900:
            parser.error("--timeout must be between 1 and 900 seconds")
        if options.command == "benchmark":
            with local_workload():
                result = benchmark(options.model, options.context or [4096, 8192, 16384], options.timeout,
                                   vram_capacity_bytes=options.vram_capacity_bytes)
            print(json.dumps(result, indent=2))
            return 0 if result["complete"] else 1
        if (options.codex_exe or options.codex_model or options.codex_effort) and not options.allow_cloud:
            parser.error("Codex options require --allow-cloud")
        task = sys.stdin.read(3001) if options.task == "-" else options.task
        validate_task(task)
        local = Ollama(options.model, options.timeout)
        cloud = None
        if options.allow_cloud:
            cloud = Codex(find_codex(options.codex_exe), options.codex_model, options.timeout, options.codex_effort)
        with local_workload(), open_store() as store:
            store.mark_interrupted()
            with store.session(task, options.model, options.codex_model, hybrid=cloud is not None) as session:
                session_id, save = session
                print(f"Session {session_id}", file=sys.stderr)
                result = run_council(task, local, cloud, _preview_cloud if cloud else None, checkpoint=save)
        result["session_id"] = session_id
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
