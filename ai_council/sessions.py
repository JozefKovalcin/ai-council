from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from .evidence import EvidenceRegistry
from .final_verification import verification_report
from .findings import findings_report
from .providers import ProviderError
from .rebuttal import rebuttal_report
from .requirements import revise_entries
from .workflow import (
    CLOUD_STAGES, LATEST_WORKFLOW, LEGACY_WORKFLOW, REBUTTAL_WORKFLOW,
    completed_stages, pending_cloud_stages, stage_order,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATABASE = PROJECT_ROOT / ".council-local" / "council.sqlite3"
SCHEMA_VERSION = 5
_V1_COLUMNS = {
    "sessions": ("id", "task", "mode", "local_model", "codex_model", "status", "error", "created_at"),
    "steps": ("session_id", "stage", "data"),
}
_V2_COLUMNS = {
    **_V1_COLUMNS,
    "sessions": (*_V1_COLUMNS["sessions"], "requirements_revision"),
    "requirement_versions": ("session_id", "revision", "entries", "created_at"),
}
_V3_COLUMNS = {
    **_V2_COLUMNS,
    "file_evidence": ("id", "session_id", "revision", "requirement_id", "path", "start_line", "end_line", "sha256"),
    "verification_events": (
        "id", "session_id", "revision", "requirement_id", "status", "evidence_refs", "note", "created_at",
    ),
}
_V4_COLUMNS = {
    **_V3_COLUMNS,
    "cloud_runs": ("session_id", "codex_effort", "max_calls"),
    "cloud_attempts": ("session_id", "stage", "created_at"),
}
_V5_COLUMNS = {**_V4_COLUMNS, "sessions": (*_V4_COLUMNS["sessions"], "workflow_version")}


class SessionCancelled(Exception):
    """Stop the active session at a safe boundary."""


class CloudApprovalExpired(SessionCancelled):
    """The browser did not approve the current cloud request in time."""

    reason = "Codex approval expired."


class SessionStateWriteError(sqlite3.OperationalError):
    """The terminal status could not be committed."""


def _check_schema(connection, expected):
    tables = {row["name"] for row in connection.execute(
        "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT GLOB 'sqlite_*'"
    )}
    if tables != set(expected) or any(
        tuple(row["name"] for row in connection.execute(
            "SELECT name FROM pragma_table_info(?) ORDER BY cid", (table,),
        )) != columns
        for table, columns in expected.items()
    ):
        raise ValueError("Unrecognized database schema at the AI Council storage path.")


@contextmanager
def open_store(path: Path = DATABASE, *, project_root: Path = PROJECT_ROOT):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        if connection.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    if connection.execute(
                        "SELECT 1 FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*' LIMIT 1"
                    ).fetchone():
                        raise ValueError("Unrecognized database schema at the AI Council storage path.")
                    connection.execute("""
                        CREATE TABLE sessions (
                            id TEXT PRIMARY KEY,
                            task TEXT NOT NULL,
                            mode TEXT NOT NULL,
                            local_model TEXT NOT NULL,
                            codex_model TEXT,
                            status TEXT NOT NULL,
                            error TEXT,
                            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                        )
                    """)
                    connection.execute("""
                        CREATE TABLE steps (
                            session_id TEXT NOT NULL REFERENCES sessions(id),
                            stage TEXT NOT NULL,
                            data TEXT NOT NULL,
                            PRIMARY KEY (session_id, stage)
                        )
                    """)
                    version = 1
                if version == 1:
                    _check_schema(connection, _V1_COLUMNS)
                    connection.execute("ALTER TABLE sessions ADD COLUMN requirements_revision INTEGER")
                    connection.execute("""
                        CREATE TABLE requirement_versions (
                            session_id TEXT NOT NULL REFERENCES sessions(id),
                            revision INTEGER NOT NULL,
                            entries TEXT NOT NULL,
                            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                            PRIMARY KEY (session_id, revision)
                        )
                    """)
                    version = 2
                if version == 2:
                    _check_schema(connection, _V2_COLUMNS)
                    connection.execute("""
                        CREATE TABLE file_evidence (
                            id INTEGER PRIMARY KEY,
                            session_id TEXT NOT NULL,
                            revision INTEGER NOT NULL,
                            requirement_id TEXT NOT NULL,
                            path TEXT NOT NULL,
                            start_line INTEGER NOT NULL,
                            end_line INTEGER NOT NULL CHECK (start_line >= 1 AND end_line >= start_line),
                            sha256 TEXT NOT NULL,
                            FOREIGN KEY (session_id, revision) REFERENCES requirement_versions(session_id, revision)
                        )
                    """)
                    connection.execute("""
                        CREATE TABLE verification_events (
                            id INTEGER PRIMARY KEY,
                            session_id TEXT NOT NULL,
                            revision INTEGER NOT NULL,
                            requirement_id TEXT NOT NULL,
                            status TEXT NOT NULL,
                            evidence_refs TEXT NOT NULL,
                            note TEXT NOT NULL,
                            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                            FOREIGN KEY (session_id, revision) REFERENCES requirement_versions(session_id, revision)
                        )
                    """)
                    version = 3
                if version == 3:
                    _check_schema(connection, _V3_COLUMNS)
                    connection.execute("""
                        CREATE TABLE cloud_runs (
                            session_id TEXT NOT NULL PRIMARY KEY REFERENCES sessions(id),
                            codex_effort TEXT,
                            max_calls INTEGER NOT NULL CHECK (max_calls >= 0)
                        )
                    """)
                    connection.execute("""
                        CREATE TABLE cloud_attempts (
                            session_id TEXT NOT NULL REFERENCES cloud_runs(session_id),
                            stage TEXT NOT NULL,
                            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                            PRIMARY KEY (session_id, stage)
                        )
                    """)
                    version = 4
                if version == 4:
                    _check_schema(connection, _V4_COLUMNS)
                    connection.execute("ALTER TABLE sessions ADD COLUMN workflow_version INTEGER NOT NULL DEFAULT 1")
                    connection.execute("PRAGMA user_version=5")
                elif version != SCHEMA_VERSION:
                    raise ValueError(f"Unsupported AI Council database schema {version}.")
        _check_schema(connection, _V5_COLUMNS)
        yield SessionStore(connection, project_root)


@contextmanager
def open_history(path: Path = DATABASE):
    try:
        path.stat()
    except FileNotFoundError:
        yield None
        return
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        if connection.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            raise ValueError("The session database is not at the current schema version.")
        _check_schema(connection, _V5_COLUMNS)
        yield SessionStore(connection, PROJECT_ROOT)


class SessionStore:
    def __init__(self, connection: sqlite3.Connection, project_root: Path):
        self.connection = connection
        self.evidence = EvidenceRegistry(connection, project_root)

    @contextmanager
    def session(self, task: str, local_model: str, codex_model: str | None, *, hybrid: bool,
                prepared_id: str | None = None, revision: int | None = None, codex_effort: str | None = None,
                workflow_version: int = LEGACY_WORKFLOW):
        stage_order(hybrid, workflow_version)
        session_id = prepared_id if prepared_id is not None else uuid4().hex
        mode = "hybrid" if hybrid else "local"
        with self.connection:
            if prepared_id is None:
                self.connection.execute(
                    "INSERT INTO sessions(id, task, mode, local_model, codex_model, status, workflow_version) "
                    "VALUES (?, ?, ?, ?, ?, 'running', ?)",
                    (session_id, task, mode, local_model, codex_model, workflow_version),
                )
            else:
                updated = self.connection.execute("""
                    UPDATE sessions
                    SET mode=?, local_model=?, codex_model=?, status='running', requirements_revision=?,
                        workflow_version=?
                    WHERE id=? AND task=? AND status='draft'
                        AND ?=(SELECT max(revision) FROM requirement_versions WHERE session_id=?)
                """, (mode, local_model, codex_model, revision, workflow_version, session_id, task, revision, session_id))
                if updated.rowcount != 1:
                    raise ValueError("The session is not a draft at that revision. Review the current intake.")
            if hybrid:
                self.connection.execute(
                    "INSERT INTO cloud_runs(session_id, codex_effort, max_calls) VALUES (?,?,?)",
                    (session_id, codex_effort, len(CLOUD_STAGES)),
                )
        with self._active_session(session_id) as checkpoint:
            yield session_id, checkpoint

    @contextmanager
    def resume(self, session_id: str, *, allow_cloud=False):
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            saved = self._snapshot(session_id)
            if saved is None:
                raise ValueError("Session not found.")
            hybrid = saved["mode"] == "hybrid"
            if not hybrid and saved["mode"] != "local":
                raise ValueError("Unknown council session mode.")
            if saved["status"] not in ("failed", "cancelled", "interrupted"):
                raise ValueError("The session status must be failed, cancelled, or interrupted to resume.")
            if saved["requirements_revision"] != (saved["registry"] or {}).get("revision"):
                raise ValueError("The requirements revision changed. Start a newly reviewed run.")
            completed = completed_stages(saved["steps"], hybrid, saved["workflow_version"])
            pending = pending_cloud_stages(hybrid, completed)
            if pending and not allow_cloud:
                raise ValueError("Pending hybrid stages require fresh --allow-cloud authorization.")
            if hybrid:
                self._check_cloud_progress(saved["cloud_usage"], completed)
            saved["pending_cloud_stages"] = pending
            self.connection.execute("UPDATE sessions SET status='running', error=NULL WHERE id=?", (session_id,))
        with self._active_session(session_id) as checkpoint:
            yield saved, checkpoint

    def _cloud_usage(self, session_id):
        policy = self.connection.execute(
            "SELECT codex_effort, max_calls FROM cloud_runs WHERE session_id=?", (session_id,),
        ).fetchone()
        if policy is None:
            return None
        attempted = [row["stage"] for row in self.connection.execute(
            "SELECT stage FROM cloud_attempts WHERE session_id=? ORDER BY rowid", (session_id,),
        )]
        return {
            "codex_effort": policy["codex_effort"], "attempted_stages": attempted,
            "limit": policy["max_calls"], "remaining": policy["max_calls"] - len(attempted),
        }

    def _check_cloud_progress(self, usage, completed):
        if usage is None:
            raise ValueError("This hybrid session has no cloud usage ledger.")
        expected = [stage for stage in CLOUD_STAGES if stage in completed]
        if any(stage not in expected for stage in usage["attempted_stages"]):
            raise ValueError("A cloud attempt was recorded without a checkpoint. Start a newly authorized run.")
        if usage["attempted_stages"] != expected or len(CLOUD_STAGES) - len(expected) > usage["remaining"]:
            raise ValueError("The cloud checkpoints and usage ledger do not agree.")

    def reserve_cloud(self, session_id, stage):
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            saved = self._snapshot(session_id)
            if saved is None or saved["status"] != "running" or saved["mode"] != "hybrid":
                raise ValueError("Cloud attempts require an active hybrid session.")
            version = saved["workflow_version"]
            completed = completed_stages(saved["steps"], hybrid=True, workflow_version=version)
            self._check_cloud_progress(saved["cloud_usage"], completed)
            if stage not in CLOUD_STAGES or stage != stage_order(True, version)[len(completed)]:
                raise ValueError("The requested cloud stage is out of order.")
            self.connection.execute(
                "INSERT INTO cloud_attempts(session_id, stage) VALUES (?,?)", (session_id, stage),
            )

    @contextmanager
    def _active_session(self, session_id: str):
        try:
            yield lambda step: self._checkpoint(session_id, step)
        except BaseException as error:
            cancelled = isinstance(error, (KeyboardInterrupt, SessionCancelled))
            status = "cancelled" if cancelled else "failed"
            detail = None if cancelled else (
                str(error) if isinstance(error, ProviderError) else "Council execution failed."
            )
            if isinstance(error, CloudApprovalExpired):
                detail = error.reason
            for attempt in range(2):
                try:
                    self._set_terminal_state(session_id, status, detail)
                    break
                except sqlite3.Error as write_error:
                    code = getattr(write_error, "sqlite_errorcode", 0) & 0xFF
                    if attempt or code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                        raise SessionStateWriteError("Could not record the session outcome.") from None
            raise

    def prepare(self, task: str, local_model: str, entries: list[dict]) -> str:
        session_id = uuid4().hex
        with self.connection:
            self.connection.execute(
                "INSERT INTO sessions(id, task, mode, local_model, status) VALUES (?, ?, 'local', ?, 'draft')",
                (session_id, task, local_model),
            )
            self._insert_requirement_version(session_id, 1, entries)
        return session_id

    def revise_requirements(self, session_id: str, expected_revision: int, **changes) -> int:
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            latest = self.connection.execute(
                "SELECT revision, entries FROM requirement_versions "
                "WHERE session_id=? ORDER BY revision DESC LIMIT 1", (session_id,),
            ).fetchone()
            if latest is None:
                raise ValueError("Session has no requirements registry.")
            if latest["revision"] != expected_revision:
                raise ValueError("The requirements revision changed. Review the current intake before editing.")
            entries = revise_entries(json.loads(latest["entries"]), **changes)
            self._insert_requirement_version(session_id, expected_revision + 1, entries)
        return expected_revision + 1

    def _insert_requirement_version(self, session_id: str, revision: int, entries: list[dict]):
        self.connection.execute(
            "INSERT INTO requirement_versions(session_id, revision, entries) VALUES (?, ?, ?)",
            (session_id, revision, json.dumps(entries)),
        )

    def mark_interrupted(self):
        with self.connection:
            self.connection.execute("UPDATE sessions SET status='interrupted' WHERE status='running'")

    def _checkpoint(self, session_id: str, step: dict):
        with self.connection:
            state = self.connection.execute(
                "SELECT mode, status, workflow_version FROM sessions WHERE id=?", (session_id,),
            ).fetchone()
            if state is None or state["status"] != "running":
                raise ValueError("Checkpoints require an active session.")
            order = stage_order(state["mode"] == "hybrid", state["workflow_version"])
            if state["workflow_version"] >= REBUTTAL_WORKFLOW:
                previous = tuple(row["stage"] for row in self.connection.execute(
                    "SELECT stage FROM steps WHERE session_id=? ORDER BY rowid", (session_id,),
                ))
                if (*previous, step["stage"]) != order[:len(previous) + 1]:
                    raise ValueError("The workflow checkpoint is out of order.")
            if step.get("provider") == "codex" or (state["mode"] == "hybrid" and step["stage"] in CLOUD_STAGES):
                reserved = self.connection.execute(
                    "SELECT 1 FROM cloud_attempts WHERE session_id=? AND stage=?", (session_id, step["stage"]),
                ).fetchone()
                if reserved is None or step.get("provider") != "codex":
                    raise ValueError("A cloud checkpoint requires a matching recorded cloud attempt.")
            self.connection.execute(
                "INSERT INTO steps(session_id, stage, data) VALUES (?, ?, ?)",
                (session_id, step["stage"], json.dumps(step)),
            )
            if step["stage"] == order[-1]:
                if state["workflow_version"] == LATEST_WORKFLOW:
                    self._snapshot(session_id)
                self.connection.execute(
                    "UPDATE sessions SET status='complete' WHERE id=? AND status='running'", (session_id,)
                )

    def _set_terminal_state(self, session_id: str, status: str, error: str | None):
        with self.connection:
            self.connection.execute(
                "UPDATE sessions SET status=?, error=? WHERE id=? AND status='running'",
                (status, error, session_id),
            )

    def recent(self) -> list[dict]:
        return [dict(row) for row in self.connection.execute("SELECT * FROM sessions ORDER BY rowid DESC LIMIT 50")]

    def get(self, session_id: str) -> dict | None:
        with self.connection:
            self.connection.execute("BEGIN")
            return self._snapshot(session_id)

    def _snapshot(self, session_id: str) -> dict | None:
        row = self.connection.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        if row is None:
            return None
        steps = []
        for record in self.connection.execute(
            "SELECT stage, data FROM steps WHERE session_id=? ORDER BY rowid", (session_id,),
        ):
            step = json.loads(record["data"])
            if not isinstance(step, dict) or step.get("stage") != record["stage"]:
                raise ValueError("The stored checkpoint does not match its stage key.")
            steps.append(step)
        history = [
            {"revision": version["revision"], "created_at": version["created_at"],
             "entries": json.loads(version["entries"])}
            for version in self.connection.execute(
                "SELECT revision, entries, created_at FROM requirement_versions "
                "WHERE session_id=? ORDER BY revision", (session_id,),
            )
        ]
        final = None
        if row["status"] == "complete":
            if row["workflow_version"] == LATEST_WORKFLOW:
                completed_stages(steps, row["mode"] == "hybrid", row["workflow_version"], complete=True)
            synthesis = next((step for step in steps if step["stage"] == "synthesis"), None)
            if synthesis is None:
                raise ValueError("The completed session has no synthesis checkpoint.")
            final = synthesis["text"]
        registry = history[-1] if history else None
        revision = row["requirements_revision"]
        stale = revision is not None and revision != (registry or {}).get("revision")
        approved = () if revision is None else next(
            (version["entries"] for version in history if version["revision"] == revision), None,
        )
        report = findings_report(steps, row["task"], approved)
        if row["workflow_version"] >= REBUTTAL_WORKFLOW:
            report.update(rebuttal_report(steps, row["task"], report.get("findings"), hybrid=row["mode"] == "hybrid"))
        if row["workflow_version"] == LATEST_WORKFLOW:
            report.update(verification_report(steps, approved, report.get("findings")))
            if final is not None and "final_verification" not in report:
                raise ValueError("The completed session has no final verification checkpoint.")
        return {
            **dict(row), "steps": steps, "final": final, "registry": registry,
            "cloud_usage": self._cloud_usage(session_id),
            "requirement_history": history,
            "stale_stages": [step["stage"] for step in steps] if stale else [],
            **report,
        }
