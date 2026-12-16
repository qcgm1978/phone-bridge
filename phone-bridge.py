#!/usr/bin/env python3
"""Phone bridge: mobile web UI <-> local ACP agent session.

Run:  python3 phone-bridge.py [--agent devin|junie] [--port 8790] [--cwd DIR]
Open http://127.0.0.1:8790 on this computer.

Drives Devin CLI or Junie CLI over ACP stdio JSON-RPC. Devin is the default;
Junie uses its existing CLI authentication and the `junie-lite` model preset.
"""
import argparse, json, os, queue, re, subprocess, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEVIN = os.path.expanduser("~/.local/bin/devin")
JUNIE = os.path.expanduser("~/.local/bin/junie")
JUNIE_MODEL = "junie-lite"
OPENCODE = "/usr/local/bin/opencode"
OPENCODE_MODEL = "opencode/deepseek-v4.1-flash-free"
CRED = os.path.expanduser("~/.local/share/devin/credentials.toml")
API_SERVER = "https://server.codeium.com"


def load_key():
    if not os.path.exists(CRED):
        sys.exit("no credentials file at %s" % CRED)
    m = re.search(r'windsurf_api_key\s*=\s*"([^"]+)"', open(CRED).read())
    if not m:
        sys.exit("no windsurf_api_key in credentials.toml")
    return m.group(1)


def acp_command(agent, devin=DEVIN, junie=JUNIE, junie_model=JUNIE_MODEL,
                opencode=OPENCODE):
    if agent == "devin":
        return [devin, "acp"]
    if agent == "junie":
        return [junie, "--acp=true", "--model=%s" % junie_model]
    if agent == "opencode":
        return [opencode, "acp"]
    raise ValueError("unsupported ACP agent: %s" % agent)


def build_cors_origins(additional=(), allow_null_origin=False):
    origins = {
        "http://localhost:63342",
        "http://127.0.0.1:63342",
        # file:// 打开页面时 Origin 为 null；本机回环环境下默认放行，无需令牌。
        "null",
        *additional,
    }
    return origins


def validate_listener_options(host, token, allow_null_origin):
    import ipaddress

    try:
        listen_ip = ipaddress.ip_address(host)
    except ValueError as error:
        raise ValueError("--host must be an IPv4 address") from error
    if listen_ip.version != 4:
        raise ValueError("--host must be an IPv4 address")
    if not listen_ip.is_loopback and not token:
        raise ValueError("--token is required when --host is not a loopback address")
    if allow_null_origin and not listen_ip.is_loopback:
        raise ValueError("--allow-null-origin requires a loopback --host")
    return listen_ip


class Acp:
    def __init__(self, cwd, agent="devin", devin=DEVIN, junie=JUNIE,
                 junie_model=JUNIE_MODEL, opencode=OPENCODE,
                 opencode_model=OPENCODE_MODEL):
        self.cwd = cwd
        if agent not in ("devin", "junie", "opencode"):
            raise ValueError("unsupported ACP agent: %s" % agent)
        self.agent = agent
        self.devin = devin
        self.junie = junie
        self.junie_model = junie_model
        self.opencode = opencode
        self.opencode_model = opencode_model
        self.model = {"junie": junie_model, "opencode": opencode_model}.get(agent)
        self.session_id = None
        self._start()
        threading.Thread(target=self._watchdog, daemon=True).start()

    def _start(self):
        """(Re)spawn the selected ACP agent and initialize its connection."""
        key = load_key() if self.agent == "devin" else None
        env = dict(os.environ)
        if key:
            env["WINDSURF_API_KEY"] = key
        errlog = open("/tmp/%s-acp-stderr.log" % self.agent, "ab")
        self.p = subprocess.Popen(
            acp_command(self.agent, devin=self.devin, junie=self.junie,
                        junie_model=self.junie_model, opencode=self.opencode),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=errlog, env=env, text=True, bufsize=1)
        self.q = queue.Queue()
        self._id = 0
        self._opencode_notify_copies = 0
        self.lock = threading.Lock()
        threading.Thread(target=self._reader, daemon=True).start()
        self._rpc("initialize", {
            "protocolVersion": 1,
            "clientCapabilities": {
                "fs": {"readTextFile": True, "writeTextFile": True},
                "terminal": False},
            "clientInfo": {"name": "phone-bridge", "version": "0.2"}})
        if key:
            self._rpc("authenticate", {
                "methodId": "windsurf-api-key",
                "_meta": {"api_key": key, "api_server_url": API_SERVER}})

    def _watchdog(self):
        """Respawn the agent if it dies; try to reload the active session."""
        while True:
            time.sleep(2)
            if self.p.poll() is None:
                continue
            print("%s acp died (rc=%s); respawning..." % (self.agent, self.p.returncode),
                  file=sys.stderr, flush=True)
            time.sleep(1)
            for attempt in range(10):
                try:
                    sid = self.session_id
                    self._start()
                    if sid:
                        try:
                            self.load_session(sid)
                            print("reloaded session %s" % sid, file=sys.stderr,
                                  flush=True)
                        except Exception as e:
                            self.session_id = None
                            print("session reload failed: %s" % e,
                                  file=sys.stderr, flush=True)
                    break
                except Exception as e:
                    print("respawn attempt %d failed: %s" % (attempt, e),
                          file=sys.stderr, flush=True)
                    time.sleep(3)

    def _reader(self):
        for line in self.p.stdout:
            try:
                self.q.put(json.loads(line))
            except Exception:
                pass

    def _rpc(self, method, params=None, timeout=120, on_notify=None):
        """Send request; collect notifications via on_notify until reply."""
        with self.lock:
            self._id += 1
            rid = self._id
            self.p.stdin.write(json.dumps(
                {"jsonrpc": "2.0", "id": rid, "method": method,
                 "params": params or {}}) + "\n")
            self.p.stdin.flush()
        import time
        end = time.time() + timeout
        while time.time() < end:
            try:
                msg = self.q.get(timeout=max(0.1, end - time.time()))
            except queue.Empty:
                break
            if msg.get("id") == rid:
                if "error" in msg:
                    raise RuntimeError(json.dumps(msg["error"]))
                return msg.get("result", {})
            # agent -> client requests (e.g. permission) get auto-allowed
            if "id" in msg and "method" in msg:
                self._respond(msg)
            elif on_notify and msg.get("method"):
                on_notify(msg)
        raise TimeoutError(method)

    def _respond(self, req):
        result = None
        if req.get("method") == "session/request_permission":
            opts = req.get("params", {}).get("options", [])
            allow = next((o for o in opts if "allow" in str(o.get("kind", "")).lower()), opts[0] if opts else None)
            result = {"outcome": {"outcome": "selected", "optionId": allow["optionId"]}} if allow else {"outcome": {"outcome": "cancelled"}}
        self.p.stdin.write(json.dumps(
            {"jsonrpc": "2.0", "id": req["id"], "result": result or {}}) + "\n")
        self.p.stdin.flush()

    def _apply_model(self):
        """opencode picks its model per session via session/set_model."""
        if self.agent == "opencode" and self.opencode_model and self.session_id:
            try:
                self._rpc("session/set_model", {
                    "sessionId": self.session_id,
                    "modelId": self.opencode_model}, timeout=30)
            except Exception as e:
                print("set_model failed: %s" % e, file=sys.stderr)

    def new_session(self):
        r = self._rpc("session/new", {"cwd": self.cwd, "mcpServers": []}, timeout=60)
        self.session_id = r["sessionId"]
        if self.agent == "opencode":
            self._opencode_notify_copies += 1
        self._apply_model()
        return self.session_id

    def list_sessions(self):
        try:
            r = self._rpc("session/list", {"cwd": self.cwd}, timeout=30)
            return r.get("sessions", [])
        except RuntimeError as e:
            # some agents (e.g. opencode) don't implement session/list
            if "-32601" in str(e):
                return []
            raise

    def load_session(self, sid):
        messages = []

        def replay(msg):
            if msg.get("method") != "session/update":
                return
            params = msg.get("params", {})
            update = params.get("update", {}) if isinstance(params, dict) else {}
            if not isinstance(update, dict):
                return
            kind = update.get("sessionUpdate")
            role = {"user_message_chunk": "user", "agent_message_chunk": "assistant"}.get(kind)
            content = update.get("content", {})
            text = content.get("text", "") if isinstance(content, dict) and content.get("type") == "text" else ""
            if not role or not isinstance(text, str) or not text:
                return
            if messages and messages[-1]["role"] == role:
                messages[-1]["text"] += text
            else:
                messages.append({"role": role, "text": text})

        r = self._rpc("session/load", {
            "sessionId": sid, "cwd": self.cwd, "mcpServers": []},
            timeout=120, on_notify=replay)
        self.session_id = sid
        if self.agent == "opencode":
            self._opencode_notify_copies += 1
        self._apply_model()
        return messages

    def unload(self):
        self.session_id = None

    def cancel(self):
        """Send ACP session/cancel so the agent aborts the in-flight prompt."""
        if not self.session_id or self.p.poll() is not None:
            return False
        try:
            with self.lock:
                self.p.stdin.write(json.dumps({
                    "jsonrpc": "2.0", "method": "session/cancel",
                    "params": {"sessionId": self.session_id}}) + "\n")
                self.p.stdin.flush()
            return True
        except Exception:
            return False

    def prompt(self, text, on_chunk):
        copies = max(1, self._opencode_notify_copies) if self.agent == "opencode" else 1
        last_text = None
        skip = 0

        def note(msg):
            nonlocal last_text, skip
            u = msg.get("params", {}).get("update", {})
            if u.get("sessionUpdate") == "agent_message_chunk":
                c = u.get("content", {})
                if c.get("type") == "text":
                    chunk = c.get("text", "")
                    if copies > 1:
                        if chunk == last_text and skip > 0:
                            skip -= 1
                            return
                        last_text = chunk
                        skip = copies - 1
                    on_chunk(chunk)
        stale = []
        while True:
            try:
                stale.append(self.q.get_nowait())
            except queue.Empty:
                break
        for m in stale:
            if "method" not in m or "id" in m:
                self.q.put(m)
        return self._rpc("session/prompt", {
            "sessionId": self.session_id,
            "prompt": [{"type": "text", "text": text}]},
            timeout=1800, on_notify=note)


PAGE = """<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<title>ACP Agent Bridge</title>
<style>
body{font-family:-apple-system,sans-serif;margin:0;display:flex;flex-direction:column;height:100vh;background:#0d1117;color:#e6edf3}
#log{flex:1;overflow-y:auto;padding:12px}
.msg{margin:6px 0;padding:8px 12px;border-radius:12px;white-space:pre-wrap;word-break:break-word;max-width:85%}
.me{background:#1f6feb;margin-left:auto}
.ai{background:#21262d}
.sys{color:#8b949e;font-size:12px;text-align:center}
form{display:flex;gap:8px;padding:10px;background:#161b22}
input{flex:1;padding:12px;border-radius:8px;border:1px solid #30363d;background:#0d1117;color:#e6edf3;font-size:16px}
button{padding:12px 20px;border:0;border-radius:8px;background:#1f6feb;color:#fff;font-size:16px}
</style>
<div id=log></div>
<form id=f><input id=i placeholder="发消息给 ACP agent..." autocomplete=off><button>发送</button></form>
<div style="display:flex;gap:8px;margin:0 10px 10px">
<select id=sess style="flex:1;padding:8px;border-radius:8px;border:1px solid #30363d;background:#21262d;color:#8b949e;font-size:13px"></select>
<button id=nw style="padding:8px 12px;border-radius:8px;border:1px solid #30363d;background:#21262d;color:#8b949e">新会话</button>
</div>
<script>
const K=new URLSearchParams(location.search).get('k')||'';
const H={'Content-Type':'application/json','X-Bridge-Token':K};
const log=document.getElementById('log');
function add(cls,txt){const d=document.createElement('div');d.className='msg '+cls;d.textContent=txt;log.appendChild(d);log.scrollTop=log.scrollHeight;return d}
add('sys','已连接本地 ACP agent');
function readableError(raw){
 try{const d=JSON.parse(raw);if(d&&d.data&&d.data.reason==='model_not_available')return 'Junie 当前没有可提交模型。请更新 Junie CLI 并重启 phone-bridge，同时确认 JetBrains 账号及模型服务可用。';return d&&d.message?d.message:raw}
 catch(e){return raw}
}
async function send(t){
 add('me',t); add('sys','思考中...');
 const ai=add('ai','');let failed=false;
 try{
  const r=await fetch('/api/chat',{method:'POST',headers:H,body:JSON.stringify({text:t})});
  if(!r.ok){let m='';try{m=(await r.json()).error||''}catch(e){}ai.textContent='发送失败: '+readableError(m);return false}
  const rd=r.body.getReader(),dec=new TextDecoder();let buf='';
  while(true){const{done,value}=await rd.read();if(done)break;
   buf+=dec.decode(value,{stream:true});
   const lines=buf.split('\\n');buf=lines.pop();
   for(const l of lines){if(!l.startsWith('data:'))continue;
    try{const d=JSON.parse(l.slice(5));if(d.t==='chunk'){ai.textContent+=d.v;log.scrollTop=log.scrollHeight}
     else if(d.t==='done'){ai.textContent=d.full||ai.textContent;ai.textContent+='\\n[结束]'}
     else if(d.t==='error'){ai.textContent='[错误] '+readableError(d.v);failed=true}}catch(e){}}
  }
  return !failed;
 }catch(e){ai.textContent='发送失败: '+readableError(e.message||String(e));return false}
}
const chatForm=document.getElementById('f'),chatInput=document.getElementById('i'),sendButton=chatForm.querySelector('button');
chatForm.onsubmit=async e=>{e.preventDefault();const text=chatInput.value.trim();if(!text||chatInput.disabled)return;chatInput.disabled=true;sendButton.disabled=true;try{if(await send(text))chatInput.value=''}finally{chatInput.disabled=false;sendButton.disabled=false;chatInput.focus()}};
document.getElementById('nw').onclick=async()=>{await fetch('/api/new',{method:'POST',headers:H});log.innerHTML='';add('sys','已开启新会话');loadSessions()};
const sel=document.getElementById('sess');
async function loadSessions(){
 try{const r=await fetch('/api/sessions',{headers:H});const d=await r.json();
  sel.innerHTML='<option value="">-- 选择历史会话 --</option>';
  for(const s of d.sessions||[]){
   const o=document.createElement('option');o.value=s.sessionId;
   const lock=s._meta&&s._meta.isLocked?' 🔒':'';
   o.textContent=(s.title||s.sessionId).slice(0,30)+' · '+s.sessionId+lock;
   sel.appendChild(o);}
 }catch(e){}
}
sel.onchange=async()=>{if(!sel.value)return;
 const r=await fetch('/api/load',{method:'POST',headers:H,body:JSON.stringify({sessionId:sel.value})});
 const d=await r.json();
 if(d.session){log.replaceChildren();const messages=Array.isArray(d.messages)?d.messages:[];
  for(const m of messages){if(m.role==='user')add('me',m.text);else if(m.role==='assistant')add('ai',m.text)}
  add('sys',messages.length?'已恢复会话 '+d.session+'，已显示 '+messages.length+' 条历史消息':'已恢复会话 '+d.session+'，但 ACP agent 未回放历史消息')}
 else add('sys','恢复失败: '+(d.error||''))};
loadSessions();
</script>"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8790)
    ap.add_argument("--host", default="127.0.0.1", help="listen address (default: local computer only)")
    ap.add_argument("--cwd", default=os.getcwd())
    ap.add_argument("--agent", choices=("devin", "junie", "opencode"), default="devin",
                    help="ACP agent to run (default: devin)")
    ap.add_argument("--devin", default=DEVIN, help="path to devin CLI")
    ap.add_argument("--junie", default=JUNIE, help="path to Junie CLI")
    ap.add_argument("--junie-model", default=JUNIE_MODEL,
                    help="Junie CLI model preset (default: junie-lite)")
    ap.add_argument("--opencode", default=OPENCODE, help="path to opencode CLI")
    ap.add_argument("--opencode-model", default=OPENCODE_MODEL,
                    help="opencode model id, e.g. opencode/deepseek-v4.1-flash-free "
                         "or deepseek/deepseek-flash (default: %(default)s)")
    ap.add_argument("--token", default="", help="optional access token (?k=TOKEN)")
    ap.add_argument("--cors-origin", action="append", default=[],
                    help="additional exact browser origin allowed to call the API (repeatable)")
    ap.add_argument("--allow-null-origin", action="store_true",
                    help="allow Origin: null; requires --token and a loopback --host")
    a = ap.parse_args()
    token = a.token
    try:
        listen_ip = validate_listener_options(a.host, token, a.allow_null_origin)
        cors_origins = build_cors_origins(a.cors_origin, a.allow_null_origin)
    except ValueError as error:
        ap.error(str(error))

    acp = Acp(a.cwd, agent=a.agent, devin=a.devin, junie=a.junie,
              junie_model=a.junie_model, opencode=a.opencode,
              opencode_model=a.opencode_model)
    acp.new_session()
    busy = threading.Lock()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *x): pass

        def _json(self, code, obj):
            b = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self._cors_headers()
            self.end_headers()
            self.wfile.write(b)

        def _cors_headers(self):
            origin = self.headers.get("Origin")
            if origin not in cors_origins:
                return
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Bridge-Token")
            self.send_header("Access-Control-Max-Age", "600")

        def do_OPTIONS(self):
            if self.headers.get("Origin") not in cors_origins:
                return self._json(403, {"error": "origin not allowed"})
            self.send_response(204)
            self._cors_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _authed(self):
            if not token:
                return True
            return self.headers.get("X-Bridge-Token") == token

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/":
                b = PAGE.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)
            elif path == "/api/status":
                if not self._authed():
                    return self._json(401, {"error": "unauthorized"})
                self._json(200, {
                    "session": acp.session_id,
                    "agent": acp.agent,
                    "model": acp.model,
                })
            elif path == "/api/sessions":
                if not self._authed():
                    return self._json(401, {"error": "unauthorized"})
                try:
                    self._json(200, {"sessions": acp.list_sessions()})
                except Exception as e:
                    self._json(500, {"error": str(e)})
            else:
                self._json(404, {"error": "not found"})

        def do_POST(self):
            if not self._authed():
                n = int(self.headers.get("Content-Length", 0))
                self.rfile.read(n)
                return self._json(401, {"error": "unauthorized"})
            path = self.path.split("?", 1)[0]
            n = int(self.headers.get("Content-Length", 0))
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except Exception:
                return self._json(400, {"error": "bad json"})
            if path == "/api/new":
                try:
                    acp.new_session()
                    self._json(200, {"session": acp.session_id})
                except Exception as e:
                    self._json(500, {"error": str(e)})
            elif path == "/api/load":
                sid = body.get("sessionId")
                if not sid:
                    return self._json(400, {"error": "sessionId required"})
                try:
                    messages = acp.load_session(sid)
                    self._json(200, {"session": acp.session_id, "messages": messages})
                except Exception as e:
                    acp.unload()
                    self._json(500, {"error": str(e)})
            elif path == "/api/cancel":
                self._json(200, {"cancelled": acp.cancel()})
            elif path == "/api/chat":
                text = (body.get("text") or "").strip()
                if not text:
                    return self._json(400, {"error": "empty"})
                if acp.session_id is None:
                    return self._json(409, {"error": "no session loaded - pick one from the list"})
                if acp.p.poll() is not None:
                    return self._json(500, {"error": "agent process died, restart phone-bridge.py"})
                if not busy.acquire(blocking=False):
                    return self._json(409, {"error": "busy"})
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self._cors_headers()
                self.end_headers()
                full = []
                broken = False
                def chunk(t):
                    nonlocal broken
                    full.append(t)
                    try:
                        self.wfile.write(b"data: " + json.dumps({"t": "chunk", "v": t}).encode() + b"\n")
                        self.wfile.flush()
                    except Exception:
                        broken = True
                        raise
                try:
                    acp.prompt(text, chunk)
                    self.wfile.write(b"data: " + json.dumps({"t": "done", "full": "".join(full)}).encode() + b"\n")
                except Exception as e:
                    try:
                        self.wfile.write(b"data: " + json.dumps({"t": "error", "v": str(e)}).encode() + b"\n")
                    except Exception:
                        broken = True
                finally:
                    if broken:
                        acp.cancel()
                    busy.release()
                    try:
                        self.wfile.write(b"data: {\"t\":\"eof\"}\n")
                        self.wfile.flush()
                    except Exception:
                        pass
            else:
                self._json(404, {"error": "not found"})

    import socket
    ip = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        ip.connect(("8.8.8.8", 80)); lan = ip.getsockname()[0]
    except Exception:
        lan = "127.0.0.1"
    finally:
        ip.close()
    hint = f"?k={token}" if token else ""
    display_host = a.host if listen_ip.is_loopback else lan
    print(f"Phone bridge on http://{display_host}:{a.port}/{hint}  (session {acp.session_id}, cwd {a.cwd})")
    ThreadingHTTPServer((a.host, a.port), H).serve_forever()


if __name__ == "__main__":
    main()
