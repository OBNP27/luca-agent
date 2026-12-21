# Luca — a family AI agent inside WhatsApp

Luca is a personal AI agent that lives as a WhatsApp contact. It plans household and
kids' logistics (appointments, school notes, activities, shopping) and delegates tasks
between partners. You send it a text, a voice note or a photo of a school letter. It
files the task, reminds you at the right time, or hands the task to your partner and
follows up until it is done, so you don't have to keep asking.

## How it works

- **Stateless brain, stateful memory.** Every incoming message loads that household's
  facts (kids, open tasks, notes, tone) and the recent thread from Postgres, then hands
  them to Claude together with 28 tools.
- **Claude decides, code executes.** Claude picks a tool (create a task, delegate,
  update a list); the backend runs it against the database and feeds the result back
  before Claude replies. A code guard blocks any "done ✓" reply without a real write.
- **Proactive loop.** A cron heartbeat hits `/cron/tick` every 5 minutes. Code picks what
  is due (reminders, a delegation chase on day 1, 3 and 5, a deadline escalation) and
  Claude writes each message fresh.
- **Two threads per household.** The parent who manages and the partner each have their
  own WhatsApp thread and their own prompt; the partner needs no app.
- **One file per external boundary:** `agent.py` (Claude), `whatsapp.py`, `db.py`, `voice.py`.

## Stack

Python 3.11 / FastAPI · Claude (Sonnet replies, Haiku light calls) via the Anthropic API ·
Postgres (Supabase, EU) · WhatsApp Business API via 360dialog (Twilio sandbox) · Google
Speech-to-Text, Text-to-Speech, Gmail and Calendar APIs · Railway · GitHub Actions.

## Run it locally

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env            # fill in at least ANTHROPIC_API_KEY and DATABASE_URL
psql "$DATABASE_URL" -f db/schema.sql
uvicorn src.main:app --reload --port 8000
```

Without WhatsApp: set `DEV_CHAT_ENABLED=true` and open `http://localhost:8000/dev`
(a browser chat with a fake demo family). With WhatsApp: expose the port and point your
provider's webhook at `/webhook/whatsapp`; `DEPLOY.md` covers the cron heartbeat.

## Development

Branches and pull requests, with GitHub Actions running lint and unit tests on each PR.
Locally: `pip install -r requirements-dev.txt && pytest`. Workflow in `CONTRIBUTING.md`,
what shipped when in `CHANGELOG.md`.

## What I learned

I tested Luca with 11 households. Usage stopped after a few weeks, because delegation
loops only closed once the second partner was onboarded: households where the partner
never engaged stopped within two weeks. Lesson: design activation for both sides of a
two-sided interaction, not just for the person who signs up.

## Status

Experiment, not maintained. All names and numbers in comments and samples are fake.
