"""
webdata.py — assemble the web app's JSON from real family state.

The app (webapp/index.html) renders from a DATA object; this builds that object from
the DB so a logged-in family sees THEIR data (real name, kids, open/handed tasks). Its
shape is the contract with the front-end — keep them in sync. Best-effort where the data
model is looser than the design (e.g. tasks aren't hard-linked to a kid, so we match a
kid by name appearing in the task).
"""

from __future__ import annotations

from datetime import datetime, date, timezone
from zoneinfo import ZoneInfo

from .db import fetch_all
from .family import get_kids

TZ = ZoneInfo("Europe/Berlin")
_WD_SHORT = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]
_WD_LONG = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]
_MONTHS = ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli",
           "August", "September", "Oktober", "November", "Dezember"]


def _today_line(now: datetime) -> str:
    return f"{_WD_LONG[now.weekday()]}, {now.day}. {_MONTHS[now.month - 1]}"


def _age(birthdate) -> str:
    if not birthdate:
        return ""
    if isinstance(birthdate, datetime):
        birthdate = birthdate.date()
    today = date.today()
    years = today.year - birthdate.year - ((today.month, today.day) < (birthdate.month, birthdate.day))
    if years < 1:
        months = (today.year - birthdate.year) * 12 + (today.month - birthdate.month)
        return f"{max(months, 0)} Monate"
    return f"{years} Jahr" if years == 1 else f"{years} Jahre"


def _due_label(due, now: datetime) -> str:
    """Short German due hint: 'heute' / 'morgen' / 'bis Freitag' within a week, else a date."""
    if not due:
        return ""
    d = due.astimezone(TZ)
    days = (d.date() - now.date()).days
    if days < 0:
        return "überfällig"
    if days == 0:
        return "heute"
    if days == 1:
        return "morgen"
    if days <= 6:
        return f"bis {_WD_LONG[d.weekday()]}"
    return f"bis {d.day}.{d.month}."


def _time_label(due) -> str:
    d = due.astimezone(TZ)
    return d.strftime("%H:%M")


import re

_TITLE_DATE = re.compile(
    r"\s*[—–\-,(]*\s*(am\s+)?(Mo|Di|Mi|Do|Fr|Sa|So|Montag|Dienstag|Mittwoch|Donnerstag|"
    r"Freitag|Samstag|Sonntag)?\.?,?\s*\d{1,2}\.\s*(Januar|Februar|März|April|Mai|Juni|"
    r"Juli|August|September|Oktober|November|Dezember|\d{1,2}\.?)?(\s*\d{4})?\s*\)?\s*$",
    re.IGNORECASE)


def _clean_title(title: str, has_due: bool) -> str:
    """Older tasks carry the date inside the title ("Eliah Geburtstag — Mi 23. Juli");
    the UI shows the due label anyway — double dates are cognitive load. Strip a
    TRAILING date fragment when a due exists; never touch titles without one."""
    if not has_due or not title:
        return title
    stripped = _TITLE_DATE.sub("", title).strip(" —–-,(")
    return stripped if len(stripped) >= 3 else title


def _kid_for(text: str, kids: list):
    """Best-effort: the first kid whose name appears in the task text (title+context)."""
    low = (text or "").lower()
    for k in kids:
        if k["name"] and k["name"].lower() in low:
            return k
    return None


def build_update_payload(family: dict) -> dict:
    """Real per-family data in the web app's DATA shape (see webapp/index.html)."""
    now = datetime.now(TZ)
    fam_id = family["id"]
    kids = get_kids(fam_id)

    # One round-trip for both open and recently-done tasks (the DB is a ~220ms hop from
    # the app, so query COUNT matters), split in Python.
    rows = fetch_all(
        "select * from tasks where family_id=%s and "
        "coalesce(source,'') != 'partner_private' and "
        "((status in ('open','delegated','chasing') and recur is null) "
        " or (status='done' and updated_at >= now() - interval '7 days')) "
        "order by due nulls last, created_at",
        (fam_id,),
    )
    open_tasks = [t for t in rows if t["status"] != "done"]
    done_tasks = sorted((t for t in rows if t["status"] == "done"),
                        key=lambda t: t["updated_at"], reverse=True)

    def kid_tag(t):
        k = _kid_for(f"{t.get('title','')} {t.get('context','')}", kids)
        return (str(k["id"]), k["name"]) if k else (None, "")

    # ---- tasks list (Offene Aufgaben screen) ----
    tasks = []
    for t in open_tasks:
        kid_id, tag = kid_tag(t)
        if t["assignee"] == "partner":
            status, line = "partner", _partner_line(t)
        else:
            status, line = "needs", None
        tasks.append({
            "id": str(t["id"]), "title": _clean_title(t["title"], bool(t.get("due"))),
            "kidId": kid_id, "kidTag": tag,
            "due": _due_label(t.get("due"), now), "status": status, "statusLine": line,
        })
    for t in done_tasks:
        kid_id, tag = kid_tag(t)
        by_partner = t["assignee"] == "partner"
        tasks.append({
            "id": str(t["id"]), "title": _clean_title(t["title"], bool(t.get("due"))),
            "kidId": kid_id, "kidTag": tag,
            # `by` is the machine field the UI filters on; statusLine is display-only
            "status": "done", "by": "partner" if by_partner else "du",
            "statusLine": (family.get("partner_name") or "Partner") if by_partner else "du",
        })

    # ---- Diese Woche: open tasks with a due date in the next 7 days ----
    week = []
    for t in open_tasks:
        due = t.get("due")
        if not due:
            continue
        d = due.astimezone(TZ)
        if 0 <= (d.date() - now.date()).days <= 7:
            kid_id, tag = kid_tag(t)
            sub = _time_label(due)
            if t.get("context"):
                sub += f" · {t['context']}"
            week.append({"day": _WD_SHORT[d.weekday()], "title": _clean_title(t["title"], True), "sub": sub,
                         "kidId": kid_id, "kidTag": tag, "_sort": d})

    # calendar events (connected Google Calendar) join the week view, tagged
    from .gcal import upcoming_events
    for ev in upcoming_events(fam_id, days=7):
        d = ev["starts_at"].astimezone(TZ)
        if not (0 <= (d.date() - now.date()).days <= 7):
            continue
        k = _kid_for(ev["title"], kids)
        sub = "ganztägig" if ev["all_day"] else d.strftime("%H:%M")
        if ev.get("location"):
            sub += f" · {ev['location']}"
        week.append({"day": _WD_SHORT[d.weekday()], "title": ev["title"], "sub": sub,
                     "kidId": str(k["id"]) if k else None, "kidTag": k["name"] if k else "",
                     "_sort": d})
    week.sort(key=lambda w: w.get("_sort") or now)
    for w in week:
        w.pop("_sort", None)

    # ---- Abgegeben: partner-done (last 7d) + currently with partner ----
    handed = []
    for t in done_tasks:
        if t["assignee"] == "partner":
            handed.append({"kind": "done", "title": f"{t['title']} — erledigt",
                           "sub": f"{family.get('partner_name') or 'dein Partner'}"})
    for t in open_tasks:
        if t["assignee"] == "partner":
            handed.append({"kind": "wait", "title": t["title"], "sub": _partner_line(t)})

    # ---- kids ----
    kids_obj = {}
    for k in kids:
        kid_id = str(k["id"])
        upcoming = [
            {"day": _WD_SHORT[t["due"].astimezone(TZ).weekday()], "title": _clean_title(t["title"], True),
             "sub": _time_label(t["due"])}
            for t in open_tasks
            if t.get("due") and _kid_for(f"{t.get('title','')} {t.get('context','')}", [k])
        ][:5]
        open_ids = [str(t["id"]) for t in open_tasks
                    if t["assignee"] != "partner"
                    and _kid_for(f"{t.get('title','')} {t.get('context','')}", [k])]
        kids_obj[kid_id] = {
            "name": k["name"], "age": _age(k.get("birthdate")),
            "context": k.get("context_freetext") or "Noch nichts hinterlegt — erzähl Luca von "
                       + k["name"] + ", dann steht's hier.",
            "upcoming": upcoming, "openIds": open_ids,
        }

    # ---- delegates (single partner in the current model) ----
    delegates = []
    if family.get("partner_name"):
        delegates.append({
            "id": "partner", "name": family["partner_name"],
            "phone": family.get("partner_phone") or "",
            "relation": family.get("partner_role") or "",
            "status": "" if family.get("partner_opt_out_at")
                      else _delegate_status(open_tasks, family),
        })

    from .gcal import get_connection, GCAL_ENABLED
    conn = get_connection(fam_id)
    from .gcal import get_connections
    conns = get_connections(fam_id)
    import os as _os
    # Email suggestions — the durable surface: nothing expires unseen while this
    # card exists. Ein-Tap ja/nein per item (POST /api/suggestions).
    sugg_rows = fetch_all(
        "select id, title, context, due from tasks where family_id=%s "
        "and source='gmail' and status='suggested' "
        "order by due nulls last, created_at", (fam_id,))
    suggestions = [{
        "id": str(x["id"]),
        "title": x["title"],
        "context": x.get("context") or "",
        "due": x["due"].astimezone(TZ).strftime("%d.%m.") if x.get("due") else "",
    } for x in sugg_rows]

    return {
        "ph": {"key": _os.environ.get("POSTHOG_KEY", ""), "id": str(fam_id)},
        "calendar": {"enabled": GCAL_ENABLED,
                     "connected": bool(conn),
                     "gmail": "gmail.readonly" in ((conn or {}).get("scopes") or ""),
                     "email": (conn or {}).get("google_email") or "",
                     "accounts": [{"id": str(c["id"]), "email": c.get("google_email") or "Google",
                                   "gmail": "gmail.readonly" in (c.get("scopes") or ""),
                                   "ok": bool(c.get("last_sync_at")) and not c.get("broken_at")} for c in conns]},
        "suggestions": suggestions,
        "userName": family.get("manager_name") or "",
        "today": _today_line(now),
        "phone": (family.get("manager_phone") or "").lstrip("+"),
        "plz": family.get("plz") or "",
        "email": family.get("email") or "",
        "week": week, "handed": handed, "tasks": tasks,
        "kids": kids_obj, "delegates": delegates,
    }


def _partner_line(t) -> str:
    n = t.get("nudge_count") or 0
    if n <= 0:
        return "übergeben, warte auf Antwort"
    return f"{n}× erinnert"


def _delegate_status(open_tasks, family) -> str:
    mine = [t for t in open_tasks if t["assignee"] == "partner"]
    if not mine:
        return ""
    return "Offen bei ihm: " + ", ".join(t["title"] for t in mine[:2])
