"""In-memory view of a project's files that the agent edits.

Paths are untrusted model output, so every path is normalised and confined to the
project root before it is used. Changes are mirrored to MongoDB through the async
callbacks so the UI sees files appear while the agent is still working.
"""

from __future__ import annotations

import posixpath
import re
from typing import Awaitable, Callable

MAX_FILE_BYTES = 512 * 1024
MAX_FILES = 600
_DRIVE = re.compile(r"^[a-zA-Z]:")
_FORBIDDEN_PARTS = {".git", "node_modules", "__pycache__", ".venv", "venv"}


class WorkspaceError(Exception):
    pass


def normalize_path(path: str) -> str:
    if not isinstance(path, str) or not path.strip():
        raise WorkspaceError("Path must be a non-empty string.")
    p = path.strip().replace("\\", "/")
    if p.startswith("/") or _DRIVE.match(p):
        raise WorkspaceError(f"Path must be relative to the project root: {path!r}")
    while p.startswith("./"):
        p = p[2:]
    norm = posixpath.normpath(p)
    if norm in (".", "") or norm.startswith("../") or norm == "..":
        raise WorkspaceError(f"Path escapes the project root: {path!r}")
    parts = norm.split("/")
    if any(part in _FORBIDDEN_PARTS for part in parts):
        raise WorkspaceError(f"Generated/dependency folders are not allowed in the source tree: {path!r}")
    if len(norm) > 240:
        raise WorkspaceError("Path is too long.")
    return norm


class Workspace:
    def __init__(
        self,
        files: dict[str, str],
        on_write: Callable[[str, str], Awaitable[None]] | None = None,
        on_delete: Callable[[str], Awaitable[None]] | None = None,
    ):
        self.files: dict[str, str] = dict(files)
        self._on_write = on_write
        self._on_delete = on_delete
        self.changed: set[str] = set()
        self.deleted: set[str] = set()

    def tree(self) -> str:
        if not self.files:
            return "(no files yet)"
        lines = [f"{p}  ({len(c.encode('utf-8'))} bytes)" for p, c in sorted(self.files.items())]
        return "\n".join(lines)

    def read(self, path: str) -> str:
        p = normalize_path(path)
        if p not in self.files:
            raise WorkspaceError(f"File not found: {p}. Use list_files to see existing files.")
        return self.files[p]

    async def write(self, path: str, content: str) -> tuple[str, bool]:
        p = normalize_path(path)
        if len(content.encode("utf-8")) > MAX_FILE_BYTES:
            raise WorkspaceError(f"File is larger than {MAX_FILE_BYTES // 1024} KB; split it into smaller modules.")
        created = p not in self.files
        if created and len(self.files) >= MAX_FILES:
            raise WorkspaceError(f"Project file limit ({MAX_FILES}) reached.")
        # Shell scripts and Dockerfiles must use LF line endings to run inside Linux containers.
        content = content.replace("\r\n", "\n")
        self.files[p] = content
        self.changed.add(p)
        self.deleted.discard(p)
        if self._on_write:
            await self._on_write(p, content)
        return p, created

    async def edit(self, path: str, old_text: str, new_text: str) -> str:
        p = normalize_path(path)
        current = self.read(p)
        if not old_text:
            raise WorkspaceError("old_text must not be empty. Use write_file to replace a whole file.")
        count = current.count(old_text)
        if count == 0:
            raise WorkspaceError(
                f"old_text was not found in {p}. Read the file again and copy the exact text (including whitespace)."
            )
        if count > 1:
            raise WorkspaceError(f"old_text occurs {count} times in {p}; include more surrounding lines so it is unique.")
        await self.write(p, current.replace(old_text, new_text, 1))
        return p

    async def delete(self, path: str) -> str:
        p = normalize_path(path)
        if p not in self.files:
            raise WorkspaceError(f"File not found: {p}")
        del self.files[p]
        self.changed.discard(p)
        self.deleted.add(p)
        if self._on_delete:
            await self._on_delete(p)
        return p
