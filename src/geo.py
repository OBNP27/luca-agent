"""
geo.py — tiny German geo helpers (no external service, GDPR-clean).

PLZ → Bundesland via the two-digit Leitregion. A handful of border regions are
split between states; the table carries the dominant state, which is right for
what we use it for (Schulferien, local flavour) in the overwhelming majority of
cases — and always better than an empty field.
"""

from __future__ import annotations

_PLZ2_BUNDESLAND = {
    "01": "Sachsen", "02": "Sachsen", "03": "Brandenburg", "04": "Sachsen",
    "06": "Sachsen-Anhalt", "07": "Thüringen", "08": "Sachsen", "09": "Sachsen",
    "10": "Berlin", "11": "Berlin", "12": "Berlin", "13": "Berlin",
    "14": "Brandenburg", "15": "Brandenburg", "16": "Brandenburg",
    "17": "Mecklenburg-Vorpommern", "18": "Mecklenburg-Vorpommern",
    "19": "Mecklenburg-Vorpommern",
    "20": "Hamburg", "21": "Hamburg", "22": "Hamburg",
    "23": "Schleswig-Holstein", "24": "Schleswig-Holstein", "25": "Schleswig-Holstein",
    "26": "Niedersachsen", "27": "Niedersachsen", "28": "Bremen", "29": "Niedersachsen",
    "30": "Niedersachsen", "31": "Niedersachsen", "32": "Nordrhein-Westfalen",
    "33": "Nordrhein-Westfalen", "34": "Hessen", "35": "Hessen", "36": "Hessen",
    "37": "Niedersachsen", "38": "Niedersachsen", "39": "Sachsen-Anhalt",
    "40": "Nordrhein-Westfalen", "41": "Nordrhein-Westfalen", "42": "Nordrhein-Westfalen",
    "44": "Nordrhein-Westfalen", "45": "Nordrhein-Westfalen", "46": "Nordrhein-Westfalen",
    "47": "Nordrhein-Westfalen", "48": "Nordrhein-Westfalen", "49": "Niedersachsen",
    "50": "Nordrhein-Westfalen", "51": "Nordrhein-Westfalen", "52": "Nordrhein-Westfalen",
    "53": "Nordrhein-Westfalen", "54": "Rheinland-Pfalz", "55": "Rheinland-Pfalz",
    "56": "Rheinland-Pfalz", "57": "Nordrhein-Westfalen", "58": "Nordrhein-Westfalen",
    "59": "Nordrhein-Westfalen",
    "60": "Hessen", "61": "Hessen", "63": "Hessen", "64": "Hessen", "65": "Hessen",
    "66": "Saarland", "67": "Rheinland-Pfalz", "68": "Baden-Württemberg",
    "69": "Baden-Württemberg",
    "70": "Baden-Württemberg", "71": "Baden-Württemberg", "72": "Baden-Württemberg",
    "73": "Baden-Württemberg", "74": "Baden-Württemberg", "75": "Baden-Württemberg",
    "76": "Baden-Württemberg", "77": "Baden-Württemberg", "78": "Baden-Württemberg",
    "79": "Baden-Württemberg",
    "80": "Bayern", "81": "Bayern", "82": "Bayern", "83": "Bayern", "84": "Bayern",
    "85": "Bayern", "86": "Bayern", "87": "Bayern", "88": "Baden-Württemberg",
    "89": "Baden-Württemberg",
    "90": "Bayern", "91": "Bayern", "92": "Bayern", "93": "Bayern", "94": "Bayern",
    "95": "Bayern", "96": "Bayern", "97": "Bayern", "98": "Thüringen", "99": "Thüringen",
}


def bundesland_from_plz(plz: str | None) -> str | None:
    if not plz:
        return None
    digits = "".join(c for c in str(plz) if c.isdigit())
    if len(digits) != 5:
        return None
    return _PLZ2_BUNDESLAND.get(digits[:2])


# ---- U-Untersuchungen (Kinder-Früherkennung) ----------------------------------
# Age windows in MONTHS (start, end) per the G-BA Kinder-Richtlinie. J1 in years.
# This is the pre-loaded German-family knowledge from the brief — derived from the
# birthdate we already store, so Luca knows what's coming without being told.
_U_SCHEDULE = [
    ("U3", 1, 2), ("U4", 3, 4), ("U5", 6, 7), ("U6", 10, 12),
    ("U7", 21, 24), ("U7a", 34, 36), ("U8", 46, 48), ("U9", 60, 64),
    ("J1", 12 * 12, 14 * 12 + 11),
]


def next_u_exam(birthdate) -> str | None:
    """The current-or-next U/J exam for a birthdate: 'U9 (60–64 Mon.) — jetzt fällig'
    or 'U8 (46–48 Mon.) — ab ca. 03/2027'. None if none upcoming or no birthdate."""
    if not birthdate:
        return None
    from datetime import date, datetime
    if isinstance(birthdate, datetime):
        birthdate = birthdate.date()
    if isinstance(birthdate, str):
        try:
            birthdate = date.fromisoformat(birthdate[:10])
        except ValueError:
            return None
    today = date.today()
    age_months = (today.year - birthdate.year) * 12 + (today.month - birthdate.month)
    for name, lo, hi in _U_SCHEDULE:
        if age_months > hi:
            continue
        window = f"{name} ({lo}–{hi} Mon.)" if name != "J1" else "J1 (12–14 J.)"
        if age_months >= lo:
            return f"{window} — jetzt fällig"
        due_y, due_m = birthdate.year + (birthdate.month - 1 + lo) // 12, (birthdate.month - 1 + lo) % 12 + 1
        return f"{window} — ab ca. {due_m:02d}/{due_y}"
    return None
