"""Print Butler - phone side. Runs in Termux on the old Samsung.

Start:       python phone_server.py
Needs:       Python only, no extra packages.
Who can use: Owner code (Tailscale only) - full control of every job.
             Family PIN (home Wi-Fi or Tailscale) - see and control only your own jobs.
             Public links such as ngrok are refused.
New PIN:     python phone_server.py --new-pin   (then restart; everyone enters it again)
New owner code: python phone_server.py --new-owner-code   (then restart)
"""
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

PORT = int(os.environ.get("PRINT_PORT", "8631"))
DATA = Path(os.environ.get("PRINT_DATA", str(Path.home() / ".print-butler")))
FILES = DATA / "files"
MAX_BYTES = 50 * 1024 * 1024      # biggest file accepted
MAX_ACTIVE = 30                   # most jobs in the queue at once
KEEP_FILES = 24 * 3600            # files that never printed are deleted after this
STUCK_AFTER = 10 * 60             # give up on a print with no answer after this
HISTORY = 50
FAMILY_ACTIVE, FAMILY_HOURLY = 5, 20   # queue and hourly limits for each family device
TAILNET = ipaddress.ip_network("100.64.0.0/10")
HOME_WIFI = [ipaddress.ip_network(n) for n in ("192.168.0.0/16", "10.0.0.0/8", "172.16.0.0/12")]
LOCK_TIME = 10 * 60               # how long wrong PINs count against a device
MAX_WRONG, MAX_WRONG_ALL = 5, 20  # per device, and from everyone together
ACTIVE = ("waiting", "paused", "printing", "failed")

lock = threading.RLock()
state = {"paused": False, "jobs": []}
desktop_seen = 0.0
token = ""
pin = ""
owner_code = ""
wrong_pins = []                   # (time, ip)


# ---------- storage ----------
def save():
    tmp = DATA / "state.tmp"
    tmp.write_text(json.dumps(state), encoding="utf-8")
    os.replace(tmp, DATA / "state.json")


def new_pin():
    DATA.mkdir(parents=True, exist_ok=True)
    pf = DATA / "pin"
    pf.write_text(f"{secrets.randbelow(10**6):06d}", encoding="utf-8")
    os.chmod(pf, 0o600)


def new_owner_code():
    DATA.mkdir(parents=True, exist_ok=True)
    letters = "abcdefghjkmnpqrstuvwxyz23456789"
    of = DATA / "owner"
    of.write_text("-".join("".join(secrets.choice(letters) for _ in range(4)) for _ in range(3)),
                  encoding="utf-8")
    os.chmod(of, 0o600)


def load():
    global token, pin, owner_code
    FILES.mkdir(parents=True, exist_ok=True)
    os.chmod(DATA, 0o700)
    if (DATA / "state.json").exists():
        state.update(json.loads((DATA / "state.json").read_text(encoding="utf-8")))
    known = {j["id"] for j in state["jobs"] if j["status"] in ACTIVE}
    for f in FILES.iterdir():
        if f.name not in known:
            f.unlink()
    tf = DATA / "token"
    if not tf.exists():
        tf.write_text(secrets.token_urlsafe(24), encoding="utf-8")
        os.chmod(tf, 0o600)
    token = tf.read_text(encoding="utf-8").strip()
    if not (DATA / "pin").exists():
        new_pin()
    pin = (DATA / "pin").read_text(encoding="utf-8").strip()
    if not (DATA / "owner").exists():
        new_owner_code()
    owner_code = (DATA / "owner").read_text(encoding="utf-8").strip()


def find(job_id):
    return next((j for j in state["jobs"] if j["id"] == job_id), None)


def finish(job, status, note=""):
    """Final states always delete the file."""
    job.update(status=status, note=note, changed=time.time())
    (FILES / job["id"]).unlink(missing_ok=True)


def tidy():
    now, changed = time.time(), False
    for j in state["jobs"]:
        if j["status"] == "printing" and now - j["changed"] > STUCK_AFTER:
            j.update(status="failed", changed=now,
                     note="No answer from the desktop. Check the printer before retrying.")
            changed = True
        elif j["status"] in ("waiting", "paused", "failed") and now - j["created"] > KEEP_FILES:
            finish(j, "cancelled", "Expired after 24 hours")
            changed = True
    old = [j for j in state["jobs"] if j["status"] not in ACTIVE]
    if len(old) > HISTORY:
        drop = {j["id"] for j in old[:-HISTORY]}
        state["jobs"] = [j for j in state["jobs"] if j["id"] not in drop]
        changed = True
    if changed:
        save()


# ---------- checks ----------
def kind_of(head):
    if b"%PDF-" in head[:1024]:
        return "pdf"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    return None


def is_tailscale(text):
    """Tailscale, or the Samsung itself."""
    ip = ipaddress.ip_address(text)
    return ip.is_loopback or ip in TAILNET


def allowed_ip(text):
    ip = ipaddress.ip_address(text)
    return is_tailscale(text) or any(ip in n for n in HOME_WIFI)


def sign(sid, secret):
    """Signed with the PIN or owner code, so changing it signs those devices out."""
    return hmac.new((token + secret).encode(), sid.encode(), hashlib.sha256).hexdigest()


def allowed_host(header):
    """Stops a hostile website from reaching this page through your browser."""
    host = (header or "").rsplit(":", 1)[0].lower().rstrip(".")
    try:
        return allowed_ip(host)
    except ValueError:
        return bool(host) and ("." not in host or host.endswith(".ts.net"))


class Problem(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


# ---------- web ----------
class Handler(BaseHTTPRequestHandler):
    timeout = 60
    server_version = "PrintButler"
    sys_version = ""

    def log_message(self, *args):
        pass

    def reply(self, code, body=b"", ctype="application/json", cookie=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def guard(self):
        if not allowed_ip(self.client_address[0]) or not allowed_host(self.headers.get("Host")):
            raise Problem(403, "Use your home Wi-Fi or Tailscale to open this page.")
        # Tunnels such as ngrok arrive looking like the Samsung itself, but add these.
        if any(self.headers.get(h) for h in ("X-Forwarded-For", "X-Forwarded-Host", "Forwarded")):
            raise Problem(403, "Public links are not allowed.")
        self.tailscale = is_tailscale(self.client_address[0])
        self.admin = False

    def who(self):
        """Id for this visitor, who must have entered the family PIN or the owner code."""
        m = re.search(r"(?:^|;\s*)pb=([0-9a-f]{32})\.([0-9a-f]{64})(?:;|$)", self.headers.get("Cookie", ""))
        if m and self.tailscale and hmac.compare_digest(m[2], sign(m[1], owner_code)):
            self.admin = True
            return "admin"
        if not m or not hmac.compare_digest(m[2], sign(m[1], pin)):
            raise Problem(401, "Enter your PIN or owner code.")
        return m[1]

    def enter_pin(self):
        global wrong_pins
        given, ip, now = str(self.json_body().get("pin", "")).strip(), self.client_address[0], time.time()
        with lock:
            wrong_pins = [w for w in wrong_pins if now - w[0] < LOCK_TIME]
            if sum(w[1] == ip for w in wrong_pins) >= MAX_WRONG or len(wrong_pins) >= MAX_WRONG_ALL:
                raise Problem(429, "Too many wrong PINs. Try again in 10 minutes.")
            if self.tailscale and hmac.compare_digest(given.lower().encode(), owner_code.encode()):
                secret = owner_code
            elif hmac.compare_digest(given.encode(), pin.encode()):
                secret = pin
            else:
                wrong_pins.append((now, ip))
                raise Problem(403, "That is wrong. The owner code works only through Tailscale.")
        sid = secrets.token_hex(16)
        self.reply(200, {"ok": True},
                   cookie=f"pb={sid}.{sign(sid, secret)}; Path=/; Max-Age=31536000; HttpOnly; SameSite=Strict")

    def worker_only(self):
        global desktop_seen
        if not self.tailscale:
            raise Problem(403, "The desktop must connect through Tailscale.")
        given = self.headers.get("X-Worker-Token", "")
        if not hmac.compare_digest(given.encode(), token.encode()):
            raise Problem(401, "Wrong desktop code.")
        desktop_seen = time.time()

    def length(self, limit):
        try:
            n = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise Problem(411, "Missing file size.")
        if n < 0 or n > limit:
            raise Problem(413, f"Too big. The limit is {limit // (1024 * 1024)} MB.")
        return n

    def json_body(self):
        try:
            data = json.loads(self.rfile.read(self.length(1024 * 1024)) or b"{}")
        except ValueError:
            raise Problem(400, "Could not read that request.")
        if not isinstance(data, dict):
            raise Problem(400, "Could not read that request.")
        return data

    def run(self, fn):
        try:
            self.guard()
            fn()
        except Problem as p:
            self.close_connection = True
            self.reply(p.code, {"error": p.message})
        except (ConnectionError, TimeoutError):
            self.close_connection = True

    def do_GET(self):
        self.run(self.get)

    def do_POST(self):
        self.run(self.post)

    def get(self):
        if self.path == "/":
            return self.reply(200, PAGE.encode(), "text/html; charset=utf-8")
        if self.path == "/api/state":
            me = self.who()
            with lock:
                tidy()
                return self.reply(200, {
                    "admin": self.admin,
                    "paused": state["paused"],
                    "desktop": time.time() - desktop_seen < 20,
                    "jobs": [{k: v for k, v in j.items() if k != "owner"} for j in state["jobs"]
                             if self.admin or j.get("owner") == me],
                })
        m = re.fullmatch(r"/worker/file/([0-9a-f]{16})", self.path)
        if m:
            self.worker_only()
            with lock:
                job = find(m[1])
                if not job or job["status"] != "printing":
                    raise Problem(404, "No such job.")
                data = (FILES / job["id"]).read_bytes()
            return self.reply(200, data, "application/octet-stream")
        raise Problem(404, "Not found.")

    def post(self):
        if self.path.startswith("/worker/"):
            self.worker_only()
            return self.worker()
        if self.headers.get("X-Print-Butler") != "1":
            raise Problem(403, "Use the Print Butler page.")
        if self.path == "/api/pin":
            return self.enter_pin()
        me = self.who()
        if self.path == "/api/upload":
            return self.upload(me)
        if self.path == "/api/queue":
            if not self.admin:
                raise Problem(403, "Only the owner can control the whole queue.")
            return self.queue_action(self.json_body().get("action"))
        m = re.fullmatch(r"/api/job/([0-9a-f]{16})", self.path)
        if m:
            return self.job_action(m[1], self.json_body().get("action"), me)
        raise Problem(404, "Not found.")

    def check_room(self, me):
        """Stops one device from flooding the printer. Call with the lock held."""
        if sum(j["status"] in ACTIVE for j in state["jobs"]) >= MAX_ACTIVE:
            raise Problem(429, "The queue is full. Cancel something first.")
        if self.admin:
            return
        mine = [j for j in state["jobs"]
                if j.get("owner") != "admin" and (j.get("owner") == me or j["from"] == self.client_address[0])]
        if sum(j["status"] in ACTIVE for j in mine) >= FAMILY_ACTIVE:
            raise Problem(429, f"You already have {FAMILY_ACTIVE} files in the queue. Wait or cancel one.")
        if sum(time.time() - j["created"] < 3600 for j in mine) >= FAMILY_HOURLY:
            raise Problem(429, f"The limit is {FAMILY_HOURLY} files an hour. Try again later.")

    def upload(self, me):
        n = self.length(MAX_BYTES)
        try:
            opts = json.loads(self.headers.get("X-Options", "{}"))
            copies = int(opts.get("copies", 1))
        except (ValueError, TypeError, AttributeError):
            raise Problem(400, "Those print options are not valid.")
        if not 1 <= copies <= 20:
            raise Problem(400, "Copies must be between 1 and 20.")
        pages = str(opts.get("pages", "")).replace(" ", "")
        if not re.fullmatch(r"(\d{1,4}(-\d{1,4})?(,\d{1,4}(-\d{1,4})?)*)?", pages):
            raise Problem(400, "Write pages like 1-3,5.")
        name = unquote(self.headers.get("X-Filename", "")).replace("\\", "/").split("/")[-1]
        name = "".join(c for c in name if c.isprintable())[:120] or "Untitled"
        with lock:
            self.check_room(me)
        job_id = secrets.token_hex(8)
        path = FILES / job_id
        ok = False
        try:
            head, left = b"", n
            with open(path, "wb") as f:
                while left:
                    chunk = self.rfile.read(min(65536, left))
                    if not chunk:
                        raise Problem(400, "The upload was cut off. Try again.")
                    if len(head) < 1024:
                        head += chunk[:1024]
                    f.write(chunk)
                    left -= len(chunk)
            kind = kind_of(head)
            if not kind:
                raise Problem(415, "Only PDF, JPG and PNG files can be printed.")
            now = time.time()
            with lock:
                self.check_room(me)     # again, in case several arrived together
                state["jobs"].append({
                    "id": job_id, "name": name, "kind": kind, "size": n,
                    "from": self.client_address[0], "owner": me, "copies": copies, "pages": pages,
                    "bw": bool(opts.get("bw")), "duplex": bool(opts.get("duplex")),
                    "status": "waiting", "note": "", "attempt": 0,
                    "created": now, "changed": now,
                })
                save()
            ok = True
        finally:
            if not ok:
                path.unlink(missing_ok=True)
        self.reply(200, {"ok": True, "id": job_id})

    def queue_action(self, action):
        with lock:
            if action in ("pause", "resume"):
                state["paused"] = action == "pause"
            elif action == "cancel_all":
                for j in state["jobs"]:
                    if j["status"] in ("waiting", "paused", "failed"):
                        finish(j, "cancelled")
            elif action == "clear_history":
                state["jobs"] = [j for j in state["jobs"] if j["status"] in ACTIVE]
            else:
                raise Problem(400, "Unknown action.")
            save()
        self.reply(200, {"ok": True})

    def job_action(self, job_id, action, me):
        moves = {"pause": (("waiting",), "paused"), "resume": (("paused",), "waiting"),
                 "retry": (("failed",), "waiting"),
                 "cancel": (("waiting", "paused", "failed"), "cancelled")}
        if action not in moves:
            raise Problem(400, "Unknown action.")
        allowed, new = moves[action]
        with lock:
            job = find(job_id)
            if not job or not (self.admin or job.get("owner") == me):
                raise Problem(404, "That job is gone.")
            if job["status"] not in allowed:
                raise Problem(409, "Too late: that job has already moved on.")
            if new == "cancelled":
                finish(job, new)
            else:
                job.update(status=new, note="", changed=time.time())
            save()
        self.reply(200, {"ok": True})

    def worker(self):
        data = self.json_body()
        if self.path == "/worker/claim":
            with lock:
                tidy()
                if data.get("startup"):
                    for j in state["jobs"]:
                        if j["status"] == "printing":
                            j.update(status="failed", changed=time.time(),
                                     note="Desktop restarted mid-job. Check the printer before retrying.")
                    save()
                job = None
                if not state["paused"]:
                    job = next((j for j in state["jobs"] if j["status"] == "waiting"), None)
                if job:
                    job.update(status="printing", attempt=job["attempt"] + 1, changed=time.time())
                    save()
                return self.reply(200, {"job": job})
        m = re.fullmatch(r"/worker/result/([0-9a-f]{16})", self.path)
        if m:
            with lock:
                job = find(m[1])
                if (job and job["attempt"] == data.get("attempt")
                        and job["status"] in ("printing", "failed")):
                    if data.get("ok"):
                        finish(job, "done")
                    else:
                        job.update(status="failed", changed=time.time(),
                                   note=str(data.get("note", "Printing failed."))[:200])
                    save()
            return self.reply(200, {"ok": True})
        raise Problem(404, "Not found.")


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def verify_request(self, request, client_address):
        """Hang up on devices outside home Wi-Fi and Tailscale before reading anything they send."""
        return allowed_ip(client_address[0])


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Print Butler</title>
<style>
:root{--bg:#f3f5f4;--card:#fff;--ink:#17211d;--dim:#5c6963;--line:#d8dfdb;--go:#12684a;--goink:#fff;--bad:#a52a22}
@media(prefers-color-scheme:dark){:root{--bg:#101513;--card:#1a211e;--ink:#e8eeeb;--dim:#9aa8a1;--line:#303a35;--go:#6fd3aa;--goink:#08221a;--bad:#ff9c92}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.45 system-ui,sans-serif}
main{max-width:600px;margin:auto;padding:20px 16px 60px}
h1{font-size:24px;margin:0}h2{font-size:17px;margin:0}
.row{display:flex;gap:8px;align-items:center;justify-content:space-between;flex-wrap:wrap}
.dim{color:var(--dim);font-size:14px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px;margin-top:12px}
section{margin-top:28px}
button,input{font:inherit;color:inherit}
button{min-height:44px;padding:8px 14px;border:1px solid var(--line);border-radius:9px;background:var(--card);cursor:pointer}
button.main{background:var(--go);border-color:var(--go);color:var(--goink);font-weight:600;width:100%;margin-top:16px}
button.bad{color:var(--bad)}button:disabled{opacity:.5}
:focus-visible{outline:3px solid var(--go);outline-offset:2px}
input[type=file]{width:100%;padding:18px 12px;border:2px dashed var(--line);border-radius:9px}
input[type=number],input[type=text]{width:100%;min-height:44px;padding:8px 10px;border:1px solid var(--line);border-radius:9px;background:var(--bg)}
.opts{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:14px}
.check{display:flex;gap:8px;align-items:center;min-height:44px}
input[type=checkbox]{width:20px;height:20px;accent-color:var(--go)}
.name{font-weight:600;overflow-wrap:anywhere}
.acts{display:flex;gap:8px;margin-top:10px}
[hidden]{display:none!important}
dialog{width:min(420px,calc(100% - 32px));max-height:85vh;overflow:auto;padding:20px;border:1px solid var(--line);border-radius:14px;background:var(--card);color:var(--ink)}
dialog::backdrop{background:rgba(0,0,0,.55)}
dialog ul{margin:12px 0;padding-left:20px;overflow-wrap:anywhere}dialog p{margin:8px 0}
dialog .acts button{flex:1;margin:0;width:auto}
#msg{min-height:24px;margin-top:10px}.err{color:var(--bad)}
</style></head><body><main>
<div class="row"><h1>Print Butler</h1><span id="desk" class="dim" role="status">Connecting…</span></div>
<form id="pinf" class="card" hidden><label>Family PIN or owner code<input id="pin" type="text" autocomplete="off" autocapitalize="none" maxlength="20" required></label>
<button class="main">Continue</button><div id="pinmsg" class="err" role="status"></div></form>
<div id="app" hidden><form id="f" class="card">
<label for="file" class="dim">PDF, JPG or PNG, up to 50 MB each</label>
<input id="file" type="file" accept=".pdf,.jpg,.jpeg,.png" multiple required>
<div class="opts">
<label>Copies<input id="copies" type="number" min="1" max="20" value="1"></label>
<label>Pages<input id="pages" type="text" placeholder="All, or 1-3,5"></label>
<label class="check"><input id="bw" type="checkbox">Black and white</label>
<label class="check"><input id="duplex" type="checkbox">Both sides</label>
</div><button class="main" id="send">Print</button><div id="msg" role="status"></div></form>
<section><div class="row"><h2>Queue</h2><div class="row" id="all">
<button id="pause">Pause all</button><button id="cancel" class="bad">Cancel all</button></div></div>
<div id="queue"></div></section>
<section><div class="row"><h2>History</h2><button id="clear">Clear</button></div><div id="past"></div></section></div>
</main>
<dialog id="ask" aria-labelledby="askt"><h2 id="askt"></h2><ul id="askf"></ul><p id="asko"></p>
<p class="dim">Once a job says "Sending to printer", you can't cancel it from this page.</p>
<form method="dialog" class="acts"><button value="no" autofocus>Go back</button><button value="yes" class="main">Print</button></form></dialog>
<script>
const $=i=>document.getElementById(i);let paused=false,last="";
function say(t,bad){$("msg").textContent=t;$("msg").className=bad?"err":""}
async function call(url,opt={}){
  let r;try{r=await fetch(url,opt)}catch(e){throw Error("Can't reach the Samsung. Check your Wi-Fi or Tailscale.")}
  const d=await r.json();if(!r.ok)throw Object.assign(Error(d.error),{code:r.status});return d}
const post=(url,action)=>call(url,{method:"POST",headers:{"X-Print-Butler":"1"},body:JSON.stringify({action})})
  .then(()=>say("")).catch(e=>say(e.message,1)).finally(refresh);
const el=(t,c,x)=>{const e=document.createElement(t);if(c)e.className=c;if(x)e.textContent=x;return e};
const words={waiting:"Waiting",paused:"Paused",printing:"Sending to printer",failed:"Failed",done:"Sent to printer",cancelled:"Cancelled"};
function card(j){
  const c=el("div","card"),t=new Date(j.created*1000).toLocaleString([], {day:"numeric",month:"short",hour:"numeric",minute:"2-digit"});
  c.append(el("div","name",j.name));
  const o=[words[j.status],j.copies>1&&j.copies+" copies",j.pages&&"pages "+j.pages,j.bw&&"B&W",j.duplex&&"both sides",t,j.from].filter(Boolean);
  c.append(el("div","dim",o.join(" · ")));if(j.note)c.append(el("div",j.status=="failed"?"err":"dim",j.note));
  const a={waiting:["pause","cancel"],paused:["resume","cancel"],failed:["retry","cancel"]}[j.status];
  if(a){const d=el("div","acts");a.forEach(x=>{const b=el("button",x=="cancel"?"bad":"",x[0].toUpperCase()+x.slice(1));
    b.setAttribute("aria-label",b.textContent+" "+j.name);b.onclick=()=>post("/api/job/"+j.id,x);d.append(b)});c.append(d)}
  return c}
async function refresh(){
  let s;try{s=await call("/api/state")}catch(e){if(e.code==401){$("desk").textContent="";$("pinf").hidden=false;$("app").hidden=true;last=""}else $("desk").textContent="Samsung not reachable";return}
  $("pinf").hidden=true;$("app").hidden=false;$("all").hidden=$("clear").hidden=!s.admin;
  $("desk").textContent=s.desktop?"Desktop ready":"Desktop off, jobs will wait";
  const k=JSON.stringify([s.paused,s.jobs]);if(k==last)return;last=k;
  paused=s.paused;$("pause").textContent=paused?"Resume all":"Pause all";
  const live=["waiting","paused","printing","failed"],q=s.jobs.filter(j=>live.includes(j.status)),p=s.jobs.filter(j=>!live.includes(j.status)).reverse();
  $("cancel").disabled=!q.some(j=>j.status!="printing");$("clear").disabled=!p.length;
  $("queue").replaceChildren(...(paused?[el("p","err","The queue is paused. Nothing new will print.")]:[]),...(q.length?q.map(card):[el("p","dim","Nothing waiting.")]));
  $("past").replaceChildren(...(p.length?p.map(card):[el("p","dim","No past prints.")]))}
$("pause").onclick=()=>post("/api/queue",paused?"resume":"pause");
$("cancel").onclick=()=>post("/api/queue","cancel_all");
$("clear").onclick=()=>post("/api/queue","clear_history");
function confirmPrint(){
  const fs=[...$("file").files],c=+$("copies").value||1,pg=$("pages").value.trim(),d=$("ask");
  $("askt").textContent=fs.length==1?"Print this file?":"Print these "+fs.length+" files?";
  $("askf").replaceChildren(...fs.map(f=>el("li","",f.name)));
  $("asko").textContent=[c+(c==1?" copy":" copies")+(fs.length>1?" of each":""),pg?"pages "+pg:"all pages",
    $("bw").checked?"black and white":"colour",$("duplex").checked?"both sides":"one side"].join(" · ");
  d.returnValue="no";d.showModal();
  return new Promise(ok=>d.addEventListener("close",()=>ok(d.returnValue=="yes"),{once:true}))}
$("f").onsubmit=async e=>{e.preventDefault();if($("ask").open||!await confirmPrint())return;$("send").disabled=true;let n=0;
  try{for(const f of [...$("file").files]){
    say("Sending "+f.name+"…");if(f.size>50*1024*1024)throw Error(f.name+" is over 50 MB.");
    await call("/api/upload",{method:"POST",body:f,headers:{"X-Print-Butler":"1","X-Filename":encodeURIComponent(f.name),
      "X-Options":JSON.stringify({copies:$("copies").value||1,pages:$("pages").value,bw:$("bw").checked,duplex:$("duplex").checked}).replace(/[^\x20-\x7e]/g,"?")}});n++}
    $("f").reset();say(n+(n==1?" file":" files")+" added to the queue.")}
  catch(x){say((n?n+" added, then: ":"")+x.message,1)}$("send").disabled=false;refresh()};
$("pinf").onsubmit=async e=>{e.preventDefault();$("pinmsg").textContent="";
  try{await call("/api/pin",{method:"POST",headers:{"X-Print-Butler":"1"},body:JSON.stringify({pin:$("pin").value})})}
  catch(x){$("pinmsg").textContent=x.message}$("pin").value="";refresh()};
refresh();setInterval(refresh,3000);
</script></body></html>"""


if __name__ == "__main__":
    if "--new-pin" in sys.argv:
        new_pin()
        sys.exit("New family PIN: " + (DATA / "pin").read_text() + "\nRestart Print Butler to use it.")
    if "--new-owner-code" in sys.argv:
        new_owner_code()
        sys.exit("New owner code: " + (DATA / "owner").read_text() + "\nRestart Print Butler to use it.")
    load()
    print("Print Butler is running.")
    print(f"  Family page:  http://<this phone's Wi-Fi address>:{PORT}")
    print(f"  Family PIN:   {pin}")
    print(f"  Your page:    http://<this phone's Tailscale address>:{PORT}")
    print(f"  Owner code:   {owner_code}")
    print(f"  Desktop code: {token}")
    print("  Keep the owner and desktop codes private. Press Ctrl+C to stop.", flush=True)
    server = Server(("0.0.0.0", PORT), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
