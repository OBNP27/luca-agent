# Mara — Runbook (one page)

> For the person who has to fix Mara when Tim is unreachable.
> No secrets in this file — it says WHERE they are, never what they are.
> Last verified: 2026-07-08.

## What runs where

| Piece | Where | Notes |
|---|---|---|
| Backend (FastAPI, this repo) | **Railway**, EU region — service in the Mara project | Serves the WhatsApp webhook, web app (`app.tellmara.com`), cron endpoint |
| Database (Postgres) | **Supabase**, project in eu-central-1 (Frankfurt) | ALL state: families, tasks, messages, tokens, usage. Schema: `db/schema.sql` |
| Scheduler heartbeat | **Supabase pg_cron**, job `mara-tick`, every 15 min | Calls `POST /cron/tick` on Railway with header `X-Luca-Token: <CRON_SECRET>` (legacy `?token=…` still accepted) → reminders, partner chase, overdue sweep, daily update |
| WhatsApp | **360dialog** (Berlin), sender **+49 000 0000000** | Webhook → `/webhook/whatsapp` with header `X-Luca-Token: <CRON_SECRET>` (legacy `?token=…` still accepted). Templates approved in the 360dialog dashboard |
| Brain | **Anthropic API** — manager: `CLAUDE_MODEL` (Opus), partner: `CLAUDE_MODEL_LIGHT` (Haiku) | Billing/credits: console.anthropic.com — **if credits hit 0, Mara stops answering** |
| Voice → text | **Google Cloud Speech-to-Text**, EU endpoint | Optional: if broken, photos/text still work |
| Landing (tellmara.com) | **Netlify**, repo `../mara-landing` (GitHub HelloMara/mara-landing) | Auto-deploys on push |
| DNS | **Squarespace DNS** | `app` CNAME → Railway; apex + www → Netlify |
| Web app | Served BY the backend at app.tellmara.com (`webapp/index.html`) | Magic-link login, no passwords |

## Secrets

- **1Password** (vault: Mara) — master copies of every key below.
- **Railway → service → Variables** — the live set: `ANTHROPIC_API_KEY`, `DATABASE_URL`, `D360_API_KEY`, `CRON_SECRET`, `APP_SIGNING_SECRET`, `APP_BASE_URL`, `CLAUDE_MODEL`, `CLAUDE_MODEL_LIGHT`, `GOOGLE_SERVICE_ACCOUNT_JSON`, `VOICE_ENABLED`, `WEB_SEARCH_DAILY_CAP`.
- Local dev: `.env` (git-ignored), template in `.env.example`.
- Never commit any of these. Rotating a key = update 1Password, then Railway variable, service redeploys itself.
- **`CRON_SECRET` is a bearer secret for three surfaces** (WhatsApp webhook, `/cron/tick`, `/dev`). Since 2026-09-14 it may be sent as the `X-Luca-Token` header instead of `?token=` — prefer the header when (re-)registering the 360dialog webhook or the pg_cron job, then drop the query form. Uvicorn runs with `--no-access-log` so the query form is no longer written to Railway logs. **Rotation:** new value in 1Password → Railway `CRON_SECRET` → 360dialog webhook URL/header → Supabase `cron.job` command → done.
- **`APP_SIGNING_SECRET` must be its own value.** `curl /health -H "X-Luca-Token: <CRON_SECRET>"` → `"signing_secret"`: `dedicated` (good) · `none` (hosted, unset or equal to CRON_SECRET → web-app logins are DISABLED until set; every link shows "Link abgelaufen") · `fallback` (local dev only). Setting/rotating it logs everyone out once, self-healing.
- Open security backlog (header-form migration of pg_cron/360dialog, `CRON_SECRET` rotation, accepted trade-offs) lives in **Notion → Roadmap → 📋 Backlog**, not here.
- **`/dev`** (browser demo chat) is OFF unless `DEV_CHAT_ENABLED=true`; `/health` shows `"dev_chat"`.

## "Mara ist down" — triage in order

1. **`https://app.tellmara.com/health`** → should return `{"status":"ok", …}`.
   - `voice_creds_ok:false` → Google key problem (non-fatal, voice only).
   - `d360_key:false` → the 360dialog key is missing/rotated.
   - No response at all → Railway: dashboard → service → **Restart** (or check Deployments for a failed build → "Redeploy" the last good one).
2. **She reads but doesn't answer** → almost always **Anthropic credits** (console.anthropic.com → Plans & Billing). This has happened before. Users see a polite "bei mir hakt es gerade" — nothing is lost, messages are stored.
3. **She answers but no reminders/briefs arrive** → Supabase → SQL editor: `select * from cron.job;` (job `mara-tick` must be `active`). Then check Railway logs for the app line `cron tick processed` every 15 min (uvicorn access logs are off). Manual kick: `curl -X POST https://app.tellmara.com/cron/tick -H "X-Luca-Token: <CRON_SECRET>"`.
4. **Inbound WhatsApp dead** (sending works, replies never come) → 360dialog dashboard → check webhook URL points at `https://app.tellmara.com/webhook/whatsapp` with the `X-Luca-Token` header (or legacy `?token=<CRON_SECRET>`) and the sender is CONNECTED.
5. **Proactive template messages not delivering** → 360dialog → Templates: `weekly_update`, `reminder_manager`, `partner_handoff`, `brief_ready` must be **approved**. A rejected/paused template makes sends return false; the code retries every 6h on its own.
6. **Web app login loops / "Link abgelaufen"** → user texts "Update" for a fresh link (tokens live ~48h, single family each). If ALL logins fail: `APP_SIGNING_SECRET` changed → old cookies invalid, that's self-healing on next login.

## Debugging data (no app logs needed)

- `events` table = telemetry: `voicedbg:*` rows (voice failures), `web_search`, `brief_sent`, `app_link_sent`…
- `model_usage` table = every AI call with token counts → `python -m scripts.costs 7` prints €/family/week.
- `messages` table = full conversation history per family (party = manager/partner).
- Logs carry pseudonymous IDs only — content questions need the DB, not Railway logs.

## Deploys & rollback

- `git push origin main` → Railway auto-builds (~2 min). Landing: push to mara-landing → Netlify.
- Rollback = Railway → Deployments → previous deployment → "Redeploy". DB migrations are applied via Supabase and are additive-only so old code keeps running against new schema.
- The web page `/app` is `no-store` — users get new versions on reload, no cache clearing.

## Who to call

- **Railway** status: status.railway.com · support via dashboard chat
- **Supabase** status: status.supabase.com · dashboard support (Pro)
- **360dialog** support: via hub.360dialog.com (WhatsApp/Meta outages show there first)
- **Anthropic** status: status.anthropic.com

## The rules that must survive any handover

1. Claude only in `agent.py`, WhatsApp only in `whatsapp.py`, Postgres only in `db.py`, STT only in `voice.py` — one file per provider, swapping = one-file change.
2. Never move work into the webhook request path (providers redeliver on slow ACK → duplicate replies; this bit us once).
3. Outside WhatsApp's 24h window ONLY approved templates may be sent — code enforces it, never bypass.
4. No message content or names in logs (GDPR). Kids' health detail never rides in proactive messages.
5. `_STATIC_SYSTEM` in agent.py must stay byte-stable within a deploy — it's the prompt-cache prefix (cost lever).
