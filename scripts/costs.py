"""
costs.py — unit-economics report from real usage.

Reads model_usage (one row per API call, numbers only) and prints cost per family,
per day, and per kind — the ground truth for "is €14.99/family profitable?".

Usage:  python -m scripts.costs           # last 30 days
        python -m scripts.costs 7         # last N days
"""

import sys
from collections import defaultdict

from dotenv import load_dotenv

load_dotenv(".env")

from src.db import fetch_all  # noqa: E402

# $ per 1M tokens: (input, output). Cache read ≈ 0.1x input; cache write ≈ 1.25x input.
PRICES = {
    "claude-opus-4-8": (5.00, 25.00),
    "claude-opus-4-7": (5.00, 25.00),
    "claude-sonnet-4-6": (3.00, 15.00),
    "claude-haiku-4-5": (1.00, 5.00),
}
DEFAULT_PRICE = (3.00, 15.00)  # unknown model → assume Sonnet-tier, flag it

# WhatsApp (Meta) fees, Germany, EUR per delivered TEMPLATE message (utility tier).
# Only out-of-window template sends cost money; free-form replies inside the 24h
# window are free. We count the event types whose senders use templates when the
# window is closed — worst case, since in-window versions of the same events are
# free. Marketing tier (~€0.11) not used by Luca.
WA_UTILITY_EUR = 0.055
WA_PAID_EVENTS = ("routine_sent", "reminder_sent", "brief_sent",
                  "task_delegated", "task_closed_loop")


def cost_usd(row) -> float:
    p_in, p_out = PRICES.get(row["model"], DEFAULT_PRICE)
    return (
        row["input_tokens"] * p_in
        + row["cache_read_tokens"] * p_in * 0.1
        + row["cache_write_tokens"] * p_in * 1.25
        + row["output_tokens"] * p_out
    ) / 1_000_000


def main():
    days = int(sys.argv[1]) if len(sys.argv) > 1 else 30
    rows = fetch_all(
        "select u.*, coalesce(f.manager_name,'(unbekannt)') as fam, u.created_at::date as day "
        "from model_usage u left join families f on f.id = u.family_id "
        f"where u.created_at > now() - interval '{days} days' order by u.created_at",
    )
    if not rows:
        print(f"Keine Nutzung in den letzten {days} Tagen.")
        return

    by_family, by_day, by_kind, by_model = (defaultdict(float) for _ in range(4))
    tok = defaultdict(int)
    for r in rows:
        c = cost_usd(r)
        by_family[r["fam"]] += c
        by_day[str(r["day"])] += c
        by_kind[r["kind"]] += c
        by_model[r["model"]] += c
        tok["in"] += r["input_tokens"]; tok["out"] += r["output_tokens"]
        tok["cache_read"] += r["cache_read_tokens"]; tok["cache_write"] += r["cache_write_tokens"]

    total = sum(by_family.values())
    calls = len(rows)
    cached_share = tok["cache_read"] / max(1, tok["in"] + tok["cache_read"] + tok["cache_write"])

    print(f"=== Mara Modellkosten, letzte {days} Tage ===")
    print(f"Gesamt: ${total:.2f}  ({calls} API-Calls, ${total/max(1,calls)*1000:.1f} pro 1000 Calls)")
    print(f"Tokens: {tok['in']:,} uncached in · {tok['cache_read']:,} cache-read · "
          f"{tok['cache_write']:,} cache-write · {tok['out']:,} out")
    print(f"Cache-Hit-Quote (Input): {cached_share:.0%}")

    print("\n-- pro Familie (Monat hochgerechnet) --")
    for fam, c in sorted(by_family.items(), key=lambda x: -x[1]):
        monthly = c / days * 30
        print(f"  {fam:<14} ${c:.2f} in {days}d  →  ~${monthly:.2f}/Monat")

    print("\n-- pro Tag --")
    for day in sorted(by_day):
        print(f"  {day}  ${by_day[day]:.3f}")

    print("\n-- pro Art --")
    for kind, c in sorted(by_kind.items(), key=lambda x: -x[1]):
        print(f"  {kind:<12} ${c:.3f}")

    print("\n-- pro Modell --")
    for model, c in sorted(by_model.items(), key=lambda x: -x[1]):
        flag = "" if model in PRICES else "  (Preis unbekannt — als Sonnet gerechnet)"
        print(f"  {model:<22} ${c:.3f}{flag}")

    # ---- WhatsApp fees (Meta utility templates) -------------------------------
    ph = ",".join(["%s"] * len(WA_PAID_EVENTS))
    wa_rows = fetch_all(
        "select coalesce(f.manager_name,'(unbekannt)') as fam, e.type, count(*) as n "
        "from events e left join families f on f.id = e.family_id "
        f"where e.type in ({ph}) and e.created_at > now() - interval '{days} days' "
        "group by 1, 2", tuple(WA_PAID_EVENTS),
    )
    print(f"\n=== WhatsApp-Gebühren (Utility-Template, €{WA_UTILITY_EUR:.3f}/Nachricht, worst case) ===")
    if not wa_rows:
        print("  Keine Template-relevanten Events im Zeitraum.")
        return
    wa_by_family, wa_by_type = defaultdict(int), defaultdict(int)
    for r in wa_rows:
        wa_by_family[r["fam"]] += r["n"]
        wa_by_type[r["type"]] += r["n"]
    wa_total = sum(wa_by_family.values()) * WA_UTILITY_EUR
    print(f"Gesamt: €{wa_total:.2f} ({sum(wa_by_family.values())} Nachrichten)")
    for typ, n in sorted(wa_by_type.items(), key=lambda x: -x[1]):
        print(f"  {typ:<18} {n:>4} × →  €{n * WA_UTILITY_EUR:.2f}")
    print("\n-- Gesamtkosten pro Familie (Claude + WhatsApp, Monat hochgerechnet) --")
    eur_per_usd = 0.93
    for fam in sorted(set(by_family) | set(wa_by_family)):
        claude_eur = by_family.get(fam, 0.0) * eur_per_usd
        wa_eur = wa_by_family.get(fam, 0) * WA_UTILITY_EUR
        monthly = (claude_eur + wa_eur) / days * 30
        margin = 14.99 - monthly
        print(f"  {fam:<14} ~€{monthly:.2f}/Monat  →  Marge bei €14,99: €{margin:.2f}")


if __name__ == "__main__":
    main()
