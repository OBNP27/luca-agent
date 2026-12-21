"""
talk.py — chat with Mara from the terminal (no WhatsApp needed).

Each run sends ONE message; the conversation persists in the database (the
`messages` table), so several runs in a row form a real conversation WITH memory.
This is the quickest way to feel the voice, the four-bubble first message, date
handling, and the create_kid / set_preference flows — before any Twilio wiring.

It talks as a dedicated demo family ("Anna" in Essen, kid "Lina"), created on first
use, so your real test family is left alone.

Usage (from the mara-backend folder):
  ./.venv/bin/python scripts/talk.py --reset      # start over (next message = first contact)
  ./.venv/bin/python scripts/talk.py "Hey Mara, wer bist du?"
  ./.venv/bin/python scripts/talk.py "Lina hat Mittwoch Schwimmen, sie braucht den Beutel"
  ./.venv/bin/python scripts/talk.py "kannst du dich bitte kürzer fassen"
  ./.venv/bin/python scripts/talk.py --show       # show the family + open tasks
"""

import sys
import argparse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.db import fetch_one, fetch_all, execute  # noqa: E402
from src.agent import handle_message  # noqa: E402
from src.whatsapp import split_bubbles  # noqa: E402

DEMO_PHONE = "+490000000001"  # sentinel — not a real number; isolates demo data


def ensure_demo_family() -> dict:
    """Return the demo family, creating it (with one kid) on first use."""
    fam = fetch_one("select * from families where manager_phone=%s", (DEMO_PHONE,))
    if fam:
        return fam
    fam = execute(
        """insert into families (manager_name, manager_phone, partner_name, city, bundesland)
           values (%s, %s, %s, %s, %s) returning *""",
        ("Anna", DEMO_PHONE, "Markus", "Essen", "Nordrhein-Westfalen"),
    )
    execute(
        "insert into kids (family_id, name, birthdate, context_freetext) values (%s, %s, %s, %s)",
        (fam["id"], "Lina", "2020-05-01", "Mag Fußball und Malen"),
    )
    print("(created demo family: Anna in Essen, kid Lina)")
    return fetch_one("select * from families where id=%s", (fam["id"],))


def reset(fam: dict):
    """Wipe the conversation so the next message is a fresh first contact."""
    execute("delete from messages where family_id=%s", (fam["id"],))
    execute("delete from tasks where family_id=%s", (fam["id"],))
    execute("delete from kids where family_id=%s and name <> 'Lina'", (fam["id"],))
    execute("update families set tone_preference=null where id=%s", (fam["id"],))
    print("✅ reset — next message will be Mara's first contact.")


def show(fam: dict):
    fam = fetch_one("select * from families where id=%s", (fam["id"],))
    print(f"Family: {fam['manager_name']} ({fam['city']}), partner {fam['partner_name']}")
    print(f"Tone preference: {fam['tone_preference'] or '—'}")
    kids = fetch_all("select name, context_freetext from kids where family_id=%s", (fam["id"],))
    print("Kids: " + (", ".join(f"{k['name']} ({k['context_freetext']})" for k in kids) or "—"))
    tasks = fetch_all(
        "select title, due, status from tasks where family_id=%s order by created_at", (fam["id"],)
    )
    print("Open tasks:" + ("" if tasks else " —"))
    for t in tasks:
        print(f"  • {t['title']} | due {t['due']} | {t['status']}")


def main():
    ap = argparse.ArgumentParser(description="Chat with Mara from the terminal.")
    ap.add_argument("message", nargs="?", help="what to say to Mara")
    ap.add_argument("--reset", action="store_true", help="clear the conversation")
    ap.add_argument("--show", action="store_true", help="show family + open tasks")
    args = ap.parse_args()

    fam = ensure_demo_family()

    if args.reset:
        reset(fam)
    if args.show:
        show(fam)
    if not args.message:
        if not (args.reset or args.show):
            ap.print_help()
        return

    print(f"\n🧑  {args.message}\n")
    reply = handle_message(fam, args.message)
    for bubble in split_bubbles(reply):
        print(f"🌿  {bubble}\n")


if __name__ == "__main__":
    main()
