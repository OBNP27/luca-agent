"""
devchat.py — a local WhatsApp-style chat window for testing Luca in the browser.

DEV ONLY. This is a throwaway preview so we can feel the voice, the four-bubble
first message, and the formatting before the real WhatsApp (Twilio) is wired up.
It talks to the SAME Luca brain as the webhook, using a dedicated demo family
("Anna" in Essen, kid "Lina") so real data is untouched. It shares that demo
conversation with scripts/talk.py.

Mounted in main.py only when DEV_CHAT_ENABLED is set. Open http://localhost:8000/dev?token=<CRON_SECRET>
once; the page then runs on an opaque httpOnly cookie. Never enable it in production.
"""

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from .db import fetch_one, execute
from .agent import handle_message
from .whatsapp import split_bubbles

router = APIRouter()

DEMO_PHONE = "+490000000001"  # same sentinel as scripts/talk.py — shared demo family


DEV_COOKIE = "mara_dev"
_DEV_SESSIONS: dict = {}   # opaque cookie value → expiry (single instance, in-process)
_DEV_TTL_S = 3600


def _ct(a: str, b: str) -> bool:
    import hmac
    return hmac.compare_digest(a.encode("utf-8", "surrogateescape"), b.encode("utf-8", "surrogateescape"))


def _require_token(token: str, request: Request | None = None):
    """The backend URL is public (it's in the landing page JS), so an open /dev would
    hand anyone a free Claude chat on our API key. Gate = CRON_SECRET, supplied ONCE
    as ?token= on the page GET; the page then carries an OPAQUE random cookie (the
    secret itself is never reflected into HTML, fetch URLs or the cookie jar — audit
    F4). Fails CLOSED when no secret is set."""
    import time
    from .config import CRON_SECRET
    if not CRON_SECRET:
        raise HTTPException(status_code=403, detail="forbidden")
    if token and _ct(token, CRON_SECRET):
        return
    cookie = request.cookies.get(DEV_COOKIE, "") if request is not None else ""
    exp = _DEV_SESSIONS.get(cookie)
    if cookie and exp and exp > time.time():
        _DEV_SESSIONS[cookie] = time.time() + _DEV_TTL_S   # sliding — active use keeps it alive
        return
    raise HTTPException(status_code=403, detail="forbidden")


def _ensure_demo_family() -> dict:
    fam = fetch_one("select * from families where manager_phone=%s", (DEMO_PHONE,))
    if fam:
        return fam
    fam = execute(
        """insert into families (manager_name, manager_phone, partner_name, partner_phone, city, bundesland)
           values (%s, %s, %s, %s, %s, %s) returning *""",
        ("Anna", DEMO_PHONE, "Markus", "+490000000002", "Essen", "Nordrhein-Westfalen"),
    )
    execute(
        "insert into kids (family_id, name, birthdate, context_freetext) values (%s, %s, %s, %s)",
        (fam["id"], "Lina", "2020-05-01", "Mag Fußball und Malen"),
    )
    return fetch_one("select * from families where id=%s", (fam["id"],))


class Msg(BaseModel):
    message: str


@router.post("/dev/send")
def dev_send(payload: Msg, request: Request, token: str = ""):
    """One turn → Luca's reply, split into bubbles for the chat UI.
    Interim 'on it' acknowledgements are collected and shown as earlier bubbles, so
    the UI plays them out (with the typing pause) just like the live channel would."""
    _require_token(token, request)
    fam = _ensure_demo_family()
    interims = []
    # In this single-person preview we can't show the partner's chat, but we can at
    # least surface the message Luca sends to them (e.g. when delegating).
    def send_to(_phone, text):
        interims.append(f"📤 (an {fam.get('partner_name') or 'Partner'}) {text}")
        return True   # preview "delivery" always succeeds — keeps the honesty check quiet here
    reply = handle_message(fam, payload.message, notify=interims.append, send_to=send_to)
    return {"bubbles": interims + split_bubbles(reply)}


@router.post("/dev/brief")
def dev_brief(request: Request, token: str = ""):
    """Preview the weekly brief for the demo family's current state (no send/schedule)."""
    _require_token(token, request)
    from .proactive import compose_brief
    fam = _ensure_demo_family()
    return {"bubbles": split_bubbles(compose_brief(fam))}


@router.post("/dev/reset")
def dev_reset(request: Request, token: str = ""):
    """Clear the demo conversation so the next message is a fresh first contact."""
    _require_token(token, request)
    fam = _ensure_demo_family()
    execute("delete from messages where family_id=%s", (fam["id"],))
    execute("delete from tasks where family_id=%s", (fam["id"],))
    execute("delete from kids where family_id=%s and name <> 'Lina'", (fam["id"],))
    execute("update families set tone_preference=null where id=%s", (fam["id"],))
    return {"ok": True}


@router.get("/dev", response_class=HTMLResponse)
def dev_page(request: Request, token: str = ""):
    _require_token(token, request)
    import secrets, time
    resp = HTMLResponse(_HTML.replace("__TOKEN__", ""))
    if token:   # first visit with ?token= → issue an opaque httpOnly session cookie
        value = secrets.token_urlsafe(32)
        _DEV_SESSIONS[value] = time.time() + _DEV_TTL_S
        for k in [k for k, e in _DEV_SESSIONS.items() if e < time.time()]:
            _DEV_SESSIONS.pop(k, None)
        # secure=True like every other cookie here (behind Railway's proxy the request
        # scheme reads as http, so it can't be derived); Chrome/Firefox still accept
        # Secure cookies on http://localhost.
        resp.set_cookie(DEV_COOKIE, value, max_age=_DEV_TTL_S, httponly=True,
                        secure=True, samesite="strict", path="/dev")
    return resp


_HTML = """<!doctype html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Luca — Test</title>
<style>
  * { box-sizing: border-box; }
  body { margin: 0; font-family: -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
         background: #d1d7db; height: 100vh; display: flex; align-items: center; justify-content: center; }
  .phone { width: 420px; max-width: 100vw; height: 100vh; max-height: 860px; display: flex; flex-direction: column;
           background: #efeae2; box-shadow: 0 10px 40px rgba(0,0,0,.25); overflow: hidden; }
  .topbar { background: #075e54; color: #fff; padding: 12px 16px; display: flex; align-items: center; gap: 12px; }
  .avatar { width: 38px; height: 38px; border-radius: 50%; background: #25d366; display: flex;
            align-items: center; justify-content: center; font-size: 20px; }
  .who { line-height: 1.2; }
  .who b { font-size: 15px; }
  .who span { font-size: 12px; opacity: .85; }
  .reset { margin-left: auto; background: rgba(255,255,255,.15); color: #fff; border: 0; border-radius: 14px;
           padding: 6px 12px; font-size: 12px; cursor: pointer; }
  .chat { flex: 1; overflow-y: auto; padding: 16px; display: flex; flex-direction: column; gap: 4px;
          background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='40' height='40'%3E%3Crect width='40' height='40' fill='%23efeae2'/%3E%3Ccircle cx='8' cy='8' r='1' fill='%23e2dccf'/%3E%3C/svg%3E"); }
  .row { display: flex; }
  .row.me { justify-content: flex-end; }
  .bubble { max-width: 78%; padding: 7px 10px 8px; border-radius: 9px; font-size: 14.5px; line-height: 1.4;
            box-shadow: 0 1px 1px rgba(0,0,0,.08); white-space: pre-wrap; word-wrap: break-word; margin-top: 4px; }
  .bubble.mara { background: #fff; border-top-left-radius: 2px; }
  .bubble.me { background: #d9fdd3; border-top-right-radius: 2px; }
  .bubble .t { font-size: 10px; color: #667781; float: right; margin: 6px -2px -4px 8px; }
  .typing { font-size: 13px; color: #667781; font-style: italic; padding: 2px 6px; }
  .inputbar { display: flex; gap: 8px; padding: 10px; background: #f0f2f5; }
  .inputbar input { flex: 1; border: 0; border-radius: 20px; padding: 11px 14px; font-size: 14.5px; outline: none; }
  .inputbar button { border: 0; background: #00a884; color: #fff; width: 44px; height: 44px; border-radius: 50%;
                     font-size: 18px; cursor: pointer; }
  .hint { text-align: center; font-size: 11px; color: #8696a0; margin: 8px; }
</style>
</head>
<body>
<div class="phone">
  <div class="topbar">
    <div class="avatar">🌿</div>
    <div class="who"><b>Luca</b><br><span id="status">automatisierte Assistenz</span></div>
    <button class="reset" onclick="brief()">Wochenbrief</button>
    <button class="reset" onclick="resetChat()">Neu starten</button>
  </div>
  <div class="chat" id="chat">
    <div class="hint">Test-Vorschau · tippe etwas, oder „Neu starten" für die erste Nachricht.</div>
  </div>
  <div class="inputbar">
    <input id="msg" placeholder="Nachricht" autocomplete="off"
           value="Hey Luca, wer bist du?"
           onkeydown="if(event.key==='Enter'){send();}">
    <button onclick="send()">➤</button>
  </div>
</div>
<script>
  const TOKEN = "__TOKEN__";  // threaded from ?token= so the POSTs pass the gate
  const chat = document.getElementById('chat');
  function esc(s){ return s.replace(/[&<>]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;'}[c])); }
  function fmt(s){ return esc(s).replace(/\\*\\*(.+?)\\*\\*/g,'<b>$1</b>').replace(/\\n/g,'<br>'); }
  function now(){ const d=new Date(); return ('0'+d.getHours()).slice(-2)+':'+('0'+d.getMinutes()).slice(-2); }
  function add(text, who){
    const row=document.createElement('div'); row.className='row '+(who==='me'?'me':'');
    row.innerHTML='<div class="bubble '+(who==='me'?'me':'mara')+'">'+fmt(text)+'<span class="t">'+now()+'</span></div>';
    chat.appendChild(row); chat.scrollTop=chat.scrollHeight;
  }
  function typing(on){
    let t=document.getElementById('typing');
    if(on){ if(!t){ t=document.createElement('div'); t.id='typing'; t.className='typing'; t.textContent='Luca tippt …'; chat.appendChild(t);} }
    else if(t){ t.remove(); }
    chat.scrollTop=chat.scrollHeight;
  }
  const sleep=ms=>new Promise(r=>setTimeout(r,ms));
  async function send(){
    const inp=document.getElementById('msg'); const text=inp.value.trim(); if(!text) return;
    inp.value=''; add(text,'me'); typing(true);
    try{
      const res=await fetch('/dev/send?token='+TOKEN,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({message:text})});
      if(!res.ok){ typing(false); add('⚠️ Sitzung abgelaufen — /dev?token=… im Browser neu öffnen.','mara'); return; }
      const data=await res.json();
      for(const b of (data.bubbles||[])){   // 1s of "typing" before each bubble
        typing(true); await sleep(1000); typing(false); add(b,'mara');
      }
    }catch(e){ typing(false); add('⚠️ Fehler: '+e,'mara'); }
  }
  async function resetChat(){
    await fetch('/dev/reset?token='+TOKEN,{method:'POST'});
    chat.innerHTML='<div class="hint">Neu gestartet — tippe auf ➤, um zu starten.</div>';
    prefill();
  }
  async function brief(){
    typing(true);
    try{ const res=await fetch('/dev/brief?token='+TOKEN,{method:'POST'}); const data=await res.json();
      for(const b of (data.bubbles||[])){ typing(true); await sleep(1000); typing(false); add(b,'mara'); } }
    catch(e){ typing(false); add('⚠️ Fehler: '+e,'mara'); }
  }
  function prefill(){ const i=document.getElementById('msg'); i.value='Hey Luca, wer bist du?'; i.focus(); }
  prefill();  // pre-type the deep-link greeting on load, like the WhatsApp handoff
</script>
</body>
</html>"""
