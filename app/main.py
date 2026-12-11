from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, StreamingResponse
from pymongo import ReturnDocument

from .agent.runner import manager
from .agent.workspace import WorkspaceError, normalize_path
from .config import get_settings
from .db import close_db, get_db, init_db
from .schemas import FileWrite, ProjectCreate, ProjectUpdate, RunCreate
from .services.zipper import build_zip, read_zip, slugify

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def now() -> datetime:
    return datetime.now(timezone.utc)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    await manager.recover_after_restart()
    yield
    for run_id in list(manager.tasks):
        await manager.cancel(run_id)
    await close_db()


app = FastAPI(title="AI Project Builder", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in get_settings().cors_origins.split(",")],
    allow_methods=["*"],
    allow_headers=["*"],
)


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
        "title": body.title.strip(),
        "description": body.description.strip(),
        "tech_stack": body.tech_stack.strip() or "React + FastAPI + MongoDB",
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
    await get_project_or_404(project_id)
    changes = {k: v.strip() for k, v in body.model_dump(exclude_none=True).items()}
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
    for coll in ("files", "messages", "runs", "versions"):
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
    if kind == "edit" and not body.instruction.strip():
        raise HTTPException(400, "Describe the change you want.")
    if kind == "edit" and project.get("current_version", 0) == 0 and not await get_db().files.count_documents(
        {"project_id": project_id}, limit=1
    ):
        kind = "build"
    try:
        run = await manager.start(project, kind, body.instruction)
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
async def download_latest(project_id: str):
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
async def download_version(project_id: str, version: int):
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
