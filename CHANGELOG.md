# Changelog

Built from the project's commit history (259 commits, June to October 2026).
Names in examples are fake.

## October 2026
- Lists rendered by code, not by the model: shopping list, own list and delegated list as fixed blocks.
- Emoji reactions (✅ / 🗑️) on a list act deterministically on exactly the items shown.
- Reminders due at the same time are bundled into one message.
- Partner-to-manager hand-off tool; each parent's list holds only their own items.
- Guard that stops the agent claiming it forwarded a photo (it can only relay text).

## September 2026
- Google Calendar write: appointments mirror into the user's calendar (create, move, delete).
- Voice-note replies via Google Text-to-Speech (EU endpoint), offered per update.
- Opt-in chase cadence ("remind him Mondays and Thursdays").
- Code-level honesty guard: a "done ✓" reply without a successful write triggers a retry.
- All times rendered in Europe/Berlin in code; date-only dues phrased as a day.
- Self-service account deletion in WhatsApp; security audit fixes.
- Partner-side personal reminders, shared notes and info-only messages.

## August 2026
- Delivery-status webhook so failed sends are detected (after a provider outage went unnoticed).

## July 2026
- Gmail reading: invitations and school letters become suggested tasks.
- Magic-link web app login from WhatsApp; overview web app.
- Daily 17:00 update as the default rhythm; first-day engagement message.
- Web search via Anthropic server-side tool.
- Webhook idempotency: instant ack plus dedupe by provider message ID.
- PDF capture: letters and invitations sent as PDF are read like photos.

## June 2026
- Spine: WhatsApp webhook, family lookup, Claude with tools, Postgres memory.
- Delegation loop: partner hand-off, timed chase (day 1, 3, 5), close on "erledigt" or 👍.
- Photo capture with Claude vision; voice notes via Google Speech-to-Text (EU endpoint).
- Scheduler (`/cron/tick`) for reminders and chases; 360dialog provider next to Twilio.
