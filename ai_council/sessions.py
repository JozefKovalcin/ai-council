from contextlib import closing, contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from .agents import AgentCatalog, default_agents, encode_catalog
from .evidence import EvidenceRegistry
from .final_verification import verification_report
from .findings import findings_report
from .providers import Ollama, ProviderError
from .project_context import ContextSelectionError, MAX_CONTEXT_BYTES
from .rebuttal import rebuttal_report
from .requirements import revise_entries
from .workflow import (
    CLOUD_STAGES, LEGACY_WORKFLOW, LOCAL_ONLY_PRESET_WORKFLOW, PROBLEM_SOLVING_WORKFLOW, REBUTTAL_WORKFLOW,
    completed_stages, has_final_verification, local_generation_stages, minimum_local_calls_remaining,
    pending_cloud_stages, proposal_prompt_bytes, stage_order, workflow_template,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATABASE = PROJECT_ROOT / ".council-local" / "council.sqlite3"
SCHEMA_VERSION = 10
_RECENT_LOCAL_ATTEMPTS = 50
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
_V6_COLUMNS = {
    **_V5_COLUMNS,
    "execution_state": ("session_id", "state_revision", "owner", "context", "timeout"),
    "workflow_events": ("session_id", "sequence", "kind", "status", "stage", "created_at"),
}
_V7_COLUMNS = {
    **_V6_COLUMNS,
    "evidence_sources": ("evidence_id", "kind", "label", "locator"),
    "evidence_claims": ("id", "session_id", "revision", "requirement_id", "text", "classification", "evidence_refs",
                        "created_at"),
}
_V8_COLUMNS = {
    **_V7_COLUMNS,
    "execution_state": (*_V6_COLUMNS["execution_state"], "settings_pinned"),
    "agent_catalog": ("revision", "agents", "created_at"),
    "session_agent_catalog": ("session_id", "catalog_revision"),
}
_V9_COLUMNS = {
    **_V8_COLUMNS,
    "project_contexts": ("id", "sha256", "scope", "payload", "byte_count", "created_at"),
    "session_contexts": ("session_id", "context_id"),
}
_V10_COLUMNS = {
    **_V9_COLUMNS,
    "execution_state": (*_V9_COLUMNS["execution_state"], "local_call_limit"),
    "local_attempts": ("id", "session_id", "stage", "ordinal", "owner", "outcome", "created_at", "finished_at"),
}
_SCHEMAS = {
    1: _V1_COLUMNS, 2: _V2_COLUMNS, 3: _V3_COLUMNS, 4: _V4_COLUMNS,
    5: _V5_COLUMNS, 6: _V6_COLUMNS, 7: _V7_COLUMNS, 8: _V8_COLUMNS, 9: _V9_COLUMNS, 10: _V10_COLUMNS,
}


class SessionCancelled(Exception):
    """Stop the active session at a safe boundary."""


class CloudApprovalExpired(SessionCancelled):
    """The browser did not approve the current cloud request in time."""

    reason = "Codex approval expired."

    def __init__(self, stage=None):
        super().__init__(self.reason)
        self.stage = stage


class CloudDispatchCancelled(SessionCancelled):
    """Cancellation before the approved Codex process was started."""

    def __init__(self, stage):
        self.stage = stage


class SessionPaused(SessionCancelled):
    """The worker stopped at a committed stage boundary."""


class SessionStateWriteError(sqlite3.OperationalError):
    """The terminal status could not be committed."""


class LocalBudgetExhausted(ValueError):
    """The execution has spent its pinned local call budget."""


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


def _check_integrity(connection):
    result = [row[0] for row in connection.execute("PRAGMA integrity_check")]
    if result != ["ok"] or connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError("The session database failed its integrity checks.")


def _backup_before_migration(path, version):
    backup = path.with_name(f"{path.stem}.before-v{version}-to-v{SCHEMA_VERSION}-{uuid4().hex}.sqlite3")
    # The migration connection already holds BEGIN IMMEDIATE. Use a separate read connection for backup.
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as source:
            with closing(sqlite3.connect(backup)) as destination:
                source.backup(destination)
                destination.row_factory = sqlite3.Row
                _check_schema(destination, _SCHEMAS[version])
                _check_integrity(destination)
    except (OSError, sqlite3.Error, ValueError):
        backup.unlink(missing_ok=True)
        raise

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
                if version not in (0, SCHEMA_VERSION):
                    if version not in _SCHEMAS:
                        raise ValueError(f"Unsupported AI Council database schema {version}.")
                    _check_schema(connection, _SCHEMAS[version])
                    _backup_before_migration(path, version)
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
                    version = 5
                if version == 5:
                    _check_schema(connection, _V5_COLUMNS)
                    connection.execute("""
                        CREATE TABLE execution_state (
                            session_id TEXT PRIMARY KEY NOT NULL REFERENCES sessions(id),
                            state_revision INTEGER NOT NULL DEFAULT 0 CHECK (state_revision >= 0),
                            owner TEXT,
                            context INTEGER,
                            timeout INTEGER
                        )
                    """)
                    connection.execute("""
                        CREATE TABLE workflow_events (
                            session_id TEXT NOT NULL REFERENCES execution_state(session_id),
                            sequence INTEGER NOT NULL CHECK (sequence > 0),
                            kind TEXT NOT NULL,
                            status TEXT NOT NULL,
                            stage TEXT,
                            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                            PRIMARY KEY (session_id, sequence)
                        )
                    """)
                    connection.execute("INSERT INTO execution_state(session_id) SELECT id FROM sessions")
                    version = 6
                if version == 6:
                    _check_schema(connection, _V6_COLUMNS)
                    connection.execute("""
                        CREATE TABLE evidence_sources (
                            evidence_id INTEGER PRIMARY KEY REFERENCES file_evidence(id),
                            kind TEXT NOT NULL CHECK (kind IN ('file','test','command','document','external')),
                            label TEXT NOT NULL,
                            locator TEXT
                        )
                    """)
                    connection.execute("""
                        CREATE TABLE evidence_claims (
                            id INTEGER PRIMARY KEY,
                            session_id TEXT NOT NULL,
                            revision INTEGER NOT NULL,
                            requirement_id TEXT NOT NULL,
                            text TEXT NOT NULL,
                            classification TEXT NOT NULL CHECK (
                                classification IN ('verified','supported_inference','assumption','unverified','contradicted')
                            ),
                            evidence_refs TEXT NOT NULL,
                            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                            FOREIGN KEY(session_id, revision) REFERENCES requirement_versions(session_id, revision)
                        )
                    """)
                    version = 7
                if version == 7:
                    _check_schema(connection, _V7_COLUMNS)
                    connection.execute("""
                        ALTER TABLE execution_state ADD COLUMN settings_pinned INTEGER NOT NULL DEFAULT 0
                        CHECK (settings_pinned IN (0,1))
                    """)
                    connection.execute("UPDATE execution_state SET settings_pinned=1 WHERE context IS NOT NULL OR timeout IS NOT NULL")
                    connection.execute("""
                        CREATE TABLE agent_catalog (
                            revision INTEGER PRIMARY KEY CHECK (revision > 0),
                            agents TEXT NOT NULL,
                            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                        )
                    """)
                    connection.execute("""
                        CREATE TABLE session_agent_catalog (
                            session_id TEXT PRIMARY KEY NOT NULL REFERENCES sessions(id),
                            catalog_revision INTEGER NOT NULL REFERENCES agent_catalog(revision)
                        )
                    """)
                    connection.execute("INSERT INTO agent_catalog(revision, agents) VALUES (1, ?)",
                                       (encode_catalog(default_agents()),))
                    version = 8
                if version == 8:
                    _check_schema(connection, _V8_COLUMNS)
                    connection.execute("""
                        CREATE TABLE project_contexts (
                            id INTEGER PRIMARY KEY,
                            sha256 TEXT NOT NULL,
                            scope TEXT NOT NULL CHECK (scope IN ('local_only', 'cloud_allowed')),
                            payload TEXT NOT NULL,
                            byte_count INTEGER NOT NULL,
                            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                            UNIQUE (sha256, scope)
                        )
                    """)
                    connection.execute("""
                        CREATE TABLE session_contexts (
                            session_id TEXT PRIMARY KEY NOT NULL REFERENCES sessions(id),
                            context_id INTEGER NOT NULL REFERENCES project_contexts(id)
                        )
                    """)
                    version = 9
                if version == 9:
                    _check_schema(connection, _V9_COLUMNS)
                    connection.execute("""
                        ALTER TABLE execution_state ADD COLUMN local_call_limit INTEGER CHECK (local_call_limit > 0)
                    """)
                    connection.execute("""
                        CREATE TABLE local_attempts (
                            id INTEGER PRIMARY KEY,
                            session_id TEXT NOT NULL REFERENCES execution_state(session_id),
                            stage TEXT NOT NULL,
                            ordinal INTEGER NOT NULL CHECK (ordinal > 0),
                            owner TEXT NOT NULL,
                            outcome TEXT NOT NULL CHECK (
                                outcome IN ('reserved', 'not_dispatched', 'succeeded', 'failed', 'ambiguous')
                            ),
                            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                            finished_at TEXT,
                            UNIQUE (session_id, stage, ordinal)
                        )
                    """)
                    connection.execute("""
                        CREATE UNIQUE INDEX local_attempts_pending ON local_attempts(session_id) WHERE outcome='reserved'
                    """)
                    _check_schema(connection, _V10_COLUMNS)
                    _check_integrity(connection)
                    connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                elif version != SCHEMA_VERSION:
                    raise ValueError(f"Unsupported AI Council database schema {version}.")
        _check_schema(connection, _SCHEMAS[SCHEMA_VERSION])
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
        with connection:
            connection.execute("BEGIN")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if not 5 <= version <= SCHEMA_VERSION:
                raise ValueError("The session database schema is unsupported by the viewer.")
            _check_schema(connection, _SCHEMAS[version])
        yield SessionStore(connection, PROJECT_ROOT, schema_version=version)


@dataclass(frozen=True)
class SessionCheckpoint:
    store: "SessionStore"
    session_id: str
    owner: str
    local_budget_pinned: bool = False

    def __call__(self, step, *, settle_pause=True):
        self.store._checkpoint(self.session_id, step, self.owner, settle_pause=settle_pause)

    def reserve_cloud(self, stage):
        self.store.reserve_cloud(self.session_id, stage, owner=self.owner)

    def reserve_local(self, stage):
        return self.store.reserve_local(self.session_id, stage, owner=self.owner)

    def check_local_budget(self):
        self.store.require_local_budget(self.store.get(self.session_id))

    def pause_at_boundary(self, *, release_cloud=None):
        self.store.pause_at_boundary(self.session_id, owner=self.owner, release_cloud=release_cloud)


class SessionStore:
    def __init__(self, connection: sqlite3.Connection, project_root: Path, *, schema_version=SCHEMA_VERSION):
        self.connection = connection
        self.evidence = EvidenceRegistry(connection, project_root, typed_evidence=schema_version >= 7)
        self.agents = AgentCatalog(connection, persisted=schema_version >= 8)
        self.schema_version = schema_version
        self._owners = {}

    @contextmanager
    def session(self, task: str, local_model: str, codex_model: str | None, *, hybrid: bool,
                prepared_id: str | None = None, revision: int | None = None, codex_effort: str | None = None,
                workflow_version: int = LEGACY_WORKFLOW, context: int | None = None, timeout: int | None = None,
                context_snapshot_id: int | None = None, pin_local_budget=False):
        local_stages = local_generation_stages(hybrid, workflow_version)
        # Budget every potential local stage plus one slot. Explicit resume can use any remaining slots.
        local_call_limit = len(local_stages) + 1 if pin_local_budget else None
        if workflow_version == LOCAL_ONLY_PRESET_WORKFLOW:
            from .preset_run import preset_plan

            if not pin_local_budget or codex_model is not None or codex_effort is not None:
                raise ValueError("The Local Only preset requires a pinned local budget and no Codex settings.")
            local_call_limit = preset_plan().limits.local_calls
        session_id = prepared_id if prepared_id is not None else uuid4().hex
        mode = "hybrid" if hybrid else "local"
        owner = uuid4().hex
        with self.connection:
            requirements = None
            if prepared_id is None:
                self.connection.execute(
                    "INSERT INTO sessions(id, task, mode, local_model, codex_model, status, workflow_version) "
                    "VALUES (?, ?, ?, ?, ?, 'running', ?)",
                    (session_id, task, mode, local_model, codex_model, workflow_version),
                )
            else:
                reviewed = self.connection.execute("""
                    SELECT entries FROM requirement_versions WHERE session_id=? AND revision=?
                """, (prepared_id, revision)).fetchone()
                requirements = json.loads(reviewed["entries"]) if reviewed is not None else None
                if requirements is not None and any(
                    conflict["status"] == "open" for entry in requirements
                    for conflict in entry["conflicts"]
                ):
                    raise ValueError("Resolve the open requirement conflicts before starting this revision.")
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
            self.connection.execute("""
                INSERT INTO execution_state(session_id, owner, context, timeout, settings_pinned, local_call_limit)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET owner=excluded.owner, context=excluded.context,
                    timeout=excluded.timeout, settings_pinned=excluded.settings_pinned,
                    local_call_limit=excluded.local_call_limit
            """, (session_id, owner, context, timeout, int(context is not None or timeout is not None), local_call_limit))
            self.connection.execute("""
                INSERT INTO session_agent_catalog(session_id, catalog_revision) SELECT ?, max(revision) FROM agent_catalog
            """, (session_id,))
            if context_snapshot_id is not None:
                self._validate_context_scope(context_snapshot_id, hybrid)
                self.connection.execute("INSERT INTO session_contexts VALUES (?, ?)", (session_id, context_snapshot_id))
                snapshot = self.context_for_session(session_id)
                if context is not None and proposal_prompt_bytes(
                    task, requirements, snapshot["items"], workflow_version,
                ) > Ollama(context=context).max_prompt_bytes:
                    raise ContextSelectionError(
                        "The task, requirements, and project snapshot exceed the chosen Ollama context. "
                        "Choose a larger context or a smaller snapshot."
                    )
            self._event(session_id, "session_started")
        with self._active_session(session_id, owner, local_budget_pinned=pin_local_budget) as checkpoint:
            yield session_id, checkpoint

    def _validate_context_scope(self, snapshot_id, hybrid):
        if type(snapshot_id) is not int or not 1 <= snapshot_id <= 2**63 - 1:
            raise ContextSelectionError("Select a saved project context snapshot.")
        row = self.connection.execute("SELECT scope FROM project_contexts WHERE id=?", (snapshot_id,)).fetchone()
        if row is None:
            raise ContextSelectionError("Project context snapshot not found.")
        if hybrid and row["scope"] != "cloud_allowed":
            raise ContextSelectionError("A hybrid run requires a context snapshot approved for its Codex previews.")

    def list_context(self):
        if self.schema_version < 9:
            return []
        return [dict(row) for row in self.connection.execute("""
            SELECT id, sha256, scope, byte_count AS bytes, created_at FROM project_contexts ORDER BY id DESC LIMIT 50
        """)]

    def save_context(self, preview, *, expected_sha256, scope):
        if scope not in ("local_only", "cloud_allowed"):
            raise ValueError("Choose local-only or cloud-eligible context.")
        payload = json.dumps(preview["items"], ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        blob = payload.encode("utf-8")
        digest = sha256(blob).hexdigest()
        if digest != expected_sha256 or digest != preview["sha256"]:
            raise ValueError("The context changed. Review the current preview before saving.")
        if not 1 <= len(blob) <= MAX_CONTEXT_BYTES:
            raise ValueError("The context snapshot exceeds its storage limit.")
        with self.connection:
            self.connection.execute("""
                INSERT INTO project_contexts(sha256, scope, payload, byte_count) VALUES (?, ?, ?, ?)
                ON CONFLICT(sha256, scope) DO NOTHING
            """, (digest, scope, payload, len(blob)))
            row = self.connection.execute("""
                SELECT id, sha256, scope, byte_count AS bytes, created_at FROM project_contexts WHERE sha256=? AND scope=?
            """, (digest, scope)).fetchone()
        return dict(row)

    def context_for_session(self, session_id):
        if self.schema_version < 9:
            return None
        row = self.connection.execute("""
            SELECT c.id, c.sha256, c.scope, c.payload FROM session_contexts AS s
            JOIN project_contexts AS c ON c.id=s.context_id WHERE s.session_id=?
        """, (session_id,)).fetchone()
        if row is None:
            return None
        blob = row["payload"].encode("utf-8")
        if len(blob) > MAX_CONTEXT_BYTES or sha256(blob).hexdigest() != row["sha256"]:
            raise ValueError("The stored project context failed its fingerprint check.")
        return {"id": row["id"], "scope": row["scope"], "sha256": row["sha256"], "items": json.loads(blob)}

    @contextmanager
    def resume(self, session_id: str, *, allow_cloud=False, expected_state_revision=None,
               expected_execution_revision=None, context=None, timeout=None, record_defaults=False):
        owner = uuid4().hex
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            saved = self._snapshot(session_id)
            if saved is None:
                raise ValueError("Session not found.")
            hybrid = saved["mode"] == "hybrid"
            if not hybrid and saved["mode"] != "local":
                raise ValueError("Unknown council session mode.")
            state = saved["execution"]
            if (expected_state_revision is not None and state["state_revision"] != expected_state_revision) or (
                expected_execution_revision is not None and state["execution_revision"] != expected_execution_revision
            ):
                raise ValueError("The session state changed. Reload the current execution before resuming.")
            if saved["status"] not in ("paused", "failed", "cancelled", "interrupted"):
                raise ValueError("The session status must be paused, failed, cancelled, or interrupted to resume.")
            if state["settings_pinned"] and any(state[key] is not None and value is not None and state[key] != value
                   for key, value in (("context", context), ("timeout", timeout))):
                raise ValueError("The context and timeout are pinned for this execution. Start a newly reviewed run.")
            if saved["requirements_revision"] != (saved["registry"] or {}).get("revision"):
                raise ValueError("The requirements revision changed. Start a newly reviewed run.")
            completed = completed_stages(saved["steps"], hybrid, saved["workflow_version"])
            pending = pending_cloud_stages(hybrid, completed)
            if pending and not allow_cloud:
                raise ValueError("Pending hybrid stages require fresh --allow-cloud authorization.")
            if hybrid:
                self._check_cloud_progress(saved["cloud_usage"], completed)
            local_usage = saved["local_usage"]
            if local_usage["reserved"]:
                raise ValueError("An outstanding local reservation must be reconciled before resuming.")
            self.require_local_budget(saved)
            saved["pending_cloud_stages"] = pending
            self.connection.execute("UPDATE sessions SET status='running', error=NULL WHERE id=?", (session_id,))
            self.connection.execute("""
                UPDATE execution_state SET owner=?, context=coalesce(?, context, ?), timeout=coalesce(?, timeout, ?)
                WHERE session_id=?
            """, (owner, context, 8192 if record_defaults else None, timeout, 120 if record_defaults else None, session_id))
            saved["execution"] = self._execution(session_id)
            self._event(session_id, "session_resumed")
        with self._active_session(session_id, owner, local_budget_pinned=local_usage["limit"] is not None) as checkpoint:
            yield saved, checkpoint

    def _execution(self, session_id):
        if self.schema_version == 5:
            return {"execution_revision": 1, "state_revision": 0, "context": None, "timeout": None, "settings_pinned": False}
        pinned = "settings_pinned" if self.schema_version >= 8 else "(context IS NOT NULL OR timeout IS NOT NULL) AS settings_pinned"
        state = self.connection.execute(
            f"SELECT state_revision, context, timeout, {pinned} FROM execution_state WHERE session_id=?", (session_id,),
        ).fetchone()
        if state is None:
            raise ValueError("The session has no execution state.")
        return {"execution_revision": 1, **dict(state)}

    def workflow_events(self, session_id, after=0, limit=100):
        if self.schema_version == 5:
            return []
        if after < 0 or not 1 <= limit <= 100:
            raise ValueError("Select a valid event cursor and page size.")
        return [
            {**dict(row), "version": 1, "execution_revision": 1, "state_revision": row["sequence"]}
            for row in self.connection.execute("""
                SELECT * FROM workflow_events WHERE session_id=? AND sequence>? ORDER BY sequence LIMIT ?
            """, (session_id, after, limit))
        ]

    def _event(self, session_id, kind, stage=None):
        self.connection.execute("""
            UPDATE execution_state SET state_revision=state_revision + 1 WHERE session_id=?
        """, (session_id,))
        self.connection.execute("""
            INSERT INTO workflow_events(session_id, sequence, kind, status, stage)
            SELECT s.id, e.state_revision, ?, s.status, ?
            FROM sessions AS s JOIN execution_state AS e ON e.session_id=s.id WHERE s.id=?
        """, (kind, stage, session_id))

    def _owns(self, session_id, owner=None):
        if owner is None:
            owner = self._owners.get(session_id)
        return owner is not None and self.connection.execute(
            "SELECT 1 FROM execution_state WHERE session_id=? AND owner=?", (session_id, owner),
        ).fetchone() is not None

    def request_pause(self, session_id):
        with self.connection:
            updated = self.connection.execute("""
                UPDATE sessions SET status='pausing' WHERE id=? AND status='running'
                    AND EXISTS (SELECT 1 FROM execution_state WHERE session_id=? AND owner IS NOT NULL)
            """, (session_id, session_id))
            if updated.rowcount:
                self._event(session_id, "pause_requested")
            return bool(updated.rowcount)

    def pause_at_boundary(self, session_id, *, owner=None, release_cloud=None):
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            if not self._owns(session_id, owner):
                raise ValueError("The worker no longer owns this execution.")
            paused = self._settle_pause(session_id, release_cloud=release_cloud)
        if paused:
            raise SessionPaused()

    def _settle_pause(self, session_id, *, release_cloud=None):
        updated = self.connection.execute("""
            UPDATE sessions SET status='paused' WHERE id=? AND status='pausing'
            AND NOT EXISTS (SELECT 1 FROM local_attempts WHERE session_id=? AND outcome='reserved')
        """, (session_id, session_id))
        if updated.rowcount:
            if release_cloud is not None:
                self._release_cloud_reservation(session_id, release_cloud)
            self.connection.execute("UPDATE execution_state SET owner=NULL WHERE session_id=?", (session_id,))
            self._event(session_id, "session_paused")
        return bool(updated.rowcount)

    def cancel_paused(self, session_id):
        with self.connection:
            updated = self.connection.execute("UPDATE sessions SET status='cancelled' WHERE id=? AND status='paused'", (session_id,))
            if updated.rowcount:
                self._event(session_id, "session_cancelled")
            return bool(updated.rowcount)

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

    def _local_usage(self, session_id):
        if self.schema_version < 10:
            return {"limit": None, "charged": None, "remaining": None, "reserved": 0, "recorded": 0, "attempts": []}
        limit = self.connection.execute(
            "SELECT local_call_limit FROM execution_state WHERE session_id=?", (session_id,),
        ).fetchone()[0]
        counts = self.connection.execute("""
            SELECT count(*) AS recorded, count(nullif(outcome, 'not_dispatched')) AS charged,
                count(CASE WHEN outcome='reserved' THEN 1 END) AS reserved
            FROM local_attempts WHERE session_id=?
        """, (session_id,)).fetchone()
        attempts = self.connection.execute("""
            SELECT id, stage, ordinal, outcome, created_at, finished_at FROM local_attempts
            WHERE session_id=? ORDER BY id DESC LIMIT ?
        """, (session_id, _RECENT_LOCAL_ATTEMPTS)).fetchall()
        return {
            "limit": limit, "charged": counts["charged"] if limit is not None else None,
            "remaining": limit - counts["charged"] if limit is not None else None,
            "reserved": counts["reserved"], "recorded": counts["recorded"],
            "attempts": [dict(attempt) for attempt in reversed(attempts)],
        }

    def reserve_local(self, session_id, stage, *, owner):
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            saved = self._snapshot(session_id)
            if saved is None or saved["status"] != "running" or not self._owns(session_id, owner):
                raise ValueError("Local attempts require an active session.")
            hybrid = saved["mode"] == "hybrid"
            version = saved["workflow_version"]
            completed = completed_stages(saved["steps"], hybrid, version)
            if stage != stage_order(hybrid, version)[len(completed)] or stage not in local_generation_stages(hybrid, version):
                raise ValueError("The requested local stage is out of order or uses another provider.")
            local_usage = saved["local_usage"]
            if local_usage["reserved"]:
                raise ValueError("This execution already holds a local reservation.")
            remaining = local_usage["remaining"]
            if remaining is not None and remaining <= 0:
                raise LocalBudgetExhausted("The local call budget for this execution is exhausted.")
            self.require_local_budget(saved)
            if version == LOCAL_ONLY_PRESET_WORKFLOW and remaining is not None:
                mandatory = local_generation_stages(hybrid, version, include_optional=False)
                if stage not in mandatory and remaining <= sum(key not in completed for key in mandatory):
                    raise LocalBudgetExhausted("The remaining local calls are reserved for required preset stages.")
            attempt_id = self.connection.execute("""
                INSERT INTO local_attempts(session_id, stage, ordinal, owner, outcome)
                SELECT ?, ?, coalesce(max(ordinal), 0) + 1, ?, 'reserved'
                FROM local_attempts WHERE session_id=? AND stage=?
                RETURNING id
            """, (session_id, stage, owner, session_id, stage)).fetchone()["id"]
            self._event(session_id, "local_reserved", stage)
            return attempt_id

    @staticmethod
    def require_local_budget(saved):
        remaining = saved["local_usage"]["remaining"]
        if remaining is not None and remaining < minimum_local_calls_remaining(
            saved["steps"], saved["mode"] == "hybrid", saved["workflow_version"],
        ):
            raise LocalBudgetExhausted("The remaining local call budget cannot finish this execution.")

    def _check_cloud_progress(self, usage, completed):
        if usage is None:
            raise ValueError("This hybrid session has no cloud usage ledger.")
        expected = [stage for stage in CLOUD_STAGES if stage in completed]
        if any(stage not in expected for stage in usage["attempted_stages"]):
            raise ValueError("A cloud attempt was recorded without a checkpoint. Start a newly authorized run.")
        if usage["attempted_stages"] != expected or len(CLOUD_STAGES) - len(expected) > usage["remaining"]:
            raise ValueError("The cloud checkpoints and usage ledger do not agree.")

    def reserve_cloud(self, session_id, stage, *, owner=None):
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            saved = self._snapshot(session_id)
            if saved is None or saved["status"] != "running" or saved["mode"] != "hybrid" or not self._owns(session_id, owner):
                raise ValueError("Cloud attempts require an active hybrid session.")
            version = saved["workflow_version"]
            completed = completed_stages(saved["steps"], hybrid=True, workflow_version=version)
            self._check_cloud_progress(saved["cloud_usage"], completed)
            if stage not in CLOUD_STAGES or stage != stage_order(True, version)[len(completed)]:
                raise ValueError("The requested cloud stage is out of order.")
            self.require_local_budget(saved)
            self.connection.execute(
                "INSERT INTO cloud_attempts(session_id, stage) VALUES (?,?)", (session_id, stage),
            )
            self._event(session_id, "cloud_reserved", stage)

    @contextmanager
    def _active_session(self, session_id: str, owner: str, *, local_budget_pinned: bool):
        self._owners[session_id] = owner
        try:
            yield SessionCheckpoint(self, session_id, owner, local_budget_pinned)
        except SessionPaused:
            raise
        except BaseException as error:
            cancelled = isinstance(error, (KeyboardInterrupt, SessionCancelled))
            status = "cancelled" if cancelled else "failed"
            detail = None if cancelled else (
                str(error) if isinstance(error, (LocalBudgetExhausted, ProviderError)) else "Council execution failed."
            )
            release_cloud = None
            if isinstance(error, CloudApprovalExpired):
                detail = error.reason
                release_cloud = error.stage
            elif isinstance(error, CloudDispatchCancelled):
                release_cloud = error.stage
            elif isinstance(error, ProviderError) and error.outcome == "not_dispatched":
                release_cloud = error.stage
            terminal_kwargs = {"owner": owner}
            if release_cloud in CLOUD_STAGES:
                terminal_kwargs["release_cloud"] = release_cloud
            if isinstance(error, ProviderError) and error.outcome in ("not_dispatched", "failed"):
                terminal_kwargs["local_failure"] = (error.stage, error.outcome)
            for attempt in range(2):
                try:
                    self._set_terminal_state(session_id, status, detail, **terminal_kwargs)
                    break
                except sqlite3.Error as write_error:
                    code = getattr(write_error, "sqlite_errorcode", 0) & 0xFF
                    if attempt or code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                        raise SessionStateWriteError("Could not record the session outcome.") from None
            raise
        finally:
            if self._owners.get(session_id) == owner:
                del self._owners[session_id]

    def prepare(self, task: str, local_model: str, entries: list[dict]) -> str:
        session_id = uuid4().hex
        with self.connection:
            self.connection.execute(
                "INSERT INTO sessions(id, task, mode, local_model, status) VALUES (?, ?, 'local', ?, 'draft')",
                (session_id, task, local_model),
            )
            self._insert_requirement_version(session_id, 1, entries)
            self.connection.execute("INSERT INTO execution_state(session_id) VALUES (?)", (session_id,))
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
            self.connection.execute("BEGIN IMMEDIATE")
            abandoned = self.connection.execute("""
                UPDATE sessions SET status='interrupted' WHERE status IN ('running', 'pausing') RETURNING id
            """).fetchall()
            for row in abandoned:
                session_id = row["id"]
                self._settle_open_local_attempt(session_id)
                self.connection.execute("UPDATE execution_state SET owner=NULL WHERE session_id=?", (session_id,))
                self._event(session_id, "session_interrupted")

    def _checkpoint(self, session_id: str, step: dict, owner: str, *, settle_pause=True):
        paused = False
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            state = self.connection.execute(
                """SELECT s.mode, s.status, s.workflow_version, e.local_call_limit
                FROM sessions AS s JOIN execution_state AS e ON s.id=e.session_id WHERE s.id=?""", (session_id,),
            ).fetchone()
            if state is None or state["status"] not in ("running", "pausing") or not self._owns(session_id, owner):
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
            if state["workflow_version"] == LOCAL_ONLY_PRESET_WORKFLOW and step.get("skip_reason") == "local_budget":
                remaining = self._local_usage(session_id)["remaining"]
                required = local_generation_stages(False, LOCAL_ONLY_PRESET_WORKFLOW, include_optional=False)
                if remaining is None or remaining > sum(stage not in previous for stage in required):
                    raise ValueError("An optional stage can only be skipped for budget when the required calls remain.")
            self._complete_local_attempt(session_id, step, owner, limit=state["local_call_limit"])
            self.connection.execute(
                "INSERT INTO steps(session_id, stage, data) VALUES (?, ?, ?)",
                (session_id, step["stage"], json.dumps(step)),
            )
            if state["workflow_version"] == LOCAL_ONLY_PRESET_WORKFLOW:
                self._snapshot(session_id)
            if step["stage"] == order[-1]:
                if has_final_verification(state["workflow_version"]) and state["workflow_version"] != LOCAL_ONLY_PRESET_WORKFLOW:
                    self._snapshot(session_id)
                self.connection.execute(
                    "UPDATE sessions SET status='complete' WHERE id=?", (session_id,),
                )
                self.connection.execute("UPDATE execution_state SET owner=NULL WHERE session_id=?", (session_id,))
            self._event(session_id, "stage_completed", step["stage"])
            if settle_pause and step["stage"] != order[-1]:
                paused = self._settle_pause(session_id)
        if paused:
            raise SessionPaused()

    def _complete_local_attempt(self, session_id, step, owner, *, limit):
        reservation = self.connection.execute("""
            SELECT id, stage, owner FROM local_attempts WHERE session_id=? AND outcome='reserved'
        """, (session_id,)).fetchone()
        attempt_id = step.get("local_attempt_id")
        if reservation is None:
            if attempt_id is not None or (limit is not None and step.get("provider") == "ollama"):
                raise ValueError("A local checkpoint requires a matching recorded local attempt.")
            return
        if (type(attempt_id) is not int or attempt_id != reservation["id"] or step["stage"] != reservation["stage"]
            or owner != reservation["owner"] or step.get("provider") != "ollama"):
            raise ValueError("A local checkpoint requires a matching recorded local attempt.")
        self.connection.execute("""
            UPDATE local_attempts SET outcome='succeeded', finished_at=CURRENT_TIMESTAMP WHERE id=?
        """, (attempt_id,))

    def _settle_open_local_attempt(self, session_id, *, owner=None, failure=None):
        stage, outcome = failure if failure is not None else (None, None)
        settled = self.connection.execute("""
            UPDATE local_attempts
            SET outcome=coalesce(CASE WHEN stage=? THEN ? END, 'ambiguous'), finished_at=CURRENT_TIMESTAMP
            WHERE session_id=? AND outcome='reserved' AND (? IS NULL OR owner=?)
            RETURNING stage, outcome
        """, (stage, outcome, session_id, owner, owner)).fetchone()
        if settled is not None:
            self._event(session_id, f"local_{settled['outcome']}", settled["stage"])

    def _set_terminal_state(self, session_id: str, status: str, error: str | None, *, owner: str,
                            release_cloud=None, local_failure=None):
        with self.connection:
            updated = self.connection.execute(
                """UPDATE sessions SET status=?, error=? WHERE id=? AND status IN ('running','pausing')
                AND EXISTS (SELECT 1 FROM execution_state WHERE session_id=? AND owner=?)""",
                (status, error, session_id, session_id, owner),
            )
            if updated.rowcount:
                if release_cloud is not None:
                    self._release_cloud_reservation(session_id, release_cloud)
                self._settle_open_local_attempt(session_id, owner=owner, failure=local_failure)
                self.connection.execute("UPDATE execution_state SET owner=NULL WHERE session_id=?", (session_id,))
                self._event(session_id, f"session_{status}")

    def _release_cloud_reservation(self, session_id, stage):
        released = self.connection.execute(
            """DELETE FROM cloud_attempts WHERE session_id=? AND stage=?
            AND NOT EXISTS (SELECT 1 FROM steps WHERE session_id=? AND stage=?)""",
            (session_id, stage, session_id, stage),
        )
        if released.rowcount:
            self._event(session_id, "cloud_not_dispatched", stage)

    def recent(self) -> list[dict]:
        return [dict(row) for row in self.connection.execute("SELECT * FROM sessions ORDER BY rowid DESC LIMIT 50")]

    def get(self, session_id: str, *, include_evidence=False) -> dict | None:
        evidence_snapshot = None
        with self.connection:
            self.connection.execute("BEGIN")
            session = self._snapshot(session_id)
            if include_evidence and session is not None and session["status"] == "complete":
                revision = session["requirements_revision"]
                if revision is not None:
                    evidence_snapshot = self.evidence.snapshot(session_id, revision)
        if include_evidence and session is not None and session["status"] == "complete":
            session["evidence_report"] = (
                self.evidence.report_from_snapshot(session_id, evidence_snapshot) if evidence_snapshot else None
            )
        return session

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
            if has_final_verification(row["workflow_version"]):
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
        final_checkpoint_saved = final is not None
        if row["workflow_version"] == LOCAL_ONLY_PRESET_WORKFLOW:
            from .preset_run import preset_report

            # The last checkpoint is audited inside its transaction before marking the session complete.
            final_checkpoint_saved = bool(steps) and steps[-1]["stage"] == "final_verification"
            completed_stages(
                steps, row["mode"] == "hybrid", row["workflow_version"], complete=final_checkpoint_saved,
            )
            if approved is None:
                raise ValueError("The approved revision for the stored preset is missing.")
            report = preset_report(steps, row["task"], approved)
        else:
            problem_solving = row["workflow_version"] == PROBLEM_SOLVING_WORKFLOW
            report = findings_report(steps, row["task"], approved, quarantine=problem_solving)
            if row["workflow_version"] >= REBUTTAL_WORKFLOW:
                report.update(rebuttal_report(steps, row["task"], report.get("findings"), hybrid=row["mode"] == "hybrid"))
            if has_final_verification(row["workflow_version"]):
                report.update(verification_report(steps, approved, report.get("findings"),
                                                  downgrade_invalid_citations=problem_solving))
        if has_final_verification(row["workflow_version"]) and final_checkpoint_saved and "final_verification" not in report:
            raise ValueError("The completed session has no final verification checkpoint.")
        pinned_catalog = self.connection.execute("""
            SELECT catalog_revision FROM session_agent_catalog WHERE session_id=?
        """, (session_id,)).fetchone() if self.schema_version >= 8 else None
        return {
            **dict(row), "steps": steps, "final": final, "registry": registry,
            "template": workflow_template(row["workflow_version"]),
            **({"preset": "local_only"} if row["workflow_version"] == LOCAL_ONLY_PRESET_WORKFLOW else {}),
            "execution": self._execution(session_id),
            "agent_catalog_revision": pinned_catalog["catalog_revision"] if pinned_catalog else None,
            "cloud_usage": self._cloud_usage(session_id),
            "local_usage": self._local_usage(session_id),
            "requirement_history": history,
            "stale_stages": [step["stage"] for step in steps] if stale else [],
            **report,
        }
