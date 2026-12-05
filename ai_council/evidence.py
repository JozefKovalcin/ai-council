from contextlib import ExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import stat


VERIFICATION_STATUSES = ("pending", "covered", "verified", "partial", "failed", "unresolved", "not_applicable")
_PRIVATE_PARTS = {
    ".git", ".council-local", ".codex", ".agents", ".aws", ".ssh", ".gnupg",
    ".kube", ".docker", ".venv", "node_modules",
}
_PRIVATE_NAMES = {
    ".git-credentials", ".netrc", ".npmrc", ".pypirc", "auth.json",
    "credentials.json", "secrets.json", "secrets.toml", "id_rsa", "id_ed25519",
}
_PRIVATE_SUFFIXES = {".key", ".pem", ".pfx", ".p12", ".ppk", ".kdbx"}
_MAX_FILE_BYTES = 1 << 20


def _check_path_parts(parts):
    for part in parts:
        name = part.rstrip(" .").casefold()
        if (
            ":" in part or part == ".." or not name or name in _PRIVATE_PARTS or name in _PRIVATE_NAMES
            or name == ".env" or name.startswith(".env.") or Path(name).suffix in _PRIVATE_SUFFIXES
        ):
            raise ValueError("Evidence must reference a permitted project file.")


def _windows_handle_path(descriptor):
    import ctypes
    from ctypes import wintypes
    import msvcrt

    final_path = ctypes.WinDLL("kernel32", use_last_error=True).GetFinalPathNameByHandleW
    final_path.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    final_path.restype = wintypes.DWORD
    buffer = ctypes.create_unicode_buffer(32768)
    size = final_path(msvcrt.get_osfhandle(descriptor), buffer, len(buffer), 0)
    if not 0 < size < len(buffer):
        raise ValueError("The opened evidence path could not be validated.")
    value = buffer.value
    if value.startswith("\\\\?\\UNC\\"):
        return Path("\\\\" + value[8:])
    return Path(value.removeprefix("\\\\?\\"))


def _read_regular_file(source):
    before = os.fstat(source.fileno())
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise ValueError("Evidence must be a regular project file with a single filesystem link.")
    if before.st_size > _MAX_FILE_BYTES:
        raise ValueError("Evidence must be a UTF-8 text file of at most 1 MiB.")
    data = source.read(_MAX_FILE_BYTES + 1)
    after = os.fstat(source.fileno())
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ValueError("The evidence source changed while it was being read.")
    return data


def _read_windows_file(root, relative):
    walked = root
    for part in relative.parts:
        walked /= part
        info = walked.lstat()
        if stat.S_ISLNK(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("Evidence cannot follow a link or reparse point.")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Evidence must be a regular project file.")
    with walked.open("rb") as source:
        opened = _windows_handle_path(source.fileno())
        if not opened.is_relative_to(root) or not os.path.samestat(info, os.fstat(source.fileno())):
            raise ValueError("The opened evidence file does not match the permitted project file.")
        project_path = opened.relative_to(root)
        _check_path_parts(project_path.parts)
        return project_path, _read_regular_file(source)


def _read_posix_file(root, relative):
    if os.open not in os.supports_dir_fd or not all(hasattr(os, flag) for flag in ("O_DIRECTORY", "O_NOFOLLOW")):
        raise ValueError("This platform cannot safely open a project-relative evidence file.")
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as cleanup:
        directory = os.open(root, directory_flags)
        cleanup.callback(os.close, directory)
        for part in relative.parts[:-1]:
            directory = os.open(part, directory_flags, dir_fd=directory)
            cleanup.callback(os.close, directory)
        descriptor = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(descriptor, "rb") as source:
            return relative, _read_regular_file(source)


def inspect_file(root: Path, path: str, start_line: int, end_line: int) -> dict:
    if not 1 <= start_line <= end_line:
        raise ValueError("Select a line range starting at line 1 or later.")
    relative = Path(path)
    if relative.anchor or not relative.parts:
        raise ValueError("Use a project-relative evidence path.")
    _check_path_parts(relative.parts)
    try:
        root = root.resolve(strict=True)
        project_path, data = (
            _read_windows_file(root, relative) if os.name == "nt" else _read_posix_file(root, relative)
        )
        if len(data) > _MAX_FILE_BYTES or b"\x00" in data:
            raise ValueError("Evidence must be a UTF-8 text file of at most 1 MiB.")
        data.decode("utf-8-sig")
        if end_line > len(data.splitlines()):
            raise ValueError("The selected line range exceeds the evidence file.")
    except UnicodeError:
        raise ValueError("Evidence must be UTF-8 text.") from None
    except (OSError, RuntimeError):
        raise ValueError("The evidence file is unavailable.") from None
    return {
        "path": project_path.as_posix(), "start_line": start_line, "end_line": end_line,
        "sha256": sha256(data).hexdigest(),
    }


def _evidence_record(row):
    return {**dict(row), "id": f"E{row['id']:03}"}


class EvidenceRegistry:
    def __init__(self, connection: sqlite3.Connection, project_root: Path):
        self.connection = connection
        self.project_root = project_root

    def _revision(self, session_id, number):
        if number is not None and not 1 <= number <= 2**63 - 1:
            raise ValueError("Select a positive requirements revision.")
        row = self.connection.execute(
            "SELECT revision, entries FROM requirement_versions WHERE session_id=? "
            "AND (? IS NULL OR revision=?) ORDER BY revision DESC LIMIT 1", (session_id, number, number),
        ).fetchone()
        if row is None:
            raise ValueError("Requirements revision not found.")
        return row["revision"], json.loads(row["entries"])

    def _check_requirement(self, session_id, revision, requirement_id):
        _, entries = self._revision(session_id, revision)
        if not any(item["id"] == requirement_id for item in entries):
            raise ValueError("Requirement ID not found in that revision.")

    def _records(self, session_id, revision):
        return [_evidence_record(row) for row in self.connection.execute(
            "SELECT * FROM file_evidence WHERE session_id=? AND revision=? ORDER BY id", (session_id, revision),
        )]

    def _source_status(self, evidence):
        try:
            current = inspect_file(self.project_root, evidence["path"], evidence["start_line"], evidence["end_line"])
        except ValueError:
            return "unavailable"
        return "current" if current["sha256"] == evidence["sha256"] else "changed"

    def add_file(self, session_id, revision, requirement_id, path, start_line, end_line):
        self._check_requirement(session_id, revision, requirement_id)
        reference = inspect_file(self.project_root, path, start_line, end_line)
        with self.connection:
            inserted = self.connection.execute(
                "INSERT INTO file_evidence(session_id,revision,requirement_id,path,start_line,end_line,sha256) "
                "VALUES (?,?,?,?,?,?,?)",
                (session_id, revision, requirement_id, reference["path"], start_line, end_line, reference["sha256"]),
            )
        return f"E{inserted.lastrowid:03}"

    def verify(self, session_id, revision, requirement_id, status, evidence_ids, note):
        self._check_requirement(session_id, revision, requirement_id)
        if status not in VERIFICATION_STATUSES or not note.strip() or len(note.encode("utf-8")) > 1000:
            raise ValueError("Provide a verification status and a note of at most 1,000 UTF-8 bytes.")
        references = list(dict.fromkeys(evidence_ids))
        available = {
            entry["id"]: entry for entry in self._records(session_id, revision)
            if entry["requirement_id"] == requirement_id
        }
        if any(reference not in available for reference in references):
            raise ValueError("Select evidence attached to this requirement and revision.")
        if status == "verified" and (
            not references or any(self._source_status(available[reference]) != "current" for reference in references)
        ):
            raise ValueError("Verified status requires at least one current evidence reference.")
        with self.connection:
            self.connection.execute(
                "INSERT INTO verification_events(session_id,revision,requirement_id,status,evidence_refs,note) "
                "VALUES (?,?,?,?,?,?)",
                (session_id, revision, requirement_id, status, json.dumps(references), note),
            )

    def report(self, session_id, revision=None):
        with self.connection:
            self.connection.execute("BEGIN")
            revision, entries = self._revision(session_id, revision)
            evidence = self._records(session_id, revision)
            history = [
                {**dict(row), "evidence_refs": json.loads(row["evidence_refs"])}
                for row in self.connection.execute(
                    "SELECT requirement_id,status,evidence_refs,note,created_at FROM verification_events "
                    "WHERE session_id=? AND revision=? ORDER BY id", (session_id, revision),
                )
            ]
        latest = {event["requirement_id"]: event for event in history}
        source_status = {item["id"]: self._source_status(item) for item in evidence}
        requirements = []
        for entry in entries:
            decision = latest.get(entry["id"], {})
            recorded = decision.get("status", entry["verification_status"])
            references = decision.get("evidence_refs", [])
            stale = recorded == "verified" and (
                not references or any(source_status.get(reference) != "current" for reference in references)
            )
            requirements.append({
                "id": entry["id"],
                "recorded_status": recorded,
                "verification_status": "unresolved" if stale else recorded,
                "evidence_refs": references,
                "note": decision.get("note"),
            })
        return {
            "session_id": session_id, "revision": revision, "requirements": requirements,
            "evidence": [{**item, "source_status": source_status[item["id"]]} for item in evidence],
            "verification_history": history,
        }
