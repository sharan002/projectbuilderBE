from __future__ import annotations

import asyncio
import base64
import binascii
import difflib
import json
import logging
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pymongo import ReturnDocument

from .agent.runner import RUN_MODES, manager
from .agent.workspace import WorkspaceError, normalize_path
from .auth import can_download, counsellor_identity, load_secret
from .config import EFFORTS, get_settings
from .db import close_db, get_db, init_db
from .portal import routes_counsellor, routes_integration, routes_student
from .portal.service import on_builder_run_finished, recover_jobs
from .schemas import AttachmentCreate, FileWrite, ProjectCreate, ProjectUpdate, RunCreate
from .services.zipper import build_zip, read_zip, slugify

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("main")


def now() -> datetime:
    return datetime.now(timezone.utc)


ALLOWED_ATTACHMENT_TYPES = {
    "image/png", "image/jpeg", "image/gif", "image/webp", "application/pdf",
    "text/plain", "text/markdown", "text/csv", "application/json",
}

# Versions are immutable, so their unzipped files can be cached in memory for the diff viewer.
_VERSION_FILES_CACHE: dict[tuple[str, int], dict[str, str]] = {}
_VERSION_FILES_CACHE_MAX = 24


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    await load_secret()
    await manager.recover_after_restart()
    await recover_jobs()
    manager.finish_hooks.append(on_builder_run_finished)
    s = get_settings()
    if s.crm_enabled():
        log.info("CRM integration on (student gate: %s, counsellor password sign-in: %s).",
                 "on" if s.student_gate_enabled() else "off", "on" if s.password_login_enabled() else "off")
        if s.crm_gate_students and not s.crm_api_url.strip():
            log.warning("CRM_API_URL is empty, so students are NOT checked against the CRM's Final Year Project stage.")
    yield
    for run_id in list(manager.tasks):
        await manager.cancel(run_id)
    await close_db()


app = FastAPI(title="AI Project Builder and Student Review Portal", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in get_settings().cors_origins.split(",")],
    allow_methods=["*"],
    allow_headers=["*"],
)

# The project builder's own endpoints are for counsellors only.
COUNSELLOR_ONLY = ("/api/projects", "/api/runs", "/api/attachments", "/api/config")


@app.middleware("http")
async def counsellor_gate(request: Request, call_next):
    path = request.url.path
    if path.startswith(COUNSELLOR_ONLY) and request.method != "OPTIONS" and not counsellor_identity(request):
        return JSONResponse({"detail": "Sign in as a counsellor."}, status_code=401)
    return await call_next(request)


app.include_router(routes_student.router)
app.include_router(routes_counsellor.router)
app.include_router(routes_counsellor.auth_router)
app.include_router(routes_integration.router)


def require_download(request: Request) -> None:
    """Project ZIPs are for CRM admins only (or all counsellors with COUNSELLOR_DOWNLOADS=true)."""
    if not can_download(counsellor_identity(request)):
        raise HTTPException(403, "Counsellors can't download projects. Ask an admin if you need the files.")


def serialize(doc: dict | None) -> dict | None:
    if doc is None:
        return None
    out = {}
    for k, v in doc.items():
        if k == "_id":
            out["id"] = v
        elif isinstance(v, datetime):
            out[k] = v.isoformat()
        elif k == "zip":
            continue
        else:
            out[k] = v
    return out


def title_from_description(text: str) -> str:
    """A short title from the first line of a pasted prompt, e.g. "Build a hostel management system..." """
    import re

    line = next((ln for ln in text.splitlines() if ln.strip()), text).strip()
    line = re.sub(r"^[#>*\-\s]+|[*_`]+", "", line)
    line = re.sub(r"^(please\s+)?(build|create|make|develop|design|generate)\s+(me\s+)?(an?|the)?\s*", "", line, flags=re.I)
    line = re.split(r"(?<=[.!?:])\s|\s(?:that|which|where|with|for|using)\s", line, maxsplit=1)[0].strip(" .:!?,")
    if len(line) > 60:
        line = line[:60].rsplit(" ", 1)[0]
    title = line[:1].upper() + line[1:] if line else "Untitled project"
    return title if len(title) >= 2 else "Untitled project"


async def get_project_or_404(project_id: str) -> dict:
    project = await get_db().projects.find_one({"_id": project_id})
    if not project:
        raise HTTPException(404, "Project not found")
    return project


async def current_files(project_id: str) -> dict[str, str]:
    return {f["path"]: f["content"] async for f in get_db().files.find({"project_id": project_id})}


def zip_response(data: bytes, filename: str) -> Response:
    return Response(
        content=data,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ---------------------------------------------------------------- meta


@app.get("/api/health")
async def health():
    return {"ok": True}


@app.get("/api/config")
async def config():
    s = get_settings()
    return {
        "model": s.claude_model,
        "effort": s.claude_effort,
        "api_key_configured": bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")),
        "docker_build_check": s.enable_docker_build_check,
        "model_choices": s.model_choices(),
        "efforts": list(EFFORTS),
        "default_effort": {m: s.default_effort(m) for m in RUN_MODES},
        "web_tools": s.allow_web_tools,
        "mcp_servers": [srv["name"] for srv in s.mcp_server_list()],
        "max_attachment_mb": s.max_attachment_mb,
        "max_attachments_per_run": s.max_attachments_per_run,
    }


# ---------------------------------------------------------------- projects


@app.get("/api/projects")
async def list_projects():
    cursor = get_db().projects.find({}).sort("updated_at", -1)
    return [serialize(p) async for p in cursor]


@app.post("/api/projects", status_code=201)
async def create_project(body: ProjectCreate):
    db = get_db()
    project = {
        "_id": uuid.uuid4().hex,
        "title": body.title.strip() or title_from_description(body.description),
        "auto_title": not body.title.strip(),  # Claude names the project after the first build
        "description": body.description.strip(),
        "tech_stack": body.tech_stack.strip(),
        "extra_requirements": body.extra_requirements.strip(),
        "student_name": body.student_name.strip(),
        "status": "new",
        "active_run_id": None,
        "current_version": 0,
        "file_count": 0,
        "dirty": False,
        "last_summary": None,
        "last_error": None,
        "created_at": now(),
        "updated_at": now(),
    }
    await db.projects.insert_one(project)
    run = None
    if body.start_build:
        run = await manager.start(project, "build", "")
    project = await db.projects.find_one({"_id": project["_id"]})
    return {"project": serialize(project), "run": serialize(run)}


@app.get("/api/projects/{project_id}")
async def get_project(project_id: str):
    return serialize(await get_project_or_404(project_id))


@app.patch("/api/projects/{project_id}")
async def update_project(project_id: str, body: ProjectUpdate):
    project = await get_project_or_404(project_id)
    changes = {k: v.strip() for k, v in body.model_dump(exclude_none=True).items()}
    if "title" in changes and changes["title"] != project.get("title"):
        changes["auto_title"] = False  # renamed by hand: keep the counsellor's title
    if changes:
        changes["updated_at"] = now()
        await get_db().projects.update_one({"_id": project_id}, {"$set": changes})
    return serialize(await get_project_or_404(project_id))


@app.delete("/api/projects/{project_id}", status_code=204)
async def delete_project(project_id: str):
    db = get_db()
    await get_project_or_404(project_id)
    await manager.cancel_project(project_id)
    await asyncio.sleep(0.2)
    run_ids = [r["_id"] async for r in db.runs.find({"project_id": project_id}, {"_id": 1})]
    await db.run_events.delete_many({"run_id": {"$in": run_ids}})
    for coll in ("files", "messages", "runs", "versions", "attachments"):
        await db[coll].delete_many({"project_id": project_id})
    await db.projects.delete_one({"_id": project_id})
    return Response(status_code=204)


# ---------------------------------------------------------------- files


@app.get("/api/projects/{project_id}/files")
async def list_files(project_id: str):
    await get_project_or_404(project_id)
    cursor = get_db().files.find({"project_id": project_id}, {"path": 1, "size": 1, "updated_at": 1}).sort("path", 1)
    return [{"path": f["path"], "size": f.get("size", 0)} async for f in cursor]


@app.get("/api/projects/{project_id}/file")
async def read_file(project_id: str, path: str = Query(...)):
    f = await get_db().files.find_one({"project_id": project_id, "path": path})
    if not f:
        raise HTTPException(404, "File not found")
    return {"path": f["path"], "content": f["content"]}


@app.put("/api/projects/{project_id}/file")
async def write_file(project_id: str, body: FileWrite):
    project = await get_project_or_404(project_id)
    if project.get("active_run_id"):
        raise HTTPException(409, "The AI is currently working on this project. Wait for it to finish or stop it.")
    try:
        path = normalize_path(body.path)
    except WorkspaceError as e:
        raise HTTPException(400, str(e))
    content = body.content.replace("\r\n", "\n")
    db = get_db()
    await db.files.update_one(
        {"project_id": project_id, "path": path},
        {"$set": {"content": content, "size": len(content.encode("utf-8")), "updated_at": now()}},
        upsert=True,
    )
    count = await db.files.count_documents({"project_id": project_id})
    await db.projects.update_one({"_id": project_id}, {"$set": {"dirty": True, "updated_at": now(), "file_count": count}})
    return {"path": path}


@app.delete("/api/projects/{project_id}/file")
async def delete_file(project_id: str, path: str = Query(...)):
    project = await get_project_or_404(project_id)
    if project.get("active_run_id"):
        raise HTTPException(409, "The AI is currently working on this project.")
    db = get_db()
    res = await db.files.delete_one({"project_id": project_id, "path": path})
    if not res.deleted_count:
        raise HTTPException(404, "File not found")
    count = await db.files.count_documents({"project_id": project_id})
    await db.projects.update_one({"_id": project_id}, {"$set": {"dirty": True, "updated_at": now(), "file_count": count}})
    return {"deleted": path}


# ---------------------------------------------------------------- chat & runs


@app.get("/api/projects/{project_id}/messages")
async def list_messages(project_id: str):
    cursor = get_db().messages.find({"project_id": project_id}).sort("created_at", 1)
    return [serialize(m) async for m in cursor]


@app.get("/api/projects/{project_id}/runs")
async def list_runs(project_id: str):
    cursor = get_db().runs.find({"project_id": project_id}).sort("started_at", -1).limit(100)
    return [serialize(r) async for r in cursor]


@app.post("/api/projects/{project_id}/runs", status_code=201)
async def start_run(project_id: str, body: RunCreate):
    project = await get_project_or_404(project_id)
    kind = body.kind
    has_files = bool(await get_db().files.count_documents({"project_id": project_id}, limit=1))
    if kind in ("chat", "edit") and not body.instruction.strip() and not body.approved_plan.strip():
        raise HTTPException(400, "Type a message.")
    if kind == "ask":
        if not body.instruction.strip():
            raise HTTPException(400, "Type your question.")
        if not has_files:
            raise HTTPException(400, "This project has no files yet. Build it first, or use Plan.")
    if kind in ("chat", "edit") and project.get("current_version", 0) == 0 and not has_files:
        kind = "build"  # nothing built yet: the message becomes a note for the build
    options = {
        "model": body.model,
        "effort": body.effort,
        "web": body.web,
        "mcp": body.mcp,
        "approved_plan": body.approved_plan,
        "attachment_ids": body.attachment_ids,
    }
    try:
        run = await manager.start(project, kind, body.instruction, options)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    return serialize(run)


@app.get("/api/runs/{run_id}")
async def get_run(run_id: str):
    run = await get_db().runs.find_one({"_id": run_id})
    if not run:
        raise HTTPException(404, "Run not found")
    return serialize(run)


@app.post("/api/runs/{run_id}/cancel")
async def cancel_run(run_id: str):
    run = await get_db().runs.find_one({"_id": run_id})
    if not run:
        raise HTTPException(404, "Run not found")
    return {"cancelled": await manager.cancel(run_id)}


@app.get("/api/runs/{run_id}/events")
async def run_events(run_id: str, request: Request, after: int = 0):
    """Server-sent events: replays the run's log from `after`, then follows it live."""
    db = get_db()
    if not await db.runs.find_one({"_id": run_id}, {"_id": 1}):
        raise HTTPException(404, "Run not found")

    async def gen():
        last = after
        quiet_polls = 0
        finished_polls = 0
        yield "retry: 2000\n\n"
        while True:
            if await request.is_disconnected():
                return
            batch = [e async for e in db.run_events.find({"run_id": run_id, "seq": {"$gt": last}}).sort("seq", 1).limit(500)]
            for e in batch:
                last = e["seq"]
                payload = {"seq": e["seq"], "kind": e["kind"], "data": e["data"], "at": e["at"].isoformat()}
                yield f"id: {e['seq']}\ndata: {json.dumps(payload, default=str)}\n\n"
                if e["kind"] == "done":
                    return
            if batch:
                quiet_polls = 0
                continue
            run = await db.runs.find_one({"_id": run_id}, {"status": 1})
            if not run or run["status"] != "running":
                # Give the final events a moment to land, then close the stream.
                finished_polls += 1
                if finished_polls > 3:
                    yield "event: end\ndata: {}\n\n"
                    return
            quiet_polls += 1
            if quiet_polls % 30 == 0:  # ~every 12s of silence
                yield ": keep-alive\n\n"
            await asyncio.sleep(0.4)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------- zips & versions


@app.get("/api/projects/{project_id}/download")
async def download_latest(project_id: str, request: Request):
    require_download(request)
    project = await get_project_or_404(project_id)
    files = await current_files(project_id)
    if not files:
        raise HTTPException(404, "This project has no files yet.")
    slug = slugify(project["title"])
    version = project.get("current_version", 0)
    suffix = f"-v{version}" if version else ""
    if project.get("dirty"):
        suffix += "-edited"
    return zip_response(build_zip(files, slug), f"{slug}{suffix}.zip")


@app.get("/api/projects/{project_id}/versions")
async def list_versions(project_id: str):
    cursor = get_db().versions.find({"project_id": project_id}, {"zip": 0, "_id": 0}).sort("version", -1)
    return [serialize(v) async for v in cursor]


@app.get("/api/projects/{project_id}/versions/{version}/download")
async def download_version(project_id: str, version: int, request: Request):
    require_download(request)
    project = await get_project_or_404(project_id)
    v = await get_db().versions.find_one({"project_id": project_id, "version": version})
    if not v or not v.get("zip"):
        raise HTTPException(404, "Version not found or too large to store.")
    return zip_response(bytes(v["zip"]), f"{slugify(project['title'])}-v{version}.zip")


@app.post("/api/projects/{project_id}/versions/{version}/restore")
async def restore_version(project_id: str, version: int):
    project = await get_project_or_404(project_id)
    if project.get("active_run_id"):
        raise HTTPException(409, "The AI is currently working on this project.")
    db = get_db()
    v = await db.versions.find_one({"project_id": project_id, "version": version})
    if not v or not v.get("zip"):
        raise HTTPException(404, "Version not found or too large to restore.")
    files = read_zip(bytes(v["zip"]))
    await db.files.delete_many({"project_id": project_id})
    if files:
        await db.files.insert_many(
            [{"project_id": project_id, "path": p, "content": c, "size": len(c.encode("utf-8")), "updated_at": now()}
             for p, c in files.items()]
        )
    updated = await db.projects.find_one_and_update(
        {"_id": project_id}, {"$inc": {"current_version": 1}}, return_document=ReturnDocument.AFTER
    )
    new_version = updated["current_version"]
    summary = f"Restored from version {version}."
    data = build_zip(files, slugify(project["title"]))
    await db.versions.insert_one(
        {"project_id": project_id, "version": new_version, "run_id": None, "summary": summary,
         "created_at": now(), "file_count": len(files), "size": len(data), "zip": data}
    )
    await db.projects.update_one(
        {"_id": project_id},
        {"$set": {"dirty": False, "file_count": len(files), "status": "ready", "updated_at": now()}},
    )
    await db.messages.insert_one(
        {"_id": uuid.uuid4().hex, "project_id": project_id, "role": "assistant", "content": summary,
         "version": new_version, "run_id": None, "created_at": now()}
    )
    return {"version": new_version}


@app.post("/api/projects/{project_id}/versions", status_code=201)
async def save_version(project_id: str):
    """Snapshot manual edits as a new version."""
    project = await get_project_or_404(project_id)
    db = get_db()
    files = await current_files(project_id)
    if not files:
        raise HTTPException(400, "Nothing to save.")
    updated = await db.projects.find_one_and_update(
        {"_id": project_id}, {"$inc": {"current_version": 1}}, return_document=ReturnDocument.AFTER
    )
    new_version = updated["current_version"]
    data = build_zip(files, slugify(project["title"]))
    summary = "Saved manual edits."
    await db.versions.insert_one(
        {"project_id": project_id, "version": new_version, "run_id": None, "summary": summary,
         "created_at": now(), "file_count": len(files), "size": len(data), "zip": data}
    )
    await db.projects.update_one({"_id": project_id}, {"$set": {"dirty": False, "updated_at": now()}})
    await db.messages.insert_one(
        {"_id": uuid.uuid4().hex, "project_id": project_id, "role": "assistant", "content": summary,
         "version": new_version, "run_id": None, "created_at": now()}
    )
    return {"version": new_version}


# ---------------------------------------------------------------- attachments


@app.post("/api/projects/{project_id}/attachments", status_code=201)
async def upload_attachment(project_id: str, body: AttachmentCreate):
    await get_project_or_404(project_id)
    s = get_settings()
    media_type = body.media_type.lower().split(";")[0].strip()
    if media_type.startswith("text/") and media_type not in ALLOWED_ATTACHMENT_TYPES:
        media_type = "text/plain"
    if media_type not in ALLOWED_ATTACHMENT_TYPES:
        raise HTTPException(400, "Attach images (PNG, JPEG, GIF, WebP), PDFs or text files (txt, md, csv, json).")
    try:
        data = base64.b64decode(body.data_base64, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(400, "Attachment data is not valid base64.")
    if len(data) > s.max_attachment_mb * 1024 * 1024:
        raise HTTPException(413, f"Attachments are limited to {s.max_attachment_mb} MB.")
    if media_type.startswith("image/") and len(data) > 5 * 1024 * 1024:
        raise HTTPException(413, "Images are limited to 5 MB.")
    if body.scope == "project":
        count = await get_db().attachments.count_documents({"project_id": project_id, "scope": "project"})
        if count >= s.max_attachments_per_run:
            raise HTTPException(400, f"A project can have at most {s.max_attachments_per_run} brief attachments.")
    doc = {
        "_id": uuid.uuid4().hex,
        "project_id": project_id,
        "name": body.name.strip()[:200],
        "media_type": media_type,
        "size": len(data),
        "scope": body.scope,
        "run_id": None,
        "data": data,
        "created_at": now(),
    }
    await get_db().attachments.insert_one(doc)
    return serialize({k: v for k, v in doc.items() if k != "data"})


@app.get("/api/projects/{project_id}/attachments")
async def list_attachments(project_id: str, scope: str = "project"):
    cursor = get_db().attachments.find({"project_id": project_id, "scope": scope}, {"data": 0}).sort("created_at", 1)
    return [serialize(a) async for a in cursor]


@app.get("/api/attachments/{attachment_id}")
async def get_attachment(attachment_id: str):
    a = await get_db().attachments.find_one({"_id": attachment_id})
    if not a:
        raise HTTPException(404, "Attachment not found")
    safe_name = "".join(ch if ch.isalnum() or ch in "._- " else "_" for ch in a["name"])[:120] or "attachment"
    return Response(content=bytes(a["data"]), media_type=a["media_type"],
                    headers={"Content-Disposition": f'inline; filename="{safe_name}"',
                             "X-Content-Type-Options": "nosniff"})


@app.delete("/api/attachments/{attachment_id}", status_code=204)
async def delete_attachment(attachment_id: str):
    res = await get_db().attachments.delete_one({"_id": attachment_id, "run_id": None})
    if not res.deleted_count:
        raise HTTPException(404, "Attachment not found or already used by a run.")
    return Response(status_code=204)


# ---------------------------------------------------------------- version diffs


async def version_files(project_id: str, version: int) -> dict[str, str]:
    if version <= 0:
        return {}
    key = (project_id, version)
    if key in _VERSION_FILES_CACHE:
        return _VERSION_FILES_CACHE[key]
    v = await get_db().versions.find_one({"project_id": project_id, "version": version}, {"zip": 1})
    if not v or not v.get("zip"):
        raise HTTPException(404, f"Version {version} not found or too large to store.")
    files = read_zip(bytes(v["zip"]))
    if len(_VERSION_FILES_CACHE) >= _VERSION_FILES_CACHE_MAX:
        _VERSION_FILES_CACHE.pop(next(iter(_VERSION_FILES_CACHE)))
    _VERSION_FILES_CACHE[key] = files
    return files


@app.get("/api/projects/{project_id}/versions/{version}/changes")
async def version_changes(project_id: str, version: int, against: int | None = None):
    """Files added, removed or modified in `version` compared with `against` (default: the version before)."""
    await get_project_or_404(project_id)
    base = version - 1 if against is None else against
    new, old = await version_files(project_id, version), await version_files(project_id, base)
    changes = []
    for path in sorted(set(new) | set(old)):
        a, b = old.get(path), new.get(path)
        if a == b:
            continue
        status = "added" if a is None else ("removed" if b is None else "modified")
        adds = dels = 0
        for line in difflib.unified_diff((a or "").splitlines(), (b or "").splitlines(), lineterm="", n=0):
            if line.startswith("+") and not line.startswith("+++"):
                adds += 1
            elif line.startswith("-") and not line.startswith("---"):
                dels += 1
        changes.append({"path": path, "status": status, "additions": adds, "deletions": dels})
    return {"version": version, "against": base, "files": changes}


@app.get("/api/projects/{project_id}/versions/{version}/diff")
async def version_file_diff(project_id: str, version: int, path: str = Query(...), against: int | None = None):
    base = version - 1 if against is None else against
    new, old = await version_files(project_id, version), await version_files(project_id, base)
    return {"path": path, "old": old.get(path, ""), "new": new.get(path, "")}
