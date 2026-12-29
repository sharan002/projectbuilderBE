"""Serializers, request models and upload checks shared by the portal routes."""

from __future__ import annotations

import io
import zipfile
from datetime import datetime

from fastapi import HTTPException, UploadFile
from pydantic import BaseModel, Field

from ..config import get_settings
from .stages import (BY_KEY, EDITABLE, MOD_KEY, STAGE_KEYS, STAGES, empty_review, feature_baseline, modification_count,
                     stage_index)

PHONE = r"^\d{10}$"


# ---------------------------------------------------------------- request models


class Member(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    roll: str = Field(min_length=1, max_length=40)


class MemberDraft(BaseModel):
    """A member as the team fills it in the portal: the roll number may still be missing."""
    name: str = Field(min_length=1, max_length=120)
    roll: str = Field(default="", max_length=40)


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


MAX_CHOICES = 10  # titles a student can shortlist on the /choose-title form


class TitleChoice(BaseModel):
    """One shortlisted project: a suggested idea, or a catalogue project (catalog_id)."""
    title: str = Field(min_length=3, max_length=200)
    description: str = Field(default="", max_length=6000)
    domain: str = Field(default="", max_length=120)
    catalog_id: str | None = Field(default=None, max_length=64)


class ChooseLead(BaseModel):
    """Step 1 of the public form at /choose-title: the student's details. Saved as an "Unpaid" lead in the
    CRM before any title is suggested, so the details are kept even if the student goes no further."""
    name: str = Field(min_length=1, max_length=120)
    phone: str = Field(pattern=PHONE)
    college: str = Field(min_length=2, max_length=200)
    degree: str = Field(min_length=1, max_length=80)
    department: str = Field(min_length=2, max_length=200)
    interest: str = Field(default="", max_length=120)  # field of interest (optional)


class ChooseTitle(ChooseLead):
    """The public form at /choose-title, sent: the student's details and the project titles they shortlisted.
    They pick one of the titles and confirm it in the portal after signing in."""
    choices: list[TitleChoice] = Field(min_length=1, max_length=MAX_CHOICES)


class ChooseTitleSignedIn(BaseModel):
    """The /choose-title form for a signed-in student without a team (enrolled directly in the CRM): the
    same details and shortlist, without the phone number (the sign-in's own)."""
    name: str = Field(min_length=1, max_length=120)
    college: str = Field(min_length=2, max_length=200)
    degree: str = Field(min_length=1, max_length=80)
    department: str = Field(min_length=2, max_length=200)
    interest: str = Field(default="", max_length=120)
    choices: list[TitleChoice] = Field(min_length=1, max_length=MAX_CHOICES)


class ChoicePick(BaseModel):
    id: str = Field(min_length=1, max_length=40)


class TeamDetails(BaseModel):
    """The team's own details, filled in the portal until the topic is confirmed."""
    members: list[MemberDraft] = Field(min_length=1, max_length=6)
    guide: str = Field(default="", max_length=200)
    email: str = Field(default="", max_length=200)


class Login(BaseModel):
    phone: str = Field(pattern=PHONE)
    # Required while the CRM integration is on (the password the CRM sent on WhatsApp); ignored without it.
    password: str = Field(default="", max_length=128)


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
    """Features can be changed until the Second Review is submitted, then again while the team prepares a
    modification request (not while one is with the counsellor)."""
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
            # approved: files still being generated, and whether something went wrong (the counsellor retries)
            "preparing": _preparing(team["_id"], r) if approved else [],
            "delayed": bool(_problems(r)) if approved else False,
            **review_rules(team, k),
        }
        if k == MOD_KEY:
            before = feature_baseline(team)
            now_on = [f["text"] for f in team.get("features") or [] if not f.get("removed")]
            reviews[k].update({
                "request_no": r.get("request_no"), "request_status": r.get("request_status"),
                "request_added": r.get("request_added") or [], "request_removed": r.get("request_removed") or [],
                "accepted_at": _iso(r.get("accepted_at")),
                # what a request sent now would change (shown while the team prepares it)
                "pending_added": [f for f in now_on if f not in before] if before else [],
                "pending_removed": [f for f in before if f not in now_on],
            })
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
        "interest": team.get("interest", ""),
        # the titles shortlisted on /choose-title; choice_id is the one the team picked (title is "" until then)
        "title_choices": [{k: c.get(k) for k in ("id", "title", "description", "domain", "catalog_id")}
                          for c in team.get("title_choices") or []],
        "choice_id": team.get("choice_id"),
        "confirmed": team.get("confirmed", False),
        "confirmed_at": _iso(team.get("confirmed_at")),
        "features": team.get("features") or [],
        "features_editable": features_editable(team),
        "papers": [{"id": p["id"], **public_ref(p)} for p in team.get("papers") or []],
        "reviews": reviews,
        "stages": [{k: s[k] for k in ("key", "label", "report", "project", "features")} for s in STAGES],
        "modifications": modifications_view(team, released_only=True),
        "created_at": _iso(team.get("created_at")),
    }


def _preparing(team_id: str, review: dict) -> list[str]:
    from .service import preparing

    return preparing(team_id, review)


def _problems(review: dict) -> list[str]:
    from .service import problems

    return problems(review)


def modifications_view(team: dict, released_only: bool = False) -> dict:
    """The team's modification requests: how many were sent, and the earlier released rounds."""
    history = []
    for h in (team.get("modifications") or {}).get("history") or []:
        history.append({
            "n": h.get("n"), "requested_at": _iso(h.get("requested_at")), "note": h.get("note", ""),
            "added": h.get("added") or [], "removed": h.get("removed") or [],
            "accepted_at": _iso(h.get("accepted_at")), "approved_at": _iso(h.get("approved_at")),
            "counsellor_note": h.get("counsellor_note", ""), "project_version": h.get("project_version"),
            "outputs": {w: public_ref(ref) for w, ref in (h.get("outputs") or {}).items() if ref},
            **({} if released_only else {"accepted_by": h.get("accepted_by"), "approved_by": h.get("approved_by")}),
        })
    return {"count": modification_count(team), "released": len(history), "history": history}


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
            "auto": r.get("auto"),
            "problems": _problems(r) if r["status"] == "approved" else [],
        })
        if k == MOD_KEY:
            out["reviews"][k]["accepted_by"] = r.get("accepted_by")
    out["modifications"] = modifications_view(team)
    out.update({"catalog_id": team.get("catalog_id"), "builder_project_id": team.get("builder_project_id"),
                "crm_lead_id": team.get("crm_lead_id"), "updated_at": _iso(team.get("updated_at"))})
    return out


def display_title(team: dict) -> str:
    """The team's title, or (before they pick one of their shortlisted titles) a line naming the shortlist."""
    if team.get("title"):
        return team["title"]
    titles = [c.get("title", "") for c in team.get("title_choices") or [] if c.get("title")]
    text = f"Title not chosen yet: {' / '.join(titles)}" if titles else "Title not chosen yet"
    return text if len(text) <= 200 else text[:199] + "…"


def team_summary(team: dict) -> dict:
    reviews = {k: {"status": team["reviews"][k]["status"],
                   "jobs": {w: (j or {}).get("status") for w, j in (team["reviews"][k].get("jobs") or {}).items()
                            if w != "project"},
                   "has_ppt": bool((team["reviews"][k].get("outputs") or {}).get("ppt"))}
               for k in STAGE_KEYS}
    lead = (team.get("members") or [{}])[0]
    mod = team["reviews"][MOD_KEY]
    return {
        "id": team["_id"], "title": display_title(team), "domain": team.get("domain", ""),
        "title_chosen": bool(team.get("title")),
        "title_choices": [c.get("title", "") for c in team.get("title_choices") or []],
        "lead": lead.get("name", ""), "members": len(team.get("members", [])), "phone": team["phone"],
        "college": team.get("college", ""), "confirmed": team.get("confirmed", False), "own": team.get("own", False),
        "builder_project_id": team.get("builder_project_id"), "crm_lead_id": team.get("crm_lead_id"), "reviews": reviews,
        # registered through the public form and not confirmed (paid) yet in the CRM: no sign-in
        "awaiting_confirmation": bool(team.get("awaiting_confirmation")),
        "waiting": [k for k in STAGE_KEYS if team["reviews"][k]["status"] == "submitted"],
        "modifications": {"count": modification_count(team), "status": mod["status"],
                          "request_status": mod.get("request_status"),
                          "released": len((team.get("modifications") or {}).get("history") or [])},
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
