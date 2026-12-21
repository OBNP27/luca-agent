# Mara web app (the "full update on the EU surface")

The screen behind the thin WhatsApp notification. Per the GDPR data-minimisation
principle in CLAUDE.md ("thin references in WhatsApp, detail in the EU database"),
kids' names / appointments / status render HERE — served from this EU backend — never
through Meta's template system.

- `index.html` — self-contained front-end (design-token CSS classes + vanilla JS),
  recreated from the design handoff `Mara App.dc.html`. No build step, no dependencies.
  Nine screens: Dein Update, Kind-Detail, Offene Aufgaben, Einstellungen, Kinder,
  Partner & Vertretung, Verbindungen, Abo, Profil.

## Status: front-end prototype, NOT wired to real data
The `DATA` object in index.html is MOCK data, shaped like the per-family JSON the
backend will send. Parked next steps (see the "why web app" rationale):

1. **Token-authenticated route** `GET /u/<token>` served from this FastAPI backend
   (opaque, single-purpose, ~48h expiry, re-mintable by texting Mara "Update").
   No login — the signed link IS the auth.
2. **Real data**: replace `DATA` with `fetch('/u/<token>')`. Screen 1 (Dein Update)
   is the one to wire first — it is the weekly-brief fallback.
3. **Actions post back** ("Erinner mich" / "An Mara/Partner abgeben", complete/cancel,
   partner add/remove) → backend tools → Mara confirms in WhatsApp.
4. Serve from an **EU region** (kids' Article-9 data must not leave the EU surface).

Scope discipline: screen 1 is the MVP + fallback; kid-detail / tasks / privacy are
near-term; settings / abo / profile are later. No chat here (that stays in WhatsApp).
