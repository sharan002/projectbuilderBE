"""Server-to-server routes for the CRM (header X-Integration-Key).

The CRM shows its leads in the "Final Year Project" stage, links each one to a team here, and
works the reviews through the counsellor routes (/api/counsellor/...) with the same key. The
CRM checks which leads a user may see; this server trusts the key.
"""

from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..auth import require_integration
from ..config import get_settings
from ..db import get_db
from . import accounts
from .common import Registration, team_summary
from .routes_counsellor import _team_detail
from .routes_student import create_team
from .service import get_team, now
from .stages import STAGE_KEYS, empty_review

router = APIRouter(prefix="/api/integration", dependencies=[Depends(require_integration)])

ACTIVITY_KINDS = ("tool", "status", "check", "done")
TOOL_TEXT = {
    "write_file": "Wrote", "edit_file": "Edited", "read_file": "Read", "delete_file": "Deleted",
    "search_files": "Searched", "list_files": "Listed files", "update_todos": "Updated the task list",
    "check_project": "Ran project checks", "web_search": "Web search", "web_fetch": "Read a web page",
}


def phone10(value: str | None) -> str:
    digits = re.sub(r"\D", "", value or "")
    return digits[-10:] if len(digits) >= 10 else ""


@router.get("/status")
async def status():
    s = get_settings()
    return {"ok": True, "student_gate": s.student_gate_enabled(), "password_login": s.password_login_enabled(),
            "counsellor_downloads": s.counsellor_downloads}


# ---------------------------------------------------------------- leads <-> teams


class LeadRef(BaseModel):
    lead_id: str = Field(min_length=1, max_length=64)
    phone: str = Field(default="", max_length=40)


class Lookup(BaseModel):
    leads: list[LeadRef] = Field(max_length=2000)
    # The CRM sets this only for its admins: they see each student's password.
    with_passwords: bool = False


@router.post("/teams/lookup")
async def lookup(body: Lookup):
    """The team of each lead: linked by lead id, or (for teams that registered before the link
    existed) matched by phone number and linked now."""
    db = get_db()
    ids = [x.lead_id for x in body.leads]
    found: dict[str, dict] = {}
    async for t in db.teams.find({"crm_lead_id": {"$in": ids}}):
        found[t["crm_lead_id"]] = t
    by_phone = {phone10(x.phone): x.lead_id for x in body.leads if x.lead_id not in found and phone10(x.phone)}
    if by_phone:
        async for t in db.teams.find({"phone": {"$in": list(by_phone)}, "crm_lead_id": {"$in": [None, ""]}}):
            lead_id = by_phone[t["phone"]]
            await db.teams.update_one({"_id": t["_id"]}, {"$set": {"crm_lead_id": lead_id}})
            t["crm_lead_id"] = lead_id
            found[lead_id] = t
    out = {}
    for lead_id, t in found.items():
        for k in STAGE_KEYS:
            t.setdefault("reviews", {}).setdefault(k, empty_review())
        out[lead_id] = team_summary(t)
    return {"teams": out, "accounts": await accounts.for_leads(ids, body.with_passwords)}


# ---------------------------------------------------------------- student sign-in accounts


class AccountIn(BaseModel):
    """The sign-in account for a lead's student; password is used only when the account is new."""
    lead_id: str = Field(min_length=1, max_length=64)
    phone: str = Field(min_length=10, max_length=40)
    password: str = Field(min_length=6, max_length=15)  # WhatsApp authentication templates take at most 15
    name: str = Field(default="", max_length=200)
    email: str = Field(default="", max_length=200)
    counsellor: str = Field(default="", max_length=120)


@router.post("/students/accounts")
async def ensure_account(body: AccountIn):
    """-> {created, password, account}. An existing account keeps its (permanent) password, which is
    returned so the CRM can WhatsApp it again."""
    phone = phone10(body.phone)
    if not phone:
        raise HTTPException(400, "The lead has no valid 10-digit phone number.")
    created, acc = await accounts.ensure(phone=phone, password=body.password, lead_id=body.lead_id, name=body.name,
                                         email=body.email, counsellor=body.counsellor)
    return {"created": created, "password": acc.get("password", ""), "account": accounts.view(acc)}


class SentIn(BaseModel):
    ok: bool
    error: str = Field(default="", max_length=500)


@router.post("/students/accounts/{phone}/sent")
async def account_sent(phone: str, body: SentIn):
    """The CRM reports whether the WhatsApp message with the password went out."""
    phone = phone10(phone)
    if not phone or not await accounts.get(phone):
        raise HTTPException(404, "Account not found")
    await accounts.mark_sent(phone, body.ok, body.error)
    return {"account": accounts.view(await accounts.get(phone))}


class TeamForLead(Registration):
    lead_id: str = Field(min_length=1, max_length=64)
    counsellor: str = Field(default="", max_length=120)


@router.post("/teams", status_code=201)
async def create_for_lead(body: TeamForLead):
    """A counsellor sets up the team for a lead from the CRM; the students then sign in to it."""
    db = get_db()
    if await db.teams.find_one({"crm_lead_id": body.lead_id}, {"_id": 1}):
        raise HTTPException(409, "This lead already has a team.")
    existing = await db.teams.find_one({"phone": body.phone}, {"_id": 1, "crm_lead_id": 1})
    if existing:
        if existing.get("crm_lead_id"):
            raise HTTPException(409, "A team with this phone number is already linked to another lead.")
        await db.teams.update_one({"_id": existing["_id"]}, {"$set": {
            "crm_lead_id": body.lead_id, "crm_counsellor": body.counsellor or None, "updated_at": now()}})
        return await _team_detail(existing["_id"])
    team = await create_team(body, {"crm_lead_id": body.lead_id, "crm_counsellor": body.counsellor or None})
    return await _team_detail(team["_id"])


class ConfirmIn(BaseModel):
    lead_id: str = Field(min_length=1, max_length=64)


@router.post("/teams/confirm")
async def confirm_registration(body: ConfirmIn):
    """A CRM admin confirmed the payment of a student who registered through the public form: their team
    stops waiting, so the student can sign in (the CRM sends the password). -> {confirmed: teams unlocked}"""
    res = await get_db().teams.update_many(
        {"crm_lead_id": body.lead_id, "awaiting_confirmation": True},
        {"$set": {"awaiting_confirmation": False, "registration_confirmed_at": now(), "updated_at": now()}})
    return {"confirmed": res.modified_count}


@router.get("/teams/{team_id}/owner")
async def owner(team_id: str):
    team = await db_team(team_id)
    return {"team_id": team["_id"], "crm_lead_id": team.get("crm_lead_id"), "phone": team.get("phone")}


async def db_team(team_id: str) -> dict:
    team = await get_db().teams.find_one({"_id": team_id}, {"crm_lead_id": 1, "phone": 1})
    if not team:
        raise HTTPException(404, "Team not found")
    return team


# ---------------------------------------------------------------- build progress


def _line(ev: dict) -> dict | None:
    d, kind = ev.get("data") or {}, ev["kind"]
    text, ok = "", True
    if kind == "tool":
        name = d.get("name", "")
        if name in ("read_file", "list_files", "search_files"):
            return None  # too chatty for a progress view
        ok = bool(d.get("ok", True))
        if name == "finish":
            text = "Finished" if ok else "Tried to finish: checks failed, fixing"
        else:
            text = f"{TOOL_TEXT.get(name, name)} {d.get('path') or ''}".strip()
    elif kind == "status":
        text = str(d.get("text", ""))
    elif kind == "check":
        ok = bool(d.get("ok"))
        text = f"{'Final check' if d.get('final') else 'Check'}: {d.get('errors', 0)} error(s), {d.get('warnings', 0)} warning(s)"
    elif kind == "done":
        ok = d.get("status") == "succeeded"
        text = (f"Completed: version {d['version']}" if d.get("version") else "Completed") if ok \
            else f"{d.get('status', 'stopped')}: {d.get('error') or ''}".strip(": ")
    return {"seq": ev["seq"], "at": ev["at"].isoformat(), "kind": kind, "text": text[:300], "ok": ok}


@router.get("/teams/{team_id}/activity")
async def activity(team_id: str):
    """The team project's current (or latest) builder run: status, task list and recent steps."""
    team = await get_team(team_id)
    db = get_db()
    pid = team.get("builder_project_id")
    project = await db.projects.find_one({"_id": pid}, {"title": 1, "status": 1, "current_version": 1,
                                                        "active_run_id": 1}) if pid else None
    if not project:
        return {"project": None, "run": None, "todos": [], "files_touched": 0, "lines": []}
    run = None
    if project.get("active_run_id"):
        run = await db.runs.find_one({"_id": project["active_run_id"]})
    if not run:
        run = await db.runs.find_one({"project_id": pid}, sort=[("started_at", -1)])
    info = {"id": project["_id"], "title": project["title"], "status": project.get("status"),
            "version": project.get("current_version", 0), "busy": bool(project.get("active_run_id"))}
    if not run:
        return {"project": info, "run": None, "todos": [], "files_touched": 0, "lines": []}
    events = [e async for e in db.run_events.find({"run_id": run["_id"], "kind": {"$in": list(ACTIVITY_KINDS)}})
              .sort("seq", -1).limit(60)]
    lines = [x for x in (_line(e) for e in reversed(events)) if x][-30:]
    todos_ev = await db.run_events.find_one({"run_id": run["_id"], "kind": "todos"}, sort=[("seq", -1)])
    touched = await db.run_events.distinct("data.path", {"run_id": run["_id"], "kind": "file"})
    return {
        "project": info,
        "run": {"id": run["_id"], "kind": run.get("kind"), "status": run.get("status"),
                "started_at": run["started_at"].isoformat() if run.get("started_at") else None,
                "finished_at": run["finished_at"].isoformat() if run.get("finished_at") else None,
                "version": run.get("version"), "error": run.get("error"), "turns": run.get("turns", 0)},
        "todos": [{"content": t.get("content", ""), "status": t.get("status", "")}
                  for t in ((todos_ev or {}).get("data") or {}).get("todos") or []][:40],
        "files_touched": len(touched),
        "lines": lines,
    }
