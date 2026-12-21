"""
proactive.py — the scheduler's brain.

Luca is mostly passive, but some things must happen on a clock: remind the manager
before a task is due, chase the partner who went quiet, (later) send the Sunday brief.

The pattern (see CLAUDE.md): a heartbeat calls run_due_nudges() every so often. It
finds tasks whose next nudge is DUE (tasks.remind_at <= now), WAKES THE BRAIN to
compose a fresh message (never canned text), sends it, and schedules the next step.
The cron is just the heartbeat; this logic — the chase state machine — is the core of the product.

  - Manager reminder  (assignee = manager): one-shot. Fire, then clear remind_at.
  - Delegation chase   (assignee = partner): escalating steps; after the partner has
    stayed silent through all partner nudges, escalate to the manager.

When the partner actually completes, mark_task_done sets status='done' and we stop
selecting it — so a closed loop never gets chased.
"""

import logging
from datetime import timedelta

from .db import fetch_all, fetch_one, execute, log_event
from .family import save_message, build_context_block, partner_in_window, manager_in_window, fmt_berlin
from .agent import build_system_prompt, build_partner_prompt, compose_proactive
from .config import CLAUDE_MODEL_LIGHT

log = logging.getLogger("mara")

# When a proactive send fails (template still in Meta review, transient provider
# error), retry on this cadence instead of hammering every cron tick — and instead
# of silently LOSING the reminder, which is worse than lateness.
RETRY_HOURS = 6

# The chase: days after delegation, who to nudge, and the tone. The handoff itself is
# "day 0"; silence then earns escalating partner nudges, finally a hand-back to the
# manager. nudge_count = how many steps already done = index of the NEXT step here.
CHASE_STEPS = [
    {"day": 1, "target": "partner", "tone": "locker und freundlich"},
    {"day": 3, "target": "partner", "tone": "etwas verbindlicher, aber warm — keine Schuld"},
    {"day": 5, "target": "partner", "tone": "freundlich, biete an, einen neuen Termin zu finden"},
    {"day": 7, "target": "manager", "tone": "escalate"},
]
# After the steps above, the chase does NOT stop — Luca keeps a gentle, low-frequency
# check-in with the partner on this cadence until the task is actually done. Slow
# enough to never feel like nagging; the manager follows progress via the brief, not
# repeated escalations.
STEADY_DAYS = 5
# Half the heartbeat interval: a reminder fires on the NEAREST tick, never the next one.
EARLY_FIRE_SECONDS = 150
STALE_ARCHIVE_DAYS = 30   # undated to-do untouched this long → archived quietly
# A relay "blocker" (partner question waiting on the manager) parks the chase this long.
BLOCKER_PARK_DAYS = 3
# Routine cards stop for a manager who has not written for this long (Tim, 2026-09-29:
# 10 of 12 daily cards went to people silent for a week or more — sender-rating risk and
# spend on nobody). Her next message restarts them; own reminders and chases are untouched.
SILENT_CARD_PAUSE_DAYS = 28

# Deadline guard: independent of the gentle chase. If a delegated task has a real
# deadline and it's within this window (or already overdue) and still not done, the
# DEADLINE is in danger — escalate urgently back to the task creator (the manager) so
# she can step in. Fires once per task (tasks.deadline_alerted).
DEADLINE_DANGER_HOURS = 24

# Once a delegated task's DUE moment has passed, stop NAGGING the partner about it
# (chasing "did you do yesterday's 18:00 thing?" is pointless). A few hours grace so
# a task due "heute 18 Uhr" isn't cut off the same afternoon. The task stays visible
# and closeable during a grace window, then auto-archives.
CHASE_DUE_GRACE_H = 3
# Passed-due delegated tasks linger (still closeable — most deadlines are soft) this
# many days, then quietly archive: never nagged, never deleted, shown once in the brief.
DELEGATED_ARCHIVE_DAYS = 3


def _card_fingerprint(family_id: str) -> str:
    """Hash of the user-visible task state — if it matches the last card's, the card
    would be pixel-identical to yesterday's and isn't worth an interruption."""
    import hashlib
    rows = fetch_all(
        "select id::text, title, status, assignee, coalesce(due::text,'') as due "
        "from tasks where family_id=%s and recur is null "
        "and coalesce(source,'') != 'partner_private' "
        "and status in ('open','delegated','chasing','suggested') order by id",
        (family_id,))
    raw = "|".join(f"{r['id']}:{r['title']}:{r['status']}:{r['assignee']}:{r['due']}"
                   for r in rows)
    return hashlib.md5(raw.encode()).hexdigest()


def _has_daily_routine(family_id: str) -> bool:
    return bool(fetch_one(
        "select 1 from tasks where family_id=%s and status='open' "
        "and recur like 'daily%%' limit 1", (family_id,)))


def _auto_close_overdue(family_id: str) -> int:
    """Families with auto_close_overdue (Nina, 2026-09-24: "wenn ich nicht reagiere,
    ist es erledigt"): past-due manager items are checked off quietly instead of
    being asked about. Returns how many were closed."""
    fam = fetch_one("select auto_close_overdue from families where id=%s", (family_id,))
    if not fam or not fam.get("auto_close_overdue"):
        return 0
    rows = fetch_all(
        "update tasks set status='done', closed_via='auto_done', remind_at=null, updated_at=now() "
        "where family_id=%s and assignee!='partner' and status='open' and recur is null "
        "and due is not null and due < now() - interval '1 day' returning id", (family_id,))
    if rows:
        log_event(family_id, "overdue_auto_closed")
    return len(rows)


def _overdue_closables(family_id: str):
    """Overdue manager tasks eligible for a gentle check-in — same lifecycle filters
    as the overdue sweep (>=1 day past due, <2 check-ins, 5-day spacing). Families on
    auto_close_overdue never get the question: their items are closed quietly first."""
    if _auto_close_overdue(family_id):
        return []
    return fetch_all(
        "select * from tasks where family_id=%s and assignee!='partner' "
        "and status='open' and recur is null and due is not null "
        "and due < now() - interval '1 day' and overdue_checkins < 2 "
        "and (last_checkin_at is null or last_checkin_at < now() - interval '5 days') "
        "order by due", (family_id,))


def first_chase_at(now_expr="now()"):
    """SQL expression for when a freshly delegated task should first be chased."""
    return f"{now_expr} + interval '{CHASE_STEPS[0]['day']} days'"


def _archive_past_events():
    """An appointment that is 24h in the past is over — it must not lead the next
    daily update as "noch offen: erledigt oder löschen?" (Sarah's Elternabend, Nina's
    Tischdecke, Tim's Werkstatt all resurfaced for days). Closes quietly: timed
    appointments (category termin/gesundheit, or a partner's own note with a clock)
    that nobody is chasing. Chores (no clock, delegated/chasing) are untouched."""
    rows = fetch_all(
        "update tasks set status='done', closed_via='past_event', remind_at=null, updated_at=now() "
        "where status='open' and recur is null and due is not null and due < now() - interval '24 hours' "
        "and (category in ('termin','gesundheit') or (source in ('partner_said','partner_private') "
        "     and (due at time zone 'Europe/Berlin')::time <> time '00:00')) "
        "returning family_id")
    for r in rows:
        log_event(r["family_id"], "task_archived_past_event")


def run_due_nudges(send_to, send_template=None) -> list:
    """Process every task whose proactive nudge is due. send_to(phone, text) delivers
    a free-form message; send_template(phone, name, params) delivers an approved template
    (needed for the partner chase outside WhatsApp's 24h window). Returns {to, kind, text}."""
    sent = []
    try:
        _archive_past_events()
    except Exception as e:
        log.warning("past-event archive failed: %s", type(e).__name__)

    # Pass 1 — deadline guard: delegated tasks whose deadline is in danger and still
    # not done → escalate URGENTLY to the manager (the task creator), once per task.
    at_risk = fetch_all(
        f"select * from tasks where assignee='partner' and status in ('delegated','chasing') "
        f"and due is not null and not deadline_alerted "
        f"and due <= now() + interval '{DEADLINE_DANGER_HOURS} hours' order by due"
    )
    for task in at_risk:
        family = fetch_one("select * from families where id=%s", (task["family_id"],))
        if family and not family.get("paused_at"):
            sent.append(_escalate_deadline(family, task, send_to, send_template))

    # Pass 1b — chase safety net: a delegated task must always carry a timer. A relay
    # "blocker" used to clear remind_at for good (Lego-Abo, 2026-09-18: "Welche Oma?"
    # parked the chase and nothing ever un-parked it — 12 days "noch kein Nachhaken").
    # Any delegated/chasing task without remind_at, without a named cadence, whose
    # deadline hasn't passed and whose partner is reachable, resumes at the steady pace.
    execute(
        f"update tasks t set remind_at = now() + interval '{STEADY_DAYS} days', updated_at=now() "
        f"from families f where f.id=t.family_id and t.assignee='partner' "
        f"and t.status in ('delegated','chasing') and t.remind_at is null and t.chase_cadence is null "
        f"and (t.due is null or t.due > now()) and f.partner_phone is not null "
        f"and f.partner_opt_out_at is null and f.paused_at is null"
    )

    # Pass 2 — the scheduled nudges (manager reminders + the partner chase cadence).
    # The heartbeat ticks every 5 minutes (pg_cron, since 2026-10-02). A reminder set
    # for 06:52 should land on the 06:50 tick, not at 06:55 — for "Butter auf dem Weg
    # raus" minutes matter (Nina). So anything due within half a tick fires now.
    due = fetch_all(
        f"select * from tasks where remind_at is not null "
        f"and remind_at <= now() + interval '{EARLY_FIRE_SECONDS} seconds' "
        f"and status in ('open','delegated','chasing') order by remind_at"
    )
    # BUNDLE: all of one manager's one-off reminders due on this tick go out as ONE
    # message (Sarah 2026-10-15: four tasks "alle heute Nachmittag erinnern" — Luca
    # promised "einen Schubs für alle auf einmal" and then sent four pings within
    # eleven seconds). Routines and partner-side nudges stay separate.
    bundle = {}
    for task in due:
        if task["assignee"] != "partner" and not task.get("recur"):
            bundle.setdefault(task["family_id"], []).append(task)
    bundled_away = set()
    for task in due:
        if task["id"] in bundled_away:
            continue
        family = fetch_one("select * from families where id=%s", (task["family_id"],))
        if not family:
            continue
        if family.get("paused_at"):
            # Pause silences the WHOLE household — partner chases included (found
            # 2026-07-26: chases kept firing through the outage pause). remind_at
            # stays put, so everything resumes where it stopped on un-pause.
            continue
        if task["assignee"] == "partner":
            # Honor the partner's STOP and never chase into the void (no phone).
            if family.get("partner_opt_out_at") or not family.get("partner_phone"):
                execute("update tasks set remind_at=null, updated_at=now() where id=%s", (task["id"],))
                continue
            if task.get("source") in ("partner_said", "partner_private"):
                # The partner's OWN reminder (Poke pattern) — a friendly nudge TO HIM,
                # never the chase machinery, never visible to the manager.
                sent.append(_remind_partner(family, task, send_to, send_template))
                continue
            # Stop nagging about a moment that already passed — clear remind_at so no
            # further chase fires. The task stays open/closeable (grace window); the
            # manager was already told via the deadline guard; Pass 3 archives it later.
            from datetime import datetime, timezone
            if task.get("due") and task["due"] < datetime.now(timezone.utc) - timedelta(hours=CHASE_DUE_GRACE_H):
                execute("update tasks set remind_at=null, updated_at=now() where id=%s", (task["id"],))
                continue
            sent.append(_chase_partner(family, task, send_to, send_template))
        else:
            if family.get("paused_at"):
                continue  # she asked for quiet; remind_at stays → delivers after resume
            together = [t for t in bundle.get(task["family_id"], []) if t["id"] != task["id"]]
            bundled_away.update(t["id"] for t in together)
            sent.append(_remind_manager(family, task, send_to, send_template, together=together))

    # Pass 3a — passed-due DELEGATED tasks: the chase already stopped when the moment
    # passed; after the grace window they lingered, still closeable, they quietly
    # archive (never deleted; the manager saw the deadline-guard escalation, and the
    # brief mentions the archive once). Same "linger → quiet archive" shape as the
    # manager overdue sweep below, just for the partner side.
    execute(
        f"update tasks set status='archived', closed_via='archived_moot', "
        f"remind_at=null, updated_at=now() "
        f"where assignee='partner' and status in ('delegated','chasing') "
        f"and due is not null and due < now() - interval '{DELEGATED_ARCHIVE_DAYS} days'"
    )

    # Pass 3b — stale UNDATED to-dos (either parent's own list): 14 days → the block's
    # "Länger offen — noch aktuell?" group with 🗑️; 30 days untouched → quiet archive,
    # mentioned once in the Sunday brief. Groceries have their own stale rule.
    # (Sarah 2026-10-16: "we need to get old things off these lists".)
    execute(
        f"update tasks set status='archived', closed_via='archived_stale', remind_at=null, "
        f"updated_at=now() where status='open' and due is null and recur is null "
        f"and coalesce(category,'') <> 'einkauf' and coalesce(source,'') <> 'gmail' "
        f"and created_at < now() - interval '{STALE_ARCHIVE_DAYS} days' "
        f"and updated_at < now() - interval '{STALE_ARCHIVE_DAYS} days'"
    )

    # Pass 3 — overdue sweep (manager tasks only; partner tasks have the chase).
    # Lifecycle: due passed >1 day → ONE gentle bundled check-in; still silent 5 days
    # later → second (last) touch; 5 more silent days → archive quietly (status
    # 'archived', surfaced once in the Sunday brief — never a hard delete).
    overdue = fetch_all(
        "select * from tasks where assignee!='partner' and status='open' and recur is null "
        "and due is not null and due < now() - interval '1 day' "
        "and (last_checkin_at is null or last_checkin_at < now() - interval '5 days') "
        "order by family_id, due"
    )
    by_family = {}
    for t in overdue:
        by_family.setdefault(t["family_id"], []).append(t)
    for fam_id, tasks in by_family.items():
        family = fetch_one("select * from families where id=%s", (fam_id,))
        if not family or family.get("paused_at"):
            continue
        if family.get("auto_close_overdue"):
            _auto_close_overdue(fam_id)   # her rule: silence means done
            continue
        to_archive = [t for t in tasks if t["overdue_checkins"] >= 2]
        to_ask = [t for t in tasks if t["overdue_checkins"] < 2]
        for t in to_archive:
            execute("update tasks set status='archived', closed_via='archived_silent', updated_at=now() where id=%s", (t["id"],))
        if to_ask and _has_daily_routine(fam_id):
            # The daily 17:00 update is the ONE sanctioned touchpoint — the overdue
            # ask rides there (see _remind_manager) instead of a standalone ping.
            # Seven-messages-into-silence taught us: correct alone, nagging together.
            continue
        if to_ask:
            titles = "; ".join(f"„{t['title']}“ (fällig {fmt_berlin(t['due'], with_time=False)})" for t in to_ask)
            directive = (
                f"Diese Aufgabe(n) waren fällig und sind noch offen: {titles}. "
                f"Frag EINMAL kurz und leicht nach, ob das erledigt ist oder noch offen — "
                f"eine Nachricht für alle zusammen, max 2 Sätze, kein Vorwurf, kein Drama. "
                f"Ein kurzes Ja reicht ihr als Antwort."
            )
            text = compose_proactive(build_system_prompt(family), directive,
                                     family_id=family["id"], kind="overdue_checkin")
            if _deliver_manager(family, text, send_to, send_template):
                for t in to_ask:
                    execute("update tasks set overdue_checkins=overdue_checkins+1, "
                            "last_checkin_at=now(), updated_at=now() where id=%s", (t["id"],))
                save_message(family["id"], "assistant", text, party="manager")
                sent.append({"to": family["manager_phone"], "kind": "overdue_checkin", "text": text})

    return [s for s in sent if s]


def _escalate_deadline(family, task, send_to, send_template=None):
    """The deadline is at risk and the partner hasn't finished → loop the manager
    (task creator) in urgently so she can act. Fires once (deadline_alerted) —
    but ONLY once the send actually went out; a refused send retries next tick."""
    from .whatsapp import IS_360
    partner = family.get("partner_name") or "dein Partner"
    if IS_360 and send_template and not manager_in_window(family["id"]):
        # Outside her 24h window a free-form alert would silently vanish →
        # deadline_alert_manager template ({{1}}=name, {{2}}=task).
        sent_ok = send_template(family["manager_phone"], "deadline_alert_manager",
                                [family["manager_name"], task["title"]])
        msg = f"Frist-Hinweis an {family['manager_name']}: „{task['title']}“ (Vorlage)"
        if not sent_ok:
            # The dedicated template may not be registered/approved yet (found
            # 2026-10-01: 509 refused sends since 9 Sep, nobody ever got the heads-up).
            # Deadlines can't wait for Meta review → ride the approved reminder_manager
            # card with the whole hint in {{2}} (no newlines allowed in a template param).
            hint = (f"Frist-Check: „{task['title']}“ liegt bei {partner} und ist noch offen — "
                    f"sag mir, ob ich nachhaken soll, es selbst organisiere oder du's übernimmst")
            sent_ok = send_template(family["manager_phone"], "reminder_manager",
                                    [family["manager_name"], hint[:900]])
            msg = f"Frist-Hinweis an {family['manager_name']}: {hint} (Vorlage, Ersatzkarte)"
            if sent_ok:
                log_event(family["id"], "deadline_alert_fallback_card")
    else:
        system = build_system_prompt(family)
        directive = (
            f"Achtung: „{task['title']}\" ist an {partner} delegiert, aber die Deadline "
            f"({fmt_berlin(task['due'])}) ist gleich da bzw. schon überschritten und es ist noch nicht "
            f"erledigt. Sag {family['manager_name']} dezent, aber klar Bescheid, dass die "
            f"Frist in Gefahr ist — kein Drama, kein Anschwärzen. Frag locker, wie sie's "
            f"lösen will (du hakst nochmal bei {partner} nach, du kümmerst dich selbst "
            f"drum, oder sie macht's). Schreib's wie ein Mensch — eine kurze, lockere "
            f"Nachricht im Fließtext, KEINE nummerierte Liste, keine Aufzählung. Nur die "
            f"Nachricht, sonst nichts."
        )
        msg = compose_proactive(system, directive, family_id=family["id"], kind="deadline")
        sent_ok = send_to(family["manager_phone"], msg)
    if not sent_ok:
        return None  # stays unalerted → retried next tick (deadlines are urgent)
    save_message(family["id"], "assistant", msg, party="manager")
    execute("update tasks set deadline_alerted=true, updated_at=now() where id=%s", (task["id"],))
    log_event(family["id"], "deadline_escalated")
    return {"to": "manager", "kind": "deadline", "text": msg}


BRIEF_INTERVAL_DAYS = {"weekly": 7, "biweekly": 14, "monthly": 30}


def _recent_manager_update(family_id: str, hours: int = 6, kinds=("routine_sent", "brief_sent")) -> bool:
    """True if an update-shaped message (morning routine / weekly brief) already went
    to the manager within the window. A daily 7-Uhr routine and the Sunday brief are
    the same product moment — sending both an hour apart reads as a duplicate bug
    (real user report, 2026-07-12)."""
    row = fetch_one(
        "select 1 as x from events where family_id=%s and type = any(%s) "
        "and created_at > now() - make_interval(hours => %s) limit 1",
        (family_id, list(kinds), hours),
    )
    return row is not None


def run_due_briefs(send_to, send_template=None) -> list:
    """Send the recurring brief (the weekly update) to any family that's due one.

    Channel-agnostic: send_to(phone, text) delivers it. For validation that's WhatsApp;
    for production, swap in an email sender behind the same callback (the brief is the
    same composed text either way — see the channel note in CLAUDE.md)."""
    sent = []
    fams = fetch_all(
        "select * from families where next_brief_at is not null and next_brief_at <= now() "
        "and coalesce(email_frequency,'weekly') <> 'none'"
    )
    for family in fams:
        if family.get("paused_at"):
            continue  # she asked for quiet; next_brief_at stays → delivers after resume
        if _recent_manager_update(family["id"], kinds=("routine_sent",)):
            # her morning routine already delivered today's state — the brief would
            # be a near-duplicate an hour later. Fold: skip, advance a week.
            days = BRIEF_INTERVAL_DAYS.get(family.get("email_frequency") or "weekly", 7)
            execute(f"update families set next_brief_at = now() + interval '{days} days' "
                    f"where id=%s", (family["id"],))
            log_event(family["id"], "brief_merged_into_routine")
            continue
        try:
            sent.append(_send_brief(family, send_to, send_template))
        except Exception as e:
            # one family's brief failing must never take down the whole tick
            import logging
            logging.getLogger("mara").error("brief failed for a family: %s", type(e).__name__)
            execute(f"update families set next_brief_at = now() + interval '{RETRY_HOURS} hours' "
                    f"where id=%s", (family["id"],))
    return [s for s in sent if s]


def compose_brief(family) -> str:
    """Compose the weekly brief text from the family's real state — NO sending, NO
    scheduling side-effects. Open tasks + delegation status come from the context;
    we add the week's wins (tasks closed in the last 7 days) so Luca can acknowledge
    them. Reused by _send_brief and the /dev preview."""
    done = fetch_all(
        "select title from tasks where family_id=%s and status='done' "
        "and updated_at >= now() - interval '7 days' order by updated_at desc",
        (family["id"],),
    )
    done_lines = "\n".join(f"  - {d['title']}" for d in done) or "  (nichts Großes abgehakt)"
    archived = fetch_all(
        "select title from tasks where family_id=%s and status='archived' "
        "and updated_at >= now() - interval '7 days' order by updated_at desc",
        (family["id"],),
    )
    archived_note = ""
    if archived:
        arch_lines = ", ".join(f"„{a['title']}“" for a in archived)
        archived_note = (
            f"\n\nStill abgeräumt (überfällig und zweimal nachgefragt, oder seit über einem Monat ohne Datum liegen geblieben): "
            f"{arch_lines}. Erwähne das im Brief in EINEM beiläufigen Satz — sie kann jederzeit "
            f"sagen, wenn etwas davon doch noch offen ist. Kein Vorwurf.")
    system = build_system_prompt(family)
    pname = family.get("partner_name") or "dem Partner"
    # E-Mail-Abschnitt: pending Vorschläge (Ja einholen) ODER der Negativ-Befund —
    # eine ruhige Zeile, dass die Mails im Blick waren und nichts dabei war. Der
    # Negativ-Befund macht Stille als Abdeckung lesbar statt als Ausfall.
    mail_section = ""
    mode = family.get("mail_suggestion_mode") or "normal"
    conn = fetch_one("select 1 from google_connections where family_id=%s "
                     "and scopes like '%%gmail.readonly%%'", (family["id"],))
    if conn and mode != "off":
        pending = pending_gmail_lines(family["id"])
        if pending:
            mail_section = (
                f"\n  • **Aus deinen Mails** — diese Vorschläge warten auf ein kurzes Ja "
                f"(noch nicht eingetragen): {pending}.\n")
        else:
            swept_any = fetch_one(
                "select 1 from processed_gmail where family_id=%s "
                "and created_at > now() - interval '7 days' limit 1", (family["id"],))
            if swept_any:
                mail_section = (
                    "\n  Erwähne am Ende in EINEM ruhigen Nebensatz, dass du ihre Mails "
                    "diese Woche im Blick hattest und nichts dabei war, was sie braucht — "
                    "keine eigene Überschrift, keine Zahlen.\n")
    directive = (
        f"Schreib {family['manager_name']} ihren Wochenüberblick — ruhig und warm, zum "
        f"Sonntag-mit-Kaffee-Lesen. Stütz dich auf das, was du über die Familie weißt "
        f"(oben: offene Aufgaben inkl. der an {pname} abgegebenen Aufgaben mit Status).\n\n"
        f"Diese Woche schon erledigt:\n{done_lines}{archived_note}\n\n"
        f"Gliedere den Brief in klare, kurze Abschnitte mit Überschrift — jeder Abschnitt "
        f"als eigene Nachricht, getrennt mit einer Zeile, die nur --- enthält:\n"
        f"  • **Diese Woche** — was ansteht (Termine/Aufgaben mit Datum).\n"
        f"  • **Abgegebene Aufgaben** — was bei {pname} liegt und wie der Stand ist "
        f"(kurz, warm, ohne Anschwärzen). Diesen Abschnitt WEGLASSEN, wenn gerade nichts "
        f"abgegeben ist.\n"
        f"  • **Erledigt** — was diese Woche geschafft wurde, kurz wertschätzen.\n"
        f"{mail_section}"
        f"Schließe mit einem kurzen, warmen Satz (ohne eigene Überschrift). BEWERTE die "
        f"Woche NICHT — keine Urteile über ihr Pensum: kein „überschaubar\", „produktiv\", "
        f"„ruhig\", „viel los\", „gute Nachricht\", „gut aufgestellt\". Liste einfach sachlich "
        f"und warm auf, was ist, und lass die Woche für sich sprechen. Natürlich schreiben, "
        f"nicht steif, keine Floskeln, kein Marketing. Nur die Nachricht(en), sonst nichts."
    )
    return compose_proactive(system, directive, max_tokens=1500,
                             family_id=family["id"], kind="brief")  # a cut-off brief is worse than a long one


def _compose_brief_teaser(family) -> str:
    """ONE sentence for the weekly_update template's {{2}} — concrete but privacy-
    tiered, since it rides in a proactive message: everyday logistics may be named
    (days, activities, first names, delegation wins); anything health-related is
    'Arzttermin' + weekday at most (never U-Untersuchung/vaccines/diagnoses); if in
    doubt, count instead of name. Max 2 concrete items."""
    from .family import get_open_tasks
    from .gcal import upcoming_events
    if not [t for t in get_open_tasks(family["id"]) if not t.get("recur")] \
            and not upcoming_events(family["id"], days=7):
        return "Ruhige Woche — alles im grünen Bereich."   # no model → nothing to invent
    directive = (
        "Schreib EINEN kurzen Satz (max ~20 Wörter, kein Gruß, keine Anrede) als "
        "Vorschau auf den Wochenüberblick dieser Familie — das Konkreteste zuerst. "
        "NUR Dinge, die in deinem Kontext als Aufgabe oder Kalendereintrag stehen — "
        "erfinde KEINE Termine; die U-Untersuchungs-Angabe bei den Kindern ist ein "
        "Hinweis, KEIN vereinbarter Arzttermin und gehört nicht in die Vorschau. "
        "Regeln: Alltagslogistik darfst du beim Namen nennen (Tage, Aktivitäten, "
        "Vornamen, was der Partner erledigt hat). Alles Medizinische nur als "
        "'Arzttermin' + Wochentag — NIE Untersuchungs- oder Impfnamen. Höchstens 2 "
        "konkrete Punkte; wenn nichts Konkretes taugt, zähle ('3 Termine, 1 offene "
        "Sache'). Ist die Woche leer: 'Ruhige Woche — alles im grünen Bereich.' "
        "Nur der Satz, sonst nichts."
    )
    return compose_proactive(build_system_prompt(family), directive, max_tokens=120,
                             family_id=family["id"], kind="brief_teaser").strip()


def _send_brief(family, send_to, send_template=None):
    """Deliver the brief — window-aware. Inside the manager's 24h window the full
    composed brief goes out free-form. OUTSIDE it, WhatsApp only allows a template:
    the weekly_update card (teaser + one-tap magic link into the web app) carries it."""
    from .whatsapp import IS_360
    freq = family.get("email_frequency") or "weekly"
    days = BRIEF_INTERVAL_DAYS.get(freq, 7)

    if IS_360 and send_template and not manager_in_window(family["id"]):
        # weekly_update template: personalized teaser + one-tap magic link into the
        # web app (the full brief lives there — thin notification, detail on the EU
        # surface). Teaser follows the privacy tiers; token = fresh login.
        from .webauth import mint_token
        teaser = _compose_brief_teaser(family)
        token = mint_token(family["id"])
        sent_ok = send_template(family["manager_phone"], "weekly_update",
                                body_params=[family["manager_name"], teaser],
                                button_url_param=token)
        if not sent_ok:
            execute(f"update families set next_brief_at = now() + interval '{RETRY_HOURS} hours' "
                    f"where id=%s", (family["id"],))
            return None  # template refused → retry later
        execute(f"update families set next_brief_at = now() + interval '{days} days' "
                f"where id=%s", (family["id"],))
        save_message(family["id"], "assistant",
                     f"Wochenüberblick-Karte geschickt: {teaser}", party="manager")
        log_event(family["id"], "brief_sent")
        return {"to": "manager", "kind": "brief_card", "text": teaser}

    msg = compose_brief(family)
    sent_ok = send_to(family["manager_phone"], msg)
    if not sent_ok:
        execute(f"update families set next_brief_at = now() + interval '{RETRY_HOURS} hours' "
                f"where id=%s", (family["id"],))
        return None
    save_message(family["id"], "assistant", msg, party="manager")
    if (family.get("mail_suggestion_mode") or "normal") != "off":
        _mark_offered(family["id"])   # the brief listed pending suggestions → SHOWN
    # Schedule the next one from now (simple + loop-safe). A precise Sunday-morning
    # anchor can come later when onboarding sets the cadence.
    execute(
        f"update families set brief_pending = false, "
        f"next_brief_at = now() + interval '{days} days' where id=%s",
        (family["id"],),
    )
    log_event(family["id"], "brief_sent")
    return {"to": "manager", "kind": "brief", "text": msg}


def _deliver_manager(family, text, send_to, send_template=None) -> bool:
    """Window-aware free-form delivery to the manager; outside the 24h window fall
    back to the reminder_manager template (params: name, the gist). Used by the
    overdue check-in; returns False when nothing could go out (caller retries)."""
    from .whatsapp import IS_360
    if IS_360 and send_template and not manager_in_window(family["id"]):
        gist = "ein paar offene Sachen — kurz checken, was davon erledigt ist"
        return bool(send_template(family["manager_phone"], "reminder_manager",
                                  [family["manager_name"], gist]))
    return bool(send_to(family["manager_phone"], text))


_MEDICAL_HINTS = ("u-unters", "u1", "u2", "u3", "u4", "u5", "u6", "u7", "u8", "u9",
                  "j1", "j2", "impf", "arzt", "ärzt", "kinderarzt", "zahnarzt",
                  "logopäd", "ergo", "therap", "untersuchung", "praxis", "rezept",
                  "medikament", "attest")


def _safe_title(title: str) -> str:
    """Privacy guard for template params (they ride in proactive messages): a task
    title with medical flavour becomes the generic slot; benign logistics pass."""
    low = (title or "").lower()
    if any(h in low for h in _MEDICAL_HINTS):
        return "der Termin, den du dir notiert hast"
    return title


def _is_dateonly(due) -> bool:
    """A due at exactly 00:00 Berlin is a date-only wish ("Freitag") — not a timed
    event. It gets the day-before reminder but never a "3h before midnight" stage."""
    from zoneinfo import ZoneInfo
    local = due.astimezone(ZoneInfo("Europe/Berlin"))
    return local.hour == 0 and local.minute == 0


def _when_clause(task) -> str:
    """The due time AND the gap from now, computed in code — "in eineinhalb Stunden"
    for a 3.5h gap (Lea, 2026-09-15) was the model doing arithmetic. The directive
    tells it to use these words verbatim and never compute a relative time itself."""
    due = task.get("due")
    if not due:
        return ""
    from datetime import datetime, timezone
    if _is_dateonly(due):
        # A date-only due ("Gitarre morgen") is a DAY, not midnight: the 19:00 reminder
        # said "in etwa 5 Stunden" because it counted to 00:00 (Sarah, 2026-09-16).
        from zoneinfo import ZoneInfo
        berlin = ZoneInfo("Europe/Berlin")
        days = (due.astimezone(berlin).date() - datetime.now(berlin).date()).days
        rel = ("heute" if days == 0 else "morgen" if days == 1 else
               "übermorgen" if days == 2 else f"in {days} Tagen" if days > 2 else
               "gestern" if days == -1 else f"vor {-days} Tagen")
        return (f" (Termin: {fmt_berlin(due, with_time=False)} — das ist {rel}; es gibt "
                f"KEINE Uhrzeit dazu — nenne nur den Tag GENAU so, keine Stunden, "
                f"rechne nichts selbst um)")
    mins = int((due - datetime.now(timezone.utc)).total_seconds() // 60)
    if mins < -60:
        rel = "der Termin ist schon vorbei"
    elif mins < 0:
        rel = "gerade eben"
    elif mins < 60:
        rel = f"in {mins} Minuten"
    elif mins < 3 * 60:
        h, m = divmod(round(mins / 15) * 15, 60)     # quarter-hour precision
        rel = (f"in {h} Stunden" if h else "") + (f" und {m} Minuten" if h and m else f"in {m} Minuten" if m else "")
        rel = rel.replace("in 1 Stunden", "in einer Stunde")
    elif mins < 24 * 60:
        h = round(mins / 60)                         # "in 15 Stunden", not "14 Stunden und 59 Minuten"
        rel = f"in etwa {h} Stunden"
    elif mins < 48 * 60:
        rel = "morgen"
    else:
        rel = f"in {mins // (24 * 60)} Tagen"
    return (f" (Termin: {fmt_berlin(due)} — das ist {rel}; nenne Uhrzeit und Abstand "
            f"GENAU so, rechne nichts selbst um)")


def next_cadence_slot(cadence: str, after=None):
    """Next occurrence of an opt-in chase rhythm 'mon,thu@09:00' in Europe/Berlin,
    strictly after `after` (default now). Returns an aware UTC datetime."""
    from datetime import datetime, timedelta, timezone
    from zoneinfo import ZoneInfo
    berlin = ZoneInfo("Europe/Berlin")
    days_part, _, time_part = cadence.partition("@")
    wd = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
    days = sorted(wd[d] for d in days_part.split(",") if d in wd)
    hh, mm = (int(x) for x in (time_part or "09:00").split(":"))
    now_l = (after or datetime.now(timezone.utc)).astimezone(berlin)
    for delta in range(0, 8):
        cand = (now_l + timedelta(days=delta)).replace(hour=hh, minute=mm, second=0, microsecond=0)
        if cand.weekday() in days and cand > now_l:
            return cand.astimezone(timezone.utc)
    return None


def describe_cadence(cadence: str) -> str:
    """'mon,thu@09:00' → 'montags und donnerstags um 9:00' (for tool results / prompts)."""
    de = {"mon": "montags", "tue": "dienstags", "wed": "mittwochs", "thu": "donnerstags",
          "fri": "freitags", "sat": "samstags", "sun": "sonntags"}
    days_part, _, time_part = cadence.partition("@")
    names = [de[d] for d in days_part.split(",") if d in de]
    days = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " und " + names[-1]
    hh, mm = (time_part or "09:00").split(":")
    return f"{days} um {int(hh)}:{mm}"


def _stage2_for(task):
    """The '~3h before the event' second reminder stage, or None. Shared by the
    manager- and partner-reminder re-arm sites. Two guards: date-only dues get no
    stage 2 at all (midnight math), and a stage that would land in the NIGHT
    (21:00–06:30 Berlin) is clamped forward to 06:30 — an early-morning due like
    05:00 used to schedule a 02:00 ping (Sarah's Sportzeug, 2026-09-07)."""
    from datetime import datetime, timezone, timedelta
    from zoneinfo import ZoneInfo
    if not task.get("due") or _is_dateonly(task["due"]):
        return None
    stage2 = task["due"] - timedelta(hours=3)
    berlin = ZoneInfo("Europe/Berlin")
    local = stage2.astimezone(berlin)
    if local.hour >= 21:
        local = (local + timedelta(days=1)).replace(hour=6, minute=30, second=0, microsecond=0)
    elif local.hour < 6 or (local.hour == 6 and local.minute < 30):
        local = local.replace(hour=6, minute=30, second=0, microsecond=0)
    stage2 = local.astimezone(timezone.utc)
    if stage2 >= task["due"]:
        return None  # clamping pushed past the event — better no second ping than a late one
    now_utc = datetime.now(timezone.utc)
    # The second ping only earns its place when it is clearly LATER than the first:
    # a same-morning 09:00 reminder followed by the 3h-before ping at 10:00 told Nina
    # the same thing twice within the hour (2026-09-19).
    if stage2 > now_utc and task.get("remind_at") and stage2 > task["remind_at"] + timedelta(hours=3):
        return stage2
    return None


def _next_recur(recur: str, from_dt=None):
    """Advance a recurrence to its next run, SAME local clock time (Europe/Berlin, so
    '7 Uhr' survives DST). Grammar: daily | weekly:<mon..sun> | monthly:<1..28>,
    each with an optional '@HH:MM' anchor (e.g. 'daily@07:00'). WITHOUT the anchor
    the clock time is inherited from from_dt — which drifts when a failed send was
    retried (+RETRY_HOURS); the anchor pins it, so a payment/provider outage can
    delay today's run but never move tomorrow's."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Europe/Berlin")
    anchor = None
    if "@" in recur:
        recur, hhmm = recur.split("@", 1)
        try:
            h, m = hhmm.split(":")
            anchor = (int(h), int(m))
        except ValueError:
            anchor = None  # malformed anchor: behave like the plain form
    base = (from_dt or datetime.now(tz)).astimezone(tz)
    if anchor:
        base = base.replace(hour=anchor[0], minute=anchor[1], second=0, microsecond=0)
    now = datetime.now(tz)

    def _step(b):
        if recur.startswith("weekly:"):
            wd = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"].index(recur.split(":", 1)[1])
            return b + timedelta(days=(wd - b.weekday() - 1) % 7 + 1)
        if recur.startswith("monthly:"):
            dom = int(recur.split(":", 1)[1])
            y, m = (b.year + (b.month // 12), b.month % 12 + 1)
            return b.replace(year=y, month=m, day=dom)
        return b + timedelta(days=1)  # daily / unknown -> never stall

    nxt = _step(base)
    while nxt <= now:  # stale base (downtime, retry offsets): skip missed runs, never spam
        nxt = _step(nxt)
    return nxt


def _now_de() -> str:
    from datetime import datetime
    from zoneinfo import ZoneInfo
    d = datetime.now(ZoneInfo("Europe/Berlin"))
    wd = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"][d.weekday()]
    return f"{wd}, {d:%H:%M} Uhr"


def _remind_manager(family, task, send_to, send_template=None, together=()):
    """Reminder/routine delivery to the manager. One-off: send once, clear remind_at.
    `together` = further one-off reminders of hers due on the same tick: ONE message
    (a composed lead + a code-rendered line per item), every task re-armed as usual.
    RECURRING (task.recur set): the BRAIN decides what the routine means — a standing
    'Morgen-Update' composes a fresh day/week overview from full context; a weekly
    'Schwimmbeutel' routine composes a one-line reminder. Afterwards remind_at is
    ADVANCED per the recurrence instead of cleared. Outside her 24h window the
    reminder_manager template is the carrier (safe title), retry on failure."""
    from .whatsapp import IS_360
    recur = task.get("recur")
    saved = False   # the daily-update path saves its own turn (needs the row id)
    if recur and not fetch_one(
            "select 1 from messages where family_id=%s and role='user' limit 1", (family["id"],)):
        # Never wrote a single message (signed up, never tapped the deep link): NO
        # routine cards. The one signup nudge (run_signup_nudges) is the only outreach
        # a silent signup gets — daily template cards into a number that never talked to
        # us are a Meta abuse signal and, for a mistyped number, a stranger's spam.
        # Found 2026-09-14: family "l" (typo number) got two update cards. Keeps
        # advancing so the routine starts the day after her first message.
        nxt = _next_recur(recur, task["remind_at"])
        execute("update tasks set remind_at=%s, updated_at=now() where id=%s", (nxt, task["id"]))
        log_event(family["id"], "routine_skipped_never_wrote")
        return None
    if recur and not fetch_one(
            f"select 1 from messages where family_id=%s and role='user' and party='manager' "
            f"and created_at > now() - interval '{SILENT_CARD_PAUSE_DAYS} days' limit 1", (family["id"],)):
        # Silent for weeks: keep the routine alive but don't send. The moment she writes
        # again the guard clears and the next slot fires as usual.
        nxt = _next_recur(recur, task["remind_at"])
        execute("update tasks set remind_at=%s, updated_at=now() where id=%s", (nxt, task["id"]))
        log_event(family["id"], "routine_skipped_silent")
        return None
    if recur and _recent_manager_update(family["id"], kinds=("brief_sent",)):
        # the weekly brief just covered this update moment — advancing without a
        # second, near-identical message. (Mirror of the brief-side fold.)
        nxt = _next_recur(recur, task["remind_at"])
        execute("update tasks set remind_at=%s, updated_at=now() where id=%s", (nxt, task["id"]))
        log_event(family["id"], "routine_merged_into_brief")
        return None
    if IS_360 and send_template and not manager_in_window(family["id"]):
        if recur:
            # A routine's content outside the window: the update CARD (teaser + one-tap
            # magic link) — the real overview lives in the web app. Far better UX than
            # a reminder ABOUT the update.
            # TAPER (2026-07-22, after the SCRIPTED_BM strike): identical daily cards
            # into silence are exactly what Meta's classifier flags — and what taught
            # Eva "ignorierbar". If NOTHING changed since the last card and she
            # hasn't reacted (out-of-window already means no reply), skip weekdays and
            # send ONE Sunday week-ahead card instead. Any reply revives the daily
            # rhythm automatically (in-window → free-form path).
            from datetime import datetime
            from zoneinfo import ZoneInfo
            from .webauth import mint_token
            fp = _card_fingerprint(family["id"])
            unchanged = fp == (family.get("last_card_fp") or "")
            is_sunday = datetime.now(ZoneInfo("Europe/Berlin")).weekday() == 6
            if unchanged and not is_sunday:
                nxt = _next_recur(recur, task["remind_at"])
                execute("update tasks set remind_at=%s, updated_at=now() where id=%s",
                        (nxt, task["id"]))
                log_event(family["id"], "routine_card_skipped_unchanged")
                return None
            if unchanged and is_sunday:
                # week-ahead flavor on the weekly card — "hey, das ist deine Woche"
                teaser = _compose_brief_teaser(family)
                sent_ok = send_template(family["manager_phone"], "weekly_update",
                                        body_params=[family["manager_name"], teaser],
                                        button_url_param=mint_token(family["id"]))
            else:
                teaser = _compose_brief_teaser(family)
                # daily_update is the right-worded card for a daily routine; until it's
                # approved at Meta the weekly_update card is the working fallback.
                sent_ok = send_template(family["manager_phone"], "daily_update",
                                        body_params=[family["manager_name"], teaser],
                                        button_url_param=mint_token(family["id"]))
                if not sent_ok:
                    sent_ok = send_template(family["manager_phone"], "weekly_update",
                                            body_params=[family["manager_name"], teaser],
                                            button_url_param=mint_token(family["id"]))
            if sent_ok:
                execute("update families set last_card_fp=%s where id=%s",
                        (fp, family["id"]))
            msg = f"Update-Karte (Routine): {teaser}"
        else:
            titles = " · ".join(_safe_title(t["title"]) for t in (task, *together))
            sent_ok = send_template(family["manager_phone"], "reminder_manager",
                                    [family["manager_name"], titles])
            msg = f"Erinnerung an {family['manager_name']}: „{titles}“ (Vorlage)"
    else:
        system = build_system_prompt(family)
        if recur:
            mail_line = ""
            if (family.get("mail_suggestion_mode") or "normal") == "normal":
                pending = pending_gmail_lines(family["id"])
                if pending:
                    mail_line = (f" Außerdem warten Vorschläge aus ihren E-Mails auf ein "
                                 f"kurzes Ja: {pending} — bau sie als EINE Zeile ins Update "
                                 f"ein (noch nicht eingetragen, ein Ja reicht).")
            daily = str(recur).startswith("daily")
            daily_blocks = []
            if daily:
                # The three list PRODUCTS are rendered by code and follow the lead as
                # their own messages (src/blocks.py) — the brain writes only the lead.
                from . import blocks as _blocks
                for kind in ("reminders", "delegations", "shopping"):
                    if kind == "delegations" and not family.get("partner_phone"):
                        continue
                    # the daily cut of her list: overdue / today / tomorrow / hand-offs,
                    # the backlog only as a count — the full list on "was ist offen?"
                    text, ids = _blocks.render(kind, family, party="manager",
                                               compact=(kind == "reminders"))
                    if kind != "reminders" and not ids.get("all"):
                        continue   # an empty Abgegeben/Einkaufsliste adds nothing
                    daily_blocks.append((kind, text, ids))
                mail_line += (" Die Listen (Deine Liste 📋, Abgegeben 🤝, Einkaufsliste 🛒) hängt "
                              "das System als eigene Nachrichten direkt unter dein Update — "
                              "zähle also KEINE Aufgaben, Einkäufe oder abgegebenen Dinge auf "
                              "und schreib keine Liste. Dein Teil ist nur der Einstieg: 2–4 "
                              "Sätze, was heute/morgen zählt (Kalendertermine darfst du nennen), "
                              "Erledigtes kurz würdigen, Überfälliges nicht aufzählen — das "
                              "steht in der Liste darunter.")
            overdue_asks = _overdue_closables(family["id"])
            if overdue_asks and not daily:
                titles = "; ".join(f"„{t['title']}“ (war fällig {fmt_berlin(t['due'], with_time=False)})"
                                   for t in overdue_asks)
                mail_line += (f" Noch offen von vorher: {titles} — bau dafür EINE kurze "
                              f"Aufräum-Zeile ins Update ein (erledigt oder stehen "
                              f"lassen? kurzes Ja räumt auf), kein Vorwurf, keine "
                              f"eigene Nachricht.")
            # The routine's own context is its spec (format, content blocks) — it must
            # reach the brain or e.g. the Tagesabschluss bullet format is ignored.
            spec = f" So ist sie definiert: {task['context']}" if task.get("context") else ""
            solo = ("" if family.get("partner_phone") else
                    " Diese Familie hat KEIN Teammitglied: kein Block „Delegiert“, keine "
                    "Formulierungen wie „ihr beide“ oder „abgeben“ — nur ihre Liste.")
            directive = (
                f"Die feste Routine „{task['title']}“ von {family['manager_name']} ist "
                f"jetzt fällig ({_now_de()}).{spec}{solo} Nenne NUR, was in deinem Kontext "
                f"als Aufgabe oder Kalendereintrag steht (keine erfundenen Termine; die "
                f"U-Untersuchungs-Angabe ist ein Hinweis, kein Termin). Jeder Punkt erscheint nur EINMAL "
                f"(nie in zwei Blöcken); eigene Notizen des Partners heißen „hat sich "
                f"notiert“, nie „delegiert“. Überleg selbst, was diese Routine IST und "
                f"schreib genau das: ein Tages-/Wochen-Update heißt ein frischer, kurzer "
                f"Überblick aus allem, was du über die Familie weißt (Aufgaben, Termine, "
                f"Kalender — was heute/diese Woche zählt, Erledigtes kurz würdigen); eine "
                f"Erinnerungs-Routine heißt EIN warmer Satz.{mail_line} Keine "
                f"Meta-Erklärungen, nur die Nachricht."
            )
            msg = compose_proactive(system, directive, max_tokens=700,
                                    family_id=family["id"], kind="routine")
        elif together:
            # Several of her reminders at once: the brain writes ONE warm lead sentence,
            # the items follow as code-rendered lines (never the model's list).
            from . import blocks as _blocks
            items = "; ".join(f"„{t['title']}“{_when_clause(t)}" for t in (task, *together))
            directive = (
                f"Es ist Zeit, {family['manager_name']} an mehrere Dinge zu erinnern, die "
                f"sie sich vorgemerkt hat — alle auf einmal: {items}. Schreib EINEN kurzen, "
                f"warmen Einstiegssatz in deiner Stimme (die Punkte selbst hängt das System "
                f"als Liste darunter — zähle sie NICHT auf, nenne keine Titel). Nur dieser "
                f"eine Satz, sonst nichts."
            )
            lead = compose_proactive(system, directive, family_id=family["id"], kind="reminder")
            lines = "\n".join(
                f"– {_blocks._clean_title(t['title'])}"
                + (f" · {_blocks._fmt(t['due'], with_time=not _is_dateonly(t['due']))}" if t.get("due") else "")
                for t in (task, *together))
            msg = f"{lead.strip()}\n\n{lines}"
        else:
            mail_line = ""
            directive = (
                f"Es ist Zeit, {family['manager_name']} an etwas zu erinnern, das sie sich "
                f"vorgemerkt hat: „{task['title']}“{_when_clause(task)}. Schreib eine kurze, "
                f"warme Erinnerung in deiner Stimme — nur die Nachricht, sonst nichts."
            )
            msg = compose_proactive(system, directive, family_id=family["id"], kind="reminder")

        daily = bool(recur) and str(recur).startswith("daily")
        sent_ok = send_to(family["manager_phone"], msg)
        if sent_ok and daily:
            # Remember THIS update's turn (its text is what gets read aloud) and
            # close any voice session from an earlier update: a new day starts in
            # text. Then ask — as a SEPARATE message, so a 👍 can only mean this.
            from .voice import voice_out_available
            from .messages_copy import VOICE_ASK_LINE
            from . import whatsapp as _wa
            from . import blocks as _blocks
            row_id = save_message(family["id"], "assistant", msg, party="manager")
            saved = True
            for kind, text, ids in daily_blocks:
                if send_to(family["manager_phone"], text):
                    b_row = save_message(family["id"], "assistant", text, party="manager")
                    _blocks.record_sent(family["id"], "manager", kind, ids, b_row, _wa.last_sent_id)
                    msg += "\n\n" + text   # the returned update text keeps the lists
            execute("update families set last_update_row_id=%s, last_update_at=now(), "
                    "voice_until=null, voice_ask_msg_id=null, voice_ask_row_id=null "
                    "where id=%s", (row_id, family["id"]))
            if (voice_out_available() and _voice_ask_allowed(family["id"], "manager")
                    and send_to(family["manager_phone"], VOICE_ASK_LINE)):
                ask_row = save_message(family["id"], "assistant", VOICE_ASK_LINE, party="manager")
                execute("update families set voice_ask_msg_id=%s, voice_ask_row_id=%s, "
                        "voice_ask_count=voice_ask_count+1, voice_ask_last_at=now() "
                        "where id=%s", (_wa.last_sent_id, ask_row, family["id"]))
                log_event(family["id"], "voice_ask_sent")
    if not sent_ok:
        for t in (task, *together):
            execute(f"update tasks set remind_at = now() + interval '{RETRY_HOURS} hours', "
                    f"updated_at=now() where id=%s", (t["id"],))
        return None  # late beats lost — retry instead of dropping the reminder
    if not saved:
        save_message(family["id"], "assistant", msg, party="manager")
    if recur and not (IS_360 and send_template and not manager_in_window(family["id"])):
        # the composed update carried the pending mail suggestions → they were SHOWN
        if (family.get("mail_suggestion_mode") or "normal") == "normal":
            _mark_offered(family["id"])
        # ... and the overdue aufräum-line was shown → counts as a check-in (the
        # card path deliberately doesn't stamp: the ask wasn't actually posed).
        for t in _overdue_closables(family["id"]):
            execute("update tasks set overdue_checkins=overdue_checkins+1, "
                    "last_checkin_at=now(), updated_at=now() where id=%s", (t["id"],))
    if recur:
        nxt = _next_recur(recur, task["remind_at"])
        execute("update tasks set remind_at=%s, updated_at=now() where id=%s",
                (nxt, task["id"]))
    else:
        # Two-stage event reminders (Petra interview 2026-07-26: "am Tag vorher UND
        # nochmal ein paar Stunden vorher, sonst hab ich's schon wieder vergessen"):
        # after the day-before reminder, re-arm once at ~3h before the event
        # (night-clamped — see _stage2_for). Every bundled task gets its own re-arm.
        for t in (task, *together):
            execute("update tasks set remind_at=%s, updated_at=now() where id=%s",
                    (_stage2_for(t), t["id"]))
    for t in ((task, *together) if not recur else ()):
        if t.get("remind_partner_too") and family.get("partner_phone") \
                and not family.get("partner_opt_out_at"):
            # "Erinnere uns beide": the partner gets a copy of every reminder stage.
            # Best-effort — a partner-side failure must never lose the manager's re-arm
            # (already written above) or her already-sent message.
            try:
                _send_partner_copy(family, t, send_to, send_template)
            except Exception as e:
                log_event(family["id"], f"partner_copy_failed:{type(e).__name__}")
    log_event(family["id"], "routine_sent" if recur else "reminder_sent")
    if together:
        log_event(family["id"], f"reminders_bundled:{1 + len(together)}")
    return {"to": "manager", "kind": "routine" if recur else "reminder", "text": msg}


def _send_partner_copy(family, task, send_to, send_template=None):
    """Deliver the partner's copy of a both-parents reminder (tasks.remind_partner_too).
    Window-aware like every partner send: out of his 24h window → neutral template."""
    from .whatsapp import IS_360
    partner = family.get("partner_name") or "du"
    if IS_360 and send_template and not partner_in_window(family["id"]):
        sent_ok = send_template(family["partner_phone"], "reminder_manager",
                                [partner, _safe_title(task["title"])])
        msg = f"Erinnerung an {partner}: „{task['title']}“ (Vorlage)"
    else:
        # Deterministic, not composed: attribution + task + its full context, nothing
        # invented (2026-09-07: a composed copy fabricated "um 09:30 musst du
        # startklar sein"). Same facts the manager's own reminder is based on.
        ctx = f"\n{task['context']}" if task.get("context") else ""
        msg = f"Erinnerung von {family['manager_name']}: {task['title']}{ctx}"
        sent_ok = send_to(family["partner_phone"], msg)
    if sent_ok:
        save_message(family["id"], "assistant", msg, party="partner")
        log_event(family["id"], "partner_copy_sent")


def _send_manager_copy(family, task, send_to, send_template=None):
    """Manager's copy of a both-parents reminder the PARTNER set up. Deterministic
    text, window-aware (out of her window → reminder_manager template)."""
    from .whatsapp import IS_360
    partner = family.get("partner_name") or "dein Partner"
    if IS_360 and send_template and not manager_in_window(family["id"]):
        sent_ok = send_template(family["manager_phone"], "reminder_manager",
                                [family["manager_name"], _safe_title(task["title"])])
        msg = f"Erinnerung an {family['manager_name']}: „{task['title']}“ (Vorlage)"
    else:
        ctx = f"\n{task['context']}" if task.get("context") else ""
        msg = f"Erinnerung von {partner}: {task['title']}{ctx}"
        sent_ok = send_to(family["manager_phone"], msg)
    if sent_ok:
        save_message(family["id"], "assistant", msg, party="manager")
        log_event(family["id"], "manager_copy_sent")


def _remind_partner(family, task, send_to, send_template=None):
    """Deliver the partner's own reminder to the partner. One-shot with the same
    two-stage re-arm as manager reminders (day-before fire re-arms at ~3h before
    due). Out of his window → remindermanager template as neutral carrier."""
    from .whatsapp import IS_360
    partner = family.get("partner_name") or "du"
    from . import whatsapp as _wa
    if IS_360 and send_template and not partner_in_window(family["id"]):
        sent_ok = send_template(family["partner_phone"], "reminder_manager",
                                [partner, _safe_title(task["title"])])
        sent_id = _wa.last_sent_id
        msg = f"Erinnerung an {partner}: „{task['title']}“ (Vorlage)"
    else:
        directive = (
            f"{partner} hat sich selbst eine Erinnerung notiert: „{task['title']}“"
            + (f" (Termin: {fmt_berlin(task['due'])})" if task.get("due") else "")
            + ". Erinnere ihn jetzt freundlich und KURZ daran — sein eigener Merkzettel, "
              "keine Aufgabe von jemandem. Nur die Nachricht, sonst nichts."
        )
        msg = compose_proactive(build_partner_prompt(family), directive,
                                family_id=family["id"], kind="partner_reminder")
        sent_ok = send_to(family["partner_phone"], msg)
        sent_id = _wa.last_sent_id
    if not sent_ok:
        execute(f"update tasks set remind_at = now() + interval '{RETRY_HOURS} hours', "
                f"updated_at=now() where id=%s", (task["id"],))
        return None
    row_id = save_message(family["id"], "assistant", msg, party="partner")
    if task.get("remind_partner_too"):
        # "uns beide" on his own note → the manager gets a copy (Tim's Play-Date
        # reminder, 2026-09-18: Luca promised both, only he was on the list).
        try:
            _send_manager_copy(family, task, send_to, send_template)
        except Exception as e:
            log.error("manager copy failed: %s", type(e).__name__)
    nxt = _stage2_for(task)
    if nxt is None:
        # FINAL delivery of his own note (no later stage): a 👍 that answers it — a
        # reaction on it, or typed while it is Luca's last line — closes the note
        # quietly ("Abgehakt ✓"), the behaviour he is used to. A day-before heads-up
        # with a stage still to come is NOT stamped: a 👍 there is "got it", and the
        # ~3h reminder must still fire. (A wrong close here pings nobody.)
        _stamp_nudge_id(task["id"], row_id, sent_id)
    execute("update tasks set remind_at=%s, updated_at=now() where id=%s", (nxt, task["id"]))
    log_event(family["id"], "partner_reminder_sent")
    return {"to": "partner", "kind": "partner_reminder", "text": msg}


def _chase_on_cadence(family, task, send_to, send_template=None):
    from .whatsapp import IS_360
    from . import whatsapp as _wa
    partner = family.get("partner_name") or "dein Partner"
    cad = task["chase_cadence"]
    if IS_360 and send_template and not partner_in_window(family["id"]):
        sent_ok = send_template(family["partner_phone"], "chase_partner",
                                [family.get("partner_name") or "du", task["title"]])
        sent_id = _wa.last_sent_id
        msg = f"Erinnerung an {partner}: „{task['title']}“ — schon erledigt? (Vorlage)"
    else:
        directive = (
            f"{family['manager_name']} hat sich gewünscht, dass du {partner} "
            f"{describe_cadence(cad)} an „{task['title']}“ erinnerst. Kurze, freundliche "
            f"Erinnerung, frag nach dem Stand — kein Druck, kein Nörgeln, kein "
            f"Countdown. Nur die Nachricht, sonst nichts."
        )
        msg = compose_proactive(build_partner_prompt(family), directive, model=CLAUDE_MODEL_LIGHT,
                                family_id=family["id"], kind="chase")
        sent_ok = send_to(family["partner_phone"], msg)
        sent_id = _wa.last_sent_id
    if not sent_ok:
        execute(f"update tasks set remind_at = now() + interval '{RETRY_HOURS} hours', "
                f"updated_at=now() where id=%s", (task["id"],))
        return None
    row_id = save_message(family["id"], "assistant", msg, party="partner")
    _stamp_nudge_id(task["id"], row_id, sent_id)
    execute("update tasks set nudge_count=nudge_count+1, status='chasing', remind_at=%s, "
            "updated_at=now() where id=%s", (next_cadence_slot(cad), task["id"]))
    log_event(family["id"], "task_chased")
    return {"to": "partner", "kind": "chase", "text": msg}


def _stamp_nudge_id(task_id, row_id, sent_id):
    """Remember the message a 👍 may legitimately answer with "done": the "schon
    erledigt?" chase nudge, or the FINAL delivery of the partner's own reminder. Stores
    its messages row (a TYPED 👍 counts only while it is Luca's last line) and its
    provider id (a 👍 REACTION must target it). Never stamped: an event Denk-dran for a
    delegated task, or a day-before heads-up with a later stage (a 👍 there is an ack).
    Provider id is None on Twilio/fixtures; the row id always exists. `sent_id` is
    captured by the caller IMMEDIATELY after its send — whatsapp.last_sent_id is a
    process global that another thread's send can overwrite during a DB round-trip."""
    if sent_id == "accepted":
        sent_id = None   # _send_360_text's placeholder when the response carried no id
    try:
        execute("update tasks set last_nudge_row_id=%s, last_nudge_msg_id=%s where id=%s",
                (row_id, sent_id, task_id))
    except Exception as e:
        # Best-effort: the nudge is already delivered; the state advance that follows
        # must not be lost to a telemetry-grade write (schema drift, DB blip).
        log.warning("nudge stamp failed: %s", type(e).__name__)


def _chase_partner(family, task, send_to, send_template=None):
    """One step of the delegation chase. Walks CHASE_STEPS (partner nudges → a single
    neutral manager heads-up), then keeps a gentle steady partner check-in until the
    task is actually done. It never stops on its own — only mark_task_done ends it."""
    from .whatsapp import IS_360
    from datetime import datetime, timezone, timedelta
    step_idx = task["nudge_count"]
    partner = family.get("partner_name") or "dein Partner"
    escalating = step_idx < len(CHASE_STEPS)
    nudge_row = None   # messages.id of the partner nudge sent in this step, if any
    nudge_sent_id = None   # its provider id, captured right after the send
    from . import whatsapp as _wa
    now = datetime.now(timezone.utc)
    due = task.get("due")
    # A delegated task whose due is still ahead is a HEADS-UP (appointment, event),
    # not a chore in arrears — "schon erledigt?" before the event is nonsense (found
    # live: Jan chased twice about next Sunday's swim). Wait silently and remind
    # ONCE the evening before; the passed-due logic takes over after the event.
    if task.get("chase_cadence"):
        # OPT-IN rhythm the manager named ("montags und donnerstags") — replaces the
        # default ladder AND the park-until-due rule for this task only (Mona, 2026-09-16:
        # five garden chores due in two weeks, she wanted Max nudged twice a week).
        # Friendly status check every slot, never escalating, until it's done or STOP.
        return _chase_on_cadence(family, task, send_to, send_template)
    if due and due > now + timedelta(hours=24):
        target = max(due - timedelta(hours=15), now + timedelta(hours=1))
        execute("update tasks set remind_at=%s, updated_at=now() where id=%s",
                (target, task["id"]))
        return None
    upcoming_event = bool(due and due > now)
    # Has the partner said ANYTHING since this task was handed off? The chase tone —
    # and especially the manager heads-up — must distinguish "acknowledged but not
    # finished" from "ghosted". Claiming er "hat nicht reagiert" when he replied is a
    # factual error and an Anschwärzen-guardrail violation (found in ideation review).
    ack = fetch_one(
        "select 1 as x from messages where family_id=%s and party='partner' "
        "and role='user' and created_at >= %s limit 1",
        (family["id"], task["created_at"]),
    ) is not None

    if escalating and CHASE_STEPS[step_idx]["target"] == "manager":
        # One-time, neutral heads-up to the manager — never a "failure report".
        if IS_360 and send_template and not manager_in_window(family["id"]):
            # Out of her window → reminder_manager as the carrier ({{1}}=name, {{2}}=text).
            info = (f"bei „{task['title']}“ warte ich noch auf eine Antwort von "
                    f"{partner} — sag mir kurz, wie du's lösen willst")
            sent_ok = send_template(family["manager_phone"], "reminder_manager",
                                    [family["manager_name"], info])
            msg = f"Zwischenstand an {family['manager_name']}: „{task['title']}“ (Vorlage)"
        else:
            system = build_system_prompt(family)
            state = (f"{partner} hatte sich zu „{task['title']}\" zwar kurz gemeldet, "
                     f"aber erledigt ist es noch nicht"
                     if ack else
                     f"{partner} hat auf mehrere freundliche Nachfragen zu "
                     f"„{task['title']}\" noch nicht reagiert")
            directive = (
                f"{state}. Gib {family['manager_name']} locker Bescheid — kein "
                f"Anschwärzen, kein Drama, nur der ehrliche Stand. Sag ihr, dass du "
                f"trotzdem freundlich dranbleibst, und frag, ob du einen Termin "
                f"organisieren oder es anders lösen sollst. Schreib's wie ein Mensch, "
                f"kurz und im Fließtext — keine Liste. Nur die Nachricht, sonst nichts."
            )
            msg = compose_proactive(system, directive, family_id=family["id"], kind="escalation")
            sent_ok = send_to(family["manager_phone"], msg)
        if sent_ok:
            save_message(family["id"], "assistant", msg, party="manager")
        kind, to = "escalation", "manager"
    elif IS_360 and send_template and not partner_in_window(family["id"]):
        # Partner is outside WhatsApp's 24h window → a fresh composed nudge can't be
        # delivered; use the approved chase_partner template ({{1}}=partner, {{2}}=task).
        sent_ok = send_template(family["partner_phone"], "chase_partner",
                                [family.get("partner_name") or "du", task["title"]])
        nudge_sent_id = _wa.last_sent_id
        msg = f"Erinnerung an {partner}: „{task['title']}“ — schon erledigt? (Vorlage)"
        if sent_ok:
            nudge_row = save_message(family["id"], "assistant", msg, party="partner")  # thin reference
        kind, to = "chase", "partner"
    else:
        # Partner within window (or sandbox) → a fresh, personalised nudge.
        tone = (CHASE_STEPS[step_idx]["tone"] if escalating
                else "ganz locker — es ist schon eine Weile her; biete Hilfe an, null Druck, null Schuld")
        if ack:
            # He responded at some point — never escalate tone as if ghosted.
            tone = ("er hatte sich schon gemeldet — frag entspannt, ob's inzwischen "
                    "geklappt hat; null Druck, kein 'verbindlicher' werden")
        system = build_partner_prompt(family)
        if upcoming_event:
            directive = (
                f"„{task['title']}“ steht bevor ({fmt_berlin(due)}). Erinnere {partner} "
                f"freundlich mit EINEM kurzen "
                f"Denk-dran — es ist ein Termin, KEINE Frage, ob's schon erledigt ist. "
                f"Nur die Nachricht, sonst nichts."
            )
        else:
            directive = (
                f"Zeit, {partner} freundlich an „{task['title']}\" zu erinnern. Nachfrage "
                f"Nr. {step_idx + 1}, Ton: {tone}. Halte es KURZ, kein Nörgeln, keine "
                f"Schuld. Frag, ob's schon geklappt hat, und bitte um eine kurze Antwort "
                f"(z.B. „ja\" oder „erledigt\") — NICHT um eine Reaktion/ein 👍-Tippen (das "
                f"kommt bei mir nicht an). Nur die Nachricht, sonst nichts."
            )
        msg = compose_proactive(system, directive, model=CLAUDE_MODEL_LIGHT,
                                family_id=family["id"], kind="chase")
        sent_ok = send_to(family["partner_phone"], msg)
        nudge_sent_id = _wa.last_sent_id
        if sent_ok:
            nudge_row = save_message(family["id"], "assistant", msg, party="partner")
        kind, to = "chase", "partner"

    if not sent_ok:
        # Send refused (template in review / provider hiccup) → retry this SAME step
        # later; don't advance the chase as if the nudge had happened.
        execute(f"update tasks set remind_at = now() + interval '{RETRY_HOURS} hours', "
                f"updated_at=now() where id=%s", (task["id"],))
        return None

    if upcoming_event and kind == "chase":
        # The denk-dran for the event went out — nothing more BEFORE it happens.
        # Park the next touch past the due; the passed-due logic owns it from there.
        execute(f"update tasks set remind_at = %s + interval '{CHASE_DUE_GRACE_H} hours', "
                f"updated_at=now() where id=%s", (due, task["id"]))
        log_event(family["id"], "task_chased")
        return {"to": to, "kind": "event_reminder", "text": msg}

    if kind == "chase":
        # Past the event guard above → this nudge really asked "schon erledigt?"
        _stamp_nudge_id(task["id"], nudge_row, nudge_sent_id)

    # Schedule the next step — NEVER stop until the task is actually done.
    next_idx = step_idx + 1
    if next_idx < len(CHASE_STEPS):
        next_at = task["created_at"] + timedelta(days=CHASE_STEPS[next_idx]["day"])
        execute(
            "update tasks set nudge_count=%s, status='chasing', remind_at=%s, updated_at=now() where id=%s",
            (next_idx, next_at, task["id"]),
        )
    else:  # steady phase: gentle recurring partner check-in, on a slow cadence
        execute(
            f"update tasks set nudge_count=%s, status='chasing', "
            f"remind_at = now() + interval '{STEADY_DAYS} days', updated_at=now() where id=%s",
            (next_idx, task["id"]),
        )
    log_event(family["id"], "task_chased" if kind == "chase" else "task_escalated")
    return {"to": to, "kind": kind, "text": msg}


# ---------------------------------------------------------------------------
# Founder daily digest — the test reports itself every morning.
# Deterministic stats (no Claude call): counts only, pseudonymous-safe wording.
# Sent free-form to FOUNDER_PHONE (the founder writes to Luca often enough to
# hold the 24h window; if the send fails we simply try again on the next tick).
# ---------------------------------------------------------------------------

DIGEST_HOUR_BERLIN = 7  # earliest send; the next cron tick after 07:00 delivers


def run_founder_digest(send_to) -> list:
    """Once per Berlin day after DIGEST_HOUR_BERLIN: message FOUNDER_PHONE a compact
    ops readout of the last 24h. Idempotent via a founder_digest_sent event."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from .config import FOUNDER_PHONE

    if not FOUNDER_PHONE:
        return []
    now_berlin = datetime.now(ZoneInfo("Europe/Berlin"))
    if now_berlin.hour < DIGEST_HOUR_BERLIN:
        return []
    already = fetch_one(
        "select 1 from events where type='founder_digest_sent' and "
        "(created_at at time zone 'Europe/Berlin')::date = %s limit 1",
        (now_berlin.date(),))
    if already:
        return []

    counts = {r["type"]: r["n"] for r in fetch_all(
        "select type, count(*) as n from events "
        "where created_at > now() - interval '24 hours' group by type")}
    new_fams = fetch_all(
        "select manager_name, "
        "  (select count(*) from kids k where k.family_id=f.id) as kids, "
        "  (select count(*) from messages m where m.family_id=f.id) as msgs "
        "from families f where f.created_at > now() - interval '24 hours'")
    stalled = fetch_all(
        "select f.manager_name from families f "
        "where f.created_at between now() - interval '72 hours' and now() - interval '4 hours' "
        "and not exists (select 1 from messages m where m.family_id=f.id)")
    wadbg = fetch_all(
        "select type from events where type like 'wadbg:%%' "
        "and created_at > now() - interval '24 hours' order by created_at desc limit 3")

    lines = [f"Luca-Report {now_berlin:%d.%m.}:"]
    if new_fams:
        names = ", ".join(f"{f['manager_name']} ({f['kids']} Kids, {f['msgs']} Msgs)" for f in new_fams)
        lines.append(f"Neu angemeldet: {names}")
    else:
        lines.append("Keine neuen Anmeldungen.")
    act = []
    for label, key in [("Captures", "capture_received"), ("Routinen", "routine_sent"),
                       ("Briefs", "brief_sent"), ("Überblick geöffnet", "app_opened"),
                       ("Delegationen", "task_delegated"), ("Erledigt", "task_completed")]:
        if counts.get(key):
            act.append(f"{counts[key]} {label}")
    lines.append("Aktivität 24h: " + (" · ".join(act) if act else "keine"))
    if stalled:
        lines.append("⚠️ Registriert, aber nie geschrieben: "
                     + ", ".join(f["manager_name"] for f in stalled))
    try:
        act_rows = fetch_all("select manager_name, activated, window_open from activation_status")
        if act_rows:
            n_act = sum(1 for r in act_rows if r["activated"])
            misses = [r["manager_name"] + (" (läuft noch)" if r["window_open"] else "")
                      for r in act_rows if not r["activated"]]
            line = f"Aktiviert (3 Captures + 1 proaktiv / 7 Tage): {n_act}/{len(act_rows)}"
            if misses:
                line += " — offen: " + ", ".join(misses)
            lines.append(line)
    except Exception:
        pass  # a missing view must never sink the digest
    if wadbg:
        lines.append(f"⚠️ {len(wadbg)}+ Sendefehler (wadbg) — Details in der events-Tabelle.")
    braindbg = fetch_all(
        "select type, count(*) as n from events where type like 'agentdbg:%%' "
        "and created_at > now() - interval '24 hours' group by type")
    if braindbg:
        kinds = " · ".join(f"{r['type'].split(':',1)[1]}×{r['n']}" for r in braindbg)
        total = sum(r["n"] for r in braindbg)
        lines.append(f"🚨 {total} fehlgeschlagene Claude-Aufrufe (24h): {kinds} — "
                     f"Nutzer bekamen die Uff-Meldung! API-Guthaben/Status prüfen.")
    # Delivery ground truth (July lesson: API 'accepted' ≠ delivered). Counts from
    # the status webhook; silence-with-sends is the alarm pattern.
    try:
        dh = fetch_one(
            "select count(*) as total, "
            "count(*) filter (where status in ('delivered','read')) as delivered, "
            "count(*) filter (where status='failed') as failed "
            "from outbound_status where updated_at > now() - interval '24 hours'")
        if dh and dh["total"]:
            line = f"Zustellung 24h: {dh['delivered']}/{dh['total']} zugestellt"
            if dh["failed"]:
                line += f" · {dh['failed']} fehlgeschlagen"
            if dh["delivered"] == 0 and dh["total"] >= 3:
                line = "🚨 " + line + " — KEINE Zustellungen trotz Sendungen! Meta-Status prüfen."
            lines.append(line)
    except Exception:
        pass  # a missing table must never sink the digest
    msg = "\n".join(lines)

    if not send_to(FOUNDER_PHONE, msg):
        return []          # window closed / provider error → retry next tick
    log_event(None, "founder_digest_sent")
    return [{"to": "founder", "kind": "digest", "text": msg}]


# ---------------------------------------------------------------------------
# Signup-stall rescue: wizard completed, first WhatsApp message never sent —
# the aha-moment (the intro that knows her kids) sits undelivered. ONE gentle
# template nudge, 24-72h after signup, never repeated. Her reply opens the 24h
# window and triggers the normal first-contact intro by itself.
# ---------------------------------------------------------------------------

def run_signup_nudges(send_template) -> list:
    """One-shot rescue for stalled signups. Out-of-window by definition → template
    only (signup_nudge). Idempotent via a signup_nudge_sent event per family."""
    from .whatsapp import IS_360
    if not (IS_360 and send_template):
        return []
    stalled = fetch_all(
        "select f.* from families f "
        "where f.created_at between now() - interval '72 hours' "
        "                       and now() - interval '24 hours' "
        "and f.paused_at is null "
        "and not exists (select 1 from messages m where m.family_id=f.id and m.role='user') "
        "and not exists (select 1 from events e where e.family_id=f.id "
        "                and e.type='signup_nudge_sent')"
    )
    sent = []
    for family in stalled:
        if send_template(family["manager_phone"], "signup_nudge", [family["manager_name"]]):
            log_event(family["id"], "signup_nudge_sent")
            sent.append({"to": "manager", "kind": "signup_nudge", "text": ""})
        # failure (template still in review) → no event logged, retried next tick
        # until the 72h window closes; after that we let it rest — one nudge max,
        # and a week-old signup nudge would feel like spam, not care.
    return sent


# ---------------------------------------------------------------------------
# Email suggestions — the gmail_sweep created status='suggested' tasks; here we
# OFFER them (batched, in-window, calm) and expire stale ones. Confirmation runs
# through the normal chat + resolve_gmail_suggestions tool, not here.
# ---------------------------------------------------------------------------

SUGGESTION_OFFER_COOLDOWN_H = 20   # re-offer unanswered suggestions at most ~daily
SUGGESTION_EXPIRE_DAYS = 7         # unanswered-but-SEEN suggestions quietly lapse
SUGGESTION_HARD_CAP_DAYS = 14      # absolute ceiling even if never offered (no zombie queue)
BULLETIN_HOURS = 48                # due sooner than this = the ONE legitimate interrupt


def _mark_offered(family_id: str):
    """Stamp every pending suggestion as SHOWN — expiry may only ever eat what she
    actually had a chance to see (delivery guarantee)."""
    execute("update tasks set offered_at=coalesce(offered_at, now()), updated_at=now() "
            "where family_id=%s and source='gmail' and status='suggested'", (family_id,))


def pending_gmail_lines(family_id: str, limit: int = 4) -> str:
    """Due-soonest-first one-liners for anchors (routine/brief) and digests."""
    sugg = fetch_all(
        "select title, due from tasks where family_id=%s and source='gmail' "
        "and status='suggested' order by due nulls last, created_at limit %s",
        (family_id, limit))
    return "; ".join(
        f"„{x['title']}“" + (f" (bis {fmt_berlin(x['due'], with_time=False)})" if x.get("due") else "")
        for x in sugg)


def run_gmail_suggestion_digest(send_to) -> list:
    """Two-speed delivery (Poke pattern), with a delivery guarantee.

    SPEED 1 — bulletin: a suggestion due within BULLETIN_HOURS is the one thing
    allowed to interrupt (in-window, brain-composed, fires once via offered_at).
    SPEED 2 — anchors: families with a daily routine get suggestions as a line in
    that routine (marked offered there); this standalone digest is only the
    FALLBACK for families without an anchor. mail_suggestion_mode gates everything:
    'weekly' = Sunday brief only, 'off' = never proactive (overview/app only).

    Expiry (the guarantee): only suggestions that were actually OFFERED lapse after
    SUGGESTION_EXPIRE_DAYS; a hard cap at SUGGESTION_HARD_CAP_DAYS prevents a
    never-in-window queue from growing forever. Both close as 'expired' — never
    'dropped' — so silence and rejection stay distinguishable forever."""
    from .gmail_sweep import _gmail_dbg

    # housekeeping — expired ≠ dropped, and only after having been seen
    execute("update tasks set status='cancelled', closed_via='expired', updated_at=now() "
            "where source='gmail' and status='suggested' and offered_at is not null "
            f"and offered_at < now() - interval '{SUGGESTION_EXPIRE_DAYS} days'")
    execute("update tasks set status='cancelled', closed_via='expired', updated_at=now() "
            "where source='gmail' and status='suggested' "
            f"and created_at < now() - interval '{SUGGESTION_HARD_CAP_DAYS} days'")
    execute("delete from processed_gmail where created_at < now() - interval '21 days'")

    sent = []
    fams = fetch_all(
        "select distinct t.family_id from tasks t "
        "where t.source='gmail' and t.status='suggested'")
    for row in fams:
        family = fetch_one("select * from families where id=%s", (row["family_id"],))
        if not family or family.get("paused_at"):
            continue
        mode = family.get("mail_suggestion_mode") or "normal"
        if mode == "off":
            _gmail_dbg("digest:skip:mode_off")
            continue
        if not manager_in_window(family["id"]):
            # once per day, not per 15-min tick — ~90 junk rows/day otherwise
            if not fetch_one(
                    "select 1 from events where type like 'gmaildbg:digest:skip:out%%' "
                    "and created_at::date = current_date limit 1"):
                _gmail_dbg("digest:skip:out_of_window")
            continue

        # SPEED 1 — bulletins: due < 48h and never offered → one urgent-ish ping now.
        bulletins = fetch_all(
            f"select * from tasks where family_id=%s and source='gmail' "
            f"and status='suggested' and offered_at is null and due is not null "
            f"and due <= now() + interval '{BULLETIN_HOURS} hours' order by due",
            (family["id"],))
        if bulletins and mode == "normal":
            b = bulletins[0]
            others = f" (und {len(bulletins)-1} weitere)" if len(bulletins) > 1 else ""
            directive = (
                f"In ihren E-Mails steckt etwas ZEITKRITISCHES, das noch nicht eingetragen "
                f"ist: „{b['title']}“ (fällig {fmt_berlin(b['due'], with_time=False)}){others}. "
                f"{'Kontext: ' + b['context'] + '. ' if b.get('context') else ''}"
                f"EINE kurze Nachricht: sag ihr, was ansteht und bis wann, und frag, ob du "
                f"es eintragen sollst — dringlich im Inhalt, ruhig im Ton. Nur die Nachricht."
            )
            msg = compose_proactive(build_system_prompt(family), directive,
                                    family_id=family["id"], kind="gmail_bulletin")
            if send_to(family["manager_phone"], msg):
                save_message(family["id"], "assistant", msg, party="manager")
                execute("update tasks set offered_at=now(), updated_at=now() where id=%s",
                        (b["id"],))
                log_event(family["id"], "gmail_bulletin_sent")
                sent.append({"to": "manager", "kind": "gmail_bulletin", "text": msg})
            continue  # one proactive mail-message per family per tick, always

        # SPEED 2 — anchor families are served by their routine/brief, not here.
        if mode == "weekly":
            _gmail_dbg("digest:skip:mode_weekly")
            continue
        has_daily_anchor = fetch_one(
            "select 1 from tasks where family_id=%s and status='open' "
            "and recur like 'daily%%' limit 1", (family["id"],))
        if has_daily_anchor:
            _gmail_dbg("digest:skip:daily_anchor")
            continue
        if _recent_manager_update(family["id"], hours=SUGGESTION_OFFER_COOLDOWN_H,
                                  kinds=("gmail_suggestions_offered",)):
            _gmail_dbg("digest:skip:cooldown")
            continue

        listed = pending_gmail_lines(family["id"])
        if not listed:
            continue
        n = fetch_one("select count(*) as n from tasks where family_id=%s "
                      "and source='gmail' and status='suggested'", (family["id"],))["n"]
        expiring = fetch_one(
            f"select count(*) as n from tasks where family_id=%s and source='gmail' "
            f"and status='suggested' and offered_at is not null "
            f"and offered_at < now() - interval '{SUGGESTION_EXPIRE_DAYS - 2} days'",
            (family["id"],))["n"]
        exp_note = (f" {expiring} davon verfallen bald, wenn sie nichts sagt — "
                    f"das darfst du EINMAL ehrlich erwähnen, ohne Druck.") if expiring else ""
        directive = (
            f"Beim Durchsehen ihrer E-Mails sind dir {n} Sache(n) aufgefallen, "
            f"die den Familienalltag betreffen: {listed}. Frag sie in EINER kurzen, "
            f"lockeren Nachricht, ob du die eintragen sollst — mach klar, dass du sie "
            f"aus den Mails hast und noch nichts eingetragen ist. Kein Druck, ein "
            f"einfaches Ja reicht ihr.{exp_note} Nur die Nachricht."
        )
        msg = compose_proactive(build_system_prompt(family), directive,
                                family_id=family["id"], kind="gmail_suggest")
        if send_to(family["manager_phone"], msg):
            save_message(family["id"], "assistant", msg, party="manager")
            log_event(family["id"], "gmail_suggestions_offered")
            _mark_offered(family["id"])
            sent.append({"to": "manager", "kind": "gmail_suggest", "text": msg})
    return sent


# ---------------------------------------------------------------------------
# First-day engagement — the ONE supportive gesture near the end of her 24h
# window, for a manager who wrote back once but hasn't actually captured or
# connected anything yet (got no value from the core loop). Value-framed ("get
# it out of your head"), never a needy "still there?". Free-form (still inside
# her window), fires exactly once, then silence until the brief. NOT for the
# never-wrote cohort (signup_nudge covers those) or active/connected families.
# ---------------------------------------------------------------------------

def run_first_day_engagement(send_to) -> list:
    """Catch the wrote-once-then-quiet manager while free-form is still possible."""
    fams = fetch_all(
        "select f.* from families f "
        "where f.created_at > now() - interval '4 days' "
        "and f.paused_at is null "
        # wrote at least once, but has gone quiet for 20-23h (still in the 24h
        # window → free-form legal — but clearly not mid-conversation)
        "and exists (select 1 from messages m where m.family_id=f.id and m.role='user') "
        "and (select max(m.created_at) from messages m "
        "     where m.family_id=f.id and m.role='user') "
        "    between now() - interval '23 hours' and now() - interval '20 hours' "
        # got no value yet: nothing captured, no calendar/mail connected
        "and not exists (select 1 from tasks t where t.family_id=f.id "
        "                and t.status in ('open','suggested','delegated','chasing')) "
        "and not exists (select 1 from google_connections g where g.family_id=f.id) "
        # fire exactly once, ever
        "and not exists (select 1 from events e where e.family_id=f.id "
        "                and e.type='first_day_engagement_sent')"
    )
    sent = []
    for family in fams:
        kids = fetch_all("select name from kids where family_id=%s", (family["id"],))
        kid_hint = (" Falls es hilft, nenn ein Kind beim Namen ("
                    + ", ".join(k["name"] for k in kids) + ")." ) if kids else ""
        directive = (
            f"{family['manager_name']} hat sich heute gemeldet, aber noch nichts "
            f"weitergegeben. Schreib EINE kurze, warme, unterstützende Nachricht — "
            f"kein „bist du noch da?\", keine Floskel. Biete konkret an, ihr etwas "
            f"abzunehmen: woran soll ich dich diese Woche erinnern, oder was soll "
            f"jemand anderes übernehmen — damit du's nicht im Kopf behalten musst. "
            f"Gib EIN konkretes Beispiel (z.B. ein Termin, ein Sportbeutel, eine "
            f"Besorgung).{kid_hint} Kein Druck, ein Stichwort reicht. Nur die Nachricht."
        )
        msg = compose_proactive(build_system_prompt(family), directive,
                                family_id=family["id"], kind="first_day_engage")
        if send_to(family["manager_phone"], msg):
            save_message(family["id"], "assistant", msg, party="manager")
            log_event(family["id"], "first_day_engagement_sent")
            sent.append({"to": "manager", "kind": "first_day_engage", "text": msg})
    return sent


# ============================================================================
# SPRACHNOTIZ — per-update voice session
# ============================================================================
# A 👍 (or "Sprachnotiz") on today's update gets THAT update read aloud and opens a
# short voice conversation about it; the session slides with each voice exchange
# and ends on its own — the next daily update starts in text again.
VOICE_SESSION_MINUTES = 60


def start_voice_session(family: dict, send_to) -> str:
    """Speak the most recent daily update (≤24h old) as a voice note and open the
    voice session. Returns "voice" (sent + session open), "text" (TTS/upload
    failed — an honest one-liner went out instead), or "no_update" (nothing
    recent to read; caller decides what to say). Never re-sends the text update."""
    execute("update families set voice_ask_count=99 where id=%s", (family["id"],))  # used it → no more offers
    from .voice import synthesize, voice_out_available
    from .whatsapp import send_voice_note
    from .messages_copy import VOICE_FALLBACK_TEXT
    if not voice_out_available():
        return "no_update"
    row = None
    if family.get("last_update_row_id"):
        row = fetch_one("select content from messages where id=%s "
                        "and created_at > now() - interval '24 hours'",
                        (family["last_update_row_id"],))
    if not row:
        return "no_update"
    directive = (
        f"Hier ist das Update, das du {family['manager_name']} gerade als Text "
        f"geschickt hast:\n\n{row['content']}\n\nSprich genau dieses Update jetzt als "
        f"Sprachnotiz ein — gleicher Inhalt, nichts Neues, nichts Wichtiges weglassen, "
        f"aber fürs Ohr: fließende kurze Sätze wie in einer Sprachnachricht, keine "
        f"Listen, keine Emojis, keine Links, kein Fettdruck, Zeiten natürlich "
        f"ausgesprochen, maximal ~90 Wörter (unter 45 Sekunden). Den Hinweis auf die "
        f"Sprachnotiz-Funktion selbst weglassen. Nur der gesprochene Text."
    )
    spoken = compose_proactive(build_system_prompt(family), directive, max_tokens=400,
                               family_id=family["id"], kind="voice_update")
    audio = synthesize(spoken)
    if audio and send_voice_note(family["manager_phone"], audio):
        save_message(family["id"], "assistant", spoken, party="manager")
        execute(f"update families set voice_until = now() + interval "
                f"'{VOICE_SESSION_MINUTES} minutes' where id=%s", (family["id"],))
        log_event(family["id"], "voice_update_sent")
        return "voice"
    send_to(family["manager_phone"], VOICE_FALLBACK_TEXT)
    save_message(family["id"], "assistant", VOICE_FALLBACK_TEXT, party="manager")
    return "text"


def _voice_cols(party: str):
    """Column names of the voice session per thread (manager: voice_*, partner:
    partner_voice_*) — one mechanism, two independent sessions."""
    return ("voice_until", "voice_ask_msg_id", "voice_ask_row_id") if party == "manager" \
        else ("partner_voice_until", "partner_voice_ask_msg_id", "partner_voice_ask_row_id")


def extend_voice_session(family_id: str, party: str = "manager"):
    """Each voice exchange keeps the session alive a little longer (sliding)."""
    until, _, _ = _voice_cols(party)
    execute(f"update families set {until} = now() + interval "
            f"'{VOICE_SESSION_MINUTES} minutes' where id=%s", (family_id,))


def voice_session_active(family: dict, party: str = "manager") -> bool:
    from datetime import datetime, timezone
    until = family.get(_voice_cols(party)[0])
    return bool(until) and until > datetime.now(timezone.utc)


# ---- partner side: only ever on request, introduced at the moments it helps ----
PARTNER_VOICE_ASK_COOLDOWN_H = 24
# The Sprachnotiz OFFER is a first-use explainer, not a daily feature ad: at most
# VOICE_ASK_MAX times per person, at least VOICE_ASK_GAP_DAYS apart, and never again
# once they used it. (2026-09-14: it rode along with EVERY daily update — Sarah got it
# six days in a row, nobody ever tapped it → "nervt".) The word "Sprachnotiz" works
# anytime regardless.
VOICE_ASK_MAX = 1      # exactly once per person (Tim, 2026-09-14) — the word "Sprachnotiz" always works
VOICE_ASK_GAP_DAYS = 3


def _voice_ask_allowed(family_id: str, party: str) -> bool:
    if party == "manager":
        row = fetch_one("select voice_ask_count as n, voice_ask_last_at as at from families where id=%s",
                        (family_id,))
    else:
        row = fetch_one("select partner_voice_ask_count as n, partner_voice_ask_at as at "
                        "from families where id=%s", (family_id,))
    if not row or (row["n"] or 0) >= VOICE_ASK_MAX:
        return False
    if row["at"]:
        gap = fetch_one(f"select 1 from families where id=%s and "
                        f"{'voice_ask_last_at' if party == 'manager' else 'partner_voice_ask_at'} "
                        f"> now() - interval '{VOICE_ASK_GAP_DAYS} days'", (family_id,))
        if gap:
            return False
    return True


def maybe_partner_voice_ask(family: dict, send_to) -> bool:
    """Offer the partner a spoken rundown — as a SEPARATE message — right after a
    hand-off landed or he jotted something onto his own list. Free-form, so only
    inside his 24h window; at most once per PARTNER_VOICE_ASK_COOLDOWN_H; never
    after STOP. Re-reads the family row (the caller's copy may be stale)."""
    from .voice import voice_out_available
    from .messages_copy import PARTNER_VOICE_ASK_LINE
    from . import whatsapp as _wa
    fam = fetch_one("select * from families where id=%s", (family["id"],))
    if not (fam and fam.get("partner_phone") and voice_out_available()):
        return False
    if fam.get("partner_opt_out_at") or not partner_in_window(fam["id"]):
        return False
    if not _voice_ask_allowed(fam["id"], "partner"):
        return False
    if not send_to(fam["partner_phone"], PARTNER_VOICE_ASK_LINE):
        return False
    row_id = save_message(fam["id"], "assistant", PARTNER_VOICE_ASK_LINE, party="partner")
    execute("update families set partner_voice_ask_msg_id=%s, partner_voice_ask_row_id=%s, "
            "partner_voice_ask_at=now(), partner_voice_ask_count=partner_voice_ask_count+1 "
            "where id=%s", (_wa.last_sent_id, row_id, fam["id"]))
    log_event(fam["id"], "partner_voice_ask_sent")
    return True


def start_partner_voice_session(family: dict, send_to) -> str:
    """Speak the partner's current list as a voice note and open his voice
    session. Returns "voice" or "text" (honest fallback line sent). Composed from
    the partner prompt, so it can only ever contain HIS items — never the
    manager's list or family details."""
    execute("update families set partner_voice_ask_count=99 where id=%s", (family["id"],))  # used it → no more offers
    from .agent import build_partner_prompt
    from .voice import synthesize, voice_out_available
    from .whatsapp import send_voice_note
    from .messages_copy import PARTNER_VOICE_FALLBACK_TEXT
    if not (voice_out_available() and family.get("partner_phone")):
        return "text"
    partner = family.get("partner_name") or "du"
    directive = (
        f"{partner} möchte seine Liste als Sprachnotiz hören. Sprich sie ein: kurz, was "
        f"gerade bei ihm ansteht — NUR seine Punkte aus der Liste oben, mit Datum wo eins "
        f"dransteht; wenn nichts offen ist, sag das locker. Fürs Ohr: fließende kurze "
        f"Sätze wie in einer Sprachnachricht, keine Listen, keine Emojis, keine Links, "
        f"maximal ~80 Wörter (unter 45 Sekunden). Nur der gesprochene Text."
    )
    spoken = compose_proactive(build_partner_prompt(family), directive, max_tokens=300,
                               family_id=family["id"], kind="voice_update")
    audio = synthesize(spoken)
    if audio and send_voice_note(family["partner_phone"], audio):
        save_message(family["id"], "assistant", spoken, party="partner")
        extend_voice_session(family["id"], "partner")
        log_event(family["id"], "partner_voice_update_sent")
        return "voice"
    send_to(family["partner_phone"], PARTNER_VOICE_FALLBACK_TEXT)
    save_message(family["id"], "assistant", PARTNER_VOICE_FALLBACK_TEXT, party="partner")
    return "text"
