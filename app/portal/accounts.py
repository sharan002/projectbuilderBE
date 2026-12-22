"""Student sign-in accounts: phone number + password (when the CRM integration is on).

When a CRM lead enters the Final Year Project flow, the CRM makes a simple password, stores it here
(POST /api/integration/students/accounts) and sends it to the student with the WhatsApp template
final_year_proj1. The password is permanent: students can't change it. CRM admins see it in the Final Year
Project tab (to tell a student who forgot it), and any counsellor can WhatsApp the same password again.
The student signs in with the lead's phone number and that password, then registers the team's project.

Collection `student_accounts`, one document per sign-in phone number (10 digits, the _id):
    lead_id, name, email, counsellor   from the CRM lead
    password                           shown to CRM admins only (never to the student portal API)
    password_hash                      auth.hash_password, checked at sign-in
    sent_at, send_error                last WhatsApp delivery of the password, as the CRM reported it
    fails, locked_until                wrong-password counter (sign-in is paused after MAX_FAILS)
    last_login_at, created_at, updated_at
"""

from __future__ import annotations

from datetime import timedelta

from fastapi import HTTPException
from pymongo.errors import DuplicateKeyError

from ..auth import check_password, hash_password
from ..db import get_db
from .service import now

MAX_FAILS = 8
LOCK = timedelta(minutes=15)

NO_ACCOUNT = ("Your sign-in password hasn't been sent yet. Please ask your counsellor to send it "
              "on WhatsApp.")
WRONG = "The phone number or password is wrong."


def coll():
    return get_db().student_accounts


def view(acc: dict | None, with_password: bool = False) -> dict | None:
    """An account for the student portal and the CRM. with_password: for CRM admins only."""
    if not acc:
        return None
    out = {
        "phone": acc["_id"], "name": acc.get("name", ""), "email": acc.get("email", ""),
        "sent_at": acc.get("sent_at"), "send_error": acc.get("send_error"),
        "last_login_at": acc.get("last_login_at"), "created_at": acc.get("created_at"),
    }
    if with_password:
        out["password"] = acc.get("password") or ""
    return out


async def get(phone: str) -> dict | None:
    return await coll().find_one({"_id": phone}) if phone else None


async def ensure(*, phone: str, password: str, lead_id: str = "", name: str = "", email: str = "",
                 counsellor: str = "") -> tuple[bool, dict]:
    """The lead's account, created with this password when it has none. -> (created, account).

    An existing account keeps its password (passwords are permanent); its lead details are refreshed.
    When the lead's phone number changed, the account moves to the new number with the same password."""
    profile = {k: v for k, v in {"lead_id": lead_id or None, "name": name.strip()[:120], "email": email.strip()[:200],
                                 "counsellor": counsellor.strip()[:120] or None}.items() if v}
    acc = await get(phone)
    if acc:
        update = {**profile, "updated_at": now()}
        if not acc.get("password"):  # no readable password (should not happen): give it this one
            update.update({"password": password, "password_hash": hash_password(password)})
        await coll().update_one({"_id": phone}, {"$set": update})
        return not acc.get("password"), await get(phone)

    moved = await coll().find_one({"lead_id": lead_id}) if lead_id else None
    doc = {"_id": phone, "fails": 0, "locked_until": None, "sent_at": None, "send_error": None,
           "last_login_at": None, "created_at": now(), "updated_at": now(), **profile}
    if moved and moved.get("password"):
        doc.update({"password": moved["password"], "password_hash": moved["password_hash"],
                    "sent_at": moved.get("sent_at"), "last_login_at": moved.get("last_login_at"),
                    "created_at": moved.get("created_at") or now()})
    else:
        doc.update({"password": password, "password_hash": hash_password(password)})
    try:
        await coll().insert_one(doc)
    except DuplicateKeyError:  # created by a parallel request
        return False, await get(phone)
    if moved:
        await coll().delete_one({"_id": moved["_id"]})
    return not (moved and moved.get("password")), await get(phone)


async def mark_sent(phone: str, ok: bool, error: str = "") -> None:
    update = {"sent_at": now(), "send_error": None} if ok else {"send_error": (error or "Not sent")[:300]}
    await coll().update_one({"_id": phone}, {"$set": update})


async def check_login(phone: str, password: str) -> dict:
    """The account after a correct password, else a 401 (or 429 while sign-in is paused)."""
    acc = await get(phone)
    if not acc or not acc.get("password_hash"):
        raise HTTPException(403, NO_ACCOUNT)
    locked = acc.get("locked_until")
    if locked and locked > now():
        minutes = max(1, int((locked - now()).total_seconds() // 60) + 1)
        raise HTTPException(429, f"Too many wrong passwords. Try again in {minutes} minutes, or ask your "
                                 "counsellor to send your password again.")
    if not check_password(password.strip(), acc["password_hash"]):
        fails = int(acc.get("fails") or 0) + 1
        update = {"fails": fails}
        if fails >= MAX_FAILS:
            update = {"fails": 0, "locked_until": now() + LOCK}
        await coll().update_one({"_id": phone}, {"$set": update})
        raise HTTPException(401, WRONG)
    await coll().update_one({"_id": phone}, {"$set": {"fails": 0, "locked_until": None, "last_login_at": now()}})
    return acc


async def team_for(acc: dict) -> dict | None:
    """The team this account signs in to: linked to the same CRM lead, or registered with the same phone."""
    db = get_db()
    if acc.get("lead_id"):
        team = await db.teams.find_one({"crm_lead_id": acc["lead_id"]}, {"_id": 1})
        if team:
            return team
    return await db.teams.find_one({"phone": acc["_id"]}, {"_id": 1})


async def for_leads(lead_ids: list[str], with_passwords: bool = False) -> dict[str, dict]:
    """Account of each CRM lead that has one: {lead_id: view}."""
    out: dict[str, dict] = {}
    if lead_ids:
        async for acc in coll().find({"lead_id": {"$in": lead_ids}}):
            out[acc["lead_id"]] = view(acc, with_passwords)
    return out
