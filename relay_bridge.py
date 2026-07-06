"""
Remote-Bridge fuer SPR Racecontrol
==================================
Verbindet das lokale Tool AUSGEHEND (kein Port-Forwarding, keine
Firewall-Aenderung noetig) mit dem Cloudflare-Relay-Worker
(spr-racecontrol-relay). Darueber sehen alle eingeloggten Stewards auf
steward.snailpaceracing.org/racecontrol/ denselben Live-Stand und
koennen Befehle ausfuehren, die dieser PC dann in der Sim absetzt.

Aktivierung in config.json:

  "remote": {
    "enabled": true,
    "relay_url": "wss://racecontrol-api.snailpaceracing.org/rc/host",
    "host_key": "<derselbe lange Zufallsstring wie im Worker-Secret HOST_KEY>"
  }

Benoetigt das Paket "websockets" (steht in requirements.txt).
"""

import asyncio
import base64
import json
import os
import threading
import time
import urllib.error
import urllib.request

CHUNK_RAW = 384 * 1024          # Datei-Chunks (Base64 bleibt < 1 MB WS-Limit)
STATE_MIN_INTERVAL = 0.25       # nicht oefter als 4x/s zum Relay pushen
KEEPALIVE_S = 20                # Ping/Voll-Snapshot-Intervall

# Fuer diese Pfade wird ein Audit-Eintrag ins Event-Log geschrieben,
# damit nachvollziehbar bleibt, WER was ueber die Website ausgeloest hat.
AUDIT_PATHS = {
    "/api/command": "Befehl",
    "/api/timed_penalty": "Zeitstrafe",
    "/api/report": "Race-Report",
    "/api/shutdown": "Beenden",
    "/api/admin_toggle": "Admin-Status umgeschaltet",
    "/api/zone_set": "Strafzone gesetzt",
    "/api/zone_clear": "Strafzone geloescht",
    "/api/zone_photo": "Zonen-Foto",
    "/api/msg_confirm": "Nachricht bestaetigt",
}


class RelayBridge:
    def __init__(self, remote_cfg, state, log_dir, photos_dir, local_port):
        self.url = str(remote_cfg.get("relay_url", "")).rstrip("/")
        self.key = str(remote_cfg.get("host_key", ""))
        self.state = state
        self.log_dir = log_dir
        self.photos_dir = photos_dir
        self.port = int(local_port)
        self.loop = None
        self._latest = None          # juengster Snapshot (str)
        self._event = None           # asyncio.Event im Bridge-Loop
        self._last_sent = 0.0
        self.connected = False

    # ------------------------------------------------ von app.py aufgerufen
    def start(self):
        t = threading.Thread(target=self._thread_main, daemon=True,
                             name="relay-bridge")
        t.start()

    def push_state(self, snapshot_str):
        """Wird vom broadcaster() in app.py bei jeder Aenderung aufgerufen."""
        self._latest = snapshot_str
        if self.loop and self._event:
            try:
                self.loop.call_soon_threadsafe(self._event.set)
            except RuntimeError:
                pass

    # ------------------------------------------------ interner Ablauf
    def _thread_main(self):
        try:
            import websockets  # noqa: F401
        except ImportError:
            print("[Remote] Paket 'websockets' fehlt! Bitte einmal "
                  "python\\ok_pakete loeschen und start.bat neu ausfuehren.")
            return
        asyncio.run(self._run_forever())

    async def _run_forever(self):
        import websockets
        self.loop = asyncio.get_event_loop()
        self._event = asyncio.Event()
        url = self.url + "?key=" + self.key
        backoff = 2
        while True:
            try:
                async with websockets.connect(
                        url, max_size=4 * 1024 * 1024,
                        ping_interval=KEEPALIVE_S, ping_timeout=15) as ws:
                    self.connected = True
                    backoff = 2
                    print("[Remote] Verbunden mit Relay:", self.url)
                    try:
                        self.state.add_event(
                            "system", "Remote-Modus: mit "
                            "steward.snailpaceracing.org verbunden")
                    except Exception:
                        pass
                    # Beim Verbinden sofort aktuellen Stand schicken
                    self._latest = self._fetch_local_state() or self._latest
                    if self._latest:
                        await self._send_state(ws)
                    await asyncio.gather(self._sender(ws), self._receiver(ws))
            except Exception as e:
                if self.connected:
                    print("[Remote] Verbindung verloren:", e)
                self.connected = False
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30)

    async def _send_state(self, ws):
        snap = self._latest
        if not snap:
            return
        # Snapshot ist bereits fertiges JSON → nur einbetten, kein Re-Parse
        await ws.send('{"type":"state","data":' + snap + '}')
        self._last_sent = time.time()

    async def _sender(self, ws):
        while True:
            try:
                await asyncio.wait_for(self._event.wait(), timeout=KEEPALIVE_S)
            except asyncio.TimeoutError:
                # Keepalive: aktuellen Stand periodisch erneut schicken
                await self._send_state(ws)
                continue
            self._event.clear()
            wait = STATE_MIN_INTERVAL - (time.time() - self._last_sent)
            if wait > 0:
                await asyncio.sleep(wait)
            await self._send_state(ws)

    async def _receiver(self, ws):
        async for raw in ws:
            try:
                m = json.loads(raw)
            except Exception:
                continue
            t = m.get("type")
            if t == "req":
                asyncio.create_task(self._handle_req(ws, m))
            elif t == "getfile":
                asyncio.create_task(self._handle_getfile(ws, m))

    # ------------------------------------------------ Befehle
    async def _handle_req(self, ws, m):
        req_id = m.get("reqId")
        path = str(m.get("path") or "")
        payload = m.get("payload") or {}
        user = str(m.get("user") or "?")

        if m.get("method") == "SPECIAL" and path == "__logs":
            body = self._list_logs()
            await ws.send(json.dumps(
                {"type": "resp", "reqId": req_id, "status": 200, "body": body},
                ensure_ascii=False))
            return

        # Audit-Eintrag: wer hat was ueber das Web ausgeloest
        if path in AUDIT_PATHS:
            try:
                extra = ""
                if path == "/api/command":
                    extra = " (" + str(payload.get("action", "")) + \
                            ((" #" + str(payload["car"])) if payload.get("car") else "") + ")"
                self.state.add_event(
                    "system", f"Web-Steward {user}: {AUDIT_PATHS[path]}{extra}",
                    session_time=self.state.session.get("session_time", 0),
                    session_num=self.state.session.get("session_num", 0))
            except Exception:
                pass

        status, body = await asyncio.to_thread(self._local_http, path, payload)
        await ws.send(json.dumps(
            {"type": "resp", "reqId": req_id, "status": status, "body": body},
            ensure_ascii=False))

    def _local_http(self, path, payload):
        """Reicht den Befehl an die lokale API weiter → identische Logik
        wie bei lokaler Bedienung, nichts geht verloren."""
        if not path.startswith("/api/"):
            return 400, {"ok": False, "error": "Ungueltiger Pfad"}
        url = f"http://127.0.0.1:{self.port}{path}"
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as he:
            try:
                return he.code, json.loads(he.read().decode("utf-8"))
            except Exception:
                return he.code, {"ok": False, "error": f"HTTP {he.code}"}
        except Exception as e:
            return 500, {"ok": False, "error": str(e)}

    def _fetch_local_state(self):
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{self.port}/api/state", timeout=5) as r:
                return r.read().decode("utf-8")
        except Exception:
            return None

    # ------------------------------------------------ Logs & Dateien
    def _list_logs(self):
        out = []
        try:
            for fn in os.listdir(self.log_dir):
                if not (fn.endswith(".jsonl") or fn.endswith(".pdf")):
                    continue
                p = os.path.join(self.log_dir, fn)
                st = os.stat(p)
                out.append({"name": fn, "size": st.st_size,
                            "mtime": int(st.st_mtime)})
        except Exception as e:
            return {"ok": False, "error": str(e)}
        out.sort(key=lambda x: x["mtime"], reverse=True)
        return {"ok": True, "files": out}

    def _resolve_file(self, name):
        """Erlaubt: Dateien aus logs/ sowie photos/<name>."""
        name = str(name or "").replace("\\", "/")
        if name.startswith("photos/"):
            base = os.path.basename(name[len("photos/"):])
            p = os.path.join(self.photos_dir, base)
            mime = "image/png"
        else:
            base = os.path.basename(name)
            p = os.path.join(self.log_dir, base)
            mime = ("application/pdf" if base.endswith(".pdf")
                    else "application/json" if base.endswith(".jsonl")
                    else "application/octet-stream")
        return (p, base, mime) if os.path.isfile(p) else (None, base, mime)

    async def _handle_getfile(self, ws, m):
        req_id = m.get("reqId")
        p, base, mime = self._resolve_file(m.get("name"))
        if not p:
            await ws.send(json.dumps({"type": "file", "reqId": req_id,
                                      "error": "Datei nicht gefunden"}))
            return
        try:
            with open(p, "rb") as f:
                first = True
                while True:
                    chunk = f.read(CHUNK_RAW)
                    done = len(chunk) < CHUNK_RAW
                    msg = {"type": "file", "reqId": req_id,
                           "data": base64.b64encode(chunk).decode("ascii"),
                           "done": done}
                    if first:
                        msg["name"] = base
                        msg["mime"] = mime
                        first = False
                    await ws.send(json.dumps(msg))
                    if done:
                        break
        except Exception as e:
            await ws.send(json.dumps({"type": "file", "reqId": req_id,
                                      "error": str(e)}))
