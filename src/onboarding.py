"""
onboarding.py — the public endpoint the onboarding website POSTs to.

Turns a completed onboarding form into a real family + kids, records consent, seeds
the daily 17:00 update routine, and returns the WhatsApp deep link for the success
screen. This is the ONE place the (separately hosted) onboarding site talks to the
backend — keep it self-contained and CORS-friendly.

Spam guard (added before sharing the public domain). Three cheap, dependency-free
layers, none of which persist an IP (GDPR: logs/DB carry pseudonymous IDs only):
  1. per-IP rate limit — in-memory sliding window; blocks flooding.
  2. payload sanity caps — bounded kids count + string lengths; no DB bloat.
  3. honeypot + fill-time trap — a hidden field humans never fill + a "too fast to be
     human" check; silently drops dumb form-scraper bots.
Still TODO before truly public/strangers: a real captcha (hCaptcha/Turnstile) and
moving the rate limiter to shared state if we ever run >1 backend instance (today the
in-memory window is per-process, fine for a single Railway instance).
"""

import time
from collections import defaultdict
from threading import Lock
from typing import List, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .db import execute, fetch_one, log_event
from .geo import bundesland_from_plz
from .config import TWILIO_WHATSAPP_FROM
from .messages_copy import build_deeplink

router = APIRouter()

# --- spam guard knobs -------------------------------------------------------
RATE_WINDOW_S = 600     # 10 min
RATE_MAX = 5            # max submits per IP per window (generous for a human editing)
DAY_WINDOW_S = 86400
DAY_MAX = 20            # hard daily ceiling per IP
MIN_FILL_MS = 1500      # a real person can't complete the form faster than this
MAX_KIDS = 8            # plan allows 4; headroom, then we ignore extras
MAX_STR = 120           # generic string cap
MAX_CONTEXT = 600       # the "wie ist sie/er so?" free-text

# ip -> [monotonic timestamps]. Transient, never logged or persisted.
_hits: "defaultdict[str, list]" = defaultdict(list)
_hits_lock = Lock()


def _client_ip(request: Request) -> str:
    """Real client IP behind Railway's proxy (X-Forwarded-For), else the socket peer."""
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _rate_limited(ip: str) -> bool:
    """Sliding-window limiter. True = block. Prunes as it goes so memory stays bounded."""
    now = time.monotonic()
    with _hits_lock:
        kept = [t for t in _hits[ip] if now - t < DAY_WINDOW_S]
        recent = [t for t in kept if now - t < RATE_WINDOW_S]
        if len(recent) >= RATE_MAX or len(kept) >= DAY_MAX:
            _hits[ip] = kept
            return True
        kept.append(now)
        _hits[ip] = kept
        if len(_hits) > 10000:  # opportunistic global cleanup
            for k in list(_hits):
                fresh = [t for t in _hits[k] if now - t < DAY_WINDOW_S]
                if fresh:
                    _hits[k] = fresh
                else:
                    del _hits[k]
        return False


def _cap(value: Optional[str], n: int = MAX_STR) -> Optional[str]:
    """Trim + length-cap a free-text field; None stays None."""
    if value is None:
        return None
    v = value.strip()
    return v[:n] if v else None


class Kid(BaseModel):
    name: str
    birthdate: Optional[str] = None   # ISO 'YYYY-MM-DD' if known
    context: Optional[str] = None     # free-text "wie ist sie/er so?"


class Partner(BaseModel):
    name: Optional[str] = None
    phone: Optional[str] = None
    role: Optional[str] = None     # onboarding "Wer ist das?" chip (Partner/in, Oma/Opa, …)


class OnboardPayload(BaseModel):
    manager_name: str
    manager_phone: str
    consent: bool = False
    help: List[str] = []          # selected "Wobei soll ich helfen?" chips
    kids: List[Kid] = []
    partner: Optional[Partner] = None
    plz: Optional[str] = None
    city: Optional[str] = None
    bundesland: Optional[str] = None
    email: Optional[str] = None
    # spam-trap fields (set by the form, ignored for real data):
    mara_hp: Optional[str] = None   # honeypot — hidden input; humans leave it empty
    form_ms: Optional[int] = None   # ms from form-open to submit; bots fire instantly


def normalize_phone(raw: str) -> str:
    """Light E.164 cleanup; assume Germany for a bare leading 0 (our first market)."""
    p = "".join(ch for ch in (raw or "") if ch.isdigit() or ch == "+")
    if p.startswith("00"):
        p = "+" + p[2:]
    elif p.startswith("0"):
        p = "+49" + p[1:]
    return p


def _mara_wa_number() -> str:
    """Digits of Luca's LIVE public WhatsApp number for the signup deep link.
    BUG history (2026-07-13): this used TWILIO_WHATSAPP_FROM — real signups landed
    in the dead Twilio sandbox chat. The live sender is config, never the sandbox."""
    from .config import MARA_WA_NUMBER
    return "".join(c for c in MARA_WA_NUMBER if c.isdigit())


@router.post("/onboard")
def onboard(payload: OnboardPayload, request: Request):
    # 1. Honeypot + fill-time trap: a hidden field humans never fill, and a form that
    #    was "completed" implausibly fast. Silently fake-success so bots don't probe —
    #    we return a valid (public) deep link but write NOTHING.
    looks_like_bot = bool((payload.mara_hp or "").strip()) or (
        payload.form_ms is not None and payload.form_ms < MIN_FILL_MS
    )
    if looks_like_bot:
        return {"ok": True, "whatsapp_link": build_deeplink(_mara_wa_number())}

    # 2. Per-IP rate limit (never persisted).
    if _rate_limited(_client_ip(request)):
        return JSONResponse(status_code=429, content={"ok": False, "error": "rate_limited"})

    if not payload.consent:
        return JSONResponse(status_code=400, content={"ok": False, "error": "consent_required"})
    if not payload.manager_name.strip() or not payload.manager_phone.strip():
        return JSONResponse(status_code=400, content={"ok": False, "error": "name_and_phone_required"})

    phone = normalize_phone(payload.manager_phone)
    if not phone.startswith("+") or len(phone) < 8:
        return JSONResponse(status_code=400, content={"ok": False, "error": "invalid_phone"})

    # Guard: this number is already a delegation partner in someone else's family.
    # A WhatsApp number can only be ONE identity — inbound always resolves to manager
    # first, so also making it a manager would silently break the partner routing
    # (their "erledigt" would misroute and the delegation loop couldn't close). Catch
    # the accidental signup with a clear message instead of corrupting the loop.
    already_partner = fetch_one(
        "select 1 from families where partner_phone=%s limit 1", (phone,))
    if already_partner:
        return JSONResponse(status_code=409, content={"ok": False, "error": "already_partner",
            "message": ("Diese Nummer bekommt schon Luca-Nachrichten als Teammitglied "
                        "einer anderen Familie. Mit derselben Nummer kannst du kein "
                        "eigenes Konto anlegen — melde dich mit einer anderen Nummer an, "
                        "oder bitte die Person, dich aus ihrem Team zu nehmen.")})

    # (Audit F1, 2026-09-14) An UNAUTHENTICATED form must never modify an existing
    # family: the old upsert let anyone who knew a manager's number rewrite her row
    # (partner_phone → attacker), wipe her kids and take over the partner thread.
    # Changes to a live family happen in her own WhatsApp chat, authenticated by
    # her number. The form only ever CREATES.
    existing = fetch_one("select id from families where manager_phone=%s", (phone,))
    if existing:
        log_event(existing["id"], "onboard_resubmit_blocked")
        return JSONResponse(status_code=409, content={"ok": False, "error": "already_registered",
            "message": ("Diese Nummer ist schon bei Luca angemeldet. Änderungen — Kinder, "
                        "Team, PLZ — machst du direkt im WhatsApp-Chat mit Luca: schreib "
                        "einfach, was sich geändert hat."),
            "whatsapp_link": build_deeplink(_mara_wa_number())})

    partner = payload.partner or Partner()
    partner_phone = normalize_phone(partner.phone) if partner.phone else None
    # Review finding: the anonymous form could attach ANY number as partner of a
    # brand-new family — including another family's manager or partner — and thereby
    # capture that person's partner thread (identify_sender resolves partner_phone
    # first-match). Same guards as /api/partner and save_partner, plus the
    # partner-of-another-family case (only the anonymous path needs that one). On a
    # collision the family is still created, just WITHOUT the number — she adds the
    # partner in chat, where her own number authenticates the change.
    partner_dropped = None
    if partner_phone:
        if not partner_phone.startswith("+") or len(partner_phone) < 8:
            partner_dropped = "invalid_number"
        elif partner_phone == phone:
            partner_dropped = "own_number"
        elif fetch_one("select 1 from families where manager_phone=%s or partner_phone=%s limit 1",
                       (partner_phone, partner_phone)):
            partner_dropped = "number_taken"
    if partner_dropped:
        partner_phone = None

    # Selected help chips → soft context for the agent. Bounded + de-duped.
    focus = [_cap(h, 40) for h in (payload.help or []) if (h or "").strip()][:12]

    # INSERT only — `do nothing` covers the race of two simultaneous submits (the
    # loser gets the same 409 as above instead of a 500).
    fam = execute(
        """insert into families
             (manager_name, manager_phone, partner_name, partner_phone, partner_role, plz, city,
              bundesland, email, focus_areas, consent_at, email_frequency)
           values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, now(), 'none')
           on conflict (manager_phone) do nothing
           returning id""",
        (_cap(payload.manager_name, 80), phone, _cap(partner.name, 80), partner_phone,
         _cap(partner.role, 40), _cap(payload.plz, 10), _cap(payload.city, 80),
         _cap(payload.bundesland, 40) or bundesland_from_plz(payload.plz),
         _cap(payload.email, MAX_STR), (focus or None)),
    )
    if not fam:
        return JSONResponse(status_code=409, content={"ok": False, "error": "already_registered",
            "message": "Diese Nummer ist schon bei Luca angemeldet — schreib Luca einfach direkt.",
            "whatsapp_link": build_deeplink(_mara_wa_number())})
    family_id = fam["id"]

    # Brand-new family → its kids. Cap the count so a malicious payload can't insert
    # thousands of rows. (No delete: the form never touches an existing family.)
    for k in payload.kids[:MAX_KIDS]:
        if not (k.name or "").strip():
            continue
        execute(
            "insert into kids (family_id, name, birthdate, context_freetext) values (%s,%s,%s,%s)",
            (family_id, _cap(k.name, 80), (k.birthdate or None)[:10] if k.birthdate else None,
             _cap(k.context, MAX_CONTEXT)),
        )

    # Standard rhythm for every family: the daily 17:00 Tagesabschluss routine
    # (delegation status + next 3 days as bullets). Idempotent on re-onboard;
    # adjustable/removable later via chat like any routine.
    has_daily = fetch_one(
        "select 1 from tasks where family_id=%s and recur is not null "
        "and title='Tagesabschluss-Update' and status <> 'done' limit 1", (family_id,))
    if not has_daily:
        execute(
            """insert into tasks (family_id, title, context, assignee, status, source, recur, remind_at)
               values (%s, 'Tagesabschluss-Update', %s, 'manager', 'open', 'agent_suggested',
                       'daily@17:00',
                       (((now() at time zone 'Europe/Berlin')::date + 1) + time '17:00') at time zone 'Europe/Berlin')""",
            (family_id,
             'Feste Routine, täglich 17:00: Tagesabschluss als KURZE BULLET-LISTE '
             '(WhatsApp: "– " je Zeile). Zwei Blöcke: "Delegiert:" (je Aufgabe eine Zeile: '
             'wer, Status, ggf. erledigt ✓) und "Nächste 3 Tage:" (je Punkt eine Zeile, '
             'fällige/knappe Sachen zuerst). Max. 1 kurzer Satz drumherum, kein Fließtext, '
             'kein Roman.'))

    log_event(family_id, "onboarded")
    if partner_dropped:
        log_event(family_id, f"onboard_partner_dropped:{partner_dropped}")
    return {"ok": True, "whatsapp_link": build_deeplink(_mara_wa_number()),
            **({"partner_dropped": partner_dropped} if partner_dropped else {})}
