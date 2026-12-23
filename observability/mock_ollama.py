"""Deterministic mock Ollama server for GPU-free Docker Compose, K8s, and CI runs.

Implements the exact loopback Ollama HTTP API contract consumed by AI Council:
- GET  /api/version
- GET  /api/tags
- GET  /api/ps
- POST /api/show
- POST /api/generate (streaming NDJSON and non-streaming JSON)

Models:
- gemma4:12b, gpt-oss:20b, qwen3.5:9b -> return valid schema-compliant responses
  with contiguous verbatim quotes so all 6 pipeline stages pass guardrails.
- mock-guardrail-fail:demo -> intentionally returns a paraphrased quote during
  cross-examination so AI Council's citation_verbatim guardrail blocks it and
  Prometheus/Grafana display live guardrail failure metrics.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
from threading import Lock
import time
from typing import Any


MOCK_VERSION = "0.40.21-mock"

MOCK_MODELS: list[dict[str, Any]] = [
    {
        "name": "gemma4:12b",
        "model": "gemma4:12b",
        "size": 8_020_848_640,
        "digest": "mock-digest-gemma4-12b",
        "details": {"family": "gemma", "parameter_size": "12B", "quantization_level": "Q4_K_M"},
    },
    {
        "name": "gpt-oss:20b",
        "model": "gpt-oss:20b",
        "size": 13_797_580_800,
        "digest": "mock-digest-gpt-oss-20b",
        "details": {"family": "gpt-oss", "parameter_size": "20B", "quantization_level": "MXFP4"},
    },
    {
        "name": "qwen3.5:9b",
        "model": "qwen3.5:9b",
        "size": 6_549_825_536,
        "digest": "mock-digest-qwen35-9b",
        "details": {"family": "qwen3", "parameter_size": "9B", "quantization_level": "Q4_K_M"},
    },
    {
        "name": "mock-guardrail-fail:demo",
        "model": "mock-guardrail-fail:demo",
        "size": 1_073_741_824,
        "digest": "mock-digest-guardrail-fail",
        "details": {"family": "mock", "parameter_size": "1B", "quantization_level": "Q4_K_M"},
    },
]

_MODEL_BY_NAME = {item["name"]: item for item in MOCK_MODELS}


def _strip_local_suffix(name: str) -> str:
    return name[:-6] if name.endswith(":local") else name


def _extract_verbatim_phrase(text: str, *, max_words: int = 5) -> str:
    """Extract a clean contiguous substring with no line breaks from text."""
    if not isinstance(text, str) or not text.strip():
        return ""
    for line in text.splitlines():
        candidate = line.strip()
        if not candidate:
            continue
        words = candidate.split()
        phrase = " ".join(words[:max_words]).rstrip(",;:.")
        if phrase and phrase in text:
            return phrase
        # Fall back to exact slice of the first line.
        slice_text = candidate[:40].strip()
        if slice_text and slice_text in text:
            return slice_text
    return text.strip()[:30]


def _extract_phrase_containing(text: str, fallback: str) -> str:
    phrase = _extract_verbatim_phrase(text, max_words=6)
    if phrase and phrase in text:
        return phrase
    return _extract_verbatim_phrase(fallback, max_words=4)


def _parse_stage_prompt(prompt: str) -> tuple[str, dict[str, Any]]:
    try:
        envelope = json.loads(prompt)
    except (ValueError, TypeError):
        return "", {}
    if not isinstance(envelope, dict):
        return "", {}
    instructions = envelope.get("instructions")
    inputs = envelope.get("input")
    if isinstance(instructions, str) and isinstance(inputs, dict):
        return instructions, inputs
    return "", {}


def build_mock_response(model_name: str, prompt: str, format_schema: dict[str, Any] | None) -> str:
    """Generate a deterministic response matching AI Council's stage schemas."""
    properties = format_schema.get("properties", {}) if isinstance(format_schema, dict) else {}
    _instructions, inputs = _parse_stage_prompt(prompt)

    # Connectivity smoke probe (non-workflow short prompt)
    if not inputs and not properties:
        if re.search(r"\bOK\b", prompt):
            return "OK"
        return f"Mock response from {model_name}: connectivity verified."

    task = str(inputs.get("task", ""))
    proposal = str(inputs.get("ollama_proposal", ""))

    # 1. Cross-examination (REVIEW_SCHEMA)
    if "findings" in properties:
        if model_name.startswith("mock-guardrail-fail"):
            return json.dumps({
                "findings": [
                    {
                        "category": "requirement_gap",
                        "severity": "critical",
                        "requirement_ids": [],
                        "source": "task",
                        "quote": "this quote was deliberately paraphrased",
                        "summary": "Simulated hallucinated quotation to exercise the citation guardrail.",
                        "recommendation": "Use a contiguous verbatim quote from the original task.",
                    }
                ]
            })
        reqs = inputs.get("requirements") or []
        req_ids = [
            entry["id"] for entry in reqs
            if isinstance(entry, dict) and isinstance(entry.get("id"), str)
        ][:1]
        quote = _extract_verbatim_phrase(task, max_words=5)
        source = "task"
        if not quote and proposal:
            quote = _extract_verbatim_phrase(proposal, max_words=5)
            source = "ollama_proposal"
        findings = []
        if quote:
            findings.append({
                "category": "technical_risk",
                "severity": "important",
                "requirement_ids": req_ids,
                "source": source,
                "quote": quote,
                "summary": "Explicit error handling and deterministic boundary checks should be spelled out.",
                "recommendation": "Specify input validation rules, failure exit codes, and automated test checks.",
            })
        return json.dumps({"findings": findings})

    # 2. Rebuttal (REBUTTAL_SCHEMA)
    if "responses" in properties:
        raw_findings = inputs.get("findings") or []
        responses = []
        quote = _extract_verbatim_phrase(proposal, max_words=4)
        for item in raw_findings:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                continue
            responses.append({
                "finding_id": item["id"],
                "decision": "accept",
                "reason": "Accepted to strengthen validation and make acceptance checks deterministic.",
                "source": "ollama_proposal" if quote else "none",
                "quote": quote if quote else "",
            })
        return json.dumps({"responses": responses})

    # 3. Final verification (VERIFICATION_SCHEMA)
    if "assessments" in properties:
        synthesis = str(inputs.get("synthesized_prompt") or inputs.get("synthesized_answer") or "")
        targets = inputs.get("targets") or []
        quote = _extract_verbatim_phrase(synthesis, max_words=5)
        assessments = []
        for target in targets:
            if not isinstance(target, dict) or not isinstance(target.get("id"), str):
                continue
            assessments.append({
                "target_id": target["id"],
                "status": "covered",
                "reason": "Addressed directly in the synthesized deliverable with verifiable checks.",
                "quote": quote,
            })
        return json.dumps({"assessments": assessments})

    # 4. Revision stage
    if "accepted_findings" in inputs:
        return (
            f"Revised implementation plan for: {task}\n\n"
            "Scope & validation: Preserve original inputs read-only, validate schema and encoding "
            "deterministically, report actionable row/field errors with non-zero exit codes, and "
            "emit a machine-readable summary.\n\n"
            "Acceptance checks: Verify happy-path output, invalid-input rejection, unchanged source "
            "checksums, and automated regression tests.\n"
            "Unresolved assumptions: Confirm target runtime version and maximum expected input size."
        )

    # 5. Synthesis stage
    if "ollama_review" in inputs or "candidates" in inputs:
        req_lines = []
        for req in inputs.get("requirements") or []:
            if isinstance(req, dict) and req.get("verification_status") != "not_applicable":
                req_lines.append(f"- {req.get('id')}: {req.get('acceptance_criterion') or req.get('interpretation')}")
        req_section = ("\n".join(req_lines) + "\n\n") if req_lines else ""
        return (
            f"Standalone implementation prompt for: {task}\n\n"
            "Objective: Deliver a minimal, deterministic, well-tested implementation satisfying every "
            "stated requirement without modifying source inputs.\n\n"
            f"{req_section}"
            "Architecture & failure handling: Separate pure validation logic from CLI/IO boundaries, "
            "validate structured inputs strictly, fail loudly on malformed data, and preserve auditability.\n\n"
            "Acceptance checks: Unit tests cover nominal flows, boundary errors, and source immutability. "
            "Unresolved assumptions: Confirm deployment resource limits before production rollout."
        )

    # 6. Initial independent proposal
    return (
        f"Independent proposal for: {task}\n\n"
        "Objective: Implement a reliable, testable solution that preserves source data and reports "
        "deterministic validation errors.\n"
        "Constraints: Keep dependencies minimal, avoid silent fallbacks, and enforce strict input checks.\n"
        "Acceptance checks: Automated tests pass for valid, invalid, and edge-case inputs.\n"
        "Unresolved assumptions: None beyond explicitly stated requirements."
    )


class MockOllamaState:
    def __init__(self, *, ttft_ms: int = 25, chunk_delay_ms: int = 5):
        self.lock = Lock()
        self.loaded: list[dict[str, Any]] = []
        self.ttft_ms = max(0, ttft_ms)
        self.chunk_delay_ms = max(0, chunk_delay_ms)

    def set_loaded(self, model_name: str) -> None:
        meta = _MODEL_BY_NAME.get(model_name)
        if meta is None:
            return
        entry = {
            "name": model_name,
            "model": model_name,
            "size": meta["size"],
            "size_vram": meta["size"],
            "digest": meta["digest"],
            "details": meta["details"],
            "context_length": 8192,
            "expires_at": "2099-01-01T00:00:00Z",
        }
        with self.lock:
            self.loaded = [entry]

    def unload(self, model_name: str | None = None) -> None:
        with self.lock:
            if model_name is None:
                self.loaded = []
            else:
                self.loaded = [item for item in self.loaded if item["name"] != model_name]

    def running(self) -> list[dict[str, Any]]:
        with self.lock:
            return list(self.loaded)


def _make_handler(state: MockOllamaState):
    class MockOllamaHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, _format: str, *_args: Any) -> None:
            # Suppress noisy default stderr logs.
            return

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            value = json.loads(raw.decode("utf-8"))
            return value if isinstance(value, dict) else {}

        def do_GET(self) -> None:
            if self.path == "/api/version":
                self._send_json(200, {"version": MOCK_VERSION})
                return
            if self.path == "/api/tags":
                self._send_json(200, {"models": MOCK_MODELS})
                return
            if self.path == "/api/ps":
                self._send_json(200, {"models": state.running()})
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            try:
                payload = self._read_json()
            except ValueError:
                self._send_json(400, {"error": "invalid json"})
                return

            if self.path == "/api/show":
                model_name = _strip_local_suffix(str(payload.get("model", "")))
                if model_name not in _MODEL_BY_NAME:
                    self._send_json(404, {"error": "model not found"})
                    return
                self._send_json(
                    200,
                    {
                        "model_info": {
                            "general.architecture": "llama",
                            "llama.context_length": 32768,
                        }
                    },
                )
                return

            if self.path == "/api/generate":
                raw_model = str(payload.get("model", ""))
                model_name = _strip_local_suffix(raw_model)
                if model_name not in _MODEL_BY_NAME:
                    self._send_json(404, {"error": "model not found"})
                    return
                if payload.get("keep_alive") == 0 and "prompt" not in payload:
                    state.unload(model_name)
                    self._send_json(200, {"model": model_name, "done": True})
                    return

                state.set_loaded(model_name)
                prompt = str(payload.get("prompt", ""))
                format_schema = payload.get("format")
                response_text = build_mock_response(model_name, prompt, format_schema)

                prompt_tokens = max(16, len(prompt.encode("utf-8")) // 4)
                eval_tokens = max(8, len(response_text.encode("utf-8")) // 4)
                # Realistic simulated throughput (~60 tok/s for 9-12B, ~40 tok/s for 20B).
                tps = 42.0 if "20b" in model_name else 68.0
                eval_duration_ns = int((eval_tokens / tps) * 1_000_000_000)
                load_duration_ns = 15_000_000
                prompt_eval_duration_ns = max(5_000_000, int(prompt_tokens * 250_000))
                total_duration_ns = load_duration_ns + prompt_eval_duration_ns + eval_duration_ns

                stats = {
                    "model": model_name,
                    "done_reason": "stop",
                    "prompt_eval_count": prompt_tokens,
                    "prompt_eval_cached_count": 0,
                    "eval_count": eval_tokens,
                    "load_duration": load_duration_ns,
                    "prompt_eval_duration": prompt_eval_duration_ns,
                    "eval_duration": eval_duration_ns,
                    "total_duration": total_duration_ns,
                }

                if payload.get("stream") is True:
                    # Emit NDJSON chunks over HTTP/1.1 with Connection: close so readline loops terminate cleanly.
                    chunks = [
                        response_text[i : i + 48]
                        for i in range(0, len(response_text), 48)
                    ] or [response_text]
                    body_lines = []
                    for chunk in chunks:
                        body_lines.append(
                            json.dumps({"model": model_name, "response": chunk, "done": False}) + "\n"
                        )
                    body_lines.append(json.dumps({**stats, "response": "", "done": True}) + "\n")
                    encoded_lines = [line.encode("utf-8") for line in body_lines]
                    total_bytes = sum(len(line) for line in encoded_lines)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-ndjson")
                    self.send_header("Content-Length", str(total_bytes))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    if state.ttft_ms:
                        time.sleep(state.ttft_ms / 1000.0)
                    for idx, encoded in enumerate(encoded_lines):
                        self.wfile.write(encoded)
                        self.wfile.flush()
                        if idx < len(encoded_lines) - 2 and state.chunk_delay_ms:
                            time.sleep(state.chunk_delay_ms / 1000.0)
                    return

                if state.ttft_ms:
                    time.sleep(state.ttft_ms / 1000.0)
                self._send_json(200, {**stats, "response": response_text, "done": True})
                return

            self._send_json(404, {"error": "not found"})

    return MockOllamaHandler


def create_server(host: str = "127.0.0.1", port: int = 11434, *, ttft_ms: int = 25, chunk_delay_ms: int = 5):
    state = MockOllamaState(ttft_ms=ttft_ms, chunk_delay_ms=chunk_delay_ms)
    return ThreadingHTTPServer((host, port), _make_handler(state))


def main() -> None:
    host = os.environ.get("MOCK_OLLAMA_HOST", "0.0.0.0")
    port = int(os.environ.get("MOCK_OLLAMA_PORT", "11434"))
    ttft_ms = int(os.environ.get("MOCK_OLLAMA_TTFT_MS", "25"))
    chunk_delay_ms = int(os.environ.get("MOCK_OLLAMA_CHUNK_DELAY_MS", "5"))
    server = create_server(host, port, ttft_ms=ttft_ms, chunk_delay_ms=chunk_delay_ms)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
