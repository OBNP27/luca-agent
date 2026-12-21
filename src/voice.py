"""
voice.py — the speech boundary, both directions.

  - transcribe(): WhatsApp voice notes → text (speech-to-text).
  - synthesize(): Luca's reply text → an Ogg/Opus voice note (text-to-speech),
    for the Sprachnotiz morning update and voice-note replies.

Claude has no audio input or output, so both directions need Google Cloud Speech.
This is the ONE place that talks to a speech provider — swap providers here without
touching the webhook or the agent (same one-file-per-external-service rule as
whatsapp.py).

Provider: Google Cloud Speech-to-Text via the **EU regional endpoint**
(eu-speech.googleapis.com) → audio is processed in Europe, consistent with our
EU-residency posture (Bedrock Frankfurt, Supabase Frankfurt). Language: de-DE.

Auth (no key ever hardcoded), whichever is set:
  - GOOGLE_APPLICATION_CREDENTIALS → path to the service-account JSON (local dev)
  - GOOGLE_SERVICE_ACCOUNT_JSON    → the JSON content on one line (Railway/cloud)

Raw audio is transcribed and dropped — never persisted, never logged (GDPR).
"""

from __future__ import annotations

import json
import logging

from .config import (
    GOOGLE_SERVICE_ACCOUNT_JSON,
    GOOGLE_STT_LANGUAGE,
    GOOGLE_STT_ALT_LANGUAGES,
    GOOGLE_TTS_VOICE,
    VOICE_ENABLED,
)

log = logging.getLogger(__name__)

# EU data-residency endpoints (audio never leaves Europe — consistent with the
# Supabase-Frankfurt / Bedrock-Frankfurt posture).
_EU_ENDPOINT = "eu-speech.googleapis.com"
_EU_TTS_ENDPOINT = "eu-texttospeech.googleapis.com"


def _dbg(detail: str):
    """Voice diagnostics into the events table — the host's app logs aren't reachable
    from every machine, the DB is. Exception types / byte counts ONLY, never audio,
    text or URLs (GDPR logging rule). Diagnostics must never break the pipeline."""
    try:
        from .db import log_event
        log_event(None, f"voicedbg:{detail}")
    except Exception:
        pass


def _client():
    """Build a Speech client pinned to the EU endpoint, using whichever credential
    source is configured. GOOGLE_APPLICATION_CREDENTIALS (a file path) is picked up
    automatically by the Google library; a JSON-content env var is loaded explicitly."""
    from google.cloud import speech
    opts = {"api_endpoint": _EU_ENDPOINT}
    if GOOGLE_SERVICE_ACCOUNT_JSON:
        from google.oauth2 import service_account
        creds = service_account.Credentials.from_service_account_info(
            json.loads(GOOGLE_SERVICE_ACCOUNT_JSON)
        )
        return speech.SpeechClient(credentials=creds, client_options=opts)
    return speech.SpeechClient(client_options=opts)  # reads GOOGLE_APPLICATION_CREDENTIALS


# Rates Google accepts for OGG_OPUS. The OpusHead header may carry others (e.g.
# 44100) — snap to the nearest legal value rather than get an InvalidArgument.
_OPUS_RATES = (8000, 12000, 16000, 24000, 48000)

# Google's synchronous recognize() rejects audio over ~60s; leave headroom.
MAX_SYNC_SECONDS = 55


def opus_duration_s(audio_bytes: bytes) -> float:
    """Rough duration of an Ogg/Opus file: the LAST page's granule position is the
    total decoded sample count at 48 kHz (the Opus granule rate is always 48k,
    independent of the input rate). 0.0 if unparseable — callers treat that as
    'short enough to try'."""
    i = audio_bytes.rfind(b"OggS")
    if i < 0 or len(audio_bytes) < i + 14:
        return 0.0
    granule = int.from_bytes(audio_bytes[i + 6:i + 14], "little", signed=True)
    return max(0.0, granule / 48000.0)


def _opus_input_rate(audio_bytes: bytes) -> int:
    """Read the input sample rate from the Ogg OpusHead header (uint32 LE at magic+12).

    Google requires sample_rate_hertz to MATCH the header — a mismatch doesn't error,
    it silently returns EMPTY results (the audio decodes at the wrong speed). WhatsApp
    voice notes are recorded at 16 kHz; desktop/browser recordings are often 48 kHz —
    so this must be parsed per file, never pinned. Falls back to 16000 (the WhatsApp
    voice-note rate) if the header can't be read."""
    i = audio_bytes.find(b"OpusHead", 0, 512)
    if i >= 0 and len(audio_bytes) >= i + 16:
        rate = int.from_bytes(audio_bytes[i + 12:i + 16], "little")
        if rate > 0:
            return min(_OPUS_RATES, key=lambda r: abs(r - rate))
    return 16000


def transcribe(audio_bytes: bytes, content_type: str = "audio/ogg") -> str | None:
    """Transcribe a German voice note to text. Returns None if voice isn't configured
    or transcription fails/returns nothing — the caller then asks the user to type
    instead (never silently drops). Logs failures pseudonymously, never the audio.

    The sample rate is parsed from the Opus header per file (see _opus_input_rate —
    pinning it caused silently-empty transcripts for real WhatsApp notes). Sync
    recognize handles short notes (the common case); >~60s needs long-running
    recognize (known TODO)."""
    if not VOICE_ENABLED:
        _dbg("stt:disabled")
        return None
    if not audio_bytes:
        _dbg("stt:no_bytes")
        return None
    rate = _opus_input_rate(audio_bytes)
    try:
        from google.cloud import speech
        config = speech.RecognitionConfig(
            encoding=speech.RecognitionConfig.AudioEncoding.OGG_OPUS,
            sample_rate_hertz=rate,   # must match the OpusHead, or results come back empty
            language_code=GOOGLE_STT_LANGUAGE,
            alternative_language_codes=GOOGLE_STT_ALT_LANGUAGES or None,
            enable_automatic_punctuation=True,
        )
        resp = _client().recognize(
            config=config, audio=speech.RecognitionAudio(content=audio_bytes)
        )
        text = " ".join(
            r.alternatives[0].transcript for r in resp.results if r.alternatives
        ).strip()
        if not text:
            log.info("voice transcription returned empty")  # no audio content logged
            _dbg(f"stt:empty:{len(audio_bytes)}b:{rate}hz")
            return None
        _dbg(f"stt:ok:{len(audio_bytes)}b:{rate}hz:{len(text)}ch")
        return text
    except Exception as e:
        log.info("voice transcription failed: %s", type(e).__name__)  # type only, no content
        _dbg(f"stt:err:{type(e).__name__}:{rate}hz")
        return None


# ============================================================================
# TEXT → SPEECH (Luca's voice-note replies)
# ============================================================================

# Female German voices to fall back through when the configured voice isn't
# available. Verified against the EU endpoint 2026-09-08 (only -G exists there in
# the Neural2/Wavenet families). Order = quality: Chirp3-HD (most natural) first.
_TTS_FALLBACK_VOICES = ("de-DE-Chirp3-HD-Leda", "de-DE-Chirp3-HD-Kore",
                        "de-DE-Neural2-G", "de-DE-Wavenet-G")

# Remembered across calls: the first voice that actually worked, so a bad
# configured name doesn't cost a failed API round-trip on every synthesis.
_tts_working_voice: str | None = None

# Above this the reply is sent as TEXT instead (never truncated mid-sentence into
# a voice note that silently drops the rest). ~1200 chars ≈ 90s spoken — well past
# the ≤45s promise, so hitting it means the compose ignored the cap anyway.
_TTS_MAX_CHARS = 1200

# One RPC must never hang the caller: on the proactive path a stalled call would
# freeze the whole cron tick for every family behind it.
_TTS_TIMEOUT_S = 30

# Errors that will fail identically for every voice — stop the chain immediately
# instead of burning one RPC per fallback voice.
_TTS_SYSTEMIC = ("PermissionDenied", "Unauthenticated", "DeadlineExceeded",
                 "ServiceUnavailable")


def _tts_client():
    """Text-to-Speech client pinned to the EU endpoint — same credential logic as
    the speech client (file path picked up automatically, or explicit env JSON)."""
    from google.cloud import texttospeech
    from google.api_core.client_options import ClientOptions
    opts = ClientOptions(api_endpoint=_EU_TTS_ENDPOINT)
    if GOOGLE_SERVICE_ACCOUNT_JSON:
        from google.oauth2 import service_account
        creds = service_account.Credentials.from_service_account_info(
            json.loads(GOOGLE_SERVICE_ACCOUNT_JSON)
        )
        return texttospeech.TextToSpeechClient(credentials=creds, client_options=opts)
    return texttospeech.TextToSpeechClient(client_options=opts)


def _speakable(text: str) -> str:
    """Strip what reads fine but sounds wrong: WhatsApp formatting marks, list
    dashes, and emoji/symbols a TTS voice would name out loud ('Häkchen')."""
    import re
    text = re.sub(r"^\s*-\s+", "", text, flags=re.M)      # "- item" list markers
    text = re.sub(r"[*_]", "", text)                       # *bold* / _italic_ marks
    text = re.sub(r"[\U0001F000-\U0001FAFF☀-➿]", "", text)  # emoji/symbols a voice would narrate
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip()


def voice_out_available() -> bool:
    """Can Luca SEND voice notes on this deployment? Needs the Google credentials
    AND the 360dialog/Cloud-API provider (the Twilio sandbox has no media upload
    here). Every voice-out decision — the launch offer, the opt-in tool, the
    proactive update, the mirror rule — asks this, so no path can promise a
    voice note the pipe can't deliver."""
    from .whatsapp import IS_360
    return VOICE_ENABLED and IS_360


def synthesize(text: str) -> bytes | None:
    """Turn Luca's reply text into an Ogg/Opus voice note (what WhatsApp renders
    with the mic waveform). Returns None if voice isn't configured, the text is
    too long to speak whole, or synthesis fails — callers then send the text
    instead (a voice feature must never cost a message). The composed text itself
    is already persisted in messages; the audio is transient and never stored
    (GDPR extract-then-delete, same as inbound)."""
    global _tts_working_voice
    if not VOICE_ENABLED:
        _dbg("tts:disabled")
        return None
    spoken = _speakable(text or "")
    if not spoken:
        _dbg("tts:empty_text")
        return None
    if len(spoken) > _TTS_MAX_CHARS:
        _dbg(f"tts:too_long:{len(spoken)}ch")
        return None
    try:
        client = _tts_client()
        # The remembered working voice goes first; the full chain stays behind it
        # so a voice that stops working (quota, withdrawn from the region) degrades
        # to the next one instead of silently turning every update into text.
        chain = (GOOGLE_TTS_VOICE, *_TTS_FALLBACK_VOICES)
        candidates = ((_tts_working_voice,) if _tts_working_voice else ()) + chain
        last_err = "no_voice"
        for name in dict.fromkeys(v for v in candidates if v):  # de-duped, order kept
            audio, last_err = _synthesize_with(client, name, spoken)
            if audio:
                _tts_working_voice = name
                _dbg(f"tts:ok:{len(spoken)}ch:{len(audio)}b:{name}")
                return audio
            if name == _tts_working_voice:
                _tts_working_voice = None   # forget a voice that just failed
            if last_err in _TTS_SYSTEMIC:
                break
        _dbg(f"tts:err:{last_err}")
        log.info("tts synthesis failed: %s", last_err)  # type only, never text
        return None
    except Exception as e:
        _dbg(f"tts:err:{type(e).__name__}")
        log.info("tts synthesis failed: %s", type(e).__name__)
        return None


def _synthesize_with(client, voice_name: str, spoken: str):
    """One bounded synthesis attempt → (audio_bytes | None, error_type)."""
    from google.cloud import texttospeech
    try:
        resp = client.synthesize_speech(
            input=texttospeech.SynthesisInput(text=spoken),
            voice=texttospeech.VoiceSelectionParams(language_code="de-DE", name=voice_name),
            audio_config=texttospeech.AudioConfig(
                audio_encoding=texttospeech.AudioEncoding.OGG_OPUS),
            timeout=_TTS_TIMEOUT_S,
        )
        return (resp.audio_content or None), ("" if resp.audio_content else "empty_audio")
    except Exception as e:
        return None, type(e).__name__


def speak_or_text(to_phone: str, text: str, send_text) -> str:
    """Deliver `text` as a voice note if it can be spoken, else via send_text(phone,
    text). Returns "voice", "text", or "" when nothing could be sent. The one
    place the voice-first-text-safety-net rule lives (used by the proactive update,
    the mirror reply and the opt-in confirmation)."""
    from .whatsapp import send_voice_note
    audio = synthesize(text)
    if audio and send_voice_note(to_phone, audio):
        return "voice"
    return "text" if send_text(to_phone, text) else ""
