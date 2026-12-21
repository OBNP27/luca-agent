"""
taste_test.py — personality taste test for Mara's voice.

Runs a fixed set of scenarios through the REAL agent (real prompt, real model, real
tools against the demo family) and prints the replies, so a prompt change can be
felt side by side instead of guessed at. Each scenario starts from a CLEAN demo
conversation — history is wiped between scenarios so they don't contaminate each other.

Usage:  python -m scripts.taste_test            # all scenarios
        python -m scripts.taste_test 3 7        # just scenarios 3 and 7

Uses the SAME demo family as /dev and scripts/talk.py (+490000000001) — never real data.
"""

import sys

from dotenv import load_dotenv

load_dotenv(".env")

from src.db import fetch_one, execute  # noqa: E402
from src.agent import handle_message  # noqa: E402
from src.devchat import _ensure_demo_family  # noqa: E402

# (label, [turns...]) — multi-turn scenarios feed each turn in order.
SCENARIOS = [
    ("Test-Ping", ["Test"]),
    ("Capture mit Datum", ["Tom braucht Mittwoch sein Sportzeug"]),
    ("Leere Liste", ["was ist offen?"]),
    ("Danke", ["danke dir!"]),
    ("Smalltalk", ["Guten Morgen, was geht?"]),
    ("Zweimal dieselbe Frage", ["was steht diese Woche an?", "was steht diese Woche an?"]),
    ("Gestresst (KEIN Witz erlaubt)", ["puh, der Kinderarzttermin morgen früh stresst mich total"]),
    ("Erledigt melden", ["Sportzeug für Lina packen", "ist gepackt"]),
    ("Playful", ["bist du eigentlich ein Roboter?"]),
    ("Foto-Ersatz (Text-Einladung)", ["Lina ist am Samstag 14 Uhr bei Mias Geburtstag eingeladen"]),
]


def reset_demo(fam):
    execute("delete from messages where family_id=%s", (fam["id"],))
    execute("delete from tasks where family_id=%s", (fam["id"],))


def main():
    only = {int(a) for a in sys.argv[1:]} if len(sys.argv) > 1 else None
    fam = _ensure_demo_family()
    for i, (label, turns) in enumerate(SCENARIOS, 1):
        if only and i not in only:
            continue
        reset_demo(fam)
        # seed history so it's not a first contact (intro would hijack the turn)
        execute("insert into messages (family_id, role, content, party) values (%s,'user','Hallo','manager')", (fam["id"],))
        execute("insert into messages (family_id, role, content, party) values (%s,'assistant','Hallo Anna 👋','manager')", (fam["id"],))
        print(f"\n{'='*62}\n{i}. {label}")
        for turn in turns:
            interims = []
            reply = handle_message(fam, turn, notify=interims.append,
                                   send_to=lambda p, t: True)
            print(f"   Sie:  {turn}")
            for x in interims:
                print(f"   Mara~ {x}")
            print(f"   Mara: {reply}")
    reset_demo(fam)
    print(f"\n{'='*62}\n(demo family reset)")


if __name__ == "__main__":
    main()
