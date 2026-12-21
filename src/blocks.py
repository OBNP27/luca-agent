"""The three in-chat list PRODUCTS — Einkaufsliste, Deine Liste, Abgegeben — rendered
by CODE from the database, never written by the model.

Why: lists the model wrote fresh each turn came out different every time (header or
not, "- " or "✓", items then a trailing sentence) and sometimes did not match the
database. Tim, 2026-10-13: "they need to be more standardized … each should have
a similar look, but should be differentiated enough to know what it is … this
confused people a bit, and that's why they churned."

Shape, shared by all three:
    <icon> *Title*                 ← the icon is the type marker (🛒 📋 🤝)
    (blank)
    *Section*                      ← fixed sections, empty ones dropped
    items
    (blank)
    _footer_                       ← ALWAYS the same per type, same order:
                                      ✅ / 🗑️ / one typed per-item phrase, one per line

The model writes at most one short lead line ABOVE the block and nothing below it.
A reaction (✅ / 🗑️) on the LATEST block of a kind acts on exactly the items that
block listed (sent_blocks.item_ids) — a stray tap on an old block is ignored.
"""
import json
import logging
import re
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

from .db import fetch_all, fetch_one, execute, log_event

log = logging.getLogger("mara")

STALE_DAYS = 7
STALE_TASK_DAYS = 14   # an undated to-do older than this moves to "Länger offen — noch aktuell?"          # a grocery item older than this moves to "Länger drauf — noch aktuell?"
CONFIRM_ALL_MAX = 3     # ✅ on a list with more open items than this asks once before closing all

KINDS = ("shopping", "reminders", "delegations")
_WD = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]
_BERLIN = ZoneInfo("Europe/Berlin")


# ---------------------------------------------------------------------------
# formatting helpers
# ---------------------------------------------------------------------------
def _fmt(dt, with_time: bool = True) -> str:
    """'Mo 2.11., 15:00' — no leading zeros (the prompt-side fmt_berlin keeps them;
    the block is for the human eye)."""
    if dt is None:
        return ""
    local = dt.astimezone(_BERLIN)
    day = f"{_WD[local.weekday()]} {local.day}.{local.month}."
    if not with_time or (local.hour == 0 and local.minute == 0):
        return day
    return f"{day}, {local:%H:%M}"


def _today_berlin():
    return datetime.now(_BERLIN).date()


def _due_date(dt):
    return dt.astimezone(_BERLIN).date() if dt else None


def _clean_title(title: str) -> str:
    return re.sub(r"\s+", " ", (title or "").strip())


def _join_inline(items) -> str:
    # one item per line — Tim 2026-10-13: a 30-item run-on with " · " was unreadable
    return "\n".join(f"– {_clean_title(t['title'])}" for t in items)


def _footer(*lines) -> str:
    # one action per line, each italic on its own (WhatsApp italics never span a newline)
    return "\n".join(f"_{x}_" for x in lines if x)


def _lines(items, suffix_fn) -> str:
    out = []
    for t in items:
        suf = suffix_fn(t)
        out.append(f"– {_clean_title(t['title'])}" + (f" · {suf}" if suf else ""))
    return "\n".join(out)


# ---------------------------------------------------------------------------
# data
# ---------------------------------------------------------------------------
def shopping_items(family_id: str):
    """The SHARED grocery list: every open einkauf item without a date, from either
    side (the partner's 'partner_said' jottings included; 'partner_private' never).
    Dated einkauf tasks ('Lichterkette für St. Martin' due in November) are errands
    with a deadline — they stay on the reminder list, not on the Einkaufsliste."""
    return fetch_all(
        "select id, title, created_at, source, assignee from tasks where family_id=%s "
        "and status='open' and category='einkauf' and recur is null and due is null "
        "and coalesce(source,'') <> 'partner_private' order by created_at, title",
        (family_id,))


def reminder_items(family_id: str, party: str):
    """One person's own open to-dos: tasks assigned to them, minus the grocery list
    (its own product), minus routines and mail suggestions. NOTHING of the other
    parent's joins — a shared "uns beide erinnern" note still sends its timed ping,
    but never sits on the other list (Sarah 2026-10-16: "ich kann meine und seine
    Sachen nicht auseinanderhalten"). The only cross-person items are hand-offs:
    manager→partner = delegated/chasing on his list, partner→manager =
    source 'partner_handoff' on hers (own section "Von <partner>")."""
    own_assignee = "manager" if party == "manager" else "partner"
    rows = fetch_all(
        "select id, title, due, remind_at, source, assignee, remind_partner_too, created_at "
        "from tasks where family_id=%s and status='open' and recur is null "
        "and coalesce(category,'') <> 'einkauf' and coalesce(source,'') not in ('gmail') "
        "and assignee=%s order by due nulls last, created_at",
        (family_id, own_assignee))
    if party == "partner":
        # his list = his own notes + what was handed to him (delegated/chasing)
        rows += fetch_all(
            "select id, title, due, remind_at, source, assignee, remind_partner_too, created_at "
            "from tasks where family_id=%s and assignee='partner' and status in ('delegated','chasing') "
            "and recur is null order by due nulls last, created_at", (family_id,))
    else:
        rows = [r for r in rows if r.get("source") != "partner_private"]
    return rows


def delegation_items(family_id: str):
    rows = fetch_all(
        "select t.id, t.title, t.due, t.created_at, t.nudge_count, t.status, t.remind_at, "
        "m.created_at as last_nudge_at from tasks t "
        "left join messages m on m.id = t.last_nudge_row_id "
        "where t.family_id=%s and t.assignee='partner' and t.status in ('delegated','chasing') "
        "and t.recur is null order by t.created_at", (family_id,))
    return rows


# ---------------------------------------------------------------------------
# renderers → (text, item_ids-by-section)
# ---------------------------------------------------------------------------
def render_shopping(family: dict, new_ids=None) -> tuple[str, dict]:
    items = shopping_items(family["id"])
    # Show each title once (an old twin still in the DB is covered by the same tap:
    # its id rides along with the shown entry so ✅/🗑️ clear both).
    seen, uniq, twins = {}, [], {}
    for t in sorted(items, key=lambda t: t["created_at"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True):
        key = _clean_title(t["title"]).lower()
        if key in seen:
            twins.setdefault(seen[key], []).append(str(t["id"]))
            continue
        seen[key] = str(t["id"])
        uniq.append(t)
    items = sorted(uniq, key=lambda t: (t["created_at"] or datetime.min.replace(tzinfo=timezone.utc), t["title"]))
    new_ids = {str(i) for i in (new_ids or [])}
    now = datetime.now(timezone.utc)
    stale_cutoff = now - timedelta(days=STALE_DAYS)
    new, kept, stale = [], [], []
    for t in items:
        if str(t["id"]) in new_ids:
            new.append(t)
        elif t["created_at"] and t["created_at"] < stale_cutoff:
            stale.append(t)
        else:
            kept.append(t)
    head = "🛒 *Einkaufsliste*" + (f" · {len(new)} neu" if new else "")
    if not items:
        text = head + "\n\n_leer — sag mir einfach, was ihr braucht_"
        return text, {"all": []}
    parts = [head]
    if new:
        parts.append("*Neu*\n" + _join_inline(new))
    if kept:
        parts.append("*Drauf*\n" + _join_inline(kept))
    if stale:
        parts.append(f"*Länger drauf — noch aktuell?*\n" + _join_inline(stale))
    # 🗑️ always clears the LOWEST group shown (Tim 2026-10-14: with no stale group there
    # was no quick way to drop "Drauf" items) — the footer names that group.
    bin_label, bin_rows = (("Länger drauf", stale) if stale else ("Drauf", kept) if kept else ("Neu", new))
    parts.append(_footer("✅ = eingekauft, alles leer",
                         f"🗑️ = „{bin_label}“ weg, nicht gekauft",
                         "„Milch weg“ streicht einzeln"))
    def _with_twins(rows):
        out = []
        for t in rows:
            out.append(str(t["id"]))
            out += twins.get(str(t["id"]), [])
        return out
    ids = {"all": _with_twins(items), "new": _with_twins(new), "stale": _with_twins(stale),
           "bin": _with_twins(bin_rows), "bin_label": bin_label}
    return "\n\n".join(parts), ids


def _is_handoff(t) -> bool:
    return (t.get("source") or "") == "partner_handoff"


def _reminder_suffix(t, family, party, with_who=True):
    due = t.get("due")
    who = ""
    if with_who and party == "partner" and t.get("status") in ("delegated", "chasing"):
        who = f"von {family.get('manager_name') or ''}".strip()
    if due:
        d = _due_date(due)
        if d < _today_berlin():
            when = f"war {_fmt(due, with_time=False)}"
        else:
            when = _fmt(due, with_time=not _dateonly(due))
    elif t.get("remind_at"):
        when = f"Erinnerung {_fmt(t['remind_at'])}"
    else:
        when = ""
    return " · ".join(x for x in (when, who) if x)


def _dateonly(dt) -> bool:
    """A due at 00:00 Berlin is a day ("Samstag"), not a time — never print 00:00."""
    local = dt.astimezone(_BERLIN)
    return local.hour == 0 and local.minute == 0


def render_reminders(family: dict, party: str = "manager", compact: bool = False) -> tuple[str, dict]:
    """Her/his own list. compact=True is the DAILY-UPDATE cut: only Überfällig / Heute /
    Morgen / Von <partner>, the rest as a count — the full list on "was ist offen?"
    (Sarah 2026-10-16: the whole backlog every evening = "zu viel auf dem Teller")."""
    items = reminder_items(family["id"], party)
    today = _today_berlin()
    week_end = today + timedelta(days=7)
    stale_cutoff = datetime.now(timezone.utc) - timedelta(days=STALE_TASK_DAYS)
    overdue, today_l, tomorrow, week, later, undated, stale, handoff = [], [], [], [], [], [], [], []
    for t in items:
        if party == "manager" and _is_handoff(t):
            handoff.append(t)
            continue
        d = _due_date(t.get("due"))
        if d is None:
            (stale if (t.get("created_at") and t["created_at"] < stale_cutoff) else undated).append(t)
        elif d < today:
            overdue.append(t)
        elif d == today:
            today_l.append(t)
        elif d == today + timedelta(days=1):
            tomorrow.append(t)
        elif d <= week_end:
            week.append(t)
        else:
            later.append(t)
    partner = family.get("partner_name") or "Partner"
    head = "📋 *Deine Liste*"
    if not items:
        return head + "\n\n_nichts offen — schön_", {"all": []}
    suf = lambda t: _reminder_suffix(t, family, party)
    parts = [head]
    if compact:
        shown = overdue + today_l + tomorrow + handoff
        rest = len(items) - len(shown)
        if overdue:
            parts.append("*Überfällig — noch aktuell?*\n" + _lines(overdue, suf))
        if today_l:
            parts.append("*Heute*\n" + _lines(today_l, suf))
        if tomorrow:
            parts.append("*Morgen*\n" + _lines(tomorrow, suf))
        if handoff:
            parts.append(f"*Von {partner}*\n" + _lines(handoff, suf))
        if not shown:
            more = f" · {rest} weitere: „was ist offen?“" if rest else ""
            return head + f"\n\n_nichts für heute oder morgen{more}_", {"all": []}
        parts.append(_footer("✅ = alles erledigt",
                             "🗑️ = Überfälliges weg" if overdue else None,
                             f"„was ist offen?“ zeigt alles ({rest} weitere)" if rest else None))
        return "\n\n".join(parts), {"all": [str(t["id"]) for t in shown],
                                      "overdue": [str(t["id"]) for t in overdue],
                                      "bin": [str(t["id"]) for t in overdue],
                                      "bin_label": "Überfälliges weg"}
    if overdue:
        parts.append("*Überfällig — noch aktuell?*\n" + _lines(overdue, suf))
    if today_l:
        parts.append("*Heute*\n" + _lines(today_l, suf))
    if tomorrow or week:
        parts.append("*Diese Woche*\n" + _lines(tomorrow + week, suf))
    if undated:
        parts.append("*Ohne Datum*\n" + _lines(undated, suf))
    if stale:
        parts.append("*Länger offen — noch aktuell?*\n" + _lines(stale, suf))
    if later:
        parts.append("*Später*\n" + _lines(later, suf))
    if handoff:
        parts.append(f"*Von {partner}*\n" + _lines(handoff, suf))
    bin_rows = overdue + stale
    bin_label = ("Überfälliges & Älteres weg" if overdue and stale else
                 "Überfälliges weg" if overdue else "Älteres weg" if stale else None)
    sample_pool = undated or today_l or tomorrow or week or later or stale or overdue or handoff
    sample = _clean_title(sample_pool[0]["title"]).split(" ")[0]
    parts.append(_footer("✅ = alles erledigt",
                         f"🗑️ = {bin_label}" if bin_label else None,
                         f"„{sample} Freitag“ setzt ein Datum"))
    ids = {"all": [str(t["id"]) for t in items],
           "overdue": [str(t["id"]) for t in overdue],
           "stale": [str(t["id"]) for t in stale],
           "bin": [str(t["id"]) for t in bin_rows],
           "bin_label": bin_label or ""}
    return "\n\n".join(parts), ids


def render_delegations(family: dict) -> tuple[str, dict]:
    partner = family.get("partner_name") or "den Partner"
    items = delegation_items(family["id"])
    head = "🤝 *Abgegeben*"
    if not family.get("partner_phone"):
        return head + "\n\n_kein Teammitglied hinterlegt — sag mir Name und Nummer, dann kannst du abgeben_", {"all": []}
    if not items:
        return head + f"\n\n_nichts offen bei {partner}_", {"all": []}
    now = datetime.now(timezone.utc)

    def suf(t):
        days = (now - t["created_at"]).days if t.get("created_at") else 0
        bits = ["seit heute" if days == 0 else "seit gestern" if days == 1 else f"seit {days} Tagen"]
        if t.get("due"):
            bits.append(f"bis {_fmt(t['due'])}")
        if t.get("last_nudge_at"):
            bits.append(f"zuletzt erinnert {_fmt(t['last_nudge_at'], with_time=False)}")
        elif (t.get("nudge_count") or 0) == 0:
            bits.append("noch nicht erinnert")
        else:
            bits.append(f"{t['nudge_count']}× erinnert")
        return " · ".join(bits)

    parts = [head, f"*Bei {partner}*\n" + _lines(items, suf)]
    sample = _clean_title(items[0]["title"]).split(" ")[0]
    parts.append(_footer(f"✅ = erledigt, {partner} bekommt Bescheid",
                         "🗑️ = zurück auf deine Liste",
                         f"„{sample} nachhaken“ erinnert jetzt"))
    return "\n\n".join(parts), {"all": [str(t["id"]) for t in items]}


def render(kind: str, family: dict, party: str = "manager", new_ids=None, compact: bool = False) -> tuple[str, dict]:
    if kind == "shopping":
        return render_shopping(family, new_ids)
    if kind == "reminders":
        return render_reminders(family, party, compact=compact)
    if kind == "delegations":
        return render_delegations(family)
    raise ValueError(kind)


# ---------------------------------------------------------------------------
# per-turn plumbing: tools mark what changed → _converse appends the block(s) as
# the LAST bubble(s) → main.py stamps the provider ids once they are sent.
# ---------------------------------------------------------------------------
def touch(ctx: dict, kind: str, new_ids=None):
    """Called by a tool that changed a list (or was asked to show it)."""
    if not isinstance(ctx, dict):
        return
    t = ctx.setdefault("blocks", {})
    entry = t.setdefault(kind, {"new": []})
    for i in (new_ids or []):
        entry["new"].append(str(i))


def finish_turn(ctx: dict, family: dict) -> list:
    """Render every touched kind. Returns [(kind, text, ids)] in fixed order."""
    touched = (ctx or {}).get("blocks") or {}
    out = []
    for kind in KINDS:
        if kind in touched:
            text, ids = render(kind, family, party=ctx.get("party", "manager"),
                               new_ids=touched[kind].get("new"))
            out.append((kind, text, ids))
    return out


_pending: dict = {}    # (family_id, party) -> [(kind, ids, row_id)] awaiting provider ids


def register_pending(family_id: str, party: str, blocks: list, row_ids: list):
    _pending[(str(family_id), party)] = [(k, ids, rid) for (k, _t, ids), rid in zip(blocks, row_ids)]


def stamp_sent(family_id: str, party: str, sent_ids: list):
    """After send_message: the LAST n bubbles were the n blocks (always appended
    last). Store each block with its provider id so a reaction can be matched."""
    key = (str(family_id), party)
    blocks = _pending.pop(key, None)
    if not blocks:
        return
    sent_ids = [s for s in (sent_ids or [])]
    tail = sent_ids[-len(blocks):] if len(sent_ids) >= len(blocks) else [None] * len(blocks)
    for (kind, ids, row_id), msg_id in zip(blocks, tail):
        if msg_id == "accepted":
            msg_id = None
        try:
            execute("insert into sent_blocks (family_id, party, kind, msg_id, row_id, item_ids) "
                    "values (%s,%s,%s,%s,%s,%s)",
                    (family_id, party, kind, msg_id, row_id, json.dumps(ids)))
        except Exception as e:
            log.warning("block stamp failed: %s", type(e).__name__)


def record_sent(family_id: str, party: str, kind: str, ids: dict, row_id, msg_id):
    """Direct stamp for proactive sends (daily update) that know their ids."""
    if msg_id == "accepted":
        msg_id = None
    try:
        execute("insert into sent_blocks (family_id, party, kind, msg_id, row_id, item_ids) "
                "values (%s,%s,%s,%s,%s,%s)",
                (family_id, party, kind, msg_id, row_id, json.dumps(ids)))
    except Exception as e:
        log.warning("block record failed: %s", type(e).__name__)


# ---------------------------------------------------------------------------
# list actions (deterministic — the model names the action, code does it)
# ---------------------------------------------------------------------------
def _match_items(items, name: str):
    n = _clean_title(name).lower()
    if not n:
        return []
    exact = [t for t in items if _clean_title(t["title"]).lower() == n]
    if exact:
        return exact
    return [t for t in items if n in _clean_title(t["title"]).lower()
            or _clean_title(t["title"]).lower() in n]


def shopping_add(family: dict, party: str, names: list) -> tuple[list, list]:
    """Add what's missing; skip what's already on the list (case-insensitive).
    Returns (added_ids, skipped_titles). The partner's adds are his shared
    jottings (source partner_said, assignee partner) exactly like create_reminder."""
    existing = shopping_items(family["id"])
    have = {_clean_title(t["title"]).lower() for t in existing}
    added, skipped = [], []
    for raw in names or []:
        name = _clean_title(str(raw))[:200]
        if not name:
            continue
        if name.lower() in have:
            skipped.append(name)
            continue
        if party == "partner":
            row = execute(
                "insert into tasks (family_id, title, assignee, status, source, category) "
                "values (%s,%s,'partner','open','partner_said','einkauf') returning id",
                (family["id"], name))
        else:
            row = execute(
                "insert into tasks (family_id, title, assignee, status, source, category) "
                "values (%s,%s,'manager','open','said','einkauf') returning id",
                (family["id"], name))
        have.add(name.lower())
        added.append(str(row["id"]))
    if added:
        log_event(family["id"], "capture_received")
    return added, skipped


def close_ids(family_id: str, ids: list, status: str = "done", via: str = "list_action") -> int:
    if not ids:
        return 0
    rows = fetch_all(
        "update tasks set status=%s, closed_via=%s, remind_at=null, updated_at=now() "
        "where family_id=%s and id = any(%s::uuid[]) and status in ('open','delegated','chasing') "
        "returning id", (status, via, family_id, list(ids)))
    return len(rows)


def shopping_remove(family: dict, names: list) -> tuple[list, list]:
    """'Milch weg' → cancel those items. Returns (removed_titles, not_found)."""
    items = shopping_items(family["id"])
    removed, missing = [], []
    for raw in names or []:
        hits = _match_items(items, str(raw))
        if not hits:
            missing.append(_clean_title(str(raw)))
            continue
        close_ids(family["id"], [t["id"] for t in hits], status="cancelled", via="dropped")
        removed += [_clean_title(t["title"]) for t in hits]
        items = [t for t in items if t not in hits]
    return removed, missing


def shopping_clear(family: dict, only_stale: bool = False) -> int:
    items = shopping_items(family["id"])
    if only_stale:
        cutoff = datetime.now(timezone.utc) - timedelta(days=STALE_DAYS)
        items = [t for t in items if t["created_at"] and t["created_at"] < cutoff]
        return close_ids(family["id"], [t["id"] for t in items], status="cancelled", via="dropped")
    n = close_ids(family["id"], [t["id"] for t in items], status="done", via="shopping_done")
    if n:
        log_event(family["id"], "shopping_done")
    return n


def take_back(family: dict, task_id) -> dict | None:
    """🗑️ on Abgegeben / 'X zurück': the hand-off comes back onto HER list. The
    partner hears about it (queued if his window is closed) — otherwise he does
    it anyway and they collide."""
    t = fetch_one("select id, title, due, context from tasks where id=%s and family_id=%s "
                  "and assignee='partner' and status in ('delegated','chasing')",
                  (task_id, family["id"]))
    if not t:
        return None
    from .tools import derive_remind_at
    remind = derive_remind_at(t["due"]) if t.get("due") else None
    execute("update tasks set assignee='manager', status='open', remind_at=%s, chase_cadence=null, "
            "context=left(coalesce(context,'') || ' · zurückgeholt', 1000), updated_at=now() where id=%s",
            (remind, t["id"]))
    log_event(family["id"], "task_taken_back")
    if family.get("partner_phone") and not family.get("partner_opt_out_at"):
        note = (f"Kurze Info: „{t['title']}“ übernimmt {family.get('manager_name') or 'deine Partnerin'} "
                f"jetzt selbst — das ist bei dir runter.")
        from .family import partner_in_window
        from .whatsapp import send_message
        if partner_in_window(family["id"]) and send_message(family["partner_phone"], note):
            from .family import save_message
            save_message(family["id"], "assistant", note, party="partner")
        else:
            execute("insert into queued_notes (family_id, party, text) values (%s,'partner',%s)",
                    (family["id"], note))
    return t


# ---------------------------------------------------------------------------
# reactions / typed emoji on a block
# ---------------------------------------------------------------------------
_CHECK = ("✅", "✔", "✓")
_BIN = ("🗑",)


def _latest_block(family_id: str, party: str, kind: str):
    return fetch_one(
        "select * from sent_blocks where family_id=%s and party=%s and kind=%s "
        "order by created_at desc limit 1", (family_id, party, kind))


def find_block(family: dict, party: str, inbound: dict):
    """Which block does this emoji answer? A REACTION names the message; a TYPED
    emoji counts only while a block is the last thing Luca said in this thread.
    Returns (block_row, is_latest) or (None, False)."""
    reacted_to = inbound.get("reacted_to")
    if reacted_to:
        row = fetch_one("select * from sent_blocks where family_id=%s and msg_id=%s "
                        "order by created_at desc limit 1", (family["id"], reacted_to))
        if not row:
            return None, False
        latest = _latest_block(family["id"], party, row["kind"])
        return row, bool(latest) and str(latest["id"]) == str(row["id"])
    last = fetch_one("select id from messages where family_id=%s and party=%s and role='assistant' "
                     "order by created_at desc limit 1", (family["id"], party))
    if not last:
        return None, False
    row = fetch_one("select * from sent_blocks where family_id=%s and row_id=%s "
                    "order by created_at desc limit 1", (family["id"], last["id"]))
    return (row, True) if row else (None, False)


def handle_emoji(family: dict, party: str, inbound: dict, normalized: str):
    """Returns None when this message is not about a block (caller continues as
    usual), else a dict {reply: str|None, blocks: [(kind,text,ids)]} — the caller
    sends reply (if any) and the re-rendered block(s), and stops."""
    is_check = normalized in _CHECK
    is_bin = any(normalized.startswith(b) for b in _BIN)
    reacted_to = inbound.get("reacted_to")
    if not (is_check or is_bin):
        if reacted_to:
            row, _ = find_block(family, party, inbound)
            if row:
                log_event(family["id"], "block_reaction_other")
                return {"reply": None, "blocks": []}   # 👍/❤️ on a list = social, no reply
        return None
    row, is_latest = find_block(family, party, inbound)
    if not row:
        return None
    if not is_latest:
        log_event(family["id"], "block_reaction_stale")
        return {"reply": None, "blocks": []}
    kind = row["kind"]
    ids = row.get("item_ids") or {}
    if isinstance(ids, str):
        ids = json.loads(ids)
    fid = family["id"]
    partner = family.get("partner_name") or "dein Partner"

    if kind == "shopping":
        if is_check:
            n = close_ids(fid, ids.get("all") or [], status="done", via="shopping_done")
            if n:
                log_event(fid, "shopping_done")
            reply = "Einkauf erledigt ✓ — Liste ist leer." if n else "Die Liste war schon leer."
            return {"reply": reply, "blocks": [("shopping",) + render_shopping(family)]}
        # "bin" = lowest group of THAT block; older stamps (before 2026-10-14) only carry "stale"
        group = ids.get("bin") if "bin" in ids else (ids.get("stale") or [])
        label = ids.get("bin_label") or "Länger drauf"
        if not group:
            return {"reply": "Da ist nichts zum Wegräumen — die Liste ist leer.", "blocks": []}
        n = close_ids(fid, group, status="cancelled", via="dropped")
        log_event(fid, "shopping_group_cleared")
        return {"reply": f"„{label}“ weg ✓ ({n})",
                "blocks": [("shopping",) + render_shopping(family)]}

    if kind == "reminders":
        if is_check:
            all_ids = ids.get("all") or []
            if len(all_ids) > CONFIRM_ALL_MAX:
                # too many to wipe on one tap — ask once; a ✅ on the ask closes them
                ask = f"Das wären {len(all_ids)} Punkte — wirklich alle erledigt? Dann nochmal ✅."
                return {"reply": ask, "blocks": [], "confirm": {"kind": "reminders_confirm", "ids": ids}}
            n = close_ids(fid, all_ids, status="done", via="manager_confirmed")
            return {"reply": f"Alles abgehakt ✓ ({n})" if n else "Da war nichts mehr offen.",
                    "blocks": [("reminders",) + render_reminders(family, party)]}
        group = ids.get("bin") if "bin" in ids else (ids.get("overdue") or [])
        label = ids.get("bin_label") or "Überfälliges weg"
        if not group:
            return {"reply": "Nichts Überfälliges oder Älteres auf der Liste — da gibt's nichts wegzuräumen.", "blocks": []}
        n = close_ids(fid, group, status="cancelled", via="dropped")
        log_event(fid, "overdue_cleared")
        return {"reply": f"{label} ✓ ({n})",
                "blocks": [("reminders",) + render_reminders(family, party)]}

    if kind == "reminders_confirm":
        if not is_check:
            return {"reply": None, "blocks": []}
        n = close_ids(fid, ids.get("all") or [], status="done", via="manager_confirmed")
        return {"reply": f"Alles abgehakt ✓ ({n})",
                "blocks": [("reminders",) + render_reminders(family, party)]}

    if kind == "delegations":
        all_ids = ids.get("all") or []
        if is_check:
            if len(all_ids) > 1:
                titles = fetch_all("select title from tasks where id = any(%s::uuid[]) "
                                   "and status in ('delegated','chasing')", (all_ids,))
                names = "; ".join(f"„{t['title']}“" for t in titles)
                return {"reply": f"Welches davon ist erledigt? {names} — sag mir kurz, welches.", "blocks": []}
            from .tools import execute_tool
            t = fetch_one("select title from tasks where id=%s", (all_ids[0],)) if all_ids else None
            if not t:
                return {"reply": "Da ist nichts mehr offen.", "blocks": []}
            execute_tool("complete_task", {"title": t["title"]}, family, {"party": party})
            return {"reply": f"„{t['title']}“ abgehakt ✓",
                    "blocks": [("delegations",) + render_delegations(family)]}
        if len(all_ids) > 1:
            return {"reply": f"Welches soll zurück auf deine Liste? Sag mir kurz „… zurück“.", "blocks": []}
        t = take_back(family, all_ids[0]) if all_ids else None
        if not t:
            return {"reply": "Da ist nichts mehr offen bei " + partner + ".", "blocks": []}
        return {"reply": f"„{t['title']}“ ist zurück auf deiner Liste ✓ — {partner} weiß Bescheid.",
                "blocks": [("delegations",) + render_delegations(family),
                           ("reminders",) + render_reminders(family, party)]}
    return None
