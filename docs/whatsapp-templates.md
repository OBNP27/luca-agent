# WhatsApp message templates (for 360dialog / Meta approval)

Any message Mara sends **proactively** (outside the 24-hour reply window) must use a
**pre-approved template**. Submit these in 360dialog → Meta reviews (usually ~a day).

**How they work:** a template is a short "door opener." Once it's delivered and the
user replies, a 24h window opens and Mara can continue **free-form** (the rich brief,
the back-and-forth, etc.). So templates stay short; the substance flows after.

**Category:** all UTILITY (transactional / account-related — cheaper + easier to
approve than MARKETING). **Language:** `de`. Variables are `{{1}}`, `{{2}}`, …

---

### 1. `reminder_manager` — UTILITY · de
Remind the manager about something she asked to be reminded of.
> Hey {{1}}, kleine Erinnerung: {{2}}.

Sample: `{{1}}=Anna` · `{{2}}=Tom braucht morgen sein Sportzeug`

---

### 2. `partner_handoff` — UTILITY · de
**First** message to a partner (self-identifies as automated + STOP, as required).
Single-variable: `{{1}}` = the task (no names in the template — keeps personal detail
out of Meta's store; code passes `[args["title"]]`).
> Hey! Hier ist Mara — eine automatische Orga-Hilfe für Familien. Jemand, dem du wichtig bist, möchte dich an etwas erinnern: {{1}}. Sag mir einfach kurz Bescheid, wenn's erledigt ist. (Keine Nachrichten von mir? Schreib STOP.)

Sample: `{{1}}=die Winterreifen wechseln bis Freitag`

---

### 3. `chase_partner` — UTILITY · de
Follow-up nudge to the partner about an open delegated task. Single-variable: `{{1}}` =
the task (code passes `[task["title"]]`).
> Hey, kurze Frage von Mara: {{1}} — schon erledigt? Sag einfach kurz Bescheid.

Sample: `{{1}}=die Winterreifen wechseln`

> **Chase steps need only this ONE template.** Only the first nudge *after the 24h
> window has closed* uses it. Once the partner replies, a fresh 24h window opens and
> the escalating chase (day 3 firmer → day 5 reschedule offer → steady check-in) flows
> **free-form** — no separate template per step. So we don't over-build approvals.

---

### 4. `deadline_alert_manager` — UTILITY · de
Tell the creator a delegated task's deadline is at risk.
> Hey {{1}}, kurze Info: die Frist für „{{2}}" ist bald, und es ist noch offen. Magst du, dass ich dranbleibe, es selbst organisiere, oder machst du's?

Sample: `{{1}}=Anna` · `{{2}}=Winterreifen wechseln`

---

### 5. `brief_ready` — UTILITY · de
Door-opener for the weekly brief. After she replies, send the full brief free-form.
> Guten Morgen {{1}}, dein Wochenüberblick ist fertig. Soll ich ihn dir schicken?

Sample: `{{1}}=Anna`

> **Note:** the brief can also go by **email** (sidesteps WhatsApp entirely — the
> original plan). Decide per channel: WhatsApp door-opener template here, or email.

---

### 6. `task_done_manager` — UTILITY · de
Close the loop: tell the manager a delegated task is done (when she's outside the window).
> Erledigt ✓ — {{1}} hat „{{2}}" erledigt. Eine Sache weniger im Kopf.

Sample: `{{1}}=Markus` · `{{2}}=Winterreifen wechseln`

---

### 7. `daily_update` — UTILITY · de
Card for the daily 17:00 Tagesabschluss routine when the manager is outside her 24h
window. Same shape as `weekly_update` (teaser + magic-link button into the web app),
but day-worded. `{{1}}`=name · `{{2}}`=teaser · button URL param = login token.
> Hey {{1}}, dein Tagesüberblick ist fertig: {{2}} Tipp unten auf „Öffnen“ für alle Details.
> [Button: „Öffnen" → https://app.tellmara.com/u/{{1}}]

Sample: `{{1}}=Anna` · `{{2}}=Bei Markus liegt noch eine Aufgabe, Mittwoch wird voll.`

> Until this is approved, the code automatically falls back to the `weekly_update` card.

---

## Notes for approval
- Keep them transactional and specific (UTILITY); no promotional fluff or Meta may
  reclassify as MARKETING (pricier, stricter).
- A variable can't be the *entire* body — always include fixed surrounding text (done above).
- Once we wire 360dialog, the code picks the template by name and fills the variables;
  free-form replies (within 24h) need no template. See `whatsapp.py` swap (to come).
- **Emoji:** kept minimal (matches Mara's voice). Dropped the leaf 🌿 from #1 and #5;
  only a functional ✓ remains. Easy to add back if you prefer a touch of warmth.
- **Optional tap-to-confirm buttons:** on the Cloud API you can add quick-reply buttons
  (e.g. „Erledigt ✓" / „Später") to `partner_handoff` + `chase_partner` so the partner
  closes the loop in one tap. Default stays a typed reply ("erledigt"), matching current
  code; add buttons later as an enhancement (each adds a little approval overhead).
- **Summary of templates to submit:** `reminder_manager`, `partner_handoff`,
  `chase_partner`, `deadline_alert_manager`, `brief_ready` (only if delivering the brief
  on WhatsApp vs email), `task_done_manager`. Submit right after verification clears.
