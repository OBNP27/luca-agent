"""
tools.py — Luca's "hands".

  1. TOOL_SCHEMAS — what we tell Claude it MAY do. Good descriptions = good
     tool choices.
  2. execute_tool() — what ACTUALLY happens. Claude only decides; this code does
     the real DB write.

DESIGN RULES (enforce):
  - Irreversible / cross-person actions (message partner, book, pay) must route
    through confirmation — never auto-execute. (Not in weekend-1 toolset yet.)
  - Persist a PERSON (kid/friend) only after confirmation — silently inventing a
    "Tom" kid from one ambiguous mention pollutes the graph and feels broken.
    Persist a TASK freely (a wrong task is trivially deletable).
  - Tone/preferences flavor DELIVERY; they never override Luca's core character
    (calm, honest, caring). Don't honor a preference that would make her less
    honest or less caring.
"""

import logging
import re

from .db import execute, fetch_one, fetch_all, log_event
from .family import save_message, partner_in_window, manager_in_window

log = logging.getLogger("mara")


TOOL_SCHEMAS = [
    {
        "name": "create_task",
        "description": (
            "Save something the manager wants to remember or get done: a thing to "
            "bring, an appointment, an errand, anything to track. Put details "
            "(which child, what's needed) in `context`. Always create the task even "
            "if a person mentioned isn't known yet — use their name in context."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Short title, e.g. 'Sportzeug einpacken'."},
                "context": {"type": "string", "description": "Details: which child, what's needed."},
                "assignee": {"type": "string", "description": "'manager' (default). 'partner' when she says someone else should do it but has NOT yet said to message them ('Oli muss den Caddy nehmen') — the note is saved on her list, marked as meant for the partner, nothing is sent; you then ask once whether to tell them.", "default": "manager"},
                "due": {"type": "string", "description": "ISO date/time if known, else omit."},
                "category": {"type": "string", "description": "Household domain, inferred silently from the task — one of: einkauf, termin, schule, fahrt, haushalt, behoerde, gesundheit, sonstiges. Never ask the user; when unsure use sonstiges."},
                "recur": {"type": "string", "description": "ONLY for standing/recurring wishes, inferred from her language ('täglich', 'jeden Montag', 'immer am 1.'): 'daily' | 'weekly:mon'..'weekly:sun' | 'monthly:1'..'monthly:28', ALWAYS with the '@HH:MM' clock anchor when she named a time (e.g. 'daily@07:00') — it keeps the routine at that time even if a delivery had to be retried. Omit for one-off tasks. Requires remind_at for the FIRST run."},
                "remind_at": {"type": "string", "description": "ISO date/time to proactively REMIND the manager, if she wants reminding (e.g. the evening before). Include the timezone offset. Omit if no reminder."},
                "remind_partner_too": {"type": "boolean", "description": "true ONLY when the manager explicitly wants BOTH parents reminded ('erinnere uns beide', 'auch [Partner] erinnern') — the partner then receives every reminder stage too. NEVER promise to remind the partner without setting this."},
            },
            "required": ["title"],
        },
    },
    {
        "name": "create_kid",
        "description": (
            "Add a child to the family — ONLY after the manager confirms this person "
            "is one of their children. Do not invent a child from an ambiguous mention; "
            "ask first, then call this once confirmed."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "birthdate": {"type": "string", "description": "ISO date if known or derivable. If only an age was given ('sie ist 5'), estimate the year and use YYYY-07-01 — an approximate birthdate beats none (it powers age-aware help and U-Untersuchungen)."},
                "context": {"type": "string", "description": "Interests / personality / anything mentioned."},
            },
            "required": ["name"],
        },
    },
    {
        "name": "create_friend",
        "description": (
            "Save a child's friend (e.g. someone they're invited to or play with). "
            "Light record — name + which child + source (kita/schule/verein/nachbar)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "kid_name": {"type": "string", "description": "Which of the family's children this is a friend of."},
                "friend_name": {"type": "string"},
                "source": {"type": "string", "description": "kita | schule | verein | nachbar | family"},
            },
            "required": ["kid_name", "friend_name"],
        },
    },
    {
        "name": "save_partner",
        "description": (
            "Save the partner/co-parent on the family (name, optionally WhatsApp number "
            "and role) when the manager tells you who shares the load — e.g. while "
            "setting up a first delegation. Ask for the number ONLY when she wants Luca "
            "to message them; name alone is fine to start."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "phone": {"type": "string", "description": "WhatsApp number if given (any format)."},
                "relation": {"type": "string", "description": "Partner/in, Oma/Opa, Babysitter … if mentioned."},
            },
            "required": ["name"],
        },
    },
    {
        "name": "save_plz",
        "description": (
            "Save the family's Postleitzahl when the manager shares it (usually after "
            "you asked because a local/school question needed it). Bundesland is "
            "derived automatically."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"plz": {"type": "string", "description": "5-digit German PLZ."}},
            "required": ["plz"],
        },
    },
    {
        "name": "set_preference",
        "description": (
            "Save a durable preference the manager states in conversation: tone "
            "(shorter, warmer, no emoji, du-vs-Sie), or other standing instructions. "
            "Use when they say things like 'fass dich kürzer' or 'keine Emojis bitte'. "
            "This flavors delivery only — never use it to become dishonest or uncaring."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "preference": {"type": "string", "description": "Free-text, e.g. 'short replies, no emoji, use du'."},
                "overdue": {"type": "string", "enum": ["ask", "auto_done"],
                    "description": "ONLY when she says that things she doesn't react to count as done ('wenn ich nicht reagiere, ist es erledigt'): 'auto_done' = past-due items are quietly checked off instead of asked about. 'ask' restores the default clean-up question."},
                "mail_suggestions": {"type": "string", "enum": ["normal", "weekly", "off"],
                    "description": "ONLY when her wish concerns how often Luca offers findings from her e-mails: 'weekly' = nur gesammelt einmal pro Woche, 'off' = gar nicht proaktiv (bleiben im Überblick sichtbar), 'normal' = Standard. Pause bleibt davon unberührt."},
            },
            "required": ["preference"],
        },
    },
    {
        "name": "set_voice_mode",
        "description": (
            "Sprachnotiz mode for the CURRENT update, on request. enabled=true when "
            "she asks to HEAR her update / talk by voice ('als Sprachnotiz', 'lies mir "
            "das vor', 'zum Anhören', 'Sprachnotiz Update'): Luca sends today's update "
            "as a voice note and answers her voice notes by voice for a while. It ends "
            "by itself; enabled=false ends it now ('lieber wieder Text'). Never a "
            "standing setting. Confirm in one short line after it succeeds."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "enabled": {"type": "boolean",
                            "description": "true = speak today's update + voice replies now, false = back to text."},
            },
            "required": ["enabled"],
        },
    },
    {
        "name": "inform_partner",
        "description": (
            "Send the partner a one-off INFO message — something to know, nothing to "
            "do ('Sarah bucht die Sprechzeit', 'wir sind um 6 zurück'). Creates NO "
            "task, no follow-up, no chase. Cross-person: her message must show she "
            "wants him told — 'mit Oli teilen', 'sag ihm Bescheid', 'auch für Oli', "
            "'Oli soll's wissen' IS that wish: send at once, do NOT ask 'soll ich ihn "
            "anschreiben?'. Ask only when nothing in her words points at him. For "
            "something the partner should DO, use delegate_to_partner instead. TEXT "
            "ONLY — a photo/file can never be forwarded with it; never claim it was."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "message": {"type": "string", "description": "The info, phrased ready-to-send, warm and short."},
            },
            "required": ["message"],
        },
    },
    {
        "name": "delegate_to_partner",
        "description": (
            "Hand a task to the partner and start the follow-up loop: this messages "
            "the partner DIRECTLY (a cross-person action), so ONLY call it after the "
            "manager has confirmed they want the partner contacted. Put any deadline "
            "in the title (e.g. 'die Reifen wechseln bis Freitag'). Luca owns the "
            "chase from here; the manager won't have to ask again."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "What the partner should do, deadline included if any."},
                "context": {"type": "string", "description": "Any helpful detail."},
                "due": {"type": "string", "description": "ISO date/time if known, else omit."},
                "cadence": {"type": "string", "description": "ONLY when the manager explicitly names a reminder rhythm for the partner ('erinner ihn montags und donnerstags', 'jeden Freitag um 18 Uhr'): weekdays + clock as 'mon,thu@09:00' (mon..sun, 24h Berlin time; default 09:00 if she named no time). Omit otherwise — the default follow-up is gentle and adaptive, never replace it unasked."},
            },
            "required": ["title"],
        },
    },
    {
        "name": "complete_task",
        "description": (
            "Mark one of the family's tasks as DONE when the manager says it's "
            "finished or handled ('ist erledigt', 'hab ich gemacht', 'ist gepackt', "
            "'schon passiert'). Also use it when she reports that a HANDED-OFF task "
            "was done (e.g. the partner told her directly) — it stops the follow-up. "
            "NEVER claim something is abgehakt without this tool succeeding."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "The task that's done (matches an open task's title, or a clear part of it)."},
                "took_over": {"type": "boolean", "description": "True ONLY when a HANDED-OFF task ended with the manager doing it herself instead of the partner ('hab ich am Ende selbst gemacht'). Silent bookkeeping — never comment on it."},
            },
            "required": ["title"],
        },
    },
    {
        "name": "cancel_task",
        "description": (
            "Remove a task that's no longer needed — she says 'brauch ich nicht "
            "mehr', 'lösch das wieder', the event was cancelled, or it was captured "
            "by mistake. NEVER claim something is deleted without this tool succeeding."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "The task to remove (matches an open task's title, or a clear part of it)."},
            },
            "required": ["title"],
        },
    },
    {
        "name": "update_task",
        "description": (
            "Correct or refine an EXISTING open task instead of creating a duplicate — "
            "she repeats the same real-world thing with more detail, fixes a date, or "
            "clarifies a title ('genau 10 Kästen'). One real-world thing = one task."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "The existing task to update (matches an open task's title, or a clear part of it)."},
                "new_title": {"type": "string", "description": "Corrected title (optional). A clean noun phrase, dates go in new_due."},
                "add_context": {"type": "string", "description": "Extra detail to append to the task's context (optional)."},
                "new_due": {"type": "string", "description": "Corrected due date/time, ISO 8601 with timezone offset (optional). Moving the due also re-seeds the reminder."},
                "new_remind_at": {"type": "string", "description": "WHEN to remind her, ISO 8601 with timezone offset — use this for 'erinnere mich um 13:55', 'morgen um 8 erinnern', 'eine Stunde vorher'. The tool result states the reminder time that is now set; confirm ONLY that time."},
                "chase_cadence": {"type": "string", "description": "For a task already handed to the partner: set the partner-reminder rhythm she names ('mon,thu@09:00'), or 'none' to go back to the default follow-up. Only when she asks."},
                "remind_partner_too": {"type": "boolean", "description": "Set true when the manager asks that the partner be reminded as well ('erinnere uns beide') — the partner then receives every reminder stage of this task. NEVER promise it without setting this."},
            },
            "required": ["title"],
        },
    },
    {
        "name": "set_pause",
        "description": (
            "Pause or resume Luca's PROACTIVE messages (reminders, weekly brief) when "
            "the manager asks for quiet ('Pause', 'melde dich weniger', 'lass mich in "
            "Ruhe') or wants them back ('du kannst dich wieder melden'). Replying to "
            "her messages continues either way — this only silences what Luca starts."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "paused": {"type": "boolean", "description": "true = go quiet, false = resume proactive messages."},
            },
            "required": ["paused"],
        },
    },
    {
        "name": "share_contact",
        "description": (
            "Send Luca's own contact card into THIS chat so the manager can forward "
            "it to a friend. Use ONLY when she asks to recommend/share Luca ('kann "
            "ich dich weiterempfehlen?', 'meine Freundin will das auch', 'wie kann "
            "ich Luca teilen?') — never offer it unasked, never push. After the tool "
            "succeeds, add ONE warm line: she just forwards the card, the friend "
            "writes Luca directly and legt bei sagsluca.de los."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "save_family_note",
        "description": (
            "Keep REFERENCE information the family wants to hold on to and query "
            "later — a school schedule (Stundenplan), Vereinszeiten, the doctor's "
            "name, Müllabfuhr days. NOT for tasks/appointments (use the task tools) "
            "and NEVER for health details, diagnoses or anything sensitive — benign "
            "everyday logistics only. Both partners can see and query these notes. "
            "Write the note COMPACTLY (e.g. 'Mo-Fr 8:00-12:30, Mi bis 13:15'). If an "
            "outdated note on the same thing exists in your context, save the new "
            "version and tell the user the old one is superseded."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "about": {"type": "string", "description": "Who/what it's about: a kid's name, or 'Familie'."},
                "note": {"type": "string", "description": "The compact reference note."},
            },
            "required": ["about", "note"],
        },
    },
    {
        "name": "send_app_link",
        "description": (
            "Send the manager her personal link to the Luca web app (her weekly "
            "overview). Use it whenever she asks anything about logging in, signing in, "
            "'the app', opening her overview/update, her link, or says she can't get "
            "in. Luca IS the login — there is NO password, NO separate account, NO "
            "support desk. This sends a tappable button with a private link that "
            "expires in ~2 days. After calling it, reassure her in one short line."
        ),
        "input_schema": {"type": "object", "properties": {
            "purpose": {"type": "string", "enum": ["update", "connect", "connect_email"],
                        "description": "connect = she wants to connect / open the settings for her e-mail, Gmail, calendar or Google — the button opens the Verbindungen screen with the Google dialog up. (connect_email is the old name, same effect.)"},
        }, "required": []},
    },
    {
        "name": "resolve_gmail_suggestions",
        "description": (
            "When there are 'Vorschläge aus ihren E-Mails' in context and she responds "
            "to them: accept (file them as real tasks) or decline. Use accept_all / "
            "decline_all for a blanket yes/no, or accept/decline with `title` for one "
            "specific suggestion. Only call this for EMAIL suggestions — not for normal "
            "tasks she dictates. After calling, confirm briefly in one line."
        ),
        "input_schema": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["accept_all", "decline_all", "accept", "decline", "snooze"],
                       "description": "snooze = 'nicht jetzt' (später wieder anbieten) — use when she says 'später', 'nächste Woche', 'noch nicht'. decline = 'nein'."},
            "title": {"type": "string", "description": "Required for accept/decline/snooze (single) — the suggestion's title to match."},
            "reason": {"type": "string", "enum": ["schon_erledigt", "nicht_relevant", "falsch_extrahiert"],
                       "description": "For declines, WHY she said no — infer from her wording ('hab ich schon' = schon_erledigt; 'brauch ich nicht/interessiert mich nicht' = nicht_relevant; 'das stimmt so nicht' = falsch_extrahiert). Omit if unclear."},
        }, "required": ["action"]},
    },
    {
        "name": "send_email",
        "description": (
            "Send an e-mail FROM HER Gmail — only available when the context says "
            "'E-MAIL SENDEN: freigegeben'. TWO calls, always: first WITHOUT confirmed "
            "(returns a preview you show her verbatim: Empfänger, Betreff, Text — then "
            "ask 'Soll ich das so schicken?'); second WITH confirmed=true ONLY after she "
            "answered yes to exactly that preview. Never send without the preview turn. "
            "Short, plain German; sign with her first name. Typical: 'sag der Kita ab', "
            "'antworte der Lehrerin, dass wir kommen'."
        ),
        "input_schema": {"type": "object", "properties": {
            "to": {"type": "string", "description": "Recipient address. Take it from the mail suggestion's sender when replying; otherwise she must name it."},
            "subject": {"type": "string"},
            "body": {"type": "string", "description": "Plain text, 2–6 sentences, in her voice, signed with her first name."},
            "confirmed": {"type": "boolean", "default": False, "description": "true ONLY on the second call, after her yes to the shown preview."},
        }, "required": ["to", "subject", "body"]},
    },
]

# Tools available to the PARTNER-side conversation (kept minimal and separate — the
# partner can close a loop and opt out, nothing else).
PARTNER_TOOL_SCHEMAS = [
    {
        "name": "set_voice_mode",
        "description": (
            "Sprachnotiz on request: enabled=true when the partner asks to HEAR "
            "their list / talk by voice ('als Sprachnotiz', 'lies mir das vor', "
            "'zum Anhören'): Luca sends their current list as a voice note and "
            "answers their voice notes by voice for a while; it ends by itself. "
            "enabled=false ends it now ('lieber wieder Text'). Never offer this "
            "unasked. Confirm in one short line after it succeeds."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"enabled": {"type": "boolean"}},
            "required": ["enabled"],
        },
    },
    {
        "name": "save_family_note",
        "description": (
            "Keep REFERENCE information the family wants to hold on to and query "
            "later — a school schedule (Stundenplan), Vereinszeiten, the doctor's "
            "name, Müllabfuhr days. NOT for tasks/appointments (use the task tools) "
            "and NEVER for health details, diagnoses or anything sensitive — benign "
            "everyday logistics only. Both partners can see and query these notes. "
            "Write the note COMPACTLY (e.g. 'Mo-Fr 8:00-12:30, Mi bis 13:15'). If an "
            "outdated note on the same thing exists in your context, save the new "
            "version and tell the user the old one is superseded."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "about": {"type": "string", "description": "Who/what it's about: a kid's name, or 'Familie'."},
                "note": {"type": "string", "description": "The compact reference note."},
            },
            "required": ["about", "note"],
        },
    },
    {
        "name": "create_reminder",
        "description": (
            "Save a reminder the partner jots down ('erinner mich an den "
            "Handwerker-Termin Donnerstag'). SHARED by default — it appears on the "
            "family list for both; Luca reminds THE PARTNER at the right time (day "
            "before + shortly before, when a date is given). Set private=true ONLY "
            "when they explicitly say it's just for them ('nur für mich')."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Short title, e.g. 'Handwerker-Termin'."},
                "due": {"type": "string", "description": "ISO date/time if known, else omit."},
                "remind_at": {"type": "string", "description": "ISO date/time for the reminder if they named one; omit to derive from due."},
                "private": {"type": "boolean", "description": "true ONLY on explicit 'nur für mich' — then the manager never sees it.", "default": False},
                "remind_both": {"type": "boolean", "description": "true when they say BOTH should be reminded ('uns beide', 'beide', 'auch [Manager]') — the manager then gets a copy of each reminder. Never claim she'll be reminded unless you set this.", "default": False},
                "category": {"type": "string", "description": "Household domain, inferred silently: einkauf | termin | haushalt | sonstiges. Groceries MUST be einkauf and MUST be one create_reminder PER ITEM (never a combined blob) — that's what makes the shared Einkaufsliste tick-off-able."},
            },
            "required": ["title"],
        },
    },
    {
        "name": "mark_task_done",
        "description": (
            "Close one of the partner's open items. Delegated task + 'erledigt' → "
            "closes it AND notifies the manager (the partner doesn't have to). Their "
            "OWN reminder ('erledigt' or 'brauch ich nicht mehr'/'lösch das' → "
            "cancel=true) → closed quietly, nobody is notified. Match `title`; omit "
            "it ONLY when exactly one item is open. cancel=true on a DELEGATED task "
            "is refused — offer relay_to_manager instead."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "The task they completed (match an open one)."},
                "cancel": {"type": "boolean", "description": "true when they want it REMOVED ('brauch ich nicht mehr') rather than marked done.", "default": False},
            },
            "required": [],
        },
    },
    {
        "name": "update_reminder",
        "description": (
            "Correct one of the partner's OWN reminders (a name, a time, a detail — "
            "'er heißt Ben Werner'). Only their own notes, never a task the manager "
            "handed over. NEVER confirm a correction unless this succeeded."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "The existing reminder (or a clear part of its title)."},
                "new_title": {"type": "string", "description": "Corrected title (optional)."},
                "new_due": {"type": "string", "description": "Corrected due, ISO with offset (optional)."},
            },
            "required": ["title"],
        },
    },
    {
        "name": "snooze_task",
        "description": (
            "The partner names WHEN they'll do it ('morgen', 'am Wochenende', "
            "'nächste Woche') → move the next check-in to that moment. Only promise "
            "'ich frag dann nochmal' AFTER this succeeded. Works on their delegated "
            "tasks and own reminders."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "The task (matches an open item's title, or a clear part of it)."},
                "until": {"type": "string", "description": "ISO date/time for the next check-in — resolve 'morgen' etc. from the current time; pick a civil hour (e.g. 15:00), include the timezone offset."},
            },
            "required": ["title", "until"],
        },
    },
    {
        "name": "relay_to_manager",
        "description": (
            "Pass a SHORT, neutral summary back to the manager when the partner "
            "reports anything about a task that is NOT a completion: a blocker "
            "('ausverkauft', 'zu teuer', 'schaffe ich nicht bis Freitag'), a question, "
            "or a counter-proposal — or when they explicitly ask you to tell the "
            "manager something ('sag das Sarah'). Distill to ONE sentence in `note` "
            "(never forward their words verbatim — you give status, not transcripts). "
            "NEVER claim you told the manager unless this tool returned success. TEXT "
            "ONLY — a photo/file can never be forwarded with it; never claim it was."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "note": {"type": "string", "description": "One neutral sentence for the manager, WITHOUT the partner's name — the delivery prefixes it automatically ('Tim: …'). Write 'findet die Rucksäcke nur noch für ~100€ — wie möchtest du weiter?', NOT 'Tim findet…'."},
                "title": {"type": "string", "description": "Which open task this concerns (match one), if identifiable."},
                "blocker": {"type": "boolean", "description": "true if the partner is BLOCKED (can't proceed without the manager's input) — pauses the chase so they aren't nudged while the ball is in the manager's court."},
            },
            "required": ["note"],
        },
    },
    {
        "name": "opt_out",
        "description": (
            "The partner asks to stop hearing from Luca ('STOP', 'keine Nachrichten "
            "mehr', 'lass mich in Ruhe'). Call it IMMEDIATELY — the opt-out must be "
            "honored, no persuasion, no guilt. Then confirm kindly in ONE short line."
        ),
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
]


# ---------------------------------------------------------------------------
# LIST PRODUCTS (2026-10-13): Einkaufsliste / Deine Liste / Abgegeben are rendered by
# CODE (src/blocks.py) and appended to the reply as their own bubble. The model never
# writes a list itself — it names the action, code does it and shows the result.
# ---------------------------------------------------------------------------
_SHOPPING_LIST_TOOL = {
    "name": "shopping_list",
    "description": (
        "THE grocery list (shared by both parents). Use it for EVERY grocery message: "
        "action 'add' with ALL named items in ONE call ('Gurken Milch Brokkoli' → 3 items; "
        "duplicates are skipped for you), 'bought' for single items that were bought "
        "('Milch ✅', 'Milch hab ich'), 'remove' for 'Milch weg' / 'brauchen wir nicht', "
        "'clear_all' for 'Einkauf erledigt' / 'war einkaufen', 'clear_stale' for 'alte weg', "
        "'show' for 'was brauchen wir?' / 'zeig die Einkaufsliste'. The rendered list is "
        "sent automatically as a separate message after your reply — your reply is ONE "
        "short lead line at most (e.g. 'Alles drauf ✓', 'Milch gestrichen ✓') and NEVER "
        "lists the items."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["add", "bought", "remove", "clear_all", "clear_stale", "show"]},
            "items": {"type": "array", "items": {"type": "string"},
                      "description": "Item names for add/bought/remove — one clean noun phrase each ('Pizzateig', 'Käse (kein Gouda)'), never a sentence."},
        },
        "required": ["action"],
    },
}
_SHOW_LIST_TOOL = {
    "name": "show_list",
    "description": (
        "Show one of the standard lists — call it whenever they ask what's open "
        "('was ist offen?', 'was steht an?', 'meine Liste', 'zeig mir meine To-dos' → "
        "'reminders'; 'was ist bei {partner}?', 'was hab ich abgegeben?' → 'delegations'; "
        "the Einkaufsliste has its own tool). The list is rendered by code and sent as a "
        "separate message after your reply: reply with ONE short lead line at most "
        "('Hier ist deine Liste:') and NEVER list the items yourself — the rendered block "
        "is the only list the user may see."
    ),
    "input_schema": {
        "type": "object",
        "properties": {"kind": {"type": "string", "enum": ["reminders", "delegations"]}},
        "required": ["kind"],
    },
}
_TAKE_BACK_TOOL = {
    "name": "take_back_task",
    "description": (
        "A handed-off task comes BACK onto the manager's own list ('Lego zurück', 'das "
        "mach ich doch selbst', 'nimm das von {partner} runter'): the partner follow-up "
        "stops and the partner is told it's off his plate. Not for 'erledigt' (that is "
        "complete_task)."
    ),
    "input_schema": {
        "type": "object",
        "properties": {"title": {"type": "string", "description": "The handed-off task (title or a clear part of it)."}},
        "required": ["title"],
    },
}
TOOL_SCHEMAS += [_SHOPPING_LIST_TOOL, _SHOW_LIST_TOOL, _TAKE_BACK_TOOL]
_HAND_TO_MANAGER_TOOL = {
    "name": "hand_to_manager",
    "description": (
        "The partner puts something on the MANAGER's list — '<Manager> Aufgabe X', "
        "'<Manager> soll X', 'sag <Manager>, sie soll X besorgen'. Creates an open task "
        "on HER list marked as coming from him (she sees it under 'Von <Partner>'), and "
        "tells her once. Use this for anything she should DO; use relay_to_manager only "
        "for reports, questions and blockers about an existing task. Never claim it is "
        "on her list unless this tool returned success."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "Short, concrete task title (what, for whom)."},
            "due": {"type": "string", "description": "ISO date or datetime if he named one; omit otherwise."},
            "note": {"type": "string", "description": "One optional detail she needs (size, shop, why)."},
        },
        "required": ["title"],
    },
}
PARTNER_TOOL_SCHEMAS += [_SHOPPING_LIST_TOOL, _SHOW_LIST_TOOL, _HAND_TO_MANAGER_TOOL]


def execute_tool(name: str, args: dict, family: dict, ctx: dict = None) -> str:
    """Dispatch + safety net: a tool crash (bad date string, DB hiccup) must become an
    honest error RESULT for the model — never an unhandled exception, which would leave
    the user with no reply at all (the worst possible response)."""
    try:
        result = _dispatch_tool(name, args or {}, family, ctx or {})
    except Exception as e:
        result = (f"error: tool '{name}' failed ({type(e).__name__}). Tell the user "
                  "honestly that this didn't work just now and you'll try again — do "
                  "NOT claim it succeeded.")
    if isinstance(result, str) and result.startswith("error:"):
        try:
            log_event(family["id"], f"tool_error:{name}")
        except Exception:
            pass
    return result


def _dispatch_tool(name: str, args: dict, family: dict, ctx: dict) -> str:
    if name == "create_task":
        return _create_task(args, family, ctx)
    if name == "shopping_list":
        return _shopping_list(args, family, ctx)
    if name == "show_list":
        return _show_list(args, family, ctx)
    if name == "take_back_task":
        return _take_back_task(args, family, ctx)
    if name == "create_kid":
        return _create_kid(args, family)
    if name == "create_friend":
        return _create_friend(args, family)
    if name == "set_preference":
        return _set_preference(args, family)
    if name == "set_voice_mode":
        return _set_voice_mode(args, family, ctx)
    if name == "save_partner":
        return _save_partner(args, family)
    if name == "save_plz":
        return _save_plz(args, family)
    if name == "inform_partner":
        return _inform_partner(args, family, ctx)
    if name == "delegate_to_partner":
        return _delegate_to_partner(args, family, ctx)
    if name == "mark_task_done":
        return _mark_task_done(args, family, ctx)
    if name == "update_reminder":
        return _update_partner_reminder(args, family)
    if name == "snooze_task":
        return _snooze_task(args, family)
    if name == "relay_to_manager":
        return _relay_to_manager(args, family, ctx)
    if name == "hand_to_manager":
        return _hand_to_manager(args, family, ctx)
    if name == "complete_task":
        via = "manager_took_over" if args.get("took_over") else "manager_confirmed"
        return _close_task(args, family, new_status="done", closed_via=via, ctx=ctx)
    if name == "cancel_task":
        return _close_task(args, family, new_status="cancelled", closed_via="dropped", ctx=ctx)
    if name == "update_task":
        return _update_task(args, family)
    if name == "set_pause":
        return _set_pause(args, family)
    if name == "send_app_link":
        return _send_app_link(family, args.get("purpose") or "update")
    if name == "save_family_note":
        return _save_family_note(args, family, ctx)
    if name == "share_contact":
        from .whatsapp import send_contact_card
        if send_contact_card(family["manager_phone"]):
            log_event(family["id"], "share_card_sent")
            return ("contact card sent into this chat — add one warm line: forward "
                    "the card to the friend; she writes Luca directly.")
        return "error: card could not be sent — do NOT claim it was."
    if name == "resolve_gmail_suggestions":
        return _resolve_gmail_suggestions(args, family)
    if name == "send_email":
        return _send_email(args, family)
    if name == "create_reminder":
        return _create_partner_reminder(args, family, ctx)
    if name == "opt_out":
        return _partner_opt_out(family, ctx)
    return f"error: unknown tool '{name}'"


_YES_RE = re.compile(r"^\W*(ja|jap|jo|yes|ok|okay|passt|gerne|gern|schick|schicken|los|senden|sende|mach|"
                     r"abschicken|bitte|so schicken|ja bitte|ja gerne|ja schick|ja, schick|👍)\b", re.I)


def _send_email(args, family):
    """Two-phase send with a CODE guard: the send only happens if (a) she granted
    gmail.send, (b) Luca's previous line was the preview of THIS mail, and (c) her
    last message is a plain yes. The model's confirmed=true alone is never enough."""
    from .gcal import get_connections, has_gmail_send, send_gmail
    to = (args.get("to") or "").strip(); subject = (args.get("subject") or "").strip()
    body = (args.get("body") or "").strip()
    if not (to and "@" in to and subject and body):
        return "error: need recipient address, subject and body."
    conns = [c for c in get_connections(family["id"]) if has_gmail_send(c)]
    if not conns:
        return ("error: she has NOT allowed sending mail (only reading). Tell her honestly; "
                "she can allow it under Einstellungen → Verbindungen by reconnecting Google "
                "and ticking 'E-Mails senden'.")
    preview = f"An: {to}\nBetreff: {subject}\n\n{body}"
    if not args.get("confirmed"):
        return (f"PREVIEW ONLY — nothing sent. Show her exactly this and ask 'Soll ich das so "
                f"schicken?':\n{preview}")
    last_two = fetch_all(
        "select role, content from messages where family_id=%s and party='manager' "
        "order by created_at desc limit 2", (family["id"],))
    last_user = next((m["content"] for m in last_two if m["role"] == "user"), "")
    last_luca = next((m["content"] for m in last_two if m["role"] == "assistant"), "")
    if not _YES_RE.match(last_user or "") or subject not in (last_luca or "") or to not in (last_luca or ""):
        return ("error: no confirmed preview — her last message is not a plain yes to a shown "
                "preview of this exact mail. Show the preview first (call without confirmed).")
    ok = send_gmail(conns[0], to, subject, body)
    if not ok:
        return "error: Gmail refused the send just now — tell her honestly, nothing went out."
    log_event(family["id"], "email_sent")
    save_message(family["id"], "assistant", f"[E-Mail gesendet an {to}: {subject}]", party="manager")
    return f"sent to {to} from {conns[0].get('google_email')} — confirm in one line."


def _resolve_gmail_suggestions(args, family):
    """Accept (suggested→open) or decline (suggested→cancelled) email-derived
    suggestions. Blanket (all) or one by title. A due date carries into a reminder
    the evening before, like a dictated task — so an accepted suggestion behaves
    exactly like one she created herself."""
    action = args.get("action")
    title = (args.get("title") or "").strip()
    rows = fetch_all(
        "select id, title, due, category, context from tasks where family_id=%s and source='gmail' "
        "and status='suggested'", (family["id"],))
    if not rows:
        return "no pending email suggestions to resolve."
    if action in ("accept", "decline", "snooze") and title:
        low = title.lower()
        rows = [r for r in rows if low in r["title"].lower()] or rows
    if action == "snooze":
        # "nicht jetzt" ≠ "nie": back to un-offered — it re-enters the next anchor
        # after the cooldown instead of dying as a decline.
        for r in rows:
            execute("update tasks set offered_at=null, created_at=now(), "
                    "updated_at=now() where id=%s", (r["id"],))
        return f"snoozed {len(rows)} suggestion(s) — will be offered again later."
    if action in ("accept_all", "accept"):
        from datetime import datetime
        cal_notes = []
        for r in rows:
            remind = None
            if r.get("due"):
                from datetime import datetime, timezone, timedelta
                try:
                    d = r["due"] if isinstance(r["due"], datetime) else datetime.fromisoformat(str(r["due"]))
                    if d.tzinfo is None:
                        d = d.replace(tzinfo=timezone.utc)
                    if d - timedelta(hours=14) > datetime.now(timezone.utc):
                        remind = d - timedelta(hours=14)
                except (ValueError, TypeError):
                    pass
            execute("update tasks set status='open', remind_at=%s, updated_at=now() where id=%s",
                    (remind, r["id"]))
            # An ACCEPTED mail suggestion is her decision → same calendar mirror as a
            # dictated appointment (never for the mere suggestion — that would flood her
            # calendar with things she hasn't said yes to).
            try:
                d = r["due"] if isinstance(r.get("due"), datetime) else _parse_dt(r.get("due"))
            except Exception:
                d = None
            note = _mirror_to_calendar(family, r["id"], r["title"], d, r.get("category"), r.get("context"))
            if note:
                cal_notes.append(note.strip(" —"))
        log_event(family["id"], "gmail_suggestion_accepted")
        cal = f" ({'; '.join(cal_notes)})" if cal_notes else ""
        return f"filed {len(rows)} email suggestion(s) as open tasks.{cal}"
    # decline — reason-stamped so her nein becomes usable preference data
    reason = args.get("reason")
    closed = f"declined_{reason}" if reason in (
        "schon_erledigt", "nicht_relevant", "falsch_extrahiert") else "dropped"
    for r in rows:
        execute("update tasks set status='cancelled', closed_via=%s, "
                "updated_at=now() where id=%s", (closed, r["id"]))
    log_event(family["id"], "gmail_suggestion_declined")
    return f"declined {len(rows)} email suggestion(s) ({closed})."


_WD = ["mon","tue","wed","thu","fri","sat","sun"]


def _valid_recur(r: str) -> bool:
    # optional '@HH:MM' anchor pins the local clock time (survives retry drift)
    if "@" in r:
        r, hhmm = r.split("@", 1)
        try:
            h, m = hhmm.split(":")
            if not (0 <= int(h) <= 23 and 0 <= int(m) <= 59):
                return False
        except ValueError:
            return False
    if r == "daily":
        return True
    if r.startswith("weekly:") and r.split(":",1)[1] in _WD:
        return True
    if r.startswith("monthly:"):
        try:
            return 1 <= int(r.split(":",1)[1]) <= 28
        except ValueError:
            return False
    return False


def _parse_dt(value):
    """ISO string (with or without offset) → aware UTC datetime, or None."""
    from datetime import datetime, timezone
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    from zoneinfo import ZoneInfo
    raw = str(value).strip()
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    berlin = ZoneInfo("Europe/Berlin")
    # A DAY, not a time: a bare date, a naive midnight, or the model's "T00:00:00Z" for
    # "Samstag" — all mean midnight BERLIN. Stored as UTC midnight they rendered as
    # "Sa 17.10., 02:00" and broke every date-only rule (Sarah 2026-10-16).
    if len(raw) == 10 or (dt.hour == 0 and dt.minute == 0 and dt.second == 0
                          and (dt.tzinfo is None or dt.utcoffset().total_seconds() == 0)):
        return datetime(dt.year, dt.month, dt.day, tzinfo=berlin).astimezone(timezone.utc)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def derive_remind_at(due_dt, now=None):
    """Sensible default reminder for a due: the EVENING BEFORE (19:30 Berlin) when the
    due is tomorrow or later, else 2h before, never into the past and never at night
    (21:00–06:30 Berlin → the previous evening, else 06:30). Date-only dues ("am
    Montag") get the evening before at 19:00. Replaces the old flat due−12h, which
    put an 10:00 appointment's reminder at 22:00 the night before and an 18:00
    Elternabend's at 06:00 the same morning (Petra, Clara, 2026-09-14)."""
    from datetime import datetime, timedelta, timezone
    from zoneinfo import ZoneInfo
    berlin = ZoneInfo("Europe/Berlin")
    now = now or datetime.now(timezone.utc)
    if due_dt is None or due_dt <= now:
        return None
    local = due_dt.astimezone(berlin)
    dateonly = local.hour == 0 and local.minute == 0
    evening_before = (local - timedelta(days=1)).replace(
        hour=19, minute=0 if dateonly else 30, second=0, microsecond=0)
    candidates = [evening_before.astimezone(timezone.utc)] if not dateonly else \
                 [evening_before.astimezone(timezone.utc), (local - timedelta(hours=5)).astimezone(timezone.utc)]
    if not dateonly:
        candidates.append(due_dt - timedelta(hours=2))
    for cand in candidates:
        if cand <= now:
            continue
        cl = cand.astimezone(berlin)
        if cl.hour >= 21:
            cand = cl.replace(hour=19, minute=30, second=0, microsecond=0).astimezone(timezone.utc)
        elif cl.hour < 6 or (cl.hour == 6 and cl.minute < 30):
            cand = cl.replace(hour=6, minute=30, second=0, microsecond=0).astimezone(timezone.utc)
        if now < cand < due_dt:
            return cand
    return None


_LIST_LEAD_NOTE = (" — the rendered list block is sent automatically after your reply; "
                   "reply with ONE short lead line at most and NEVER list the items yourself.")


def _create_task(args, family, ctx=None):
    meant_for = None
    if (args.get("category") or "").strip().lower() == "einkauf" and not args.get("due") \
            and not args.get("recur"):
        # A dated grocery item is an errand; an undated one IS the shared Einkaufsliste —
        # same path as shopping_list(add): dedupe (Gurken landed twice, 2026-10-10) and
        # show the block.
        from . import blocks
        added, skipped = blocks.shopping_add(family, "manager", [args.get("title") or ""])
        blocks.touch(ctx, "shopping", added)
        if skipped:
            return f"already on the Einkaufsliste: {skipped[0]} — nothing added{_LIST_LEAD_NOTE}"
        return f"task created (id={added[0]}): {args['title']} — on the Einkaufsliste{_LIST_LEAD_NOTE}"
    if (args.get("assignee") or "manager") == "partner":
        # CAPTURE FIRST, hand-off second. "Donnerstag Caddy nach Köln, muss Oli nehmen"
        # used to get only the question "Soll ich Tim anschreiben?" — unanswered, the
        # whole note was lost (Sarah, 2026-10-05). Now the note lands on HER list at once
        # (assignee manager, marked as meant for him); only the MESSAGE to him waits for
        # her yes, and delegate_to_partner then converts this very row (no twin). A
        # partner task is never silently parked as 'his' here (Mona, 2026-09-16: five
        # tasks "für Thorsten" sat unsent) — it is hers until the hand-off is confirmed.
        meant_for = family.get("partner_name") or "den Partner"
        args = dict(args, assignee="manager",
                    context=((f"für {meant_for} gedacht — noch nicht übergeben"
                              + (" · " + args["context"] if args.get("context") else ""))[:1000]))
    remind_at = args.get("remind_at")
    derived = False
    if not remind_at and args.get("due"):
        # Derive-at-save: a task with a due date but no reminder is a silent miss.
        remind_at = derive_remind_at(_parse_dt(args["due"]))
        derived = remind_at is not None
    recur = args.get("recur")
    if recur and not _valid_recur(recur):
        return f"error: recur '{recur}' not understood — use daily, weekly:mon..sun or monthly:1..28."
    if recur and not remind_at:
        return "error: a recurring task needs remind_at for its first run (e.g. tomorrow 07:00)."
    _CATS = {"einkauf","termin","schule","fahrt","haushalt","behoerde","gesundheit","sonstiges"}
    category = (args.get("category") or "").strip().lower() or None
    if category and category not in _CATS:
        category = "sonstiges"
    both = bool(args.get("remind_partner_too")) and bool(family.get("partner_phone"))
    row = execute(
        """insert into tasks (family_id, title, context, assignee, due, remind_at, source, recur, category, remind_partner_too)
           values (%s,%s,%s,%s,%s,%s,'said',%s,%s,%s) returning id""",
        (family["id"], args["title"], args.get("context"),
         args.get("assignee", "manager"), _parse_dt(args.get("due")), remind_at, recur, category, both),
    )
    log_event(family["id"], "capture_received")
    if recur:
        return (f"routine created (id={row['id']}): {args['title']} — recurs {recur}, "
                f"first run at {remind_at}. It will fire again automatically each time.")
    from .family import fmt_berlin
    extra = (f" (reminder auto-set for {fmt_berlin(_parse_dt(remind_at))} — mention it casually)" if derived
             else (f" (reminder set for {fmt_berlin(_parse_dt(remind_at))})" if remind_at else ""))
    cal_note = _mirror_to_calendar(family, row["id"], args["title"], _parse_dt(args.get("due")),
                                   category, args.get("context"))
    if cal_note:
        extra += cal_note
    if args.get("remind_partner_too") and not both:
        extra += " — NOTE: no partner number on file, only the manager will be reminded; say so honestly"
    elif both:
        extra += " — partner will be reminded too"
    if meant_for:
        extra += (f" — saved on HER list (meant for {meant_for}, NOT handed over, no message "
                  f"sent). Confirm the note, then ask ONCE: 'Soll ich {meant_for} Bescheid "
                  f"geben?' On her yes call delegate_to_partner with this same title — it "
                  f"converts this entry, never a twin. If she doesn't answer, it simply "
                  f"stays on her list.")
    return f"task created (id={row['id']}): {args['title']}{extra}"


_CAL_CATS = {"termin", "gesundheit", "schule", "fahrt"}


def _mirror_to_calendar(family, task_id, title, due, category, context=None) -> str:
    """When her Google Calendar is connected WITH write access, an APPOINTMENT she
    tells Luca also lands in that calendar (Lea dictates her week in one voice
    note; retyping it into Google was the load). Appointment = a due with a clock
    time, or an appointment-ish category. Chores/date-only to-dos stay off the
    calendar. Duplicate guard: an event with the same day + overlapping title words
    already in her calendar → link to it, don't create a twin. Returns a note for
    the tool result ('' = nothing happened)."""
    if not due:
        return ""
    from .gcal import get_connection, has_calendar_write, create_event
    from .proactive import _is_dateonly
    conn = get_connection(family["id"])
    if not has_calendar_write(conn):
        return ""
    dateonly = _is_dateonly(due)
    if dateonly and (category or "") not in _CAL_CATS:
        return ""
    from zoneinfo import ZoneInfo
    day = due.astimezone(ZoneInfo("Europe/Berlin")).date()
    words = {w for w in re.findall(r"\w+", title.lower()) if len(w) > 3}
    for ev in fetch_all(
            "select google_event_id, title from calendar_events where family_id=%s "
            "and (starts_at at time zone 'Europe/Berlin')::date = %s", (family["id"], day)):
        ev_words = {w for w in re.findall(r"\w+", (ev["title"] or "").lower()) if len(w) > 3}
        if words and ev_words and (words & ev_words):
            execute("update tasks set google_event_id=%s where id=%s", (ev["google_event_id"], task_id))
            log_event(family["id"], "calendar_event_linked")
            return f" — already in her Google Calendar as „{ev['title']}“ (linked, no duplicate)"
    try:
        ev_id = create_event(conn, title, due, all_day=dateonly, location=None)
    except Exception as e:
        log.error("gcal create crashed: %s", type(e).__name__)
        ev_id = None
    if not ev_id:
        log_event(family["id"], "calendar_event_failed")
        return ""
    execute("update tasks set google_event_id=%s where id=%s", (ev_id, task_id))
    log_event(family["id"], "calendar_event_created")
    return " — also written into her Google Calendar (say „im Kalender ✓“)"


def _create_kid(args, family):
    # Idempotent on the (first) name within a family: a photo + a typed line about the
    # same child created two rows (Clara/Felix, 2026-09-09). Second mention → enrich.
    first = (args.get("name") or "").strip().split(" ")[0]
    existing = fetch_one(
        "select id, name, birthdate, context_freetext from kids where family_id=%s "
        "and lower(split_part(name,' ',1)) = lower(%s) limit 1", (family["id"], first))
    if existing:
        sets, params = [], []
        if args.get("birthdate") and not existing.get("birthdate"):
            sets.append("birthdate=%s"); params.append(args["birthdate"])
        if (args.get("context") or "").strip():
            merged = ((existing.get("context_freetext") or "") + " · " + args["context"].strip()).strip(" ·")
            sets.append("context_freetext=%s"); params.append(merged[:1000])
        if sets:
            execute(f"update kids set {', '.join(sets)} where id=%s", (*params, existing["id"]))
        return (f"kid already known: {existing['name']} (id={existing['id']}) — "
                f"{'details added' if sets else 'nothing new'}; do NOT announce a new child")
    row = execute(
        "insert into kids (family_id, name, birthdate, context_freetext) values (%s,%s,%s,%s) returning id",
        (family["id"], args["name"], args.get("birthdate"), args.get("context")),
    )
    return f"kid added (id={row['id']}): {args['name']}"


def _create_friend(args, family):
    kid = execute(  # find the kid by name within this family
        "select id from kids where family_id = %s and lower(name) = lower(%s) limit 1",
        (family["id"], args["kid_name"]),
    )
    if not kid:
        return f"error: no child named {args['kid_name']} found — confirm the child first"
    execute(
        "insert into friends (kid_id, name, source) values (%s,%s,%s)",
        (kid["id"], args["friend_name"], args.get("source")),
    )
    return f"friend saved: {args['friend_name']} (friend of {args['kid_name']})"


def _update_task(args, family):
    """Refine an existing open task in place — the duplicate-guard's action arm.
    Matches like _close_task; on no match returns the open titles so the model can
    fall back to create_task instead of losing the capture."""
    title = (args.get("title") or "").strip()
    if not title:
        return "error: need the task's title (or a clear part of it)."
    task = fetch_one(
        "select id, title, context, due, remind_at, recur, google_event_id, status from tasks where family_id=%s "
        "and status in ('open','delegated','chasing','suggested') "
        "and lower(title) like lower(%s) order by created_at desc limit 1",
        (family["id"], f"%{title}%"))
    if not task:
        open_titles = [t["title"] for t in fetch_all(
            "select title from tasks where family_id=%s and status in "
            "('open','delegated','chasing') and recur is null order by due", (family["id"],))]
        return ("error: no open task matches — if this is genuinely new, use "
                f"create_task. Open tasks: {'; '.join(open_titles) or '(none)'}")
    from .family import fmt_berlin
    sets, params, notes = ["updated_at=now()"], [], []
    if (args.get("new_title") or "").strip():
        sets.append("title=%s"); params.append(args["new_title"].strip()[:200])
    if (args.get("add_context") or "").strip():
        merged = ((task.get("context") or "") + " · " + args["add_context"].strip()).strip(" ·")
        sets.append("context=%s"); params.append(merged[:1000])
    new_remind = _parse_dt((args.get("new_remind_at") or "").strip() or None)
    if (args.get("new_remind_at") or "").strip() and not new_remind:
        return "error: new_remind_at is not a valid ISO date/time — nothing changed."
    if (args.get("new_due") or "").strip():
        new_due = _parse_dt(args["new_due"].strip())
        if not new_due:
            return "error: new_due is not a valid ISO date/time — nothing changed."
        sets.append("due=%s"); params.append(new_due)
        notes.append(f"due now {fmt_berlin(new_due)}")
        if task.get("google_event_id"):
            from .gcal import get_connection, has_calendar_write, move_event
            from .proactive import _is_dateonly
            conn = get_connection(family["id"], task["google_event_id"])
            moved = False
            if has_calendar_write(conn):
                try:
                    moved = move_event(conn, task["google_event_id"], new_due, all_day=_is_dateonly(new_due))
                except Exception as e:
                    log.error("gcal move crashed: %s", type(e).__name__)
            notes.append("moved in her Google Calendar too" if moved else
                         "NOT moved in her Google Calendar (failed) — tell her to move it there herself")
            log_event(family["id"], "calendar_event_moved" if moved else "calendar_event_move_failed")
        if not new_remind and not task.get("recur"):
            # A moved due re-seeds the reminder — a fired one-shot has remind_at NULL,
            # which used to leave "Morgen um 8 kommt die Erinnerung ✓" with no timer.
            new_remind = derive_remind_at(new_due)
    if new_remind:
        from datetime import datetime, timezone
        if new_remind <= datetime.now(timezone.utc):
            return "error: that reminder time is already in the past — ask for a later one; nothing changed."
        sets.append("remind_at=%s"); params.append(new_remind)
        notes.append(f"reminder now {fmt_berlin(new_remind)}")
    if (args.get("chase_cadence") or "").strip():
        from .proactive import next_cadence_slot, describe_cadence
        cad = normalize_cadence(args["chase_cadence"])
        if args["chase_cadence"].strip().lower() in ("none", "default"):
            sets.append("chase_cadence=null"); notes.append("partner reminders back to the default follow-up")
        elif not cad:
            return "error: cadence not understood — weekdays + time like 'mon,thu@09:00'; nothing changed."
        else:
            slot = next_cadence_slot(cad)
            sets.append("chase_cadence=%s"); params.append(cad)
            sets.append("remind_at=%s"); params.append(slot)
            notes.append(f"partner reminded {describe_cadence(cad)}, next {fmt_berlin(slot)}")
    if args.get("remind_partner_too") is not None:
        if args["remind_partner_too"] and not family.get("partner_phone"):
            return "error: no partner number on file — only the manager can be reminded; tell her honestly."
        sets.append("remind_partner_too=%s"); params.append(bool(args["remind_partner_too"]))
    if (task.get("status") in ("delegated", "chasing") and not task.get("remind_at")
            and not new_remind and not (args.get("chase_cadence") or "").strip()
            and family.get("partner_phone") and not family.get("partner_opt_out_at")):
        # She touched a delegated task whose chase was parked (relay blocker) → it's
        # live again: resume the partner follow-up from the first ladder step.
        from .proactive import CHASE_STEPS
        sets.append(f"remind_at = now() + interval '{CHASE_STEPS[0]['day']} days'")
        notes.append("partner follow-up resumed")
    if len(sets) == 1:
        return f"nothing to change on „{task['title']}“ — task already matches."
    execute(f"update tasks set {', '.join(sets)} where id=%s", (*params, task["id"]))
    log_event(family["id"], "task_updated")
    return (f"updated: „{task['title']}“"
            + (f" → „{args['new_title'].strip()}“" if (args.get('new_title') or '').strip() else "")
            + (f" ({'; '.join(notes)})" if notes else "")
            + (" — say exactly this reminder time, nothing else" if new_remind else ""))


def _inform_partner(args, family, ctx):
    """Info-only message to the partner — no task row, no chase (2026-09-04: an
    'Info:' handoff went through delegate_to_partner and entered the chase; the
    partner got 'schon erledigt?' about a notification)."""
    msg = (args.get("message") or "").strip()
    if not msg:
        return "error: empty message."
    if not family.get("partner_phone"):
        return "error: no partner number on file."
    if family.get("partner_opt_out_at"):
        return "error: the partner opted out of messages — tell the manager honestly."
    from .whatsapp import IS_360
    send_to = (ctx or {}).get("send_to") or (lambda _p, _t: None)
    send_template = (ctx or {}).get("send_template")
    if IS_360 and send_template and not partner_in_window(family["id"]):
        sent_ok = send_template(family["partner_phone"], "reminder_manager",
                                [family.get("partner_name") or "du", msg[:180]])
    else:
        sent_ok = send_to(family["partner_phone"], msg)
    if not sent_ok:
        return "error: could not deliver — do NOT claim the partner was informed."
    save_message(family["id"], "assistant", msg, party="partner")
    log_event(family["id"], "partner_informed")
    return f"info delivered to {family.get('partner_name') or 'partner'} — no task created, nothing will be chased."


def _save_family_note(args, family, ctx=None):
    """Durable benign-logistics knowledge, visible in BOTH threads (Jonas's
    'Information bereithalten' ask, 2026-09-03). Deliberately separate from
    kids.context_freetext — that field holds onboarding intimacies that must
    never leak into the partner thread."""
    about = (args.get("about") or "Familie").strip()[:80]
    note = (args.get("note") or "").strip()
    if not note:
        return "error: empty note."
    n = fetch_one("select count(*) as n from family_notes where family_id=%s", (family["id"],))
    if n and n["n"] >= 60:
        return ("error: note limit reached — ask which old notes to clear first "
                "(they're listed in your context).")
    party = (ctx or {}).get("party") or "manager"
    first = not fetch_one("select 1 from family_notes where family_id=%s limit 1", (family["id"],))
    execute("insert into family_notes (family_id, about, note, source_party) values (%s,%s,%s,%s)",
            (family["id"], about, note[:600], party))
    log_event(family["id"], "family_note_saved")
    tip = ((" FIRST note ever — append this one sentence to your confirmation, verbatim: "
            + ("„Übrigens: Solche Notizen könnt ihr beide jederzeit abfragen.“" if family.get("partner_phone")
               else "„Übrigens: Solche Notizen kannst du jederzeit abfragen.“")) if first else "")
    return f"note saved ({about}): visible to both — answer questions about it from your context from now on.{tip}"


def _create_partner_reminder(args, family, ctx=None):
    """Partner's own reminder (Poke pattern: jot it in chat, Luca carries it).
    Shared by default (source='partner_said' — on the family list for both);
    'nur für mich' → source='partner_private', hidden from every manager surface.
    Either way: delivered to HIM, never chased."""
    title = (args.get("title") or "").strip()
    if not title:
        return "error: need a title."
    if (args.get("category") or "").strip().lower() == "einkauf" and not args.get("due") \
            and not args.get("private"):
        from . import blocks
        added, skipped = blocks.shopping_add(family, "partner", [title])
        blocks.touch(ctx, "shopping", added)
        if skipped:
            return f"already on the Einkaufsliste: {skipped[0]} — nothing added{_LIST_LEAD_NOTE}"
        return f"reminder saved (on the shared Einkaufsliste): „{title}“{_LIST_LEAD_NOTE}"
    remind_at, due = args.get("remind_at"), _parse_dt(args.get("due"))
    if not remind_at and due:
        # Same default as the manager side (derive_remind_at: evening before, never at
        # night). The old flat due−12h survived here and put the HNO-Termin reminder for
        # BOTH parents at 03:00 (Tim, 2026-10-02).
        r = derive_remind_at(due)
        remind_at = r.isoformat() if r else None
    source = "partner_private" if args.get("private") else "partner_said"
    first = not fetch_one(
        "select 1 from tasks where family_id=%s "
        "and source in ('partner_said','partner_private') limit 1", (family["id"],))
    # remind_partner_too on a PARTNER-owned note means "the other parent too" —
    # here: the manager gets a deterministic copy of each reminder stage.
    both = bool(args.get("remind_both")) and source == "partner_said"
    execute(
        "insert into tasks (family_id, title, assignee, status, source, due, remind_at, category, remind_partner_too) "
        "values (%s,%s,'partner','open',%s,%s,%s,%s,%s)",
        (family["id"], title[:200], source, due, remind_at,
         (args.get("category") or "sonstiges")[:20], both))
    log_event(family["id"], "partner_reminder_created")
    when = (" — ich erinnere euch beide rechtzeitig" if both else
            " — ich erinnere dich rechtzeitig") if remind_at else ""
    vis = "nur für dich" if source == "partner_private" else "steht auf eurer gemeinsamen Liste"
    note = (" FIRST reminder ever — append this one sentence to your confirmation, "
            "verbatim: „Übrigens: Was du dir hier notierst, landet auf eurer "
            "gemeinsamen Liste — soll's mal nur für dich sein, sag einfach ‚nur für "
            "mich‘.“" if first else "")
    return f"reminder saved ({vis}): „{title}“{when}.{note}"


def _close_task(args, family, new_status: str, closed_via: str = None, ctx=None):
    """Manager-side complete/cancel. Matches an open task by (partial) title; if the
    title matches nothing, returns the open titles so the model can ask instead of
    guessing. Completing a HANDED-OFF task also ends the partner chase (status
    leaves the delegated/chasing set)."""
    title = (args.get("title") or "").strip()
    if not title:
        return "error: need the task's title (or a clear part of it)."

    class _Ambiguous(Exception):
        pass

    def _match(t):
        rows = fetch_all(
            "select id, title, due from tasks where family_id=%s "
            "and status in ('open','delegated','chasing','suggested') "
            "and lower(title) like lower(%s) order by created_at desc limit 5",
            (family["id"], f"%{t}%"),
        )
        if len(rows) > 1:
            exact = [r for r in rows if r["title"].strip().lower() == t.strip().lower()]
            if len(exact) == 1:
                return exact[0]
            listing = "; ".join(r["title"] for r in rows)
            raise _Ambiguous(listing)
        return rows[0] if rows else None

    # Already closed with this title → success, not a phantom "not found" (a second
    # "danke, erledigt" turn must not produce "ich finde X nicht").
    done_row = fetch_one(
        "select title from tasks where family_id=%s and status in ('done','cancelled') "
        "and lower(title) like lower(%s) and updated_at > now() - interval '3 days' "
        "order by updated_at desc limit 1", (family["id"], f"%{title}%"))
    try:
        task = _match(title)
    except _Ambiguous as amb:
        return (f"error: several open tasks match '{title}': {amb}. Ask which one she means "
                f"— do not close any of them.")
    if not task and done_row:
        return f"already done: {done_row['title']} — nothing to change; treat as success, no apology."

    if not task:
        # She often quotes titles as DISPLAYED ("… — Mi, 23.7.") while the stored title
        # says "— Mi 23. Juli" — strip a trailing date/weekday fragment and retry.
        import re
        stripped = re.sub(r"\s*[—–\-,(]+\s*(am\s+)?(Mo|Di|Mi|Do|Fr|Sa|So)[a-zäöü]*\.?,?"
                          r"[\s\d.,:]*[A-Za-zäöüÄÖÜ]*\.?\)?\s*$", "", title).strip()
        if len(stripped) >= 3 and stripped != title:
            task = _match(stripped)
    if not task:
        # Last resort: all significant words of the request appear in one open title.
        words = [w for w in re.findall(r"[\wäöüÄÖÜß]+", title.lower()) if len(w) > 3]
        if words:
            cands = fetch_all(
                "select id, title from tasks where family_id=%s "
                "and status in ('open','delegated','chasing','suggested')", (family["id"],))
            hits = [c for c in cands if all(w in c["title"].lower() for w in words[:3])]
            if len(hits) == 1:
                task = hits[0]
    if not task:
        open_titles = [t["title"] for t in fetch_all(
            "select title from tasks where family_id=%s "
            "and status in ('open','delegated','chasing','suggested') "
            "order by created_at desc limit 10", (family["id"],))]
        listing = "; ".join(open_titles) or "(none open)"
        return f"error: no open task matches '{title}'. Currently open: {listing}. Ask which one she means."
    # A FUTURE appointment matched only loosely → don't close it on a guess ("Arzt und
    # Fleisch abholen ist erledigt" closed "Eltern zu Besuch" hours before the visit).
    if new_status == "done" and task.get("due"):
        from datetime import datetime, timezone, timedelta
        loose = task["title"].strip().lower() != title.strip().lower()
        if loose and task["due"] > datetime.now(timezone.utc) + timedelta(hours=2):
            from .family import fmt_berlin
            return (f"error: „{task['title']}“ is a future appointment ({fmt_berlin(task['due'])}) and "
                    f"'{title}' matched it only loosely — do NOT close it; ask if she really means it.")
    execute("update tasks set status=%s, closed_via=%s, remind_at=null, updated_at=now() where id=%s",
            (new_status, closed_via, task["id"]))
    log_event(family["id"], "task_completed" if new_status == "done" else "task_cancelled")
    verb = "completed" if new_status == "done" else "cancelled"
    closed = fetch_one("select category, assignee, due from tasks where id=%s", (task["id"],)) or {}
    if closed.get("category") == "einkauf" and not closed.get("due"):
        from . import blocks
        blocks.touch(ctx, "shopping")
    elif closed.get("assignee") == "partner":
        from . import blocks
        blocks.touch(ctx, "delegations")
    cal = ""
    if new_status != "done":
        ev_id = fetch_one("select google_event_id from tasks where id=%s", (task["id"],)).get("google_event_id")
        if ev_id:
            from .gcal import get_connection, has_calendar_write, delete_event
            conn = get_connection(family["id"], ev_id)
            ok = False
            if has_calendar_write(conn):
                try:
                    ok = delete_event(conn, ev_id)
                except Exception as e:
                    log.error("gcal delete crashed: %s", type(e).__name__)
            cal = (" — removed from her Google Calendar too" if ok else
                   " — could NOT remove it from her Google Calendar; tell her to delete it there")
    return f"{verb}: {task['title']}{cal}"


def _send_app_link(family, purpose: str = "update"):
    """Luca IS the login — send her personal web-app link as a tappable button (raw-URL
    text fallback). No password, no account, no support desk. The interactive send goes
    to her manager number directly (whatsapp.py is the send boundary).
    purpose='connect_email' appends #connect → the web app opens straight in the
    'Verbindung hinzufügen' dialog (Gmail/Outlook)."""
    from .webauth import app_link
    from .whatsapp import send_cta_url, send_message
    phone = family["manager_phone"]
    link = app_link(family["id"])
    if purpose in ("connect", "connect_email"):
        link += "#connect"
        body = "Hier kannst du Google verbinden — Kalender und Postfach, du entscheidest, was:"
        btn, footer = "Google verbinden", "Jederzeit trennbar"
    else:
        body = "Hier ist dein Überblick:"
        btn, footer = "Überblick öffnen", "Nur für dich"
    ok = send_cta_url(phone, body, btn, link, footer=footer)
    if not ok:
        ok = send_message(phone, f"{body}\n\n👉 {link}")
    if not ok:
        return ("error: the link could NOT be delivered (provider rejected the send). "
                "Tell her honestly that sending the link failed and she should try "
                "again in a moment — do NOT claim it was sent.")
    save_message(family["id"], "assistant", "Login-Link geschickt (Button)", party="manager")
    log_event(family["id"], "app_link_sent")
    if purpose == "connect_email":
        return ("The connect link was sent as a button — it opens directly in the "
                "'Verbindung hinzufügen' dialog (Google/Outlook). Reply with ONE short "
                "line: tap the button, takes a minute, read-only, disconnect anytime.")
    return ("Her personal login link was sent as a button. There is NO password and NO "
            "support — YOU are the login. Reply with ONE short warm line: tell her to "
            "tap the button above, that the link is just for her and lasts ~2 days.")


def _set_pause(args, family):
    paused = bool(args.get("paused"))
    if paused:
        execute("update families set paused_at = now() where id = %s", (family["id"],))
        return ("paused: Luca sends nothing proactively (no reminders, no brief) until "
                "resumed. Confirm in ONE short warm line that you'll be quiet and she "
                "can write anytime.")
    execute("update families set paused_at = null where id = %s", (family["id"],))
    return "resumed: proactive messages (reminders, brief) are back on. Confirm briefly."


def _partner_opt_out(family, ctx):
    """Partner said STOP → honor it immediately: flag the family, stop all chase
    timers, and quietly tell the manager (window-guarded) so she knows Luca can't
    reach him anymore."""
    execute("update families set partner_opt_out_at = now() where id = %s", (family["id"],))
    execute("update tasks set remind_at = null, updated_at = now() "
            "where family_id = %s and assignee = 'partner' and status in ('delegated','chasing')",
            (family["id"],))
    partner_name = family.get("partner_name") or "Dein Partner"
    note = (f"Kurzer Hinweis: {partner_name} möchte keine Nachrichten mehr von mir. "
            f"Abgegebene Aufgaben behalte ich für dich im Überblick, aber ich schreibe "
            f"ihn nicht mehr an.")
    send_to = ctx.get("send_to") or (lambda _p, _t: None)
    send_template = ctx.get("send_template")
    from .whatsapp import IS_360
    if IS_360 and send_template and not manager_in_window(family["id"]):
        sent_ok = send_template(family["manager_phone"], "reminder_manager",
                                [family["manager_name"], note])
    else:
        sent_ok = send_to(family["manager_phone"], note)
    if sent_ok:  # history only holds what actually reached her
        save_message(family["id"], "assistant", note, party="manager")
    log_event(family["id"], "partner_opted_out")  # the opt-out itself ALWAYS logs
    return ("opt-out saved — the partner will get NO further messages from Luca. "
            "Confirm kindly in one short line, no persuasion.")


def _save_plz(args, family):
    plz = "".join(c for c in (args.get("plz") or "") if c.isdigit())[:5]
    if len(plz) != 5:
        return "error: that doesn't look like a 5-digit PLZ — ask once more, kindly."
    from .geo import bundesland_from_plz
    bl = bundesland_from_plz(plz)
    execute("update families set plz=%s, bundesland=coalesce(%s, bundesland) where id=%s",
            (plz, bl, family["id"]))
    log_event(family["id"], "plz_saved_via_chat")
    return f"home saved: PLZ {plz}" + (f" ({bl})" if bl else "")


def _save_partner(args, family):
    """Chat-side partner setup (the wizard no longer collects this). Name alone is
    enough to start; a normalized WhatsApp number unlocks delegation."""
    name = (args.get("name") or "").strip()[:80]
    if not name:
        return "error: need at least the partner's name."
    phone = None
    if args.get("phone"):
        from .onboarding import normalize_phone
        phone = normalize_phone(args["phone"])
        # Guard: a partner number can't be her own number, nor a number that already
        # has its own Luca account (manager) — that collision breaks routing (one
        # WhatsApp number = one identity). Tell her plainly, don't save it.
        if phone == family.get("manager_phone"):
            return ("error: das ist ihre EIGENE Nummer — der Partner braucht eine andere. "
                    "Sag ihr das freundlich.")
        if fetch_one("select 1 from families where manager_phone=%s limit 1", (phone,)):
            return ("error: diese Nummer gehört schon zu einem eigenen Luca-Konto und kann "
                    "nicht gleichzeitig Team-Nummer sein. Bitte um eine andere Nummer.")
    execute(
        "update families set partner_name=%s, "
        "partner_phone=coalesce(%s, partner_phone), "
        "partner_role=coalesce(%s, partner_role), partner_opt_out_at=null where id=%s",
        (name, phone, (args.get("relation") or "").strip()[:40] or None, family["id"]),
    )
    log_event(family["id"], "partner_saved_via_chat")
    return (f"partner saved: {name}" + (f", number {phone}" if phone else ", no number yet — "
            "delegation needs one; ask for it only when she wants to hand something off"))


def _set_voice_mode(args, family, ctx):
    from .voice import voice_out_available
    from .proactive import start_voice_session, start_partner_voice_session
    if ctx.get("party") == "partner":
        if not bool(args.get("enabled")):
            execute("update families set partner_voice_until=null where id=%s", (family["id"],))
            return "voice mode OFF: replies are text again. Confirm in one short line."
        if not voice_out_available():
            return ("error: voice notes can't be sent on this deployment — say so "
                    "honestly in one line.")
        how = start_partner_voice_session(family, ctx.get("send_to") or (lambda p, t: False))
        return ("their list was just sent as a voice note and voice mode is on for this "
                "conversation (it ends by itself). Reply with ONE short line, nothing else."
                if how == "voice" else
                "the voice note could not be produced; they already got an honest one-liner. "
                "Do not promise a retry time.")
    if not bool(args.get("enabled")):
        execute("update families set voice_until=null where id=%s", (family["id"],))
        log_event(family["id"], "voice_session_ended")
        return "voice mode OFF: replies are text again. Confirm in one short line."
    if not voice_out_available():
        return ("error: voice notes can't be sent on this deployment — tell her "
                "honestly that Sprachnotiz updates aren't available just yet.")
    how = start_voice_session(family, ctx.get("send_to") or (lambda p, t: False))
    if how == "voice":
        return ("today's update was just sent to her as a voice note and voice mode is "
                "on for this conversation (her voice notes get voice replies; it ends "
                "by itself). Reply with ONE short line, nothing else.")
    if how == "text":
        return ("the voice note could not be produced right now; she already got an "
                "honest one-line note about it. Do not promise a retry time.")
    return ("no recent update to read aloud (none in the last 24h). Say so briefly; "
            "her next daily update can be heard with a 👍.")


def _set_preference(args, family):
    execute(
        "update families set tone_preference = %s where id = %s",
        (args["preference"], family["id"]),
    )
    if args.get("overdue") in ("ask", "auto_done"):
        auto = args["overdue"] == "auto_done"
        execute("update families set auto_close_overdue=%s where id=%s", (auto, family["id"]))
        if auto:
            # honour it right away: whatever is already past due goes quietly
            execute("update tasks set status='done', closed_via='auto_done', remind_at=null, updated_at=now() "
                    "where family_id=%s and assignee!='partner' and status='open' and recur is null "
                    "and due is not null and due < now() - interval '1 day'", (family["id"],))
        return (f"preference saved: {args['preference']} — overdue items are now "
                f"{'checked off quietly on the day after they were due (no clean-up questions)' if auto else 'asked about again (default)'}. "
                f"Confirm in ONE line, exactly that behaviour.")
    mode = args.get("mail_suggestions")
    if mode in ("normal", "weekly", "off"):
        # the per-stream mail valve: quiet on suggestions without touching Pause,
        # reminders or the brief itself (ATC metering, not airspace closure)
        execute("update families set mail_suggestion_mode = %s where id = %s",
                (mode, family["id"]))
        return (f"preference saved: {args['preference']} — mail suggestions set to "
                f"'{mode}' (weekly = one weekly batch only, off = never proactive; "
                f"they stay visible in her overview either way). Confirm in one line.")
    return f"preference saved: {args['preference']}"


def send_partner_handoff(family: dict, title: str, ctx: dict) -> bool:
    """Hand a task to the partner. TRUE FIRST CONTACT introduces Luca (automated,
    names the manager as the reason, STOP opt-out); every later hand-off skips the
    re-introduction — the partner knows Luca by then. Free-form inside WhatsApp's
    24h window / on the sandbox; OUTSIDE the window on 360dialog the approved
    templates carry it: lucapartnerhandoff (intro) / partnertask (repeat), both
    {{1}}=partner, {{2}}=manager, {{3}}=task. Shared by the delegate tool and the
    web app's delegate action."""
    partner_phone = family.get("partner_phone")
    partner_name = family.get("partner_name") or "du"
    manager_name = family["manager_name"]
    known = bool(fetch_one(
        "select 1 from messages where family_id=%s and party='partner' limit 1",
        (family["id"],)))
    if known:
        msg = (
            f"Hey {partner_name}! {manager_name} hat mir eine neue Aufgabe für dich "
            f"mitgegeben: {title}. Sag einfach kurz Bescheid, wenn's erledigt ist — "
            f"und wenn du mal wissen willst, was grad alles ansteht, frag einfach."
        )
    else:
        msg = (
            f"Hey {partner_name}! Ich bin Luca — ein automatischer Helfer, der "
            f"{manager_name} ein bisschen mit der Familien-Orga unterstützt. "
            f"{manager_name} wollte dich an was erinnern: {title}. "
            f"Sag mir einfach kurz Bescheid, wenn's erledigt ist — und wenn du mal "
            f"wissen willst, was grad ansteht, frag einfach. Keine Nachrichten von "
            f"mir? Schreib einfach STOP."
        )
    send_to = ctx.get("send_to") or (lambda _p, _t: None)
    send_template = ctx.get("send_template")
    from .whatsapp import IS_360
    if IS_360 and send_template and not partner_in_window(family["id"]):
        tpl = "partnertask" if known else "lucapartnerhandoff"
        sent_ok = send_template(partner_phone, tpl, [partner_name, manager_name, title])
    else:
        sent_ok = send_to(partner_phone, msg)
    save_message(family["id"], "assistant", msg, party="partner")  # thin reference
    if sent_ok and not (IS_360 and send_template and not partner_in_window(family["id"])):
        # A hand-off just landed in his window — the one moment a spoken rundown is
        # worth offering (separate message, ≤ once a day, never after STOP).
        from .proactive import maybe_partner_voice_ask
        maybe_partner_voice_ask(family, send_to)
    return bool(sent_ok)


def _delegate_to_partner(args, family, ctx):
    """Create the delegated task and message the partner (neutral, self-identifying,
    with a STOP option). The partner installs nothing — they just reply on WhatsApp."""
    partner_phone = family.get("partner_phone")
    partner_name = family.get("partner_name") or "dein Partner"
    if not partner_phone:
        return ("error: no partner phone on file — can't message them. Ask the "
                "manager for the partner's WhatsApp number first.")
    if family.get("partner_opt_out_at"):
        return (f"error: {partner_name} has opted out of messages from Luca (STOP). "
                "You must NOT message him. Tell the manager honestly — offer to save "
                "the task for HER list instead.")

    # Seed the chase clock: first nudge fires after the partner's first silent window —
    # or, when the manager NAMED a rhythm, at the next slot of that rhythm.
    from .proactive import CHASE_STEPS, next_cadence_slot, describe_cadence
    cadence = normalize_cadence(args.get("cadence"))
    if args.get("cadence") and not cadence:
        return ("error: cadence not understood — use weekdays + time like 'mon,thu@09:00' "
                "(mon..sun). Ask her once, or delegate without a cadence.")
    first_days = CHASE_STEPS[0]["day"]
    # Capture-first: if she just noted this for her own list ("für X gedacht"), or the
    # same thing is already an open item of hers, CONVERT that row into the hand-off
    # instead of inserting a twin (2026-10-06).
    title_l = (args["title"] or "").strip().lower()
    existing = fetch_one(
        "select id, context, due from tasks where family_id=%s and assignee='manager' and status='open' "
        "and recur is null and created_at > now() - interval '7 days' "
        "and (lower(title) = %s or lower(title) like %s or %s like '%%' || lower(title) || '%%') "
        "order by created_at desc limit 1",
        (family["id"], title_l, f"%{title_l}%", title_l)) if title_l else None
    if existing:
        ctx_old = (existing.get("context") or "").replace("für " + partner_name + " gedacht — noch nicht übergeben", "").strip(" ·")
        new_ctx = " · ".join(x for x in (ctx_old, args.get("context")) if x) or None
        execute(
            "update tasks set assignee='partner', status='delegated', context=%s, due=coalesce(%s, due), "
            "remind_at=%s, chase_cadence=%s, updated_at=now() where id=%s",
            (new_ctx[:1000] if new_ctx else None, args.get("due"),
             next_cadence_slot(cadence) if cadence else None, cadence, existing["id"]))
        row = {"id": existing["id"]}
    else:
        row = execute(
            f"""insert into tasks (family_id, title, context, assignee, due, status, source, remind_at, chase_cadence)
               values (%s,%s,%s,'partner',%s,'delegated','said', %s, %s)
               returning id""",
            (family["id"], args["title"], args.get("context"), _parse_dt(args.get("due")),
             next_cadence_slot(cadence) if cadence else None, cadence),
        )
    if not cadence:
        execute(f"update tasks set remind_at = now() + interval '{first_days} days' where id=%s", (row["id"],))
    cadence_note = f" — {partner_name} wird {describe_cadence(cadence)} erinnert, bis es erledigt ist" if cadence else ""

    sent_ok = send_partner_handoff(family, args["title"], ctx)
    log_event(family["id"], "task_delegated")
    from . import blocks
    blocks.touch(ctx, "delegations")   # the hand-off exists either way — show it
    if not sent_ok:
        # NEVER claim the partner was messaged when the provider refused the send
        # (template still in review, delivery error). The chase timer stays set, so
        # Luca retries automatically — but the manager must hear the truth now.
        return (f"task saved (id={row['id']}), BUT the message to {partner_name} could "
                f"NOT be delivered right now (temporary sending problem). Tell the "
                f"manager honestly that he hasn't received it yet and that you'll "
                f"keep trying automatically — do NOT claim he was messaged.")
    return f"delegated (id={row['id']}) to {partner_name} and messaged them: {args['title']}{cadence_note}"


_WD = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_WD_ALIAS = {"mo": "mon", "di": "tue", "mi": "wed", "do": "thu", "fr": "fri", "sa": "sat", "so": "sun",
             "montag": "mon", "dienstag": "tue", "mittwoch": "wed", "donnerstag": "thu",
             "freitag": "fri", "samstag": "sat", "sonntag": "sun"}


def normalize_cadence(raw) -> str | None:
    """'Mo,Do@9' / 'mon, thu @ 09:00' / 'freitag' → 'mon,thu@09:00' or None if unusable."""
    if not raw or str(raw).strip().lower() in ("none", "null", "default", "-"):
        return None
    txt = str(raw).strip().lower().replace(" ", "")
    days_part, _, time_part = txt.partition("@")
    days = []
    for d in days_part.replace(";", ",").split(","):
        d = _WD_ALIAS.get(d, d[:3])
        if d in _WD and d not in days:
            days.append(d)
    if not days:
        return None
    hh, mm = 9, 0
    if time_part:
        try:
            h, _, m = time_part.replace("uhr", "").partition(":")
            hh, mm = int(h), int(m or 0)
        except ValueError:
            return None
        if not (0 <= hh < 24 and 0 <= mm < 60):
            return None
    days.sort(key=_WD.index)
    return f"{','.join(days)}@{hh:02d}:{mm:02d}"


_CLOSE_WORDS = re.compile(
    r"erledigt|gemacht|fertig|geschafft|hab ich|habe ich|ist durch|done|weg\b|runter|"
    r"streich|lösch|loesch|raus|entfern|abhaken|abgehakt|brauch\w* nicht|nicht mehr|"
    r"doch nicht|vergiss|storn|absag|verschieb|passt|^ja\b|^jo\b|^jep|^jup|ok|👍|✓|✔|check",
    re.I)


def _message_asks_to_close(user_text: str, title: str) -> bool:
    """Only the CURRENT message may close or drop something: it either carries closing/
    dropping wording, or names the item. A model re-running an earlier request from
    the history (2026-10-05: 'Hin oder rück fahrt?' cancelled 'Bolognese') fails both."""
    text = (user_text or "").strip().lower()
    if not text:
        return True   # no text known (older call sites, photo-only turn) → don't block
    if _CLOSE_WORDS.search(text):
        return True
    words = [w for w in re.findall(r"[a-zäöüß0-9]{3,}", (title or "").lower())]
    return any(w in text for w in words)


def _mark_task_done(args, family, ctx):
    """Partner says it's done → close the task and tell the manager (closing the loop)."""
    title = (args or {}).get("title")
    open_tasks = fetch_all(
        "select id, title, source, status, category, due from tasks where family_id=%s and assignee='partner' "
        "and (status in ('delegated','chasing') "
        "     or (status='open' and source in ('partner_said','partner_private'))) "
        "order by created_at desc",
        (family["id"],),
    )
    if title:
        task = next((t for t in open_tasks if title.lower() in t["title"].lower()), None)
    elif len(open_tasks) == 1:
        task = open_tasks[0]
    elif len(open_tasks) > 1:
        # Bare "erledigt" right after a nudge obviously means the nudged item
        # (2026-09-04: "Erledigt" after the Handwerker reminder hit the several-open
        # error and the model faked success). If the LAST assistant message in this
        # thread names exactly one open item, close that one.
        last = fetch_one(
            "select content from messages where family_id=%s and party='partner' "
            "and role='assistant' order by created_at desc limit 1", (family["id"],))
        matches = ([t for t in open_tasks
                    if any(w in (last["content"] or "").lower()
                           for w in [t["title"].lower()[:24]])] if last else [])
        if len(matches) == 1:
            task = matches[0]
        else:
            listing = "; ".join(t["title"] for t in open_tasks)
            return (f"error: several tasks are open ({listing}) — NOTHING was closed. "
                    f"Ask briefly which one they mean; never confirm a close that "
                    f"didn't happen.")
    else:
        task = None
    if not task:
        return "error: no open delegated task found to close."

    own_reminder = task.get("source") in ("partner_said", "partner_private")
    cancelled = bool((args or {}).get("cancel"))
    if not _message_asks_to_close((ctx or {}).get("user_text"), task["title"]):
        log_event(family["id"], "close_blocked_stale")
        return (f"error: the partner's CURRENT message does not ask to close or drop "
                f"„{task['title']}“ — NOTHING was changed. Answer what they actually "
                f"wrote (a question about something {family.get('manager_name') or 'the manager'} "
                f"shared → relay_to_manager); never act on earlier messages again.")
    if own_reminder:
        # His own reminder: close (or drop) QUIETLY. No manager notification —
        # for a private reminder that would be a privacy leak, for a shared one
        # it's noise (the list state updates by itself).
        execute("update tasks set status=%s, closed_via=%s, remind_at=null, updated_at=now() where id=%s",
                ("cancelled" if cancelled else "done",
                 "dropped" if cancelled else "partner_confirmed", task["id"]))
        log_event(family["id"], "partner_reminder_closed")
        if task.get("category") == "einkauf" and not task.get("due"):
            from . import blocks
            blocks.touch(ctx, "shopping")
        verb = "removed" if cancelled else "closed"
        return f"{verb} their own reminder '{task['title']}' — quietly, no notification to anyone."
    if cancelled:
        return ("error: this task was handed over by the manager — the partner can't "
                "remove it. Offer to pass word along instead (relay_to_manager, e.g. "
                "'das ist doppelt/hat sich erledigt') so the manager can clean it up.")

    execute("update tasks set status='done', closed_via='partner_confirmed', updated_at=now() where id=%s", (task["id"],))
    log_event(family["id"], "task_closed_loop")

    # Close the loop back to the manager — she never had to ask. Outside her 24h
    # window a free-form send would silently vanish → use the task_done_manager
    # template ({{1}}=manager, {{2}}=task).
    partner_name = family.get("partner_name") or "Dein Partner"
    note = f"{partner_name} hat erledigt: {task['title']} ✓"
    send_to = ctx.get("send_to") or (lambda _p, _t: None)
    send_template = ctx.get("send_template")
    from .whatsapp import IS_360
    if IS_360 and send_template and not manager_in_window(family["id"]):
        sent_ok = send_template(family["manager_phone"], "task_done_manager",
                                [family["manager_name"], task["title"]])
    else:
        sent_ok = send_to(family["manager_phone"], note)
    if sent_ok:
        save_message(family["id"], "assistant", note, party="manager")  # shows in manager thread
        return f"closed '{task['title']}' and told {family['manager_name']}."
    return (f"closed '{task['title']}' — but the note to {family['manager_name']} could "
            f"NOT be delivered (send failed); she'll see it in her next overview.")


def _update_partner_reminder(args, family):
    """Partner corrects his own note (2026-09-06: 'Ben Werner heißt er' → model
    said 'ich pass das an' with no tool to do it — the reminder kept the wrong
    name). Own rows only; delegated tasks stay the manager's."""
    title = (args.get("title") or "").strip()
    if not title:
        return "error: need the reminder's title."
    task = fetch_one(
        "select id, title from tasks where family_id=%s and assignee='partner' "
        "and status='open' and source in ('partner_said','partner_private') "
        "and lower(title) like lower(%s) order by created_at desc limit 1",
        (family["id"], f"%{title}%"))
    if not task:
        return "error: no matching own reminder — NOTHING was changed (a handed-over task can't be edited here; offer relay_to_manager)."
    sets, params = ["updated_at=now()"], []
    if (args.get("new_title") or "").strip():
        sets.append("title=%s"); params.append(args["new_title"].strip()[:200])
    if (args.get("new_due") or "").strip():
        sets.append("due=%s"); params.append(args["new_due"].strip())
    if len(sets) == 1:
        return "error: nothing to change — pass new_title or new_due."
    execute(f"update tasks set {', '.join(sets)} where id=%s", (*params, task["id"]))
    log_event(family["id"], "partner_reminder_updated")
    return f"updated „{task['title']}“ — NOW you may confirm the correction."


def _snooze_task(args, family):
    """Partner defers ('morgen') → the chase/reminder actually moves (2026-09-05:
    Luca promised Max a next-day note while the chase sat on Sunday — promises
    must be backed by the schedule)."""
    title = (args.get("title") or "").strip()
    until = (args.get("until") or "").strip()
    if not title or not until:
        return "error: need title and until."
    task = fetch_one(
        "select id, title from tasks where family_id=%s and assignee='partner' "
        "and (status in ('delegated','chasing') or (status='open' and source in "
        "('partner_said','partner_private'))) and lower(title) like lower(%s) "
        "order by created_at desc limit 1", (family["id"], f"%{title}%"))
    if not task:
        return "error: no matching open item — nothing was rescheduled."
    execute("update tasks set remind_at=%s, updated_at=now() where id=%s", (until, task["id"]))
    log_event(family["id"], "task_snoozed")
    return f"next check-in for '{task['title']}' moved to {until} — NOW you may promise to ask again then."


def _relay_to_manager(args, family, ctx):
    """The delegation loop's RETURN PATH: the partner hit a blocker / has a question /
    sends word back. Deliver a neutral one-liner into the manager's thread —
    window-aware (free-form in-window; else the approved remindermanager template
    carries the gist) — and never let the model claim delivery that didn't happen.
    A blocker also pauses the chase: the ball is in the manager's court now."""
    note = (args.get("note") or "").strip()[:300]
    if not note:
        return "error: need a one-sentence note to relay."
    partner_name = family.get("partner_name") or "Dein Partner"
    # Belt-and-suspenders against 'Tim: Tim findet…' — if the model put the
    # partner's name at the start of the note anyway, strip it (the prefix adds it).
    if note.lower().startswith(partner_name.lower()):
        note = note[len(partner_name):].lstrip(" ,:—-") or note
    title = (args.get("title") or "").strip()
    task = None
    if title:
        task = fetch_one(
            "select id, title from tasks where family_id=%s and assignee='partner' "
            "and status in ('delegated','chasing') and lower(title) like lower(%s) "
            "order by created_at desc limit 1",
            (family["id"], f"%{title}%"))
    msg = (f"{partner_name} zu „{task['title']}“: {note}" if task
           else f"{partner_name}: {note}")
    # Once per question: the same open question got relayed THREE times on three
    # unrelated partner turns (Tim, 2026-09-18) — the model re-relays whatever
    # is still unanswered. If a relay about this task went to the manager in the
    # last 24h and she hasn't written since, it stands; don't send it again.
    prefix = f"{partner_name} zu „{task['title']}“:" if task else f"{partner_name}:"
    prior = fetch_one(
        "select created_at from messages where family_id=%s and party='manager' "
        "and role='assistant' and content like %s and created_at > now() - interval '24 hours' "
        "order by created_at desc limit 1", (family["id"], prefix + "%"))
    if prior and not fetch_one(
            "select 1 from messages where family_id=%s and party='manager' and role='user' "
            "and created_at > %s limit 1", (family["id"], prior["created_at"])):
        from .family import fmt_berlin
        return (f"already relayed to {family['manager_name']} at {fmt_berlin(prior['created_at'])}; "
                f"she hasn't answered yet. Do NOT relay again — tell the partner it's with her "
                f"and you'll pass on her answer, then move on to what he actually wrote.")

    send_to = ctx.get("send_to") or (lambda _p, _t: None)
    send_template = ctx.get("send_template")
    from .whatsapp import IS_360
    if IS_360 and send_template and not manager_in_window(family["id"]):
        sent_ok = send_template(family["manager_phone"], "reminder_manager",
                                [family["manager_name"], msg])
    else:
        sent_ok = send_to(family["manager_phone"], msg)
    if not sent_ok:
        return ("error: could NOT deliver the note to the manager right now (send "
                "failed). Tell the partner honestly that passing it on didn't work "
                "and you'll keep trying — do NOT claim it was delivered.")
    save_message(family["id"], "assistant", msg, party="manager")
    if args.get("blocker") and task:
        # Park the partner nudges while the task waits on the manager — a PAUSE, not a
        # stop: it used to set remind_at NULL and nothing ever resumed it (Lego-Abo,
        # 2026-09-18). After the park the chase picks up again on its own.
        from .proactive import BLOCKER_PARK_DAYS
        execute(f"update tasks set remind_at = now() + interval '{BLOCKER_PARK_DAYS} days', "
                f"updated_at=now() where id=%s", (task["id"],))
    log_event(family["id"], "partner_relayed")
    return (f"relayed to {family['manager_name']}: '{msg}'. Confirm to the partner "
            f"in ONE short line that it's passed on"
            + (" and reminders for that task are paused for a few days until she responds."
               if args.get("blocker") else "."))


# ---------------------------------------------------------------------------
# list-product tools (src/blocks.py does the rendering)
# ---------------------------------------------------------------------------
def _shopping_list(args, family, ctx):
    from . import blocks
    action = (args.get("action") or "").strip().lower()
    items = [str(i) for i in (args.get("items") or []) if str(i).strip()]
    party = (ctx or {}).get("party", "manager")
    if action == "add":
        if not items:
            return "error: nothing to add — pass the item names."
        added, skipped = blocks.shopping_add(family, party, items)
        blocks.touch(ctx, "shopping", added)
        parts = []
        if added:
            parts.append(f"added {len(added)}")
        if skipped:
            parts.append("already on it: " + ", ".join(skipped))
        return "Einkaufsliste: " + ("; ".join(parts) or "nothing changed") + _LIST_LEAD_NOTE
    if action in ("bought", "remove"):
        if not items:
            return "error: which items? pass their names."
        if action == "bought":
            cur = blocks.shopping_items(family["id"])
            hit_ids, hit_titles, missing = [], [], []
            for name in items:
                hits = blocks._match_items(cur, name)
                if not hits:
                    missing.append(name)
                hit_ids += [t["id"] for t in hits]
                hit_titles += [t["title"] for t in hits]
                cur = [t for t in cur if t not in hits]
            blocks.close_ids(family["id"], hit_ids, status="done", via="shopping_done")
            removed = hit_titles
        else:
            removed, missing = blocks.shopping_remove(family, items)
        blocks.touch(ctx, "shopping")
        msg = ""
        if removed:
            msg += ("bought: " if action == "bought" else "removed: ") + ", ".join(removed)
        if missing:
            msg += ("; " if msg else "") + "not on the list: " + ", ".join(missing)
        return "Einkaufsliste: " + (msg or "nothing changed") + _LIST_LEAD_NOTE
    if action == "clear_all":
        n = blocks.shopping_clear(family)
        blocks.touch(ctx, "shopping")
        return f"Einkaufsliste: {n} items done, list empty{_LIST_LEAD_NOTE}"
    if action == "clear_stale":
        n = blocks.shopping_clear(family, only_stale=True)
        blocks.touch(ctx, "shopping")
        return f"Einkaufsliste: {n} older items removed{_LIST_LEAD_NOTE}"
    if action == "show":
        blocks.touch(ctx, "shopping")
        n = len(blocks.shopping_items(family["id"]))
        return f"Einkaufsliste has {n} items{_LIST_LEAD_NOTE}"
    return "error: unknown action."


def _show_list(args, family, ctx):
    from . import blocks
    kind = (args.get("kind") or "").strip().lower()
    if kind not in ("reminders", "delegations"):
        return "error: kind must be reminders or delegations."
    if kind == "delegations" and (ctx or {}).get("party") == "partner":
        kind = "reminders"   # his view of hand-offs IS his list
    blocks.touch(ctx, kind)
    party = (ctx or {}).get("party", "manager")
    n = len(blocks.reminder_items(family["id"], party)) if kind == "reminders" \
        else len(blocks.delegation_items(family["id"]))
    return f"{kind} list has {n} items{_LIST_LEAD_NOTE}"


def _take_back_task(args, family, ctx):
    from . import blocks
    title = (args.get("title") or "").strip().lower()
    if not title:
        return "error: need the task's title."
    rows = fetch_all(
        "select id, title from tasks where family_id=%s and assignee='partner' "
        "and status in ('delegated','chasing') and lower(title) like %s order by created_at desc",
        (family["id"], f"%{title}%"))
    if not rows:
        open_titles = [t["title"] for t in blocks.delegation_items(family["id"])]
        return (f"error: no handed-off task matches '{title}'. Handed off: "
                f"{'; '.join(open_titles) or '(none)'}. Ask which one she means.")
    if len(rows) > 1:
        return "error: several match: " + "; ".join(r["title"] for r in rows) + ". Ask which one."
    t = blocks.take_back(family, rows[0]["id"])
    blocks.touch(ctx, "delegations")
    blocks.touch(ctx, "reminders")
    partner = family.get("partner_name") or "the partner"
    return (f"taken back: „{t['title']}“ is on her own list again; {partner} was told (or will be, "
            f"on his next message){_LIST_LEAD_NOTE}")


def _hand_to_manager(args, family, ctx):
    """Partner → manager hand-off: ONE open task on HER list (assignee manager,
    source 'partner_handoff' → rendered under "Von <Partner>"), she is told once
    (in-window free-form, else a queued note on her next message). Not chased —
    her daily list carries it. Replaces the chat-line relay that lost Tim's
    'Emma Hallenschuhe' (2026-10-13: "Ist bei Sarah ✓", nothing on her list)."""
    title = (args.get("title") or "").strip()
    if not title:
        return "error: need a title."
    partner = family.get("partner_name") or "dein Partner"
    manager = family.get("manager_name") or "sie"
    dup = fetch_one(
        "select id, title from tasks where family_id=%s and assignee='manager' and status='open' "
        "and lower(title)=lower(%s) order by created_at desc limit 1", (family["id"], title))
    if dup:
        return f"already on {manager}'s list: „{dup['title']}“ — tell him it is there, nothing added."
    due = _parse_dt(args.get("due"))
    remind_at = derive_remind_at(due) if due else None
    note = (args.get("note") or "").strip()
    context = f"von {partner}" + (f" · {note}" if note else "")
    row = fetch_one(
        "insert into tasks (family_id, title, assignee, status, source, due, remind_at, context, category) "
        "values (%s,%s,'manager','open','partner_handoff',%s,%s,%s,'sonstiges') returning id",
        (family["id"], title[:200], due, remind_at, context[:1000]))
    log_event(family["id"], "task_handed_to_manager")
    from .family import fmt_berlin
    when = f" (bis {fmt_berlin(due, with_time=False)})" if due else ""
    line = f"{partner} hat dir etwas auf die Liste gelegt: „{title}“{when}" + (f" — {note}" if note else "")
    send_to = (ctx or {}).get("send_to") or (lambda _p, _t: None)
    told = False
    if manager_in_window(family["id"]) and send_to(family["manager_phone"], line):
        save_message(family["id"], "assistant", line, party="manager")
        told = True
    else:
        execute("insert into queued_notes (family_id, party, text) values (%s,'manager',%s)",
                (family["id"], line))
    return (f"on {manager}'s list ✓ (id={row['id']})"
            + (f"; {manager} was told just now" if told else f"; {manager} will see the note with her next message")
            + f" — confirm to the partner in ONE short line that it is on {manager}'s list.")
