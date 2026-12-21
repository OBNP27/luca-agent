"""
gcal.py — Google Calendar, read-only. ONE file per external boundary.

OAuth 2.0 (authorization code + offline refresh token) against Google, raw REST via
httpx — no Google SDK. Scope is calendar.readonly ONLY (Google 'sensitive' tier:
verification needed for >100 users, no CASA audit — that starts with Gmail scopes).

Data flow: connect once in the web app → we store the refresh token → the cron tick
syncs the primary calendar's next 14 days into calendar_events (thin rows: title,
time, location — no attendees, no description, data minimisation) → week view,
Sunday brief and Luca's context read from that table. Disconnect deletes the
connection AND the cached events.

Gmail later (path C) reuses exactly this plumbing: add scope, new sync function.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import httpx

from .db import execute, fetch_all, fetch_one

log = logging.getLogger("mara")

GOOGLE_OAUTH_CLIENT_ID = os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "")
GOOGLE_OAUTH_CLIENT_SECRET = os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "")
APP_BASE_URL = os.environ.get("APP_BASE_URL", "http://localhost:8000")

# calendar.events = read AND write her events (2026-09-19: appointments she dictates
# land in her Google Calendar too — Lea/Sarah MVP). Still Google's "sensitive" tier,
# not "restricted"; older read-only grants keep working for reading.
CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar.events"
GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
# Both requested at connect time; Gmail is a "restricted" scope (verification +
# CASA before public launch — fine in testing mode for the trusted circle). If the
# user declines Gmail on the Google consent screen, we simply store what was
# granted and the sweep skips them.
GMAIL_SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"
# Sending is OFFERED, not required: Google's consent screen lets her untick it.
# Luca only drafts replies when she granted it (has_gmail_send).
SCOPE = f"{CALENDAR_SCOPE} {GMAIL_SCOPE} {GMAIL_SEND_SCOPE}"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
EVENTS_URL = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"

GCAL_ENABLED = bool(GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET)

SYNC_WINDOW_DAYS = 14
SYNC_EVERY_MIN = 30  # cron ticks every 15 min; sync each connection at most every 30


def redirect_uri() -> str:
    return f"{APP_BASE_URL}/oauth/google/callback"


def auth_url(state: str) -> str:
    """Where the 'Kalender verbinden' button sends her. state = signed family ref."""
    return AUTH_URL + "?" + urlencode({
        "client_id": GOOGLE_OAUTH_CLIENT_ID,
        "redirect_uri": redirect_uri(),
        "response_type": "code",
        "scope": f"openid email {SCOPE}",
        "access_type": "offline",       # refresh token — we sync in the background
        "prompt": "consent",            # guarantee a refresh token on re-connect
        "state": state,
    })


def exchange_code(code: str) -> dict:
    """Auth code → tokens. Returns {refresh_token, access_token, email}."""
    r = httpx.post(TOKEN_URL, data={
        "code": code,
        "client_id": GOOGLE_OAUTH_CLIENT_ID,
        "client_secret": GOOGLE_OAUTH_CLIENT_SECRET,
        "redirect_uri": redirect_uri(),
        "grant_type": "authorization_code",
    }, timeout=20)
    r.raise_for_status()
    tokens = r.json()
    email = None
    try:
        ui = httpx.get(USERINFO_URL, headers={
            "Authorization": f"Bearer {tokens['access_token']}"}, timeout=20)
        if ui.status_code == 200:
            email = ui.json().get("email")
    except httpx.HTTPError:
        pass
    return {"refresh_token": tokens.get("refresh_token"),
            "access_token": tokens["access_token"], "email": email,
            # what Google ACTUALLY granted (user may have unticked Gmail) — space-joined
            "scope": tokens.get("scope", "")}


def save_connection(family_id: str, refresh_token: str, email: str | None,
                    scope: str = CALENDAR_SCOPE):
    """One row per (family, Google address): a second account is ADDED, the same
    account reconnecting refreshes its token/scopes. Returns the connection row."""
    # NULL emails would never collide on the unique key → a new row per reconnect.
    email = email or "Google-Konto"
    return execute(
        """insert into google_connections (family_id, google_email, refresh_token, scopes)
           values (%s,%s,%s,%s)
           on conflict (family_id, google_email) do update set
             refresh_token = excluded.refresh_token,
             scopes = excluded.scopes,
             last_sync_at = null
           returning *""",
        (family_id, email, refresh_token, scope or CALENDAR_SCOPE),
    )


def has_calendar_write(conn) -> bool:
    """True if this connection may CREATE/MOVE events (calendar.events granted)."""
    return bool(conn) and "calendar.events" in (conn.get("scopes") or "")


def _ev_time(dt, all_day: bool) -> dict:
    from zoneinfo import ZoneInfo
    local = dt.astimezone(ZoneInfo("Europe/Berlin"))
    if all_day:
        return {"date": local.date().isoformat()}
    return {"dateTime": local.isoformat(), "timeZone": "Europe/Berlin"}


def create_event(conn, title: str, start_dt, end_dt=None, location: str | None = None,
                 all_day: bool = False) -> str | None:
    """Insert one event into her PRIMARY calendar; returns the Google event id or None.
    Thin body only (title, time, location) — nothing else of ours leaves the DB."""
    token = _access_token(conn["refresh_token"])
    if not token:
        return None
    if end_dt is None:
        end_dt = start_dt + (timedelta(days=1) if all_day else timedelta(hours=1))
    body = {"summary": title[:200], "start": _ev_time(start_dt, all_day), "end": _ev_time(end_dt, all_day)}
    if location:
        body["location"] = location[:200]
    r = httpx.post(EVENTS_URL, json=body, headers={"Authorization": f"Bearer {token}"}, timeout=30)
    if r.status_code not in (200, 201):
        log.error("gcal create failed: %s", r.status_code)
        return None
    ev = r.json()
    execute(
        """insert into calendar_events (family_id, google_event_id, title, starts_at, ends_at, location, all_day, connection_id)
           values (%s,%s,%s,%s,%s,%s,%s,%s) on conflict (family_id, google_event_id) do nothing""",
        (conn["family_id"], ev["id"], title[:200], start_dt, end_dt, location, all_day, conn["id"]))
    return ev.get("id")


def move_event(conn, event_id: str, start_dt, end_dt=None, all_day: bool = False) -> bool:
    token = _access_token(conn["refresh_token"])
    if not token:
        return False
    if end_dt is None:
        end_dt = start_dt + (timedelta(days=1) if all_day else timedelta(hours=1))
    r = httpx.patch(f"{EVENTS_URL}/{event_id}",
                    json={"start": _ev_time(start_dt, all_day), "end": _ev_time(end_dt, all_day)},
                    headers={"Authorization": f"Bearer {token}"}, timeout=30)
    if r.status_code != 200:
        log.error("gcal move failed: %s", r.status_code)
        return False
    execute("update calendar_events set starts_at=%s, ends_at=%s, all_day=%s, updated_at=now() "
            "where family_id=%s and google_event_id=%s",
            (start_dt, end_dt, all_day, conn["family_id"], event_id))
    return True


def delete_event(conn, event_id: str) -> bool:
    token = _access_token(conn["refresh_token"])
    if not token:
        return False
    r = httpx.delete(f"{EVENTS_URL}/{event_id}", headers={"Authorization": f"Bearer {token}"}, timeout=30)
    if r.status_code not in (200, 204, 404, 410):
        log.error("gcal delete failed: %s", r.status_code)
        return False
    execute("delete from calendar_events where family_id=%s and google_event_id=%s",
            (conn["family_id"], event_id))
    return True


def has_gmail_send(conn) -> bool:
    return bool(conn) and "gmail.send" in (conn.get("scopes") or "")


def send_gmail(conn, to: str, subject: str, body: str) -> bool:
    """Send one plain-text mail from her Gmail. Only called after her explicit yes
    on a shown preview (tools._send_email guards that in code)."""
    import base64
    from email.message import EmailMessage
    token = _access_token(conn["refresh_token"])
    if not token:
        return False
    msg = EmailMessage()
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    r = httpx.post("https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
                   json={"raw": raw}, headers={"Authorization": f"Bearer {token}"}, timeout=30)
    if r.status_code not in (200, 201):
        log.error("gmail send failed: %s", r.status_code)
        return False
    return True


def has_gmail(conn) -> bool:
    """True if this connection actually granted Gmail read access."""
    return bool(conn) and "gmail.readonly" in (conn.get("scopes") or "")


def disconnect(family_id: str, connection_id: str | None = None):
    """Drop ONE connection (or all when connection_id is None) and its cached events.
    When the last account goes, the Gmail trace and pending mail suggestions go too —
    her data leaves with her, never silently kept."""
    if connection_id:
        execute("delete from calendar_events where family_id=%s and connection_id=%s",
                (family_id, connection_id))
        execute("delete from google_connections where family_id=%s and id=%s",
                (family_id, connection_id))
    else:
        execute("delete from google_connections where family_id=%s", (family_id,))
    if not get_connections(family_id):
        execute("delete from calendar_events where family_id=%s", (family_id,))
        execute("delete from processed_gmail where family_id=%s", (family_id,))
        execute("update tasks set status='cancelled', updated_at=now() "
                "where family_id=%s and source='gmail' and status='suggested'", (family_id,))


def get_connections(family_id: str):
    return fetch_all("select * from google_connections where family_id=%s order by created_at",
                     (family_id,))


def get_connection(family_id: str, event_id: str | None = None):
    """The account to WRITE to: the one owning `event_id` if given, else the oldest
    connection with write access, else the oldest connection."""
    if event_id:
        c = fetch_one("select g.* from calendar_events e join google_connections g on g.id=e.connection_id "
                      "where e.family_id=%s and e.google_event_id=%s", (family_id, event_id))
        if c:
            return c
    conns = get_connections(family_id)
    for c in conns:
        if has_calendar_write(c):
            return c
    return conns[0] if conns else None


def _access_token(refresh_token: str) -> str | None:
    r = httpx.post(TOKEN_URL, data={
        "refresh_token": refresh_token,
        "client_id": GOOGLE_OAUTH_CLIENT_ID,
        "client_secret": GOOGLE_OAUTH_CLIENT_SECRET,
        "grant_type": "refresh_token",
    }, timeout=20)
    if r.status_code != 200:
        log.error("gcal refresh failed: %s", r.status_code)  # status only, never tokens
        return None
    return r.json().get("access_token")


def sync_family(conn) -> int:
    """Pull the next SYNC_WINDOW_DAYS of the primary calendar into calendar_events.
    Full-window replace (delete + upsert): simple, idempotent, handles deletions."""
    token = _access_token(conn["refresh_token"])
    if not token:
        _mark_broken(conn)   # revoked / broken — row stays, UI shows the amber dot
        return -1
    now = datetime.now(timezone.utc)
    items, page = [], None
    while True:
        params = {
            "timeMin": now.isoformat(),
            "timeMax": (now + timedelta(days=SYNC_WINDOW_DAYS)).isoformat(),
            "singleEvents": "true",         # expand recurring
            "orderBy": "startTime",
            "maxResults": "250",
            "fields": "nextPageToken,items(id,summary,location,start,end)",
        }
        if page:
            params["pageToken"] = page
        r = httpx.get(EVENTS_URL, params=params,
                      headers={"Authorization": f"Bearer {token}"}, timeout=30)
        if r.status_code != 200:
            log.error("gcal events fetch failed: %s", r.status_code)
            _mark_broken(conn)
            return -1
        data = r.json()
        items += data.get("items", [])
        page = data.get("nextPageToken")
        if not page or len(items) >= 1000:   # a family week is never 1000 events; runaway guard
            break
    execute("delete from calendar_events where family_id=%s and connection_id=%s and starts_at >= %s",
            (conn["family_id"], conn["id"], now))
    n = 0
    for ev in items:
        start, end = ev.get("start", {}), ev.get("end", {})
        all_day = "date" in start
        starts_at = start.get("dateTime") or (start.get("date") and start["date"] + "T00:00:00+00:00")
        ends_at = end.get("dateTime") or (end.get("date") and end["date"] + "T00:00:00+00:00")
        if not starts_at:
            continue
        execute(
            """insert into calendar_events
                 (family_id, google_event_id, title, starts_at, ends_at, location, all_day, connection_id)
               values (%s,%s,%s,%s,%s,%s,%s,%s)
               on conflict (family_id, google_event_id) do update set
                 title=excluded.title, starts_at=excluded.starts_at,
                 ends_at=excluded.ends_at, location=excluded.location,
                 all_day=excluded.all_day, connection_id=excluded.connection_id, updated_at=now()""",
            (conn["family_id"], ev["id"], ev.get("summary") or "(ohne Titel)",
             starts_at, ends_at, ev.get("location"), all_day, conn["id"]),
        )
        n += 1
    execute("update google_connections set last_sync_at=now(), broken_at=null where id=%s", (conn["id"],))
    # events long past are of no use to anyone — keep the table small
    execute("delete from calendar_events where family_id=%s and starts_at < now() - interval '30 days'",
            (conn["family_id"],))
    return n


def _mark_broken(conn):
    """Token refresh or fetch failed: remember it (UI dot turns amber, sync retries on
    the normal cadence). Cleared by the next successful sync."""
    execute("update google_connections set broken_at=coalesce(broken_at, now()), last_sync_at=now() "
            "where id=%s", (conn["id"],))


def run_due_syncs() -> int:
    """Called from the cron tick: sync every connection that's stale. Cheap no-op
    when nobody has connected (or the feature is off)."""
    if not GCAL_ENABLED:
        return 0
    due = fetch_all(
        f"select * from google_connections where last_sync_at is null "
        f"or last_sync_at < now() - interval '{SYNC_EVERY_MIN} minutes'"
    )
    total = 0
    for conn in due:
        try:
            n = sync_family(conn)
            total += max(n, 0)
        except Exception as e:
            log.error("gcal sync crashed: %s", type(e).__name__)
    return total


def upcoming_events(family_id: str, days: int = 7, exclude_task_linked: bool = False):
    """Next `days` of cached events across all her connected accounts. With
    exclude_task_linked, events Luca itself wrote for a task are left out — the task
    already lists them, and the brain must not name one appointment twice."""
    extra = ("and google_event_id not in (select google_event_id from tasks where family_id=%s "
             "and google_event_id is not null and status not in ('cancelled')) "
             if exclude_task_linked else "")
    params = (family_id, family_id, days) if exclude_task_linked else (family_id, days)
    return fetch_all(
        "select * from calendar_events where family_id=%s "
        "and starts_at >= now() - interval '2 hours' " + extra +
        "and starts_at < now() + make_interval(days => %s) order by starts_at",
        params,
    )
