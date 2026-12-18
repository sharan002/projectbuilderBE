"""The agent harness: drives Claude in a tool-use loop until the project passes its checks.

Run modes:
  build - write a project from the brief (or continue an interrupted build)
  edit  - apply a change request to an existing project
  plan  - read-only; returns an implementation plan for the counsellor to approve
  ask   - read-only; answers a question about the project

Loop outline:
  1. Load the files into a Workspace. Change/plan/ask runs start from a cached project map and
     the architecture notes saved by earlier runs, so Claude rarely needs to explore.
  2. Stream each turn, execute the client tools it calls, send the results back. Server tools
     (web search/fetch, MCP connectors) run on Anthropic's side and are only relayed to the log.
  3. If Claude stops without calling `finish`, nudge it to continue (bounded).
  4. `finish` is accepted only when the static checks (and the optional docker build) pass and
     every requirement in its coverage list maps to files that exist.
  5. On success, snapshot the files as a new version (stored ZIP) and save the notes.

The conversation is append-only: each assistant turn is appended exactly as returned
(thinking blocks included) and every nudge is a new user message. That keeps the prompt
cache valid turn after turn and satisfies the thinking-history check.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import uuid
from datetime import datetime, timezone

import anthropic
from bson import Binary
from pymongo import ReturnDocument

from ..config import FALLBACK_MODELS, PRICING, WEB_SEARCH_USD_PER_REQUEST, get_settings
from ..db import get_db
from ..services.zipper import build_zip, slugify
from .docker_check import compose_build, docker_available
from .events import EventEmitter
from .project_index import project_map
from .prompts import NUDGE_EMPTY_ANSWER, NUDGE_NO_FINISH, NUDGE_TRUNCATED, SYSTEM_PROMPT, build_initial_message
from .tools import WRITE_TOOL_NAMES, execute_tool, tools_for_mode
from .validator import validate
from .workspace import Workspace

log = logging.getLogger("agent")
MAX_ZIP_BYTES_IN_DB = 15 * 1024 * 1024
# chat: Claude decides whether the message needs a change (new version) or just a reply.
RUN_MODES = ("chat", "build", "edit", "plan", "ask")
READ_ONLY_MODES = ("plan", "ask")


def now() -> datetime:
    return datetime.now(timezone.utc)


def empty_usage() -> dict:
    return {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
        "cache_write_1h_tokens": 0,
        "web_search_requests": 0,
        "web_fetch_requests": 0,
    }


def estimate_cost(model: str, u: dict) -> float | None:
    """Approximate USD cost of a run from its token usage (list prices in config.PRICING)."""
    price = PRICING.get(model)
    if not price:
        return None
    inp, out, read = price
    w1h = u.get("cache_write_1h_tokens", 0)
    w5m = max(0, u.get("cache_creation_input_tokens", 0) - w1h)
    usd = (
        u.get("input_tokens", 0) * inp
        + u.get("output_tokens", 0) * out
        + u.get("cache_read_input_tokens", 0) * read
        + w5m * inp * 1.25
        + w1h * inp * 2
    ) / 1_000_000
    usd += u.get("web_search_requests", 0) * WEB_SEARCH_USD_PER_REQUEST
    return round(usd, 4)


def add_usage(total: dict, usage) -> None:
    for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
        total[k] += getattr(usage, k, 0) or 0
    cc = getattr(usage, "cache_creation", None)
    total["cache_write_1h_tokens"] += getattr(cc, "ephemeral_1h_input_tokens", 0) or 0
    stu = getattr(usage, "server_tool_use", None)
    total["web_search_requests"] += getattr(stu, "web_search_requests", 0) or 0
    total["web_fetch_requests"] += getattr(stu, "web_fetch_requests", 0) or 0


class RunFailed(Exception):
    pass


class RunManager:
    def __init__(self):
        self.tasks: dict[str, asyncio.Task] = {}
        self._client: anthropic.AsyncAnthropic | None = None
        # Called as hook(project_id, run_id, status, version) after every run (the student portal uses it).
        self.finish_hooks: list = []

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

    async def start(self, project: dict, mode: str, instruction: str, options: dict | None = None) -> dict:
        """Start a run. options: model, effort, web, mcp, approved_plan, attachment_ids."""
        if mode not in RUN_MODES:
            raise ValueError(f"Unknown run mode: {mode}")
        s = get_settings()
        opts = options or {}
        model = opts.get("model") or s.claude_model
        if model not in s.model_choices():
            raise ValueError(f"Model {model!r} is not enabled. Allowed: {', '.join(s.model_choices())}")
        effort = opts.get("effort") or s.default_effort(mode)
        web = bool(opts.get("web")) and s.allow_web_tools
        mcp = bool(opts.get("mcp")) and bool(s.mcp_server_list())
        approved_plan = (opts.get("approved_plan") or "").strip()
        attachment_ids = list(dict.fromkeys(opts.get("attachment_ids") or []))[: s.max_attachments_per_run]

        db = get_db()
        run_id = uuid.uuid4().hex
        claimed = await db.projects.find_one_and_update(
            {"_id": project["_id"], "active_run_id": None},
            {"$set": {"active_run_id": run_id, "status": "building", "updated_at": now()}},
        )
        if claimed is None:
            raise RuntimeError("A run is already in progress for this project.")

        attachments = []
        if attachment_ids:
            await db.attachments.update_many(
                {"_id": {"$in": attachment_ids}, "project_id": project["_id"], "run_id": None, "scope": "message"},
                {"$set": {"run_id": run_id}},
            )
            attachments = [
                {"id": a["_id"], "name": a["name"], "media_type": a["media_type"]}
                async for a in db.attachments.find({"_id": {"$in": attachment_ids}, "run_id": run_id}, {"data": 0})
            ]

        run = {
            "_id": run_id,
            "project_id": project["_id"],
            "kind": mode,
            "instruction": instruction,
            "approved_plan": approved_plan,
            "model": model,
            "effort": effort,
            "web": web,
            "mcp": mcp,
            "attachment_ids": [a["id"] for a in attachments],
            "prev_status": claimed.get("status"),
            "status": "running",
            "started_at": now(),
            "finished_at": None,
            "summary": None,
            "result_text": None,
            "coverage": None,
            "todos": [],
            "error": None,
            "version": None,
            "turns": 0,
            "usage": empty_usage(),
            "cost_usd": None,
        }
        await db.runs.insert_one(run)

        text = instruction.strip()
        if mode == "build":
            label = text or f"Build the project: {project['title']}"
            if approved_plan:
                label = "Build from the approved plan" + (f"\n\n{text}" if text else "")
        elif mode == "edit" and approved_plan:
            label = (text or "Apply the approved plan") + "\n\n(using the approved plan)"
        elif mode == "plan":
            label = text or f"Plan the project: {project['title']}"
        else:
            label = text
        await db.messages.insert_one(
            {"_id": uuid.uuid4().hex, "project_id": project["_id"], "role": "user", "content": label,
             "run_id": run_id, "kind": mode, "attachments": attachments, "created_at": now()}
        )
        self.tasks[run_id] = asyncio.create_task(self._run(run_id, project["_id"], mode))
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

    async def _run(self, run_id: str, project_id: str, mode: str) -> None:
        db = get_db()
        emitter = EventEmitter(db, run_id)
        status, result, error = "failed", None, None
        try:
            result = await self._agent_loop(run_id, project_id, mode, emitter)
            status = "succeeded"
        except asyncio.CancelledError:
            status, error = "cancelled", "Run cancelled."
        except RunFailed as e:
            error = str(e)
        except anthropic.AuthenticationError:
            error = "Build service authentication failed. Check ANTHROPIC_API_KEY in your .env file."
        except anthropic.PermissionDeniedError as e:
            error = f"Build service permission denied: {e.message}"
        except anthropic.NotFoundError as e:
            error = f"Build service: model or endpoint not found ({e.message}). Check CLAUDE_MODEL."
        except anthropic.RateLimitError:
            error = "Build service rate limit reached (after retries). Wait a minute and use Retry."
        except anthropic.BadRequestError as e:
            error = f"Build service rejected the request: {e.message}"
        except anthropic.APIStatusError as e:
            error = f"Build service error {e.status_code}: {e.message}"
        except anthropic.APIConnectionError:
            error = "Could not reach the build service. Check the server's internet connection."
        except anthropic.AnthropicError as e:
            error = f"Build service client error: {e}"
        except Exception as e:  # noqa: BLE001 - surface anything unexpected to the UI
            log.exception("run %s crashed", run_id)
            error = f"Internal error: {e}"

        result = result or {}
        summary, version = result.get("summary"), result.get("version")
        try:
            await emitter.emit("done", status=status, error=error, summary=summary, version=version, mode=mode)
            await db.runs.update_one(
                {"_id": run_id},
                {"$set": {"status": status, "summary": summary, "error": error, "version": version,
                          "result_text": result.get("text"), "coverage": result.get("coverage"),
                          "finished_at": now()}},
            )
            no_change = mode in READ_ONLY_MODES or bool(result.get("answered"))
            if no_change:
                # Replies, plans and questions don't touch the files, so the project keeps its previous status.
                run = await db.runs.find_one({"_id": run_id}, {"prev_status": 1})
                prev = (run or {}).get("prev_status") or "new"
                project_status = "ready" if prev == "building" else prev
                last_error = None
            else:
                project_status = "ready" if status == "succeeded" else ("failed" if status == "failed" else "cancelled")
                last_error = error if status != "succeeded" else None
            update = {"active_run_id": None, "status": project_status, "updated_at": now()}
            if not no_change or status != "succeeded":
                update["last_error"] = last_error
            await db.projects.update_one({"_id": project_id}, {"$set": update})

            if status == "succeeded":
                role = "plan" if mode == "plan" else ("answer" if no_change else "assistant")
                content = result.get("text") if no_change else summary
            else:
                role, content = "error", error
            await db.messages.insert_one(
                {"_id": uuid.uuid4().hex, "project_id": project_id, "run_id": run_id, "created_at": now(),
                 "role": role, "content": content, "version": version, "kind": mode,
                 "coverage": result.get("coverage")}
            )
            for hook in self.finish_hooks:
                try:
                    await hook(project_id, run_id, status, version)
                except Exception:  # noqa: BLE001 - a hook must never break the run bookkeeping
                    log.exception("finish hook failed for run %s", run_id)
        finally:
            self.tasks.pop(run_id, None)

    async def _recent_conversation(self, project_id: str, run_id: str, limit: int = 8) -> list[str]:
        """The last few chat messages (shortened), so follow-ups like "yes, do that" make sense."""
        db = get_db()
        rows = [m async for m in db.messages.find(
            {"project_id": project_id, "run_id": {"$ne": run_id}}, {"role": 1, "content": 1, "version": 1}
        ).sort("created_at", -1).limit(limit)]
        out = []
        for m in reversed(rows):
            text = " ".join((m.get("content") or "").split())
            if len(text) > 700:
                text = text[:700] + "…"
            who = {"user": "Counsellor", "error": "System (run failed)"}.get(m.get("role"), "AI")
            if m.get("version"):
                who += f" (created v{m['version']})"
            out.append(f"{who}: {text}")
        return out

    async def _attachment_blocks(self, project_id: str, run: dict, include_project_level: bool) -> tuple[list, list[str]]:
        """Content blocks for the counsellor's attachments (images, PDFs, text files)."""
        db = get_db()
        s = get_settings()
        query: list[dict] = []
        if run.get("attachment_ids"):
            query.append({"_id": {"$in": run["attachment_ids"]}})
        if include_project_level:
            query.append({"project_id": project_id, "scope": "project"})
        if not query:
            return [], []
        blocks, names = [], []
        cursor = db.attachments.find({"$or": query}).sort("created_at", 1).limit(s.max_attachments_per_run)
        async for a in cursor:
            data: bytes = bytes(a["data"])
            mt = a["media_type"]
            name = a["name"]
            if mt.startswith("image/"):
                blocks.append({"type": "image", "source": {"type": "base64", "media_type": mt,
                                                           "data": base64.standard_b64encode(data).decode()}})
            elif mt == "application/pdf":
                blocks.append({"type": "document", "title": name,
                               "source": {"type": "base64", "media_type": mt,
                                          "data": base64.standard_b64encode(data).decode()}})
            else:
                blocks.append({"type": "document", "title": name,
                               "source": {"type": "text", "media_type": "text/plain",
                                          "data": data.decode("utf-8", errors="replace")}})
            names.append(name)
        return blocks, names

    def _build_params(self, run: dict, mode: str) -> dict:
        s = get_settings()
        ttl = s.cache_ttl(mode)
        cache = {"type": "ephemeral"} if ttl == "5m" else {"type": "ephemeral", "ttl": "1h"}
        tools: list[dict] = list(tools_for_mode(mode))
        if run.get("web"):
            tools.append({"type": "web_search_20260318", "name": "web_search", "max_uses": s.web_search_max_uses})
            tools.append({"type": "web_fetch_20260318", "name": "web_fetch", "max_uses": s.web_fetch_max_uses})
        betas: list[str] = []
        params: dict = {
            "model": run["model"],
            "max_tokens": s.claude_max_tokens,
            # Explicit breakpoint on the static system prompt: reused across runs and modes.
            "system": [{"type": "text", "text": SYSTEM_PROMPT, "cache_control": cache}],
            "tools": tools,
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": run["effort"]},
            # Automatic caching for the growing conversation: every turn re-reads the history from cache.
            "cache_control": cache,
        }
        if run.get("mcp"):
            servers = []
            for srv in s.mcp_server_list():
                definition = {"type": "url", "url": srv["url"], "name": srv["name"]}
                if srv.get("authorization_token"):
                    definition["authorization_token"] = srv["authorization_token"]
                servers.append(definition)
                toolset: dict = {"type": "mcp_toolset", "mcp_server_name": srv["name"]}
                allowed = srv.get("allowed_tools")
                if isinstance(allowed, list) and allowed:
                    toolset["default_config"] = {"enabled": False}
                    toolset["configs"] = {name: {"enabled": True} for name in allowed}
                tools.append(toolset)
            if servers:
                params["mcp_servers"] = servers
                betas.append("mcp-client-2025-11-20")
        if s.claude_use_fallbacks and run["model"] in FALLBACK_MODELS:
            betas.append("server-side-fallback-2026-07-01")
            params["fallbacks"] = "default"
        if betas:
            params["betas"] = betas
        return params

    async def _agent_loop(self, run_id: str, project_id: str, mode: str, emitter: EventEmitter) -> dict:
        s = get_settings()
        db = get_db()
        project = await db.projects.find_one({"_id": project_id})
        run = await db.runs.find_one({"_id": run_id})
        if project is None or run is None:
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
        has_files = bool(files)

        history = []
        async for r in db.runs.find({"project_id": project_id, "status": "succeeded", "kind": {"$in": ["build", "edit"]}}) \
                .sort("started_at", -1).limit(8):
            history.append(f"v{r.get('version')}: {(r.get('instruction') or 'initial build')[:300]}")
        history.reverse()

        recent = await self._recent_conversation(project_id, run_id)

        previous_todos = None
        if mode == "build" and has_files:
            prev = await db.runs.find_one(
                {"project_id": project_id, "_id": {"$ne": run_id}, "kind": "build", "todos.0": {"$exists": True}},
                sort=[("started_at", -1)],
            )
            previous_todos = (prev or {}).get("todos")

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

        include_project_attachments = mode == "build" or (mode == "plan" and not project.get("current_version"))
        att_blocks, att_names = await self._attachment_blocks(project_id, run, include_project_attachments)
        first_text = build_initial_message(
            project,
            project_map(ws.files, s.project_map_max_chars) if has_files else "",
            run.get("instruction") or "",
            mode,
            history,
            has_files=has_files,
            notes=project.get("agent_notes") or "",
            approved_plan=run.get("approved_plan") or "",
            previous_todos=previous_todos,
            attachment_names=att_names,
            recent=recent,
        )
        messages: list[dict] = [{"role": "user", "content": [*att_blocks, {"type": "text", "text": first_text}]}]

        params = self._build_params(run, mode)
        model = run["model"]
        extras = [f"effort {run['effort']}"]
        if run.get("web"):
            extras.append("web search on")
        if run.get("mcp"):
            extras.append("MCP connectors on")
        if att_names:
            extras.append(f"{len(att_names)} attachment(s)")
        if has_files and mode != "build":
            extras.append(f"project map of {len(ws.files)} files")
        label = {"chat": "chat", "build": "build", "edit": "change", "plan": "planning", "ask": "question"}[mode]
        await emitter.emit("status", text=f"Started {label} with {model} ({', '.join(extras)}).")

        usage = empty_usage()
        nudges = 0
        json_retries = 0
        pause_resumes = 0
        container_id: str | None = None

        for turn in range(1, s.max_agent_turns + 1):
            await db.runs.update_one({"_id": run_id}, {"$set": {"turns": turn}})
            announced: set[str] = set()
            request = dict(params)
            if container_id:
                request["container"] = container_id
            try:
                async with self.client.beta.messages.stream(messages=messages, **request) as stream:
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
                    raise RunFailed("The builder repeatedly produced unreadable output. Use Retry to continue.")
                await emitter.emit("status", text="Received malformed tool input; retrying the turn.")
                continue

            add_usage(usage, response.usage)
            cost = estimate_cost(model, usage)
            await db.runs.update_one({"_id": run_id}, {"$set": {"usage": usage, "cost_usd": cost}})
            await emitter.emit("usage", **usage, turn=turn, cost_usd=cost, reads_saved=ws.reads_saved)

            container = getattr(response, "container", None)
            if container is not None and getattr(container, "id", None):
                container_id = container.id

            await self._relay_server_tools(response, emitter)

            if response.stop_reason == "refusal":
                details = getattr(response, "stop_details", None)
                why = getattr(details, "explanation", None) or "no details"
                raise RunFailed(f"The builder declined this request ({why}). Rephrase the project description or change request.")

            messages.append({"role": "assistant", "content": response.content})

            if response.stop_reason == "pause_turn":
                # A server tool (web search, MCP) hit its iteration limit: resend as-is to resume.
                pause_resumes += 1
                if pause_resumes > s.max_pause_resumes:
                    raise RunFailed("Server tools kept pausing without finishing. Use Retry to continue.")
                continue
            pause_resumes = 0

            tool_uses = [b for b in response.content if b.type == "tool_use"]

            if response.stop_reason == "max_tokens":
                # A truncated tool input can still parse as a (wrong) partial object: never run it.
                await emitter.emit("status", text="Output limit reached mid-response; continuing in smaller pieces.")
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
                # A reply with no file changes ends a chat run (a question or small talk); in
                # plan/ask mode it is the answer. Once files have changed, the run must finish.
                replying = mode in READ_ONLY_MODES or (mode == "chat" and not ws.changed and not ws.deleted)
                if replying:
                    text = "\n\n".join(b.text for b in response.content if b.type == "text").strip()
                    if text:
                        return {"text": text, "summary": text[:400], "answered": True}
                    nudge = NUDGE_EMPTY_ANSWER
                else:
                    nudge = NUDGE_NO_FINISH
                nudges += 1
                if nudges > s.max_finish_nudges:
                    raise RunFailed("The builder stopped repeatedly without completing the task. Use Retry to continue.")
                await emitter.emit("status", text="Paused before finishing; continuing.")
                messages.append({"role": "user", "content": nudge})
                continue

            results = []
            finished = None
            for tu in tool_uses:
                outcome = await execute_tool(tu.name, tu.input, ws, checker, mode)
                await emitter.emit("tool", name=tu.name, path=outcome.path, ok=not outcome.is_error,
                                   detail=outcome.detail, error=outcome.content[:600] if outcome.is_error else None)
                if outcome.path and not outcome.is_error and tu.name in WRITE_TOOL_NAMES:
                    await emitter.emit("file", path=outcome.path, action=outcome.detail)
                if outcome.todos is not None:
                    await db.runs.update_one({"_id": run_id}, {"$set": {"todos": outcome.todos}})
                    await emitter.emit("todos", todos=outcome.todos)
                result = {"type": "tool_result", "tool_use_id": tu.id, "content": outcome.content}
                if outcome.is_error:
                    result["is_error"] = True
                results.append(result)
                if outcome.finished is not None:
                    finished = outcome.finished
            messages.append({"role": "user", "content": results})

            if finished is not None:
                version = await self._snapshot(project_id, run_id, ws.files, finished, project)
                await db.runs.update_one({"_id": run_id}, {"$set": {"stats": {
                    "reads_saved": ws.reads_saved, "files_changed": len(ws.changed), "files_deleted": len(ws.deleted)}}})
                return {"summary": finished["summary"], "version": version, "coverage": finished["coverage"]}

        raise RunFailed(f"Reached the limit of {s.max_agent_turns} turns before finishing. Use Retry to continue.")

    async def _relay_event(self, event, emitter: EventEmitter, announced: set[str]) -> None:
        etype = event.type
        if etype == "text":
            await emitter.stream_text("text", event.text)
        elif etype == "thinking":
            await emitter.stream_text("thinking", event.thinking)
        elif etype == "content_block_start" and getattr(event.content_block, "type", None) in (
            "tool_use", "server_tool_use", "mcp_tool_use"
        ):
            await emitter.end_block()
        elif etype == "input_json":
            # Announce the file being written as soon as its path has streamed in.
            # The path is complete once a later key ("content"/"edits") has started streaming.
            snap = event.snapshot
            if isinstance(snap, dict) and ("content" in snap or "edits" in snap):
                path = snap.get("path")
                if isinstance(path, str) and path not in announced:
                    announced.add(path)
                    await emitter.emit("writing", path=path)
        elif etype == "content_block_stop":
            await emitter.end_block()

    async def _relay_server_tools(self, response, emitter: EventEmitter) -> None:
        """Log server-side tool calls (web search/fetch, MCP) that ran inside this turn."""
        for b in response.content:
            btype = getattr(b, "type", None)
            if btype == "server_tool_use":
                inp = b.input if isinstance(b.input, dict) else {}
                detail = inp.get("query") or inp.get("url") or ""
                await emitter.emit("tool", name=b.name, server=True, ok=True, detail=str(detail)[:200])
            elif btype == "mcp_tool_use":
                await emitter.emit("tool", name="mcp", server=True, ok=True,
                                   detail=f"{getattr(b, 'server_name', '')}/{b.name}")
            elif btype == "mcp_tool_result" and getattr(b, "is_error", False):
                await emitter.emit("tool", name="mcp", server=True, ok=False, error="MCP tool returned an error")
            elif btype in ("web_search_tool_result", "web_fetch_tool_result"):
                content = getattr(b, "content", None)
                code = getattr(content, "error_code", None)
                if code:
                    await emitter.emit("tool", name=btype.replace("_tool_result", ""), server=True, ok=False,
                                       error=f"error: {code}")

    async def _snapshot(self, project_id: str, run_id: str, files: dict[str, str], finished: dict, project: dict) -> int:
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
            "summary": finished["summary"],
            "coverage": finished["coverage"],
            "created_at": now(),
            "file_count": len(files),
            "size": len(data),
            "zip": Binary(data) if len(data) <= MAX_ZIP_BYTES_IN_DB else None,
        }
        await db.versions.insert_one(doc)
        update = {"file_count": len(files), "last_summary": finished["summary"], "dirty": False}
        if finished.get("notes"):
            update["agent_notes"] = finished["notes"]
        if project.get("auto_title") and len(finished.get("title") or "") >= 2:
            update["title"] = finished["title"]
            update["auto_title"] = False
        await db.projects.update_one({"_id": project_id}, {"$set": update})
        return version


manager = RunManager()
