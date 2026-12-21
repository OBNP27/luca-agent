"""
messages_copy.py — Luca's canonical first-contact copy + the onboarding deep link.

The first message is DETERMINISTIC (sent verbatim, filled with the family's real
data) — NOT composed by the model — so it never drifts from the agreed copy.
build_first_message(family) returns two lists of bubbles (Section 1, Section 2);
the send layer delivers them typing-paced and Section 2 follows Section 1
automatically, with no wait for a reply (see main.deliver_first_message).

Example names in comments are illustrative only — every {…} is filled from the
real family row at runtime.
"""

from urllib.parse import quote

# Text prefilled in the WhatsApp deep link on the onboarding success screen.
# "Wer bist du?" makes the manager the initiator (Poke pattern). Attribution rests
# on the phone-number match + invisibly-encoded family id, NOT this visible text.
DEEPLINK_TEXT = "Hey Luca, wer bist du?"


def build_deeplink(whatsapp_number: str) -> str:
    """wa.me handoff link for the onboarding success screen.
    `whatsapp_number` is the business number in plain digits (no +, spaces)."""
    return f"https://wa.me/{whatsapp_number}?text={quote(DEEPLINK_TEXT)}"


# Short topic word per onboarding preference chip (families.focus_areas), woven into
# the intro's disclosure sentence (no separate bubble — keeps the intro short).
# None = already named in the sentence (the daily update).
FOCUS_TOPICS = {
    "Arzttermine": "Arzttermine",
    "Hobbys & Aktivitäten": "Hobbys",
    "Schule & Kita": "Schule und Kita",
    "Aufgaben verteilen": "Aufgaben, die du abgibst",
    "Wochenüberblick": None,
    "Geburtstage": "Geburtstage",
    "Ferien & Ausflüge": "Ferien und Ausflüge",
    "Wochenend-Ideen": "Wochenend-Ideen",
}


def _join_names(names: list) -> str:
    """['Lina'] → 'Lina'; ['Lina','Tom'] → 'Lina und Tom';
       ['Lina','Tom','Mia'] → 'Lina, Tom und Mia'. Also used for topic lists."""
    names = [n for n in (names or []) if n]
    if not names:
        return ""
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " und " + names[-1]


def build_first_message(family: dict):
    """Return (section1_bubbles, section2_bubbles) — deterministic, filled with the
    family's real data. Bubbles send one at a time, typing-paced; Section 2 follows
    Section 1 automatically."""
    from .family import get_kids

    parent = (family.get("manager_name") or "").strip() or "du"
    partner = (family.get("partner_name") or "").strip()
    kids = get_kids(family["id"])
    # First names only: the wizard may store "Felix Muster", and greeting like a
    # school register broke the aha moment (Clara, 2026-09-09).
    kid_names = _join_names([(k.get("name") or "").split(" ")[0] for k in kids])

    # ---------- Section 1 ----------
    # THREE short bubbles max (Nina feedback 2026-09-02: "too much text, can't
    # digest" — the second too-much complaint; another tester said the same in July).
    # Rule: one breath per bubble. No feature promises (17-Uhr-Update, focus
    # areas), no team tip — capabilities reveal through use; the brain raises
    # the team topic days later (TEAM TOPIC rule in agent.py).
    section1 = [
        f"Hallo {parent} 👋 Schön, dass du da bist. Kurz zu mir: ich bin kein "
        "Mensch — ich bin dein automatischer Helfer für den Familienalltag.",
    ]
    if kid_names:
        # THE aha bubble: Luca already knows the kids — with personality when the
        # wizard captured any, never a verification question.
        flavored = [k for k in kids if (k.get("context_freetext") or "").strip()]
        if flavored:
            k = flavored[0]
            # Her text exactly as typed after the colon — lowercasing the first letter
            # mangled German nouns ("klasse 3c").
            ctx = k["context_freetext"].strip().rstrip(".")
            first = (k.get("name") or "").split(" ")[0]
            section1.append(
                f"Ich weiß schon einiges über {first}: {ctx} — da denk ich ab jetzt mit."
            )
        else:
            section1.append(
                f"{kid_names} kenne ich schon — den Rest lerne ich nebenbei kennen."
            )
    # No kids given: say nothing about kids — asking for a list is load (July
    # principle: offered, never demanded). The brain asks naturally later.

    # ---------- Section 2 ----------
    section2 = [
        "Schick mir einfach, was dir durch den Kopf geht — Notiz, Foto, "
        "Sprachnachricht. Ich kümmer mich. Was du mir schreibst, bleibt zwischen uns: "
        "dein Partner sieht nur, was du ihm abgibst oder was ihr als Familien-Notiz "
        "teilt — sonst nichts. Löschen kannst du alles jederzeit. (Und wenn's mal zu "
        "viel wird: einfach „Pause“ schreiben.)",
    ]
    return section1, section2


# ---------------------------------------------------------------------------
# Sprachnotiz (voice-note) updates — deterministic copy.
# ---------------------------------------------------------------------------
# Sent as its OWN message right after every in-window daily update. A 👍 on THIS
# message (reaction targeting it, or a typed 👍 while it is Luca's last message)
# gets that update read aloud and opens a short voice session — per update, never
# a standing mode. Being a separate message is what makes the 👍 unambiguous.
VOICE_ASK_LINE = "Magst du das als Sprachnotiz hören — zum Beispiel im Auto? Einfach 👍."

# When the voice note can't be produced right now — the text update is already
# there, so this is honest and small, never a re-send.
VOICE_FALLBACK_TEXT = (
    "Die Sprachnotiz klappt gerade nicht — dein Update steht oben als Text. "
    "Ich probier's beim nächsten Mal wieder."
)

# Partner side — never pushed. Offered ONCE per day at most, only right after a
# hand-off landed or the partner jotted something onto his own list (the moments
# he has something worth hearing), and always available by asking ("Sprachnotiz").
PARTNER_VOICE_ASK_LINE = ("Magst du deine Liste auch mal als Sprachnotiz hören — zum Beispiel "
                          "unterwegs? Einfach 👍.")
PARTNER_VOICE_FALLBACK_TEXT = ("Die Sprachnotiz klappt gerade nicht — frag mich einfach "
                               "„was liegt an?“, dann schreib ich's dir.")
