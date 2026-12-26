"""Routes for counsellors: sign-in, accounts, the project catalogue, teams and review approvals."""

from __future__ import annotations

import asyncio
import time
import uuid

from fastapi import APIRouter, Depends, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from pymongo.errors import DuplicateKeyError

from ..auth import (can_download, check_password, clear_session, counsellor_identity, hash_password,
                    require_counsellor, set_session, verify_crm_token)
from ..config import get_settings
from ..db import get_db
from ..storage import get_storage
from . import preview as previews
from .common import counsellor_view, read_upload, team_summary
from .service import (accept_modification, attach_project_zip, auto_generate, default_instruction, delete_team_project,
                      ensure_builder_project, get_team, job_running, now, save_output, set_review, start_job,
                      start_project_run)
from .stages import BY_KEY, MOD_KEY, STAGE_KEYS, empty_review

router = APIRouter(prefix="/api")
auth_router = APIRouter(prefix="/api/auth/counsellor")


# ---------------------------------------------------------------- sign-in


class Credentials(BaseModel):
    username: str = Field(min_length=3, max_length=60, pattern=r"^[A-Za-z0-9._-]+$")
    password: str = Field(min_length=8, max_length=200)


class NewCounsellor(Credentials):
    name: str = Field(min_length=2, max_length=120)


NO_DOWNLOADS = "Counsellors can't download team files. Use Preview to check them."


def _require_password_login() -> None:
    if not get_settings().password_login_enabled():
        raise HTTPException(403, "Counsellors sign in through the CRM.")


@auth_router.get("/me")
async def me(request: Request):
    s = get_settings()
    payload = counsellor_identity(request)
    password_login = s.password_login_enabled()
    needs_setup = password_login and not await get_db().counsellors.count_documents({}, limit=1)
    base = {"password_login": password_login, "crm_url": s.crm_app_url.strip()}
    if not payload:
        return {**base, "signed_in": False, "needs_setup": needs_setup}
    return {**base, "signed_in": True, "needs_setup": False, "username": payload["sub"], "name": payload.get("name", ""),
            "via": payload.get("via", "password"), "can_download": can_download(payload)}


@auth_router.get("/sso")
async def sso(token: str, next: str = "/counsellor/teams"):
    """Single sign-on from the CRM: a CRM admin opens the builder without a separate account."""
    payload = verify_crm_token(token)
    if not payload or payload.get("r") != "admin":
        raise HTTPException(401, "This sign-in link is invalid or has expired. Open the builder from the CRM again.")
    try:
        await get_db().sso_nonces.insert_one({"_id": str(payload["nonce"])[:80], "at": now()})
    except DuplicateKeyError:
        raise HTTPException(401, "This sign-in link was already used. Open the builder from the CRM again.")
    user = str(payload.get("u") or "admin")[:80]
    target = next if next.startswith("/counsellor") and "//" not in next else "/counsellor/teams"
    response = RedirectResponse(target, status_code=303)
    set_session(response, "counsellor", f"crm:{user}", str(payload.get("n") or user)[:120],
                extra={"via": "crm", "crm_role": "admin", "dl": True, "sso_at": int(time.time())})
    return response


@auth_router.post("/setup")
async def setup(body: NewCounsellor, response: Response):
    """Create the first counsellor account. Only allowed while there is none."""
    _require_password_login()
    db = get_db()
    if await db.counsellors.count_documents({}, limit=1):
        raise HTTPException(409, "A counsellor account already exists. Sign in instead.")
    await db.counsellors.insert_one({"_id": body.username.lower(), "name": body.name.strip(),
                                     "password_hash": hash_password(body.password), "created_at": now()})
    set_session(response, "counsellor", body.username.lower(), body.name.strip(), extra={"via": "password"})
    return {"signed_in": True, "username": body.username.lower(), "name": body.name.strip(),
            "can_download": get_settings().counsellor_downloads}


@auth_router.post("/login")
async def login(body: Credentials, response: Response):
    _require_password_login()
    user = await get_db().counsellors.find_one({"_id": body.username.lower()})
    if not user or not check_password(body.password, user["password_hash"]):
        raise HTTPException(401, "Wrong username or password.")
    set_session(response, "counsellor", user["_id"], user.get("name", ""), extra={"via": "password"})
    return {"signed_in": True, "username": user["_id"], "name": user.get("name", ""),
            "can_download": get_settings().counsellor_downloads}


@auth_router.post("/logout")
async def logout(response: Response):
    clear_session(response, "counsellor")
    return {"ok": True}


# ---------------------------------------------------------------- counsellor accounts


@router.get("/counsellor/accounts")
async def list_accounts(_: dict = Depends(require_counsellor)):
    return [{"username": c["_id"], "name": c.get("name", ""), "created_at": c["created_at"].isoformat()}
            async for c in get_db().counsellors.find({}, {"password_hash": 0}).sort("created_at", 1)]


@router.post("/counsellor/accounts", status_code=201)
async def add_account(body: NewCounsellor, _: dict = Depends(require_counsellor)):
    try:
        await get_db().counsellors.insert_one({"_id": body.username.lower(), "name": body.name.strip(),
                                               "password_hash": hash_password(body.password), "created_at": now()})
    except DuplicateKeyError:
        raise HTTPException(409, "That username is taken.")
    return {"username": body.username.lower()}


@router.delete("/counsellor/accounts/{username}", status_code=204)
async def delete_account(username: str, me_: dict = Depends(require_counsellor)):
    if username == me_["sub"]:
        raise HTTPException(400, "You can't delete your own account.")
    await get_db().counsellors.delete_one({"_id": username})
    return Response(status_code=204)


# ---------------------------------------------------------------- catalogue


class CatalogEntry(BaseModel):
    domain: str = Field(min_length=2, max_length=120)
    title: str = Field(min_length=3, max_length=200)
    description: str = Field(min_length=10, max_length=6000)
    tech_stack: str = Field(default="", max_length=300)
    features: list[str] = Field(default_factory=list, max_length=60)
    base_project_id: str | None = None
    published: bool = True


def _entry(e: dict, projects: dict, teams: dict) -> dict:
    p = projects.get(e.get("base_project_id"))
    return {"id": e["_id"], "domain": e["domain"], "title": e["title"], "description": e.get("description", ""),
            "tech_stack": e.get("tech_stack", ""), "features": e.get("features", []),
            "base_project_id": e.get("base_project_id"), "published": e.get("published", True),
            "base_project": {"id": p["_id"], "title": p["title"], "version": p.get("current_version", 0)} if p else None,
            "teams": teams.get(e["_id"], 0), "updated_at": e["updated_at"].isoformat()}


@router.get("/counsellor/catalog")
async def list_catalog(_: dict = Depends(require_counsellor)):
    db = get_db()
    entries = [e async for e in db.catalog.find({}).sort([("domain", 1), ("title", 1)])]
    ids = [e["base_project_id"] for e in entries if e.get("base_project_id")]
    projects = {p["_id"]: p async for p in db.projects.find({"_id": {"$in": ids}}, {"title": 1, "current_version": 1})}
    teams = {}
    async for row in await db.teams.aggregate([{"$group": {"_id": "$catalog_id", "n": {"$sum": 1}}}]):
        teams[row["_id"]] = row["n"]
    return [_entry(e, projects, teams) for e in entries]


def _clean(body: CatalogEntry) -> dict:
    feats, seen = [], set()
    for f in body.features:
        f = " ".join(f.split())
        if f and f.lower() not in seen:
            seen.add(f.lower())
            feats.append(f[:200])
    return {"domain": body.domain.strip(), "title": body.title.strip(), "description": body.description.strip(),
            "tech_stack": body.tech_stack.strip(), "features": feats, "base_project_id": body.base_project_id or None,
            "published": body.published, "updated_at": now()}


async def _check_base(project_id: str | None) -> None:
    if project_id and not await get_db().projects.find_one({"_id": project_id}, {"_id": 1}):
        raise HTTPException(400, "The linked builder project was not found.")


@router.post("/counsellor/catalog", status_code=201)
async def create_entry(body: CatalogEntry, _: dict = Depends(require_counsellor)):
    await _check_base(body.base_project_id)
    doc = {"_id": uuid.uuid4().hex, **_clean(body), "created_at": now()}
    await get_db().catalog.insert_one(doc)
    return {"id": doc["_id"]}


@router.put("/counsellor/catalog/{entry_id}")
async def update_entry(entry_id: str, body: CatalogEntry, _: dict = Depends(require_counsellor)):
    await _check_base(body.base_project_id)
    res = await get_db().catalog.update_one({"_id": entry_id}, {"$set": _clean(body)})
    if not res.matched_count:
        raise HTTPException(404, "Catalogue entry not found")
    return {"id": entry_id}


@router.delete("/counsellor/catalog/{entry_id}", status_code=204)
async def delete_entry(entry_id: str, _: dict = Depends(require_counsellor)):
    await get_db().catalog.delete_one({"_id": entry_id})
    return Response(status_code=204)


@router.get("/counsellor/catalog-suggestion")
async def suggest_entry(project_id: str, _: dict = Depends(require_counsellor)):
    """Pre-fill a catalogue entry from a built project: its brief and the requirements it covers."""
    db = get_db()
    p = await db.projects.find_one({"_id": project_id})
    if not p:
        raise HTTPException(404, "Project not found")
    features: list[str] = []
    async for v in db.versions.find({"project_id": project_id, "coverage": {"$ne": None}}, {"coverage": 1}) \
            .sort("version", -1).limit(1):
        features = [c.get("requirement", "") for c in v.get("coverage") or [] if c.get("requirement")]
    return {"title": p["title"], "description": p.get("description", ""), "tech_stack": p.get("tech_stack", ""),
            "features": features[:40], "base_project_id": p["_id"]}


@router.get("/counsellor/builder-projects")
async def builder_projects(_: dict = Depends(require_counsellor)):
    """Built projects that can be linked to the catalogue (team copies excluded)."""
    cursor = get_db().projects.find({"team_id": {"$in": [None]}, "current_version": {"$gt": 0}},
                                    {"title": 1, "current_version": 1, "tech_stack": 1}).sort("updated_at", -1)
    return [{"id": p["_id"], "title": p["title"], "version": p.get("current_version", 0),
             "tech_stack": p.get("tech_stack", "")} async for p in cursor]


# ---------------------------------------------------------------- teams


class TeamEdit(BaseModel):
    title: str | None = Field(default=None, min_length=3, max_length=200)
    description: str | None = Field(default=None, min_length=10, max_length=6000)
    tech_stack: str | None = Field(default=None, max_length=300)
    college: str | None = Field(default=None, max_length=200)
    degree: str | None = Field(default=None, max_length=80)
    department: str | None = Field(default=None, max_length=200)
    guide: str | None = Field(default=None, max_length=200)
    confirmed: bool | None = None
    features: list[dict] | None = None


@router.get("/counsellor/teams")
async def list_teams(_: dict = Depends(require_counsellor)):
    out = []
    async for t in get_db().teams.find({}).sort("updated_at", -1):
        for k in STAGE_KEYS:
            t.setdefault("reviews", {}).setdefault(k, empty_review())
        out.append(team_summary(t))
    return out


async def _team_detail(team_id: str) -> dict:
    team = await get_team(team_id)
    out = counsellor_view(team)
    db = get_db()
    if team.get("builder_project_id"):
        p = await db.projects.find_one({"_id": team["builder_project_id"]},
                                       {"title": 1, "status": 1, "current_version": 1, "active_run_id": 1})
        out["builder_project"] = {"id": p["_id"], "title": p["title"], "status": p.get("status"),
                                  "version": p.get("current_version", 0), "busy": bool(p.get("active_run_id"))} if p else None
    if team.get("catalog_id"):
        e = await db.catalog.find_one({"_id": team["catalog_id"]}, {"title": 1, "base_project_id": 1})
        out["catalog"] = {"id": e["_id"], "title": e["title"], "has_base": bool(e.get("base_project_id"))} if e else None
    for k in STAGE_KEYS:
        for what in ("ppt", "report"):
            job = out["reviews"][k]["jobs"].get(what)
            if job and job.get("status") == "running" and not job_running(team_id, k, what):
                job["status"] = "failed"
                job["error"] = "Interrupted. Generate again."
    return out


@router.get("/counsellor/teams/{team_id}")
async def team_detail(team_id: str, _: dict = Depends(require_counsellor)):
    return await _team_detail(team_id)


@router.patch("/counsellor/teams/{team_id}")
async def edit_team(team_id: str, body: TeamEdit, _: dict = Depends(require_counsellor)):
    team = await get_team(team_id)
    changes = {k: (v.strip() if isinstance(v, str) else v) for k, v in body.model_dump(exclude_none=True).items()}
    if changes.get("confirmed") is True and not (changes.get("title") or team.get("title")):
        raise HTTPException(409, "The team hasn't chosen a project title yet. Set the title first, then confirm.")
    if "features" in changes:
        feats = []
        for f in changes["features"]:
            text = " ".join(str(f.get("text", "")).split())[:200]
            if text:
                feats.append({"id": str(f.get("id") or f"k{uuid.uuid4().hex[:10]}")[:40], "text": text,
                              "own": bool(f.get("own")), "removed": bool(f.get("removed"))})
        changes["features"] = feats
    if changes.get("confirmed") is True:
        changes["confirmed_at"] = now()
    changes["updated_at"] = now()
    await get_db().teams.update_one({"_id": team_id}, {"$set": changes})
    return await _team_detail(team_id)


@router.delete("/counsellor/teams/{team_id}", status_code=204)
async def delete_team(team_id: str, _: dict = Depends(require_counsellor)):
    team = await get_team(team_id)
    storage = get_storage()
    refs = [p for p in team.get("papers") or []]
    for r in team["reviews"].values():
        refs += [x for x in (r.get("template"), r.get("report_template")) if x]
        refs += [x for x in (r.get("outputs") or {}).values() if x]
    for h in (team.get("modifications") or {}).get("history") or []:
        refs += [x for x in (h.get("outputs") or {}).values() if x]
    for ref in refs:
        await storage.delete(ref["key"])
    await delete_team_project(team)  # the team's own project copy goes too, so the number can start fresh
    await get_db().teams.delete_one({"_id": team_id})
    return Response(status_code=204)


# ---------------------------------------------------------------- reviews


def _stage(key: str) -> dict:
    if key not in BY_KEY:
        raise HTTPException(404, "Unknown review")
    return BY_KEY[key]


class Generate(BaseModel):
    instructions: str = Field(default="", max_length=4000)


class ProjectRun(BaseModel):
    instruction: str = Field(min_length=5, max_length=20000)


class Note(BaseModel):
    note: str = Field(default="", max_length=3000)


class AttachVersion(BaseModel):
    version: int | None = None


@router.post("/counsellor/teams/{team_id}/reviews/{key}/generate/{what}")
async def generate(team_id: str, key: str, what: str, body: Generate, me_: dict = Depends(require_counsellor)):
    _stage(key)
    await start_job(team_id, key, what, body.instructions, me_.get("name") or me_["sub"])
    return await _team_detail(team_id)


@router.get("/counsellor/teams/{team_id}/reviews/{key}/project")
async def project_plan(team_id: str, key: str, _: dict = Depends(require_counsellor)):
    """What starting the project for this review will do, with a default instruction to edit."""
    st = _stage(key)
    if not st["project"]:
        raise HTTPException(400, "This review has no project.")
    team = await get_team(team_id)
    db = get_db()
    existing = None
    if team.get("builder_project_id"):
        existing = await db.projects.find_one({"_id": team["builder_project_id"]}, {"title": 1, "current_version": 1})
    base = None
    if not existing and team.get("catalog_id"):
        entry = await db.catalog.find_one({"_id": team["catalog_id"]})
        if entry and entry.get("base_project_id"):
            base = await db.projects.find_one({"_id": entry["base_project_id"]}, {"title": 1, "current_version": 1})
    if existing:
        mode = "update"
        is_new = not await db.files.count_documents({"project_id": existing["_id"]}, limit=1)
    elif base:
        mode, is_new = "copy", False
    else:
        mode, is_new = "new", True
    return {"mode": mode, "is_new_build": is_new,
            "base": {"id": base["_id"], "title": base["title"], "version": base.get("current_version", 0)} if base else None,
            "project": {"id": existing["_id"], "title": existing["title"],
                        "version": existing.get("current_version", 0)} if existing else None,
            "instruction": default_instruction(team, key, is_new, copied=bool(base) or bool(existing))}


@router.post("/counsellor/teams/{team_id}/reviews/{key}/project")
async def run_project(team_id: str, key: str, body: ProjectRun, me_: dict = Depends(require_counsellor)):
    _stage(key)
    run = await start_project_run(team_id, key, body.instruction, me_.get("name") or me_["sub"])
    return {"run_id": run["_id"], "project_id": run["project_id"], "team": await _team_detail(team_id)}


@router.post("/counsellor/teams/{team_id}/reviews/{key}/link-project")
async def link_project(team_id: str, key: str, _: dict = Depends(require_counsellor)):
    """Create (or copy) the team's builder project without starting a run."""
    _stage(key)
    project, _new = await ensure_builder_project(await get_team(team_id))
    return {"project_id": project["_id"], "team": await _team_detail(team_id)}


@router.post("/counsellor/teams/{team_id}/reviews/{key}/attach-version")
async def attach_version(team_id: str, key: str, body: AttachVersion, me_: dict = Depends(require_counsellor)):
    if not _stage(key)["project"]:
        raise HTTPException(400, "This review has no project.")
    await attach_project_zip(team_id, key, body.version, me_.get("name") or me_["sub"])
    return await _team_detail(team_id)


@router.post("/counsellor/teams/{team_id}/reviews/{key}/upload/{what}")
async def upload_output(team_id: str, key: str, what: str, file: UploadFile = File(...),
                        me_: dict = Depends(require_counsellor)):
    """Replace a generated file with one the counsellor edited by hand."""
    st = _stage(key)
    kinds = {"ppt": "pptx", "report": "report", "zip": "zip"}
    if what not in kinds or (what == "report" and not st["report"]) or (what == "zip" and not st["project"]):
        raise HTTPException(404, "Unknown output")
    await get_team(team_id)
    data, name = await read_upload(file, kinds[what])
    await save_output(team_id, key, what, data, name, me_.get("name") or me_["sub"])
    return await _team_detail(team_id)


@router.delete("/counsellor/teams/{team_id}/reviews/{key}/outputs/{what}")
async def remove_output(team_id: str, key: str, what: str, _: dict = Depends(require_counsellor)):
    _stage(key)
    team = await get_team(team_id)
    if team["reviews"][key]["status"] == "approved":
        raise HTTPException(409, "Undo the approval before removing files.")
    ref = (team["reviews"][key].get("outputs") or {}).get(what)
    await set_review(team_id, key, {f"outputs.{what}": None})
    if ref:
        await get_storage().delete(ref["key"])
    return await _team_detail(team_id)


@router.post("/counsellor/teams/{team_id}/reviews/{key}/approve")
async def approve(team_id: str, key: str, body: Note, me_: dict = Depends(require_counsellor)):
    """Approve what the team submitted. Everything the review produces (project, presentation, report) is then
    generated automatically and appears in the team's portal as each file is ready."""
    _stage(key)
    team = await get_team(team_id)
    review = team["reviews"][key]
    if review["status"] != "submitted":
        raise HTTPException(409, "The team has not submitted this review yet." if review["status"] in ("open", "returned")
                            else "This review is already approved.")
    by = me_.get("name") or me_["sub"]
    fields = {"status": "approved", "approved_at": now(), "approved_by": by, "counsellor_note": body.note.strip()}
    if key == MOD_KEY and review.get("request_status") != "accepted":
        fields.update({"request_status": "accepted", "accepted_at": now(), "accepted_by": by})
    await set_review(team_id, key, fields)
    await auto_generate(team_id, key, by)
    return await _team_detail(team_id)


@router.post("/counsellor/teams/{team_id}/reviews/{key}/retry")
async def retry(team_id: str, key: str, me_: dict = Depends(require_counsellor)):
    """Generate again whatever an approved review is still missing (after a failure)."""
    _stage(key)
    team = await get_team(team_id)
    if team["reviews"][key]["status"] != "approved":
        raise HTTPException(409, "Approve the review first; its files are then generated automatically.")
    await auto_generate(team_id, key, me_.get("name") or me_["sub"])
    return await _team_detail(team_id)


@router.post("/counsellor/teams/{team_id}/reviews/{key}/return")
async def return_review(team_id: str, key: str, body: Note, _: dict = Depends(require_counsellor)):
    _stage(key)
    if not body.note.strip():
        raise HTTPException(400, "Tell the team what to change.")
    fields = {"status": "returned", "counsellor_note": body.note.strip(), "approved_at": None, "approved_by": None}
    if key == MOD_KEY:
        fields.update({"request_status": "returned", "accepted_at": None, "accepted_by": None})
    await set_review(team_id, key, fields)
    return await _team_detail(team_id)


@router.post("/counsellor/teams/{team_id}/modifications/accept")
async def accept_request(team_id: str, body: Note, me_: dict = Depends(require_counsellor)):
    """Accept the team's modification request, so the project can be rebuilt for it."""
    await accept_modification(team_id, body.note, me_.get("name") or me_["sub"])
    return await _team_detail(team_id)


def _history_ref(team: dict, n: int, slot: str) -> dict:
    entry = next((h for h in (team.get("modifications") or {}).get("history") or [] if h.get("n") == n), None)
    ref = ((entry or {}).get("outputs") or {}).get(slot)
    if not ref:
        raise HTTPException(404, "File not found")
    return ref


@router.get("/counsellor/teams/{team_id}/modifications/{n}/preview/{slot}")
async def preview_history_file(team_id: str, n: int, slot: str, _: dict = Depends(require_counsellor)):
    ref = _history_ref(await get_team(team_id), n, slot)
    data = await get_storage().get(ref["key"])
    try:
        out = await asyncio.to_thread(previews.preview, ref.get("name", ""), data)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(422, f"This file could not be read for a preview ({type(e).__name__}).")
    return {"name": ref.get("name"), "size": ref.get("size"), "at": ref.get("at"), "by": ref.get("by"), **out}


@router.get("/counsellor/teams/{team_id}/modifications/{n}/files/{slot}")
async def download_history_file(team_id: str, n: int, slot: str, me_: dict = Depends(require_counsellor)):
    if not can_download(me_):
        raise HTTPException(403, NO_DOWNLOADS)
    return await get_storage().download_response(_history_ref(await get_team(team_id), n, slot))


@router.post("/counsellor/teams/{team_id}/reviews/{key}/reopen")
async def reopen(team_id: str, key: str, _: dict = Depends(require_counsellor)):
    """Undo an approval (files are hidden from the team again) so outputs can be changed."""
    _stage(key)
    team = await get_team(team_id)
    later = [k for k in STAGE_KEYS[STAGE_KEYS.index(key) + 1:] if team["reviews"][k]["status"] != "open"]
    if later:
        raise HTTPException(409, f"The {BY_KEY[later[0]]['label']} has already started.")
    await set_review(team_id, key, {"status": "submitted", "approved_at": None, "approved_by": None})
    return await _team_detail(team_id)


@router.get("/counsellor/teams/{team_id}/reviews/{key}/preview/{slot}")
async def preview_file(team_id: str, key: str, slot: str, _: dict = Depends(require_counsellor)):
    """The contents of a review file as text (slides, report outline, project file list)."""
    _stage(key)
    review = (await get_team(team_id))["reviews"][key]
    ref = review.get(slot) if slot in ("template", "report_template") else (review.get("outputs") or {}).get(slot)
    if not ref:
        raise HTTPException(404, "File not found")
    data = await get_storage().get(ref["key"])
    try:
        out = await asyncio.to_thread(previews.preview, ref.get("name", ""), data)
    except Exception as e:  # noqa: BLE001 - a damaged file should not be a server error
        raise HTTPException(422, f"This file could not be read for a preview ({type(e).__name__}).")
    return {"name": ref.get("name"), "size": ref.get("size"), "at": ref.get("at"), "by": ref.get("by"), **out}


@router.get("/counsellor/teams/{team_id}/files/{key}/{slot}")
async def download(team_id: str, key: str, slot: str, me_: dict = Depends(require_counsellor)):
    if not can_download(me_):
        raise HTTPException(403, NO_DOWNLOADS)
    _stage(key)
    review = (await get_team(team_id))["reviews"][key]
    ref = review.get(slot) if slot in ("template", "report_template") else (review.get("outputs") or {}).get(slot)
    if not ref:
        raise HTTPException(404, "File not found")
    return await get_storage().download_response(ref)


@router.get("/counsellor/teams/{team_id}/papers/{paper_id}")
async def download_paper(team_id: str, paper_id: str, me_: dict = Depends(require_counsellor)):
    if not can_download(me_):
        raise HTTPException(403, NO_DOWNLOADS)
    team = await get_team(team_id)
    paper = next((p for p in team.get("papers") or [] if p["id"] == paper_id), None)
    if not paper:
        raise HTTPException(404, "Paper not found")
    return await get_storage().download_response(paper)
