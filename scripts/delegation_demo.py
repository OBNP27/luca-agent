"""
delegation_demo.py — drive the full delegation loop end to end, both sides.

The /dev preview is a single person's chat, so it can't show the partner. This
script simulates BOTH Anna (manager) and Markus (partner) against the real Mara
brain + DB, and prints every message — including the cross-person ones Mara sends
(the partner hand-off, and the close-the-loop ping back to the manager).

Run:  ./.venv/bin/python scripts/delegation_demo.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.db import fetch_one, execute
from src.agent import handle_message, handle_partner_message

MANAGER_PHONE = "+490000000001"
PARTNER_PHONE = "+490000000002"


def ensure_family():
    fam = fetch_one("select * from families where manager_phone=%s", (MANAGER_PHONE,))
    if not fam:
        fam = execute(
            """insert into families (manager_name, manager_phone, partner_name, partner_phone, city, bundesland)
               values (%s,%s,%s,%s,%s,%s) returning *""",
            ("Anna", MANAGER_PHONE, "Markus", PARTNER_PHONE, "Essen", "Nordrhein-Westfalen"),
        )
        execute("insert into kids (family_id, name, context_freetext) values (%s,%s,%s)",
                (fam["id"], "Lina", "Mag Fußball und Malen"))
    else:
        execute("update families set partner_name='Markus', partner_phone=%s where id=%s",
                (PARTNER_PHONE, fam["id"]))
        fam = fetch_one("select * from families where id=%s", (fam["id"],))
    return fam


def reset(fam):
    execute("delete from messages where family_id=%s", (fam["id"],))
    execute("delete from tasks where family_id=%s", (fam["id"],))


def label(fam, phone):
    return "Anna (Managerin)" if phone == fam["manager_phone"] else "Markus (Partner)"


def main():
    fam = ensure_family()
    reset(fam)

    # send_to prints cross-person messages Mara initiates (hand-off / close-the-loop).
    def send_to(phone, text):
        print(f"   📤 Mara → {label(fam, phone)}: {text}\n")

    def turn(runner, who, text):
        print(f"🧑 {who}: {text}")
        reply = runner(fam, text, notify=lambda t: print(f"🌿 Mara: {t}"),
                       send_to=send_to)
        print(f"🌿 Mara: {reply}\n")

    print("=" * 70)
    print("STEP 1 — Anna delegates (Mara should CONFIRM before messaging Markus)")
    print("=" * 70)
    turn(handle_message, "Anna", "Markus soll bis Freitag die Winterreifen wechseln")

    print("=" * 70)
    print("STEP 2 — Anna confirms → Mara messages Markus + reassures Anna")
    print("=" * 70)
    turn(handle_message, "Anna", "ja, schreib ihn an")

    print("=" * 70)
    print("STEP 3 — Markus replies that it's done → loop closes back to Anna")
    print("=" * 70)
    turn(handle_partner_message, "Markus", "hab die reifen gewechselt, ist erledigt")

    print("=" * 70)
    print("STEP 4 — task status in the DB")
    print("=" * 70)
    for t in execute("select 1") or []:
        pass
    from src.db import fetch_all
    for t in fetch_all("select title, assignee, status from tasks where family_id=%s", (fam["id"],)):
        print(f"   • {t['title']} | assignee={t['assignee']} | status={t['status']}")

    reset(fam)
    print("\n(demo data cleared)")


if __name__ == "__main__":
    main()
