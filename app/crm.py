"""Calls from this server to the CRM backend.

Students may register and sign in only while their CRM lead is in the Final Year Project flow (course
"Final Year Project" and pipeline "Enrolled", or the older pipeline stage "Final Year Project"), when
CRM_INTEGRATION_SECRET and CRM_API_URL are set and CRM_GATE_STUDENTS is true.

When a team submits a review or a modification request, the CRM is told so it can WhatsApp the counsellor.
"""

from __future__ import annotations

import asyncio
import logging

import httpx
from fastapi import HTTPException

from .config import get_settings

log = logging.getLogger("crm")

NOT_IN_STAGE = ("This phone number is not enrolled for the final-year project programme yet. "
                "Please contact your counsellor.")


async def find_fyp_lead(phone: str) -> dict | None:
    """The CRM lead for this phone number if it is in the Final Year Project stage, else None.

    Returns {"id", "name", "email", "counsellor"}. Raises 503 when the CRM can't be reached, so a
    CRM outage never lets an unknown number in.
    """
    s = get_settings()
    url = s.crm_api_url.rstrip("/") + "/internal/fyp/lead"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            res = await client.get(url, params={"phone": phone},
                                   headers={"x-fyp-secret": s.crm_integration_secret.strip()})
    except httpx.HTTPError as e:
        log.warning("CRM lead check failed: %s", e)
        raise HTTPException(503, "We couldn't verify your enrolment right now. Please try again in a minute.")
    if res.status_code == 404:
        return None
    if res.status_code != 200:
        log.warning("CRM lead check returned %s: %s", res.status_code, res.text[:200])
        raise HTTPException(503, "We couldn't verify your enrolment right now. Please try again in a minute.")
    data = res.json()
    return data.get("lead") if data.get("found") else None


async def apply_lead(details: dict) -> dict:
    """Public registration form: the CRM finds the lead for this phone number (or creates one), puts it in
    the Final Year Project flow as "Unpaid" (no sign-in until an admin confirms the payment) and returns
    {"id", "name", "email", "counsellor"}. The CRM's own refusals (already enrolled, ...) come back as is."""
    s = get_settings()
    url = s.crm_api_url.rstrip("/") + "/internal/fyp/apply"
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            res = await client.post(url, json=details, headers={"x-fyp-secret": s.crm_integration_secret.strip()})
    except httpx.HTTPError as e:
        log.warning("CRM apply failed: %s", e)
        raise HTTPException(503, "We couldn't save your registration right now. Please try again in a minute.")
    data = None
    try:
        data = res.json()
    except ValueError:
        pass
    if res.status_code in (400, 409) and isinstance(data, dict) and data.get("message"):
        raise HTTPException(res.status_code, str(data["message"]))
    if res.status_code != 200 or not isinstance(data, dict) or not (data.get("lead") or {}).get("id"):
        log.warning("CRM apply returned %s: %s", res.status_code, res.text[:200])
        raise HTTPException(503, "We couldn't save your registration right now. Please try again in a minute.")
    return data["lead"]


async def lead_exists(lead_id: str) -> bool:
    """Whether the CRM still has this lead (an admin may have deleted it). Raises 503 when the CRM can't be
    reached, so a team is never treated as abandoned by mistake."""
    s = get_settings()
    url = s.crm_api_url.rstrip("/") + "/internal/fyp/lead-exists"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            res = await client.get(url, params={"id": lead_id}, headers={"x-fyp-secret": s.crm_integration_secret.strip()})
        data = res.json() if res.status_code == 200 else None
    except (httpx.HTTPError, ValueError) as e:
        log.warning("CRM lead-exists check failed: %s", e)
        data = None
    if not isinstance(data, dict) or "exists" not in data:
        raise HTTPException(503, "We couldn't save your registration right now. Please try again in a minute.")
    return bool(data["exists"])


async def require_fyp_lead(phone: str) -> dict | None:
    """With the gate on, the student's lead (or a 403). With the gate off, None."""
    if not get_settings().student_gate_enabled():
        return None
    lead = await find_fyp_lead(phone)
    if not lead:
        raise HTTPException(403, NOT_IN_STAGE)
    return lead


# ---------------------------------------------------------------- counsellor notifications

_background: set = set()  # keeps notification tasks alive until they finish


async def _post_notify(payload: dict) -> None:
    s = get_settings()
    url = s.crm_api_url.rstrip("/") + "/internal/fyp/notify"
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            res = await client.post(url, json=payload, headers={"x-fyp-secret": s.crm_integration_secret.strip()})
        if res.status_code != 200:
            log.warning("CRM notify (%s) returned %s: %s", payload.get("event"), res.status_code, res.text[:200])
    except httpx.HTTPError as e:
        log.warning("CRM notify (%s) failed: %s", payload.get("event"), e)


def notify_counsellor(team: dict, event: str, **details) -> None:
    """Tell the team's CRM counsellor (WhatsApp, sent by the CRM) that the team is waiting for them.

    event: "review_submitted" (details: review, note) or "modification_requested" (details: added,
    removed, note, request_no). Runs in the background and never fails the student's request; does
    nothing unless the CRM integration is set up and the team is linked to a lead or counsellor."""
    s = get_settings()
    if not (s.crm_enabled() and s.crm_api_url.strip()):
        return
    if not (team.get("crm_lead_id") or team.get("crm_counsellor")):
        return
    members = team.get("members") or [{}]
    payload = {
        "event": event,
        "lead_id": team.get("crm_lead_id") or "",
        "counsellor": team.get("crm_counsellor") or "",
        "student": (members[0] or {}).get("name", ""),
        "phone": team.get("phone", ""),
        "title": team.get("title", ""),
        **details,
    }
    try:
        task = asyncio.get_running_loop().create_task(_post_notify(payload))
    except RuntimeError:  # no running loop (should not happen inside a request)
        return
    _background.add(task)
    task.add_done_callback(_background.discard)
