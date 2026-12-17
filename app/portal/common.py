"""Serializers, request models and upload checks shared by the portal routes."""

from __future__ import annotations

import io
import zipfile
from datetime import datetime

from fastapi import HTTPException, UploadFile
from pydantic import BaseModel, Field

from ..config import get_settings
from .stages import BY_KEY, EDITABLE, STAGE_KEYS, STAGES, empty_review, stage_index

PHONE = r"^\d{10}$"


# ---------------------------------------------------------------- request models


class Member(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    roll: str = Field(min_length=1, max_length=40)


class OwnProject(BaseModel):
    domain: str = Field(default="", max_length=120)  # optional: the team's own project may have none
    title: str = Field(min_length=3, max_length=200)
    description: str = Field(min_length=10, max_length=6000)
    tech_stack: str = Field(default="", max_length=300)


class Registration(BaseModel):
    catalog_id: str | None = None
    own: OwnProject | None = None
    members: list[Member] = Field(min_length=1, max_length=6)
    phone: str = Field(pattern=PHONE)
    email: str = Field(default="", max_length=200)
    college: str = Field(min_length=2, max_length=200)
    degree: str = Field(default="", max_length=80)
    department: str = Field(default="", max_length=200)
    guide: str = Field(default="", max_length=200)
    base_papers: int = Field(default=0, ge=0, le=20)


class Login(BaseModel):
    phone: str = Field(pattern=PHONE)


class ProjectEdit(BaseModel):
    title: str = Field(min_length=3, max_length=200)
    description: str = Field(min_length=10, max_length=6000)


class FeatureItem(BaseModel):
    id: str = Field(min_length=1, max_length=40)
    text: str = Field(min_length=1, max_length=200)
    own: bool = False
    removed: bool = False


class FeaturesUpdate(BaseModel):
    features: list[FeatureItem] = Field(max_length=80)


class ReviewUpdate(BaseModel):
    want_report: bool | None = None
    student_note: str | None = Field(default=None, max_length=3000)


# ---------------------------------------------------------------- serializers


def _iso(v):
    return v.isoformat() if isinstance(v, datetime) else v


def public_ref(ref: dict | None) -> dict | None:
    if not ref:
        return None
    return {k: ref.get(k) for k in ("name", "size", "content_type", "at")}


def review_rules(team: dict, key: str) -> dict:
    """What the team may do in this review right now."""
    reviews = team["reviews"]
    i = stage_index(key)
    prev_ok = i == 0 or reviews[STAGE_KEYS[i - 1]]["status"] == "approved"
    status = reviews[key]["status"]
    unlocked = bool(team.get("confirmed")) and prev_ok
    return {"unlocked": unlocked, "editable": unlocked and status in EDITABLE,
            "locked_reason": None if unlocked else (
                "Confirm your project topic first." if not team.get("confirmed")
                else f"Opens after the {BY_KEY[STAGE_KEYS[i - 1]]['label']} is approved.")}


def features_editable(team: dict) -> bool:
    """Features can be changed until the Second Review is submitted, then again for the Third Review."""
    r = team["reviews"]
    if r["second"]["status"] != "approved":
        return r["second"]["status"] in EDITABLE
    return r["third"]["status"] in EDITABLE


def student_view(team: dict) -> dict:
    reviews = {}
    for st in STAGES:
        k = st["key"]
        r = {**empty_review(), **team["reviews"].get(k, {})}
        approved = r["status"] == "approved"
        inherited = None
        if not r.get("template"):
            for prev in reversed(STAGE_KEYS[: stage_index(k)]):
                if team["reviews"][prev].get("template"):
                    inherited = BY_KEY[prev]["label"]
                    break
        reviews[k] = {
            "status": r["status"],
            "template": public_ref(r.get("template")),
            "report_template": public_ref(r.get("report_template")),
            "template_from": inherited,
            "want_report": r.get("want_report", False),
            "student_note": r.get("student_note", ""),
            "submitted_at": _iso(r.get("submitted_at")),
            "counsellor_note": r.get("counsellor_note", "") if r["status"] in ("returned", "approved") else "",
            "approved_at": _iso(r.get("approved_at")),
            "outputs": {w: public_ref(ref) for w, ref in (r.get("outputs") or {}).items() if ref} if approved else {},
            **review_rules(team, k),
        }
    return {
        "id": team["_id"],
        "phone": team["phone"],
        "email": team.get("email", ""),
        "members": team.get("members", []),
        "college": team.get("college", ""),
        "degree": team.get("degree", ""),
        "department": team.get("department", ""),
        "guide": team.get("guide", ""),
        "base_papers": team.get("base_papers", 0),
        "domain": team.get("domain", ""),
        "title": team.get("title", ""),
        "description": team.get("description", ""),
        "tech_stack": team.get("tech_stack", ""),
        "own": team.get("own", False),
        "confirmed": team.get("confirmed", False),
        "confirmed_at": _iso(team.get("confirmed_at")),
        "features": team.get("features") or [],
        "features_editable": features_editable(team),
        "papers": [{"id": p["id"], **public_ref(p)} for p in team.get("papers") or []],
        "reviews": reviews,
        "stages": [{k: s[k] for k in ("key", "label", "report", "project", "features")} for s in STAGES],
        "created_at": _iso(team.get("created_at")),
    }


def counsellor_view(team: dict) -> dict:
    out = student_view(team)
    for st in STAGES:
        k = st["key"]
        r = team["reviews"][k]
        out["reviews"][k].update({
            "outputs": {w: public_ref(ref) for w, ref in (r.get("outputs") or {}).items() if ref},
            "jobs": r.get("jobs") or {},
            "counsellor_note": r.get("counsellor_note", ""),
            "approved_by": r.get("approved_by"),
            "project_version": r.get("project_version"),
            "features_snapshot": r.get("features_snapshot"),
        })
    out.update({"catalog_id": team.get("catalog_id"), "builder_project_id": team.get("builder_project_id"),
                "crm_lead_id": team.get("crm_lead_id"), "updated_at": _iso(team.get("updated_at"))})
    return out


def team_summary(team: dict) -> dict:
    reviews = {k: {"status": team["reviews"][k]["status"],
                   "jobs": {w: (j or {}).get("status") for w, j in (team["reviews"][k].get("jobs") or {}).items()
                            if w != "project"},
                   "has_ppt": bool((team["reviews"][k].get("outputs") or {}).get("ppt"))}
               for k in STAGE_KEYS}
    lead = (team.get("members") or [{}])[0]
    return {
        "id": team["_id"], "title": team.get("title", ""), "domain": team.get("domain", ""),
        "lead": lead.get("name", ""), "members": len(team.get("members", [])), "phone": team["phone"],
        "college": team.get("college", ""), "confirmed": team.get("confirmed", False), "own": team.get("own", False),
        "builder_project_id": team.get("builder_project_id"), "crm_lead_id": team.get("crm_lead_id"), "reviews": reviews,
        "waiting": [k for k in STAGE_KEYS if team["reviews"][k]["status"] == "submitted"],
        "created_at": _iso(team.get("created_at")), "updated_at": _iso(team.get("updated_at")),
    }


# ---------------------------------------------------------------- uploads


KINDS = {
    "pptx": ((".pptx",), "a PowerPoint file (.pptx). If yours is .ppt, open it in PowerPoint and use File > Save As > .pptx"),
    "docx": ((".docx",), "a Word file (.docx). If yours is .doc, open it in Word and use File > Save As > .docx"),
    "pdf": ((".pdf",), "a PDF file"),
    "report": ((".docx", ".pdf"), "a Word (.docx) or PDF file"),
    "zip": ((".zip",), "a ZIP file"),
}


async def read_upload(file: UploadFile, kind: str) -> tuple[bytes, str]:
    exts, what = KINDS[kind]
    name = (file.filename or "").strip()
    if not name.lower().endswith(exts):
        raise HTTPException(400, f"Upload {what}.")
    limit = get_settings().max_upload_mb * 1024 * 1024
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(413, f"Files are limited to {get_settings().max_upload_mb} MB.")
    if not data:
        raise HTTPException(400, "The file is empty.")
    if name.lower().endswith((".pptx", ".docx", ".zip")):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                names = set(zf.namelist())
        except zipfile.BadZipFile:
            raise HTTPException(400, f"This file is damaged or is not really {what}.")
        if name.lower().endswith(".pptx") and "ppt/presentation.xml" not in names:
            raise HTTPException(400, f"This is not a valid PowerPoint file. Upload {what}.")
        if name.lower().endswith(".docx") and "word/document.xml" not in names:
            raise HTTPException(400, f"This is not a valid Word file. Upload {what}.")
    elif name.lower().endswith(".pdf") and not data.startswith(b"%PDF"):
        raise HTTPException(400, "This is not a valid PDF file.")
    return data, name
