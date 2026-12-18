"""Structured (JSON) writing calls for long documents, with provider fallback.

Reports are written by the first provider in REPORT_PROVIDERS (default: Gemini, then OpenAI, then
Claude) that answers. When a provider runs out of credit, hits its quota or keeps failing in the
middle of a report, the rest of the report is written by the next one: the Chain remembers which
providers failed, and quota failures also park the provider for a while for every later report.

Gemini and OpenAI are called over plain HTTPS (httpx); Claude through the Anthropic SDK client the
builder already uses.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time

import httpx

from ..config import get_settings

log = logging.getLogger("portal.llm")

TIMEOUT = httpx.Timeout(connect=20, read=240, write=120, pool=20)  # a chapter normally takes 1-2 minutes
QUOTA_PAUSE = 30 * 60      # a provider out of credit is skipped for this long, for every report
RATE_PAUSE = 3 * 60        # a provider that is only rate-limited is skipped for a short while
_paused: dict[str, float] = {}

GEMINI_ENDPOINTS = {
    "studio": "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
    "vertex": "https://aiplatform.googleapis.com/v1/publishers/google/models/{model}:generateContent",
}
_gemini_endpoint: str | None = None   # the endpoint the key worked with (remembered)
FALLBACK_GEMINI = "gemini-flash-latest"  # Google's alias for its current Flash model (used if GEMINI_MODEL is retired)


class ProviderError(Exception):
    """One provider could not answer. `quota` marks credit/quota/rate problems (try the next provider)."""

    def __init__(self, provider: str, message: str, quota: bool = False, pause: float = 0):
        super().__init__(f"{provider}: {message}")
        self.provider, self.quota, self.pause = provider, quota, pause


class AllProvidersFailed(Exception):
    pass


def available(provider: str) -> bool:
    s = get_settings()
    if provider == "gemini" and not s.gemini_key():
        return False
    if provider == "openai" and not s.openai_key():
        return False
    return time.time() >= _paused.get(provider, 0)


class Chain:
    """The providers one document is written with, in order. Shared by all calls of one report."""

    def __init__(self, order: list[str] | None = None):
        self.order = order or get_settings().report_provider_order()
        self.dead: set[str] = set()
        self.used: list[str] = []

    def candidates(self) -> list[str]:
        live = [p for p in self.order if p not in self.dead and available(p)]
        if not live and "claude" in self.order and "claude" not in self.dead:
            live = ["claude"]  # paused or not, Claude is the last resort
        return live

    async def json(self, system: str, text: str, schema: dict, *, max_tokens: int = 16000,
                   pdfs: list[tuple[str, bytes]] | None = None) -> dict:
        """Ask for JSON matching `schema`. Falls through the providers; raises AllProvidersFailed."""
        errors = []
        for provider in self.candidates():
            for attempt in range(2):
                try:
                    out = await _call(provider, system, text, schema, max_tokens, pdfs or [])
                    if provider not in self.used:
                        self.used.append(provider)
                    return out
                except ProviderError as e:
                    errors.append(str(e))
                    log.warning("report writer %s failed (attempt %s): %s", provider, attempt + 1, e)
                    if e.quota:
                        _paused[provider] = time.time() + (e.pause or QUOTA_PAUSE)
                        self.dead.add(provider)
                        break
                    if attempt == 1:
                        self.dead.add(provider)  # failed twice in a row: continue with the next one
                    else:
                        await asyncio.sleep(3)
        raise AllProvidersFailed("The report could not be written right now. " + (errors[-1] if errors else
                                 "No writing service is configured.")[:400])


async def _call(provider: str, system: str, text: str, schema: dict, max_tokens: int, pdfs) -> dict:
    if provider == "gemini":
        return await _gemini(system, text, schema, max_tokens, pdfs)
    if provider == "openai":
        return await _openai(system, text, schema, max_tokens, pdfs)
    return await _claude(system, text, schema, max_tokens, pdfs)


def _parse(provider: str, raw: str) -> dict:
    raw = (raw or "").strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        raw = raw[raw.find("{"):]
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ProviderError(provider, f"returned text that is not valid JSON ({e})") from e
    if not isinstance(data, dict):
        raise ProviderError(provider, "returned JSON that is not an object")
    return data


# ---------------------------------------------------------------- Gemini


def gemini_schema(schema: dict) -> dict:
    """JSON Schema -> the OpenAPI subset Gemini's responseSchema takes."""
    out: dict = {}
    t = schema.get("type")
    if t:
        out["type"] = str(t).upper()
    if "enum" in schema:
        out["enum"] = list(schema["enum"])
    if "properties" in schema:
        out["properties"] = {k: gemini_schema(v) for k, v in schema["properties"].items()}
        out["propertyOrdering"] = list(schema["properties"])
        if schema.get("required"):
            out["required"] = list(schema["required"])
    if "items" in schema:
        out["items"] = gemini_schema(schema["items"])
    return out


def _gemini_order(key: str) -> list[str]:
    if _gemini_endpoint:
        return [_gemini_endpoint] + [e for e in GEMINI_ENDPOINTS if e != _gemini_endpoint]
    # AI Studio keys start with "AIza"; Vertex AI express-mode keys look different (for example "AQ.").
    return ["studio", "vertex"] if key.startswith("AIza") else ["vertex", "studio"]


async def _gemini(system: str, text: str, schema: dict, max_tokens: int, pdfs) -> dict:
    global _gemini_endpoint
    s = get_settings()
    key = s.gemini_key()
    parts = [{"inlineData": {"mimeType": "application/pdf", "data": base64.standard_b64encode(data).decode()}}
             for _name, data in pdfs]
    parts.append({"text": text})
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {"responseMimeType": "application/json", "responseSchema": gemini_schema(schema),
                             "maxOutputTokens": min(max_tokens + 8000, 65000), "temperature": 0.6},
    }
    last_auth_error = None
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        for name in _gemini_order(key):
            model = s.gemini_model
            try:
                res = await client.post(GEMINI_ENDPOINTS[name].format(model=model), params={"key": key}, json=body)
                if res.status_code == 404 and model != FALLBACK_GEMINI:
                    log.warning("Gemini model %s is not available (%s); using %s", model, _message(res)[:120], FALLBACK_GEMINI)
                    res = await client.post(GEMINI_ENDPOINTS[name].format(model=FALLBACK_GEMINI), params={"key": key}, json=body)
            except httpx.HTTPError as e:
                raise ProviderError("gemini", f"unreachable ({type(e).__name__})") from e
            if res.status_code in (400, 401, 403) and _auth_problem(res):
                last_auth_error = res
                continue  # this key belongs to the other Gemini endpoint
            _raise_for_status("gemini", res)
            _gemini_endpoint = name
            data = res.json()
            cands = data.get("candidates") or []
            if not cands:
                reason = (data.get("promptFeedback") or {}).get("blockReason") or "no answer"
                raise ProviderError("gemini", f"returned nothing ({reason})")
            cand = cands[0]
            if cand.get("finishReason") == "MAX_TOKENS":
                raise ProviderError("gemini", "the answer was cut off (output limit)")
            raw = "".join(p.get("text", "") for p in (cand.get("content") or {}).get("parts") or [] if not p.get("thought"))
            return _parse("gemini", raw)
    raise ProviderError("gemini", f"the API key was not accepted ({_message(last_auth_error)})", quota=True,
                        pause=QUOTA_PAUSE)


def _auth_problem(res: httpx.Response) -> bool:
    msg = _message(res).lower()
    return any(w in msg for w in ("api key", "api_key", "unauthenticated", "credential", "not enabled", "has not been used",
                                  "permission_denied", "invalid authentication"))


# ---------------------------------------------------------------- OpenAI


async def _openai(system: str, text: str, schema: dict, max_tokens: int, pdfs) -> dict:
    s = get_settings()
    content: list = [{"type": "file", "file": {"filename": name[:120] or "paper.pdf",
                                                 "file_data": "data:application/pdf;base64," + base64.standard_b64encode(data).decode()}}
                     for name, data in pdfs]
    content.append({"type": "text", "text": text})
    body = {
        "model": s.openai_model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}],
        "response_format": {"type": "json_schema", "json_schema": {"name": "document", "strict": True, "schema": schema}},
        "max_completion_tokens": min(max_tokens, 32000),
    }
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        try:
            res = await client.post("https://api.openai.com/v1/chat/completions", json=body,
                                    headers={"Authorization": f"Bearer {s.openai_key()}"})
        except httpx.HTTPError as e:
            raise ProviderError("openai", f"unreachable ({type(e).__name__})") from e
    _raise_for_status("openai", res)
    choice = (res.json().get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    if msg.get("refusal"):
        raise ProviderError("openai", "declined to write this part")
    if choice.get("finish_reason") == "length":
        raise ProviderError("openai", "the answer was cut off (output limit)")
    return _parse("openai", msg.get("content") or "")


# ---------------------------------------------------------------- Claude


async def _claude(system: str, text: str, schema: dict, max_tokens: int, pdfs) -> dict:
    import anthropic

    from .content import ContentError, _structured

    blocks = [{"type": "document", "title": name[:200],
               "source": {"type": "base64", "media_type": "application/pdf", "data": base64.standard_b64encode(data).decode()}}
              for name, data in pdfs]
    try:
        return await _structured(system, [*blocks, {"type": "text", "text": text}], schema, max(max_tokens, 16000))
    except ContentError as e:
        raise ProviderError("claude", str(e)) from e
    except anthropic.RateLimitError as e:
        raise ProviderError("claude", "rate limit reached", quota=True, pause=RATE_PAUSE) from e
    except anthropic.APIStatusError as e:
        quota = e.status_code in (401, 402, 403) or "credit" in str(e).lower()
        raise ProviderError("claude", f"error {e.status_code}", quota=quota) from e
    except anthropic.APIError as e:
        raise ProviderError("claude", type(e).__name__) from e


# ---------------------------------------------------------------- errors


def _message(res: httpx.Response | None) -> str:
    if res is None:
        return ""
    try:
        err = res.json().get("error")
    except ValueError:
        return res.text[:200]
    if isinstance(err, dict):
        return str(err.get("message") or err.get("status") or err.get("code") or "")[:300]
    return str(err or res.text)[:300]


def _raise_for_status(provider: str, res: httpx.Response) -> None:
    if res.status_code < 400:
        return
    msg = _message(res)
    low = msg.lower()
    if res.status_code in (401, 402, 403):
        raise ProviderError(provider, f"access refused ({res.status_code}: {msg})", quota=True, pause=QUOTA_PAUSE)
    if res.status_code == 429:
        out_of_credit = any(w in low for w in ("quota", "billing", "credit", "insufficient", "exhausted", "plan"))
        raise ProviderError(provider, f"{'out of credit' if out_of_credit else 'rate limited'} ({msg})", quota=True,
                            pause=QUOTA_PAUSE if out_of_credit else RATE_PAUSE)
    raise ProviderError(provider, f"error {res.status_code}: {msg}")
