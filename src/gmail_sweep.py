"""
gmail_sweep.py — read the family's inbox for logistics, propose (never auto-write).

ONE file per external boundary (Gmail REST via httpx, no Google SDK). Reuses the
OAuth plumbing in gcal.py (same connection, same refresh-token → access-token).

The loop (fired by the cron tick, per connection that granted gmail.readonly):
  1. list message ids newer than the last sweep (Gmail's own filters drop
     promotions/social/sent before we spend a token)
  2. for each mail NOT seen before, ONE cheap Haiku call: is this family logistics,
     and if so what task(s)? — classify + extract in a single pass
  3. relevant hits become SUGGESTED tasks (status='suggested', source='gmail') —
     the manager confirms them in chat; Luca never files silently
  4. record the message id in processed_gmail so each mail is classified exactly
     once, ever (cost-correct + idempotent)

PRIVACY (data minimisation, GDPR): the mail body is used transiently inside the
classify call and NEVER stored. processed_gmail keeps only the opaque message id.
The suggested task holds the model's short extracted reference, not the raw mail.
Logs carry counts and exception TYPES only — never subject, sender, or content.
"""

from __future__ import annotations

import base64
import json
import logging

import httpx

from .db import execute, fetch_all, fetch_one, log_usage
from .gcal import _access_token, GCAL_ENABLED
from .config import CLAUDE_MODEL_LIGHT

log = logging.getLogger("mara")

LIST_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages"
MSG_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/{id}"

GMAIL_SYNC_EVERY_MIN = 60      # email isn't time-critical; hourly is plenty
MAX_PER_SWEEP = 25             # bound the classify cost per family per tick
FIRST_SWEEP_MAX_MAILS = 80     # the connect sweep may page deeper: a normal inbox has
                               # far more than 25 mails in 14 days even after Gmail's
                               # filters, and the Elternbrief is rarely the newest one
OVERLAP_MIN = 10               # re-list a little before the last sweep — mails that
                               # landed during the previous sweep are not skipped
                               # (processed_gmail makes the overlap free)
LOOKBACK_DAYS_FIRST = 14       # first sweep after connect looks back this far —
                               # deep enough to catch invitations/Elternbriefe whose
                               # EVENT is still ahead (see first-sweep pruning below)
FIRST_SWEEP_MAX_SUGGESTIONS = 5  # the connect moment is a highlight reel, not a dump
FIRST_SWEEP_HORIZON_DAYS = 21    # first sweep keeps only items due within this window
# Gmail's own operators cut the obvious noise before we classify anything.
GMAIL_QUERY_FILTER = "-in:sent -in:chats -category:promotions -category:social"


def _gmail_dbg(detail: str):
    """DB-visible sweep diagnostics (events table; prod logs aren't reachable).
    HTTP statuses / counts ONLY — never subject, sender, or body (GDPR)."""
    try:
        from .db import log_event
        log_event(None, f"gmaildbg:{detail}"[:180])
    except Exception:
        pass


def _iter_recent_ids(token: str, after_epoch: int, hard_max: int = 500):
    """Yield message ids newer than after_epoch, NEWEST FIRST, page by page (Gmail's
    order). Bounded by hard_max as a runaway guard; a listing error ends the stream."""
    q = f"after:{after_epoch} {GMAIL_QUERY_FILTER}"
    page, yielded = None, 0
    while yielded < hard_max:
        params = {"q": q, "maxResults": 100}
        if page:
            params["pageToken"] = page
        r = httpx.get(LIST_URL, params=params,
                      headers={"Authorization": f"Bearer {token}"}, timeout=30)
        if r.status_code != 200:
            log.error("gmail list failed: %s", r.status_code)  # status only
            _gmail_dbg(f"list:HTTP{r.status_code}:{r.text[:80]}")
            return
        data = r.json()
        for m in data.get("messages", []):
            yield m["id"]
            yielded += 1
            if yielded >= hard_max:
                return
        page = data.get("nextPageToken")
        if not page:
            return


def _decode_part(data: str) -> str:
    try:
        return base64.urlsafe_b64decode(data.encode()).decode("utf-8", "replace")
    except Exception:
        return ""


def _extract_body_text(payload: dict) -> str:
    """Walk the MIME tree, prefer text/plain, fall back to a crude HTML strip.
    Bounded to keep the classify prompt small (a logistics mail states its point early)."""
    plain, html = [], []

    def walk(part):
        mime = part.get("mimeType", "")
        body = part.get("body", {})
        if mime == "text/plain" and body.get("data"):
            plain.append(_decode_part(body["data"]))
        elif mime == "text/html" and body.get("data"):
            html.append(_decode_part(body["data"]))
        for sub in part.get("parts", []) or []:
            walk(sub)

    walk(payload)
    text = "\n".join(plain) if plain else _strip_html("\n".join(html))
    return text[:6000]  # more than enough for a logistics extraction


def _strip_html(s: str) -> str:
    import re
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s)
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def _fetch_message(token: str, msg_id: str) -> dict | None:
    r = httpx.get(MSG_URL.format(id=msg_id), params={"format": "full"},
                  headers={"Authorization": f"Bearer {token}"}, timeout=30)
    if r.status_code != 200:
        log.error("gmail fetch failed: %s", r.status_code)
        return None
    data = r.json()
    headers = {h["name"].lower(): h["value"]
               for h in data.get("payload", {}).get("headers", [])}
    try:
        received = int(data.get("internalDate") or 0) // 1000
    except (TypeError, ValueError):
        received = 0
    return {
        "subject": headers.get("subject", ""),
        "sender": headers.get("from", ""),
        "body": _extract_body_text(data.get("payload", {})),
        "received": received,   # epoch seconds — provenance + backlog resume
    }


_CLASSIFY_SYSTEM = (
    "Du bist ein strenger Filter für Familien-Logistik in E-Mails. Du bekommst eine "
    "einzelne Mail (Absender, Betreff, Text) und antwortest NUR mit JSON.\n\n"
    "RELEVANT ist eine Mail nur, wenn sie eine konkrete Handlung oder einen Termin für "
    "den Familienalltag enthält: Kita/Schule (Elternbrief, Ausflug, Einverständnis, "
    "Material mitbringen), Arzttermine/U-Untersuchungen, Vereine/Hobbys, Einladungen "
    "(Geburtstag), Fristen, Abgaben. NICHT relevant: Newsletter, Werbung, Rechnungen, "
    "Bestellbestätigungen, Social-Media, berufliche Mails, allgemeine Infos ohne To-do.\n\n"
    "Antworte mit genau diesem JSON-Schema, nichts sonst:\n"
    '{\"relevant\": false}\n'
    "ODER\n"
    '{\"relevant\": true, \"category\": \"schule|termin|gesundheit|einkauf|fahrt|haushalt|behoerde|sonstiges\", '
    '\"items\": [{\"title\": \"kurze Aufgabe, max 8 Wörter\", \"context\": \"1 Satz Detail\", '
    '\"due\": \"YYYY-MM-DD oder null\"}]}\n\n'
    "Regeln: höchstens 2 items. title ist eine HANDLUNG (z.B. 'Einverständnis Schulausflug "
    "abgeben'), kein Betreff. due nur bei klarer Frist/Datum, sonst null. Keine "
    "medizinischen Details in title/context — nur 'Arzttermin' + Datum. Im Zweifel "
    "relevant:false. due IMMER als vollständiges Datum heute-oder-später; ein Datum "
    "ohne Jahr ('bis 30.07.') bezieht sich auf das nächste solche Datum ab heute."
)


def classify_mail(mail: dict, family_id: str) -> dict:
    """One Haiku call: relevance + extraction. Returns the parsed dict, or
    {'relevant': False} on any parse/model failure (fail closed — never invent a task)."""
    from .agent import client
    from datetime import datetime
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo("Europe/Berlin")).strftime("%Y-%m-%d (%A)")
    # Give the model today's date, or a yearless 'bis 30.07.' resolves to the wrong
    # year (it guessed 2024 in testing). All `due` dates must be today or later.
    user = (f"Heutiges Datum: {today}\n\n"
            f"Absender: {mail['sender']}\nBetreff: {mail['subject']}\n\n"
            f"Text:\n{mail['body']}")
    try:
        resp = client.messages.create(
            model=CLAUDE_MODEL_LIGHT, max_tokens=400,
            system=_CLASSIFY_SYSTEM,
            messages=[{"role": "user", "content": user}],
        )
        log_usage(family_id, "gmail_classify", CLAUDE_MODEL_LIGHT, resp.usage)
        raw = "".join(b.text for b in resp.content if b.type == "text").strip()
        raw = raw.strip("`")
        if raw.startswith("json"):
            raw = raw[4:].strip()
        data = json.loads(raw)
        return data if isinstance(data, dict) else {"relevant": False}
    except Exception as e:
        log.info("gmail classify failed: %s", type(e).__name__)
        return {"relevant": False}


_CATS = {"einkauf", "termin", "schule", "fahrt", "haushalt", "behoerde", "gesundheit", "sonstiges"}


def _provenance(mail: dict) -> str:
    """Thin, GDPR-safe source clause: sender display name (never the address, never
    subject/body) + weekday. Prepended to the task context so every suggestion can
    say WHERE it came from ("aus der Mail von Kita Sonnenschein, Dienstag")."""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    sender = (mail.get("sender") or "").split("<")[0].strip().strip('"') or "einer Mail"
    when = (datetime.fromtimestamp(mail["received"], timezone.utc) if mail.get("received")
            else datetime.now(timezone.utc)).astimezone(ZoneInfo("Europe/Berlin"))
    # the MAIL's date, not today's (a 10-day-old Elternbrief said "Dienstag" = today)
    return f"Quelle: Mail von {sender[:60]} ({when.strftime('%d.%m.')})"


def _category_suppressed(family_id: str, category: str) -> bool:
    """Circuit breaker (learned from her nein): >=5 negative outcomes (declined or
    expired) and ZERO accepts in a category -> stop proposing that category
    proactively. Never permanent — an accept (e.g. via chat mention) resets the
    ratio. Category-level aggregates only (GDPR line: no content mining)."""
    row = fetch_one(
        """select
             count(*) filter (where status='cancelled') as negatives,
             count(*) filter (where status not in ('cancelled','suggested')) as accepts
           from tasks where family_id=%s and source='gmail' and category=%s""",
        (family_id, category))
    return bool(row) and (row["negatives"] or 0) >= 5 and (row["accepts"] or 0) == 0


_PAST = object()   # sentinel: the extracted due is already over → drop the item


def _sane_due(due):
    """Keep a due date only if it parses and sits within [today-2d, today+400d].
    A future date beyond that (model mis-yeared) is dropped, not stored — a task
    with no date beats a task with a wrong one. A date more than 2 days in the
    PAST returns _PAST so the caller drops the whole item: a 10-day-old "Einverständnis
    bis Freitag" must not resurface as an undated to-do."""
    if not due or due == "null":
        return None
    from datetime import datetime, timezone, timedelta
    try:
        d = datetime.fromisoformat(str(due).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None
    now = datetime.now(timezone.utc)
    if d < now - timedelta(days=2):
        return _PAST
    if d > now + timedelta(days=400):
        return None
    return due


def sweep_family(conn) -> int:
    """Scan one connected inbox → suggested tasks. Returns the number of NEW
    suggestions created (0 on a clean sweep, -1 on a broken/revoked token)."""
    from datetime import datetime, timedelta, timezone
    token = _access_token(conn["refresh_token"])
    if not token:
        return -1
    started_at = datetime.now(timezone.utc)
    first_sweep = conn.get("last_gmail_sync_at") is None
    resume_from = conn.get("last_gmail_sync_at") or (started_at - timedelta(days=LOOKBACK_DAYS_FIRST))
    since = resume_from - timedelta(minutes=OVERLAP_MIN)
    after_epoch = int(since.timestamp())

    cap = FIRST_SWEEP_MAX_MAILS if first_sweep else MAX_PER_SWEEP
    fam_id = conn["family_id"]

    # Walk the listing newest-first and classify UNSEEN mails only, up to `cap`.
    # The cap counts unseen mails (already-classified ones cost nothing and must not
    # eat the budget), and capped=True means unseen mails remain beyond it — then
    # the resume point is NOT advanced and the next tick continues right here.
    candidates = []
    processed = 0
    capped = False
    for mid in _iter_recent_ids(token, after_epoch):
        if fetch_one("select 1 from processed_gmail where family_id=%s and gmail_msg_id=%s",
                     (fam_id, mid)):
            continue
        if processed >= cap:
            capped = True
            break
        mail = _fetch_message(token, mid)
        if mail is None:
            continue  # transient fetch error → try again next tick (not recorded)
        processed += 1
        verdict = classify_mail(mail, fam_id)
        relevant = bool(verdict.get("relevant"))
        # record the classification decision so we never re-spend on this mail
        execute("insert into processed_gmail (family_id, gmail_msg_id, relevant) "
                "values (%s,%s,%s) on conflict do nothing", (fam_id, mid, relevant))
        if not relevant:
            continue
        category = (verdict.get("category") or "sonstiges").lower()
        if category not in _CATS:
            category = "sonstiges"
        if _category_suppressed(fam_id, category):
            _gmail_dbg(f"suppressed:category={category}")   # her nein IS the setting
            continue
        prov = _provenance(mail)
        for item in (verdict.get("items") or [])[:2]:
            title = (item.get("title") or "").strip()[:200]
            if not title:
                continue
            due = _sane_due(item.get("due"))
            if due is _PAST:
                _gmail_dbg("item:dropped_past_due")
                continue
            ctx = (item.get("context") or "").strip()[:400]
            ctx = (ctx + (" — " if ctx else "") + prov)[:500]
            candidates.append({"mid": mid, "category": category, "title": title,
                               "context": ctx or None, "due": due})
    if capped:
        log.info("gmail sweep capped for a connection — remainder next tick")

    # FIRST sweep = the connect-moment highlight reel: 14 days of mail, but only
    # what's still AHEAD (due within the horizon, or undated-but-actionable), dated
    # items first, hard-capped — a positive surprise, never an inbox dump.
    if first_sweep and candidates:
        from datetime import datetime as _dt
        def _upcoming(c):
            if not c["due"]:
                return True  # undated Elternbrief-action stays (they are few)
            d = _dt.fromisoformat(str(c["due"]).replace("Z", "+00:00"))
            if d.tzinfo is None:
                d = d.replace(tzinfo=timezone.utc)
            return d <= datetime.now(timezone.utc) + timedelta(days=FIRST_SWEEP_HORIZON_DAYS)
        kept = [c for c in candidates if _upcoming(c)]
        kept.sort(key=lambda c: (c["due"] is None, str(c["due"] or "")))
        dropped = len(candidates) - min(len(kept), FIRST_SWEEP_MAX_SUGGESTIONS)
        if dropped > 0:
            _gmail_dbg(f"firstsweep:kept={min(len(kept), FIRST_SWEEP_MAX_SUGGESTIONS)}:dropped={dropped}")
        candidates = kept[:FIRST_SWEEP_MAX_SUGGESTIONS]

    new_suggestions = 0
    for c in candidates:
        execute(
            """insert into tasks
                 (family_id, title, context, status, source, category, due, gmail_msg_id)
               values (%s,%s,%s,'suggested','gmail',%s,%s,%s)""",
            (fam_id, c["title"], c["context"], c["category"], c["due"], c["mid"]),
        )
        new_suggestions += 1

    # Stamp the sweep. Complete → the moment this listing started (not "now": mails
    # that arrived meanwhile are newer than the listing and must be seen next time).
    # Capped → keep the old resume point and flag the backlog; the next tick walks
    # the same window, skips what is classified, and continues with the rest.
    stamp = resume_from if capped else started_at
    execute("update google_connections set last_gmail_sync_at=%s, gmail_backlog=%s where id=%s",
            (stamp, bool(capped), conn["id"]))
    return new_suggestions


def run_gmail_sweeps() -> int:
    """Cron entry: sweep every Gmail-granted connection whose sweep is stale.
    Cheap no-op when nobody granted Gmail (or the feature is off)."""
    if not GCAL_ENABLED:
        return 0
    due = fetch_all(
        f"select * from google_connections "
        f"where scopes like '%%gmail.readonly%%' "
        f"and (last_gmail_sync_at is null or gmail_backlog "
        f"     or last_gmail_sync_at < now() - interval '{GMAIL_SYNC_EVERY_MIN} minutes')"
    )
    total = 0
    for conn in due:
        try:
            n = sweep_family(conn)
            total += max(n, 0)
        except Exception as e:
            log.error("gmail sweep crashed: %s", type(e).__name__)
    return total


def pending_suggestions(family_id: str):
    """Email-derived tasks awaiting the manager's yes/no (for context + delivery)."""
    return fetch_all(
        "select * from tasks where family_id=%s and source='gmail' and status='suggested' "
        "order by created_at", (family_id,))
