"""Sign-in for counsellors (username + password, or the CRM) and students (phone number, plus the password
the CRM sends on WhatsApp while the CRM integration is on; see portal/accounts.py).

Sessions are HMAC-signed cookies, one per role, so a counsellor and a student can be signed in
in the same browser. Cookies work for plain links (downloads) and EventSource streams too.

CRM integration: the CRM backend calls this API server-to-server with the shared secret in
X-Integration-Key and names the CRM user in X-Crm-User / X-Crm-Name / X-Crm-Role. CRM admins
open the builder UI through a short-lived single sign-on token signed with the same secret.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from urllib.parse import unquote

from fastapi import HTTPException, Request, Response

from .config import get_settings
from .db import get_db

COOKIES = {"counsellor": "pb_counsellor", "student": "pb_student"}
_secret: bytes | None = None


async def load_secret() -> None:
    """Use APP_SECRET, or a random secret stored once in MongoDB so sessions survive restarts."""
    global _secret
    configured = get_settings().app_secret.strip()
    if configured:
        _secret = configured.encode()
        return
    db = get_db()
    doc = await db.settings.find_one({"_id": "app_secret"})
    if not doc:
        value = secrets.token_hex(32)
        try:
            await db.settings.insert_one({"_id": "app_secret", "value": value})
        except Exception:  # another worker created it first
            pass
        doc = await db.settings.find_one({"_id": "app_secret"})
    _secret = doc["value"].encode()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign(payload: dict) -> str:
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    mac = _b64(hmac.new(_secret, body.encode(), hashlib.sha256).digest())
    return f"{body}.{mac}"


def verify(token: str | None) -> dict | None:
    if not token or "." not in token or _secret is None:
        return None
    body, mac = token.rsplit(".", 1)
    expected = _b64(hmac.new(_secret, body.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(mac, expected):
        return None
    try:
        payload = json.loads(_unb64(body))
    except (ValueError, json.JSONDecodeError):
        return None
    if payload.get("exp", 0) < time.time():
        return None
    return payload


def set_session(response: Response, role: str, subject: str, name: str = "", extra: dict | None = None) -> None:
    s = get_settings()
    max_age = s.session_days * 86400
    token = sign({**(extra or {}), "role": role, "sub": subject, "name": name, "exp": int(time.time()) + max_age})
    response.set_cookie(COOKIES[role], token, max_age=max_age, httponly=True, samesite="lax",
                        secure=s.cookie_secure, path="/")


def clear_session(response: Response, role: str) -> None:
    response.delete_cookie(COOKIES[role], path="/")


def session(request: Request, role: str) -> dict | None:
    payload = verify(request.cookies.get(COOKIES[role]))
    return payload if payload and payload.get("role") == role else None


def integration_identity(request: Request) -> dict | None:
    """The CRM user a server-to-server call from the CRM acts for, or None."""
    secret = get_settings().crm_integration_secret.strip()
    key = request.headers.get("x-integration-key", "")
    if not secret or not key or not hmac.compare_digest(key.encode(), secret.encode()):
        return None
    user = unquote(request.headers.get("x-crm-user", "")).strip()[:80] or "crm"
    name = unquote(request.headers.get("x-crm-name", "")).strip()[:120] or user
    role = unquote(request.headers.get("x-crm-role", "")).strip()[:20] or "user"
    return {"role": "counsellor", "sub": f"crm:{user}", "name": name, "crm_role": role, "via": "crm",
            "dl": role == "admin"}


def counsellor_identity(request: Request) -> dict | None:
    return integration_identity(request) or session(request, "counsellor")


def can_download(payload: dict | None) -> bool:
    """Counsellors check files with Preview; only CRM admins (or COUNSELLOR_DOWNLOADS=true) download."""
    if not payload:
        return False
    return bool(payload.get("dl")) or get_settings().counsellor_downloads


async def require_counsellor(request: Request) -> dict:
    payload = counsellor_identity(request)
    if not payload:
        raise HTTPException(401, "Sign in as a counsellor.")
    return payload


async def require_integration(request: Request) -> dict:
    payload = integration_identity(request)
    if not payload:
        raise HTTPException(401, "CRM integration key missing or wrong.")
    return payload


def verify_crm_token(token: str | None) -> dict | None:
    """A single sign-on token minted by the CRM: base64url(JSON).base64url(HMAC-SHA256), same as sign()."""
    secret = get_settings().crm_integration_secret.strip().encode()
    if not secret or not token or "." not in token:
        return None
    body, mac = token.rsplit(".", 1)
    expected = _b64(hmac.new(secret, body.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(mac, expected):
        return None
    try:
        payload = json.loads(_unb64(body))
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or payload.get("exp", 0) < time.time() or not payload.get("nonce"):
        return None
    return payload


async def require_student(request: Request) -> dict:
    payload = session(request, "student")
    if not payload:
        raise HTTPException(401, "Please sign in.")
    return payload


# ---------------------------------------------------------------- passwords


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 240_000)
    return f"pbkdf2${_b64(salt)}${_b64(digest)}"


def check_password(password: str, stored: str) -> bool:
    try:
        _, salt, digest = stored.split("$")
    except ValueError:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode(), _unb64(salt), 240_000)
    return hmac.compare_digest(actual, _unb64(digest))
