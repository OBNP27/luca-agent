# Deploy (Railway)

Runs Mara 24/7 off the laptop with a stable URL. Railway auto-builds from this repo
(`Procfile` = start command, `requirements.txt` = deps, `.python-version` = Python).

## 1. Create the service
1. Sign up at **railway.app** (GitHub login is easiest).
2. **New Project → Deploy from GitHub repo → `HelloMara/Mara`**.
3. Railway builds it automatically (installs requirements, runs the `Procfile`).

## 2. Set environment variables
In the service → **Variables**, add (copy the real values from your local `.env`):

| Variable | Value |
|---|---|
| `ANTHROPIC_API_KEY` | your Anthropic key |
| `DATABASE_URL` | your Supabase connection string |
| `TWILIO_ACCOUNT_SID` | `AC…` |
| `TWILIO_AUTH_TOKEN` | … |
| `TWILIO_WHATSAPP_FROM` | `whatsapp:+14155238886` |
| `CLAUDE_MODEL` | `claude-sonnet-4-6` (optional) |
| `CRON_SECRET` | a random string (for `/cron/tick`) |

## 3. Get the public URL
Service → **Settings → Networking → Generate Domain** → e.g. `https://your-app.up.railway.app`.
Check it's live: open `…/health` → should show `{"status":"ok"}`.

## 4. Point Twilio at it
Twilio WhatsApp Sandbox → Sandbox settings → **When a message comes in**:
`https://<railway-domain>/webhook/whatsapp?token=$CRON_SECRET` (POST). Save. (No more ngrok.) The gate fails CLOSED — without the token every inbound is rejected with 403. Twilio can't send custom headers, so the sandbox keeps the query form; 360dialog and pg_cron should use the `X-Luca-Token` header.

## 5. The proactive heartbeat (reminders / chase / brief)
Have something POST `https://<railway-domain>/cron/tick` with header `X-Luca-Token: $CRON_SECRET` every ~15 min (the `?token=` query form still works but keeps the secret in URLs/logs — prefer the header):
- **Supabase pg_cron + pg_net** (see CLAUDE.md "Scheduler / cron"), or
- a hosted cron (cron-job.org / Railway cron).

Auto-deploy: every `git push` to `main` redeploys.
