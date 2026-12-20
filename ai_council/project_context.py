"""Bounded, reviewable context from the current local project."""

from contextlib import ExitStack, contextmanager
from difflib import unified_diff
from fnmatch import fnmatchcase
from hashlib import sha256
from itertools import count
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess

from .evidence import _check_path_parts, _windows_final_path, read_project_text


MAX_CONTEXT_BYTES = 12_000
MAX_SELECTIONS = 32
MAX_TREE_ENTRIES = 256
_MAX_VISITED = 2_000
_MAX_FILE_BYTES = 16_000
_EXCLUDED = {".gitignore", ".gitattributes", ".gitmodules", "__pycache__", "dist", "build", "test-results"}
_SECRET = re.compile(
    r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----|\b(?:sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,})\b"
    r"|\b(?:api[_-]?key|client[_-]?secret|auth[_-]?token|password)\s*=\s*[\"'][^\s\"']{12,}[\"']",
    re.I,
)


class ContextSelectionError(ValueError):
    """The selected immutable context is unavailable for this execution mode."""


def _relative(value, *, allow_root=False):
    if not isinstance(value, str) or not value or len(value) > 400 or any(ord(char) < 32 for char in value):
        raise ValueError("Provide a bounded project-relative path.")
    if value == "." and allow_root:
        return Path()
    path = Path(value)
    if path.anchor or not path.parts:
        raise ValueError("Use a project-relative path.")
    _check_path_parts(path.parts)
    if any(part.casefold() in _EXCLUDED for part in path.parts):
        raise ValueError("The selected path is excluded from project context.")
    return path


@contextmanager
def _directory_handle(root, relative):
    with ExitStack() as cleanup:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            class AttributeTag(ctypes.Structure):
                _fields_ = [("attributes", wintypes.DWORD), ("tag", wintypes.DWORD)]

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            open_directory = kernel.CreateFileW
            open_directory.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
            open_directory.restype = wintypes.HANDLE
            get_attributes = kernel.GetFileInformationByHandleEx
            get_attributes.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
            get_attributes.restype = wintypes.BOOL
            close = kernel.CloseHandle
            close.argtypes = [wintypes.HANDLE]
            close.restype = wintypes.BOOL
            current = root
            for part in ("", *relative.parts):
                current /= part
                # Hold each directory without write/delete sharing while its descendants are resolved.
                handle = open_directory(str(current), 0x80, 1, None, 3, 0x02200000, None)
                if handle == ctypes.c_void_p(-1).value:
                    raise ValueError("The project directory is unavailable.")
                cleanup.callback(close, handle)
                info = AttributeTag()
                if not get_attributes(handle, 9, ctypes.byref(info), ctypes.sizeof(info)) or (
                    not info.attributes & stat.FILE_ATTRIBUTE_DIRECTORY
                    or info.attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    or _windows_final_path(handle) != current
                ):
                    raise ValueError("Project context must reference a directory without reparse points.")
            yield current
        else:
            if os.scandir not in os.supports_fd or os.open not in os.supports_dir_fd or not all(
                hasattr(os, flag) for flag in ("O_DIRECTORY", "O_NOFOLLOW")
            ):
                raise ValueError("This platform cannot safely list project directories.")
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            descriptor = os.open(root, flags)
            cleanup.callback(os.close, descriptor)
            for part in relative.parts:
                descriptor = os.open(part, flags, dir_fd=descriptor)
                cleanup.callback(os.close, descriptor)
            yield descriptor


class ProjectFiles:
    def __init__(self, root):
        self.root = root.resolve(strict=True)
        self._git_available = None
        self._git_executable = None

    def _git(self, *args, data=None):
        env = {name: value for name, value in os.environ.items() if not name.upper().startswith("GIT_")}
        try:
            if self._git_executable is None:
                candidate = shutil.which("git")
                executable = Path(candidate).resolve(strict=True) if candidate else None
                if executable is None or executable.is_relative_to(self.root):
                    raise ValueError("An installed Git executable outside the project is required.")
                self._git_executable = executable
            result = subprocess.run(
                [str(self._git_executable), "--no-pager", "-c", "core.fsmonitor=false", *args], cwd=self.root, env=env,
                input=data, capture_output=True, timeout=5, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise ValueError("Git could not check project exclusions or the selected diff.") from None
        return result

    def _ignored(self, paths, patterns):
        if not paths:
            return set()
        excluded = {
            path for path in paths if any(
                fnmatchcase(parent.as_posix().casefold(), pattern.casefold())
                for parent in (path, *path.parents) for pattern in patterns
            )
        }
        if self._git_available is None:
            worktree = self._git("rev-parse", "--show-toplevel")
            if not worktree.returncode:
                reported = Path(worktree.stdout.decode("utf-8").rstrip("\r\n")).resolve(strict=True)
                if reported != self.root:
                    raise ValueError("Git resolved a different project root.")
            self._git_available = not worktree.returncode
        if not self._git_available:
            # Fail closed if ignore rules exist but Git cannot evaluate them.
            directories = {self.root / parent for path in paths for parent in path.parents}
            if any((directory / ".gitignore").exists() for directory in directories):
                raise ValueError("A Git worktree is required to evaluate this project's ignore rules.")
            return excluded
        raw = b"".join(path.as_posix().encode("utf-8") + b"\0" for path in paths)
        response = self._git("check-ignore", "--no-index", "-z", "--stdin", data=raw)
        if response.returncode not in (0, 1):
            raise ValueError("Git did not accept the requested context paths.")
        return excluded | {Path(path.decode("utf-8")) for path in response.stdout.split(b"\0") if path}

    def _directory(self, relative, patterns, scanned_entries):
        children = []
        with _directory_handle(self.root, relative) as directory, os.scandir(directory) as listing:
            if relative.parts and relative in self._ignored([relative], patterns):
                raise ValueError("The selected directory is ignored.")
            for entry in listing:
                if next(scanned_entries) > _MAX_VISITED:
                    raise ValueError("The directory scan exceeds the listing limit. Select a smaller directory or individual files.")
                path = relative / entry.name
                try:
                    _relative(path.as_posix())
                    info = entry.stat(follow_symlinks=False)
                except (OSError, ValueError):
                    continue
                if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    continue
                if stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode):
                    children.append((path, stat.S_ISDIR(info.st_mode), info.st_size))
        ignored = self._ignored([item[0] for item in children], patterns)
        return sorted((item for item in children if item[0] not in ignored), key=lambda item: (not item[1], item[0].as_posix().casefold()))

    def tree(self, path=".", patterns=()):
        directory = _relative(path, allow_root=True)
        children = self._directory(directory, patterns, count(1))
        return {"directory": directory.as_posix(), "truncated": len(children) > MAX_TREE_ENTRIES, "entries": [
            {"path": relative.as_posix(), "kind": "directory" if is_directory else "file",
             "bytes": None if is_directory else size}
            for relative, is_directory, size in children[:MAX_TREE_ENTRIES]
        ]}

    def _diff(self, path, text):
        result = self._git("ls-tree", "-z", "HEAD", "--", ":(literal)" + path)
        if result.returncode:
            raise ValueError("The working diff requires a readable Git HEAD.")
        prior = ""
        if result.stdout:
            metadata = result.stdout.split(b"\t", 1)[0].split()
            if (len(metadata) != 3 or metadata[0] not in (b"100644", b"100755") or metadata[1] != b"blob"
                or not re.fullmatch(rb"[0-9a-f]{40,64}", metadata[2])):
                raise ValueError("The Git baseline is not a regular file.")
            oid = metadata[2].decode("ascii")
            size = self._git("cat-file", "-s", oid)
            if size.returncode or not size.stdout.strip().isdigit() or int(size.stdout.strip()) > _MAX_FILE_BYTES:
                raise ValueError("The Git baseline exceeds the context file limit.")
            blob = self._git("cat-file", "blob", oid)
            if blob.returncode or b"\0" in blob.stdout or len(blob.stdout) > _MAX_FILE_BYTES:
                raise ValueError("Git did not return a bounded text baseline.")
            prior = blob.stdout.decode("utf-8-sig")
            if _SECRET.search(prior):
                raise ValueError("The Git baseline appears to contain credentials.")
        return "\n".join(unified_diff(prior.splitlines(), text.splitlines(), f"HEAD/{path}", path, lineterm=""))

    def preview(self, selections, *, patterns=(), budget=MAX_CONTEXT_BYTES):
        if type(budget) is not int or not 1 <= budget <= MAX_CONTEXT_BYTES:
            raise ValueError("Select a valid UTF-8 context byte limit.")
        if not 1 <= len(selections) <= MAX_SELECTIONS:
            raise ValueError("Select between 1 and 32 context items.")
        seen_items = set()
        seen_paths = set()
        items = []
        scanned_entries = count(1)
        for selection in selections:
            kind = selection["kind"]
            if kind == "prompt":
                text = selection["text"]
                path = None
                candidates = [(path, kind, text)]
            else:
                relative = _relative(selection["path"])
                paths = self._descend(relative, patterns, scanned_entries) if kind == "directory" else [relative]
                if self._ignored(paths, patterns):
                    raise ValueError("A selected path is ignored by the project.")
                candidates = []
                for path in paths:
                    if (path, kind == "diff") in seen_paths:
                        continue
                    seen_paths.add((path, kind == "diff"))
                    canonical, data = read_project_text(self.root, path.as_posix())
                    _relative(canonical.as_posix())
                    if canonical != path and self._ignored([canonical], patterns):
                        raise ValueError("A selected path resolves to an ignored project file.")
                    if len(data) > _MAX_FILE_BYTES or _SECRET.search(data.decode("utf-8-sig")):
                        raise ValueError("A selected source exceeds the file limit or appears to contain credentials.")
                    text = data.decode("utf-8-sig")
                    if kind == "diff":
                        text = self._diff(canonical.as_posix(), text)
                    candidates.append((canonical.as_posix(), "diff" if kind == "diff" else "file", text))
            for path, kind, text in candidates:
                if not isinstance(text, str) or not text.strip():
                    continue
                if _SECRET.search(text):
                    raise ValueError("A context item appears to contain credentials.")
                encoded = text.encode("utf-8")
                digest = sha256(encoded).hexdigest()
                if digest not in seen_items:
                    seen_items.add(digest)
                    items.append({"path": path, "kind": kind, "text": text, "sha256": digest, "bytes": len(encoded)})
        if not items or len(items) > MAX_SELECTIONS:
            raise ValueError("Context must contain between 1 and 32 nonempty items after deduplication.")
        payload = json.dumps(items, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
        if len(payload) > budget:
            raise ValueError("Context exceeds its UTF-8 byte budget. Reduce the selection.")
        return {"items": items, "sha256": sha256(payload).hexdigest(), "bytes": len(payload)}

    def _descend(self, directory, patterns, scanned_entries):
        pending = [directory]
        result = []
        while pending:
            current = pending.pop()
            for path, is_directory, _ in self._directory(current, patterns, scanned_entries):
                if is_directory:
                    pending.append(path)
                else:
                    result.append(path)
                    if len(result) > MAX_SELECTIONS:
                        raise ValueError("Select a smaller directory or individual files.")
        return result
