"""Routes for student teams: catalogue, registration, sign-in, project, features and reviews."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, File, HTTPException, Response, UploadFile
from pymongo.errors import DuplicateKeyError

from ..auth import clear_session, require_student, set_session
from ..config import get_settings
from ..crm import require_fyp_lead
from ..db import get_db
from ..storage import file_ref, get_storage
from .common import (FeaturesUpdate, Login, ProjectEdit, Registration, ReviewUpdate, features_editable,
                     read_upload, review_rules, student_view)
from .service import get_team, now, review_template, set_review
from .stages import BY_KEY, STAGE_KEYS, empty_review

router = APIRouter(prefix="/api")


async def current_team(session: dict = Depends(require_student)) -> dict:
    team = await get_db().teams.find_one({"_id": session["sub"]})
    if not team:
        raise HTTPException(401, "Your team was not found. Sign in again.")
    return await get_team(team["_id"])


def stage_or_404(key: str) -> dict:
    if key not in BY_KEY:
        raise HTTPException(404, "Unknown review")
    return BY_KEY[key]


# ---------------------------------------------------------------- catalogue (public)


@router.get("/catalog")
async def public_catalog():
    """Published projects grouped by domain, for the registration screens."""
    domains: dict[str, list] = {}
    async for e in get_db().catalog.find({"published": True}).sort([("domain", 1), ("title", 1)]):
        domains.setdefault(e["domain"], []).append({
            "id": e["_id"], "title": e["title"], "description": e.get("description", ""),
            "tech_stack": e.get("tech_stack", ""), "features": e.get("features", []),
        })
    return [{"domain": d, "projects": items} for d, items in domains.items()]


# ---------------------------------------------------------------- registration and sign-in


async def create_team(body: Registration, extra: dict | None = None) -> dict:
    """Insert a new team from a registration (by the team itself, or by a counsellor in the CRM)."""
    db = get_db()
    if body.catalog_id:
        entry = await db.catalog.find_one({"_id": body.catalog_id, "published": True})
        if not entry:
            raise HTTPException(400, "This project is no longer available. Choose another one.")
        project = {"domain": entry["domain"], "title": entry["title"], "description": entry.get("description", ""),
                   "tech_stack": entry.get("tech_stack", ""), "catalog_id": entry["_id"], "own": False,
                   "features": [{"id": f"c{i}", "text": t, "own": False, "removed": False}
                                for i, t in enumerate(entry.get("features", []))]}
    elif body.own:
        project = {"domain": body.own.domain.strip(), "title": body.own.title.strip(),
                   "description": body.own.description.strip(), "tech_stack": "", "catalog_id": None,
                   "own": True, "features": []}
    else:
        raise HTTPException(400, "Choose a project or describe your own.")
    team = {
        "_id": uuid.uuid4().hex,
        "phone": body.phone,
        "email": body.email.strip(),
        "members": [{"name": m.name.strip(), "roll": m.roll.strip().upper()} for m in body.members],
        "college": body.college.strip(),
        "department": body.department.strip(),
        "guide": body.guide.strip(),
        "base_papers": body.base_papers,
        **project,
        "confirmed": False,
        "confirmed_at": None,
        "papers": [],
        "builder_project_id": None,
        "reviews": {k: empty_review() for k in STAGE_KEYS},
        **(extra or {}),
        "created_at": now(),
        "updated_at": now(),
    }
    try:
        await db.teams.insert_one(team)
    except DuplicateKeyError:
        raise HTTPException(409, "This phone number is already registered. Please sign in.")
    return team


def crm_fields(lead: dict | None) -> dict:
    """Team fields that link it to its CRM lead."""
    if not lead:
        return {}
    return {"crm_lead_id": str(lead.get("id") or "") or None, "crm_counsellor": lead.get("counsellor") or None}


@router.post("/student/register", status_code=201)
async def register(body: Registration, response: Response):
    lead = await require_fyp_lead(body.phone)
    team = await create_team(body, crm_fields(lead))
    set_session(response, "student", team["_id"], team["members"][0]["name"])
    return student_view(await get_team(team["_id"]))


@router.post("/student/login")
async def login(body: Login, response: Response):
    team = await get_db().teams.find_one({"phone": body.phone}, {"members": 1, "crm_lead_id": 1})
    if not team:
        raise HTTPException(404, "We couldn't find a team registered with this number.")
    lead = await require_fyp_lead(body.phone)
    if lead and str(lead.get("id") or "") and team.get("crm_lead_id") != str(lead["id"]):
        await get_db().teams.update_one({"_id": team["_id"]}, {"$set": crm_fields(lead)})
    set_session(response, "student", team["_id"], (team.get("members") or [{}])[0].get("name", ""))
    return student_view(await get_team(team["_id"]))


@router.post("/student/logout")
async def logout(response: Response):
    clear_session(response, "student")
    return {"ok": True}


@router.get("/student/me")
async def me(team: dict = Depends(current_team)):
    return student_view(team)


# ---------------------------------------------------------------- project topic


@router.patch("/student/me/project")
async def edit_project(body: ProjectEdit, team: dict = Depends(current_team)):
    if team.get("confirmed"):
        raise HTTPException(409, "Your topic is confirmed and can no longer be changed. Ask your counsellor if it must change.")
    await get_db().teams.update_one({"_id": team["_id"]}, {"$set": {
        "title": body.title.strip(), "description": body.description.strip(), "updated_at": now()}})
    return student_view(await get_team(team["_id"]))


@router.post("/student/me/confirm")
async def confirm(team: dict = Depends(current_team)):
    if not team.get("confirmed"):
        await get_db().teams.update_one({"_id": team["_id"]}, {"$set": {
            "confirmed": True, "confirmed_at": now(), "updated_at": now()}})
    return student_view(await get_team(team["_id"]))


# ---------------------------------------------------------------- features


@router.put("/student/me/features")
async def save_features(body: FeaturesUpdate, team: dict = Depends(current_team)):
    if not features_editable(team):
        raise HTTPException(409, "Features are locked while your counsellor prepares this review.")
    known = {f["id"]: f for f in team.get("features") or []}
    out, seen = [], set()
    for f in body.features:
        text = " ".join(f.text.split())
        if not text or text.lower() in seen:
            continue
        seen.add(text.lower())
        base = known.get(f.id)
        own = base["own"] if base else True  # the team can't turn its own items into suggestions
        if base and not base["own"]:
            text = base["text"]  # suggested features can be removed, not renamed
        out.append({"id": f.id if base else f"u{uuid.uuid4().hex[:10]}", "text": text, "own": own,
                    "removed": bool(f.removed) and not own})
    await get_db().teams.update_one({"_id": team["_id"]}, {"$set": {"features": out, "updated_at": now()}})
    return student_view(await get_team(team["_id"]))


# ---------------------------------------------------------------- base papers


@router.post("/student/me/papers", status_code=201)
async def upload_paper(file: UploadFile = File(...), team: dict = Depends(current_team)):
    if len(team.get("papers") or []) >= get_settings().max_papers:
        raise HTTPException(400, f"You can upload at most {get_settings().max_papers} base papers.")
    data, name = await read_upload(file, "pdf")
    storage = get_storage()
    key = storage.new_key("teams", team["_id"], "papers", filename=name)
    await storage.put(key, data, name)
    paper = {"id": uuid.uuid4().hex[:12], **file_ref(key, name, len(data), "team")}
    await get_db().teams.update_one({"_id": team["_id"]}, {"$push": {"papers": paper}, "$set": {"updated_at": now()}})
    return student_view(await get_team(team["_id"]))


@router.delete("/student/me/papers/{paper_id}")
async def delete_paper(paper_id: str, team: dict = Depends(current_team)):
    paper = next((p for p in team.get("papers") or [] if p["id"] == paper_id), None)
    if not paper:
        raise HTTPException(404, "Paper not found")
    await get_db().teams.update_one({"_id": team["_id"]}, {"$pull": {"papers": {"id": paper_id}}})
    await get_storage().delete(paper["key"])
    return student_view(await get_team(team["_id"]))


@router.get("/student/me/papers/{paper_id}")
async def download_paper(paper_id: str, team: dict = Depends(current_team)):
    paper = next((p for p in team.get("papers") or [] if p["id"] == paper_id), None)
    if not paper:
        raise HTTPException(404, "Paper not found")
    return await get_storage().download_response(paper)


# ---------------------------------------------------------------- reviews


def _require_editable(team: dict, key: str) -> None:
    rules = review_rules(team, key)
    if not rules["unlocked"]:
        raise HTTPException(409, rules["locked_reason"])
    if not rules["editable"]:
        raise HTTPException(409, "This review has been submitted. Your counsellor is preparing it.")


@router.post("/student/me/reviews/{key}/upload/{slot}")
async def upload_review_file(key: str, slot: str, file: UploadFile = File(...), team: dict = Depends(current_team)):
    st = stage_or_404(key)
    if slot not in ("template", "report_template") or (slot == "report_template" and not st["report"]):
        raise HTTPException(404, "Unknown file")
    _require_editable(team, key)
    data, name = await read_upload(file, "pptx" if slot == "template" else "docx")
    storage = get_storage()
    skey = storage.new_key("teams", team["_id"], key, slot, filename=name)
    await storage.put(skey, data, name)
    old = team["reviews"][key].get(slot)
    fields = {slot: file_ref(skey, name, len(data), "team")}
    if slot == "report_template":
        fields["want_report"] = True
    await set_review(team["_id"], key, fields)
    if old:
        await storage.delete(old["key"])
    return student_view(await get_team(team["_id"]))


@router.delete("/student/me/reviews/{key}/upload/{slot}")
async def remove_review_file(key: str, slot: str, team: dict = Depends(current_team)):
    stage_or_404(key)
    if slot not in ("template", "report_template"):
        raise HTTPException(404, "Unknown file")
    _require_editable(team, key)
    old = team["reviews"][key].get(slot)
    await set_review(team["_id"], key, {slot: None})
    if old:
        await get_storage().delete(old["key"])
    return student_view(await get_team(team["_id"]))


@router.patch("/student/me/reviews/{key}")
async def update_review(key: str, body: ReviewUpdate, team: dict = Depends(current_team)):
    st = stage_or_404(key)
    _require_editable(team, key)
    fields = {}
    if body.want_report is not None and st["report"]:
        fields["want_report"] = body.want_report
    if body.student_note is not None:
        fields["student_note"] = body.student_note.strip()
    if fields:
        await set_review(team["_id"], key, fields)
    return student_view(await get_team(team["_id"]))


@router.post("/student/me/reviews/{key}/submit")
async def submit_review(key: str, team: dict = Depends(current_team)):
    st = stage_or_404(key)
    _require_editable(team, key)
    if not review_template(team, key):
        raise HTTPException(400, "Upload your college's PPT template first.")
    if st["features"] and not [f for f in team.get("features") or [] if not f.get("removed")]:
        raise HTTPException(400, "Add your project's features before you submit this review.")
    await set_review(team["_id"], key, {"status": "submitted", "submitted_at": now(), "counsellor_note": ""})
    return student_view(await get_team(team["_id"]))


@router.get("/student/me/reviews/{key}/files/{slot}")
async def download_review_file(key: str, slot: str, team: dict = Depends(current_team)):
    stage_or_404(key)
    review = team["reviews"][key]
    if slot in ("template", "report_template"):
        ref = review.get(slot)
    elif slot in ("ppt", "report", "zip"):
        if review["status"] != "approved":
            raise HTTPException(403, "This file is released after your counsellor approves the review.")
        ref = (review.get("outputs") or {}).get(slot)
    else:
        raise HTTPException(404, "Unknown file")
    if not ref:
        raise HTTPException(404, "File not found")
    return await get_storage().download_response(ref)
