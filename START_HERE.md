# START HERE — paste this into Claude Code

Open this folder in Claude Code (run `claude` in this directory, or open in VS
Code with the Claude Code extension). Then paste the message below as your first
prompt.

---

PASTE THIS:

> Read CLAUDE.md, README.md, and the files in docs/ — that's the full context for
> this project (Mara, a WhatsApp family-logistics assistant). The repo already
> contains a working weekend-1 scaffold: a FastAPI backend that receives a
> WhatsApp message (Twilio), identifies the family by phone, calls Claude with the
> family's context + recent messages + tools, runs the create_task / create_kid /
> create_friend / set_preference tools, and replies.
>
> I have (or will create now): a Supabase project in the Frankfurt region, and a
> Twilio WhatsApp sandbox. Help me get weekend 1 running, in this order:
>
> 1. Walk me through creating the Supabase project (Frankfurt) and running
>    db/schema.sql.
> 2. Help me fill .env from .env.example with my real keys.
> 3. Get the server running locally and exposed to Twilio via ngrok, with the
>    webhook pointed at /webhook/whatsapp.
> 4. First milestone: a message to the sandbox number gets a hardcoded "Got it"
>    reply — prove the pipe works before wiring Claude or the DB.
> 5. Then connect the real flow (family lookup -> Claude + tools -> reply) and
>    test that Mara replies knowing my test family.
>
> Build the pipe first, water second. Explain each step simply — I'm a product
> manager, not a developer. When something breaks, I'll paste the error.

---

After weekend 1 works, ask Claude Code for weekend 2 (reminders + scheduler),
weekend 3 (delegation chase to the partner), weekend 4 (overview + Sunday brief).
The build order and every decision are in CLAUDE.md.
