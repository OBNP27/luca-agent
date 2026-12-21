"""
whatsapp.py — the WhatsApp pipe.

One boundary, two providers (chosen by config.WHATSAPP_PROVIDER):
  - "twilio"    → the sandbox (prototype / validation).
  - "360dialog" → production BSP (Berlin/Germany data residency, GDPR).

main.py never cares which one is active — it calls the same functions:
  - parse_inbound() / parse_inbound_360(): pull sender + text (+ media) out of the
    inbound webhook (Twilio posts form data; 360dialog posts WhatsApp Cloud-API JSON).
  - send_message(): send Luca's reply (free-form text; only valid inside the 24h window).
  - send_template(): an approved template (the ONLY thing allowed outside 24h — proactive
    sends: reminders, chase nudges, brief door-opener). Templates live in
    docs/whatsapp-templates.md and must be approved in 360dialog first.
  - download_media(): fetch an inbound photo/voice note (transient — GDPR extract-then-delete).
"""

from __future__ import annotations

import logging
import re

import httpx

from .config import (
    WHATSAPP_PROVIDER,
    TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_WHATSAPP_FROM,
    D360_API_KEY, D360_BASE_URL,
)

log = logging.getLogger("mara")

IS_360 = WHATSAPP_PROVIDER == "360dialog"
_D360_HEADERS = {"D360-API-KEY": D360_API_KEY, "Content-Type": "application/json"}

# --- Typing-paced delivery (constants, not magic numbers) -------------------
# Used by the first-message sequence so the intro arrives like a person typing,
# not a bulk dump. Tune these in one place.
TYPING_MIN_S = 1.4          # shortest pause before a bubble
TYPING_MAX_S = 3.4          # longest pause before a bubble
TYPING_CHARS_PER_SEC = 32   # pause scales with bubble length (≈ reading pace)
SECTION_GAP_S = 2.6         # extra pause between Section 1 and Section 2


def typing_delay(text: str) -> float:
    """How long to 'type' a bubble — proportional to its length, clamped."""
    secs = len(text or "") / TYPING_CHARS_PER_SEC
    return max(TYPING_MIN_S, min(TYPING_MAX_S, secs))


def send_typing(to_phone: str = "", msg_id: str | None = None):
    """Best-effort typing indicator. On 360dialog it marks the inbound message read
    AND shows 'typing…' (needs the inbound msg_id); the Twilio sandbox has no typing
    indicator, so this is a graceful no-op there. Either way the timed delays carry
    the pacing — this never raises."""
    if not (IS_360 and msg_id):
        return
    try:
        httpx.post(
            f"{D360_BASE_URL}/messages", headers=_D360_HEADERS, timeout=10,
            json={"messaging_product": "whatsapp", "status": "read",
                  "message_id": msg_id, "typing_indicator": {"type": "text"}},
        )
    except Exception:
        pass


# --- Twilio client is created lazily, so a 360dialog-only deploy needs no Twilio creds.
_twilio_client = None


def _twilio():
    global _twilio_client
    if _twilio_client is None:
        from twilio.rest import Client
        _twilio_client = Client(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)
    return _twilio_client


def _digits(phone: str) -> str:
    """E.164/plain → bare digits (what the Cloud API/360dialog 'to' field wants)."""
    return re.sub(r"\D", "", phone or "")


def _wa(number: str) -> str:
    """Ensure a number carries the 'whatsapp:' channel prefix (Twilio rejects a send,
    error 21910, if From and To aren't the same channel)."""
    number = (number or "").strip()
    return number if number.startswith("whatsapp:") else f"whatsapp:{number}"


# A line that is only dashes marks a bubble break — Poke-style multi-bubble replies
# (e.g. the four-part first message). Replies without it send as a single message.
_BUBBLE_BREAK = re.compile(r"\n\s*-{3,}\s*\n")

# --- Markdown → WhatsApp formatting (code-enforced platform rule) -----------
# The system prompt tells the model to write WhatsApp-native (*bold*, "- " lists),
# but Markdown habits leak (**bold**, ## headers, "* " bullets) and WhatsApp renders
# those literally — the user sees the asterisks. Convert deterministically here so
# a leak can never reach a phone.
_MD_BOLD = re.compile(r"\*\*(.+?)\*\*")
_MD_HEADER = re.compile(r"^#{1,6}\s+(.+?)\s*$", re.M)
_MD_BULLET = re.compile(r"^\s*\*\s+", re.M)


def to_wa_format(text: str) -> str:
    """Convert Markdown remnants to WhatsApp formatting: **x** → *x*, '# Head' →
    '*Head*', '* item' → '- item'. Applied to every outbound bubble."""
    text = _MD_BULLET.sub("- ", text)
    text = _MD_BOLD.sub(r"*\1*", text)
    text = _MD_HEADER.sub(lambda m: "*" + m.group(1).strip("* ") + "*", text)
    return text


def split_bubbles(text: str) -> list:
    """Split a reply into separate WhatsApp bubbles on '---' lines. No delimiter
    → a single-item list, so normal one-message replies are unaffected."""
    parts = [p.strip() for p in _BUBBLE_BREAK.split(text)]
    return [p for p in parts if p]


# ============================================================================
# INBOUND
# ============================================================================
def parse_inbound(form: dict) -> dict:
    """Twilio (sandbox) inbound: extract sender + text (+ media) from form data.

    Twilio sends the sender as 'whatsapp:+4917312345678' — strip the prefix so it
    matches how numbers are stored in families.manager_phone.
    """
    raw_from = form.get("From", "")            # e.g. "whatsapp:+4917312345678"
    phone = raw_from.replace("whatsapp:", "")  # → "+4917312345678"
    text = form.get("Body", "")
    num_media = int(form.get("NumMedia", "0"))
    media = [
        {"url": form.get(f"MediaUrl{i}"), "content_type": form.get(f"MediaContentType{i}", "")}
        for i in range(num_media)
        if form.get(f"MediaUrl{i}")
    ]
    # A WhatsApp REACTION (👍) counts as a reply (single-tap confirm of a delegation).
    if not text:
        text = form.get("Reaction") or form.get("ButtonText") or ""
    return {"phone": phone, "text": text, "has_media": num_media > 0, "media": media,
            "msg_id": form.get("MessageSid")}


_STATUS_RANK = {"sent": 1, "delivered": 2, "read": 3, "failed": 9}


def parse_statuses_360(payload: dict) -> list:
    """Delivery-status callbacks from the same webhook: [{msg_id, status, error_code}].
    July 2026 lesson: the send API said 'accepted' for three days while Meta delivered
    NOTHING (account restriction) — these callbacks are the only ground truth of
    delivery. Content-free by design: message id + status only, never text or phone."""
    try:
        value = payload["entry"][0]["changes"][0]["value"]
        statuses = value.get("statuses") or []
    except (KeyError, IndexError, TypeError):
        return []
    out = []
    for st in statuses:
        if not st.get("id") or st.get("status") not in _STATUS_RANK:
            continue
        err = None
        if st.get("status") == "failed":
            errs = st.get("errors") or []
            err = str((errs[0] or {}).get("code")) if errs else "unknown"
        out.append({"msg_id": st["id"], "status": st["status"], "error_code": err})
    return out


def parse_inbound_360(payload: dict):
    """360dialog (production) inbound: WhatsApp Cloud-API webhook JSON.

    Returns the same shape as parse_inbound, OR None for anything that isn't a user
    message (delivery/read status callbacks, etc.) so the webhook can ack and ignore it.

    360dialog gives the sender as bare digits ('4917...') — we add '+' so it matches
    families.manager_phone. Media arrives as an id (not a URL); download_media resolves it.
    """
    try:
        value = payload["entry"][0]["changes"][0]["value"]
    except (KeyError, IndexError, TypeError):
        return None
    messages = value.get("messages")
    if not messages:
        return None  # status callback or non-message event — ack and ignore

    msg = messages[0]
    mtype = msg.get("type")
    phone = "+" + msg.get("from", "")
    text = ""
    media = []
    reacted_to = None

    if mtype == "text":
        text = msg.get("text", {}).get("body", "")
    elif mtype in ("image", "audio", "voice", "video", "document", "sticker"):
        m = msg.get(mtype, {})
        mime = (m.get("mime_type") or "").split(";")[0].strip()  # drop "; codecs=opus"
        if m.get("id"):
            media.append({"url": m["id"], "content_type": mime})  # 'url' carries the media id
    elif mtype == "button":                       # template quick-reply button
        text = msg.get("button", {}).get("text", "")
    elif mtype == "interactive":                  # reply/list button tap
        inter = msg.get("interactive", {})
        text = (inter.get("button_reply") or inter.get("list_reply") or {}).get("title", "")
    elif mtype == "reaction":                     # 👍 = single-tap confirm
        text = msg.get("reaction", {}).get("emoji", "")
        if not text:
            return None  # REMOVING a reaction also fires a webhook (empty emoji) — ignore,
                         # or the user gets a confused "nichts erkannt" out of nowhere
        reacted_to = msg.get("reaction", {}).get("message_id")
    elif mtype == "contacts":                     # shared contact card(s) → text the brain
        parts = []                                #   can act on (save_partner / create_friend)
        for c in msg.get("contacts", []):
            name = (c.get("name") or {}).get("formatted_name") or ""
            phones = [p.get("phone") or p.get("wa_id") or "" for p in (c.get("phones") or [])]
            phones = [p for p in phones if p]
            if name or phones:
                parts.append(f"{name} ({', '.join(phones)})" if phones else name)
        if not parts:
            return None
        text = "[Kontakt geteilt: " + "; ".join(parts) + "]"

    return {"phone": phone, "text": text, "has_media": bool(media), "media": media,
            "msg_id": msg.get("id"),
            # For reactions: WHICH outbound message was reacted to (Meta wamid) —
            # lets code-level guards tie a 👍 to the exact message it answers.
            "reacted_to": reacted_to}


def _media_dbg(detail: str):
    """Media diagnostics into the events table (host app logs aren't always reachable;
    the DB is). Exception types / HTTP statuses / byte counts ONLY — never content or
    URLs (GDPR). Diagnostics must never break the pipeline."""
    try:
        from .db import log_event
        log_event(None, f"voicedbg:{detail}")
    except Exception:
        pass


def _send_dbg(detail: str):
    """Outbound-send diagnostics into the events table (same rationale as _media_dbg).
    HTTP status + template name + the PROVIDER's error string only — provider errors
    are generic ('lack of payment', 'undeliverable'), never our message content."""
    try:
        from .db import log_event
        log_event(None, f"wadbg:{detail}"[:180])
    except Exception:
        pass


def download_media(ref: str, content_type: str = "") -> bytes | None:
    """Fetch an inbound media file. `ref` is a Twilio media URL, or (360dialog) a media id.
    Returns raw bytes or None on failure. Bytes are transient (vision/transcription),
    never persisted — GDPR extract-then-delete. Failures log the error TYPE only."""
    kind = "audio" if (content_type or "").startswith("audio/") else "media"
    try:
        if IS_360:
            data = _download_media_360(ref)
            if data is None:
                _media_dbg(f"dl:{kind}:no_url")
            elif kind == "audio":
                _media_dbg(f"dl:audio:ok:{len(data)}b")
            return data
        resp = httpx.get(ref, auth=(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN),
                         follow_redirects=True, timeout=30)
        resp.raise_for_status()
        return resp.content
    except httpx.HTTPStatusError as e:
        log.info("media download failed: HTTP %s", e.response.status_code)
        _media_dbg(f"dl:{kind}:err:HTTP{e.response.status_code}")
        return None
    except Exception as e:
        log.info("media download failed: %s", type(e).__name__)  # type only, never content
        _media_dbg(f"dl:{kind}:err:{type(e).__name__}")
        return None


def _download_media_360(media_id: str) -> bytes | None:
    """360dialog v2 media (two steps):
      1. GET /{media-id} (with the key) → JSON containing a Meta 'lookaside' `url`.
      2. That lookaside URL needs Meta auth, so 360dialog proxies it: re-request the
         SAME path+query on the 360dialog host with the key.
    """
    from urllib.parse import urlparse
    auth = {"D360-API-KEY": D360_API_KEY}

    r = httpx.get(f"{D360_BASE_URL}/{media_id}", headers=auth, timeout=30)
    r.raise_for_status()
    url = (r.json() or {}).get("url")
    if not url:
        return None

    pu = urlparse(url)
    proxied = f"{D360_BASE_URL}{pu.path}" + (f"?{pu.query}" if pu.query else "")
    r2 = httpx.get(proxied, headers=auth, follow_redirects=True, timeout=30)
    r2.raise_for_status()
    return r2.content


# ============================================================================
# OUTBOUND
# ============================================================================
_FIXTURE_PREFIXES = ("+49999", "49999", "+49000", "49000")


def _is_fixture(phone: str) -> bool:
    """Test fixtures must NEVER reach the real send path: messaging nonexistent
    numbers looks like spam-list probing to Meta's classifier (2026-08-28: an e2e
    test against +49999... fixtures re-restricted the freshly verified account).
    Fixture sends succeed silently — flows behave normally, nothing leaves."""
    d = (phone or "").lstrip("+")
    return any((phone or "").startswith(p) or d.startswith(p.lstrip("+")) for p in _FIXTURE_PREFIXES)


# Provider message id of the most recent accepted send (360dialog only; None on
# Twilio/fixtures). Read it right after send_message when a later inbound
# reaction must be matched to THIS message (the Sprachnotiz launch offer).
last_sent_id: str | None = None
last_sent_ids: list = []   # every bubble of the LAST send_message, in order (list blocks are the tail)


def send_message(to_phone: str, text: str) -> bool:
    global last_sent_id, last_sent_ids
    last_sent_id = None
    last_sent_ids = []
    if _is_fixture(to_phone):
        return True   # fixture: pretend-success, never hit the provider
    """Send Luca's reply (free-form text). VALID ONLY inside the 24h window — for
    proactive/out-of-window sends use send_template().

    `to_phone` is plain E.164 ('+49...'). '---' bubble breaks send as separate
    messages (Poke-style pacing, e.g. the four-part first message).
    Returns True only if EVERY bubble was accepted by the provider — callers that
    promise delivery (delegation handoff, reminders) must check this, never assume."""
    ok = True
    for bubble in split_bubbles(text):
        bubble = to_wa_format(bubble)
        if IS_360:
            sent_id = _send_360_text(to_phone, bubble)
            ok = bool(sent_id) and ok
            last_sent_id = sent_id or last_sent_id
            last_sent_ids.append(sent_id)
        else:
            try:
                _twilio().messages.create(
                    from_=_wa(TWILIO_WHATSAPP_FROM), to=_wa(to_phone), body=bubble,
                )
            except Exception as e:
                log.info("twilio send failed: %s", type(e).__name__)
                ok = False
    return ok


def _send_360_text(to_phone: str, body: str) -> str | None:
    """Returns the provider's message id (truthy) on success, None on failure."""
    # Enable WhatsApp's link preview only when the message actually carries a URL
    # (e.g. the "Update" app link) — so it renders a branded card, not a bare link.
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": _digits(to_phone),
        "type": "text",
        "text": {"body": body, "preview_url": ("http://" in body or "https://" in body)},
    }
    try:
        r = httpx.post(f"{D360_BASE_URL}/messages", headers=_D360_HEADERS,
                       json=payload, timeout=30)
        r.raise_for_status()
        msgs = (r.json() or {}).get("messages") or [{}]
        return (msgs[0] or {}).get("id") or "accepted"
    except httpx.HTTPStatusError as e:
        # Common cause outside the 24h window: 'message undeliverable' → need a template.
        log.info("360dialog send failed: HTTP %s", e.response.status_code)  # no content
        _send_dbg(f"text:HTTP{e.response.status_code}:{e.response.text[:120]}")
        return None
    except Exception as e:
        log.info("360dialog send failed: %s", type(e).__name__)
        _send_dbg(f"text:{type(e).__name__}")
        return None


def send_voice_note(to_phone: str, audio_bytes: bytes) -> bool:
    """Send an Ogg/Opus audio as a real WhatsApp VOICE NOTE (mic waveform, tap to
    play). Two Cloud-API steps: upload the bytes to /media, then send an audio
    message with the returned id. Free-form → valid only inside the 24h window,
    like send_message. Returns False when unsupported (Twilio sandbox has no media
    upload here) or on any provider error — callers MUST fall back to sending the
    text; a voice feature never costs a message. Audio bytes are transient (never
    stored); diagnostics carry byte counts only."""
    if _is_fixture(to_phone):
        return True   # fixture guard — see _is_fixture
    if not IS_360 or not audio_bytes:
        return False
    try:
        up = httpx.post(
            f"{D360_BASE_URL}/media",
            headers={"D360-API-KEY": D360_API_KEY},
            data={"messaging_product": "whatsapp", "type": "audio/ogg"},
            # WhatsApp renders audio/ogg (opus) as a voice note; other types show
            # as a plain file attachment — exactly what we don't want.
            files={"file": ("voice.ogg", audio_bytes, "audio/ogg; codecs=opus")},
            timeout=30,
        )
        up.raise_for_status()
        media_id = (up.json() or {}).get("id")
        if not media_id:
            _send_dbg("audio:upload_no_id")
            return False
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": _digits(to_phone),
            "type": "audio",
            "audio": {"id": media_id},
        }
        r = httpx.post(f"{D360_BASE_URL}/messages", headers=_D360_HEADERS,
                       json=payload, timeout=30)
        r.raise_for_status()
        _send_dbg(f"audio:ok:{len(audio_bytes)}b")
        return True
    except httpx.HTTPStatusError as e:
        log.info("360dialog voice-note send failed: HTTP %s", e.response.status_code)
        _send_dbg(f"audio:HTTP{e.response.status_code}:{e.response.text[:120]}")
        return False
    except Exception as e:
        log.info("360dialog voice-note send failed: %s", type(e).__name__)
        _send_dbg(f"audio:{type(e).__name__}")
        return False


def send_image(to_phone: str, image_bytes: bytes, caption: str = "",
               mime: str = "image/jpeg") -> bool:
    """Send a picture with an optional caption (free-form → in-window only). Same
    two-step upload as voice notes. Returns False on the sandbox or any provider
    error — callers fall back to text so an image never costs a message."""
    if _is_fixture(to_phone):
        return True
    if not IS_360 or not image_bytes:
        return False
    try:
        up = httpx.post(f"{D360_BASE_URL}/media", headers={"D360-API-KEY": D360_API_KEY},
                        data={"messaging_product": "whatsapp", "type": mime},
                        files={"file": ("image.jpg", image_bytes, mime)}, timeout=30)
        up.raise_for_status()
        media_id = (up.json() or {}).get("id")
        if not media_id:
            _send_dbg("image:upload_no_id")
            return False
        body = {"id": media_id}
        if caption:
            body["caption"] = caption[:1024]
        r = httpx.post(f"{D360_BASE_URL}/messages", headers=_D360_HEADERS, json={
            "messaging_product": "whatsapp", "recipient_type": "individual",
            "to": _digits(to_phone), "type": "image", "image": body}, timeout=30)
        r.raise_for_status()
        _send_dbg(f"image:ok:{len(image_bytes)}b")
        return True
    except httpx.HTTPStatusError as e:
        log.info("360dialog image send failed: HTTP %s", e.response.status_code)
        _send_dbg(f"image:HTTP{e.response.status_code}:{e.response.text[:120]}")
        return False
    except Exception as e:
        log.info("360dialog image send failed: %s", type(e).__name__)
        _send_dbg(f"image:{type(e).__name__}")
        return False


def send_contact_card(to_phone: str) -> bool:
    """Send Luca's own contact card (native `contacts` message) — the shareable
    referral artifact: the recipient forwards it to a friend in two taps, the friend
    taps 'Nachricht' and lands in a fresh Luca chat. Free-form (in-session only);
    360dialog-only — on the Twilio sandbox we fall back to a plain text with the
    number, so the tool contract holds everywhere."""
    if _is_fixture(to_phone):
        return True   # fixture guard — see _is_fixture
    from .config import MARA_WA_NUMBER
    if not IS_360:
        return send_message(to_phone,
                            f"Meine Nummer zum Weitergeben: {MARA_WA_NUMBER} — "
                            f"einfach als Kontakt „Luca“ speichern und weiterleiten.")
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": _digits(to_phone),
        "type": "contacts",
        "contacts": [{
            # formatted_name is what the saved contact is called → the chat header
            # then reads "Luca" instead of the raw number
            "name": {"formatted_name": "Luca", "first_name": "Luca"},
            "phones": [{"phone": "+" + _digits(MARA_WA_NUMBER), "type": "WORK",
                        "wa_id": _digits(MARA_WA_NUMBER)}],
            "org": {"company": "Luca"},
            "urls": [{"url": "https://sagsluca.de", "type": "WORK"}],
        }],
    }
    try:
        r = httpx.post(f"{D360_BASE_URL}/messages", headers=_D360_HEADERS,
                       json=payload, timeout=30)
        r.raise_for_status()
        return True
    except httpx.HTTPStatusError as e:
        log.info("360dialog contact send failed: HTTP %s", e.response.status_code)
        _send_dbg(f"contact:HTTP{e.response.status_code}:{e.response.text[:120]}")
        return False
    except Exception as e:
        log.info("360dialog contact send failed: %s", type(e).__name__)
        _send_dbg(f"contact:{type(e).__name__}")
        return False


def send_cta_url(to_phone: str, body: str, button_text: str, url: str,
                 footer: str = "") -> bool:
    """Send an interactive CTA-URL message: a body line + a tappable button that opens
    `url`, so the raw URL never shows as text in the chat. Free-form (in-session) — VALID
    ONLY inside the 24h window, like send_message. Returns False if unsupported (Twilio)
    or the provider rejects it, so the caller can fall back to a plain text link.

    WhatsApp caps: button display_text ≤ 20 chars (code-enforced), body ≤ 1024, footer ≤ 60."""
    if _is_fixture(to_phone):
        return True   # fixture guard — see _is_fixture
    if not IS_360:
        return False   # Twilio sandbox: no interactive support → caller sends text
    interactive = {
        "type": "cta_url",
        "body": {"text": body[:1024]},
        "action": {"name": "cta_url",
                   "parameters": {"display_text": button_text[:20], "url": url}},
    }
    if footer:
        interactive["footer"] = {"text": footer[:60]}
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": _digits(to_phone),
        "type": "interactive",
        "interactive": interactive,
    }
    try:
        r = httpx.post(f"{D360_BASE_URL}/messages", headers=_D360_HEADERS,
                       json=payload, timeout=30)
        r.raise_for_status()
        return True
    except httpx.HTTPStatusError as e:
        log.info("360dialog cta_url send failed: HTTP %s", e.response.status_code)
        return False
    except Exception as e:
        log.info("360dialog cta_url send failed: %s", type(e).__name__)
        return False


# Meta stores each template under the language it was SUBMITTED as — these two were
# registered as 'en' (German copy regardless); sending them as 'de' would 404.
_TEMPLATE_LANG = {"lucapartnerhandoff": "en", "partnertask": "en"}

# Registered template names where they differ from the code's semantic names
# (submitted without underscores in the 360dialog hub).
_TEMPLATE_ALIAS = {"reminder_manager": "remindermanager",
                   "task_done_manager": "taskdonemanager",
                   "signup_nudge": "signupnudge",
                   "daily_update": "dailyupdate"}


def send_template(to_phone: str, name: str, language: str = "de", body_params: list | None = None,
                  button_url_param: str | None = None) -> bool:
    """Send an APPROVED template (the only thing allowed outside the 24h window).
    `body_params` fills the {{1}}, {{2}}, … in order. Templates must be approved in
    360dialog first (see docs/whatsapp-templates.md). Twilio path is sandbox-only and
    has no template support here — proactive sends require the 360dialog provider.
    Returns True only if the provider accepted the send — while a template is still
    in Meta review, this returns False and callers must retry later, never pretend."""
    global last_sent_id
    last_sent_id = None   # before the early returns, like send_message — never stale
    if _is_fixture(to_phone):
        return True   # fixture guard — see _is_fixture
    if not IS_360:
        log.info("send_template called on non-360dialog provider — skipped (%s)", name)
        return False
    name = _TEMPLATE_ALIAS.get(name, name)
    language = _TEMPLATE_LANG.get(name, language)
    components = []
    if body_params:
        components.append({
            "type": "body",
            "parameters": [{"type": "text", "text": str(p)} for p in body_params],
        })
    if button_url_param:
        # dynamic URL button: fills the {{1}} suffix of the template's button URL
        components.append({
            "type": "button", "sub_type": "url", "index": "0",
            "parameters": [{"type": "text", "text": str(button_url_param)}],
        })
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": _digits(to_phone),
        "type": "template",
        "template": {
            "name": name,
            "language": {"code": language},
            **({"components": components} if components else {}),
        },
    }
    try:
        r = httpx.post(f"{D360_BASE_URL}/messages", headers=_D360_HEADERS,
                       json=payload, timeout=30)
        r.raise_for_status()
        try:   # provider id, so a later 👍 REACTION can be matched to THIS nudge
            last_sent_id = (r.json().get("messages") or [{}])[0].get("id") or None
        except Exception:
            last_sent_id = None
        return True
    except httpx.HTTPStatusError as e:
        log.info("360dialog template send failed: HTTP %s (%s)", e.response.status_code, name)
        _send_dbg(f"tpl:{name}:HTTP{e.response.status_code}:{e.response.text[:120]}")
        return False
    except Exception as e:
        log.info("360dialog template send failed: %s (%s)", type(e).__name__, name)
        _send_dbg(f"tpl:{name}:{type(e).__name__}")
        return False
