"""Client-side tools the agent uses to read and write project files.

Requests are streamed with `eager_input_streaming` so large file bodies arrive as they
are generated. With that on, the API does not validate tool inputs, so every input is
validated here with pydantic before a tool runs.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError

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

TOOL_DEFINITIONS: list[dict] = [
    _tool("list_files", "List every file in the project with its size in bytes.", {}, []),
    _tool("read_file", "Read the full content of one project file.", {"path": PATH}, ["path"]),
    _tool(
        "write_file",
        "Create a file or overwrite it with the complete new content. Always write the entire file - never partial content or placeholders.",
        {"path": PATH, "content": {"type": "string", "description": "The complete file content."}},
        ["path", "content"],
    ),
    _tool(
        "edit_file",
        "Replace one exact snippet in an existing file. old_text must match the file exactly (whitespace included) and occur exactly once.",
        {
            "path": PATH,
            "old_text": {"type": "string", "description": "Exact existing text to replace."},
            "new_text": {"type": "string", "description": "Replacement text (may be empty to delete)."},
        },
        ["path", "old_text", "new_text"],
    ),
    _tool("delete_file", "Delete a file from the project.", {"path": PATH}, ["path"]),
    _tool(
        "check_project",
        "Run static checks: docker-compose.yml, Dockerfiles and COPY sources, imports vs package.json, Python/JSON/YAML syntax, README. Returns errors and warnings.",
        {},
        [],
    ),
    _tool(
        "finish",
        "Call when the task is fully complete. Re-runs the checks; rejected while errors remain. The summary is shown to the counsellor.",
        {
            "summary": {
                "type": "string",
                "description": "Concise markdown summary: what was built/changed, how to run it, URLs and demo credentials.",
            }
        },
        ["summary"],
    ),
]


class _Empty(BaseModel):
    model_config = {"extra": "forbid"}


class _Path(BaseModel):
    path: str


class _Write(BaseModel):
    path: str
    content: str


class _Edit(BaseModel):
    path: str
    old_text: str
    new_text: str


class _Finish(BaseModel):
    summary: str


INPUT_MODELS: dict[str, type[BaseModel]] = {
    "list_files": _Empty,
    "read_file": _Path,
    "write_file": _Write,
    "edit_file": _Edit,
    "delete_file": _Path,
    "check_project": _Empty,
    "finish": _Finish,
}


@dataclass
class ToolOutcome:
    content: str
    is_error: bool = False
    path: str | None = None
    finished_summary: str | None = None
    detail: str | None = None  # short label for the activity log


def parse_input(name: str, raw: Any) -> BaseModel | ToolOutcome:
    model = INPUT_MODELS.get(name)
    if model is None:
        return ToolOutcome(f"Unknown tool: {name}", is_error=True)
    if not isinstance(raw, dict):
        return ToolOutcome(json.dumps({"INVALID_JSON": json.dumps(raw)}), is_error=True)
    try:
        return model.model_validate(raw)
    except ValidationError as e:
        return ToolOutcome(
            json.dumps({"INVALID_INPUT": json.dumps(raw)[:2000], "errors": e.errors(include_url=False)}, default=str),
            is_error=True,
        )


async def execute_tool(name: str, raw_input: Any, ws: Workspace, checker) -> ToolOutcome:
    """Run one tool call. `checker` is an async callable returning (ok, report_text) for finish/check."""
    parsed = parse_input(name, raw_input)
    if isinstance(parsed, ToolOutcome):
        return parsed
    try:
        if name == "list_files":
            return ToolOutcome(ws.tree(), detail=f"{len(ws.files)} files")
        if name == "read_file":
            content = ws.read(parsed.path)
            return ToolOutcome(content if content else "(empty file)", path=parsed.path)
        if name == "write_file":
            path, created = await ws.write(parsed.path, parsed.content)
            lines = parsed.content.count("\n") + 1
            return ToolOutcome(
                f"{'Created' if created else 'Updated'} {path} ({lines} lines).",
                path=path,
                detail="created" if created else "updated",
            )
        if name == "edit_file":
            path = await ws.edit(parsed.path, parsed.old_text, parsed.new_text)
            return ToolOutcome(f"Edited {path}.", path=path, detail="edited")
        if name == "delete_file":
            path = await ws.delete(parsed.path)
            return ToolOutcome(f"Deleted {path}.", path=path, detail="deleted")
        if name == "check_project":
            ok, report = await checker(final=False)
            return ToolOutcome(report, detail="passed" if ok else "issues found")
        if name == "finish":
            ok, report = await checker(final=True)
            if not ok:
                return ToolOutcome(
                    "Finish rejected - the project still has problems. Fix them, then call finish again.\n\n" + report,
                    is_error=True,
                    detail="rejected",
                )
            return ToolOutcome("Project accepted. Task complete.", finished_summary=parsed.summary, detail="accepted")
    except WorkspaceError as e:
        return ToolOutcome(f"Error: {e}", is_error=True, path=getattr(parsed, "path", None))
    return ToolOutcome(f"Unknown tool: {name}", is_error=True)
