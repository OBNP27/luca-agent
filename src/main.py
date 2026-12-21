"""
main.py — the spine.

This is where an incoming WhatsApp message enters the system. The whole loop
lives here in one readable function so a teammate can trace it end to end:

    WhatsApp message → Twilio POSTs here
        → identify the family by phone        (family.py)
        → ask Claude what to do, run tools     (agent.py → tools.py)
        → send Luca's reply back               (whatsapp.py)

Run locally:  uvicorn src.main:app --reload --port 8000
Expose to Twilio:  ngrok http 8000  (point the sandbox webhook at /webhook/whatsapp)
"""

import os
import base64
import hmac
import logging
import re
import secrets
import time
from pathlib import Path
from threading import Lock

from fastapi import FastAPI, Request, BackgroundTasks
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

from .db import claim_inbound, prune_processed_inbound, execute, log_event, fetch_one, fetch_all
from .family import identify_sender, is_first_contact, save_message, manager_in_window
from .webauth import (
    resolve_token, app_link, make_session, read_session,
    prune_expired_tokens, COOKIE_NAME, SESSION_TTL_HOURS,
)
from .webdata import build_update_payload

WEBAPP_DIR = Path(__file__).resolve().parent.parent / "webapp"
from .agent import handle_message, handle_partner_message
from .whatsapp import (
    parse_inbound, parse_inbound_360, send_message, send_template, send_cta_url,
    download_media, IS_360, send_typing, typing_delay, SECTION_GAP_S,
)
from .messages_copy import build_first_message
from .voice import transcribe

# WhatsApp/Twilio deliver photos as image/jpeg; Claude vision accepts these types.
_VISION_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}


def _fit_image_for_vision(data: bytes, ct: str):
    """Claude's API hard-rejects images over ~8000px on a side or ~5MB — a long
    screenshot or an uncompressed scan crashes the whole turn (Jonas, 2026-09-03:
    two photos → two "Uff, bei mir hakt es"). Downscale anything near the limits
    to a safe JPEG; on any Pillow hiccup return the original unchanged."""
    try:
        if len(data) < 3_500_000:
            import io
            from PIL import Image
            probe = Image.open(io.BytesIO(data))
            if max(probe.size) <= 7000:
                return data, ct
        import io
        from PIL import Image
        img = Image.open(io.BytesIO(data))
        img.thumbnail((2000, 2000))
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=85)
        log.info("inbound image downscaled for vision")  # size class only, never content
        return out.getvalue(), "image/jpeg"
    except Exception as e:
        log.info("image fit failed: %s", type(e).__name__)
        return data, ct

# Log pseudonymously only — never message content or names (see config.py).
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("mara")

app = FastAPI(title="Luca backend")

# Allow the (separately hosted) onboarding site to call /onboard from the browser.
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from .config import ALLOWED_ORIGINS  # noqa: E402
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Public onboarding endpoint (the website POSTs the family here).
from .onboarding import router as onboarding_router  # noqa: E402
app.include_router(onboarding_router)

# DEV ONLY — browser chat preview at /dev. Mounted only with DEV_CHAT_ENABLED; gated by
# CRON_SECRET once, then an opaque cookie (devchat._require_token). Off in production.
from .devchat import router as dev_router  # noqa: E402
from .config import DEV_CHAT_ENABLED, SIGNING_SECRET_STATE  # noqa: E402
if DEV_CHAT_ENABLED:   # audit F4: never mounted unless explicitly switched on
    app.include_router(dev_router)
if SIGNING_SECRET_STATE == "fallback":
    logging.getLogger("mara").warning(
        "APP_SIGNING_SECRET not set — session cookies are signed with CRON_SECRET (local fallback)")
elif SIGNING_SECRET_STATE == "none":
    logging.getLogger("mara").error(
        "APP_SIGNING_SECRET missing on the host — web-app logins are DISABLED until it is set")


@app.get("/health")
def health(request: Request):
    """Simple check that the server is up (useful for the host's health probe).
    Booleans/labels only — never a secret. `whatsapp` = active provider; `d360_key`
    = whether the 360dialog key is loaded. `voice_creds`/`voice_creds_ok` show which
    Google credential source is configured and whether it is structurally usable
    (env JSON parses / key file exists) — the fastest way to spot a broken deploy env."""
    import json as _json
    import os as _os
    from .config import (
        VOICE_ENABLED, WHATSAPP_PROVIDER, D360_API_KEY, CLAUDE_MODEL,
        GOOGLE_SERVICE_ACCOUNT_JSON, GOOGLE_APPLICATION_CREDENTIALS,
    )
    creds_src, creds_ok = "none", False
    try:
        if GOOGLE_SERVICE_ACCOUNT_JSON:
            creds_src = "json_env"
            creds_ok = bool(_json.loads(GOOGLE_SERVICE_ACCOUNT_JSON).get("private_key"))
        elif GOOGLE_APPLICATION_CREDENTIALS:
            creds_src = "file"
            creds_ok = _os.path.exists(GOOGLE_APPLICATION_CREDENTIALS)
    except Exception:
        creds_ok = False   # e.g. env JSON that doesn't parse
    from .gcal import GCAL_ENABLED
    from .config import FOUNDER_PHONE
    return {
        "status": "ok",
        # Which commit is actually RUNNING — twice now a "was the fix deployed?"
        # question was answered by guessing at rollout timing. Railway injects the
        # SHA; locally it's absent ("dev").
        "rev": (_os.environ.get("RAILWAY_GIT_COMMIT_SHA") or "dev")[:10],
        # Which model env the running process booted with — same lesson as "rev":
        # env-var changes have their own rollout timing, stop guessing.
        "model": CLAUDE_MODEL,
        "gcal": GCAL_ENABLED,               # Google OAuth client id+secret present
        # first digits of the client id = which Google Cloud project the server talks to
        # (2026-09-26: Railway pointed at a stale project → "app is being tested" for everyone)
        "google_client": (os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "").split("-")[0] or None),
        "founder_digest": bool(FOUNDER_PHONE),
        "voice": VOICE_ENABLED,
        "voice_creds": creds_src,
        "voice_creds_ok": creds_ok,
        "whatsapp": WHATSAPP_PROVIDER,
        "d360_key": bool(D360_API_KEY),
        # Ops-only detail (needs X-Luca-Token): whether the cookie-signing key is
        # separate from the URL-borne CRON_SECRET, and whether /dev is mounted —
        # not advertised to anonymous callers.
        **({"signing_secret": SIGNING_SECRET_STATE,
            "dev_chat": DEV_CHAT_ENABLED} if _shared_secret_ok(request) else {}),
    }


# ============================================================================
# WEB APP — magic-link login (see webauth.py)
#   GET /u/<token>  → verify link token, set session cookie, redirect to /app
#   GET /app        → session-gated; serves the web app shell
#   GET /api/update → session-gated; the family's real update JSON
# ============================================================================
def _og_head() -> str:
    """OpenGraph tags so the link renders a branded card in WhatsApp (title +
    description + Luca tree icon) instead of a bare URL. Generic only — the crawler
    is unauthenticated, so NOTHING family-specific goes here."""
    from .config import APP_BASE_URL
    return (
        "<meta property='og:type' content='website'>"
        "<meta property='og:site_name' content='Luca'>"
        "<meta property='og:title' content='Dein Update'>"
        "<meta property='og:description' content='Tipp, um deinen Überblick zu öffnen — "
        "Termine, was ansteht, was bei deinem Partner liegt.'>"
        f"<meta property='og:image' content='{APP_BASE_URL}/link-preview.png'>"
        "<meta property='og:image:width' content='600'>"
        "<meta property='og:image:height' content='600'>"
        f"<meta property='og:url' content='{APP_BASE_URL}/app'>"
        "<meta name='twitter:card' content='summary'>"
        "<meta name='twitter:title' content='Dein Update'>"
        f"<meta name='twitter:image' content='{APP_BASE_URL}/link-preview.png'>"
    )


def _page(title: str, body: str, status: int = 200) -> str:
    return (
        "<!doctype html><html lang=de><head><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width, initial-scale=1'>"
        f"<title>{title}</title>" + _og_head() +
        "<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;"
        "font-family:system-ui,sans-serif;background:#FBF7F0;color:#3A2E28;padding:24px;text-align:center}"
        ".c{max-width:340px}h1{font-size:22px;margin:0 0 12px}p{color:#6B5B50;line-height:1.6;margin:0}</style>"
        f"</head><body><div class=c>{body}</div></body></html>"
    )


def _expired_page() -> HTMLResponse:
    """Friendly dead-end for a missing/expired link — points back to WhatsApp for a
    fresh one (no data, no hints about who the family is). Carries the branded OG card
    so even an expired link still previews nicely."""
    body = ("<h1>Dieser Link ist abgelaufen</h1>"
            "<p>Schreib Luca einfach <b>„Update“</b> in WhatsApp — dann bekommst du sofort "
            "einen frischen Link zu deinem Überblick.</p>")
    return HTMLResponse(_page("Link abgelaufen", body), status_code=401)


@app.get("/u/{token}")
def app_login(token: str):
    """The link Luca sends in WhatsApp. Returns a 200 HTML interstitial (not a 302) so
    WhatsApp's preview crawler reads the OG card; a real browser gets the session cookie
    and is redirected straight to /app by the script (the token leaves the URL bar)."""
    family_id = resolve_token(token)
    if not family_id:
        return _expired_page()
    body = ("<h1>Einen Moment…</h1><p>Ich öffne deinen Überblick.</p>"
            "<script>location.replace('/app'+location.hash)</script>"  # #connect etc. survives
            "<noscript><meta http-equiv='refresh' content='0;url=/app'></noscript>")
    resp = HTMLResponse(_page("Dein Update", body))
    resp.set_cookie(
        COOKIE_NAME, make_session(family_id),
        max_age=SESSION_TTL_HOURS * 3600, httponly=True, secure=True, samesite="lax", path="/",
    )
    return resp


@app.get("/logout")
def app_logout():
    """Abmelden from the web app: clear the session cookie and show the friendly
    'text Luca Update for a fresh link' page (the natural re-entry point)."""
    resp = _expired_page()
    resp.delete_cookie(COOKIE_NAME, path="/")
    return resp


@app.get("/link-preview.png")
def link_preview():
    """Public (unauthenticated) OG image for the WhatsApp link card — branded, no data."""
    return FileResponse(WEBAPP_DIR / "link-preview.png", media_type="image/png")


@app.get("/luca-l.webp")
def luca_l_glyph():
    """Public static asset: the transparent L glyph used inside the web app."""
    return FileResponse(
        WEBAPP_DIR / "luca-l.webp",
        media_type="image/webp",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/luca-watercolor-bg.webp")
def watercolor_bg():
    """Public static asset: the watercolor stage background of the web app."""
    return FileResponse(
        WEBAPP_DIR / "luca-watercolor-bg.webp",
        media_type="image/webp",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/app")
def app_page(request: Request):
    """Serve the web app with the family's data INLINED (window.__MARA_DATA__). Building
    it here and embedding it means the page renders on its first request — no separate
    (slow) /api/update round-trip on load."""
    import json as _json
    family_id = read_session(request.cookies.get(COOKIE_NAME))
    if not family_id:
        return _expired_page()
    family = fetch_one("select * from families where id=%s", (family_id,))
    if not family:
        return _expired_page()
    # THE Gate-1 metric: she opened her overview (real browser with a session — the
    # WhatsApp preview crawler never gets here). "brief read" = brief_sent followed
    # by an app_opened within a day; correlated in the digest/pulse, not here.
    log_event(family_id, "app_opened")
    html = (WEBAPP_DIR / "index.html").read_text(encoding="utf-8")
    data = _json.dumps(build_update_payload(family), ensure_ascii=False)
    # </ inside a <script> would close it early; escape the slash defensively.
    inject = "<script>window.__MARA_DATA__=" + data.replace("</", "<\\/") + ";</script>"
    # no-store: personal data is inlined AND browsers heuristically cache pages that
    # send no cache headers — phones kept running week-old JS after deploys.
    return HTMLResponse(html.replace("</head>", inject + "</head>", 1),
                        headers={"Cache-Control": "no-store"})


@app.get("/api/update")
def api_update(request: Request):
    family_id = read_session(request.cookies.get(COOKIE_NAME))
    if not family_id:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    family = fetch_one("select * from families where id=%s", (family_id,))
    if not family:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return build_update_payload(family)


def _session_family(request: Request):
    family_id = read_session(request.cookies.get(COOKIE_NAME))
    if not family_id:
        return None
    return fetch_one("select * from families where id=%s", (family_id,))


@app.post("/api/action")
async def api_action(request: Request):
    """Web-app task actions: remind / delegate + their undos. Session-gated; the task
    must belong to the logged-in family. Delegating messages the partner for real
    (the tap IS the manager's explicit go-ahead — same guarantee as the chat confirm)."""
    family = _session_family(request)
    if not family:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    body = await request.json()
    action, task_id = body.get("action"), body.get("task_id")
    task = fetch_one("select * from tasks where id=%s and family_id=%s",
                     (task_id, family["id"]))
    if not task:
        return JSONResponse({"ok": False, "error": "task_not_found"}, status_code=404)

    if action == "remind":
        # Evening-before if there's a due date with headroom, else tomorrow.
        execute("update tasks set remind_at = case when due is not null and due > now() + interval '14 hours' "
                "then due - interval '12 hours' else now() + interval '24 hours' end, "
                "updated_at=now() where id=%s", (task["id"],))
        log_event(family["id"], "web_remind_set")
        return {"ok": True}

    if action == "undo_remind":
        execute("update tasks set remind_at=null, updated_at=now() where id=%s", (task["id"],))
        return {"ok": True}

    if action == "delegate":
        if not family.get("partner_phone"):
            return JSONResponse({"ok": False, "error": "no_partner"}, status_code=400)
        if family.get("partner_opt_out_at"):
            return JSONResponse({"ok": False, "error": "partner_opted_out"}, status_code=400)
        from .tools import send_partner_handoff
        from .proactive import CHASE_STEPS
        ctx = {"send_to": lambda p, t: send_message(p, t),
               "send_template": lambda p, n, a: send_template(p, n, "de", a)}
        send_partner_handoff(family, task["title"], ctx)
        execute(f"update tasks set assignee='partner', status='delegated', "
                f"remind_at = now() + interval '{CHASE_STEPS[0]['day']} days', "
                f"updated_at=now() where id=%s", (task["id"],))
        log_event(family["id"], "task_delegated")
        return {"ok": True}

    if action == "undo_delegate":
        execute("update tasks set assignee='manager', status='open', remind_at=null, "
                "updated_at=now() where id=%s", (task["id"],))
        # The partner may already have the handoff — tell them honestly, best effort.
        if family.get("partner_phone") and not family.get("partner_opt_out_at"):
            send_message(family["partner_phone"],
                         f"Kurzes Update: „{task['title']}“ hat sich erledigt — alles gut, "
                         "du brauchst nichts zu machen.")
        return {"ok": True}

    return JSONResponse({"ok": False, "error": "unknown_action"}, status_code=400)


@app.post("/api/profile")
async def api_profile(request: Request):
    """Save profile fields from the web app (name, PLZ). The phone number is the
    WhatsApp identity — changing it needs a re-verification flow that doesn't exist
    yet, so it is read-only here."""
    family = _session_family(request)
    if not family:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    body = await request.json()
    name = (body.get("name") or "").strip()[:80]
    plz = "".join(c for c in (body.get("plz") or "") if c.isdigit())[:5]
    if name:
        execute("update families set manager_name=%s where id=%s", (name, family["id"]))
    from .geo import bundesland_from_plz
    execute("update families set plz=%s, bundesland=coalesce(%s, bundesland) where id=%s",
            (plz or None, bundesland_from_plz(plz), family["id"]))
    return {"ok": True}


@app.post("/api/suggestions")
async def api_suggestions(request: Request):
    """One-tap ja/nein on an email suggestion from the web app's 'Aus deinen Mails'
    card. Accept files it like a dictated task (reminder from due); decline closes
    it reason-less ('dropped') — chat declines carry richer reasons."""
    family = _session_family(request)
    if not family:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    body = await request.json()
    sid = (body.get("id") or "").strip()
    action = body.get("action")
    if not sid or action not in ("accept", "decline"):
        return JSONResponse({"ok": False, "error": "bad_request"}, status_code=400)
    task = fetch_one("select * from tasks where id=%s and family_id=%s "
                     "and source='gmail' and status='suggested'", (sid, family["id"]))
    if not task:
        return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
    if action == "accept":
        remind = None
        if task.get("due"):
            from datetime import timedelta, timezone as _tz, datetime as _dt
            d = task["due"]
            if d - timedelta(hours=14) > _dt.now(_tz.utc):
                remind = d - timedelta(hours=14)
        execute("update tasks set status='open', remind_at=%s, updated_at=now() "
                "where id=%s", (remind, sid))
        log_event(family["id"], "gmail_suggestion_accepted")
    else:
        execute("update tasks set status='cancelled', closed_via='dropped', "
                "updated_at=now() where id=%s", (sid,))
        log_event(family["id"], "gmail_suggestion_declined")
    return {"ok": True}


@app.post("/api/partner")
async def api_partner(request: Request):
    """Add/replace or remove the partner from the web app. Removing hands their open
    delegated tasks back to the manager (no orphaned chases)."""
    family = _session_family(request)
    if not family:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    body = await request.json()
    if body.get("remove"):
        execute("update families set partner_name=null, partner_phone=null, partner_role=null "
                "where id=%s", (family["id"],))
        execute("update tasks set assignee='manager', status='open', remind_at=null, updated_at=now() "
                "where family_id=%s and assignee='partner' and status in ('delegated','chasing')",
                (family["id"],))
        return {"ok": True}
    name = (body.get("name") or "").strip()[:80]
    if not name:
        return JSONResponse({"ok": False, "error": "name_required"}, status_code=400)
    from .onboarding import normalize_phone
    phone = normalize_phone(body.get("phone") or "") if body.get("phone") else None
    # Same collision guard as the chat path: a partner number can't be her own or an
    # existing manager number (one WhatsApp number = one identity).
    if phone:
        if phone == family.get("manager_phone"):
            return JSONResponse({"ok": False, "error": "own_number",
                "message": "Das ist deine eigene Nummer — dein Team braucht eine andere."},
                status_code=409)
        if fetch_one("select 1 from families where manager_phone=%s limit 1", (phone,)):
            return JSONResponse({"ok": False, "error": "number_is_manager",
                "message": "Diese Nummer hat schon ein eigenes Luca-Konto und kann nicht "
                           "gleichzeitig Team-Nummer sein."}, status_code=409)
    execute("update families set partner_name=%s, partner_phone=%s, partner_role=%s, "
            "partner_opt_out_at=null where id=%s",
            (name, phone, (body.get("relation") or "").strip()[:40] or None, family["id"]))
    return {"ok": True, "phone": phone or ""}


@app.get("/oauth/google/start")
def google_oauth_start_page(request: Request):
    """Session-gated: 'Kalender verbinden' in the web app. Shows WHOSE household the
    Google account is about to be attached to, and only a POST (same-site cookie
    required) starts the Google round-trip. Review finding on the F2 fix: the session
    cookie itself is set by whoever opens a magic link, so an attacker could log a
    victim into HIS family via his own /u/<token>#connect and let her connect her
    Google there. Naming the household is the deterministic, code-owned confirmation
    the project rule demands for cross-person actions — a stranger's name stops her."""
    from .gcal import GCAL_ENABLED
    family_id = read_session(request.cookies.get(COOKIE_NAME))
    if not family_id:
        return _expired_page()
    if not GCAL_ENABLED:
        return HTMLResponse(_page("Bald verfügbar", "<p>Die Kalender-Verbindung ist "
                                  "noch nicht freigeschaltet.</p>"), status_code=503)
    fam = fetch_one("select manager_name, partner_name, manager_phone from families where id=%s",
                    (family_id,))
    if not fam:
        return _expired_page()
    import html as _html
    who = _html.escape(fam["manager_name"] or "")
    team = f" (Team: {_html.escape(fam['partner_name'])})" if fam.get("partner_name") else ""
    # The household's own WhatsApp number, masked: names are free text an attacker
    # can copy into HIS family, the number he cannot — this is what she recognises.
    ph = fam.get("manager_phone") or ""
    masked = f"{ph[:3]} ••• {ph[-4:]}" if len(ph) >= 8 else "unbekannt"
    body = (f"<h1>Google verbinden</h1>"
            f"<p>Du verbindest dein Google-Konto mit dem Luca-Haushalt von "
            f"<b>{who}</b>{team}, WhatsApp <b>{_html.escape(masked)}</b>.</p>"
            f"<p style='margin-top:10px'>Ist das nicht deine Nummer? Dann bitte abbrechen.</p>"
            f"<form method='post' action='/oauth/google/start' style='margin-top:22px'>"
            f"<button type='submit' style='background:#1E3A8A;color:#fff;border:0;border-radius:999px;"
            f"padding:12px 22px;font-size:16px;cursor:pointer'>Weiter zu Google</button></form>"
            f"<p style='margin-top:14px'><a href='/app' style='color:#6B5B50'>Abbrechen</a></p>")
    return HTMLResponse(_page("Google verbinden", body))


@app.post("/oauth/google/start")
def google_oauth_start(request: Request):
    """The confirmed start: mints the nonce and sends her to Google. POST-only so a
    cross-site link can't trigger it (SameSite=Lax cookies aren't sent on cross-site
    POSTs), and the GET above has shown her whose household this is."""
    from .gcal import GCAL_ENABLED, auth_url
    family_id = read_session(request.cookies.get(COOKIE_NAME))
    if not family_id:
        return _expired_page()
    if not GCAL_ENABLED:
        return HTMLResponse(_page("Bald verfügbar", "<p>Die Kalender-Verbindung ist "
                                  "noch nicht freigeschaltet.</p>"), status_code=503)
    from .webauth import make_session
    # (Audit F2) state alone was a reusable, browser-unbound token: an attacker could
    # hand a victim a genuine consent URL carrying HIS state and receive HER Google
    # tokens. Bind the round-trip to THIS browser: a one-time nonce lives both in
    # state and in a short-lived httpOnly cookie; the callback must see both match
    # AND the session cookie must belong to the same family.
    # state = the nonce only. The family comes from the session cookie at the
    # callback, so no bearer token ever travels through Google's URLs or browser history.
    nonce = secrets.token_urlsafe(16)
    log_event(family_id, "oauth_started")
    resp = RedirectResponse(auth_url(state=nonce), status_code=303)
    resp.set_cookie(OAUTH_NONCE_COOKIE, nonce, max_age=OAUTH_NONCE_TTL_S, httponly=True,
                    secure=True, samesite="lax", path="/oauth/google/")
    return resp


@app.get("/oauth/google/callback")
def google_oauth_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    from .gcal import exchange_code, save_connection, get_connection, sync_family
    state_nonce = state or ""
    family_id = read_session(request.cookies.get(COOKIE_NAME))
    cookie_nonce = request.cookies.get(OAUTH_NONCE_COOKIE, "")
    bound = bool(family_id) and bool(state_nonce) and bool(cookie_nonce) \
        and _ct_equal(state_nonce, cookie_nonce)
    if not bound:
        try:
            if family_id:
                log_event(family_id, "oauth_callback_rejected")
        except Exception:
            pass   # a reject page must never 500 on telemetry
        # Not "Link abgelaufen": her Luca link is fine — this browser just can't be
        # matched to the flow (took >30 min at Google, different browser/in-app
        # browser, or a forged link). Tell her the actual next step.
        body = ("<h1>Das hat nicht geklappt</h1>"
                "<p>Ich konnte die Google-Verbindung diesem Browser nicht zuordnen. "
                "Bitte öffne deinen Überblick noch einmal aus WhatsApp und tippe dort "
                "im selben Browser auf „Mit Google fortfahren“.</p>")
        # Deliberately NOT clearing the nonce cookie here: a forged/stale callback must
        # not be able to kill her own pending round-trip (it expires on its own).
        return HTMLResponse(_page("Google-Verbindung", body), status_code=401)
    if error or not code:
        # she cancelled the consent, or Google refused (error is Google's short code,
        # e.g. access_denied / admin_policy_enforced — no user data)
        log_event(family_id, f"oauth_cancelled:{(error or 'no_code')[:40]}")
        resp = RedirectResponse("/app")   # no drama
        resp.delete_cookie(OAUTH_NONCE_COOKIE, path="/oauth/google/")
        return resp
    try:
        tok = exchange_code(code)
    except Exception as e:
        log.error("google oauth exchange failed: %s", type(e).__name__)
        status = getattr(getattr(e, "response", None), "status_code", "")
        log_event(family_id, f"oauth_exchange_failed:{type(e).__name__}:{status}")
        return RedirectResponse("/app")
    if not tok.get("refresh_token"):
        log_event(family_id, "oauth_no_refresh_token")
    if tok.get("refresh_token"):
        conn = save_connection(family_id, tok["refresh_token"], tok.get("email"), tok.get("scope", ""))
        try:
            sync_family(conn)   # first sync inline → events visible immediately
        except Exception as e:
            log.error("first gcal sync failed: %s", type(e).__name__)
        gmail_on = "gmail.readonly" in (tok.get("scope", "") or "")
        log_event(family_id, "gmail_connected" if gmail_on else "calendar_connected")
        if gmail_on:
            # Fast-follow highlight reel: sweep NOW (not on the next cron, ~15 silent
            # minutes later) and announce what was found while she is provably
            # in-window — the concierge first hour, not an empty room.
            import threading
            threading.Thread(target=_first_sweep_reel, args=(family_id, str(conn["id"])), daemon=True).start()
        # Close the loop where it started: one warm line back in WhatsApp (she is
        # inside her 24h window — she just tapped the connect link from the chat).
        # Wording matches what she ACTUALLY granted, so Luca never over/under-promises.
        family = fetch_one("select * from families where id=%s", (family_id,))
        if family:
            if gmail_on:
                note = ("Verbunden ✓ Deine Termine fließen ab jetzt automatisch in den "
                        "Überblick — und ich schau gerade einmal durch deine letzten "
                        "Mails. Meld mich gleich mit dem, was ich finde.")
            else:
                note = ("Kalender verbunden ✓ Deine Termine fließen ab jetzt automatisch "
                        "in deinen Überblick. E-Mails lesen kommt als Nächstes — ich sag "
                        "dir Bescheid, sobald das so weit ist.")
            # She may have tapped an old link days later — outside the 24h window a free-form
            # send is rejected (Lea, 2026-09-26: "Kalender verbunden ✓" never arrived).
            if _send_manager_windowed(family, note):
                save_message(family_id, "assistant", note, party="manager")
        resp = RedirectResponse("/app#connected-mail" if gmail_on else "/app#connected")
        resp.delete_cookie(OAUTH_NONCE_COOKIE, path="/oauth/google/")
        return resp
    return RedirectResponse("/app")


def _send_manager_windowed(family: dict, text: str) -> bool:
    """Free-form inside her 24h window; outside it the reminder_manager template carries
    a short gist (text itself stays in the thread for the web app / next reply)."""
    from .whatsapp import IS_360
    from .family import manager_in_window
    if IS_360 and not manager_in_window(family["id"]):
        gist = text if len(text) <= 160 else text[:157].rsplit(" ", 1)[0] + "…"
        return bool(send_template(family["manager_phone"], "reminder_manager", "de",
                                  [family["manager_name"], gist]))
    return bool(send_message(family["manager_phone"], text))


def _first_sweep_reel(family_id: str, connection_id: str):
    """Background: run the first Gmail sweep of THIS connection immediately after
    connect and deliver the highlight reel as one warm message. Honest in every
    direction — names what was found, says calmly that nothing needs her right now,
    or admits the inbox could not be read. A reconnect of an already-swept account
    sends no reel (its "Verbunden ✓" line is enough)."""
    try:
        from .gmail_sweep import sweep_family
        from .proactive import pending_gmail_lines, _mark_offered
        from .agent import build_system_prompt, compose_proactive
        conn = fetch_one("select * from google_connections where id=%s and family_id=%s",
                         (connection_id, family_id))
        if not conn:
            return
        if conn.get("last_gmail_sync_at") is not None:
            sweep_family(conn)   # catch up quietly, no announcement
            return
        before = fetch_one("select count(*) as n from processed_gmail where family_id=%s",
                           (family_id,))["n"]
        n_new = sweep_family(conn)
        scanned = fetch_one("select count(*) as n from processed_gmail where family_id=%s",
                            (family_id,))["n"] - before
        family = fetch_one("select * from families where id=%s", (family_id,))
        if not family or family.get("paused_at"):
            return
        if n_new is not None and n_new < 0:
            directive = ("Sie hat gerade ihr Postfach verbunden, aber der erste Blick hinein hat "
                         "technisch nicht geklappt. EINE kurze, ehrliche Nachricht: du konntest "
                         "die Mails gerade nicht lesen, versuchst es in Kürze automatisch noch "
                         "einmal, sie muss nichts tun. Kein Drama. Nur die Nachricht.")
        elif n_new and n_new > 0:
            listed = pending_gmail_lines(family_id, limit=5)
            directive = (
                f"Sie hat gerade ihr Postfach verbunden, und du hast ihre letzten zwei "
                f"Wochen durchgesehen ({max(scanned, n_new)} Mails geprüft). Dabei gefunden, "
                f"noch NICHT eingetragen: {listed}. EINE warme Nachricht: sag, dass du "
                f"durchgesehen hast, nenn die Funde kompakt und frag, ob du sie eintragen "
                f"sollst — ein Ja reicht. Nur die Nachricht."
            )
        else:
            count = f" ({scanned} Mails geprüft)" if scanned else ""
            directive = (
                f"Sie hat gerade ihr Postfach verbunden, und du hast ihre letzten zwei "
                f"Wochen durchgesehen{count} — nichts dabei, was sie gerade braucht. EINE "
                f"kurze, ruhige Nachricht: durchgesehen, aktuell nichts Wichtiges, du bleibst "
                f"ab jetzt dran. Kein Bedauern. Nur die Nachricht."
            )
        msg = compose_proactive(build_system_prompt(family), directive,
                                family_id=family_id, kind="gmail_first_reel")
        if _send_manager_windowed(family, msg):
            save_message(family_id, "assistant", msg, party="manager")
            log_event(family_id, "gmail_suggestions_offered")
            _mark_offered(family_id)
    except Exception as e:
        log.error("first sweep reel failed: %s", type(e).__name__)


@app.post("/api/relink")
async def api_relink(request: Request):
    """A fresh magic link for the SAME logged-in family, used to hop from an in-app
    browser (WhatsApp's WebView on iOS, where Google refuses OAuth) into real Safari:
    the new browser has no session cookie, so it needs its own token. Same TTL and
    hashing as every other link; logs the hop for the funnel."""
    family = _session_family(request)
    if not family:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        body = {}
    log_event(family["id"], "oauth_inapp_browser_hop")
    frag = "#connect" if (body or {}).get("purpose") == "connect" else ""
    return {"url": app_link(family["id"]) + frag}


@app.post("/api/connections/disconnect")
async def api_disconnect(request: Request):
    from .gcal import disconnect
    family = _session_family(request)
    if not family:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        body = {}
    disconnect(family["id"], (body or {}).get("connection_id") or None)
    log_event(family["id"], "calendar_disconnected")
    return {"ok": True}


@app.post("/cron/tick")
def cron_tick(request: Request, token: str = ""):
    """The proactive heartbeat. A cron (Supabase pg_cron / hosted cron) POSTs here on
    a schedule; we process every task whose reminder or chase nudge is due. Guarded by
    a shared secret so a public URL can't be triggered openly."""
    from fastapi.responses import JSONResponse
    from .proactive import (run_due_nudges, run_due_briefs, run_founder_digest,
                            run_signup_nudges, run_gmail_suggestion_digest, run_first_day_engagement)

    if not _shared_secret_ok(request, token):
        log.warning("cron tick rejected: missing/bad token")   # access log is off — this is the trace
        return JSONResponse(status_code=403, content={"error": "forbidden"})

    deliver = lambda phone, text: send_message(phone, text)
    # kwargs pass-through: weekly_update sends body_params + button_url_param
    deliver_tmpl = (lambda phone, name, *a, **kw:
                    send_template(phone, name, "de", *a, **kw))
    # Sweep Gmail BEFORE composing the digest, so suggestions found this tick can be
    # offered in the same tick.
    from .gmail_sweep import run_gmail_sweeps
    swept = run_gmail_sweeps()  # Gmail → suggested tasks (no-op until Gmail granted)
    sent = (run_due_nudges(send_to=deliver, send_template=deliver_tmpl)
            + run_due_briefs(send_to=deliver, send_template=deliver_tmpl)
            + run_founder_digest(send_to=deliver)
            + run_signup_nudges(send_template=deliver_tmpl)
            + run_first_day_engagement(send_to=deliver)
            + run_gmail_suggestion_digest(send_to=deliver))
    from .gcal import run_due_syncs
    synced = run_due_syncs()    # Google-Calendar pulls (no-op until connected)
    prune_processed_inbound()   # housekeeping for the webhook-dedupe table
    prune_expired_tokens()      # housekeeping for expired magic-link tokens
    log.info("cron tick processed %d item(s), %d gmail suggestion(s)", len(sent), swept)
    return {"processed": len(sent), "gmail_swept": swept,
            "sent": [{"to": s["to"], "kind": s["kind"]} for s in sent]}


def deliver_first_message(family: dict, to_phone: str, inbound_msg_id: str | None = None):
    """The deterministic first-contact intro, typing-paced. Section 2 follows Section 1
    automatically (no wait for a reply). Runs in the BACKGROUND so the webhook acks
    instantly — a slow response would make the provider retry and double-send.

    Each bubble: show 'typing…' (real on 360dialog, a no-op on the sandbox), pause a
    human moment, send, persist. The first bubble's typing also marks the inbound read."""
    section1, section2 = build_first_message(family)
    for i, bubble in enumerate(section1):
        send_typing(to_phone, inbound_msg_id if i == 0 else None)
        time.sleep(typing_delay(bubble))
        send_message(to_phone, bubble)
        save_message(family["id"], "assistant", bubble, party="manager")
    time.sleep(SECTION_GAP_S)
    for bubble in section2:
        send_typing(to_phone)
        time.sleep(typing_delay(bubble))
        send_message(to_phone, bubble)
        save_message(family["id"], "assistant", bubble, party="manager")
    log.info("first-message sequence sent to family=%s (%d bubbles)",
             family["id"], len(section1) + len(section2))
    time.sleep(SECTION_GAP_S)
    _maybe_send_contact_tip(family, "manager", to_phone)


def deliver_app_link(to_phone: str, family: dict, flavor: str = "update") -> bool:
    """Mint a fresh magic link and send it as an interactive 'Überblick öffnen' button
    (raw-URL text fallback if the provider can't do interactive). Luca IS the login —
    `flavor='login'` clarifies there's no password/account; `flavor='update'` is the
    overview framing. Saves the assistant turn + logs. Returns True if delivered.
    Shared by the 'Update'/'Login' keyword paths and the send_app_link tool."""
    link = app_link(family["id"])
    btn = "Überblick öffnen"
    if flavor == "connect":
        # opens the web app straight on Verbindungen with the Google sheet up
        link += "#connect"
        body = "Hier kannst du Google verbinden — Kalender und Postfach, du entscheidest, was:"
        footer = "Jederzeit trennbar"
        btn = "Google verbinden"
    elif flavor == "login":
        body = "Hier ist dein Überblick:"
        footer = "Nur für dich"
    else:
        body = "Hier ist dein Überblick — in Ruhe, bevor die Woche losgeht."
        footer = "Schreib „Update“ für einen frischen Link"
    ok = send_cta_url(to_phone, body, btn, link, footer=footer)
    if not ok:
        ok = send_message(to_phone, f"{body}\n\n👉 {link}")
    if ok:  # only record what actually reached her
        save_message(family["id"], "assistant", "Überblick-Link geschickt (Button)", party="manager")
        log_event(family["id"], "app_link_sent")
    return ok


@app.post("/webhook/whatsapp")
async def whatsapp_webhook(request: Request, background_tasks: BackgroundTasks, token: str = ""):
    """The one endpoint that matters. The active provider POSTs every inbound message
    here — Twilio as form data, 360dialog as WhatsApp Cloud-API JSON.

    AUTH: the provider sends CRON_SECRET — preferably as the X-Luca-Token header,
    legacy ?token=<CRON_SECRET> in the URL still accepted (see _shared_secret_ok).
    Without it, anyone who finds the public URL could POST a forged payload and
    impersonate a family member (the sender is just a phone number in the JSON).

    Two guards keep one WhatsApp message = one reply, always:
      1. claim_inbound(): the provider redelivers a webhook until it gets a fast 2xx;
         claiming the message id makes processing idempotent across redeliveries.
      2. Instant ack: ALL real work (DB, Claude, media, sends) runs in the background —
         a webhook that takes seconds to answer is exactly what triggers redelivery."""
    from fastapi.responses import JSONResponse
    if not _shared_secret_ok(request, token):   # fails CLOSED when no secret is set
        log.info("webhook call with missing/bad token rejected")
        return JSONResponse(status_code=403, content={"error": "forbidden"})
    if IS_360:
        payload = await request.json()
        inbound = parse_inbound_360(payload)
        if inbound is None:
            # Not a user message — but possibly delivery statuses: record them (the
            # only ground truth that sends actually reach phones; see July outage).
            from .whatsapp import parse_statuses_360
            statuses = parse_statuses_360(payload)
            if statuses:
                background_tasks.add_task(record_outbound_statuses, statuses)
            return {"ok": True}
    else:
        form = dict(await request.form())
        inbound = parse_inbound(form)

    if not claim_inbound(inbound.get("msg_id")):
        log.info("duplicate webhook delivery ignored")   # id only, never content
        return {"ok": True}

    background_tasks.add_task(process_inbound, inbound)
    return {"ok": True}


# One inbound at a time per sender: prevents interleaved replies and the double-intro
# race (two first messages in the same second both passing is_first_contact). Keyed by
# sender phone, so the manager and partner threads never block each other. In-process
# is enough — we run a single instance (see Procfile).
_sender_locks: dict = {}
_sender_locks_guard = Lock()


def _sender_lock(phone: str) -> Lock:
    with _sender_locks_guard:
        if len(_sender_locks) > 5000:   # strangers' numbers must not accumulate forever
            _sender_locks.clear()
        return _sender_locks.setdefault(phone, Lock())


def record_outbound_statuses(statuses: list):
    """Upsert delivery statuses, keeping the furthest state per message (sent →
    delivered → read; failed is terminal). Content-free rows; errors must never
    bubble (this rides the webhook's background queue)."""
    rank_sql = ("case %s when 'sent' then 1 when 'delivered' then 2 "
                "when 'read' then 3 when 'failed' then 9 else 0 end")
    try:
        for st in statuses:
            execute(
                f"""insert into outbound_status (msg_id, status, error_code)
                    values (%s,%s,%s)
                    on conflict (msg_id) do update set
                      status = case when ({rank_sql % 'excluded.status'}) >= ({rank_sql % 'outbound_status.status'})
                               then excluded.status else outbound_status.status end,
                      error_code = coalesce(excluded.error_code, outbound_status.error_code),
                      updated_at = now()""",
                (st["msg_id"], st["status"], st.get("error_code")))
    except Exception as e:
        log.info("status recording failed: %s", type(e).__name__)


OAUTH_NONCE_COOKIE = "mara_oauth"
OAUTH_NONCE_TTL_S = 30 * 60   # Google's consent screen can take a while on a phone


def _shared_secret_ok(request: Request, token: str = "") -> bool:
    """Webhook / cron gate. (Audit F4) The secret used to live ONLY in the URL query
    string (access logs, provider dashboards). Preferred carrier is now the
    `X-Luca-Token` header; `?token=` stays accepted until the 360dialog webhook and
    the pg_cron job are re-registered with the header. Constant-time compare; an
    unset secret refuses everything rather than letting everything through."""
    from .config import CRON_SECRET
    supplied = request.headers.get("x-luca-token") or token or ""
    return bool(CRON_SECRET) and _ct_equal(supplied, CRON_SECRET)


def _ct_equal(a: str, b: str) -> bool:
    """Constant-time string compare that never raises: hmac.compare_digest on str
    throws TypeError for non-ASCII input (a forged ?token=%C3%A9 turned the auth gate
    into a 500). Compare bytes instead."""
    return hmac.compare_digest(a.encode("utf-8", "surrogateescape"),
                               b.encode("utf-8", "surrogateescape"))


# NORMALISED forms only (see _normalize_short_reply): "✔" is U+2714 without U+FE0F —
# the FE0F form never matched after normalisation and let ✔️ bypass the guard.
_CONFIRM_EMOJI = ("👍", "✅", "\u2714", "✓")
# Skin-tone modifiers (U+1F3FB–U+1F3FF) and the emoji variation selector (U+FE0F):
# an iPhone with a chosen tone sends "👍🏼", and Meta reactions carry them too —
# without stripping, the "deterministic" 👍 guards never fire for those users.
_EMOJI_MODIFIERS = re.compile("[\U0001F3FB-\U0001F3FF\uFE0F]")


def _normalize_short_reply(text: str) -> str:
    return _EMOJI_MODIFIERS.sub("", text or "").strip().lower().rstrip(".!")
# Words that may appear in a bare done-confirmation without changing its meaning.
_CONFIRM_ALLOWED = {"ist", "alles", "schon", "jetzt", "erledigt", "done"}
_CONFIRM_PLEASANTRIES = {"danke", "dankeschön", "dank", "dir", "vielen", "sehr", "super"}


_VOICE_WORDS = ("sprachnotiz", "sprachnotiz update", "update als sprachnotiz",
                "als sprachnotiz", "sprachnotiz bitte", "vorlesen", "lies vor")


def _is_voice_update_answer(family: dict, inbound: dict, lowered: str) -> bool:
    """Does this message ask to HEAR today's update? Either a "Sprachnotiz" word,
    or a 👍 answering the separate "Magst du das als Sprachnotiz hören?" message —
    a REACTION must target exactly that message (provider id stored when it was
    sent), a TYPED 👍 counts only while it is still the last thing Luca said. So a
    👍 on the update itself, a delegation status or a mail-suggestion line never
    starts a voice session."""
    from .voice import voice_out_available
    if not voice_out_available():
        return False   # no voice pipe (Twilio sandbox): a 👍 stays a normal reply
    if lowered in _VOICE_WORDS:
        return True
    if lowered not in _CONFIRM_EMOJI or not family.get("voice_ask_row_id"):
        return False
    reacted_to = inbound.get("reacted_to")
    if reacted_to:
        return reacted_to == family.get("voice_ask_msg_id")
    last = fetch_one(
        "select id from messages where family_id=%s and party='manager' "
        "and role='assistant' order by created_at desc limit 1", (family["id"],))
    return bool(last) and str(last["id"]) == str(family["voice_ask_row_id"])


def _is_partner_voice_answer(family: dict, inbound: dict, lowered: str) -> bool:
    """Partner asks to HEAR his list: a "Sprachnotiz" word, or a 👍 answering the
    separate partner ask — reaction targeting exactly it, or typed while it is the
    last thing Luca said to him. Checked BEFORE the done-confirm guard, and this
    strict, so a 👍 on a hand-off or a chase nudge keeps its delegation meaning."""
    from .voice import voice_out_available
    if not voice_out_available():
        return False
    if lowered in _VOICE_WORDS:
        return True
    if lowered not in _CONFIRM_EMOJI or not family.get("partner_voice_ask_row_id"):
        return False
    reacted_to = inbound.get("reacted_to")
    if reacted_to:
        return reacted_to == family.get("partner_voice_ask_msg_id")
    last = fetch_one(
        "select id from messages where family_id=%s and party='partner' "
        "and role='assistant' order by created_at desc limit 1", (family["id"],))
    return bool(last) and str(last["id"]) == str(family["partner_voice_ask_row_id"])


_BLOCK_EMOJI = ("✅", "\u2714", "✓", "🗑")


def _deliver_block_result(family: dict, role: str, phone: str, handled: dict):
    """Send the deterministic answer to a list emoji: an optional one-line reply, then
    the re-rendered block(s), each stamped with its provider id for the next tap."""
    from . import blocks
    from . import whatsapp as _wa
    reply = handled.get("reply")
    confirm = handled.get("confirm")
    if reply:
        send_message(phone, reply)
        row = save_message(family["id"], "assistant", reply, party=role)
        if confirm:
            blocks.record_sent(family["id"], role, confirm["kind"], confirm["ids"], row, _wa.last_sent_id)
    for kind, text, ids in handled.get("blocks") or []:
        send_message(phone, text)
        row = save_message(family["id"], "assistant", text, party=role)
        blocks.record_sent(family["id"], role, kind, ids, row, _wa.last_sent_id)
    log_event(family["id"], "block_emoji_handled")


def _is_partner_confirm(lowered: str) -> bool:
    """True when a partner message is unambiguously 'done' — including pleasantry
    variants like 'ist erledigt, danke' or 'Erledigt!'. Deliberately conservative:
    every remaining word must come from a small allowed set, so anything with a
    negation ('noch nicht erledigt'), a date, or another task name falls through to
    the model. Emoji confirms stay exact-match."""
    if lowered in _CONFIRM_EMOJI:
        return True
    words = [w for w in re.sub(r"[.,!?…\"'„“”]", " ", lowered).split()
             if w not in _CONFIRM_PLEASANTRIES]
    if not words:
        return False
    return set(words) <= _CONFIRM_ALLOWED and ("erledigt" in words or "done" in words)


def process_inbound(inbound: dict):
    """The whole message loop, off the webhook's clock. Runs in FastAPI's background
    threadpool after the 200 went out; an exception here must never bubble (the ack is
    already sent — a crash would only lose THIS message, never trigger a resend storm)."""
    try:
        with _sender_lock(inbound["phone"]):
            _process_inbound(inbound)
    except Exception as e:
        log.error("inbound processing failed: %s", type(e).__name__)  # type only, never content
        try:
            # They messaged seconds ago (inside the 24h window) — a warm honest line
            # beats silence, which reads as "Luca ignored me".
            send_message(inbound["phone"],
                         "Uff, da ist bei mir gerade was schiefgegangen. Magst du es "
                         "gleich nochmal probieren?")
        except Exception:
            pass


CONTACT_TIP = ("Kleiner Tipp: Speicher mich als Kontakt — dann steht oben „Luca“ statt der "
               "Nummer. Einfach auf die Karte tippen.")


def _maybe_send_contact_tip(family: dict, role: str, phone: str):
    """WhatsApp shows a business's NUMBER in the chat header until the user saves the
    contact (only verified 'Official Business Accounts' get their name there). So once
    per person, right after a reply (= in-window), Luca sends one line + its own
    contact card; one tap saves it and the header reads "Luca" (Sarah, 2026-09-21:
    "da steht nur eine Nummer")."""
    # OFF by default (Tim, 2026-09-21: no extra friction). Root cause of the number in
    # the header is Meta not having APPROVED the display name yet (360dialog
    # /health_status says so). Only switch this on (CONTACT_TIP_ENABLED=true) if the
    # header still shows the number AFTER that approval.
    import os
    if os.environ.get("CONTACT_TIP_ENABLED", "").lower() not in ("1", "true", "yes"):
        return
    col = "contact_card_sent_at" if role == "manager" else "partner_contact_card_sent_at"
    try:
        if fetch_one(f"select {col} as t from families where id=%s", (family["id"],))["t"]:
            return
        from .whatsapp import send_contact_card
        if send_message(phone, CONTACT_TIP) and send_contact_card(phone):
            execute(f"update families set {col}=now() where id=%s", (family["id"],))
            save_message(family["id"], "assistant", CONTACT_TIP + " [Kontaktkarte gesendet]", party=role)
            log_event(family["id"], "contact_tip_sent")
    except Exception as e:
        log.error("contact tip failed: %s", type(e).__name__)


_ASSETS = Path(__file__).resolve().parent.parent / "assets"


def _send_staged_part(phone: str, part: str) -> bool:
    """One staged bubble: plain text, 'IMG:<file>|<caption>' or 'AUDIO:<file>'.
    Files live under assets/ in the repo (onboarding screenshots, intro voice note)."""
    from .whatsapp import send_image, send_voice_note
    if part.startswith("IMG:"):
        name, _, caption = part[4:].partition("|")
        return send_image(phone, (_ASSETS / name.strip()).read_bytes(), caption.strip())
    if part.startswith("AUDIO:"):
        return send_voice_note(phone, (_ASSETS / part[6:].strip()).read_bytes())
    return send_message(phone, part)


def _flush_queued_notes(family: dict, role: str, phone: str):
    """Deliver queued one-off notes for this person as separate bubbles, right after a
    reply — i.e. provably inside the 24h window. Each note goes out once."""
    try:
        notes = fetch_all("select id, text from queued_notes where family_id=%s and party=%s "
                          "and sent_at is null order by created_at", (family["id"], role))
        for n in notes:
            if send_message(phone, n["text"]):
                execute("update queued_notes set sent_at=now() where id=%s", (n["id"],))
                save_message(family["id"], "assistant", n["text"], party=role)
                log_event(family["id"], "queued_note_sent")
        if not notes:
            # one extra thing per turn at most — never stack the tip onto an announcement
            _maybe_send_contact_tip(family, role, phone)
    except Exception as e:
        log.error("queued note failed: %s", type(e).__name__)


def _process_inbound(inbound: dict):
    # 1. Who is this? The sender is either the household manager or a delegated
    #    partner (they reach us on the same number; we tell them apart by phone).
    family, role = identify_sender(inbound["phone"])
    if family is None:
        # Unknown sender = not onboarded. Don't reveal anything; gentle nudge with a
        # real next step instead of a dead end.
        send_message(
            inbound["phone"],
            "Hi! Ich kenne diese Nummer noch nicht. In zwei Minuten bist du dabei — "
            "dann geht's hier direkt los: https://sagsluca.de/#start",
        )
        log.info("inbound from unknown number — sent onboarding nudge")
        return

    log.info("inbound for family=%s role=%s", family["id"], role)  # id+role only

    # 0. SANDBOX STAGING (the founder's own number only — a DB CHECK constraint on
    #    staging_script.phone makes any other number impossible). While scripted rows
    #    are queued, each inbound from that phone is answered with the NEXT scripted
    #    bubble(s) instead of the brain, so a staged screenshot chat never pollutes
    #    the real family thread. FULLY RECORDED: the inbound and every scripted bubble
    #    go to staging_log, and an event is written per reply. Rows expire after 2h;
    #    when the queue is empty, normal behaviour resumes by itself.
    try:
        staged = fetch_one(
            "select id, text from staging_script where phone=%s and sent_at is null "
            "and created_at > now() - interval '2 hours' order by seq limit 1", (inbound["phone"],))
    except Exception:
        staged = None
    if staged:
        execute("update staging_script set sent_at=now() where id=%s", (staged["id"],))
        execute("insert into staging_log (phone, direction, text, script_id) values (%s,'in',%s,%s)",
                (inbound["phone"], (inbound.get("text") or "[media]")[:500], staged["id"]))
        for i, bubble in enumerate([b.strip() for b in staged["text"].split("\n---\n") if b.strip()]):
            send_typing(inbound["phone"], inbound.get("msg_id") if i == 0 else None)
            time.sleep(typing_delay(bubble) if not bubble.startswith(("IMG:", "AUDIO:")) else 2.5)
            ok = _send_staged_part(inbound["phone"], bubble)
            execute("insert into staging_log (phone, direction, text, script_id) values (%s,%s,%s,%s)",
                    (inbound["phone"], "out" if ok else "out_failed", bubble, staged["id"]))
        log_event(family["id"], "staging_reply_sent")
        return

    # 1a. FIRST CONTACT (manager, no prior messages) → the deterministic, typing-paced
    #     intro (Section 1 then Section 2). Save the inbound first so a race can't
    #     fire a second intro.
    if role == "manager" and is_first_contact(family["id"]):
        save_message(family["id"], "user", inbound["text"] or "(start)", party="manager")
        deliver_first_message(family, inbound["phone"], inbound.get("msg_id"))
        return

    lowered = _normalize_short_reply(inbound["text"])

    # 1a-2. Promised opt-outs, honored DETERMINISTICALLY (never left to the model).
    #   Manager "Pause" → stop proactive messages; replying continues when she writes.
    #   Partner "STOP"  → no further messages to the partner, chase timers cleared.
    if role == "manager" and lowered in ("lösch alles", "lösche alles", "alles löschen", "konto löschen",
                                          "account löschen", "lösch mein konto", "ja löschen", "ja, löschen"):
        # Self-service deletion, promised in the Datenschutzerklärung: two steps, no
        # model in the loop. First message asks once; "JA LÖSCHEN" within 30 minutes
        # wipes the family row and everything keyed to it (cascade).
        save_message(family["id"], "user", inbound["text"], party="manager")
        pending = fetch_one("select 1 from messages where family_id=%s and party='manager' and role='assistant' "
                            "and content like 'Wirklich alles löschen?%%' and created_at > now() - interval '30 minutes' limit 1",
                            (family["id"],))
        if lowered in ("ja löschen", "ja, löschen") and pending:
            fid = family["id"]
            send_message(inbound["phone"], "Erledigt. Dein Konto und alle Daten sind gelöscht — Aufgaben, Nachrichten, "
                                           "Familiendaten, Verbindungen. Danke, dass du Luca ausprobiert hast.")
            for tbl in [r["table_name"] for r in fetch_all(
                    "select table_name from information_schema.columns where table_schema='public' "
                    "and column_name='family_id' and table_name<>'families'")]:
                execute(f"delete from {tbl} where family_id=%s", (fid,))
            execute("delete from families where id=%s", (fid,))
            log.info("family deleted on request")
            return
        if lowered in ("ja löschen", "ja, löschen"):
            return  # no pending ask → ignore, never delete on a stray "ja löschen"
        ask = ("Wirklich alles löschen? Dann schreib mir „JA LÖSCHEN“ — ich lösche dein Konto mit allen "
               "Aufgaben, Nachrichten, Familiendaten und Verbindungen endgültig. Alles andere lässt es, wie es ist.")
        send_message(inbound["phone"], ask)
        save_message(family["id"], "assistant", ask, party="manager")
        return

    if role == "manager" and lowered in ("pause", "stopp", "stop"):
        save_message(family["id"], "user", inbound["text"], party="manager")
        execute("update families set paused_at = now() where id = %s", (family["id"],))
        confirmation = ("Alles klar — ich melde mich nicht mehr von selbst. Deine Sachen "
                        "bleiben notiert, und du kannst mir jederzeit schreiben. Wenn ich "
                        "mich wieder melden soll, sag einfach Bescheid.")
        send_message(inbound["phone"], confirmation)
        save_message(family["id"], "assistant", confirmation, party="manager")
        return
    # 1a-2a. Sprachnotiz, honored DETERMINISTICALLY: a 👍 on today's update (or a
    #   "Sprachnotiz" word) gets THAT update read aloud and opens a short voice
    #   session — per update, never a standing mode (see proactive.start_voice_session).
    if role == "manager" and _is_voice_update_answer(family, inbound, lowered):
        from .proactive import start_voice_session
        save_message(family["id"], "user", inbound["text"], party="manager")
        how = start_voice_session(family, send_message)
        if how == "no_update":
            if lowered in _CONFIRM_EMOJI:
                return   # a 👍 with nothing to read — silence beats a confused reply
            note = ("Gerade hab ich kein frisches Update zum Vorlesen — beim nächsten "
                    "Update reicht ein 👍, dann bekommst du es als Sprachnotiz.")
            send_message(inbound["phone"], note)
            save_message(family["id"], "assistant", note, party="manager")
        return

    if role == "partner" and _is_partner_voice_answer(family, inbound, lowered):
        from .proactive import start_partner_voice_session
        save_message(family["id"], "user", inbound["text"], party="partner")
        start_partner_voice_session(family, send_message)
        return

    # 1a-2c. LIST BLOCKS (Einkaufsliste / Deine Liste / Abgegeben): a ✅ or 🗑️ on a
    #   rendered list — a reaction on it, or typed right after it — acts on exactly the
    #   items that block listed. Deterministic, never the model; other reactions on a
    #   block (👍, ❤️) are social and get no reply.
    if lowered and (inbound.get("reacted_to") or lowered in _BLOCK_EMOJI):
        from . import blocks
        handled = blocks.handle_emoji(family, role, inbound, lowered)
        if handled is not None:
            save_message(family["id"], "user", inbound["text"], party=role)
            _deliver_block_result(family, role, inbound["phone"], handled)
            return

    if role == "partner" and lowered in _CONFIRM_EMOJI and not inbound.get("reacted_to"):
        # A typed 👍 right after Luca asked a yes/no QUESTION ("Soll ich sie kurz
        # fragen?") is "ja", not a done-confirm. The confirm guard below swallowed
        # it silently and the question hung for 16 hours (Tim, 2026-09-17).
        # Nudges ("schon erledigt?") and the "Meinst du … erledigt?" ask stay with
        # the guard: they carry 'erledigt' or are stamped as nudges.
        from .family import get_partner_tasks
        last = fetch_one(
            "select id, content from messages where family_id=%s and party='partner' "
            "and role='assistant' order by created_at desc limit 1", (family["id"],))
        if last and (last.get("content") or "").rstrip().endswith("?") \
                and "erledigt" not in (last.get("content") or "").lower() \
                and not any(str(t.get("last_nudge_row_id")) == str(last["id"])
                            for t in get_partner_tasks(family["id"])):
            log_event(family["id"], "partner_emoji_as_yes")
            q = (last.get("content") or "").strip().replace("\n", " ")[:160]
            inbound["text"] = f"👍 (ja — auf deine Frage „{q}“)"
            lowered = "ja"


    if role == "partner" and _is_partner_confirm(lowered):
        # Deterministic partner confirm — the machinery must not depend on model
        # honesty (models have repeatedly confirmed closes they never made). Two very
        # different inputs share this branch:
        #   WORD ("erledigt", "done"): unambiguous with ONE open item → close in code;
        #     several → the model asks which one (falls through below).
        #   BARE EMOJI (👍/✅/✔/✓, typed or a WhatsApp REACTION): its meaning comes only
        #     from what it answers, so it is resolved here across ALL open items and is
        #     NEVER handed to the model (audit F3 + final review: with 2+ open items the
        #     model closed the chased task on a 👍 meant for something else). A reaction
        #     must target the stamped "schon erledigt?" nudge (tasks.last_nudge_msg_id);
        #     a typed 👍 counts only while that nudge is Luca's latest line in the thread
        #     (tasks.last_nudge_row_id). Un-nudged hand-off → one ack; anything else →
        #     one clarification ask (typed) or silence (reaction) — never a close.
        from .family import get_partner_tasks
        from .tools import execute_tool
        open_items = get_partner_tasks(family["id"])
        emoji = lowered in _CONFIRM_EMOJI
        reacted_to = inbound.get("reacted_to")
        item = None
        if emoji:
            last = fetch_one(
                "select id, content from messages where family_id=%s and party='partner' "
                "and role='assistant' order by created_at desc limit 1", (family["id"],))
            if reacted_to:
                matches = [t for t in open_items
                           if t.get("last_nudge_msg_id") and t["last_nudge_msg_id"] == reacted_to]
            else:
                matches = [t for t in open_items
                           if last and t.get("last_nudge_row_id")
                           and str(t["last_nudge_row_id"]) == str(last["id"])]
            if len(matches) == 1:
                item = matches[0]
            else:
                save_message(family["id"], "user", inbound["text"], party="partner")
                if not open_items:
                    log_event(family["id"], "partner_emoji_nothing_open")
                    return   # nothing to close, nothing to say
                nudged_any = any(t.get("status") == "chasing" or t.get("last_nudge_row_id")
                                 for t in open_items)
                if len(open_items) == 1 and not nudged_any:
                    # Fresh hand-off / just-noted reminder: "got it", never done. Ack a
                    # hand-off ONCE (typed only — a reaction on the ack must not echo it);
                    # an own note gets no reply (its "Notiert ✓" + 👍 is social).
                    log_event(family["id"], "partner_ack_not_close")
                    own = open_items[0].get("source") in ("partner_said", "partner_private")
                    ack = "Super, danke! Sag mir kurz Bescheid, wenn's erledigt ist."
                    if not own and not reacted_to and not (last and last.get("content") == ack):
                        send_message(inbound["phone"], ack)
                        save_message(family["id"], "assistant", ack, party="partner")
                    return
                log_event(family["id"], "partner_emoji_ambiguous")
                if reacted_to:
                    return   # a reaction on a list, an ack, a Denk-dran … = social, no reply
                if len(open_items) == 1:
                    ask = (f"Meinst du, „{open_items[0]['title']}“ ist erledigt? Dann schreib "
                           f"mir kurz „erledigt“ ✓")
                else:
                    ask = ("Meinst du, etwas ist erledigt? Dann schreib mir kurz, was — "
                           "z. B. „Keller erledigt“.")
                if not (last and last.get("content") == ask):   # ask ONCE, never loop
                    send_message(inbound["phone"], ask)
                    save_message(family["id"], "assistant", ask, party="partner")
                return
        elif len(open_items) == 1:
            item = open_items[0]
        if item is not None:
            save_message(family["id"], "user", inbound["text"], party="partner")
            result = execute_tool("mark_task_done", {"title": item["title"]}, family,
                                  {"send_to": lambda p2, t2: send_message(p2, t2),
                                   "send_template": lambda p2, n2, a2: send_template(p2, n2, "de", a2),
                                   "party": "partner"})
            own = item.get("source") in ("partner_said", "partner_private")
            confirmation = ("Abgehakt ✓" if own else
                            f"Erledigt ✓ — {family['manager_name']} weiß Bescheid.")
            if result.startswith("error"):
                confirmation = "Hm, da ist gerade nichts Offenes zum Abhaken — alles schon erledigt."
            send_message(inbound["phone"], confirmation)
            save_message(family["id"], "assistant", confirmation, party="partner")
            return
        # WORD confirm with several (or zero) open items → the model asks which one.

    if role == "partner" and lowered in ("stop", "stopp"):
        save_message(family["id"], "user", inbound["text"], party="partner")
        from .tools import execute_tool
        execute_tool("opt_out", {}, family,
                     {"send_to": lambda p, t: send_message(p, t),
                      "send_template": lambda p, n, a: send_template(p, n, "de", a)})
        confirmation = "Alles klar, du hörst nichts mehr von mir. Danke dir!"
        send_message(inbound["phone"], confirmation)
        save_message(family["id"], "assistant", confirmation, party="partner")
        return

    # 1a-2b. "Update"/"Login" → mint a fresh magic link to the web app (in-window
    #        free-form is fine; she just messaged). Luca IS the login: there's no
    #        password or account — tap → session → her real update. Login-intent words
    #        get a clarifying framing; overview words get the update framing. Fuzzy
    #        phrasings ("wie logge ich mich ein?") fall through to the send_app_link tool.
    _UPDATE_WORDS = ("update", "mein update", "überblick", "wochenüberblick",
                     "mein überblick", "mein wochenüberblick")
    _LOGIN_WORDS = ("login", "log in", "log-in", "einloggen", "anmelden", "anmeldung",
                    "sign in", "signin", "app", "web app", "webapp", "zur app",
                    "meine app", "link", "mein link", "zugang", "einwählen")
    _CONNECT_WORDS = ("verbinden", "google verbinden", "gmail verbinden", "kalender verbinden",
                      "postfach verbinden", "mail verbinden", "e-mail verbinden", "gmail",
                      "verbindungen", "google")
    if role == "manager" and lowered in (_UPDATE_WORDS + _LOGIN_WORDS + _CONNECT_WORDS):
        save_message(family["id"], "user", inbound["text"], party="manager")
        deliver_app_link(inbound["phone"], family,
                         flavor="connect" if lowered in _CONNECT_WORDS else
                                "login" if lowered in _LOGIN_WORDS else "update")
        return

    # 1a-3. A brief is waiting (the out-of-window door-opener was sent and she has now
    #        replied → the 24h window is open). Deliver the full brief FIRST.
    if role == "manager" and family.get("brief_pending"):
        from .proactive import compose_brief
        execute("update families set brief_pending = false where id = %s", (family["id"],))
        brief = compose_brief(family)
        send_message(inbound["phone"], brief)
        save_message(family["id"], "assistant", brief, party="manager")
        log_event(family["id"], "brief_sent")
        # A bare "ja"/"ok" was just the yes to the door-opener — the brief IS the answer.
        if lowered in ("ja", "ja bitte", "ok", "okay", "gern", "gerne", "klar", "👍", "ja gern", "her damit"):
            save_message(family["id"], "user", inbound["text"], party="manager")
            return
        # Anything else is a real message of its own — fall through and handle it.

    # 1b. Media: photos → Claude vision; voice notes → transcribe into text.
    #     Raw bytes are used transiently and never persisted (GDPR extract-then-delete).
    from .voice import opus_duration_s, MAX_SYNC_SECONDS
    text = inbound["text"]
    attachments = []
    voice_in = False            # she SPOKE this message (transcribed voice note)
    voice_unsupported = False
    voice_too_long = False
    voice_tiny = False          # an accidental half-second tap — ignore silently
    doc_unsupported = False
    for m in inbound.get("media", []):
        ct = (m.get("content_type") or "").lower()
        data = download_media(m["url"], ct)
        if not data:
            if ct.startswith("audio/"):
                voice_unsupported = True   # couldn't fetch the voice note → ask for text
            continue
        if ct in _VISION_TYPES:
            data, ct = _fit_image_for_vision(data, ct)
            attachments.append({"type": "image", "source": {
                "type": "base64", "media_type": ct,
                "data": base64.b64encode(data).decode(),
            }})
        elif ct.startswith("audio/"):
            if opus_duration_s(data) > MAX_SYNC_SECONDS:
                voice_too_long = True     # sync STT caps at ~60s — be specific, not generic
                continue
            spoken = transcribe(data, ct)   # None if voice off or transcription failed
            if spoken:
                text = (text + " " + spoken).strip()
                voice_in = True
            elif len(data) < 6000 or opus_duration_s(data) < 1.5:
                voice_tiny = True           # nothing to understand — no "magst du tippen?"
            else:
                voice_unsupported = True
                log.info("voice note not transcribed for family=%s", family["id"])  # no audio content
        elif ct == "application/pdf":
            from .pdf_capture import pdf_to_vision_blocks
            pages = pdf_to_vision_blocks(data)
            if pages:
                attachments.extend(pages)  # same vision path as photos
            else:
                doc_unsupported = True     # encrypted/corrupt → honest fallback below
        else:
            doc_unsupported = True   # Word/Excel etc. — not readable
            log.info("inbound media type unsupported: %s", ct)  # type only, never content

    # Nothing usable extracted → say specifically WHY, and remember having said it
    # (saved to history so Luca doesn't repeat herself blindly next turn).
    def _fallback(reply: str):
        send_message(inbound["phone"], reply)
        save_message(family["id"], "assistant", reply, party=role)

    if not text and not attachments:
        if voice_tiny and not (voice_too_long or voice_unsupported or doc_unsupported):
            log.info("tiny voice note ignored for family=%s", family["id"])
            return
        if voice_too_long:
            _fallback("Deine Sprachnachricht war ziemlich lang — die versteh ich am "
                      "Stück noch nicht. Magst du sie in kürzeren Häppchen schicken "
                      "oder es kurz tippen? 🙏")
        elif voice_unsupported:
            _fallback("Ich konnte das gerade nicht verstehen — magst du es kurz tippen? 🙏")
        elif doc_unsupported:
            _fallback("Das Dokument konnte ich nicht öffnen — schick mir am besten "
                      "ein Foto davon, das klappt. 📸")
        else:
            _fallback("Da hab ich nichts erkannt — magst du's nochmal schicken? 🙂")
        return

    # 2 + 3. Run the right side of the conversation.
    #   notify  → an immediate "on it" message back to THIS sender.
    #   send_to → message the OTHER person (partner when delegating; manager on close).
    notify = lambda text: send_message(inbound["phone"], text)
    send_to = lambda phone, text: send_message(phone, text)
    send_tmpl = lambda phone, name, params: send_template(phone, name, "de", params)
    # MIRROR RULE (inside a voice session only): she spoke → Luca answers as a
    # voice note, composed for the ear. She typed → text. Never asked, just mirrored.
    from .voice import voice_out_available
    from .proactive import voice_session_active, extend_voice_session
    voice_reply = (voice_in and voice_out_available()
                   and voice_session_active(family, role))
    if role == "partner":
        reply = handle_partner_message(family, text, notify=notify, send_to=send_to,
                                       attachments=attachments or None,
                                       send_template=send_tmpl, voice_turn=voice_reply)
    else:
        reply = handle_message(family, text, notify=notify, send_to=send_to,
                               attachments=attachments or None,
                               send_template=send_tmpl, voice_turn=voice_reply)

    # 4. Reply to the sender — as a voice note on a voice turn (text is the safety
    #    net; a link or multi-bubble reply always goes as text so nothing gets lost).
    if voice_reply and "http" not in reply and "---" not in reply:
        from .voice import speak_or_text
        if speak_or_text(inbound["phone"], reply, send_message) == "voice":
            log_event(family["id"], "voice_reply_sent")
            extend_voice_session(family["id"], role)
        _flush_queued_notes(family, role, inbound["phone"])
        return
    send_message(inbound["phone"], reply)
    from . import blocks as _blocks
    from . import whatsapp as _wa
    _blocks.stamp_sent(family["id"], role, _wa.last_sent_ids)
    _flush_queued_notes(family, role, inbound["phone"])
    if role == "partner" and fetch_one(
            "select 1 from tasks where family_id=%s and source in ('partner_said','partner_private') "
            "and created_at > now() - interval '2 minutes' limit 1", (family["id"],)):
        # He just put something on his own list — offer to hear it (separate
        # message after the confirmation; ≤ once a day, in-window only).
        from .proactive import maybe_partner_voice_ask
        maybe_partner_voice_ask(family, send_message)
