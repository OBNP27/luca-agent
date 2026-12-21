# CLAUDE.md — Mara project context

> Drop this in the repo root. It's the context for building Mara with Claude Code:
> what it is, every decision made, the stack, the build order, and the rules to
> follow. Product docs (vision, roadmap, risks) live in Notion; this is the build brief.

---

## What we're building

**Mara** — a WhatsApp-native family logistics assistant for the household manager
(the parent who carries the invisible mental load). She lives as a saved WhatsApp
contact, captures what the manager tells her (text / voice / photo), reminds or
delegates with follow-through, and sends a weekly brief by email.

German-language first. Role-neutral framing (for the parent who holds it all — not gendered).

## The core insight

The pain is not "tracking things" — she remembers fine. The pain is **carrying it
alone and being the one who has to keep asking**. The killer feature is the
**delegation loop**: she delegates a task once, Mara chases the partner to
completion (the partner needs NO app — just receives WhatsApp messages), confirms
done, and she never has to nag.

## The three primitives (everything is one of these)

1. **Capture with context** — tell Mara once (text/voice/photo of an invitation
   or letter); she files it. No reply needed unless unclear.
2. **Remind-or-delegate, with chase** — remind the manager, OR delegate to the
   partner and own the follow-up loop (remind → escalate → confirm done).
3. **Open-task state + weekly brief** — "was ist offen?" anytime; a thoughtful
   Sunday brief by email.

## Principles (enforce these in product + code)

- Passive capture, proactive briefing, **minimal interruption** (interruption
  budget set in onboarding; default quiet).
- **Remove load, never add it.** If an interaction makes her feel she now has to
  *manage Mara*, it failed.
- **Agent acts, doesn't ask** — default to "handled ✓", except before anything
  irreversible (those always confirm).
- **The household graph is the long-term memory** — family context accumulates
  passively over months in Postgres.
- **Capability via conversation, not features** — Mara answers cooking/book/
  parenting questions because Claude can; build features only for things needing
  persistent state, repetition, or proactive action.

---

## The architecture (one sentence)

A **stateless brain** (Claude) + a **stateful memory** (Postgres) + a small
**connector** (the backend) wiring them to WhatsApp and a clock.

**The loop:** WhatsApp message → identify family by phone → hand family context +
message + tools to Claude → Claude decides (reply or call a tool) → backend
executes the tool (real DB write) → Claude phrases reply → send via WhatsApp.

**Proactive loop:** a scheduler fires (Sunday morning, evening before a reminder,
days after a delegation) and *wakes the brain* with context to compose fresh —
not canned text. This powers the Sunday brief and the delegation chase.

---

## Stack (all decided)

| Layer | Now (side project) | Commercial |
|------|--------------------|------------|
| Brain | Claude via Anthropic SDK (Sonnet for voice, Haiku for cheap classification) | **Claude via AWS Bedrock Frankfurt** (EU residency) |
| Memory + clock | **Supabase** (Postgres + scheduler), Frankfurt region | same |
| Connector | small **Python/FastAPI** backend, built with Claude Code | same |
| WhatsApp | **Twilio sandbox** | **360dialog** (Berlin) |
| Brief email | — | **Resend/Postmark** (EU) |
| Analytics | Postgres `events` table + SQL | PostHog EU *only if* needed for onboarding funnel |
| Hosting | Railway / ngrok tunnel in dev | Railway / Hetzner |

**Deliberately NOT used:** agent platforms (n8n, Paperclip, Lindy) — the task
state machine + delegation chase IS the product and must be our own code in
our own Postgres. No self-hosted model (Bedrock meets EU residency without GPU
infra). No RevenueCat (no native app / IAP). No native app at all (PWA for setup,
WhatsApp for daily, email for brief — validated by Poke).

---

## Code conventions (follow when building)

- **One file per external boundary**: Claude only in `agent.py`, Twilio only in
  `whatsapp.py`, Postgres only in `db.py`. Swapping a provider = one-file change.
- **Claude decides, our code executes.** Tools return a result string fed back to
  Claude; never tell the user something succeeded before the tool actually did.
- **Irreversible / cross-person actions** (send, book, pay, message partner) route
  through a confirmation step — never auto-execute. Reversible internal writes
  (create_task) run directly but are always announced ("notiert ✓").
- **Separate interaction agent (the voice) from execution workers (headless)** —
  Poke pattern; lets us tune personality without breaking plumbing.
- **Logs carry pseudonymous IDs only — never message content or names** (GDPR).
- **Secrets in `.env` (git-ignored) + 1Password.** Never in code or commits.
- Mara's voice: calm, competent, warm but NOT saccharine, minimal emoji,
  role-neutral, replies in the user's language (German if they write German).

---

## Data model (Postgres — see db/schema.sql)

- **families** — manager_name, manager_phone (routing key, unique), partner_name,
  partner_phone, plz/city/bundesland, email, email_frequency, interruption_pref.
- **kids** — family_id, name, birthdate, gender, context_freetext (the "tell me
  about them" answer — powers personalisation).
- **tasks** — family_id, title, context, assignee (manager/partner/name), due,
  status (suggested→open→delegated→chasing→done), source (said/scanned/
  agent_suggested), escalation_history.
- **friends** — light social graph (weekend 5+).
- **events** — analytics facts (capture_received, brief_sent, brief_opened,
  task_delegated, task_closed_loop, suggestion_accepted).

---

## Onboarding (Poke-structured, family-shaped — for the PWA, later)

One question per screen, progress dots, consent inline on screen 1. **Every step
except name+phone is skippable, INCLUDING kids** (revised 2026-06-28): forcing the
kids screen adds load up front and contradicts "remove load, never add it" + the
"context builds organically" principle. Kids/routines accrue through real use and
(later) connected email/calendar; the first-message flow already has a warm no-kids
fallback. So kids stays the *highlighted* value, but is offered, never demanded:
1. Name + consent  2. "Wobei soll Mara helfen?" (domain chips)  3. **Kids**
(name, birthdate, free-text/voice "wie ist sie/er so?")  4. Partner (optional —
name + number, enables delegation)  5. PLZ (optional → city/bundesland)  6. Phone
number  7. Success → `wa.me/<number>?text=Hallo Mara, ich bin Anna 👋` prefilled.

**The magic first message:** she taps send → webhook matches her number → Mara's
first reply already knows her kids by name. That's the aha moment.

---

## Build order (weekends)

1. **Spine + magic first message** (THIS scaffold) — webhook in → identify family
   → Claude + `create_task` tool → reply that knows the family.
2. **Capture + remind** — reminders + the scheduler (Supabase cron); "Tom braucht
   Sportzeug Mittwoch" → stored task → Tuesday-evening reminder.
   - **Built.** `create_task` takes a `remind_at`; the scheduler (`src/proactive.py`,
     fired by `POST /cron/tick`) wakes the brain to compose a fresh reminder and
     sends it, then clears `remind_at` (one-shot). See "Scheduler / cron" below.
3. **Delegation chase** — delegate to partner's number → Mara messages him (first
   contact = approved template, self-identifies + STOP option) → he replies
   "erledigt" → loop closes back to manager. Tone neutral (PM, not the manager's
   emissary); manager sees status not every reply; escalate to manager only after
   partner goes silent.
   - **Built (slice 1): the closed loop, on demand.** Manager delegates → Mara
     confirms (cross-person guardrail) → `delegate_to_partner` messages the partner
     and sets the task `delegated` → partner replies, handled by a SEPARATE neutral
     partner-side voice (`handle_partner_message` / `build_partner_prompt`) → `mark_
     task_done` closes it and pings the manager. Manager and partner are separate
     conversation threads (`messages.party`). Routing by `identify_sender` (manager
     vs partner phone). Verify with `scripts/delegation_demo.py`.
   - **Built (slice 2): the TIMED chase.** `delegate_to_partner` seeds `remind_at`;
     the scheduler walks `CHASE_STEPS` (day 1 friendly → 3 firmer → 5 with a reschedule
     offer → 7 a single neutral manager heads-up — never a failure report), then keeps
     a gentle steady partner check-in every `STEADY_DAYS` until it's ACTUALLY done — it
     never gives up; only `mark_task_done` ends it. A partner 👍 to a chase nudge closes
     the loop (interpretation keyed to task state: 👍 on a fresh hand-off = "got it", 👍
     while `chasing` = done). Open delegations carry status (who, days open, # nudges)
     in the manager's overview / brief, so she follows progress without being pinged.
   - **Opt-in chase cadence (2026-09-16):** ONLY when the manager names a rhythm
     ("erinner ihn montags und donnerstags") — `delegate_to_partner(cadence='mon,thu@09:00')`
     or `update_task(chase_cadence=…|'none')` → `tasks.chase_cadence`; `_chase_on_cadence`
     sends a friendly status check at every slot (no ladder, no park-until-due, never
     escalates), until done/STOP. Without a named rhythm the default ladder is untouched.
   - **Deadline guard:** independent of the gentle chase — if a delegated task has a
     real `due` and it's within `DEADLINE_DANGER_HOURS` (or overdue) and still not
     done, Mara escalates URGENTLY back to the task creator (the manager) with concrete
     options (nudge harder / Mara organises it / she takes it). Fires once per task
     (`tasks.deadline_alerted`).
4. **Overview + Sunday brief** — "was ist offen?" list; recurring brief composing the
   week.
   - **Built.** `proactive.compose_brief` writes a fresh, warm brief from real state
     (upcoming items, delegation status, the week's wins, a calm outlook); `_send_brief`
     + `run_due_briefs` deliver it on each family's `next_brief_at` cadence
     (`email_frequency`: weekly/biweekly/monthly/none), fired by the cron tick. Preview
     it in `/dev` ("Wochenbrief" button).
   - **Channel decision:** the brief is composed channel-AGNOSTIC (one text). For
     **validation we deliver over WhatsApp** (zero infra, lands where she already is,
     testable now). **Email stays the production target** (Resend/Postmark) — WhatsApp
     can't send rich proactive messages without approved templates, and email is the
     calm weekly-read mode; it's a one-file sender swap behind the same callback.


---

## Local setup

1. `python -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt`
2. Supabase project in **eu-central-1 (Frankfurt)**; run `db/schema.sql`; grab URL + service key.
3. `cp .env.example .env` and fill in keys (never commit .env).
4. `uvicorn src.main:app --reload --port 8000`
5. `ngrok http 8000` → put the `/webhook/whatsapp?token=$CRON_SECRET` URL in the Twilio sandbox config (the webhook gate fails closed; Twilio can't send headers, 360dialog/pg_cron use `X-Luca-Token`).
6. Join the Twilio WhatsApp sandbox from your phone; message it; get Mara's reply.

**Build the pipe first:** get webhook-in → hardcoded "Got it" reply working before
adding Claude or the database. The wiring (ngrok, webhook config, keys) is the part
most likely to fight you — that's normal.

---

## Known TODOs (intentional shortcuts in the scaffold)

- DB connection-per-call → connection pool before real traffic.
- ~~Voice/photo media handling~~ **BUILT (2026-06-28):** webhook downloads Twilio media
  (`whatsapp.download_media`, swappable for 360dialog). PHOTOS → Claude vision (native,
  on-stack — agent reads the Elternbrief/invitation, extracts dates/tasks). VOICE →
  **Google Cloud Speech-to-Text**, isolated in `src/voice.py` (one-file boundary):
  **EU endpoint** `eu-speech.googleapis.com` (audio stays in Europe — GDPR, consistent with
  Bedrock/Supabase Frankfurt), **de-DE**, OGG_OPUS. Service-account auth, never hardcoded —
  `GOOGLE_APPLICATION_CREDENTIALS` (file path, local: `./secrets/luca-speech-key.json`,
  gitignored) OR `GOOGLE_SERVICE_ACCOUNT_JSON` (JSON content, for Railway). Optional via
  `VOICE_ENABLED`; if unset, photos still work and voice warmly asks the user to type
  ("Ich konnte das gerade nicht verstehen — magst du es kurz tippen?"). Transcript flows
  into the normal text handler — a voice note is treated like a typed message from there.
  Raw media is transient, never persisted/logged (history keeps a thin "[Foto gesendet]"
  reference); failures log the error TYPE only, never audio. TODO: long voice notes (>~1 min)
  need long-running recognize; PDFs/docs not handled (only image/jpeg|png|gif|webp + audio/*).
- **Sprachnotiz updates (built 2026-09-08):** PER-UPDATE voice mode for the manager — never
  a standing setting. Every in-window DAILY update is text, followed by a SEPARATE message
  "Magst du das als Sprachnotiz hören? Einfach 👍." (`VOICE_ASK_LINE`); a **👍 on that ask**
  (a reaction targeting exactly it, or a typed 👍 while it is Luca's last message — `main._is_
  voice_update_answer`; also the words "Sprachnotiz"/"vorlesen", or the `set_voice_mode` tool
  for phrased asks) makes `proactive.start_voice_session` re-speak THAT update as a voice note
  (composed fürs Ohr from the saved text, ≤ ~90 words ≈ 45s) and opens a **voice session**
  (`families.voice_until`, sliding `VOICE_SESSION_MINUTES`=60 per voice exchange): inside it the
  **mirror rule** applies — her voice note → voice reply (`agent._VOICE_TURN_HINT`), typed →
  text. The session ends on its own; the next daily update resets it (`voice_until=null`) and
  starts in text again. Ids stored on send: `last_update_row_id` (messages.id of the update
  text = what gets read), `voice_ask_msg_id` (provider wamid of the ask via `whatsapp.last_sent_id`)
  and `voice_ask_row_id`. Out-of-window (template card) days have NO ask — a free-form follow-up
  isn't allowed there; a template with a quick-reply button is the future path. Skin-tone/VS16
  👍 normalised (`_normalize_short_reply`,
  shared with the partner confirm). Pipe: Google Cloud **Text-to-Speech**, EU endpoint
  `eu-texttospeech.googleapis.com`, voice `GOOGLE_TTS_VOICE`=`de-DE-Chirp3-HD-Leda` (EU-verified
  fallback chain), Ogg/Opus → `whatsapp.send_voice_note` (media upload + audio message);
  `voice.speak_or_text` = voice-first/text-safety-net (30s RPC bound, >1200 chars → text, failing
  voice forgotten). `voice.voice_out_available()` (creds AND 360dialog) gates every voice
  decision; on failure the honest `VOICE_FALLBACK_TEXT` goes out, the text update is never
  re-sent. Meta reality: voice notes are free-form → in-window only; templates can't carry
  audio. Audio transient, never stored; telemetry `voicedbg:tts:*` + `wadbg:audio:*`. Cost:
  cents/month per family. Google project **`your-gcp-project`** (org tellmara.com, login
  hello@example.com), service account `luca-speech`, key `./secrets/luca-speech-key.json`
  (STT + TTS; old `old-gcp-project` key retired — Railway `GOOGLE_SERVICE_ACCOUNT_JSON` must
  carry the NEW key). Audition: `python -m scripts.voice_demo`.
  **Partner side (built 2026-09-08, Tim's rule: only on request, introduced at the moments it
  helps):** no daily ask. `proactive.maybe_partner_voice_ask` sends the separate
  `PARTNER_VOICE_ASK_LINE` only right after a hand-off landed in his window (`send_partner_handoff`)
  or after he jotted onto his own list (partner reminder created this turn, checked in main.py after
  the reply) — ≤ once per 24h (`partner_voice_ask_at`), never after STOP. A 👍 on that ask (same
  reaction/last-turn guard, `_is_partner_voice_answer`, checked BEFORE the done-confirm guard so a
  👍 on a hand-off/chase keeps its delegation meaning), a "Sprachnotiz" word, or the partner
  `set_voice_mode` tool → `start_partner_voice_session` speaks HIS list (composed from the partner
  prompt — never the manager's list) and opens his own session (`partner_voice_until`, same
  60-min sliding mirror rule). Columns `partner_voice_*`.
- **Google Calendar WRITE (built 2026-09-19):** connect scope is `calendar.events` (+ `gmail.readonly`). With write granted, `create_task` mirrors APPOINTMENTS (due with a clock time, or category termin/gesundheit/schule/fahrt) into her primary Google Calendar (`tasks.google_event_id`; same-day title-overlap → link, never a twin), `update_task new_due` moves it, cancel deletes it; done leaves it. Tool results say so explicitly — Luca says „im Kalender ✓“ only then. Chores/date-only to-dos stay off the calendar. Google console: publishing status must be *In production* (testing mode = refresh tokens die after 7 days → weekly reconnect); unverified is fine for ≤100 users (warning screen once).
- Twilio webhook signature verification before going public.
- **Webhook idempotency (built 2026-07-02):** providers redeliver a webhook until they
  get a fast 2xx — that once turned one "Test" into five replies. The webhook now acks
  instantly (all work in a background task) and dedupes by provider message id
  (`processed_inbound` table, pruned via cron tick). Never move work back into the
  request path.
- **Voice/media telemetry:** `voicedbg:*` rows in the `events` table (exception types,
  HTTP statuses, byte counts only — never content/URLs) trace every branch of the
  voice path; `/health` reports `voice_creds`/`voice_creds_ok`. Read the events table
  when voice misbehaves — Railway app logs aren't needed.
- **WhatsApp reactions are NOT delivered by the Twilio sandbox** (verified 2026-06-26:
  a 👍 reaction fires no webhook). So reaction-as-confirm can't work there — Mara asks
  for a short typed reply ("ja"/"erledigt") instead, and a *typed* 👍 still works. Real
  reactions should arrive on a production sender (Meta Cloud API forwards them); revisit
  the reaction path then. The parse_inbound reaction-fallback stays, harmless, for that.
- Typing delay + multi-bubble replies (Poke polish).
- Scheduler engine is built (`src/proactive.py` + `/cron/tick`); still TODO: wire the
  actual cron heartbeat in deploy (see below), and the Sunday-brief job (weekend 4).

---

## Scheduler / cron

The proactive engine (`src/proactive.py`) is pure logic; it needs a **heartbeat** to
call `POST /cron/tick` with header `X-Luca-Token: $CRON_SECRET` on a schedule (**every 5 min** since 2026-10-02 — reminders fire on the nearest tick, `EARLY_FIRE_SECONDS`; `?token=` is still accepted but keep the secret out of URLs — the pg_cron job already uses the header).
`run_due_nudges` then processes any task whose `tasks.remind_at <= now()` — composing
fresh text via `compose_proactive`, never canned. State lives in `tasks` (`remind_at`,
`nudge_count`, `status`), so it's crash-safe and idempotent.

Wire the heartbeat at deploy (pick one):
- **Supabase pg_cron + pg_net** (keeps it in-stack):
  ```sql
  select cron.schedule('mara-tick', '*/5 * * * *', $$
    select net.http_post(
      url := 'https://<your-deployed-host>/cron/tick',
      headers := '{"Content-Type":"application/json","X-Luca-Token":"<CRON_SECRET>"}'::jsonb
    );$$);
  ```
- Or a hosted cron (Railway cron / cron-job.org) hitting the same URL.

Local test without cron: call `run_due_nudges` directly (see `scripts/delegation_demo.py`
pattern) or `curl -XPOST localhost:8000/cron/tick -H "X-Luca-Token: $CRON_SECRET"`.

---

## Memory model (how the brain stays coherent)

Claude is stateless — it never "has" the conversation. We assemble the right
slice each call (`agent.py` + `family.py`). Layered:
- **Structured facts, always loaded** — kids, open tasks, tone preference (the
  household graph IS the long-term memory; distilled from chat into rows).
- **Recent turns, verbatim** — last ~15 messages from the `messages` table.
- **(Later, when conversations get long) summary of older turns + search over the
  archive** — documented TODO, not built now. Don't build month-2 infra in
  weekend 2. Follow Poke's *architecture*, sized to our scale.

## New behaviours wired into the scaffold

- **Unknown person mentioned** (e.g. "Tom" not in DB): complete the actionable
  part first (create the task with the name in context), then ask ONE light
  question to resolve them (child? friend? someone else?), inferring from context.
  Only `create_kid` after confirmation; `create_friend` for a child's friend.
  Never silently invent a child (pollutes the graph, feels broken). Tasks persist
  freely; PEOPLE persist only after confirmation.
- **Per-family tone customization via chat**: `set_preference` tool saves a
  free-text `tone_preference` on the family row, injected into every system
  prompt. Flavors delivery only — never overrides Mara's core character (calm,
  honest, caring). No settings UI; emergent from conversation.

## Onboarding deep-link + first message (exact copy)

**Prefilled deep link** (onboarding success screen): `wa.me/<number>?text=Hey Mara, wer bist du?`
One tap -> she sends -> webhook matches her phone to the family row -> Mara answers
knowing the family. ("Wer bist du?" makes her the initiator and sets up Mara's
intro as a genuine answer. Attribution = phone-number match + invisibly-encoded
family ID, not the visible text.)

**Mara's first reply — FOUR short bubbles** (separate WhatsApp messages, Poke-style;
the backend splits on `---` lines). Relief, not a setup form — never ask her to dump
her kids/routines. Exact copy (bubbles 1/2/4 ~verbatim; bubble 3 personalised to their kids):
> **1.** Hey Anna! Ich bin Mara — ein automatisierter Helfer (kein Mensch), der dir hilft, den Kopf frei zu haben.
>
> **2.** Ganz konkret: du bekommst von mir jeden Sonntag einen Wochenüberblick, ich erinnere dich an das, was ansteht, und ich hake bei Aufgaben nach, die dein Partner übernehmen soll — damit du nicht ständig nachfragen musst.
>
> **3.** Ich weiß schon, dass Lina bei euch Fußballplatz und Malblock gleichzeitig meistert — das finde ich toll. ⚽🎨
>
> **4.** Schick mir einfach, was dir gerade durch den Kopf geht — eine Notiz, ein Foto, eine Sprachnachricht. Kein Formular, kein Setup. Ich kümmere mich um den Rest. Wenn ich mal nerve, einfach „Pause" schicken.

**Rules:**
- Exactly FOUR bubbles. Bubble 2 states the three things in ONE sentence — that's the
  only "what I do", NOT a feature menu. No asking her to enumerate kids/routines.
- Bubble 3 is the aha (Mara already knows the kids — *Mara* did the work, not her) and
  is the one bubble personalised per family.
- Compliance stays light: automated-disclosure (bubble 1) + "Pause" opt-out (bubble 4),
  woven in as warmth, not legalese.
- Fallback if kids were skipped: bubble 3 warmly says you'll get to know them as you go
  — do NOT demand a list.
- Beyond this first message, capabilities reveal themselves through use and the Sunday
  brief — never re-lecture.

**How context actually builds (the reframe).** The household graph grows ORGANICALLY
from real use, not from upfront offloading — asking an overloaded parent to enumerate
everything first ADDS load (violates "remove load, never add it") and can feel faintly
negative. Routines, friends, doctors etc. accrue as she mentions them in passing. The
scalable, zero-effort way to deepen context is **connected email + calendar** (Gmail
OAuth is already a Phase-2 item; calendar scan is the natural sibling): Mara reads the
invitations / Elternbriefe / appointments she already has instead of asking her to
retype them. That's the real "context engine" — defer it to Phase 2, and keep
onboarding empty-handed-but-warm.

---

## Whose list is whose — separation rules (2026-10-16)

Sarah's verdict after three days of blocks: "zu viel auf dem Teller, ich kann meine und seine
Sachen nicht auseinanderhalten". The rule, sayable in one sentence: **her list holds what she
put there plus what he explicitly handed her — nothing else crosses.**
- `blocks.reminder_items` = own assignee only. A shared "uns beide erinnern" note
  (`remind_partner_too`) still sends the other parent the timed ping (`_send_partner_copy` /
  `_send_manager_copy`) but never sits on the other list.
- **Partner → manager hand-off:** `hand_to_manager(title, due?, note?)` (partner tool) →
  open task on HER list, assignee manager, `source='partner_handoff'`, rendered in its own
  section *Von <Partner>*; she is told once (in-window, else `queued_notes`). Not chased.
  `relay_to_manager` stays for reports/questions/blockers only (a relay is a chat line she
  can lose — Tim's "Emma Hallenschuhe", 2026-10-13).
- **Aging:** undated to-dos older than `STALE_TASK_DAYS`=14 → *Länger offen — noch aktuell?*
  with 🗑️ (`item_ids.bin` = overdue + stale, label in the footer); untouched for
  `STALE_ARCHIVE_DAYS`=30 → `archived_stale` in the cron sweep, mentioned once in the brief.
- **Daily update** sends the COMPACT cut (`render_reminders(compact=True)`): Überfällig /
  Heute / Morgen / Von <Partner> + "„was ist offen?“ zeigt alles (N weitere)".
- **Date-only dues** are Berlin midnight: `_parse_dt` maps a bare date, naive midnight or
  "T00:00:00Z" to 00:00 Europe/Berlin (they used to render as "Sa 17.10., 02:00"); the list
  prints a day for those and `Erinnerung <day>, <time>` for reminder-only items.

## Media never crosses threads — and Luca says so (2026-10-16)

A photo/file exists only in the turn it arrives (transient bytes, never stored); `inform_partner`
and `relay_to_manager` carry TEXT ONLY. Both prompts say it; `agent._claims_media_forward`
(media word near a forward verb) blocks any "Bild weitergeleitet ✓" reply — one retry with
the fact, then the fixed honest line (`_media_forward_truth`). Why: Sarah 2026-10-13 — "Das
kann Tim als Vorlage nehmen" → Luca told her "Bild weitergeleitet ✓"; Tim got one text
line and no picture. Real forwarding (short in-memory hold) is a separate, unbuilt decision.

## Reminders due together go out as ONE message (2026-10-15)

`run_due_nudges` bundles all of one manager's one-off reminders that are due on the same
tick (`together=` on `_remind_manager`): the brain writes ONE lead sentence, the items follow
as code-rendered `– Titel · Zeit` lines; every bundled task is re-armed (stage 2) and
partner-copied on its own; out of window the `reminder_manager` template carries the joined
titles. Routines and partner-side nudges stay separate. Event `reminders_bundled:N`.
Why: Sarah 2026-10-15 — four tasks "alle heute Nachmittag erinnern", Luca promised "einen
Schubs für alle auf einmal" and sent four pings within eleven seconds.

## List products — rendered by code, never by the model (2026-10-13)

Three fixed in-chat "products", same family look, distinct enough to tell apart:
**🛒 Einkaufsliste**, **📋 Deine Liste**, **🤝 Abgegeben**. Lists the model wrote fresh
each turn came out different every time and sometimes didn't match the DB — Tim's
read on the churn ("thrown together … people were not sure … and then you hallucinated").
Now `src/blocks.py` renders each block from the `tasks` table; the model only names
the action and writes ONE short lead line above the block.

- **Shape:** `<icon> *Title*` → fixed sections (empty ones dropped) → italic footer,
  always the same per type and in the same order: ✅, then 🗑️, then one typed per-item
  phrase — ONE action per line, every item on its own line (Tim 2026-10-13: the inline
  `·` run-on was unreadable at 30 items). Shopping: Neu / Drauf / Länger drauf — noch
  aktuell? (`STALE_DAYS`=7); 🗑️ is ALWAYS offered and clears the lowest group shown
  (`item_ids.bin`, named in the footer — Tim 2026-10-14). Reminders: Überfällig — noch aktuell? / Heute / Diese Woche / Ohne Datum /
  Später, one per line. Abgegeben: per item who · seit N Tagen · zuletzt erinnert.
- **Tools:** `shopping_list(action=add|bought|remove|clear_all|clear_stale|show, items)`
  (both sides; `add` takes the whole batch and dedupes), `show_list(kind=reminders|
  delegations)`, `take_back_task(title)` (manager). `create_task`/`create_reminder` with
  category einkauf and no due route into the same shopping path. A tool that changes a
  list calls `blocks.touch(ctx, kind)`; `agent._append_blocks` renders every touched
  kind and appends it as its own bubble(s) after the lead (`\n---\n`), saving each
  block as its own `messages` row.
- **Reactions:** `sent_blocks` keeps (kind, provider msg_id, messages row_id, item_ids
  per section) per sent block — `main.py` stamps them after the send
  (`whatsapp.last_sent_ids`). A ✅ / 🗑️ REACTION on a block, or TYPED while a block is
  Luca's last line, is handled deterministically by `blocks.handle_emoji` on exactly
  the ids that block listed; only the LATEST block of a kind counts
  (`block_reaction_stale` otherwise); 👍/❤️ on a block = social, no reply. ✅ on a
  reminders block with > `CONFIRM_ALL_MAX` (3) items asks once ("wirklich alle?") and
  closes on the second ✅. 🗑️ on Abgegeben = take back onto her list (partner told,
  queued if his window is closed). The partner sees the shared Einkaufsliste and his
  own list; Abgegeben is manager-only.
- **Daily update (in-window path):** the brain writes only the lead (2–4 sentences);
  the three blocks follow as their own messages and are stamped like any other block.
  Grocery items are summarised as a count in both system prompts (never listed).

## WhatsApp interactive components — brain decides, code guards

WhatsApp Business Platform offers: plain text, reply buttons (max 3), list messages
(up to 10 options), CTA-URL buttons, media + caption. Split the responsibility so the
model handles taste and the code handles platform rules.

**Brain (judgment — lives in the system prompt, NOT hard-coded):**
- Decide WHEN a tappable choice beats free text: a yes/no or small fixed choice →
  reply buttons; one-of-several known options (which kid, which day) → a list;
  otherwise plain text.
- Decide the question text and the option labels.
- The brain calls a tool (`send_buttons` / `send_list`). It never emits raw WhatsApp
  payloads and never judges platform-legality itself.

**Code (hard rules — enforced in the send tool, never trusted to the model):**
1. Reply buttons: MAX 3. If the model proposes >3, collapse to a list (or reject).
2. Button/label length ≤ 20 chars. Truncate or reject; never send over-length.
3. List: max 10 rows. Validate before send.
4. **24h SESSION WINDOW CHECK (critical).** Before sending, code checks
   `families.last_inbound_at`. Inside 24h → free-form (incl. interactive) allowed.
   Outside 24h → ONLY a pre-approved template may be sent. The brain must NEVER decide
   whether free-form is allowed — code owns this, because the model can't reliably
   track the window.
5. Templates are a fixed allow-list. The brain may only select from approved template
   IDs the code knows about; it cannot invent template content for an out-of-window send.
6. Proactive sends (Sunday brief, chase nudges, reminders) are out-of-window by
   definition → must use an approved template, with any buttons baked in.

**Rule of thumb:** a taste call (a button where text would've been fine) → the brain's
judgment. A platform rejection or compliance mistake (4 buttons, free-form out of
window, an unapproved template) → a code-enforced guard.

**Tool shape (in `tools.py`):**
- `send_buttons(question, options[])` — code validates ≤3 options and ≤20 chars each,
  checks the 24h window, sends interactive if allowed, else falls back to a template
  (out of window) or plain numbered text ("antworte mit 1, 2 oder 3").
- `send_list(header, options[])` — code validates ≤10 rows, same window check.
- Both log which path was taken (interactive / template / text fallback).

**Schema:** add `last_inbound_at timestamptz` to `families`, updated on every inbound
message, so the 24h-window guard has its timestamp.

**Sandbox vs commercial:** the Twilio sandbox has limited interactive support — in the
prototype the **plain-text fallback ("antworte JA / NEIN") is the default working
path.** Real reply buttons / lists / templates land at the 360dialog commercial stage.
Build the fallback first; the interactive path is an enhancement behind the same tool
interface (the system prompt and call sites don't change).

**Build order:** (1) add `last_inbound_at` to `db/schema.sql` and update it in the
webhook; (2) build the two tools in `tools.py` with the guards in code; (3) add the
WHEN-to-use guidance to the system prompt; (4) keep the plain-text fallback as the
default for now.
