# Architecture

The 5-minute mental model for anyone joining the codebase. Product context
(vision, roadmap, risks, decisions) lives in Notion; this is the *how*.

## One sentence

Mara is a **stateless brain** (Claude) + a **stateful memory** (Postgres) + a
small **connector** (this backend) that wires them to WhatsApp and a clock.

## The loop (reactive)

```
WhatsApp message
   │  Twilio POSTs →  src/main.py  /webhook/whatsapp
   ▼
identify family by phone           src/family.py   (per-family routing)
   ▼
build context + ask Claude         src/agent.py    (the only file that calls Claude)
   ▼  Claude decides: reply, or call a tool
run the tool (real DB write)       src/tools.py    (Claude decides; this DOES)
   ▼
Claude phrases the reply           src/agent.py
   ▼
send via WhatsApp                  src/whatsapp.py
```

Claude has no memory between messages. Each turn we hand it the family's context
(from the DB) + the message + the tools it may use. That's why personalisation
lives in `family.build_context_block()` — the richer that block, the more Mara
feels like *their* assistant.

## The loop (proactive) — not built yet, weekends 2–4

A scheduler (Supabase cron) fires on a timetable (Sunday morning, evening before
a reminder, days after a delegated task) and *wakes the same brain* with the
relevant context to compose something fresh — not canned text. The Sunday brief
and the delegation-chase are this loop.

## Files

| File | Job |
|------|-----|
| `main.py` | FastAPI app + the `/webhook/whatsapp` route. The spine. |
| `config.py` | Loads env vars in one place. **Logging-discipline note lives here.** |
| `db.py` | Postgres connection + tiny query helpers. |
| `family.py` | Phone → family; builds the context block injected into the prompt. |
| `agent.py` | The brain. **The only file that talks to Claude.** Tool loop. |
| `tools.py` | Tool schemas (what Claude may do) + execution (what actually happens). |
| `whatsapp.py` | Parse inbound + send outbound. **The only file that talks to Twilio.** |

The "only file that talks to X" pattern is deliberate: it means swapping a
provider is a one-file change.

## Swaps already planned (don't refactor around them prematurely)

- **Claude direct API → AWS Bedrock Frankfurt** (commercial, for EU data
  residency). Changes only `agent.py`. Same model, different doorway.
- **Twilio → 360dialog** (commercial WhatsApp). Changes only `whatsapp.py`.
- **Per-call DB connection → connection pool** before real traffic. Changes only
  `db.py`. Known TODO, not a redesign.

## Data & privacy (read before touching real users)

Kids' data is GDPR Article 9 (special category). Principles enforced in code:

- **Minimise**: the prompt carries only what a given message needs — don't dump
  the whole household graph every time (`family.build_context_block`).
- **Delete raw inputs fast**: voice/photo media extracted then deleted (~30 days);
  the structured facts persist, the raw doesn't. (Media handling = later weekend.)
- **Never store diagnoses verbatim** unless explicitly asked to remember a
  condition (e.g. an allergy that affects safety).
- **Logs carry IDs, never content or names** (`config.py`).
- **Commercial stage**: Bedrock Frankfurt + Supabase EU + 360dialog + DPAs +
  DPIA + Article 9 consent. See Notion Risk Register (R2).

