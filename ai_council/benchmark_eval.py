"""Reproducible A–E benchmark comparison store with blinded human evaluation."""

from __future__ import annotations

from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from time import monotonic
from uuid import uuid4

from .benchmark_dataset import (
    LOCALES,
    QUALITY_VERSION,
    load_quality_suite,
    quality_prompt_sha256,
    render_quality_prompt,
    score_quality_output,
)
from .capacity import MEASURED_PROFILES
from .providers import CLOUD_PROVIDERS, Ollama, ProviderError
from .workload import local_workload


BENCHMARK_ARMS: tuple[dict, ...] = (
    {"arm": "A", "label": "Single cloud model", "requires_cloud": True},
    {"arm": "B", "label": "Cloud self-review", "requires_cloud": True},
    {"arm": "C", "label": "Cloud + 1 local reviewer", "requires_cloud": True},
    {"arm": "D", "label": "Full hybrid council", "requires_cloud": True},
    {"arm": "E", "label": "Local-only council", "requires_cloud": False},
)
_ARM_META = {entry["arm"]: entry for entry in BENCHMARK_ARMS}
_VALID_CONTEXTS = (8192, 16384)
_DEFAULT_CLOUD_LIMITATION = (
    "Requires explicit per-request cloud authorization; never executed automatically."
)
_SCORING_LIMITATION = (
    "Deterministic checks verify JSON structure and reference IDs only; prose quality requires human review."
)
_IMPORTED_LIMITATION = (
    "Recorded offline for deterministic and blinded human evaluation; not a live in-app cloud dispatch."
)
_HARDWARE_DISCLAIMER = (
    "Reference peaks were measured on an AMD Radeon RX 9070 XT (16 GiB VRAM, 32 GiB RAM) with Ollama 0.40.21; "
    "other hardware, drivers, quantizations, and desktop workloads will differ."
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _blind_labels(blind_seed: str) -> dict[str, str]:
    ordered = sorted(
        (entry["arm"] for entry in BENCHMARK_ARMS),
        key=lambda arm: sha256(f"{blind_seed}:{arm}".encode("utf-8")).hexdigest(),
    )
    return {arm: f"Candidate {index}" for index, arm in enumerate(ordered, start=1)}


def _parse_json_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except ValueError:
        return []
    return [str(item) for item in value] if isinstance(value, list) else []


def _parse_score(raw: str | None) -> dict | None:
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _score_payload(fixture, locale: str, output_text: str) -> dict:
    score = score_quality_output(fixture, locale, output_text)
    return {**asdict(score), "deterministic_pass": score.deterministic_pass}


class BenchmarkStore:
    """Sidecar SQLite store for A–E comparisons and blinded human reviews."""

    def __init__(self, database: Path, *, ollama=Ollama):
        self.db_path = Path(database).with_suffix(".benchmarks.sqlite3")
        self.workload_lock = Path(database).with_suffix(".lock")
        self.ollama = ollama

    def _connect(self, *, readonly: bool = False) -> sqlite3.Connection:
        if readonly:
            uri = self.db_path.resolve().as_uri() + "?mode=ro"
            connection = sqlite3.connect(uri, uri=True, timeout=5)
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(self.db_path, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        if not readonly:
            connection.execute("PRAGMA journal_mode = WAL")
            self._ensure_schema(connection)
        return connection

    @staticmethod
    def _ensure_schema(connection: sqlite3.Connection) -> None:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS comparisons (
                id TEXT PRIMARY KEY,
                fixture_id TEXT NOT NULL,
                locale TEXT NOT NULL,
                local_model TEXT NOT NULL,
                cloud_provider TEXT NOT NULL,
                context INTEGER NOT NULL,
                distractor_rows INTEGER NOT NULL,
                prompt_sha256 TEXT NOT NULL,
                blind_seed TEXT NOT NULL,
                revealed INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS comparison_arms (
                comparison_id TEXT NOT NULL,
                arm TEXT NOT NULL,
                blind_label TEXT NOT NULL,
                status TEXT NOT NULL,
                output_text TEXT,
                score_json TEXT,
                elapsed_ms REAL,
                local_calls INTEGER NOT NULL DEFAULT 0,
                cloud_calls INTEGER NOT NULL DEFAULT 0,
                model_label TEXT,
                provenance TEXT NOT NULL,
                limitations_json TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (comparison_id, arm),
                FOREIGN KEY (comparison_id) REFERENCES comparisons(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS human_scores (
                comparison_id TEXT NOT NULL,
                blind_label TEXT NOT NULL,
                clarity INTEGER NOT NULL,
                completeness INTEGER NOT NULL,
                accuracy INTEGER NOT NULL,
                notes TEXT NOT NULL,
                preferred INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (comparison_id, blind_label),
                FOREIGN KEY (comparison_id) REFERENCES comparisons(id) ON DELETE CASCADE
            );
            """
        )

    @staticmethod
    def _fixtures_by_id():
        return {fixture.id: fixture for fixture in load_quality_suite()}

    def suite_summary(self) -> dict:
        fixtures = load_quality_suite()
        baselines = [
            {
                "model": model,
                "context": context,
                "peak_vram_bytes": profile["peak_vram_bytes"],
                "peak_ram_bytes": profile["peak_ram_bytes"],
                "placement": profile["placement"],
                "source": "measured_rx9070xt_baseline",
            }
            for (model, context), profile in sorted(MEASURED_PROFILES.items())
        ]
        return {
            "version": QUALITY_VERSION,
            "locales": list(LOCALES),
            "arms": [dict(entry) for entry in BENCHMARK_ARMS],
            "fixtures": [
                {
                    "id": fixture.id,
                    "rubric": list(fixture.rubric),
                    "expected_ids_count": len(fixture.expected_ids),
                    "supports_distractors": fixture.id == "long-context",
                }
                for fixture in fixtures
            ],
            "hardware_baselines": baselines,
            "hardware_disclaimer": _HARDWARE_DISCLAIMER,
            "scoring_limitation": _SCORING_LIMITATION,
        }

    def create_comparison(
        self,
        *,
        fixture_id: str,
        locale: str,
        local_model: str,
        cloud_provider: str = "codex",
        context: int = 8192,
        distractor_rows: int = 0,
    ) -> dict:
        fixtures = self._fixtures_by_id()
        if fixture_id not in fixtures:
            raise ValueError(f"Unknown quality fixture {fixture_id!r}.")
        if locale not in LOCALES:
            raise ValueError(f"Unsupported locale {locale!r}.")
        if not isinstance(local_model, str) or not local_model.strip() or len(local_model.strip()) > 192:
            raise ValueError("Select a valid local model tag.")
        if cloud_provider not in CLOUD_PROVIDERS:
            raise ValueError(f"Unsupported cloud provider {cloud_provider!r}.")
        if type(context) is not int or context not in _VALID_CONTEXTS:
            raise ValueError("Context must be 8192 or 16384.")

        fixture = fixtures[fixture_id]
        prompt = render_quality_prompt(fixture, locale, distractor_rows=distractor_rows)
        prompt_hash = quality_prompt_sha256(prompt)
        comparison_id = uuid4().hex
        blind_seed = uuid4().hex
        labels = _blind_labels(blind_seed)
        now = _utc_now()
        clean_model = local_model.strip()

        with closing(self._connect()) as db, db:
            db.execute(
                """
                INSERT INTO comparisons (
                    id, fixture_id, locale, local_model, cloud_provider, context,
                    distractor_rows, prompt_sha256, blind_seed, revealed, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    comparison_id, fixture_id, locale, clean_model, cloud_provider,
                    context, distractor_rows, prompt_hash, blind_seed, now,
                ),
            )
            for entry in BENCHMARK_ARMS:
                arm = entry["arm"]
                if entry["requires_cloud"]:
                    status = "pending_authorization"
                    provenance = "not_run"
                    limitations = [_DEFAULT_CLOUD_LIMITATION, _SCORING_LIMITATION]
                else:
                    status = "pending"
                    provenance = "not_run"
                    limitations = [_SCORING_LIMITATION]
                db.execute(
                    """
                    INSERT INTO comparison_arms (
                        comparison_id, arm, blind_label, status, output_text, score_json,
                        elapsed_ms, local_calls, cloud_calls, model_label, provenance,
                        limitations_json, updated_at
                    ) VALUES (?, ?, ?, ?, NULL, NULL, NULL, 0, 0, NULL, ?, ?, ?)
                    """,
                    (
                        comparison_id, arm, labels[arm], status, provenance,
                        json.dumps(limitations), now,
                    ),
                )

        return self.get_comparison(comparison_id)

    def list_comparisons(self, limit: int = 50) -> list[dict]:
        if not self.db_path.is_file():
            return []
        bounded = max(1, min(int(limit), 200))
        with closing(self._connect(readonly=True)) as db:
            rows = db.execute(
                """
                SELECT c.id, c.fixture_id, c.locale, c.local_model, c.cloud_provider,
                       c.context, c.revealed, c.created_at,
                       SUM(CASE WHEN a.status = 'completed' THEN 1 ELSE 0 END) AS completed_arms,
                       SUM(CASE WHEN a.status = 'pending_authorization' THEN 1 ELSE 0 END) AS pending_cloud_arms
                FROM comparisons c
                LEFT JOIN comparison_arms a ON a.comparison_id = c.id
                GROUP BY c.id
                ORDER BY c.created_at DESC, c.rowid DESC
                LIMIT ?
                """,
                (bounded,),
            ).fetchall()
        return [
            {
                "id": row["id"],
                "fixture_id": row["fixture_id"],
                "locale": row["locale"],
                "local_model": row["local_model"],
                "cloud_provider": row["cloud_provider"],
                "context": row["context"],
                "revealed": bool(row["revealed"]),
                "created_at": row["created_at"],
                "completed_arms": int(row["completed_arms"] or 0),
                "pending_cloud_arms": int(row["pending_cloud_arms"] or 0),
            }
            for row in rows
        ]

    def get_comparison(self, comparison_id: str) -> dict:
        if not self.db_path.is_file():
            raise KeyError("Comparison not found.")
        with closing(self._connect(readonly=True)) as db:
            comp = db.execute("SELECT * FROM comparisons WHERE id = ?", (comparison_id,)).fetchone()
            if comp is None:
                raise KeyError("Comparison not found.")
            arm_rows = db.execute(
                "SELECT * FROM comparison_arms WHERE comparison_id = ? ORDER BY arm ASC",
                (comparison_id,),
            ).fetchall()
            score_rows = db.execute(
                "SELECT * FROM human_scores WHERE comparison_id = ?",
                (comparison_id,),
            ).fetchall()

        fixtures = self._fixtures_by_id()
        fixture = fixtures.get(comp["fixture_id"])
        revealed = bool(comp["revealed"])
        human_by_label = {
            row["blind_label"]: {
                "clarity": row["clarity"],
                "completeness": row["completeness"],
                "accuracy": row["accuracy"],
                "notes": row["notes"],
                "preferred": bool(row["preferred"]),
                "updated_at": row["updated_at"],
            }
            for row in score_rows
        }

        arm_matrix = []
        blinded_candidates = []
        for row in arm_rows:
            meta = _ARM_META[row["arm"]]
            limitations = _parse_json_list(row["limitations_json"])
            score = _parse_score(row["score_json"])
            # Never include blind_label in arm_matrix while unrevealed.
            arm_matrix.append({
                "arm": row["arm"],
                "label": meta["label"],
                "requires_cloud": meta["requires_cloud"],
                "status": row["status"],
                "provenance": row["provenance"],
                "limitations": limitations,
            })

            candidate = {
                "blind_label": row["blind_label"],
                "status": row["status"],
                "output_text": row["output_text"],
                "deterministic_pass": score.get("deterministic_pass") if score is not None else None,
                "human_score": human_by_label.get(row["blind_label"]),
            }
            if revealed:
                candidate.update({
                    "arm": row["arm"],
                    "arm_label": meta["label"],
                    "model_label": row["model_label"],
                    "elapsed_ms": row["elapsed_ms"],
                    "local_calls": row["local_calls"],
                    "cloud_calls": row["cloud_calls"],
                    "provenance": row["provenance"],
                    "score": score,
                    "limitations": limitations,
                })
            blinded_candidates.append(candidate)

        blinded_candidates.sort(key=lambda item: item["blind_label"])
        return {
            "id": comp["id"],
            "fixture_id": comp["fixture_id"],
            "locale": comp["locale"],
            "local_model": comp["local_model"],
            "cloud_provider": comp["cloud_provider"],
            "context": comp["context"],
            "distractor_rows": comp["distractor_rows"],
            "prompt_sha256": comp["prompt_sha256"],
            "revealed": revealed,
            "created_at": comp["created_at"],
            "rubric": list(fixture.rubric) if fixture is not None else [],
            "expected_ids_count": len(fixture.expected_ids) if fixture is not None else 0,
            "arm_matrix": arm_matrix,
            "blinded_candidates": blinded_candidates,
        }

    def run_local_arm(self, comparison_id: str, *, timeout: int = 120) -> dict:
        if not self.db_path.is_file():
            raise KeyError("Comparison not found.")
        with closing(self._connect(readonly=True)) as db:
            comp = db.execute("SELECT * FROM comparisons WHERE id = ?", (comparison_id,)).fetchone()
        if comp is None:
            raise KeyError("Comparison not found.")
        fixtures = self._fixtures_by_id()
        fixture = fixtures.get(comp["fixture_id"])
        if fixture is None:
            raise ValueError(f"Unknown quality fixture {comp['fixture_id']!r}.")
        prompt = render_quality_prompt(
            fixture, comp["locale"], distractor_rows=int(comp["distractor_rows"]),
        )
        local_model = comp["local_model"]
        context = int(comp["context"])
        limitations = [_SCORING_LIMITATION]

        with local_workload(self.workload_lock):
            started = monotonic()
            try:
                client = self.ollama(local_model, timeout=timeout, context=context)
                generated = client.generate(prompt, options={"temperature": 0.0, "seed": 42})
            except ProviderError:
                elapsed_ms = round((monotonic() - started) * 1000, 3)
                with closing(self._connect()) as db, db:
                    db.execute(
                        """
                        UPDATE comparison_arms
                        SET status = 'failed', elapsed_ms = ?, updated_at = ?
                        WHERE comparison_id = ? AND arm = 'E'
                        """,
                        (elapsed_ms, _utc_now(), comparison_id),
                    )
                raise
            elapsed_ms = round((monotonic() - started) * 1000, 3)

        score = _score_payload(fixture, comp["locale"], generated.text)
        model_label = getattr(generated, "model", None) or local_model
        with closing(self._connect()) as db, db:
            db.execute(
                """
                UPDATE comparison_arms
                SET status = 'completed', output_text = ?, score_json = ?, elapsed_ms = ?,
                    local_calls = 1, cloud_calls = 0, model_label = ?, provenance = 'local_live',
                    limitations_json = ?, updated_at = ?
                WHERE comparison_id = ? AND arm = 'E'
                """,
                (
                    generated.text, json.dumps(score), elapsed_ms, model_label,
                    json.dumps(limitations), _utc_now(), comparison_id,
                ),
            )
        return self.get_comparison(comparison_id)

    def record_arm_output(
        self,
        comparison_id: str,
        *,
        arm: str,
        output_text: str,
        model_label: str | None = None,
        elapsed_ms: float | None = None,
        local_calls: int = 0,
        cloud_calls: int = 0,
    ) -> dict:
        if arm not in _ARM_META:
            raise ValueError(f"Unsupported benchmark arm {arm!r}.")
        if not isinstance(output_text, str) or not output_text.strip() or len(output_text) > 20_000:
            raise ValueError("Provide an output text between 1 and 20,000 characters.")
        if not self.db_path.is_file():
            raise KeyError("Comparison not found.")
        with closing(self._connect(readonly=True)) as db:
            comp = db.execute("SELECT * FROM comparisons WHERE id = ?", (comparison_id,)).fetchone()
        if comp is None:
            raise KeyError("Comparison not found.")
        fixture = self._fixtures_by_id().get(comp["fixture_id"])
        if fixture is None:
            raise ValueError(f"Unknown quality fixture {comp['fixture_id']!r}.")

        score = _score_payload(fixture, comp["locale"], output_text)
        clean_label = model_label.strip() if isinstance(model_label, str) and model_label.strip() else None
        limitations = [_IMPORTED_LIMITATION, _SCORING_LIMITATION]
        with closing(self._connect()) as db, db:
            db.execute(
                """
                UPDATE comparison_arms
                SET status = 'completed', output_text = ?, score_json = ?, elapsed_ms = ?,
                    local_calls = ?, cloud_calls = ?, model_label = ?, provenance = 'imported_fixture',
                    limitations_json = ?, updated_at = ?
                WHERE comparison_id = ? AND arm = ?
                """,
                (
                    output_text, json.dumps(score), elapsed_ms, local_calls, cloud_calls,
                    clean_label, json.dumps(limitations), _utc_now(), comparison_id, arm,
                ),
            )
        return self.get_comparison(comparison_id)

    def save_human_score(
        self,
        comparison_id: str,
        *,
        blind_label: str,
        clarity: int,
        completeness: int,
        accuracy: int,
        notes: str = "",
        preferred: bool = False,
    ) -> dict:
        if any(type(val) is not int or not 1 <= val <= 5 for val in (clarity, completeness, accuracy)):
            raise ValueError("Ratings must be integers from 1 to 5.")
        if not isinstance(notes, str) or len(notes) > 1000:
            raise ValueError("Notes must be at most 1,000 characters.")
        if type(preferred) is not bool:
            raise ValueError("Preferred flag must be a boolean.")
        if not self.db_path.is_file():
            raise KeyError("Comparison not found.")

        with closing(self._connect()) as db, db:
            comp = db.execute("SELECT id FROM comparisons WHERE id = ?", (comparison_id,)).fetchone()
            if comp is None:
                raise KeyError("Comparison not found.")
            match = db.execute(
                "SELECT 1 FROM comparison_arms WHERE comparison_id = ? AND blind_label = ?",
                (comparison_id, blind_label),
            ).fetchone()
            if match is None:
                raise ValueError(f"Unknown candidate label {blind_label!r}.")
            if preferred:
                db.execute(
                    "UPDATE human_scores SET preferred = 0 WHERE comparison_id = ?",
                    (comparison_id,),
                )
            db.execute(
                """
                INSERT INTO human_scores (
                    comparison_id, blind_label, clarity, completeness, accuracy,
                    notes, preferred, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(comparison_id, blind_label) DO UPDATE SET
                    clarity = excluded.clarity,
                    completeness = excluded.completeness,
                    accuracy = excluded.accuracy,
                    notes = excluded.notes,
                    preferred = excluded.preferred,
                    updated_at = excluded.updated_at
                """,
                (comparison_id, blind_label, clarity, completeness, accuracy, notes, int(preferred), _utc_now()),
            )
        return self.get_comparison(comparison_id)

    def reveal(self, comparison_id: str) -> dict:
        if not self.db_path.is_file():
            raise KeyError("Comparison not found.")
        with closing(self._connect()) as db, db:
            cursor = db.execute(
                "UPDATE comparisons SET revealed = 1 WHERE id = ?",
                (comparison_id,),
            )
            if cursor.rowcount == 0:
                raise KeyError("Comparison not found.")
        return self.get_comparison(comparison_id)
