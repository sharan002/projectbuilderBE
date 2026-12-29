"""Routes for student teams: catalogue, registration, sign-in, project, features and reviews."""

from __future__ import annotations

import re
import uuid

from fastapi import APIRouter, Depends, File, HTTPException, Request, Response, UploadFile
from pydantic import BaseModel, Field
from pymongo.errors import DuplicateKeyError

from ..auth import clear_session, require_student, set_session
from ..config import get_settings
from ..crm import apply_lead, lead_exists, notify_counsellor, require_fyp_lead
from ..db import get_db
from ..storage import file_ref, get_storage
from .common import (ChoicePick, ChooseLead, ChooseTitle, ChooseTitleSignedIn, FeaturesUpdate, Login, ProjectEdit, Registration, ReviewUpdate,
                     TeamDetails, TitleChoice, features_editable, read_upload, review_rules, student_view)
from .service import get_team, now, review_template, set_review, start_new_modification, submit_modification
from .stages import BY_KEY, MOD_KEY, STAGE_KEYS, empty_review
from . import accounts, assistant, suggest

router = APIRouter(prefix="/api")


ACCOUNT_SUB = "acct:"  # session subject of a student who signed in but has not registered a project yet


async def resolve_session(session: dict) -> tuple[dict | None, str | None]:
    """(account, team id) behind a student session. The subject is the team id, or "acct:<phone>" until
    the team is registered; the account is None for phone-only sign-in (no CRM integration)."""
    sub = str(session.get("sub") or "")
    if sub.startswith(ACCOUNT_SUB):
        acc = await accounts.get(sub[len(ACCOUNT_SUB):])
        if not acc:
            raise HTTPException(401, "Your account was not found. Sign in again.")
        team = await accounts.team_for(acc)
        return acc, team["_id"] if team else None
    team = await get_db().teams.find_one({"_id": sub}, {"_id": 1, "phone": 1})
    if not team:
        raise HTTPException(401, "Your team was not found. Sign in again.")
    return await accounts.get(session.get("ph") or team.get("phone", "")), team["_id"]


async def current_team(session: dict = Depends(require_student)) -> dict:
    _, team_id = await resolve_session(session)
    if not team_id:
        raise HTTPException(409, "Register your project first.")
    return await get_team(team_id)


async def session_state(acc: dict | None, team_id: str | None) -> dict:
    """{account, team}: team is None until the student registers their project."""
    return {"account": accounts.view(acc), "team": student_view(await get_team(team_id)) if team_id else None}


def start_session(response: Response, acc: dict | None, team: dict | None) -> None:
    name = ((team or {}).get("members") or [{}])[0].get("name", "") or (acc or {}).get("name", "")
    if team:
        set_session(response, "student", team["_id"], name, {"ph": acc["_id"]} if acc else None)
    else:
        set_session(response, "student", ACCOUNT_SUB + acc["_id"], name, {"ph": acc["_id"]})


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


class IdeasRequest(BaseModel):
    """Any mix of these; at least a domain, a department or a description of the project they want."""
    domain: str = Field(default="", max_length=120)
    degree: str = Field(default="", max_length=80)
    department: str = Field(default="", max_length=200)
    description: str = Field(default="", max_length=1500)
    interests: str = Field(default="", max_length=300)
    exclude: list[str] = Field(default_factory=list, max_length=60)


_CLIENT_ID = re.compile(r"[A-Za-z0-9-]{16,64}")


def _client_ip(request: Request) -> str:
    return request.headers.get("x-real-ip") or (request.client.host if request.client else "unknown")


def _quota_key(request: Request) -> str:
    """Whose allowance of ideas a request counts against: the browser's own id (students in one college
    share an IP address), or the IP address when the browser sends none."""
    cid = request.headers.get("x-client-id") or ""
    return f"c:{cid}" if _CLIENT_ID.fullmatch(cid) else f"ip:{_client_ip(request)}"


@router.post("/catalog/ideas")
async def project_ideas(body: IdeasRequest, request: Request):
    """AI project ideas with a brief introduction, for the registration screens (public).

    -> {ideas: [{title, intro, domain}], used, limit, reset_at}: at most suggest.IDEA_LIMIT ideas per browser
    every suggest.IDEA_WINDOW, counted from its first suggestion."""
    brief = suggest.idea_brief(body.domain, body.degree, body.department, body.description, body.interests)
    return await suggest.project_ideas(brief, body.exclude, _client_ip(request), _quota_key(request))


@router.get("/catalog/ideas/quota")
async def project_ideas_quota(request: Request):
    """How many suggestions this browser has seen: {used, limit, reset_at (null when no window is open)}."""
    return await suggest.idea_quota(_quota_key(request))


@router.get("/catalog/limits")
async def registration_limits():
    """Limits the registration screens check before sign-in (base papers are uploaded right after)."""
    s = get_settings()
    return {"max_papers": s.max_papers, "max_upload_mb": s.max_upload_mb}


# ---------------------------------------------------------------- registration and sign-in


GONE = "This project is no longer available. Choose another one."


def catalog_project(entry: dict) -> dict:
    """Team project fields for a catalogue entry."""
    return {"domain": entry["domain"], "title": entry["title"], "description": entry.get("description", ""),
            "tech_stack": entry.get("tech_stack", ""), "catalog_id": entry["_id"], "own": False,
            "features": [{"id": f"c{i}", "text": t, "own": False, "removed": False}
                         for i, t in enumerate(entry.get("features", []))]}


def choice_project(choice: dict) -> dict:
    """Team project fields for a title shortlisted on /choose-title (catalogue ones are copied in full there)."""
    if choice.get("catalog_id"):
        return {"domain": choice.get("domain", ""), "title": choice["title"], "description": choice.get("description", ""),
                "tech_stack": choice.get("tech_stack", ""), "catalog_id": choice["catalog_id"], "own": False,
                "features": [{"id": f"c{i}", "text": t, "own": False, "removed": False}
                             for i, t in enumerate(choice.get("features") or [])]}
    return {"domain": choice.get("domain", ""), "title": choice["title"], "description": choice.get("description", ""),
            "tech_stack": "", "catalog_id": None, "own": True, "features": []}


async def create_team(body: Registration, extra: dict | None = None) -> dict:
    """Insert a new team from a registration (by the team itself, or by a counsellor in the CRM)."""
    db = get_db()
    if body.catalog_id:
        entry = await db.catalog.find_one({"_id": body.catalog_id, "published": True})
        if not entry:
            raise HTTPException(400, GONE)
        project = catalog_project(entry)
    elif body.own:
        project = {"domain": body.own.domain.strip(), "title": body.own.title.strip(),
                   "description": body.own.description.strip(), "tech_stack": body.own.tech_stack.strip(),
                   "catalog_id": None, "own": True, "features": []}
    else:
        raise HTTPException(400, "Choose a project or describe your own.")
    team = {
        "_id": uuid.uuid4().hex,
        "phone": body.phone,
        "email": body.email.strip(),
        "members": [{"name": m.name.strip(), "roll": m.roll.strip().upper()} for m in body.members],
        "college": body.college.strip(),
        "degree": body.degree.strip(),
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
    return await insert_team(team)


async def insert_team(team: dict) -> dict:
    try:
        await get_db().teams.insert_one(team)
    except DuplicateKeyError:
        raise HTTPException(409, "This phone number is already registered. Please sign in.")
    return team


def crm_fields(lead: dict | None) -> dict:
    """Team fields that link it to its CRM lead."""
    if not lead:
        return {}
    return {"crm_lead_id": str(lead.get("id") or "") or None, "crm_counsellor": lead.get("counsellor") or None}


@router.get("/student/auth")
async def auth_mode():
    """How students sign in: with passwords (sent by the CRM on WhatsApp; registration only after sign-in)
    or with the phone number alone (public registration)."""
    return {"passwords": get_settings().student_passwords_enabled()}


@router.post("/student/register", status_code=201)
async def register(body: Registration, request: Request, response: Response):
    if not get_settings().student_passwords_enabled():
        lead = await require_fyp_lead(body.phone)
        team = await create_team(body, crm_fields(lead))
        set_session(response, "student", team["_id"], team["members"][0]["name"])
        return student_view(await get_team(team["_id"]))
    # Passwords: the student signed in with the password the CRM sent, and registers for that phone number.
    session = await require_student(request)
    acc, team_id = await resolve_session(session)
    if team_id:
        raise HTTPException(409, "Your project is already registered.")
    if not acc:
        raise HTTPException(401, "Please sign in.")
    phone = acc["_id"]
    lead = await require_fyp_lead(phone)
    link = crm_fields(lead) or {"crm_lead_id": acc.get("lead_id"), "crm_counsellor": acc.get("counsellor")}
    team = await create_team(body.model_copy(update={"phone": phone}), link)
    start_session(response, acc, team)
    return student_view(await get_team(team["_id"]))


# ---------------------------------------------------------------- public registration form (before sign-in)

# A team registered through the form waits (awaiting_confirmation) until a CRM admin confirms the student's
# payment in the Final Year Project tab ("Unpaid"); the CRM then sends the sign-in password on WhatsApp.
AWAITING = ("Your registration has been received. You can sign in once our team confirms it: "
            "your password will be sent to you on WhatsApp.")
_apply_limit = suggest.RateLimiter(30, 3600)   # per IP address (a college lab shares one)
_apply_global = suggest.RateLimiter(300, 3600)  # everyone together


async def archive_team(team_id: str, reason: str) -> None:
    """Move a team out of `teams` into `teams_archived` (kept, not deleted), freeing its phone number."""
    db = get_db()
    team = await db.teams.find_one({"_id": team_id})
    if not team:
        return
    await db.teams_archived.replace_one({"_id": team_id}, {**team, "archived_at": now(), "archived_reason": reason}, upsert=True)
    await db.teams.delete_one({"_id": team_id})


def _line(text: str) -> str:
    return " ".join((text or "").split())


async def _shortlist(choices: list[TitleChoice]) -> list[dict]:
    """The shortlisted titles as stored on the team, each with an id. Duplicates are dropped; catalogue
    projects are copied from the catalogue (description, stack and features), not taken from the form."""
    db = get_db()
    out, seen = [], set()
    for c in choices:
        if c.catalog_id:
            entry = await db.catalog.find_one({"_id": c.catalog_id, "published": True})
            if not entry:
                raise HTTPException(400, f"“{_line(c.title)}” is no longer available. Remove it and choose another one.")
            item = {"title": entry["title"], "description": entry.get("description", ""), "domain": entry["domain"],
                    "catalog_id": entry["_id"], "tech_stack": entry.get("tech_stack", ""),
                    "features": list(entry.get("features", []))}
        else:
            title = _line(c.title)
            if len(title) < 3:
                raise HTTPException(422, "Every project title needs at least 3 characters.")
            item = {"title": title, "description": c.description.strip(), "domain": _line(c.domain), "catalog_id": None}
        if item["title"].lower() in seen:
            continue
        seen.add(item["title"].lower())
        out.append({"id": f"t{len(out) + 1}", **item})
    return out


_details_limit = suggest.RateLimiter(60, 3600)   # step 1 of the form, per IP address
_details_global = suggest.RateLimiter(600, 3600)  # everyone together


def _form_open(request: Request, per_ip: suggest.RateLimiter, overall: suggest.RateLimiter) -> None:
    s = get_settings()
    if not (s.crm_enabled() and s.crm_api_url.strip()):
        raise HTTPException(503, "Registration through this form isn't open right now. Please contact your counsellor.")
    if not per_ip.allow(_client_ip(request)) or not overall.allow("all"):
        raise HTTPException(429, "Many registrations are coming in right now. Please try again in a few minutes.")


def _form_details(body: ChooseLead) -> dict:
    """The student's details from the form, tidied (the field of interest is optional)."""
    d = {"name": _line(body.name), "college": _line(body.college), "degree": _line(body.degree),
         "department": _line(body.department), "interest": _line(body.interest)}
    if not d["name"]:
        raise HTTPException(422, "Enter your name.")
    if len(d["college"]) < 2 or not d["degree"] or len(d["department"]) < 2:
        raise HTTPException(422, "Fill in your college, degree and department.")
    return d


async def _registered_team(phone: str) -> dict | None:
    """Refuses a phone number that already has a team here; returns the team when its CRM lead was deleted
    (the enquiry was removed): the number is then free to register again."""
    existing = await get_db().teams.find_one({"phone": phone}, {"awaiting_confirmation": 1, "crm_lead_id": 1})
    if not existing:
        return None
    if existing.get("awaiting_confirmation"):
        raise HTTPException(409, AWAITING)
    if not (existing.get("crm_lead_id") and not await lead_exists(str(existing["crm_lead_id"]))):
        raise HTTPException(409, "This phone number is already registered. Please sign in.")
    return existing


async def _save_lead(phone: str, d: dict, titles: list[str]) -> dict:
    """The CRM finds (or creates) the student's lead and puts it in Final Year Project as "Unpaid"."""
    return await apply_lead({
        "phone": phone, "name": d["name"], "email": "", "college": d["college"], "degree": d["degree"],
        "department": d["department"], "interest": d["interest"], "title": " / ".join(titles)[:500], "members": 1,
    })


@router.post("/student/choose-title/details")
async def save_details(body: ChooseLead, request: Request):
    """Step 1 of the public form at /choose-title: the student's details, before any title is suggested.
    The CRM saves them as an "Unpaid" lead right away, so the counsellors see the student even if they
    never send the form. Sending the form (below) saves the lead again with the titles and the team."""
    _form_open(request, _details_limit, _details_global)
    d = _form_details(body)
    await _registered_team(body.phone)  # a team whose CRM lead was deleted is archived when the form is sent
    await _save_lead(body.phone, d, [])
    return {"ok": True}


@router.post("/student/choose-title", status_code=201)
async def choose_title(body: ChooseTitle, request: Request):
    """The public form at /choose-title: the student's details and the suggested titles they shortlisted.

    The CRM moves (or creates) the student's lead into Final Year Project as "Unpaid" and the team is saved
    here, awaiting confirmation: the student can't sign in until a CRM admin confirms the payment. In the
    portal they then pick one of the shortlisted titles, add their team and confirm the topic."""
    _form_open(request, _apply_limit, _apply_global)
    d = _form_details(body)
    choices = await _shortlist(body.choices)
    db = get_db()
    existing = await _registered_team(body.phone)
    if existing:
        await archive_team(existing["_id"], "CRM lead deleted; the number registered again through the form")
    lead = await _save_lead(body.phone, d, [c["title"] for c in choices])
    if await db.teams.find_one({"crm_lead_id": str(lead["id"])}, {"_id": 1}):
        raise HTTPException(409, "This student already has a registered project. Please sign in.")
    team = await insert_team(shortlist_team(body.phone, d, choices, {
        **crm_fields(lead), "awaiting_confirmation": True, "applied_at": now()}))
    return {"ok": True, "phone": team["phone"], "name": d["name"], "titles": [c["title"] for c in choices]}


def shortlist_team(phone: str, d: dict, choices: list[dict], extra: dict, email: str = "") -> dict:
    """A new team from the student's details and the titles they shortlisted (from _shortlist).

    One title: it is already the team's project. Several: the team picks one in the portal (title "" until
    then). Roll numbers and the other members are added in the portal before the topic is confirmed."""
    project = choice_project(choices[0]) if len(choices) == 1 else {
        "domain": "", "title": "", "description": "", "tech_stack": "", "catalog_id": None, "own": True, "features": []}
    return {
        "_id": uuid.uuid4().hex,
        "phone": phone,
        "email": email,
        "members": [{"name": d["name"], "roll": ""}],
        "college": d["college"],
        "degree": d["degree"],
        "department": d["department"],
        "guide": "",
        "base_papers": 0,
        "interest": d["interest"],
        **project,
        "title_choices": choices,
        "choice_id": choices[0]["id"] if len(choices) == 1 else None,
        "confirmed": False,
        "confirmed_at": None,
        "papers": [],
        "builder_project_id": None,
        "reviews": {k: empty_review() for k in STAGE_KEYS},
        **extra,
        "created_at": now(),
        "updated_at": now(),
    }


@router.post("/student/me/choose-title", status_code=201)
async def choose_title_signed_in(body: ChooseTitleSignedIn, request: Request, response: Response):
    """The /choose-title form for a student who signed in with the password the CRM sent (a counsellor
    moved the lead straight to Enrolled in Final Year Project) and has no team yet: their details and the
    titles they shortlist. Nothing is sent to the CRM (the lead is already enrolled, not "Unpaid"); the
    team is created signed in, and in the portal they pick one title, add the team and confirm the topic.
    -> {account, team}."""
    if not get_settings().student_passwords_enabled():
        raise HTTPException(404, "Not found")
    session = await require_student(request)
    acc, team_id = await resolve_session(session)
    if team_id:
        raise HTTPException(409, "Your project is already registered.")
    if not acc:
        raise HTTPException(401, "Please sign in.")
    phone = acc["_id"]
    d = _form_details(body)
    choices = await _shortlist(body.choices)
    lead = await require_fyp_lead(phone)
    link = crm_fields(lead) or {"crm_lead_id": acc.get("lead_id"), "crm_counsellor": acc.get("counsellor")}
    if link.get("crm_lead_id") and await get_db().teams.find_one({"crm_lead_id": str(link["crm_lead_id"])}, {"_id": 1}):
        raise HTTPException(409, "Your project is already registered.")
    team = await insert_team(shortlist_team(phone, d, choices, link, email=acc.get("email", "")))
    start_session(response, acc, team)
    return await session_state(acc, team["_id"])


@router.post("/student/login")
async def login(body: Login, response: Response):
    """Without passwords: -> the team. With passwords: -> {account, team} (team None until registered)."""
    if await get_db().teams.find_one({"phone": body.phone, "awaiting_confirmation": True}, {"_id": 1}):
        raise HTTPException(403, AWAITING)
    if not get_settings().student_passwords_enabled():
        team = await get_db().teams.find_one({"phone": body.phone}, {"members": 1, "crm_lead_id": 1})
        if not team:
            raise HTTPException(404, "We couldn't find a team registered with this number.")
        lead = await require_fyp_lead(body.phone)
        if lead and str(lead.get("id") or "") and team.get("crm_lead_id") != str(lead["id"]):
            await get_db().teams.update_one({"_id": team["_id"]}, {"$set": crm_fields(lead)})
        set_session(response, "student", team["_id"], (team.get("members") or [{}])[0].get("name", ""))
        return student_view(await get_team(team["_id"]))

    if not body.password:
        raise HTTPException(400, "Enter the password sent to you on WhatsApp.")
    acc = await accounts.check_login(body.phone, body.password)
    lead = await require_fyp_lead(body.phone)
    if lead and str(lead.get("id") or "") and acc.get("lead_id") != str(lead["id"]):
        await accounts.coll().update_one({"_id": acc["_id"]}, {"$set": {"lead_id": str(lead["id"])}})
        acc["lead_id"] = str(lead["id"])
    found = await accounts.team_for(acc)
    team = await get_db().teams.find_one({"_id": found["_id"]}, {"members": 1, "crm_lead_id": 1}) if found else None
    if team and lead and str(lead.get("id") or "") and team.get("crm_lead_id") != str(lead["id"]):
        await get_db().teams.update_one({"_id": team["_id"]}, {"$set": crm_fields(lead)})
    start_session(response, acc, team)
    return await session_state(acc, team["_id"] if team else None)


@router.get("/student/session")
async def student_session(session: dict = Depends(require_student)):
    """The signed-in student: {account (None for phone-only sign-in), team (None until registered)}."""
    return await session_state(*(await resolve_session(session)))


@router.post("/student/logout")
async def logout(response: Response):
    clear_session(response, "student")
    return {"ok": True}


@router.get("/student/me")
async def me(team: dict = Depends(current_team)):
    return student_view(team)


# ---------------------------------------------------------------- project topic


LOCKED = "Your topic is confirmed and can no longer be changed. Ask your counsellor if it must change."
CHOOSE_FIRST = "Choose one of the project titles you selected first."


@router.patch("/student/me/project")
async def edit_project(body: ProjectEdit, team: dict = Depends(current_team)):
    if team.get("confirmed"):
        raise HTTPException(409, LOCKED)
    if not team.get("title"):
        raise HTTPException(409, CHOOSE_FIRST)
    await get_db().teams.update_one({"_id": team["_id"]}, {"$set": {
        "title": body.title.strip(), "description": body.description.strip(), "updated_at": now()}})
    return student_view(await get_team(team["_id"]))


@router.post("/student/me/choice")
async def pick_choice(body: ChoicePick, team: dict = Depends(current_team)):
    """Make one of the titles shortlisted on /choose-title the team's project (not confirmed yet). Picking
    another title replaces the project, its features included; picking the same one again changes nothing."""
    if team.get("confirmed"):
        raise HTTPException(409, LOCKED)
    choice = next((c for c in team.get("title_choices") or [] if c.get("id") == body.id), None)
    if not choice:
        raise HTTPException(404, "This project title is not one you selected.")
    if team.get("choice_id") != choice["id"]:
        await get_db().teams.update_one({"_id": team["_id"]}, {"$set": {
            **choice_project(choice), "choice_id": choice["id"], "updated_at": now()}})
    return student_view(await get_team(team["_id"]))


def missing_rolls(team: dict) -> bool:
    return any(not (m.get("name") or "").strip() or not (m.get("roll") or "").strip() for m in team.get("members") or [{}])


@router.put("/student/me/team")
async def edit_team_details(body: TeamDetails, team: dict = Depends(current_team)):
    """Members (name and roll number), guide and email: editable until the topic is confirmed."""
    if team.get("confirmed"):
        raise HTTPException(409, "Your topic is confirmed, so your team details are locked. Ask your counsellor if they must change.")
    members = [{"name": _line(m.name), "roll": _line(m.roll).upper()} for m in body.members]
    if any(not m["name"] for m in members):
        raise HTTPException(422, "Add a name for every member.")
    await get_db().teams.update_one({"_id": team["_id"]}, {"$set": {
        "members": members, "guide": _line(body.guide), "email": body.email.strip(), "updated_at": now()}})
    return student_view(await get_team(team["_id"]))


@router.post("/student/me/confirm")
async def confirm(team: dict = Depends(current_team)):
    if not team.get("confirmed"):
        if not team.get("title"):
            raise HTTPException(409, CHOOSE_FIRST)
        if missing_rolls(team):
            raise HTTPException(409, "Add the name and roll number of every team member before you confirm.")
        await get_db().teams.update_one({"_id": team["_id"]}, {"$set": {
            "confirmed": True, "confirmed_at": now(), "updated_at": now()}})
    return student_view(await get_team(team["_id"]))


# ---------------------------------------------------------------- features


@router.put("/student/me/features")
async def save_features(body: FeaturesUpdate, team: dict = Depends(current_team)):
    if not features_editable(team):
        raise HTTPException(409, "Features are locked while your counsellor prepares this review.")
    if not team.get("title"):
        raise HTTPException(409, CHOOSE_FIRST)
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


@router.get("/student/me/feature-suggestions")
async def feature_suggestions(refresh: bool = False, team: dict = Depends(current_team)):
    """Feature ideas from the team's domain, title and description. Cached on the team until those change."""
    if not team.get("title"):
        return {"suggestions": []}  # no project yet: nothing to suggest features for
    key = suggest.feature_key(team)
    cached = team.get("feature_suggestions") or {}
    if not refresh and cached.get("key") == key and cached.get("items"):
        return {"suggestions": cached["items"]}
    if not suggest.allow_team_refresh(team["_id"]):
        raise HTTPException(429, "You've refreshed the suggestions many times. Try again later.")
    items = await suggest.feature_ideas(team)
    await get_db().teams.update_one({"_id": team["_id"]}, {"$set": {
        "feature_suggestions": {"key": key, "items": items, "at": now()}}})
    return {"suggestions": items}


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
    await get_db().attachments.delete_many({"team_paper_id": paper_id, "scope": "project"})  # the builder's copy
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
    if key == MOD_KEY:
        await submit_modification(team)
    else:
        await set_review(team["_id"], key, {"status": "submitted", "submitted_at": now(), "counsellor_note": ""})
    fresh = await get_team(team["_id"])
    review = fresh["reviews"][key]
    if key == MOD_KEY:
        notify_counsellor(fresh, "modification_requested", added=review.get("request_added") or [],
                          removed=review.get("request_removed") or [], note=review.get("student_note") or "",
                          request_no=review.get("request_no"))
    else:
        notify_counsellor(fresh, "review_submitted", review=st["label"], note=review.get("student_note") or "")
    return student_view(fresh)


@router.post("/student/me/assistant")
async def ask_assistant(body: assistant.AssistantRequest, team: dict = Depends(current_team)):
    """The project assistant's answer to the team's latest question -> {reply}.

    body.messages is the conversation so far (oldest first, ending with the team's question)."""
    return await assistant.answer(team, body)


@router.post("/student/me/modifications/new")
async def new_modification(team: dict = Depends(current_team)):
    """Start another modification request after the last one was released."""
    await start_new_modification(team)
    return student_view(await get_team(team["_id"]))


@router.get("/student/me/modifications/{n}/files/{slot}")
async def download_modification_file(n: int, slot: str, team: dict = Depends(current_team)):
    """A file released for an earlier modification request."""
    entry = next((h for h in (team.get("modifications") or {}).get("history") or [] if h.get("n") == n), None)
    ref = ((entry or {}).get("outputs") or {}).get(slot) if slot in ("ppt", "report", "zip") else None
    if not ref:
        raise HTTPException(404, "File not found")
    return await get_storage().download_response(ref)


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
