"""Client-side tools the agent uses to inspect and change project files.

Requests are streamed with `eager_input_streaming` so large file bodies arrive as they
are generated. With that on, the API does not validate tool inputs, so every input is
validated here with pydantic before a tool runs.

Tool sets per run mode:
  build / edit : read + write tools, update_todos, check_project, finish
  plan / ask   : read-only tools; the final text answer ends the run
The definitions are module constants in a fixed order so the tools prefix caches well.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from .workspace import Workspace, WorkspaceError


def _tool(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {
        "name": name,
        "description": description,
        "eager_input_streaming": True,
        "input_schema": {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
    }


PATH = {"type": "string", "description": "File path relative to the project root, with forward slashes, e.g. backend/app/main.py"}

T_LIST = _tool("list_files", "List every file in the project with its size in bytes.", {}, [])
T_READ = _tool(
    "read_file",
    "Read one project file. Reading a file you already read or wrote in this run, unchanged, returns a short "
    "pointer instead of the content. Use start_line/end_line to read only part of a large file.",
    {
        "path": PATH,
        "start_line": {"type": "integer", "description": "Optional first line (1-based)."},
        "end_line": {"type": "integer", "description": "Optional last line (inclusive)."},
    },
    ["path"],
)
T_SEARCH = _tool(
    "search_files",
    "Search all project files for a regular expression (case-insensitive by default). Returns matching lines as "
    "path:line: text. Use it to locate code instead of reading many files.",
    {
        "pattern": {"type": "string", "description": "Regular expression or plain text to find."},
        "path_prefix": {"type": "string", "description": "Optional folder or file prefix to limit the search, e.g. frontend/src/"},
        "ignore_case": {"type": "boolean", "description": "Default true."},
    },
    ["pattern"],
)
T_WRITE = _tool(
    "write_file",
    "Create a file or overwrite it with the complete new content. Always write the entire file - never partial "
    "content or placeholders. For small changes to an existing file use edit_file instead.",
    {"path": PATH, "content": {"type": "string", "description": "The complete file content."}},
    ["path", "content"],
)
T_EDIT = _tool(
    "edit_file",
    "Apply one or more exact-snippet replacements to an existing file, in order, all or nothing. Each old_text "
    "must match the current file exactly (whitespace included) and occur exactly once.",
    {
        "path": PATH,
        "edits": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "old_text": {"type": "string", "description": "Exact existing text to replace."},
                    "new_text": {"type": "string", "description": "Replacement text (may be empty to delete)."},
                },
                "required": ["old_text", "new_text"],
                "additionalProperties": False,
            },
        },
    },
    ["path", "edits"],
)
T_DELETE = _tool("delete_file", "Delete a file from the project.", {"path": PATH}, ["path"])
T_TODOS = _tool(
    "update_todos",
    "Record your task list so the counsellor can follow progress. Send the whole list each time; mark exactly one "
    "item in_progress while working. Use it for builds and multi-part changes; skip it for one-step fixes.",
    {
        "todos": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "content": {"type": "string"},
                    "status": {"type": "string", "enum": ["pending", "in_progress", "completed"]},
                },
                "required": ["content", "status"],
                "additionalProperties": False,
            },
        }
    },
    ["todos"],
)
T_CHECK = _tool(
    "check_project",
    "Run static checks: docker-compose.yml, Dockerfiles and COPY sources, JS imports vs package.json, Python "
    "imports vs requirements.txt, Python/JSON/YAML syntax, README. Returns errors and warnings.",
    {},
    [],
)
T_FINISH = _tool(
    "finish",
    "Call when the task is fully complete. Re-runs the checks and verifies the coverage list; rejected while "
    "errors remain. The summary and coverage are shown to the counsellor.",
    {
        "summary": {
            "type": "string",
            "description": "Short markdown summary in plain, non-technical language: what was built or changed, "
            "how to run it, URLs and demo credentials.",
        },
        "coverage": {
            "type": "array",
            "description": "Every requirement from the brief (build) or change request (edit), each mapped to the "
            "existing files that implement it.",
            "items": {
                "type": "object",
                "properties": {
                    "requirement": {"type": "string"},
                    "files": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["requirement", "files"],
                "additionalProperties": False,
            },
        },
        "notes": {
            "type": "string",
            "description": "Architecture notes for whoever makes the next change, at most ~250 words: services and "
            "ports, folder layout, data model, auth, conventions, where key logic lives. Give the full updated notes.",
        },
        "title": {
            "type": "string",
            "description": "Only when asked to name the project: a short, clear project title (2-6 words).",
        },
    },
    ["summary", "coverage", "notes"],
)

READ_ONLY_TOOLS = [T_LIST, T_READ, T_SEARCH]
FULL_TOOLS = [T_LIST, T_READ, T_SEARCH, T_WRITE, T_EDIT, T_DELETE, T_TODOS, T_CHECK, T_FINISH]
# Kept for callers that want every tool definition.
TOOL_DEFINITIONS = FULL_TOOLS


def tools_for_mode(mode: str) -> list[dict]:
    return READ_ONLY_TOOLS if mode in ("plan", "ask") else FULL_TOOLS


# ------------------------------------------------------------------ input models


class _Empty(BaseModel):
    model_config = {"extra": "forbid"}


class _Path(BaseModel):
    path: str


class _Read(BaseModel):
    path: str
    start_line: int | None = Field(default=None, ge=1)
    end_line: int | None = Field(default=None, ge=1)


class _Search(BaseModel):
    pattern: str = Field(min_length=1, max_length=500)
    path_prefix: str = ""
    ignore_case: bool = True


class _Write(BaseModel):
    path: str
    content: str


class _OneEdit(BaseModel):
    old_text: str
    new_text: str


class _Edit(BaseModel):
    path: str
    edits: list[_OneEdit] = Field(min_length=1)


class _Todo(BaseModel):
    content: str
    status: Literal["pending", "in_progress", "completed"]


class _Todos(BaseModel):
    todos: list[_Todo]


class _Coverage(BaseModel):
    requirement: str
    files: list[str]


class _Finish(BaseModel):
    summary: str
    coverage: list[_Coverage] = Field(default_factory=list)
    notes: str = ""
    title: str = ""


INPUT_MODELS: dict[str, type[BaseModel]] = {
    "list_files": _Empty,
    "read_file": _Read,
    "search_files": _Search,
    "write_file": _Write,
    "edit_file": _Edit,
    "delete_file": _Path,
    "update_todos": _Todos,
    "check_project": _Empty,
    "finish": _Finish,
}
WRITE_TOOL_NAMES = {"write_file", "edit_file", "delete_file"}


@dataclass
class ToolOutcome:
    content: str
    is_error: bool = False
    path: str | None = None
    detail: str | None = None  # short label for the activity log
    finished: dict | None = None  # {"summary", "coverage", "notes"} when finish is accepted
    todos: list[dict] | None = None
    extra: dict = field(default_factory=dict)


def parse_input(name: str, raw: Any, allowed: set[str] | None = None) -> BaseModel | ToolOutcome:
    model = INPUT_MODELS.get(name)
    if model is None or (allowed is not None and name not in allowed):
        return ToolOutcome(f"Tool {name!r} is not available in this mode.", is_error=True)
    if not isinstance(raw, dict):
        return ToolOutcome(json.dumps({"INVALID_JSON": json.dumps(raw)}), is_error=True)
    try:
        return model.model_validate(raw)
    except ValidationError as e:
        return ToolOutcome(
            json.dumps({"INVALID_INPUT": json.dumps(raw)[:2000], "errors": e.errors(include_url=False)}, default=str),
            is_error=True,
        )


def check_coverage(coverage: list[_Coverage], ws: Workspace) -> list[str]:
    """Problems with the coverage list: empty, or pointing at files that don't exist or are empty."""
    if not coverage:
        return ["coverage is empty: list each requirement and the files that implement it."]
    problems = []
    for item in coverage:
        if not item.files:
            problems.append(f"{item.requirement!r}: no files listed.")
            continue
        for f in item.files:
            p = f.strip().replace("\\", "/").removeprefix("./")
            if p not in ws.files:
                problems.append(f"{item.requirement!r}: file {f!r} does not exist.")
            elif not ws.files[p].strip():
                problems.append(f"{item.requirement!r}: file {f!r} is empty.")
    return problems


async def execute_tool(name: str, raw_input: Any, ws: Workspace, checker, mode: str = "build") -> ToolOutcome:
    """Run one tool call. `checker` is an async callable returning (ok, report_text) for finish/check."""
    allowed = {t["name"] for t in tools_for_mode(mode)}
    parsed = parse_input(name, raw_input, allowed)
    if isinstance(parsed, ToolOutcome):
        return parsed
    try:
        if name == "list_files":
            return ToolOutcome(ws.tree(), detail=f"{len(ws.files)} files")
        if name == "read_file":
            before = ws.reads_saved
            text = ws.read_for_agent(parsed.path, parsed.start_line, parsed.end_line)
            ranged = parsed.start_line is not None or parsed.end_line is not None
            detail = "cached" if ws.reads_saved > before else ("range" if ranged else None)
            return ToolOutcome(text, path=parsed.path, detail=detail)
        if name == "search_files":
            text = ws.search(parsed.pattern, parsed.path_prefix, parsed.ignore_case)
            return ToolOutcome(text, detail=parsed.pattern[:60])
        if name == "write_file":
            path, created = await ws.write(parsed.path, parsed.content)
            lines = parsed.content.count("\n") + 1
            return ToolOutcome(
                f"{'Created' if created else 'Updated'} {path} ({lines} lines).",
                path=path,
                detail="created" if created else "updated",
            )
        if name == "edit_file":
            path = await ws.multi_edit(parsed.path, [(e.old_text, e.new_text) for e in parsed.edits])
            n = len(parsed.edits)
            return ToolOutcome(f"Edited {path} ({n} change{'s' if n > 1 else ''}).", path=path, detail="edited")
        if name == "delete_file":
            path = await ws.delete(parsed.path)
            return ToolOutcome(f"Deleted {path}.", path=path, detail="deleted")
        if name == "update_todos":
            todos = [t.model_dump() for t in parsed.todos]
            done = sum(t["status"] == "completed" for t in todos)
            return ToolOutcome(f"Todo list saved ({done}/{len(todos)} done).", todos=todos, detail=f"{done}/{len(todos)}")
        if name == "check_project":
            ok, report = await checker(final=False)
            return ToolOutcome(report, detail="passed" if ok else "issues found")
        if name == "finish":
            ok, report = await checker(final=True)
            coverage_problems = check_coverage(parsed.coverage, ws)
            if not ok or coverage_problems:
                msg = "Finish rejected - fix these problems, then call finish again.\n\n"
                if not ok:
                    msg += report + "\n\n"
                if coverage_problems:
                    msg += "Coverage problems:\n" + "\n".join(f"  - {p}" for p in coverage_problems)
                return ToolOutcome(msg.strip(), is_error=True, detail="rejected")
            return ToolOutcome(
                "Project accepted. Task complete.",
                detail="accepted",
                finished={
                    "summary": parsed.summary,
                    "coverage": [c.model_dump() for c in parsed.coverage],
                    "notes": parsed.notes.strip()[:6000],
                    "title": parsed.title.strip()[:80],
                },
            )
    except WorkspaceError as e:
        return ToolOutcome(f"Error: {e}", is_error=True, path=getattr(parsed, "path", None))
    return ToolOutcome(f"Unknown tool: {name}", is_error=True)
