# Technical decisions

Product & strategy decisions live in **Notion → Decisions Log** (the source of
truth). This file records only *code-level* decisions, so a teammate understands
why the codebase looks the way it does.

## Stack

- **Python + FastAPI** — minimal, fast to build with Claude Code, easy for a
  teammate to read. No framework heavier than needed.
- **Claude via Anthropic SDK** now → **AWS Bedrock Frankfurt** at commercial
  stage (EU data residency). Isolated to `agent.py`.
- **Supabase (Postgres), Frankfurt region** — DB + auth + storage + scheduler in
  one. Plain Postgres underneath, so no lock-in.
- **Twilio** (sandbox) → **360dialog** (commercial) for WhatsApp. Isolated to
  `whatsapp.py`.

## Deliberately NOT used

- **No agent platform / workflow tool** (n8n, Paperclip, Lindy, etc.). The
  stateful logic — the task state machine and the delegation chase — IS the
  product; it must be our own code against our own Postgres, not
  logic locked inside a third-party tool we'd outgrow.
- **No self-hosted model.** Managed Claude via Bedrock meets the EU-residency
  goal without running GPU infrastructure (a second full-time job). Revisit only
  at very large scale, and even then only as a hybrid for cheap classification.
- **No analytics SaaS yet.** Product events are server-side facts written to the
  `events` table; the North Star metric is a SQL query. Add PostHog later only
  for the onboarding-funnel drop-off, if at all.

## Code conventions

- **One file per external boundary** (`agent.py` = Claude, `whatsapp.py` =
  Twilio, `db.py` = Postgres). Swapping a provider = changing one file.
- **Claude decides, our code executes.** Tools return a result string we feed
  back; we never tell the user something succeeded before the tool actually did.
- **Irreversible / cross-person actions** (send, book, pay) must route through a
  confirmation step — never auto-execute. (Internal, reversible writes like
  create_task run directly but are always announced in the reply.)
- **Logs: IDs only, never content or names** (GDPR — see `config.py`).
- **Secrets in `.env` (git-ignored) + 1Password.** Never in code, never committed.

## Known TODOs (intentional shortcuts in the weekend-1 scaffold)

- DB connection-per-call → connection pool before real traffic (`db.py`).
- Voice/photo media handling (transcribe / vision-extract) — later weekend.
- The scheduler (Sunday brief, delegation chase) — weekends 2–4.
- Webhook signature verification (verify requests really come from Twilio) before
  going public.
