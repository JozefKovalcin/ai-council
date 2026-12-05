from contextlib import closing, contextmanager, suppress
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from .providers import ProviderError


DATABASE = Path(__file__).resolve().parents[1] / ".council-local" / "council.sqlite3"


@contextmanager
def open_store(path: Path = DATABASE):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        if connection.execute("PRAGMA user_version").fetchone()[0] != 1:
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
                    connection.execute("PRAGMA user_version=1")
                elif version != 1:
                    raise ValueError(f"Unsupported AI Council database schema {version}.")
        yield SessionStore(connection)


class SessionStore:
    def __init__(self, connection: sqlite3.Connection):
        self.connection = connection

    @contextmanager
    def session(self, task: str, local_model: str, codex_model: str | None, *, hybrid: bool):
        session_id = uuid4().hex
        with self.connection:
            self.connection.execute(
                "INSERT INTO sessions(id, task, mode, local_model, codex_model, status) "
                "VALUES (?, ?, ?, ?, ?, 'running')",
                (session_id, task, "hybrid" if hybrid else "local", local_model, codex_model),
            )
        try:
            yield session_id, lambda step: self._checkpoint(session_id, step)
        except BaseException as error:
            with suppress(sqlite3.Error):
                if isinstance(error, KeyboardInterrupt):
                    self._set_terminal_state(session_id, "cancelled", None)
                else:
                    detail = str(error) if isinstance(error, ProviderError) else "Council execution failed."
                    self._set_terminal_state(session_id, "failed", detail)
            raise

    def mark_interrupted(self):
        with self.connection:
            self.connection.execute("UPDATE sessions SET status='interrupted' WHERE status='running'")

    def _checkpoint(self, session_id: str, step: dict):
        with self.connection:
            self.connection.execute(
                "INSERT INTO steps(session_id, stage, data) VALUES (?, ?, ?)",
                (session_id, step["stage"], json.dumps(step)),
            )
            if step["stage"] == "synthesis":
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
            row = self.connection.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
            if row is None:
                return None
            steps = [
                json.loads(step["data"])
                for step in self.connection.execute(
                    "SELECT data FROM steps WHERE session_id=? ORDER BY rowid", (session_id,)
                )
            ]
        final = steps[-1]["text"] if row["status"] == "complete" else None
        return {**dict(row), "steps": steps, "final": final}
