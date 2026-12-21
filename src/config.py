"""
config.py — one place to read configuration.

Everything secret comes from environment variables (loaded from .env in dev).
Nothing secret is ever hard-coded. If you add a new external service, add its
key here and to .env.example so the next teammate knows it exists.
"""

import os
from dotenv import load_dotenv

load_dotenv()  # reads .env in development; in prod the host injects env vars


# --- Claude ---
ANTHROPIC_API_KEY = os.environ["ANTHROPIC_API_KEY"]
CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-4-6")
# Hybrid routing: everything the MANAGER reads uses CLAUDE_MODEL (personality lives
# there); everything the PARTNER reads (partner chat, chase nudges) uses the cheaper
# light model — those turns are simple and don't carry the product's voice.
CLAUDE_MODEL_LIGHT = os.environ.get("CLAUDE_MODEL_LIGHT", "claude-haiku-4-5")

# --- Database ---
DATABASE_URL = os.environ["DATABASE_URL"]

# --- WhatsApp pipe ---
# Which provider carries the messages. "twilio" = sandbox (prototype/validation);
# "360dialog" = production BSP (Berlin/Germany data residency). whatsapp.py dispatches
# on this; main.py shouldn't care which one is active.
WHATSAPP_PROVIDER = os.environ.get("WHATSAPP_PROVIDER", "twilio").strip().lower()

# Twilio (sandbox). Optional now — only required when WHATSAPP_PROVIDER == "twilio".
TWILIO_ACCOUNT_SID = os.environ.get("TWILIO_ACCOUNT_SID", "")
TWILIO_AUTH_TOKEN = os.environ.get("TWILIO_AUTH_TOKEN", "")
TWILIO_WHATSAPP_FROM = os.environ.get("TWILIO_WHATSAPP_FROM", "")

# The LIVE public WhatsApp number users talk to (360dialog sender), digits only.
MARA_WA_NUMBER = os.environ.get("MARA_WA_NUMBER", "")

# 360dialog (production). The API key sends; the inbound webhook (set in the 360dialog
# dashboard → Channel Webhook URL) delivers messages to /webhook/whatsapp. Key is a
# secret — env only, never in code/commits.
D360_API_KEY = os.environ.get("D360_API_KEY", "")
D360_BASE_URL = os.environ.get("D360_BASE_URL", "https://waba-v2.360dialog.io").rstrip("/")

# --- Voice transcription (optional) ---
# Claude can't transcribe audio, so WhatsApp voice notes need an ASR (Google Cloud
# Speech-to-Text via the EU endpoint — data stays in Europe, GDPR). See voice.py.
# Two ways to give it the service-account key (voice.py prefers whichever is set):
#   - GOOGLE_APPLICATION_CREDENTIALS = path to the JSON file (local dev, ./secrets/…)
#   - GOOGLE_SERVICE_ACCOUNT_JSON    = the JSON content on one line (Railway/cloud)
# If neither is set, photos still work and voice falls back to "magst du es tippen?".
GOOGLE_APPLICATION_CREDENTIALS = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "")
GOOGLE_SERVICE_ACCOUNT_JSON = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "")
GOOGLE_STT_LANGUAGE = os.environ.get("GOOGLE_STT_LANGUAGE", "de-DE")
# Up to 3 fallback languages Google auto-detects alongside the primary — so a mixed
# or English voice note doesn't come back as garbled German. German stays primary.
GOOGLE_STT_ALT_LANGUAGES = [
    x.strip() for x in os.environ.get("GOOGLE_STT_ALT_LANGUAGES", "en-US").split(",")
    if x.strip()
][:3]
VOICE_ENABLED = bool(GOOGLE_APPLICATION_CREDENTIALS or GOOGLE_SERVICE_ACCOUNT_JSON)

# Luca's spoken voice (voice-note replies + the Sprachnotiz morning update).
# Female German, calm. voice.synthesize falls back through _TTS_FALLBACK_VOICES if
# this one isn't available on the EU endpoint — so a typo'd env value degrades,
# never breaks. Requires the Cloud Text-to-Speech API enabled on the same Google
# project as speech-to-text (same credentials, see above).
GOOGLE_TTS_VOICE = os.environ.get("GOOGLE_TTS_VOICE", "de-DE-Chirp3-HD-Leda")

# --- Scheduler ---
# Shared secret that guards the /cron/tick endpoint (the proactive heartbeat).
# Whatever calls the tick (Supabase pg_cron, a hosted cron) must send it — preferably
# as the X-Luca-Token header; the legacy ?token=<this> query form is still accepted.
# If unset, the endpoint refuses to run — so a public URL can't be triggered openly.
CRON_SECRET = os.environ.get("CRON_SECRET", "")

# Founder daily digest: WhatsApp number (digits only) that receives the morning
# test/ops readout. Empty = feature off.
FOUNDER_PHONE = os.environ.get("FOUNDER_PHONE", "")

# --- Web app (magic-link login) ---
# Public base URL of THIS backend — used to build the app link Luca sends in WhatsApp
# (f"{APP_BASE_URL}/u/<token>"). Set to the real EU host in production.
APP_BASE_URL = os.environ.get(
    "APP_BASE_URL", "http://localhost:8000"
).rstrip("/")
# HMAC key for signing the session cookie. Dedicated key if set, else reuse CRON_SECRET
# so the feature works today. (Audit F4) The fallback is a real weakness — CRON_SECRET
# travels in webhook/cron URLs — so /health reports "signing_secret": "fallback" and
# startup logs a warning until APP_SIGNING_SECRET has its own value.
_dedicated_signing = os.environ.get("APP_SIGNING_SECRET", "")
SIGNING_SECRET_DEDICATED = bool(_dedicated_signing) and _dedicated_signing != CRON_SECRET
# Hosted (any Railway deploy method injects RAILWAY_PROJECT_ID / RAILWAY_ENVIRONMENT_ID;
# GitHub-triggered ones also RAILWAY_GIT_COMMIT_SHA): NO fallback — an empty signing
# key makes read_session() return None, so the web app fails closed ("Link
# abgelaufen") instead of trusting cookies forgeable from the URL-borne CRON_SECRET.
# A key merely COPIED from CRON_SECRET counts as not dedicated. Local dev keeps the
# convenience fallback. /health (with the shared secret) reports the state.
_hosted = bool(os.environ.get("RAILWAY_PROJECT_ID") or os.environ.get("RAILWAY_ENVIRONMENT_ID")
               or os.environ.get("RAILWAY_GIT_COMMIT_SHA"))
if SIGNING_SECRET_DEDICATED:
    APP_SIGNING_SECRET, SIGNING_SECRET_STATE = _dedicated_signing, "dedicated"
elif _hosted:
    APP_SIGNING_SECRET, SIGNING_SECRET_STATE = "", "none"        # fail closed
else:
    APP_SIGNING_SECRET, SIGNING_SECRET_STATE = CRON_SECRET, "fallback"

# /dev browser chat (free Claude chat on our key, demo family). OFF unless explicitly
# enabled — it was reachable on the public backend URL behind the same CRON_SECRET.
DEV_CHAT_ENABLED = os.environ.get("DEV_CHAT_ENABLED", "").strip().lower() in ("1", "true", "yes")

# --- Onboarding site CORS ---
# Which web origins may call /onboard from a browser. Comma-separated, or "*" for any.
# Set this to your real landing-page domain(s) before public; "*" is fine for validation.
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", "*").split(",") if o.strip()]


# ----------------------------------------------------------------------------
# LOGGING DISCIPLINE — read this, teammates.
# ----------------------------------------------------------------------------
# We process children's data (GDPR Article 9). Application logs are the sneakiest
# leak vector: it's tempting to log the full message to debug, and then "Tom, ADHS"
# sits in a log file forever.
#
# RULE: never log message content or real names. Log pseudonymous IDs only,
# e.g. f"family={family_id} received capture" — never the text of the capture.
# When you must debug content locally, do it in your terminal, not via persisted
# logs, and never in production.
# ----------------------------------------------------------------------------
