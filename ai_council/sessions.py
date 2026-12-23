from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from .agents import AgentCatalog, default_agents, encode_catalog
from .evidence import EvidenceRegistry
from .final_verification import verification_report
from .findings import findings_report
from .providers import (
    CLOUD_PROVIDERS, Ollama, ProviderError, cloud_provider_label, is_cloud_provider,
)
from .project_context import ContextSelectionError, MAX_CONTEXT_BYTES
from .rebuttal import rebuttal_report
from .requirements import revise_entries
from .workflow import (
    CONFIGURABLE_COUNCIL_WORKFLOW, LEGACY_WORKFLOW, LOCAL_ONLY_PRESET_WORKFLOW, PROBLEM_SOLVING_WORKFLOW,
    QUICK_PRESET_WORKFLOW, REBUTTAL_WORKFLOW, cloud_stage_order, completed_stages, council_uses_cloud,
    has_final_verification, local_generation_stages, minimum_local_calls_remaining, normalize_council_config,
    pending_cloud_stages, proposal_prompt_bytes, stage_order, stage_provider_map, workflow_preset, workflow_template,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATABASE = PROJECT_ROOT / ".council-local" / "council.sqlite3"
SCHEMA_VERSION = 14
_RECENT_LOCAL_ATTEMPTS = 50
_RERUN_DRAFT_LIMIT = 10
_FINGERPRINT = re.compile(r"[0-9a-f]{64}")
_DEFAULT_PRESET_CONTEXT = 8192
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
_V11_COLUMNS = {
    **_V10_COLUMNS,
    "rerun_drafts": (
        "session_id", "id", "stage", "state_revision", "execution_revision", "requirements_revision",
        "plan_data", "created_at",
    ),
}
_V12_COLUMNS = {
    **_V11_COLUMNS,
    "execution_state": (*_V11_COLUMNS["execution_state"], "execution_revision", "rerun_draft_id", "rerun_started_at"),
    "workflow_events": (*_V11_COLUMNS["workflow_events"], "execution_revision"),
    "local_attempts": (*_V11_COLUMNS["local_attempts"], "execution_revision"),
    "archived_executions": ("session_id", "execution_revision", "data"),
    "archived_steps": ("session_id", "execution_revision", "stage", "position", "data"),
}
_V14_COLUMNS = {
    **_V12_COLUMNS,
    "session_council_configs": ("session_id", "config"),
}
_SCHEMAS = {
    1: _V1_COLUMNS, 2: _V2_COLUMNS, 3: _V3_COLUMNS, 4: _V4_COLUMNS,
    5: _V5_COLUMNS, 6: _V6_COLUMNS, 7: _V7_COLUMNS, 8: _V8_COLUMNS, 9: _V9_COLUMNS, 10: _V10_COLUMNS,
    11: _V11_COLUMNS, 12: _V12_COLUMNS, 13: _V12_COLUMNS, 14: _V14_COLUMNS,
}


class SessionCancelled(Exception):
    """Stop the active session at a safe boundary."""


class CloudApprovalExpired(SessionCancelled):
    """The browser did not approve the current cloud request in time."""

    reason = "Codex approval expired."
    _ALL_REASONS = frozenset(f"{cloud_provider_label(provider)} approval expired." for provider in CLOUD_PROVIDERS)

    def __init__(self, stage=None, *, provider="codex"):
        self.provider = provider
        self.reason = f"{cloud_provider_label(provider)} approval expired."
        super().__init__(self.reason)
        self.stage = stage

    @classmethod
    def is_expiry_error(cls, message: str | None) -> bool:
        return message in cls._ALL_REASONS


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


def validate_rerun_draft_source(session, *, expected_state_revision: int, expected_execution_revision: int):
    if (
        session is None or session["workflow_version"] != LOCAL_ONLY_PRESET_WORKFLOW
        or session["mode"] != "local" or session["status"] != "complete"
        or session["cloud_usage"] is not None
    ):
        raise ValueError("Only completed Local Only sessions can save rerun drafts.")
    execution = session["execution"]
    if execution["state_revision"] != expected_state_revision or execution["execution_revision"] != expected_execution_revision:
        raise ValueError("The session state changed. Reload the session before saving a rerun draft.")
    if session["requirements_revision"] != (session["registry"] or {}).get("revision"):
        raise ValueError("The approved requirements changed. Save a draft from a run with current requirements.")
    if session["local_usage"]["reserved"]:
        raise ValueError("The source execution still has an active reservation.")


def _required_preset_local_stages(replacement=None, *, version=LOCAL_ONLY_PRESET_WORKFLOW, council_config=None):
    if workflow_preset(version) == "custom":
        from .preset_run import preset_steps

        custom_recipe = council_config.get("custom") if isinstance(council_config, dict) else None
        hybrid = any(is_cloud_provider(stage.provider) for stage in preset_steps(preset="custom", custom=custom_recipe))
    else:
        hybrid = version != LOCAL_ONLY_PRESET_WORKFLOW
    required = set(local_generation_stages(hybrid, version, include_optional=False, council_config=council_config))
    if replacement is not None:
        required.add(replacement["stage"])
    return required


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
                    version = 10
                if version == 10:
                    _check_schema(connection, _V10_COLUMNS)
                    connection.execute(f"""
                        CREATE TABLE rerun_drafts (
                            session_id TEXT NOT NULL REFERENCES sessions(id),
                            id INTEGER NOT NULL CHECK (id BETWEEN 2 AND {_RERUN_DRAFT_LIMIT + 1}),
                            stage TEXT NOT NULL,
                            state_revision INTEGER NOT NULL CHECK (state_revision >= 0),
                            execution_revision INTEGER NOT NULL CHECK (execution_revision > 0),
                            requirements_revision INTEGER CHECK (requirements_revision > 0),
                            plan_data TEXT NOT NULL,
                            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                            PRIMARY KEY (session_id, id),
                            UNIQUE (session_id, stage)
                        )
                    """)
                    version = 11
                if version == 11:
                    _check_schema(connection, _V11_COLUMNS)
                    connection.execute("""
                        ALTER TABLE execution_state ADD COLUMN execution_revision INTEGER NOT NULL DEFAULT 1
                        CHECK (execution_revision > 0)
                    """)
                    connection.execute("ALTER TABLE execution_state ADD COLUMN rerun_draft_id INTEGER")
                    connection.execute("ALTER TABLE execution_state ADD COLUMN rerun_started_at TEXT")
                    connection.execute("""
                        ALTER TABLE workflow_events ADD COLUMN execution_revision INTEGER NOT NULL DEFAULT 1
                        CHECK (execution_revision > 0)
                    """)
                    connection.execute("ALTER TABLE local_attempts RENAME TO local_attempts_v11")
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
                            execution_revision INTEGER NOT NULL DEFAULT 1 CHECK (execution_revision > 0),
                            UNIQUE (session_id, execution_revision, stage, ordinal)
                        )
                    """)
                    connection.execute(f"""
                        INSERT INTO local_attempts({', '.join(_V11_COLUMNS['local_attempts'])})
                        SELECT {', '.join(_V11_COLUMNS['local_attempts'])} FROM local_attempts_v11
                    """)
                    connection.execute("DROP TABLE local_attempts_v11")
                    connection.execute("""
                        CREATE UNIQUE INDEX local_attempts_pending ON local_attempts(session_id) WHERE outcome='reserved'
                    """)
                    connection.execute("""
                        CREATE TABLE archived_executions (
                            session_id TEXT NOT NULL REFERENCES sessions(id),
                            execution_revision INTEGER NOT NULL CHECK (execution_revision > 0),
                            data TEXT NOT NULL,
                            PRIMARY KEY (session_id, execution_revision)
                        )
                    """)
                    connection.execute("""
                        CREATE TABLE archived_steps (
                            session_id TEXT NOT NULL,
                            execution_revision INTEGER NOT NULL,
                            stage TEXT NOT NULL,
                            position INTEGER NOT NULL CHECK (position > 0),
                            data TEXT NOT NULL,
                            PRIMARY KEY (session_id, execution_revision, stage),
                            UNIQUE (session_id, execution_revision, position),
                            FOREIGN KEY (session_id, execution_revision)
                                REFERENCES archived_executions(session_id, execution_revision)
                        )
                    """)
                    version = 12
                if version == 12:
                    _check_schema(connection, _V12_COLUMNS)
                    connection.execute("ALTER TABLE rerun_drafts RENAME TO rerun_drafts_v12")
                    connection.execute("""
                        CREATE TABLE rerun_drafts (
                            session_id TEXT NOT NULL REFERENCES sessions(id),
                            id INTEGER NOT NULL CHECK (id >= 2),
                            stage TEXT NOT NULL,
                            state_revision INTEGER NOT NULL CHECK (state_revision >= 0),
                            execution_revision INTEGER NOT NULL CHECK (execution_revision > 0),
                            requirements_revision INTEGER CHECK (requirements_revision > 0),
                            plan_data TEXT NOT NULL,
                            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                            PRIMARY KEY (session_id, id),
                            UNIQUE (session_id, execution_revision, stage)
                        )
                    """)
                    connection.execute("INSERT INTO rerun_drafts SELECT * FROM rerun_drafts_v12")
                    connection.execute("DROP TABLE rerun_drafts_v12")
                    version = 13
                if version == 13:
                    _check_schema(connection, _V12_COLUMNS)
                    connection.execute("""
                        CREATE TABLE session_council_configs (
                            session_id TEXT PRIMARY KEY NOT NULL REFERENCES sessions(id),
                            config TEXT NOT NULL
                        )
                    """)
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

    def inherit(self, step, *, settle_pause=True):
        self.store._checkpoint(self.session_id, step, self.owner, settle_pause=settle_pause, inherit=True)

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

    def _council_config(self, session_id):
        if self.schema_version < 14:
            return None
        row = self.connection.execute(
            "SELECT config FROM session_council_configs WHERE session_id=?", (session_id,),
        ).fetchone()
        return json.loads(row["config"]) if row is not None else None

    @staticmethod
    def _cloud_model_summary(council_config):
        brain = council_config["main_brain"]
        if is_cloud_provider(brain["provider"]):
            return f"{brain['provider']}:{brain['model']}"
        if council_config["council_members"]:
            member = council_config["council_members"][0]
            return f"{member['provider']}:{member['model']}"
        return None

    @contextmanager
    def session(self, task: str, local_model: str, codex_model: str | None, *, hybrid: bool,
                prepared_id: str | None = None, revision: int | None = None, codex_effort: str | None = None,
                workflow_version: int = LEGACY_WORKFLOW, context: int | None = None, timeout: int | None = None,
                context_snapshot_id: int | None = None, pin_local_budget=False, council_config: dict | None = None):
        if workflow_version == CONFIGURABLE_COUNCIL_WORKFLOW:
            council_config = normalize_council_config(council_config, local_model=local_model)
            hybrid = council_uses_cloud(council_config)
            if codex_model is None:
                codex_model = self._cloud_model_summary(council_config)
            if codex_effort is None and council_config["main_brain"]["provider"] == "codex":
                codex_effort = council_config["main_brain"].get("reasoning_effort")
        elif workflow_preset(workflow_version) is not None and council_config is not None:
            preset_name = workflow_preset(workflow_version)
            if preset_name == "local_only":
                raise ValueError("The Local Only preset requires a pinned local budget and no Codex settings.")
            if preset_name == "custom":
                if not isinstance(council_config, dict) or not isinstance(council_config.get("custom"), dict):
                    raise ValueError("Provide a valid custom workflow recipe.")
                council_config = {"preset": "custom", "custom": council_config["custom"]}
            else:
                if not isinstance(council_config, dict) or not isinstance(council_config.get("main_brain"), dict):
                    raise ValueError("Provide a valid main brain selection for the preset.")
                council_config = {
                    "preset": preset_name,
                    "main_brain": council_config["main_brain"],
                }
        elif council_config is not None:
            raise ValueError("Council configuration requires the configurable council workflow.")
        preset = workflow_preset(workflow_version)
        if preset == "custom":
            from .preset_run import preset_plan

            custom_recipe = council_config.get("custom") if isinstance(council_config, dict) else None
            plan = preset_plan(preset="custom", custom=custom_recipe)
            hybrid = plan.planned_cloud_calls > 0
            if not pin_local_budget or prepared_id is not None or context_snapshot_id is not None:
                raise ValueError("Custom workflows require a direct run with a pinned local budget.")
            context = max(stage.context_budget for stage in plan.stages)
            timeout = max(stage.timeout for stage in plan.stages)
            local_call_limit = plan.limits.local_calls
            if hybrid:
                synthesis = next(stage for stage in plan.stages if stage.node == "synthesis")
                codex_model = (
                    synthesis.model if synthesis.provider == "codex"
                    else f"{synthesis.provider}:{synthesis.model}"
                )
        local_stages = local_generation_stages(hybrid, workflow_version, council_config=council_config)
        cloud_stages = cloud_stage_order(hybrid, workflow_version, council_config=council_config)
        # Budget every potential local stage plus one slot. Explicit resume can use any remaining slots.
        if preset != "custom":
            local_call_limit = len(local_stages) + 1 if pin_local_budget else None
        if preset is not None and preset != "custom":
            from .preset_run import preset_plan

            if preset == "local_only" and (not pin_local_budget or codex_model is not None or codex_effort is not None):
                raise ValueError("The Local Only preset requires a pinned local budget and no Codex settings.")
            context = _DEFAULT_PRESET_CONTEXT if context is None else context
            main_brain = council_config.get("main_brain") if isinstance(council_config, dict) else None
            current_catalog = self._catalog_for_revision(None)
            plan = preset_plan(
                context=context, preset=preset, main_brain=main_brain, agent_catalog=current_catalog,
            )
            if preset != "local_only":
                synthesis = next(stage for stage in plan.stages if stage.node == "synthesis")
                expected_cloud_model = (
                    synthesis.model if synthesis.provider == "codex"
                    else f"{synthesis.provider}:{synthesis.model}"
                )
                if (
                    not pin_local_budget or local_model != plan.stages[0].model
                    or codex_model not in (synthesis.model, expected_cloud_model)
                    or codex_effort is not None or prepared_id is not None or context_snapshot_id is not None
                    or (timeout is not None and timeout != synthesis.timeout)
                ):
                    raise ValueError(f"The {preset.title()} preset requires its fixed models, settings and a pinned local budget.")
                codex_model = expected_cloud_model
                timeout = synthesis.timeout
            local_call_limit = plan.limits.local_calls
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
            if council_config is not None:
                self.connection.execute(
                    "INSERT INTO session_council_configs(session_id, config) VALUES (?, ?)",
                    (session_id, json.dumps(council_config, ensure_ascii=False, sort_keys=True, separators=(",", ":"))),
                )
            if cloud_stages:
                self.connection.execute(
                    "INSERT INTO cloud_runs(session_id, codex_effort, max_calls) VALUES (?,?,?)",
                    (session_id, codex_effort, len(cloud_stages)),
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
                    task, requirements, snapshot["items"], workflow_version, council_config=council_config,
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
            if (saved["workflow_version"] == LOCAL_ONLY_PRESET_WORKFLOW and state["context"] is None
                    and context is not None and context != _DEFAULT_PRESET_CONTEXT):
                raise ValueError("The original Local Only context is pinned at 8192 tokens.")
            if state["settings_pinned"] and any(state[key] is not None and value is not None and state[key] != value
                   for key, value in (("context", context), ("timeout", timeout))):
                raise ValueError("The context and timeout are pinned for this execution. Start a newly reviewed run.")
            if saved["requirements_revision"] != (saved["registry"] or {}).get("revision"):
                raise ValueError("The requirements revision changed. Start a newly reviewed run.")
            version = saved["workflow_version"]
            council_config = saved.get("council_config")
            completed = completed_stages(saved["steps"], hybrid, version, council_config=council_config)
            pending = pending_cloud_stages(hybrid, completed, version, council_config=council_config)
            if pending and not allow_cloud:
                raise ValueError("Pending hybrid stages require fresh --allow-cloud authorization.")
            if hybrid:
                self._check_cloud_progress(
                    saved["cloud_usage"], completed, cloud_stage_order(hybrid, version, council_config=council_config),
                )
            local_usage = saved["local_usage"]
            if local_usage["reserved"]:
                raise ValueError("An outstanding local reservation must be reconciled before resuming.")
            self.require_local_budget(saved)
            if "inherited_steps" in saved:
                from .preset_run import preset_plan, validate_preset_inheritance

                preset_context = state["context"]
                replacement = saved.get("replacement")
                pinned_catalog = self._catalog_for_revision(saved.get("agent_catalog_revision"))
                if saved["rerun_plan_digest"] != self._rerun_graph_digest(
                    asdict(preset_plan(context=preset_context, replacement=replacement, agent_catalog=pinned_catalog)),
                ):
                    raise ValueError("The saved rerun plan differs from the current workflow definition.")
                inherited_steps = saved["inherited_steps"]
                self._validate_retained_attempts(
                    session_id, saved["rerun_source_revision"], inherited_steps,
                    {stage: self._rerun_step_fingerprints(step) for stage, step in inherited_steps.items()},
                )
                validate_preset_inheritance(
                    saved["task"], inherited_steps, requirements=(saved["registry"] or {}).get("entries", ()),
                    project_context=self.context_for_session(session_id), context=preset_context,
                    replacement=replacement, agent_catalog=pinned_catalog,
                )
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

    def _catalog_for_revision(self, revision: int | None) -> list[dict] | None:
        if self.schema_version < 8:
            return None
        try:
            return self.agents.get(revision)["agents"]
        except ValueError:
            return None

    def _execution(self, session_id):
        if self.schema_version == 5:
            return {"execution_revision": 1, "state_revision": 0, "context": None, "timeout": None, "settings_pinned": False}
        pinned = "settings_pinned" if self.schema_version >= 8 else "(context IS NOT NULL OR timeout IS NOT NULL) AS settings_pinned"
        revision = "execution_revision" if self.schema_version >= 12 else "1 AS execution_revision"
        state = self.connection.execute(
            f"SELECT state_revision, context, timeout, {pinned}, {revision} FROM execution_state WHERE session_id=?",
            (session_id,),
        ).fetchone()
        if state is None:
            raise ValueError("The session has no execution state.")
        return dict(state)

    def list_rerun_drafts(self, session_id: str) -> list[dict]:
        if self.schema_version < 11:
            return []
        return [
            self._rerun_draft(row) for row in self.connection.execute(
                "SELECT * FROM rerun_drafts WHERE session_id=? ORDER BY id", (session_id,),
            )
        ]

    @staticmethod
    def _rerun_draft(row) -> dict:
        draft = dict(row)
        payload = json.loads(draft.pop("plan_data"))
        return {**draft, **payload}

    @staticmethod
    def _rerun_graph_digest(graph):
        canonical = json.dumps(graph, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return sha256(canonical).hexdigest()

    @staticmethod
    def _rerun_step_fingerprints(step):
        attempt_id = step.get("local_attempt_id")
        fingerprints = {"local_attempt_id": attempt_id if type(attempt_id) is int and attempt_id > 0 else None}
        for key in ("prompt_sha256", "stage_definition_sha256"):
            value = step.get(key)
            fingerprints[key] = value if isinstance(value, str) and _FINGERPRINT.fullmatch(value) else None
        return fingerprints

    def save_rerun_draft(self, session_id: str, stage: str, *, expected_state_revision: int,
                         expected_execution_revision: int) -> dict:
        """Store an immutable plan based on the completed execution's saved metadata."""
        from .preset_run import preset_plan, preset_rerun_impact

        if self.schema_version < 11:
            raise ValueError("This database does not support rerun drafts.")
        retained, invalidated = preset_rerun_impact(stage)
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            source = self._snapshot(session_id)
            validate_rerun_draft_source(
                source, expected_state_revision=expected_state_revision,
                expected_execution_revision=expected_execution_revision,
            )
            if self.connection.execute(
                "SELECT 1 FROM execution_state WHERE session_id=? AND owner IS NOT NULL", (session_id,),
            ).fetchone() is not None:
                raise ValueError("The source execution still has an active owner.")
            execution = source["execution"]
            revision = source["requirements_revision"]
            existing = self.connection.execute(
                "SELECT * FROM rerun_drafts WHERE session_id=? AND execution_revision=? AND stage=?",
                (session_id, expected_execution_revision, stage),
            ).fetchone()
            if existing is not None:
                return self._rerun_draft(existing)
            source_draft_count = self.connection.execute(
                "SELECT count(*) FROM rerun_drafts WHERE session_id=? AND execution_revision=?",
                (session_id, expected_execution_revision),
            ).fetchone()[0]
            if source_draft_count >= _RERUN_DRAFT_LIMIT:
                raise ValueError("This execution already has the maximum number of rerun drafts.")
            draft_id = self.connection.execute(
                "SELECT coalesce(max(id), 1) + 1 FROM rerun_drafts WHERE session_id=?", (session_id,),
            ).fetchone()[0]
            preset_context = _DEFAULT_PRESET_CONTEXT if execution["context"] is None else execution["context"]
            pinned_catalog = self._catalog_for_revision(source.get("agent_catalog_revision"))
            graph = asdict(preset_plan(
                context=preset_context, replacement=source.get("replacement"), agent_catalog=pinned_catalog,
            ))
            payload = {
                "retained": retained, "invalidated": invalidated,
                "graph": graph, "graph_fingerprint": self._rerun_graph_digest(graph),
                "source_execution_settings": {
                    field: execution[field] for field in ("context", "timeout", "settings_pinned")
                },
                "source_fingerprints": {
                    step["stage"]: self._rerun_step_fingerprints(step) for step in source["steps"]
                },
                **{key: source[key] for key in ("replacement", "replacement_source") if key in source},
            }
            row = self.connection.execute("""
                INSERT INTO rerun_drafts (
                    session_id, id, stage, state_revision, execution_revision, requirements_revision, plan_data
                ) VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING *
            """, (session_id, draft_id, stage, expected_state_revision, expected_execution_revision, revision,
                  json.dumps(payload, sort_keys=True, separators=(",", ":")))).fetchone()
            return self._rerun_draft(row)

    def validate_rerun_activation(self, session_id: str, draft_id: int, *, expected_state_revision: int,
                                  expected_execution_revision: int) -> frozenset[str]:
        """Check eligibility and return retained stage keys, including on an unmigrated v11 store."""
        with self.connection:
            self.connection.execute("BEGIN")
            _, inherited = self._validated_rerun_source(
                session_id, draft_id, expected_state_revision, expected_execution_revision,
            )
        return frozenset(inherited)

    def _validated_rerun_source(self, session_id, draft_id, expected_state_revision, expected_execution_revision):
        from .preset_run import preset_plan, preset_rerun_impact, validate_preset_inheritance

        if self.schema_version < 11:
            raise ValueError("The rerun draft does not exist in this session.")
        source = self._snapshot(session_id)
        validate_rerun_draft_source(
            source, expected_state_revision=expected_state_revision,
            expected_execution_revision=expected_execution_revision,
        )
        execution = source["execution"]
        if not execution["settings_pinned"] or any(execution[key] is None for key in ("context", "timeout")):
            raise ValueError("The source execution lacks saved browser context and timeout settings.")
        state = self.connection.execute(
            "SELECT owner FROM execution_state WHERE session_id=?", (session_id,),
        ).fetchone()
        if state["owner"] is not None:
            raise ValueError("The source execution still has an active owner.")
        row = self.connection.execute(
            "SELECT * FROM rerun_drafts WHERE session_id=? AND id=?", (session_id, draft_id),
        ).fetchone()
        if row is None:
            raise ValueError("The rerun draft does not exist in this session.")
        draft = self._rerun_draft(row)
        if (
            draft["execution_revision"] != expected_execution_revision
            or draft["state_revision"] != expected_state_revision
            or draft["requirements_revision"] != source["requirements_revision"]
            or draft["source_execution_settings"] != {
                key: execution[key] for key in ("context", "timeout", "settings_pinned")
            }
        ):
            raise ValueError("The rerun draft no longer matches the source execution.")
        retained, invalidated = preset_rerun_impact(draft["stage"])
        preset_context = execution["context"]
        replacement = source.get("replacement")
        pinned_catalog = self._catalog_for_revision(source.get("agent_catalog_revision"))
        if replacement is not None and replacement["stage"] in invalidated:
            raise ValueError("This rerun would invalidate the approved replacement stage.")
        graph_digest = self._rerun_graph_digest(asdict(preset_plan(
            context=preset_context, replacement=replacement, agent_catalog=pinned_catalog,
        )))
        if (
            draft["retained"] != retained or draft["invalidated"] != invalidated
            or draft.get("replacement") != replacement or draft.get("replacement_source") != source.get("replacement_source")
            or draft["graph_fingerprint"] != graph_digest or self._rerun_graph_digest(draft["graph"]) != graph_digest
        ):
            raise ValueError("The saved rerun plan differs from the current workflow definition.")
        inherited_steps = {step["stage"]: step for step in source["steps"] if step["stage"] in retained}
        self._validate_retained_attempts(session_id, expected_execution_revision, inherited_steps, draft["source_fingerprints"])
        if source["local_usage"]["remaining"] is None:
            raise LocalBudgetExhausted("This session lacks a pinned local call budget.")
        self.require_local_budget({**source, "inherited_steps": inherited_steps, "steps": []})
        validate_preset_inheritance(
            source["task"], inherited_steps, requirements=(source["registry"] or {}).get("entries", ()),
            project_context=self.context_for_session(session_id), context=preset_context,
            replacement=replacement, agent_catalog=pinned_catalog,
        )
        return source, inherited_steps

    def _validate_retained_attempts(self, session_id, revision, inherited_steps, reviewed):
        attempt_revision = "execution_revision" if self.schema_version >= 12 else "1"
        for stage, step in inherited_steps.items():
            fingerprints = self._rerun_step_fingerprints(step)
            if reviewed.get(stage) != fingerprints:
                raise ValueError("A retained stage differs from its reviewed fingerprint.")
            origin_revision = self._retained_origin_revision(session_id, revision, step)
            if step["provider"] == "ollama" and (
                not all(fingerprints.values()) or self.connection.execute(f"""
                    SELECT 1 FROM local_attempts WHERE session_id=? AND {attempt_revision}=?
                        AND stage=? AND id=? AND outcome='succeeded'
                """, (session_id, origin_revision, stage, fingerprints["local_attempt_id"])).fetchone() is None
            ):
                raise ValueError("A retained local stage lacks verified input and attempt provenance.")

    def _retained_origin_revision(self, session_id, revision, step):
        while "inherited_from_revision" in step:
            previous_revision = step["inherited_from_revision"]
            if type(previous_revision) is not int or previous_revision < 1 or previous_revision != revision - 1:
                raise ValueError("A retained stage has invalid checkpoint lineage.")
            row = self.connection.execute("""
                SELECT data FROM archived_steps WHERE session_id=? AND execution_revision=? AND stage=?
            """, (session_id, previous_revision, step["stage"])).fetchone()
            previous = json.loads(row["data"]) if row else None
            if not isinstance(previous, dict) or step != {**previous, "inherited_from_revision": previous_revision}:
                raise ValueError("A retained stage differs from its archived checkpoint.")
            revision, step = previous_revision, previous
        return revision

    def replacement_preview(self, session_id):
        """Find the failed stage associated with the latest applicable recorded attempt."""
        with self.connection:
            self.connection.execute("BEGIN")
            _, preview, _, _ = self._replacement_source(session_id)
        return preview

    def _replacement_source(self, session_id):
        from .preset_run import preset_plan, preset_stage_key

        source = self._snapshot(session_id)
        if (self.schema_version < 11 or source is None or source["workflow_version"] != LOCAL_ONLY_PRESET_WORKFLOW
                or source["mode"] != "local" or source["status"] != "failed"
                or source["execution"]["execution_revision"] != 1 or source["cloud_usage"] is not None):
            raise ValueError("Only a failed original Local Only execution can replace an agent.")
        execution = source["execution"]
        if not execution["settings_pinned"] or any(execution[key] is None for key in ("context", "timeout")):
            raise ValueError("The original execution lacks saved browser context and timeout settings.")
        if source["requirements_revision"] != (source["registry"] or {}).get("revision"):
            raise ValueError("The approved requirements changed. Start a newly reviewed run.")
        if source["local_usage"]["reserved"] or self.connection.execute(
            "SELECT owner FROM execution_state WHERE session_id=?", (session_id,),
        ).fetchone()["owner"] is not None:
            raise ValueError("The failed execution still has an active owner or reservation.")
        pinned_catalog = self._catalog_for_revision(source.get("agent_catalog_revision"))
        stages = preset_plan(context=execution["context"], agent_catalog=pinned_catalog).stages
        if len(source["steps"]) >= len(stages):
            raise ValueError("The execution has no pending Local Only stage.")
        failed = stages[len(source["steps"])]
        stage = preset_stage_key(failed)
        revision_filter = "AND execution_revision=1" if self.schema_version >= 12 else ""
        attempt = self.connection.execute(f"""
            SELECT id, outcome FROM local_attempts WHERE session_id=? AND stage=? {revision_filter}
            ORDER BY id DESC LIMIT 1
        """, (session_id, stage)).fetchone()
        if attempt is None or attempt["outcome"] not in ("failed", "ambiguous", "not_dispatched"):
            raise ValueError("The pending stage has no eligible recorded failed attempt.")
        remaining = source["local_usage"]["remaining"]
        if remaining is None or remaining < self._required_local_calls({**source, "replacement": {"stage": stage}}):
            raise LocalBudgetExhausted("The remaining local call budget cannot replace the failed agent and finish this execution.")
        inherited = {step["stage"]: step for step in source["steps"]}
        fingerprints = {key: self._rerun_step_fingerprints(step) for key, step in inherited.items()}
        self._validate_retained_attempts(session_id, execution["execution_revision"], inherited, fingerprints)
        return source, {
            "stage": stage, "model": failed.model, "agent_slot": failed.agent_slot, "attempt_id": attempt["id"],
            "state_revision": execution["state_revision"], "execution_revision": execution["execution_revision"],
        }, inherited, fingerprints

    def validate_replacement_activation(self, session_id, *, stage, model, attempt_id, expected_state_revision,
                                        expected_execution_revision) -> frozenset[str]:
        with self.connection:
            self.connection.execute("BEGIN")
            _, draft = self._validated_replacement(
                session_id, stage, model, attempt_id, expected_state_revision, expected_execution_revision,
            )
        return frozenset(draft["retained"])

    def _validated_replacement(self, session_id, stage, model, attempt_id, expected_state_revision,
                               expected_execution_revision):
        from .preset_run import preset_plan, preset_stage_key, validate_preset_inheritance

        source, preview, inherited, fingerprints = self._replacement_source(session_id)
        if (preview["stage"] != stage or preview["attempt_id"] != attempt_id
                or preview["execution_revision"] != expected_execution_revision
                or preview["state_revision"] != expected_state_revision):
            raise ValueError("The failed attempt or session state changed. Reload the current execution.")
        if model == preview["model"]:
            raise ValueError("Select a different installed model for the failed agent.")
        execution = source["execution"]
        context = execution["context"]
        replacement = {"stage": stage, "model": model}
        pinned_catalog = self._catalog_for_revision(source.get("agent_catalog_revision"))
        plan = preset_plan(context=context, replacement=replacement, agent_catalog=pinned_catalog)
        validate_preset_inheritance(
            source["task"], inherited, requirements=(source["registry"] or {}).get("entries", ()),
            project_context=self.context_for_session(session_id), context=context,
            replacement=replacement, agent_catalog=pinned_catalog,
        )
        graph = asdict(plan)
        draft = {
            "retained": list(inherited),
            "invalidated": [preset_stage_key(item) for item in plan.stages[len(inherited):]],
            "graph": graph, "graph_fingerprint": self._rerun_graph_digest(graph),
            "source_execution_settings": {
                key: execution[key] for key in ("context", "timeout", "settings_pinned")
            },
            "source_fingerprints": fingerprints, "replacement": replacement,
            "replacement_source": {key: preview[key] for key in ("attempt_id", "agent_slot", "model")},
        }
        return source, draft

    @contextmanager
    def activate_replacement(self, session_id, *, stage, model, attempt_id, expected_state_revision,
                             expected_execution_revision):
        """Record the approved replacement and claim it in the same transaction."""
        owner = uuid4().hex
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            source, draft = self._validated_replacement(
                session_id, stage, model, attempt_id, expected_state_revision, expected_execution_revision,
            )
            draft_id = 2
            self.connection.execute("""
                INSERT INTO rerun_drafts(
                    session_id, id, stage, state_revision, execution_revision, requirements_revision, plan_data
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (session_id, draft_id, stage, expected_state_revision, expected_execution_revision,
                  source["requirements_revision"], json.dumps(draft, sort_keys=True, separators=(",", ":"))))
            saved = self._claim_rerun(source, draft_id, owner)
        with self._active_session(session_id, owner, local_budget_pinned=True) as checkpoint:
            yield saved, checkpoint

    @contextmanager
    def activate_rerun(self, session_id: str, draft_id: int, *, expected_state_revision: int,
                       expected_execution_revision: int):
        """Claim a successor without editing the original checkpoints or granting new calls."""
        owner = uuid4().hex
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            source, _ = self._validated_rerun_source(
                session_id, draft_id, expected_state_revision, expected_execution_revision,
            )
            saved = self._claim_rerun(source, draft_id, owner)
        with self._active_session(session_id, owner, local_budget_pinned=True) as checkpoint:
            yield saved, checkpoint

    def _claim_rerun(self, source, draft_id, owner):
        session_id = source["id"]
        archived = {
            key: source[key] for key in ("status", "error", "execution", "local_usage", "requirement_history")
        }
        revision = source["execution"]["execution_revision"]
        if revision > 1:
            original_claim = self.connection.execute(
                "SELECT rerun_draft_id, rerun_started_at FROM execution_state WHERE session_id=?", (session_id,),
            ).fetchone()
            archived.update(original_claim)
        self.connection.execute(
            "INSERT INTO archived_executions VALUES (?, ?, ?)", (session_id, revision, json.dumps(archived)),
        )
        self.connection.execute("""
            INSERT INTO archived_steps(session_id, execution_revision, stage, position, data)
            SELECT session_id, ?, stage, row_number() OVER (ORDER BY rowid), data FROM steps WHERE session_id=?
        """, (revision, session_id))
        self.connection.execute("DELETE FROM steps WHERE session_id=?", (session_id,))
        self.connection.execute("UPDATE sessions SET status='running', error=NULL WHERE id=?", (session_id,))
        self.connection.execute("""
            UPDATE execution_state
            SET owner=?, execution_revision=execution_revision + 1, rerun_draft_id=?, rerun_started_at=CURRENT_TIMESTAMP
            WHERE session_id=?
        """, (owner, draft_id, session_id))
        self._event(session_id, "rerun_started")
        return self._snapshot(session_id)

    def _rerun_context(self, session_id, revision, archive=None):
        if self.schema_version < 12 or revision == 1:
            return {}
        claim = archive if archive is not None else dict(self.connection.execute(
            "SELECT rerun_draft_id, rerun_started_at FROM execution_state WHERE session_id=?", (session_id,),
        ).fetchone())
        row = self.connection.execute(
            "SELECT execution_revision, plan_data FROM rerun_drafts WHERE session_id=? AND id=?",
            (session_id, claim.get("rerun_draft_id")),
        ).fetchone()
        if row is None or row["execution_revision"] != revision - 1 or claim.get("rerun_started_at") is None:
            raise ValueError("The rerun is missing its source execution.")
        draft = json.loads(row["plan_data"])
        retained = set(draft["retained"])
        inherited = {
            step["stage"]: json.loads(step["data"])
            for step in self.connection.execute(
                "SELECT stage, data FROM archived_steps WHERE session_id=? AND execution_revision=?",
                (session_id, row["execution_revision"]),
            ) if step["stage"] in retained
        }
        if set(inherited) != retained:
            raise ValueError("The rerun is missing a retained checkpoint.")
        if any(self._rerun_step_fingerprints(step) != draft["source_fingerprints"].get(stage)
               for stage, step in inherited.items()):
            raise ValueError("A retained stage differs from its reviewed fingerprint.")
        return {
            "rerun_started_at": claim["rerun_started_at"],
            "rerun_source_revision": row["execution_revision"],
            "rerun_plan_digest": draft["graph_fingerprint"],
            "inherited_steps": inherited,
            **({"replacement": draft["replacement"], "replacement_source": draft["replacement_source"]}
               if "replacement" in draft else {}),
        }

    def workflow_events(self, session_id, after=0, limit=100):
        if self.schema_version == 5:
            return []
        if after < 0 or not 1 <= limit <= 100:
            raise ValueError("Select a valid event cursor and page size.")
        return [
            {"execution_revision": 1, **dict(row), "version": 1, "state_revision": row["sequence"]}
            for row in self.connection.execute("""
                SELECT * FROM workflow_events WHERE session_id=? AND sequence>? ORDER BY sequence LIMIT ?
            """, (session_id, after, limit))
        ]

    def _execution_timing(self, session_id, revision):
        unknown = {"started_at": None, "last_event_at": None}
        if self.schema_version < 6:
            return unknown
        # Older event streams belong entirely to the original execution.
        revision_filter = "AND execution_revision=:revision" if self.schema_version >= 12 else ""
        row = self.connection.execute(f"""
            SELECT created_at AS started_at, (
                SELECT created_at FROM workflow_events
                WHERE session_id=:session_id {revision_filter} ORDER BY sequence DESC LIMIT 1
            ) AS last_event_at
            FROM workflow_events
            WHERE session_id=:session_id AND kind=:start_kind {revision_filter}
            ORDER BY sequence LIMIT 1
        """, {"session_id": session_id, "revision": revision,
              "start_kind": "session_started" if revision == 1 else "rerun_started"}).fetchone()
        return dict(row) if row is not None else unknown

    def _event(self, session_id, kind, stage=None):
        self.connection.execute("""
            UPDATE execution_state SET state_revision=state_revision + 1 WHERE session_id=?
        """, (session_id,))
        self.connection.execute("""
            INSERT INTO workflow_events(session_id, sequence, kind, status, stage, execution_revision)
            SELECT s.id, e.state_revision, ?, s.status, ?, e.execution_revision
            FROM sessions AS s JOIN execution_state AS e ON e.session_id=s.id WHERE s.id=?
        """, (kind, stage, session_id))

    def _owns(self, session_id, owner=None):
        if owner is None:
            owner = self._owners.get(session_id)
        return owner is not None and self.connection.execute(
            "SELECT 1 FROM execution_state WHERE session_id=? AND owner=?", (session_id, owner),
        ).fetchone() is not None

    def request_pause(self, session_id, *, expected_execution_revision=None):
        with self.connection:
            updated = self.connection.execute("""
                UPDATE sessions SET status='pausing' WHERE id=? AND status='running'
                    AND EXISTS (
                        SELECT 1 FROM execution_state WHERE session_id=? AND owner IS NOT NULL
                            AND (? IS NULL OR execution_revision=?)
                    )
            """, (session_id, session_id, expected_execution_revision, expected_execution_revision))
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

    def cancel_paused(self, session_id, *, expected_execution_revision=None):
        with self.connection:
            updated = self.connection.execute("""
                UPDATE sessions SET status='cancelled' WHERE id=? AND status='paused'
                    AND EXISTS (
                        SELECT 1 FROM execution_state WHERE session_id=? AND (? IS NULL OR execution_revision=?)
                    )
            """, (session_id, session_id, expected_execution_revision, expected_execution_revision))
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
        revision = "execution_revision" if self.schema_version >= 12 else "1 AS execution_revision"
        attempts = self.connection.execute(f"""
            SELECT id, stage, ordinal, outcome, created_at, finished_at, {revision} FROM local_attempts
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
            council_config = saved.get("council_config")
            completed = completed_stages(saved["steps"], hybrid, version, council_config=council_config)
            if stage != stage_order(hybrid, version, council_config=council_config)[len(completed)] or (
                stage not in local_generation_stages(hybrid, version, council_config=council_config)
            ):
                raise ValueError("The requested local stage is out of order or uses another provider.")
            if stage in saved.get("inherited_steps", {}):
                raise ValueError("A retained checkpoint cannot reserve a new local attempt.")
            local_usage = saved["local_usage"]
            if local_usage["reserved"]:
                raise ValueError("This execution already holds a local reservation.")
            remaining = local_usage["remaining"]
            if remaining is not None and remaining <= 0:
                raise LocalBudgetExhausted("The local call budget for this execution is exhausted.")
            self.require_local_budget(saved)
            if workflow_preset(version) is not None and remaining is not None:
                mandatory = _required_preset_local_stages(
                    saved.get("replacement"), version=version, council_config=council_config,
                )
                if stage not in mandatory and remaining <= self._required_local_calls(saved):
                    raise LocalBudgetExhausted("The remaining local calls are reserved for required preset stages.")
            revision = saved["execution"]["execution_revision"]
            attempt_id = self.connection.execute("""
                INSERT INTO local_attempts(session_id, stage, ordinal, owner, outcome, execution_revision)
                SELECT ?, ?, coalesce(max(ordinal), 0) + 1, ?, 'reserved', ?
                FROM local_attempts WHERE session_id=? AND stage=? AND execution_revision=?
                RETURNING id
            """, (session_id, stage, owner, revision, session_id, stage, revision)).fetchone()["id"]
            self._event(session_id, "local_reserved", stage)
            return attempt_id

    @staticmethod
    def _required_local_calls(saved):
        version = saved["workflow_version"]
        if workflow_preset(version) is not None:
            completed = {step["stage"] for step in saved["steps"]} | saved.get("inherited_steps", {}).keys()
            return len(_required_preset_local_stages(
                saved.get("replacement"), version=version, council_config=saved.get("council_config"),
            ) - completed)
        return minimum_local_calls_remaining(
            saved["steps"], saved["mode"] == "hybrid", version, council_config=saved.get("council_config"),
        )

    @staticmethod
    def require_local_budget(saved):
        remaining = saved["local_usage"]["remaining"]
        if remaining is not None and remaining < SessionStore._required_local_calls(saved):
            raise LocalBudgetExhausted("The remaining local call budget cannot finish this execution.")

    def _check_cloud_progress(self, usage, completed, cloud_stages):
        if usage is None:
            raise ValueError("This hybrid session has no cloud usage ledger.")
        expected = [stage for stage in cloud_stages if stage in completed]
        if any(stage not in expected for stage in usage["attempted_stages"]):
            raise ValueError("A cloud attempt was recorded without a checkpoint. Start a newly authorized run.")
        if usage["attempted_stages"] != expected or len(cloud_stages) - len(expected) > usage["remaining"]:
            raise ValueError("The cloud checkpoints and usage ledger do not agree.")

    def reserve_cloud(self, session_id, stage, *, owner=None):
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            saved = self._snapshot(session_id)
            if saved is None or saved["status"] != "running" or saved["mode"] != "hybrid" or not self._owns(session_id, owner):
                raise ValueError("Cloud attempts require an active hybrid session.")
            version = saved["workflow_version"]
            council_config = saved.get("council_config")
            cloud_stages = cloud_stage_order(True, version, council_config=council_config)
            completed = completed_stages(saved["steps"], hybrid=True, workflow_version=version,
                                         council_config=council_config)
            self._check_cloud_progress(saved["cloud_usage"], completed, cloud_stages)
            if stage not in cloud_stages or stage != stage_order(True, version, council_config=council_config)[len(completed)]:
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
            if release_cloud is not None:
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

    def _checkpoint(self, session_id: str, step: dict, owner: str, *, settle_pause=True, inherit=False):
        paused = False
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            state = self.connection.execute(
                """SELECT s.mode, s.status, s.workflow_version, e.local_call_limit, e.execution_revision
                FROM sessions AS s JOIN execution_state AS e ON s.id=e.session_id WHERE s.id=?""", (session_id,),
            ).fetchone()
            if state is None or state["status"] not in ("running", "pausing") or not self._owns(session_id, owner):
                raise ValueError("Checkpoints require an active session.")
            rerun = self._rerun_context(session_id, state["execution_revision"])
            inherited_steps = rerun.get("inherited_steps", {})
            inherited = inherited_steps.get(step["stage"])
            if inherit:
                if inherited != step or self.connection.execute(
                    "SELECT 1 FROM local_attempts WHERE session_id=? AND outcome='reserved'", (session_id,),
                ).fetchone() is not None:
                    raise ValueError("The checkpoint is not available for inheritance.")
                step = {**step, "inherited_from_revision": rerun["rerun_source_revision"]}
            elif inherited is not None or "inherited_from_revision" in step:
                raise ValueError("The retained stage requires a verified inherited checkpoint.")
            hybrid = state["mode"] == "hybrid"
            version = state["workflow_version"]
            council_config = self._council_config(session_id)
            preset = workflow_preset(version)
            order = stage_order(hybrid, version, council_config=council_config)
            if version >= REBUTTAL_WORKFLOW:
                previous = tuple(row["stage"] for row in self.connection.execute(
                    "SELECT stage FROM steps WHERE session_id=? ORDER BY rowid", (session_id,),
                ))
                if (*previous, step["stage"]) != order[:len(previous) + 1]:
                    raise ValueError("The workflow checkpoint is out of order.")
            cloud_stages = cloud_stage_order(hybrid, version, council_config=council_config)
            is_cloud_stage = step["stage"] in cloud_stages
            expected_cloud_provider = (
                stage_provider_map(hybrid, version, council_config)[step["stage"]]["provider"]
                if is_cloud_stage else None
            )
            if is_cloud_provider(step.get("provider")) and not is_cloud_stage:
                raise ValueError("This stage does not permit a cloud checkpoint.")
            if is_cloud_stage:
                reserved = self.connection.execute(
                    "SELECT 1 FROM cloud_attempts WHERE session_id=? AND stage=?", (session_id, step["stage"]),
                ).fetchone()
                if reserved is None or step.get("provider") != expected_cloud_provider:
                    raise ValueError("A cloud checkpoint requires a matching recorded cloud attempt.")
            if not inherit and preset is not None and step.get("skip_reason") == "local_budget":
                remaining = self._local_usage(session_id)["remaining"]
                required = _required_preset_local_stages(
                    rerun.get("replacement"), version=version, council_config=council_config,
                )
                if step["stage"] in required:
                    name = preset.replace("_", " ").title()
                    raise ValueError(f"A required {name} stage cannot be skipped for local budget.")
                if remaining is None or remaining > sum(
                    stage not in previous and stage not in inherited_steps for stage in required
                ):
                    raise ValueError("An optional stage can only be skipped for budget when the required calls remain.")
            if not inherit:
                self._complete_local_attempt(session_id, step, owner, limit=state["local_call_limit"])
            self.connection.execute(
                "INSERT INTO steps(session_id, stage, data) VALUES (?, ?, ?)",
                (session_id, step["stage"], json.dumps(step)),
            )
            if preset is not None:
                self._snapshot(session_id)
            if step["stage"] == order[-1]:
                if has_final_verification(version) and preset is None:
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
        session = self.connection.execute(
            "SELECT mode, workflow_version FROM sessions WHERE id=?", (session_id,),
        ).fetchone()
        if session is None:
            return
        council_config = self._council_config(session_id)
        if stage not in cloud_stage_order(
            session["mode"] == "hybrid", session["workflow_version"], council_config=council_config,
        ):
            return
        released = self.connection.execute(
            """DELETE FROM cloud_attempts WHERE session_id=? AND stage=?
            AND NOT EXISTS (SELECT 1 FROM steps WHERE session_id=? AND stage=?)""",
            (session_id, stage, session_id, stage),
        )
        if released.rowcount:
            self._event(session_id, "cloud_not_dispatched", stage)

    def recent(self) -> list[dict]:
        if self.schema_version >= 14:
            rows = self.connection.execute("""
                SELECT s.*, c.config AS _council_config
                FROM sessions AS s
                LEFT JOIN session_council_configs AS c ON c.session_id=s.id
                ORDER BY s.rowid DESC LIMIT 50
            """)
            result = []
            for row in rows:
                item = dict(row)
                raw_config = item.pop("_council_config")
                if raw_config is not None:
                    item["council_config"] = json.loads(raw_config)
                result.append(item)
            return result
        return [dict(row) for row in self.connection.execute("SELECT * FROM sessions ORDER BY rowid DESC LIMIT 50")]

    def get(self, session_id: str, *, include_evidence=False, execution_revision=None) -> dict | None:
        evidence_snapshot = None
        with self.connection:
            self.connection.execute("BEGIN")
            session = self._snapshot(session_id, execution_revision=execution_revision)
            if include_evidence and session is not None and session["status"] == "complete":
                revision = session["requirements_revision"]
                if revision is not None:
                    evidence_snapshot = self.evidence.snapshot(session_id, revision)
        if include_evidence and session is not None and session["status"] == "complete":
            session["evidence_report"] = (
                self.evidence.report_from_snapshot(session_id, evidence_snapshot) if evidence_snapshot else None
            )
        return session

    def _snapshot(self, session_id: str, *, execution_revision=None) -> dict | None:
        row = self.connection.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        if row is None:
            return None
        row = dict(row)
        execution = self._execution(session_id)
        archived = None
        if execution_revision is not None and execution_revision != execution["execution_revision"]:
            if self.schema_version < 12:
                return None
            archive = self.connection.execute("""
                SELECT data FROM archived_executions WHERE session_id=? AND execution_revision=?
            """, (session_id, execution_revision)).fetchone()
            if archive is None:
                return None
            archived = json.loads(archive["data"])
            execution = archived["execution"]
            row.update(status=archived["status"], error=archived["error"])
            records = self.connection.execute("""
                SELECT stage, data FROM archived_steps WHERE session_id=? AND execution_revision=? ORDER BY position
            """, (session_id, execution_revision))
        else:
            records = self.connection.execute(
                "SELECT stage, data FROM steps WHERE session_id=? ORDER BY rowid", (session_id,),
            )
        steps = []
        for record in records:
            step = json.loads(record["data"])
            if not isinstance(step, dict) or step.get("stage") != record["stage"]:
                raise ValueError("The stored checkpoint does not match its stage key.")
            steps.append(step)
        history = archived["requirement_history"] if archived is not None else [
            {"revision": version["revision"], "created_at": version["created_at"],
             "entries": json.loads(version["entries"])}
            for version in self.connection.execute(
                "SELECT revision, entries, created_at FROM requirement_versions "
                "WHERE session_id=? ORDER BY revision", (session_id,),
            )
        ]
        final = None
        council_config = self._council_config(session_id)
        if row["status"] == "complete":
            if has_final_verification(row["workflow_version"]):
                completed_stages(steps, row["mode"] == "hybrid", row["workflow_version"], complete=True,
                                 council_config=council_config)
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
        rerun = self._rerun_context(session_id, execution["execution_revision"], archived)
        preset = workflow_preset(row["workflow_version"])
        if preset is not None:
            from .preset_run import preset_report

            # The last checkpoint is audited inside its transaction before marking the session complete.
            final_checkpoint_saved = bool(steps) and steps[-1]["stage"] == "final_verification"
            completed_stages(
                steps, row["mode"] == "hybrid", row["workflow_version"], complete=final_checkpoint_saved,
                council_config=council_config,
            )
            if approved is None:
                raise ValueError("The approved revision for the stored preset is missing.")
            if rerun:
                inherited = rerun["inherited_steps"]
                for step in steps:
                    source_step = inherited.get(step["stage"])
                    if source_step is not None and step != {
                        **source_step, "inherited_from_revision": rerun["rerun_source_revision"],
                    }:
                        raise ValueError("The inherited checkpoint differs from its original.")
            preset_context = _DEFAULT_PRESET_CONTEXT if execution["context"] is None else execution["context"]
            main_brain = council_config.get("main_brain") if isinstance(council_config, dict) else None
            custom_recipe = council_config.get("custom") if isinstance(council_config, dict) else None
            pinned_catalog_row = self.connection.execute("""
                SELECT catalog_revision FROM session_agent_catalog WHERE session_id=?
            """, (session_id,)).fetchone() if self.schema_version >= 8 else None
            pinned_catalog = (
                self._catalog_for_revision(pinned_catalog_row["catalog_revision"])
                if pinned_catalog_row is not None else None
            )
            report = preset_report(
                steps, row["task"], approved, context=preset_context, replacement=rerun.get("replacement"),
                preset=preset, main_brain=main_brain, custom=custom_recipe, agent_catalog=pinned_catalog,
            )
        else:
            configurable = row["workflow_version"] == CONFIGURABLE_COUNCIL_WORKFLOW
            template = workflow_template(row["workflow_version"], council_config)
            problem_solving = template == "problem_solving"
            report = findings_report(
                steps, row["task"], approved, quarantine=problem_solving or configurable,
                council_config=council_config,
            )
            if row["workflow_version"] >= REBUTTAL_WORKFLOW:
                cloud_proposal_stages = (
                    tuple(
                        stage for stage in stage_provider_map(row["mode"] == "hybrid", row["workflow_version"], council_config)
                        if stage.startswith("cloud_proposal:")
                    ) if configurable else None
                )
                report.update(rebuttal_report(
                    steps, row["task"], report.get("findings"), hybrid=row["mode"] == "hybrid",
                    cloud_proposal_stages=cloud_proposal_stages,
                ))
            if has_final_verification(row["workflow_version"]):
                report.update(verification_report(
                    steps, approved, report.get("findings"),
                    downgrade_invalid_citations=problem_solving or configurable,
                ))
        if has_final_verification(row["workflow_version"]) and final_checkpoint_saved and "final_verification" not in report:
            raise ValueError("The completed session has no final verification checkpoint.")
        pinned_catalog = self.connection.execute("""
            SELECT catalog_revision FROM session_agent_catalog WHERE session_id=?
        """, (session_id,)).fetchone() if self.schema_version >= 8 else None
        return {
            **row, "steps": steps, "final": final, "registry": registry,
            "template": workflow_template(row["workflow_version"], council_config),
            **({"preset": preset} if preset is not None else {}),
            **({"council_config": council_config} if council_config is not None else {}),
            "execution": execution,
            "execution_timing": self._execution_timing(session_id, execution["execution_revision"]),
            "agent_catalog_revision": pinned_catalog["catalog_revision"] if pinned_catalog else None,
            "cloud_usage": self._cloud_usage(session_id),
            "local_usage": archived["local_usage"] if archived is not None else self._local_usage(session_id),
            "requirement_history": history,
            "stale_stages": [step["stage"] for step in steps] if stale else [],
            **({"archived_execution": True} if archived is not None else {}),
            **rerun,
            **report,
        }
