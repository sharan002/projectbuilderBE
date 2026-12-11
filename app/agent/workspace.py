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


MAX_READ_LINES = 1500
MAX_SEARCH_RESULTS = 80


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
        # path -> exact content Claude already holds in its context (read in full or written by it).
        # A repeated full read of unchanged content returns a short pointer instead of the file again.
        self._known: dict[str, str] = {}
        self.reads_saved = 0

    def tree(self) -> str:
        if not self.files:
            return "(no files yet)"
        lines = [f"{p}  ({len(c.encode('utf-8'))} bytes)" for p, c in sorted(self.files.items())]
        return "\n".join(lines)

    def _get(self, path: str) -> tuple[str, str]:
        p = normalize_path(path)
        if p not in self.files:
            raise WorkspaceError(f"File not found: {p}. Check the project map or use list_files / search_files.")
        return p, self.files[p]

    def read(self, path: str) -> str:
        """Raw content, for harness use (no dedup)."""
        return self._get(path)[1]

    def read_for_agent(self, path: str, start_line: int | None = None, end_line: int | None = None) -> str:
        p, content = self._get(path)
        lines = content.split("\n")
        total = len(lines)
        if start_line is not None or end_line is not None:
            a = max(1, start_line or 1)
            b = min(total, end_line or total)
            if a > b:
                raise WorkspaceError(f"{p} has {total} lines; requested range {a}-{b} is empty.")
            return f"[{p} lines {a}-{b} of {total}]\n" + "\n".join(lines[a - 1 : b])
        if self._known.get(p) == content:
            self.reads_saved += 1
            return (
                f"[{p} is unchanged since you last read or wrote it in this run ({total} lines). "
                "Use the copy already in your context. To view part of it again, pass start_line/end_line.]"
            )
        if total > MAX_READ_LINES:
            return (
                f"[{p} has {total} lines; showing 1-{MAX_READ_LINES}. Use start_line/end_line for the rest.]\n"
                + "\n".join(lines[:MAX_READ_LINES])
            )
        self._known[p] = content
        return content if content else "(empty file)"

    def forget(self, path: str) -> None:
        try:
            self._known.pop(normalize_path(path), None)
        except WorkspaceError:
            pass

    def search(self, pattern: str, path_prefix: str = "", ignore_case: bool = True) -> str:
        flags = re.IGNORECASE if ignore_case else 0
        try:
            rx = re.compile(pattern, flags)
        except re.error:
            rx = re.compile(re.escape(pattern), flags)
        prefix = (path_prefix or "").strip().replace("\\", "/")
        while prefix.startswith("./"):
            prefix = prefix[2:]
        hits: list[str] = []
        files_hit = 0
        for p in sorted(self.files):
            if prefix and not p.startswith(prefix):
                continue
            matched = False
            for i, line in enumerate(self.files[p].split("\n"), 1):
                if rx.search(line):
                    matched = True
                    if len(hits) < MAX_SEARCH_RESULTS:
                        text = line.strip()
                        hits.append(f"{p}:{i}: {text[:200]}{'…' if len(text) > 200 else ''}")
            files_hit += matched
        if not hits:
            return f"No matches for {pattern!r}."
        more = " (results truncated; narrow the pattern or path_prefix)" if len(hits) >= MAX_SEARCH_RESULTS else ""
        return f"{len(hits)} matching line(s) in {files_hit} file(s){more}:\n" + "\n".join(hits)

    async def write(self, path: str, content: str, *, known: bool = True) -> tuple[str, bool]:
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
        if known:
            self._known[p] = content  # Claude wrote it, so it already has the exact content.
        else:
            self._known.pop(p, None)
        if self._on_write:
            await self._on_write(p, content)
        return p, created

    async def edit(self, path: str, old_text: str, new_text: str) -> str:
        return await self.multi_edit(path, [(old_text, new_text)])

    async def multi_edit(self, path: str, edits: list[tuple[str, str]]) -> str:
        """Apply several exact-snippet replacements in order; all or nothing."""
        p, current = self._get(path)
        if not edits:
            raise WorkspaceError("Provide at least one edit.")
        updated = current
        for i, (old_text, new_text) in enumerate(edits, 1):
            label = f"edit {i}" if len(edits) > 1 else "old_text"
            if not old_text:
                raise WorkspaceError(f"{label}: old_text must not be empty. Use write_file to replace a whole file.")
            count = updated.count(old_text)
            if count == 0:
                # Claude's copy of the file is evidently stale: let the next read return it in full.
                self._known.pop(p, None)
                raise WorkspaceError(
                    f"{label}: old_text was not found in {p}. No edits were applied. "
                    "Read the file again and copy the exact text (including whitespace)."
                )
            if count > 1:
                raise WorkspaceError(
                    f"{label}: old_text occurs {count} times in {p}; include more surrounding lines. No edits were applied."
                )
            updated = updated.replace(old_text, new_text, 1)
        # After an edit Claude holds only fragments of the new content, so don't dedup the next read.
        await self.write(p, updated, known=False)
        return p

    async def delete(self, path: str) -> str:
        p = normalize_path(path)
        if p not in self.files:
            raise WorkspaceError(f"File not found: {p}")
        del self.files[p]
        self._known.pop(p, None)
        self.changed.discard(p)
        self.deleted.add(p)
        if self._on_delete:
            await self._on_delete(p)
        return p
