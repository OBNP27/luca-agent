-- ============================================================================
-- Mara — database schema
-- ============================================================================
-- Run once against the Supabase project (SQL editor -> paste -> run).
-- This database is the long-term memory: the household graph the agent reads every turn.
-- Add columns as features land; don't over-build now.
-- ============================================================================

create extension if not exists "pgcrypto";

-- ----------------------------------------------------------------------------
-- families — one row per household. manager_phone is the routing key: every
-- family messages the SAME WhatsApp number; we tell them apart by sender phone.
-- ----------------------------------------------------------------------------
create table if not exists families (
    id                 uuid primary key default gen_random_uuid(),
    manager_name       text not null,
    manager_phone      text not null unique,    -- E.164, e.g. +4917312345678
    partner_name       text,
    partner_phone      text,                    -- enables the delegation loop
    partner_role       text,                    -- onboarding "Wer ist das?" (Partner/in, Oma/Opa, Babysitter, …)
    plz                text,
    city               text,
    bundesland         text,
    email              text,                    -- Sunday brief destination
    last_card_fp       text,                    -- hash of task state at last update card (taper: identical card = skip)
    email_frequency    text default 'none',     -- none (default: daily 17:00 update instead) | weekly | biweekly | monthly
    interruption_pref  text default 'balanced', -- quiet | balanced | active
    mail_suggestion_mode text not null default 'normal',  -- normal | weekly (brief only) | off
    tone_preference    text,                    -- free-text, set via conversation (set_preference tool)
    voice_until        timestamptz,             -- Sprachnotiz session open until (per update, sliding; null = text)
    last_update_row_id uuid,                    -- messages.id of the last daily update text (what start_voice_session reads aloud)
    last_update_at     timestamptz,
    auto_close_overdue           boolean not null default false,  -- "wenn ich nicht reagiere, ist es erledigt": past-due items close quietly, no clean-up questions
    contact_card_sent_at         timestamptz,   -- "save me as a contact" tip + card delivered (manager)
    partner_contact_card_sent_at timestamptz,   -- same, partner side
    voice_ask_count    integer not null default 0,   -- Sprachnotiz offers sent to the manager (max VOICE_ASK_MAX, then never; 99 = used it)
    voice_ask_last_at  timestamptz,
    partner_voice_ask_count integer not null default 0,
    voice_ask_msg_id   text,                    -- provider id of the "als Sprachnotiz hören?" message (a 👍 REACTION must target it)
    voice_ask_row_id   uuid,                    -- messages.id of that ask (a TYPED 👍 counts only while it is the last turn)
    partner_voice_until      timestamptz,       -- partner's own Sprachnotiz session (on request only)
    partner_voice_ask_msg_id text,              -- provider id of the partner ask message
    partner_voice_ask_row_id uuid,              -- messages.id of that ask
    partner_voice_ask_at     timestamptz,       -- last partner ask (≤ once per 24h; after hand-off / own reminder)
    focus_areas        text[],                  -- onboarding "Wobei soll ich helfen?" chips — soft context for the agent
    referred_by        text,                    -- referral code of the family who referred them
    referral_code      text unique,             -- this family's own share code
    consent_at         timestamptz,             -- when onboarding consent was given
    next_brief_at      timestamptz,             -- when the next weekly brief is due (run_due_briefs)
    brief_pending      boolean not null default false, -- brief_ready door-opener sent; deliver on her next reply
    paused_at          timestamptz,             -- manager wrote "Pause" → no proactive messages
    partner_opt_out_at timestamptz,             -- partner wrote "STOP" → never message the partner
    created_at         timestamptz not null default now()
);

-- ----------------------------------------------------------------------------
-- kids — context that makes Mara feel like she knows the family.
-- context_freetext holds the onboarding "tell me about them" answer.
-- ----------------------------------------------------------------------------
create table if not exists kids (
    id                 uuid primary key default gen_random_uuid(),
    family_id          uuid not null references families(id) on delete cascade,
    name               text not null,
    birthdate          date,
    gender             text,
    context_freetext   text,
    created_at         timestamptz not null default now()
);

-- ----------------------------------------------------------------------------
-- tasks — heart of the product. Reminders, delegations, the open-task overview
-- are all rows here in different states.
--   status:  suggested -> open -> delegated -> chasing -> done | cancelled | archived
--   closed_via for gmail suggestions: declined_schon_erledigt | declined_nicht_relevant
--     | declined_falsch_extrahiert | dropped (generic decline) | expired (lapsed unseen/unanswered)
--   archived = was overdue, checked in twice with no answer, quietly swept (brief mentions it once)
--   source:  said | scanned | agent_suggested
-- ----------------------------------------------------------------------------
create table if not exists tasks (
    id                 uuid primary key default gen_random_uuid(),
    family_id          uuid not null references families(id) on delete cascade,
    title              text not null,
    context            text,
    assignee           text not null default 'manager',  -- manager | partner | a name
    due                timestamptz,
    status             text not null default 'open',
    source             text not null default 'said',
    escalation_history jsonb default '[]',
    remind_at          timestamptz,                      -- next proactive nudge (reminder / chase step)
    remind_partner_too boolean not null default false,   -- "erinnere uns beide": the OTHER parent gets a copy of each stage (manager task → partner copy; partner's own note → manager copy)
    last_nudge_msg_id  text,                             -- provider id of the last "schon erledigt?" chase nudge (a 👍 REACTION must target it to close)
    last_nudge_row_id  uuid,
    chase_cadence      text,
    google_event_id    text,                             -- the event Luca wrote into her Google Calendar for this appointment (moved/deleted with the task)                             -- OPT-IN chase rhythm the manager named, e.g. 'mon,thu@09:00' (NULL = default ladder)                             -- messages.id of that nudge (a TYPED 👍 closes only while it is Luca's last line in the partner thread)
    nudge_count        integer not null default 0,       -- chase steps already done (index of next CHASE_STEP)
    deadline_alerted   boolean not null default false,
    recur              text,          -- daily | weekly:<mon..sun> | monthly:<1..28> (standing routines)
    category           text,          -- einkauf|termin|schule|fahrt|haushalt|behoerde|gesundheit|sonstiges (stamped by the brain)
    closed_via         text,          -- partner_confirmed|manager_confirmed|manager_took_over|dropped|archived_silent
    overdue_checkins   int not null default 0,
    last_checkin_at    timestamptz,   -- deadline-danger escalation fired (once per task)
    gmail_msg_id       text,          -- provenance for source='gmail' suggestions (dedup)
    offered_at         timestamptz,   -- when a suggestion was first SHOWN (expiry only after)
    created_at         timestamptz not null default now(),
    updated_at         timestamptz not null default now()
);
create index if not exists idx_tasks_family on tasks(family_id);
create index if not exists idx_tasks_status on tasks(status);

-- ----------------------------------------------------------------------------
-- friends — light social graph. Built passively from conversation, never a form.
-- ----------------------------------------------------------------------------
create table if not exists friends (
    id                 uuid primary key default gen_random_uuid(),
    kid_id             uuid not null references kids(id) on delete cascade,
    name               text not null,
    source             text,               -- kita | schule | verein | nachbar | family
    closeness_signal   int default 0,      -- soft, derived; never shown to user
    parent_contact     text,
    birthday           date
);

-- ----------------------------------------------------------------------------
-- messages — conversation log. Powers short-term memory (recent turns loaded
-- into each Claude call) and, later, search over the deep past.
-- PRIVACY: short retention for raw content; this is sensitive. Don't keep
-- forever. (Later: prune / summarise old rows.)
-- ----------------------------------------------------------------------------
create table if not exists messages (
    id                 uuid primary key default gen_random_uuid(),
    family_id          uuid not null references families(id) on delete cascade,
    role               text not null,      -- user | assistant
    content            text not null,
    party              text not null default 'manager',  -- manager | partner: two separate threads per family
    created_at         timestamptz not null default now()
);
create index if not exists idx_messages_family_time on messages(family_id, created_at desc);

-- ----------------------------------------------------------------------------
-- referrals — same table serves user referrals AND creators later.
-- Reward fires on the referred family's RETAINED, PAYING conversion (not signup).
-- ----------------------------------------------------------------------------
create table if not exists referrals (
    id                 uuid primary key default gen_random_uuid(),
    referrer_code      text not null,
    referred_family_id uuid references families(id) on delete set null,
    is_creator         boolean default false,   -- creator = referrer with a payout
    status             text default 'pending',  -- pending -> converted -> rewarded
    created_at         timestamptz not null default now()
);

-- ----------------------------------------------------------------------------
-- processed_inbound — webhook dedupe. Providers (360dialog/Meta, Twilio)
-- redeliver a webhook until they get a fast 2xx; claiming the provider message
-- id here makes processing idempotent — one WhatsApp message can never produce
-- more than one reply. Rows are pruned after a few days (see /cron/tick).
-- ----------------------------------------------------------------------------
create table if not exists processed_inbound (
    msg_id     text primary key,
    created_at timestamptz not null default now()
);
create index if not exists idx_processed_inbound_time on processed_inbound(created_at);

-- ----------------------------------------------------------------------------
-- app_tokens — magic-link login for the web app (see src/webauth.py). The link
-- Mara sends in WhatsApp carries an opaque token; tapping it sets a signed session
-- cookie. We store only the SHA-256 HASH of the token (a DB leak never exposes a
-- live link), with a short expiry; re-mintable by texting Mara "Update".
-- ----------------------------------------------------------------------------
create table if not exists app_tokens (
    token_hash text primary key,           -- sha256(raw token); the raw token is never stored
    family_id  uuid not null references families(id) on delete cascade,
    expires_at timestamptz not null,       -- ~48h
    created_at timestamptz not null default now()
);
create index if not exists idx_app_tokens_family on app_tokens(family_id);
create index if not exists idx_app_tokens_expires on app_tokens(expires_at);

-- ----------------------------------------------------------------------------
-- model_usage — per-API-call token usage (numbers only, never content).
-- Powers the unit-economics check: scripts/costs.py → cost per family per day.
-- ----------------------------------------------------------------------------
create table if not exists model_usage (
    id                 uuid primary key default gen_random_uuid(),
    family_id          uuid references families(id) on delete cascade,
    kind               text not null,            -- manager | partner | reminder | brief | chase | deadline | escalation
    model              text not null,
    input_tokens       int not null default 0,   -- uncached input
    output_tokens      int not null default 0,
    cache_read_tokens  int not null default 0,   -- served from cache (~0.1x price)
    cache_write_tokens int not null default 0,   -- written to cache (~1.25x price)
    created_at         timestamptz not null default now()
);
create index if not exists idx_model_usage_family_time on model_usage(family_id, created_at);

-- ----------------------------------------------------------------------------
-- events — analytics facts. North Star (Weekly Briefed Families) is a SQL query
-- over this table. No content stored, just the fact + family.
-- ----------------------------------------------------------------------------
create table if not exists events (
    id                 uuid primary key default gen_random_uuid(),
    family_id          uuid references families(id) on delete cascade,
    type               text not null,      -- capture_received | brief_sent | brief_opened
                                           -- | task_delegated | task_closed_loop | suggestion_accepted
                                           -- | gmail_suggestion_accepted | gmail_suggestion_declined | gmail_bulletin_sent
    created_at         timestamptz not null default now()
);
create index if not exists idx_events_family_type on events(family_id, type);

-- Google connections belong to the MANAGER personally (family_id = her account key;
-- only she can log in to the web app, so only she can connect). Calendar events and
-- mail suggestions are hers alone: never in the partner prompt, never on his list,
-- never in a proactive send to him. He learns of something only when Luca hands it
-- over (delegate_to_partner / inform_partner) on her explicit wish. ---------------
create table if not exists google_connections (
    id                 uuid primary key default gen_random_uuid(),
    family_id          uuid not null references families(id) on delete cascade,
    google_email       text,
    refresh_token      text not null,
    scopes             text not null default 'calendar.readonly',
    last_sync_at       timestamptz,   -- last calendar sync attempt
    broken_at          timestamptz,   -- token refresh / fetch failed since (UI amber dot); cleared by the next good sync
    last_gmail_sync_at timestamptz,   -- resume point of the Gmail sweep (listing start, or oldest processed mail when capped)
    gmail_backlog      boolean not null default false,  -- last sweep was capped → sweep again next tick, not in an hour
    created_at         timestamptz not null default now(),
    unique (family_id, google_email)   -- several Google accounts per family (private + business)
);

-- Every Gmail message id already looked at (relevant or not) → the classifier runs
-- exactly ONCE per mail, ever. Opaque message id only — never subject/body (GDPR).
create table if not exists processed_gmail (
    family_id     uuid not null references families(id) on delete cascade,
    gmail_msg_id  text not null,
    relevant      boolean not null default false,
    created_at    timestamptz not null default now(),
    primary key (family_id, gmail_msg_id)
);
create index if not exists idx_processed_gmail_created on processed_gmail(created_at);

-- SANDBOX STAGING for screenshots — founder's own number ONLY (in the live DB a CHECK
-- constraint `staging_only_sandbox_phone` pins staging_script.phone to that one number;
-- create it per environment, the number is deliberately not in git). While unsent rows
-- exist, each inbound from that phone gets the next row (bubbles split on a '---' line)
-- instead of the brain. Everything is recorded in staging_log + a `staging_reply_sent`
-- event; nothing enters the family thread. Rows expire after 2h. Ops-only.
create table if not exists staging_script (
    id         uuid primary key default gen_random_uuid(),
    phone      text not null,
    seq        int  not null,
    text       text not null,
    created_at timestamptz not null default now(),
    sent_at    timestamptz
);
create table if not exists staging_log (
    id         uuid primary key default gen_random_uuid(),
    phone      text not null,
    direction  text not null,      -- in | out | out_failed
    text       text,
    script_id  uuid,
    created_at timestamptz not null default now()
);

-- One-off notes Luca delivers IN-WINDOW: right after the next reply to that person,
-- as a separate bubble. Used for tester announcements that must not go out as a
-- template (Meta: announcements ≠ utility). Inserted by hand / ops, never by the model.
create table if not exists queued_notes (
    id         uuid primary key default gen_random_uuid(),
    family_id  uuid not null references families(id) on delete cascade,
    party      text not null default 'manager',   -- manager | partner
    text       text not null,
    created_at timestamptz not null default now(),
    sent_at    timestamptz
);

create table if not exists calendar_events (
    id              uuid primary key default gen_random_uuid(),
    family_id       uuid not null references families(id) on delete cascade,
    google_event_id text not null,
    title           text not null,
    starts_at       timestamptz not null,
    ends_at         timestamptz,
    location        text,
    all_day         boolean not null default false,
    connection_id   uuid references google_connections(id) on delete cascade,  -- which account this event belongs to
    updated_at      timestamptz not null default now(),
    unique (family_id, google_event_id)
);
create index if not exists idx_calevents_family_start on calendar_events(family_id, starts_at);

-- Activation metric (PLG instrumentation, 2026-07-20). GitLab-form definition:
-- activated = >=3 captures AND >=1 proactive message received, within 7 days of
-- signup. Read-only lens over events; test fixtures filtered out.
create or replace view activation_status as
select
  f.id as family_id,
  f.manager_name,
  f.created_at as signup_at,
  (select count(*) from events e
     where e.family_id = f.id and e.type = 'capture_received'
       and e.created_at <= f.created_at + interval '7 days') as captures_7d,
  (select count(*) from events e
     where e.family_id = f.id
       and e.type in ('routine_sent','reminder_sent','brief_sent',
                      'first_day_engagement_sent','gmail_bulletin_sent')
       and e.created_at <= f.created_at + interval '7 days') as proactives_7d,
  (select count(*) from events e
     where e.family_id = f.id and e.type = 'capture_received'
       and e.created_at <= f.created_at + interval '7 days') >= 3
  and (select count(*) from events e
     where e.family_id = f.id
       and e.type in ('routine_sent','reminder_sent','brief_sent',
                      'first_day_engagement_sent','gmail_bulletin_sent')
       and e.created_at <= f.created_at + interval '7 days') >= 1 as activated,
  now() < f.created_at + interval '7 days' as window_open
from families f
where f.manager_phone not like '+49999%' and f.manager_phone not like '+49000%'
  and f.manager_name <> 'Test Manager';

-- Delivery-status ground truth (2026-08-27). The send API saying 'accepted' is NOT
-- delivery (July outage: 3 days of accepted-but-undelivered). The webhook's status
-- callbacks land here; founder digest alerts on sends-without-deliveries. 30d TTL.
create table if not exists outbound_status (
  msg_id text primary key,
  status text not null,          -- sent | delivered | read | failed
  error_code text,
  created_at timestamptz default now(),
  updated_at timestamptz default now()
);

-- Family notes (2026-09-03, Jonas's "Information bereithalten"): durable benign-
-- logistics reference knowledge (Stundenplan, Vereinszeiten, doctor names), saved
-- via save_family_note from EITHER thread and visible in BOTH. Deliberately
-- separate from kids.context_freetext, which holds onboarding intimacies that
-- must never flow into the partner thread.
create table if not exists family_notes (
  id uuid primary key default gen_random_uuid(),
  family_id uuid not null references families(id) on delete cascade,
  about text not null,
  note text not null,
  source_party text default 'manager',
  created_at timestamptz default now()
);

-- ----------------------------------------------------------------------------
-- sent_blocks — the code-rendered list products (Einkaufsliste / Deine Liste /
-- Abgegeben) as sent: which items each block listed, and the provider id of the
-- bubble, so a ✅ / 🗑️ reaction acts on exactly those items (src/blocks.py).
-- ----------------------------------------------------------------------------
create table if not exists sent_blocks (
    id         uuid primary key default gen_random_uuid(),
    family_id  uuid not null references families(id) on delete cascade,
    party      text not null default 'manager',     -- manager | partner
    kind       text not null,                       -- shopping | reminders | delegations | reminders_confirm
    msg_id     text,                                -- provider wamid of the bubble (reactions target it)
    row_id     uuid,                                -- messages.id of the bubble (a typed ✅ counts only while it is the last turn)
    item_ids   jsonb not null default '{}'::jsonb,  -- {"all": [...], "new": [...], "stale": [...], "overdue": [...]}
    created_at timestamptz not null default now()
);
create index if not exists idx_sent_blocks_family on sent_blocks(family_id, party, kind, created_at desc);
create index if not exists idx_sent_blocks_msg on sent_blocks(msg_id);
