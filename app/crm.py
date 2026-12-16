"""Calls from this server to the CRM backend.

Students may register and sign in only while their CRM lead is in the "Final Year Project" stage
(when CRM_INTEGRATION_SECRET and CRM_API_URL are set and CRM_GATE_STUDENTS is true).
"""

from __future__ import annotations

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


async def require_fyp_lead(phone: str) -> dict | None:
    """With the gate on, the student's lead (or a 403). With the gate off, None."""
    if not get_settings().student_gate_enabled():
        return None
    lead = await find_fyp_lead(phone)
    if not lead:
        raise HTTPException(403, NOT_IN_STAGE)
    return lead
