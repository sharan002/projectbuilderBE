"""The agent harness: drives Claude in a tool-use loop until the project passes its checks.

Loop outline (one "run" = one build or one change request):
  1. Load the project's files into a Workspace and send Claude the brief / change request.
  2. Stream each turn, execute the file tools it calls, send the results back.
  3. If Claude stops without calling `finish`, nudge it to continue (bounded).
  4. `finish` is accepted only when the static checks (and the optional docker build) pass.
  5. On success, snapshot the files as a new version (stored ZIP).

The conversation is append-only: each assistant turn is appended exactly as returned
(thinking blocks included) and every nudge is a new user message.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timezone

import anthropic
from bson import Binary
from pymongo import ReturnDocument

from ..config import get_settings
from ..db import get_db
from ..services.zipper import build_zip, slugify
from .docker_check import compose_build, docker_available
from .events import EventEmitter
from .prompts import NUDGE_NO_FINISH, NUDGE_TRUNCATED, SYSTEM_PROMPT, build_initial_message
from .tools import TOOL_DEFINITIONS, execute_tool
from .validator import validate
from .workspace import Workspace

log = logging.getLogger("agent")
MAX_ZIP_BYTES_IN_DB = 15 * 1024 * 1024


def now() -> datetime:
    return datetime.now(timezone.utc)


class RunFailed(Exception):
    pass


class RunManager:
    def __init__(self):
        self.tasks: dict[str, asyncio.Task] = {}
        self._client: anthropic.AsyncAnthropic | None = None

    @property
    def client(self) -> anthropic.AsyncAnthropic:
        if self._client is None:
            # Long agent turns are streamed; generous timeout for slow networks.
            self._client = anthropic.AsyncAnthropic(timeout=900.0, max_retries=3)
        return self._client

    # ------------------------------------------------------------------ lifecycle

    async def recover_after_restart(self) -> None:
        db = get_db()
        await db.runs.update_many(
            {"status": "running"},
            {"$set": {"status": "failed", "error": "Server restarted while the run was in progress.", "finished_at": now()}},
        )
        await db.projects.update_many({"active_run_id": {"$ne": None}}, {"$set": {"active_run_id": None, "status": "failed"}})

    async def start(self, project: dict, kind: str, instruction: str) -> dict:
        db = get_db()
        run_id = uuid.uuid4().hex
        claimed = await db.projects.find_one_and_update(
            {"_id": project["_id"], "active_run_id": None},
            {"$set": {"active_run_id": run_id, "status": "building", "updated_at": now()}},
        )
        if claimed is None:
            raise RuntimeError("A run is already in progress for this project.")

        run = {
            "_id": run_id,
            "project_id": project["_id"],
            "kind": kind,
            "instruction": instruction,
            "status": "running",
            "started_at": now(),
            "finished_at": None,
            "summary": None,
            "error": None,
            "version": None,
            "turns": 0,
            "usage": {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
        }
        await db.runs.insert_one(run)
        label = instruction.strip() if instruction.strip() else f"Build the project: {project['title']}"
        await db.messages.insert_one(
            {"_id": uuid.uuid4().hex, "project_id": project["_id"], "role": "user", "content": label,
             "run_id": run_id, "kind": kind, "created_at": now()}
        )
        self.tasks[run_id] = asyncio.create_task(self._run(run_id, project["_id"], kind, instruction))
        return run

    async def cancel(self, run_id: str) -> bool:
        task = self.tasks.get(run_id)
        if task and not task.done():
            task.cancel()
            return True
        return False

    async def cancel_project(self, project_id: str) -> None:
        db = get_db()
        async for r in db.runs.find({"project_id": project_id, "status": "running"}, {"_id": 1}):
            await self.cancel(r["_id"])

    # ------------------------------------------------------------------ the run

    async def _run(self, run_id: str, project_id: str, kind: str, instruction: str) -> None:
        db = get_db()
        emitter = EventEmitter(db, run_id)
        status, summary, error, version = "failed", None, None, None
        try:
            summary, version = await self._agent_loop(run_id, project_id, kind, instruction, emitter)
            status = "succeeded"
        except asyncio.CancelledError:
            status, error = "cancelled", "Run cancelled."
        except RunFailed as e:
            error = str(e)
        except anthropic.AuthenticationError:
            error = "Claude API authentication failed. Check ANTHROPIC_API_KEY in your .env file."
        except anthropic.PermissionDeniedError as e:
            error = f"Claude API permission denied: {e.message}"
        except anthropic.NotFoundError as e:
            error = f"Claude API: model or endpoint not found ({e.message}). Check CLAUDE_MODEL."
        except anthropic.RateLimitError:
            error = "Claude API rate limit reached (after retries). Wait a minute and use Retry."
        except anthropic.BadRequestError as e:
            error = f"Claude API rejected the request: {e.message}"
        except anthropic.APIStatusError as e:
            error = f"Claude API error {e.status_code}: {e.message}"
        except anthropic.APIConnectionError:
            error = "Could not reach the Claude API. Check the server's internet connection."
        except anthropic.AnthropicError as e:
            error = f"Claude client error: {e}"
        except Exception as e:  # noqa: BLE001 - surface anything unexpected to the UI
            log.exception("run %s crashed", run_id)
            error = f"Internal error: {e}"

        try:
            await emitter.emit("done", status=status, error=error, summary=summary, version=version)
            await db.runs.update_one(
                {"_id": run_id},
                {"$set": {"status": status, "summary": summary, "error": error, "version": version, "finished_at": now()}},
            )
            project_status = "ready" if status == "succeeded" else ("failed" if status == "failed" else "cancelled")
            await db.projects.update_one(
                {"_id": project_id},
                {"$set": {"active_run_id": None, "status": project_status, "updated_at": now(),
                          "last_error": error if status != "succeeded" else None}},
            )
            await db.messages.insert_one(
                {"_id": uuid.uuid4().hex, "project_id": project_id, "run_id": run_id, "created_at": now(),
                 "role": "assistant" if status == "succeeded" else "error",
                 "content": summary if status == "succeeded" else error, "version": version}
            )
        finally:
            self.tasks.pop(run_id, None)

    async def _agent_loop(self, run_id, project_id, kind, instruction, emitter: EventEmitter):
        s = get_settings()
        db = get_db()
        project = await db.projects.find_one({"_id": project_id})
        if project is None:
            raise RunFailed("Project not found.")

        files = {f["path"]: f["content"] async for f in db.files.find({"project_id": project_id})}

        async def on_write(path: str, content: str) -> None:
            await db.files.update_one(
                {"project_id": project_id, "path": path},
                {"$set": {"content": content, "size": len(content.encode("utf-8")), "updated_at": now()}},
                upsert=True,
            )

        async def on_delete(path: str) -> None:
            await db.files.delete_one({"project_id": project_id, "path": path})

        ws = Workspace(files, on_write=on_write, on_delete=on_delete)

        history = []
        async for r in db.runs.find({"project_id": project_id, "status": "succeeded"}).sort("started_at", -1).limit(8):
            history.append(f"v{r.get('version')}: {(r.get('instruction') or 'initial build')[:300]}")
        history.reverse()

        async def checker(final: bool):
            report = validate(ws.files)
            text, ok = report.render(), report.ok
            if final and ok and s.enable_docker_build_check:
                if docker_available():
                    await emitter.emit("status", text="Running `docker compose build` on the project...")
                    ok, build_text = await compose_build(ws.files, s.docker_build_timeout_seconds)
                    text += "\n\n" + build_text
                else:
                    text += "\n\n(Docker build check is enabled but Docker is not reachable; skipped.)"
            await emitter.emit("check", ok=ok, final=final, report=text[:6000],
                               errors=len(report.errors), warnings=len(report.warnings))
            return ok, text

        messages: list[dict] = [
            {"role": "user", "content": build_initial_message(project, ws.tree(), instruction, kind, history)}
        ]

        params: dict = {
            "model": s.claude_model,
            "max_tokens": s.claude_max_tokens,
            "system": SYSTEM_PROMPT,
            "tools": TOOL_DEFINITIONS,
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": s.claude_effort},
            # Automatic prompt caching: the system prompt, tools and the growing history are reused every turn.
            "cache_control": {"type": "ephemeral"},
        }
        if s.claude_use_fallbacks:
            params["betas"] = ["server-side-fallback-2026-07-01"]
            params["fallbacks"] = "default"

        await emitter.emit("status", text=f"Started {'build' if kind == 'build' else 'change'} with {s.claude_model}.")
        usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
        nudges = 0
        json_retries = 0

        for turn in range(1, s.max_agent_turns + 1):
            await db.runs.update_one({"_id": run_id}, {"$set": {"turns": turn}})
            announced: set[str] = set()
            try:
                async with self.client.beta.messages.stream(messages=messages, **params) as stream:
                    async for event in stream:
                        await self._relay_event(event, emitter, announced)
                    response = await stream.get_final_message()
                await emitter.end_block()
                json_retries = 0
            except ValueError:
                # Tool-input JSON the SDK could not parse at all: no tool_use id to answer, so re-issue the turn.
                await emitter.end_block()
                json_retries += 1
                if json_retries > 2:
                    raise RunFailed("Claude repeatedly produced unparseable tool input.")
                await emitter.emit("status", text="Received malformed tool input; retrying the turn.")
                continue

            for k in usage:
                usage[k] += getattr(response.usage, k, 0) or 0
            await db.runs.update_one({"_id": run_id}, {"$set": {"usage": usage}})
            await emitter.emit("usage", **usage, turn=turn)

            if response.stop_reason == "refusal":
                details = getattr(response, "stop_details", None)
                why = getattr(details, "explanation", None) or "no details"
                raise RunFailed(f"Claude declined this request ({why}). Rephrase the project description or change request.")

            messages.append({"role": "assistant", "content": response.content})

            if response.stop_reason == "pause_turn":
                continue

            tool_uses = [b for b in response.content if b.type == "tool_use"]

            if response.stop_reason == "max_tokens":
                # A truncated tool input can still parse as a (wrong) partial object: never run it.
                await emitter.emit("status", text="Output limit reached mid-response; asking Claude to continue in smaller pieces.")
                if tool_uses:
                    messages.append({"role": "user", "content": [
                        {"type": "tool_result", "tool_use_id": tu.id, "is_error": True,
                         "content": "Not executed: the response was cut off at the output limit."}
                        for tu in tool_uses
                    ] + [{"type": "text", "text": NUDGE_TRUNCATED}]})
                else:
                    messages.append({"role": "user", "content": NUDGE_TRUNCATED})
                continue

            if not tool_uses:
                nudges += 1
                if nudges > s.max_finish_nudges:
                    raise RunFailed("Claude stopped repeatedly without completing the project. Use Retry to continue.")
                await emitter.emit("status", text="Claude paused before finishing; asking it to continue.")
                messages.append({"role": "user", "content": NUDGE_NO_FINISH})
                continue

            results = []
            finished_summary = None
            for tu in tool_uses:
                outcome = await execute_tool(tu.name, tu.input, ws, checker)
                await emitter.emit("tool", name=tu.name, path=outcome.path, ok=not outcome.is_error,
                                   detail=outcome.detail, error=outcome.content[:600] if outcome.is_error else None)
                if outcome.path and not outcome.is_error and tu.name in ("write_file", "edit_file", "delete_file"):
                    await emitter.emit("file", path=outcome.path, action=outcome.detail)
                result = {"type": "tool_result", "tool_use_id": tu.id, "content": outcome.content}
                if outcome.is_error:
                    result["is_error"] = True
                results.append(result)
                if outcome.finished_summary is not None:
                    finished_summary = outcome.finished_summary
            messages.append({"role": "user", "content": results})

            if finished_summary is not None:
                version = await self._snapshot(project_id, run_id, ws.files, finished_summary, project)
                return finished_summary, version

        raise RunFailed(f"Reached the limit of {s.max_agent_turns} turns before finishing. Use Retry to continue.")

    async def _relay_event(self, event, emitter: EventEmitter, announced: set[str]) -> None:
        etype = event.type
        if etype == "text":
            await emitter.stream_text("text", event.text)
        elif etype == "thinking":
            await emitter.stream_text("thinking", event.thinking)
        elif etype == "content_block_start" and getattr(event.content_block, "type", None) == "tool_use":
            await emitter.end_block()
        elif etype == "input_json":
            # Announce the file being written as soon as its path has streamed in.
            # The path is complete once a later key ("content"/"old_text") has started streaming.
            snap = event.snapshot
            if isinstance(snap, dict) and ("content" in snap or "old_text" in snap):
                path = snap.get("path")
                if isinstance(path, str) and path not in announced:
                    announced.add(path)
                    await emitter.emit("writing", path=path)
        elif etype == "content_block_stop":
            await emitter.end_block()

    async def _snapshot(self, project_id: str, run_id: str, files: dict[str, str], summary: str, project: dict) -> int:
        db = get_db()
        updated = await db.projects.find_one_and_update(
            {"_id": project_id}, {"$inc": {"current_version": 1}}, return_document=ReturnDocument.AFTER
        )
        version = updated["current_version"]
        data = build_zip(files, slugify(project["title"]))
        doc = {
            "project_id": project_id,
            "version": version,
            "run_id": run_id,
            "summary": summary,
            "created_at": now(),
            "file_count": len(files),
            "size": len(data),
            "zip": Binary(data) if len(data) <= MAX_ZIP_BYTES_IN_DB else None,
        }
        await db.versions.insert_one(doc)
        await db.projects.update_one(
            {"_id": project_id},
            {"$set": {"file_count": len(files), "last_summary": summary, "dirty": False}},
        )
        return version


manager = RunManager()
