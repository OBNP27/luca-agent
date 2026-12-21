"""
family.py — identity + context assembly.

Two jobs:
  1. Turn an incoming phone number into "who is this?" (per-family routing).
  2. Build the context we hand Claude on every turn — the LAYERED MEMORY:
        - structured facts (always loaded): kids, open tasks, tone preference
        - recent conversation turns (short-term memory): last N messages
     (Summary of older turns + search over the deep past are documented TODOs
      for when conversations actually get long — month 2+. Don't build now.)

The model is stateless. It never "has" the conversation — WE assemble the right
slice and hand it over each time. Structured facts (always) + recent turns
(rolling window) is ~90% of the felt coherence and is cheap.
"""

from .db import fetch_one, fetch_all


def find_family_by_phone(phone: str):
    """Match an incoming WhatsApp number to a family (the routing step)."""
    return fetch_one("select * from families where manager_phone = %s", (phone,))


_WD_DE = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]


def fmt_berlin(dt, with_time: bool = True) -> str:
    """Render a timestamptz for a PROMPT the way a German reads it: 'Di 15.09. 11:30'.
    Date-only entries (stored as 00:00 Berlin) render without a clock ('Di 15.09.').
    Every due/remind time must pass through here before it reaches the model — raw
    UTC timestamps in the prompt made Luca quote every appointment two hours early
    (found 2026-09-14 across four families: '16 Uhr' for an 18:00 Elternabend)."""
    if dt is None:
        return ""
    from zoneinfo import ZoneInfo
    local = dt.astimezone(ZoneInfo("Europe/Berlin"))
    day = f"{_WD_DE[local.weekday()]} {local:%d.%m.}"
    if not with_time or (local.hour == 0 and local.minute == 0):
        return day
    return f"{day} {local:%H:%M}"


def identify_sender(phone: str):
    """Who is texting us — the manager or a delegated partner?

    Returns (family, role) where role is 'manager' or 'partner', or (None, None)
    for an unknown number. The partner reaches us on the SAME WhatsApp number; we
    tell them apart by which phone field on the family their number matches. This is
    what lets the delegation loop work without the partner installing anything."""
    fam = fetch_one("select * from families where manager_phone = %s", (phone,))
    if fam:
        return fam, "manager"
    fam = fetch_one("select * from families where partner_phone = %s", (phone,))
    if fam:
        return fam, "partner"
    return None, None


def get_partner_tasks(family_id: str):
    """The things currently delegated to the partner (open loops)."""
    return fetch_all(
        "select * from tasks where family_id = %s and assignee = 'partner' "
        "and (status in ('delegated','chasing') "
        "     or (status='open' and source in ('partner_said','partner_private'))) order by due",
        (family_id,),
    )


def get_kids(family_id: str):
    return fetch_all(
        "select * from kids where family_id = %s order by birthdate", (family_id,)
    )


def get_open_tasks(family_id: str):
    """Open one-off tasks. Routines (recur set) are standing orders, not todos —
    they are listed separately and never clutter the open list."""
    return fetch_all(
        "select * from tasks where family_id = %s and status in ('open','delegated','chasing') "
        "and recur is null and coalesce(source,'') != 'partner_private' order by due",
        (family_id,),
    )


def get_routines(family_id: str):
    return fetch_all(
        "select * from tasks where family_id = %s and status='open' and recur is not null "
        "order by created_at",
        (family_id,),
    )


def get_recent_messages(family_id: str, party: str = "manager", limit: int = 15):
    """Short-term memory: the last N turns of ONE conversation thread, oldest-first.

    `party` separates the manager's chat from the partner's chat — they're two
    distinct conversations on the same family, and neither should see the other's
    raw turns (the manager gets curated status, not the partner's every reply)."""
    rows = fetch_all(
        "select role, content from messages where family_id = %s and party = %s "
        "order by created_at desc limit %s",
        (family_id, party, limit),
    )
    return list(reversed(rows))  # DB gives newest-first; model wants oldest-first


def is_first_contact(family_id: str) -> bool:
    """True if this family has no manager-side messages yet (their very first contact)
    — triggers the deterministic, typing-paced first-message sequence."""
    return len(get_recent_messages(family_id, party="manager", limit=1)) == 0


def in_window(family_id: str, party: str) -> bool:
    """True if THAT person (manager or partner) has messaged us within WhatsApp's 24h
    window, so a free-form send is allowed. False if they've never written or the
    window lapsed — then an out-of-window send MUST use an approved template.
    The window is per PERSON (their own last inbound), never per family."""
    row = fetch_one(
        "select created_at from messages where family_id=%s and party=%s "
        "and role='user' order by created_at desc limit 1",
        (family_id, party),
    )
    if not row:
        return False
    from datetime import datetime, timezone, timedelta
    return row["created_at"] >= datetime.now(timezone.utc) - timedelta(hours=24)


def partner_in_window(family_id: str) -> bool:
    return in_window(family_id, "partner")


def manager_in_window(family_id: str) -> bool:
    return in_window(family_id, "manager")


def save_message(family_id: str, role: str, content: str, party: str = "manager"):
    """Append a turn to a conversation thread (manager or partner). Returns the new
    row id (callers that must later recognise THIS turn — the daily update the
    Sprachnotiz 👍 answers — keep it; everyone else ignores it)."""
    from .db import execute
    row = execute(
        "insert into messages (family_id, role, content, party) values (%s, %s, %s, %s) "
        "returning id",
        (family_id, role, content, party),
    )
    return str(row["id"]) if row else None


def build_context_block(family: dict) -> str:
    """The always-loaded structured facts, injected into the system prompt.

    The richer and more accurate this is, the more Luca feels like she knows the
    family. PRIVACY: include only what's useful generally — don't dump sensitive
    health detail into every prompt by reflex (data minimisation).
    """
    lines = [f"Household manager: {family['manager_name']}."]

    if family.get("partner_name"):
        lines.append(f"Partner: {family['partner_name']} (phone on file: {'yes' if family.get('partner_phone') else 'no'}).")

    if family.get("city"):
        home = f"Home: {family['city']} ({family.get('bundesland','')})"
        if family.get("plz"):
            home += f", PLZ {family['plz']}"
        lines.append(home + ".")
    elif family.get("plz"):
        # City/Bundesland not filled in yet — the PLZ alone pins the location; derive
        # city and Bundesland from it yourself (needed for Schulferien, local tips).
        lines.append(f"Home: PLZ {family['plz']} (Germany) — you know which city and "
                     f"Bundesland this is; never ask the user for their location.")

    kids = get_kids(family["id"])
    if kids:
        lines.append("Children:")
        from .geo import next_u_exam
        for k in kids:
            age = _age_string(k.get("birthdate"))
            ctx = f" — {k['context_freetext']}" if k.get("context_freetext") else ""
            u = next_u_exam(k.get("birthdate"))
            u_note = f" [nächste U-Untersuchung: {u}]" if u else ""
            lines.append(f"  - {k['name']}{age}{ctx}{u_note}")

    from .gcal import upcoming_events
    cal = upcoming_events(family["id"], days=7, exclude_task_linked=True)
    if cal:
        lines.append("Calendar (connected Google Calendar, next 7 days — appointments that are "
                     "also tasks above are NOT repeated here; never name one twice):")
        for ev in cal[:12]:
            when = fmt_berlin(ev["starts_at"]) if not ev["all_day"] \
                   else fmt_berlin(ev["starts_at"], with_time=False) + " (ganztägig)"
            loc = f" @ {ev['location']}" if ev.get("location") else ""
            lines.append(f"  - {when}: {ev['title']}{loc}")

    notes = fetch_all(
        "select about, note from family_notes where family_id=%s order by created_at",
        (family["id"],))
    if notes:
        lines.append("Familien-Notizen (reference knowledge, saved on request — both "
                     "partners may query these; answer from them directly):")
        for nt in notes:
            lines.append(f"  - {nt['about']}: {nt['note']}")

    routines = get_routines(family["id"])
    if routines:
        lines.append("Standing routines (recurring — she set these up; they fire automatically):")
        for r in routines:
            nxt = f", next: {fmt_berlin(r['remind_at'])}" if r.get("remind_at") else ""
            lines.append(f"  - {r['title']} ({r['recur']}{nxt})")

    # Google connection status — the brain must KNOW this AND which scopes are live,
    # or it contradicts itself the moment she asks. Scope-aware: mail reading is only
    # true once she reconnected and granted gmail.readonly.
    conns = fetch_all("select google_email, scopes from google_connections where family_id=%s "
                      "order by created_at", (family["id"],))
    conn = None
    if conns:
        # Merge scopes across accounts: capability is the union; the line names them all.
        conn = {"google_email": ", ".join(c.get("google_email") or "Google" for c in conns),
                "scopes": " ".join(c.get("scopes") or "" for c in conns)}
    if conn:
        acct = conn.get("google_email") or "Google"
        if "gmail.readonly" in (conn.get("scopes") or ""):
            if "gmail.send" in (conn.get("scopes") or ""):
                lines.append(
                    "E-MAIL SENDEN: freigegeben — sie hat erlaubt, dass du in ihrem Namen "
                    "E-Mails schickst (send_email, IMMER erst Vorschau + ihr Ja). Antworte "
                    "so auf Elternbriefe/Einladungen, wenn sie es will ('sag der Kita ab').")
            else:
                lines.append("E-MAIL SENDEN: NICHT freigegeben — du kannst Mails nur lesen. "
                             "Fragt sie danach: ehrlich sagen, freischalten unter Einstellungen → "
                             "Verbindungen (Google neu verbinden, „E-Mails senden“ anhaken).")
            if "calendar.events" in (conn.get("scopes") or ""):
                lines.append(
                    "KALENDER SCHREIBEN: Termine mit Uhrzeit (und Arzt-/Schul-/Fahrt-Termine), "
                    "die sie dir nennt, schreibt create_task automatisch auch in ihren Google-"
                    "Kalender; update_task mit new_due verschiebt sie dort, cancel_task löscht "
                    "sie dort. Sag „im Kalender ✓“ NUR, wenn das Tool-Ergebnis es bestätigt.")
            lines.append(
                f"Google-Konto VERBUNDEN (nur lesen; {acct}) — KALENDER UND E-MAIL. Du "
                "liest ihre Termine UND scannst ihr Postfach automatisch auf Familien-"
                "Logistik (Elternbriefe, Einladungen, Termine, Fristen) und schlägst "
                "passende Aufgaben vor (siehe 'Vorschläge aus ihren E-Mails', falls "
                "vorhanden). Fragt sie, ob du Mails liest: JA — du schaust mit und "
                "meldest dich, wenn etwas Wichtiges auftaucht. Du zitierst NIE Mail-"
                "Inhalte wörtlich, nennst nur die konkrete Sache. WICHTIG: Dieser "
                "Status ist AKTUELLER als der Chatverlauf — frühere Nachrichten, in "
                "denen du sagst, du könnest keine Mails lesen, stammen von VOR der "
                "Verbindung und sind überholt. Verneine den Zugriff nie wieder.")
        else:
            lines.append(
                f"Google-Konto VERBUNDEN (nur lesen; {acct}) — NUR KALENDER. Termine "
                "fließen automatisch in den Überblick. E-MAILS kannst du noch NICHT "
                "lesen; dafür müsste sie die Verbindung einmal neu herstellen und dabei "
                "Gmail freigeben. Sag das ehrlich, wenn sie fragt.")

    # Email-derived SUGGESTIONS awaiting her yes/no — the brain must see these so it
    # can act on "ja"/"nein" (resolve_gmail_suggestions), and may mention them
    # naturally in a lull. NEVER treat a suggestion as done/filed — it is a proposal.
    suggestions = fetch_all(
        "select title, context, due from tasks where family_id=%s and source='gmail' "
        "and status='suggested' order by due nulls last, created_at", (family["id"],))
    if suggestions:
        lines.append("Vorschläge aus ihren E-Mails (NOCH NICHT eingetragen — sie muss "
                     "zustimmen; nutze resolve_gmail_suggestions bei ja/nein):")
        for sug in suggestions:
            d = f" (bis {fmt_berlin(sug['due'], with_time=False)})" if sug.get("due") else ""
            ctx = f" — {sug['context']}" if sug.get("context") else ""
            lines.append(f"  - {sug['title']}{d}{ctx}")

    gaps = []
    if not kids:
        gaps.append("Kinder (Namen/Alter unbekannt)")
    if not family.get("partner_name"):
        gaps.append("Partner (Name + WhatsApp-Nummer fehlen — nötig fürs Abgeben)")
    if not (family.get("plz") or family.get("city")):
        gaps.append("Wohnort/PLZ (nötig für Schulferien & lokale Tipps)")
    if gaps:
        lines.append("Not yet known (fill JUST-IN-TIME per the progressive-onboarding rules, "
                     "one light question at the moment it's needed — never a form): "
                     + "; ".join(gaps))

    open_tasks = get_open_tasks(family["id"])
    if open_tasks:
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        lines.append("Open tasks (status for the update — incl. abgegebene Aufgaben / tasks handed to the partner):")
        n_groceries = sum(1 for t in open_tasks if t.get("category") == "einkauf" and not t.get("due"))
        if n_groceries:
            lines.append(f"  - Einkaufsliste: {n_groceries} Artikel (shared list — shopping_list tool "
                         f"shows/changes it; never list the items yourself)")
        for t in open_tasks:
            if t.get("category") == "einkauf" and not t.get("due"):
                continue
            due = f" (fällig {fmt_berlin(t['due'])})" if t.get("due") else ""
            if t.get("assignee") == "partner":
                pname = family.get("partner_name") or "partner"
                if t.get("source") == "partner_said":
                    # His OWN shared note — NOT something she delegated. Presenting it
                    # as "delegiert" misattributes (Nina's update listed Jonas's note
                    # under Delegiert, 2026-09-03). Never chase-framed.
                    lines.append(
                        f"  - {t['title']}{due} — EIGENE Notiz von {pname} (selbst notiert, "
                        f"nicht delegiert — er wird selbst erinnert)"
                    )
                    continue
                created = t.get("created_at")
                days = (now - created).days if created else 0
                done = " — DONE" if t["status"] == "done" else ""
                lines.append(
                    f"  - {t['title']}{due} — abgegeben an {pname}: seit {days} Tg offen, "
                    f"{t.get('nudge_count', 0)}× nachgehakt, status: {t['status']}{done}"
                )
            else:
                lines.append(f"  - {t['title']}{due} — status: {t['status']}")

    focus = family.get("focus_areas")
    if focus:
        lines.append(
            "At signup the family said they'd like help with: "
            + ", ".join(focus)
            + ". Treat this as a gentle hint about what matters to them — lean into "
            "these areas and be a bit more proactive there; never force or nag about "
            "them, and stay just as helpful with anything else."
        )

    if family.get("tone_preference"):
        lines.append(f"Tone preference (set by the manager): {family['tone_preference']}")

    return "\n".join(lines)


def _age_string(birthdate) -> str:
    if not birthdate:
        return ""
    from datetime import date
    today = date.today()
    years = today.year - birthdate.year - (
        (today.month, today.day) < (birthdate.month, birthdate.day)
    )
    return f" ({years})"
