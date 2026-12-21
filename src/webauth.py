"""
webauth.py — magic-link login for the web app (the ONE place this crypto lives).

The flow (no passwords, no login form — she's arriving from WhatsApp on her phone):
  1. Luca sends a link in WhatsApp:  {APP_BASE_URL}/u/<token>
  2. Tapping it hits GET /u/<token> → we verify the token → set a signed session
     cookie → redirect to /app. The token drops out of the URL bar immediately.
  3. /app and /api/* trust the cookie (httpOnly, HMAC-signed) for ~48h.

Security choices:
  - The token is opaque (secrets.token_urlsafe). We store only its SHA-256 HASH, so a
    DB leak never exposes a live link. Short expiry (~48h); re-mintable by texting "Update".
  - Reusable-until-expiry (not single-use): she may reopen the same WhatsApp link. That's
    no new exposure — anyone with her phone already has WhatsApp. After 48h it's dead.
  - The session cookie is HMAC-signed (stdlib, no dependency), carries only family_id +
    expiry, and is httpOnly + Secure + SameSite=Lax.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time

from .config import APP_BASE_URL, APP_SIGNING_SECRET
from .db import execute, fetch_one

COOKIE_NAME = "mara_session"
# 8 days, not 48h: the card taper skips unchanged weekday cards, so the newest
# card in a quiet user's chat can be up to ~7 days old (Sunday always sends).
# A 48h token made every tapered user's freshest button a dead "Link abgelaufen"
# (Nina, 2026-09-07). Links live in a private WhatsApp chat; session stays 48h.
TOKEN_TTL_HOURS = 8 * 24
SESSION_TTL_HOURS = 48


# ---------------------------------------------------------------------------
# One-time link tokens
# ---------------------------------------------------------------------------
def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def mint_token(family_id: str) -> str:
    """Create a fresh link token for a family; store its hash + expiry, return the RAW
    token (the only time it exists in the clear — it goes straight into the WhatsApp link)."""
    raw = secrets.token_urlsafe(32)
    execute(
        "insert into app_tokens (token_hash, family_id, expires_at) "
        f"values (%s, %s, now() + interval '{TOKEN_TTL_HOURS} hours')",
        (_hash(raw), family_id),
    )
    return raw


def resolve_token(raw: str):
    """Return the family_id for a valid, unexpired token, else None."""
    if not raw:
        return None
    row = fetch_one(
        "select family_id from app_tokens where token_hash = %s and expires_at > now()",
        (_hash(raw),),
    )
    return str(row["family_id"]) if row else None


def app_link(family_id: str) -> str:
    """Full link to send in WhatsApp: mints a fresh token and builds the URL."""
    return f"{APP_BASE_URL}/u/{mint_token(family_id)}"


def prune_expired_tokens():
    """Housekeeping — drop tokens past expiry. Called from the cron tick."""
    execute("delete from app_tokens where expires_at < now()")


# ---------------------------------------------------------------------------
# Signed session cookie (stdlib HMAC — no extra dependency)
# ---------------------------------------------------------------------------
def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _sign(body: str) -> str:
    mac = hmac.new(APP_SIGNING_SECRET.encode(), body.encode(), hashlib.sha256).digest()
    return _b64(mac)


def make_session(family_id: str) -> str:
    """Build a signed cookie value carrying the family id + expiry."""
    payload = {"fid": family_id, "exp": int(time.time()) + SESSION_TTL_HOURS * 3600}
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    return f"{body}.{_sign(body)}"


def read_session(cookie: str | None):
    """Verify a session cookie and return its family_id, or None if missing/tampered/expired."""
    if not cookie or "." not in cookie or not APP_SIGNING_SECRET:
        return None
    body, _, sig = cookie.partition(".")
    # bytes, not str: hmac.compare_digest raises TypeError on non-ASCII str input, and
    # this verifier sees attacker-controlled values (cookie, OAuth callback state).
    if not hmac.compare_digest(sig.encode("utf-8", "surrogateescape"), _sign(body).encode()):
        return None
    try:
        payload = json.loads(_unb64(body))
    except Exception:
        return None
    if int(payload.get("exp", 0)) < time.time():
        return None
    return payload.get("fid")
