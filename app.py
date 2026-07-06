"""
Snail Pace Racing Racecontrol
=============================
Lokales Race-Control-Tool fuer iRacing.

- Verbindet sich automatisch mit iRacing (Shared Memory via pyirsdk),
  sobald eine Session laeuft. Trennung/Neuverbindung wird erkannt.
- Web-UI unter http://localhost:<port>
- Simulationsmodus mit Fake-Daten, falls iRacing nicht laeuft
  (config.json -> "sim_mode": "auto" | "on" | "off")

Start:  start.bat  (oder: python app.py)
"""

import asyncio
import json
import os
import random
import re
import sys
import threading
import time
import webbrowser
from datetime import datetime

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
import uvicorn

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(BASE_DIR, "logs")
from pathlib import Path
PHOTOS_DIR = Path(BASE_DIR) / "photos"
os.makedirs(LOG_DIR, exist_ok=True)

# ---------------------------------------------------------------- config ----

DEFAULT_CONFIG = {
    "port": 8777,
    "open_browser": True,
    "minimize_console": True,    # Konsolenfenster nach Start minimieren
    "sim_mode": "auto",          # auto = echt wenn iRacing laeuft, sonst Fake-Daten
    "poll_hz": 4,                # Abtastrate Telemetrie
    "type_delay_ms": 40,         # Pause zwischen Chat oeffnen und Tippen
    "return_focus": True,        # nach Befehl Fokus zurueck zum Browser
    # Korrektur-Offset fuer Stop&Go: wird von der gewuenschten Zeit
    # ABGEZOGEN, bevor der Befehl gesendet wird. Standard 0 = das Tool
    # sendet exakt die eingegebenen Sekunden (identisch zum manuellen
    # Serverbefehl "!black #x 30"). Nur setzen, wenn eure Messung zeigt,
    # dass iRacing auf dem Server etwas addiert.
    "stopgo_offset_s": 0,
    "zone_width_m": 50,          # nur noch Fallback fuer alte gespeicherte Zonen
    "zone_back_m": 10,           # Strafzone: Meter HINTER der Markierung (~2 Autolaengen)
    "zone_fwd_m": 2,             # Strafzone: Toleranz VOR der Markierung (leichtes Ueberschiessen)
    "zone_width_pct": 1.5,       # Fallback in % falls Streckenlaenge unbekannt
    # Wo Zeitstrafen ohne Zone zaehlen (Zeit laeuft immer nur im STAND):
    # "lane"  = nur auf der Fahrspur der Boxengasse, die EIGENE BOX zaehlt
    #           NICHT (Standard - sonst liesse sich die Strafe im normalen
    #           Boxenstopp verstecken)
    # "stall" = nur stehend in der eigenen Box
    # "any"   = ueberall in der Boxengasse inkl. eigener Box
    "pit_penalty_where": "lane",
    "replay_backoff_s": 8,       # Replay-Sprung: so viele Sekunden VOR das Ereignis
    "blue_flag_gap_pct": 1.2,    # Blauflagge: Überrunder max. so viele % dahinter
    "blue_flag_cooldown_s": 45,  # Blauflagge: min. Abstand zwischen Events pro Auto
    "stopped_min_s": 5,          # stehendes Auto: ab so vielen Sekunden melden
    "stopped_cooldown_s": 120,   # stehendes Auto: min. Abstand zwischen Events
    "photo_delay_s": 1.2,        # Zonen-Foto: Wartezeit nach Kamerawechsel
    "photo_camera_group": "",    # leer = automatisch Blimp/Chopper suchen
    # Stillstands-Erkennung fuer Zeitstrafen/Stop&Go:
    "still_move_m": 1.0,         # max. Bewegung (Meter) im Fenster = "steht"
    "still_window_s": 1.0,       # Fenster, ueber das Bewegung geprueft wird
    "still_arm_s": 1.5,          # so lange muss das Auto stehen, BEVOR die Uhr startet
    "timed_msg": "RACE CONTROL: {time}s Zeitstrafe - im vorgegebenen Bereich anhalten und Zeit absitzen (Zeit laeuft nur im Stand, NICHT an der eigenen Box)",
    "auth": {
        "enabled": False,        # spaeter: Discord-Login ueber SPR-Worker
        "worker_url": ""
    },
    # Remote-Modus: verbindet das Tool mit dem SPR-Relay-Worker, damit
    # alle Stewards auf steward.snailpaceracing.org/racecontrol/ denselben
    # Live-Stand sehen und Befehle senden koennen. Zugriff dort ist ueber
    # den Steward-Discord-Login (Orga-Rolle) geschuetzt.
    "remote": {
        "enabled": False,
        "relay_url": "wss://racecontrol-api.snailpaceracing.org/rc/host",
        "host_key": ""           # gleicher Wert wie Worker-Secret HOST_KEY
    },
    "commands": {
        "black_time":   "!black {car} {time}",
        "black_dt":     "!black {car} D",
        "clear":        "!clear {car}",
        "clear_all":    "!clear all",
        "dq":           "!dq {car}",
        "eol":          "!eol {car}",
        "waveby":       "!waveby {car}",
        "remove":       "!remove {car}",
        "yellow":       "!yellow",
        "yellow_end":   "!pacelaps 1",
        "msg_all":      "/all {text}",
        "msg_car":      "/{car} {text}"
    }
}


def load_config():
    path = os.path.join(BASE_DIR, "config.json")
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))  # deep copy
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                user = json.load(f)
            for k, v in user.items():
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    cfg[k].update(v)
                else:
                    cfg[k] = v
        except Exception as e:
            print(f"[config] Fehler in config.json, nutze Defaults: {e}")
    else:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
    return cfg


CONFIG = load_config()

# ---- Strafzonen pro Strecke (fuer Zeitstrafen zum Absitzen) ----
ZONES_FILE = os.path.join(BASE_DIR, "zones.json")


def load_zones():
    try:
        with open(ZONES_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_zones():
    try:
        with open(ZONES_FILE, "w", encoding="utf-8") as f:
            json.dump(ZONES, f, indent=2, ensure_ascii=False)
    except Exception:
        pass


ZONES = load_zones()

# ------------------------------------------------------------ irsdk load ----

try:
    import irsdk  # pyirsdk, nur auf Windows mit iRacing sinnvoll
    HAS_IRSDK = True
except Exception:
    irsdk = None
    HAS_IRSDK = False

try:
    import keyboard  # zum Tippen der Chat-Befehle in die Sim
    HAS_KEYBOARD = True
except Exception:
    keyboard = None
    HAS_KEYBOARD = False

# Flag-Bitmasken (irsdk.Flags), mit Fallback fuer Sim-Modus ohne pyirsdk
FLAG_BITS = {
    "checkered":       0x00000001,
    "white":           0x00000002,
    "green":           0x00000004,
    "yellow":          0x00000008,
    "red":             0x00000010,
    "blue":            0x00000020,
    "debris":          0x00000040,
    "one_lap_to_green":0x00000200,
    "caution":         0x00004000,
    "caution_waving":  0x00008000,
    "black":           0x00010000,
    "disqualify":      0x00020000,
    "repair":          0x00100000,   # Meatball
}

GLOBAL_FLAG_ORDER = [
    ("red", "Rote Flagge"),
    ("caution_waving", "Full Course Yellow (waving)"),
    ("caution", "Full Course Yellow"),
    ("yellow", "Gelbe Flagge"),
    ("one_lap_to_green", "1 Runde bis Green"),
    ("white", "Weisse Flagge (letzte Runde)"),
    ("checkered", "Zielflagge"),
    ("green", "Green Flag"),
]

PER_CAR_FLAGS = [
    ("black", "Schwarze Flagge"),
    ("repair", "Meatball (Reparatur)"),
    ("disqualify", "Disqualifiziert"),
    ("blue", "Blaue Flagge"),
]


def flags_to_names(bits):
    return [name for name, mask in FLAG_BITS.items() if bits & mask]


def sim_has_focus():
    """True/False ob das iRacing-Fenster im Vordergrund ist (nur Windows)."""
    try:
        import ctypes
        u = ctypes.windll.user32
        h = u.GetForegroundWindow()
        buf = ctypes.create_unicode_buffer(256)
        u.GetWindowTextW(h, buf, 256)
        return "iracing" in buf.value.lower()
    except Exception:
        return None


def find_sim_window():
    """Fenster-Handle des iRacing-Simulators suchen (nur Windows)."""
    try:
        import ctypes
        user32 = ctypes.windll.user32
        found = []

        @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        def enum_proc(hwnd, _):
            if user32.IsWindowVisible(hwnd):
                buf = ctypes.create_unicode_buffer(256)
                user32.GetWindowTextW(hwnd, buf, 256)
                if "iracing" in buf.value.lower():
                    found.append(hwnd)
                    return False
            return True

        user32.EnumWindows(enum_proc, 0)
        return found[0] if found else None
    except Exception:
        return None


def screenshot_sim_window(out_path):
    """Screenshot des iRacing-Fensters als PNG speichern (nur Windows).
    Rueckgabe: (ok, fehlertext)"""
    try:
        import ctypes
        from PIL import ImageGrab
        hwnd = find_sim_window()
        if not hwnd:
            return False, "iRacing-Fenster nicht gefunden"

        class RECT(ctypes.Structure):
            _fields_ = [("l", ctypes.c_long), ("t", ctypes.c_long),
                        ("r", ctypes.c_long), ("b", ctypes.c_long)]
        rc = RECT()
        ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rc))
        if rc.r - rc.l < 50 or rc.b - rc.t < 50:
            return False, "iRacing-Fenster zu klein/minimiert"
        img = ImageGrab.grab(bbox=(rc.l, rc.t, rc.r, rc.b), all_screens=True)
        img.save(out_path, "PNG")
        return True, None
    except ImportError:
        return False, ("Pillow fehlt - bitte 'pip install pillow' "
                       "(steht jetzt in requirements.txt)")
    except Exception as e:
        return False, str(e)


def focus_hwnd(hwnd):
    """Beliebiges Fenster in den Vordergrund holen (Windows)."""
    try:
        import ctypes
        if not hwnd:
            return False
        if HAS_KEYBOARD:
            keyboard.press_and_release("alt")
        ctypes.windll.user32.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


def focus_sim_window():
    """Holt das iRacing-Fenster in den Vordergrund. True bei Erfolg."""
    if sim_has_focus() is True:
        return True
    try:
        import ctypes
        hwnd = find_sim_window()
        if not hwnd:
            return False
        user32 = ctypes.windll.user32
        # ALT-Tipp, damit Windows den Fokuswechsel durch Hintergrundprozess erlaubt
        if HAS_KEYBOARD:
            keyboard.press_and_release("alt")
        user32.ShowWindow(hwnd, 9)          # SW_RESTORE falls minimiert
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.25)
        return sim_has_focus() is True
    except Exception:
        return False


# ------------------------------------------------------------ state core ----

class RaceState:
    """Gemeinsamer Zustand zwischen Telemetrie-Thread und Webserver."""

    def __init__(self):
        self.lock = threading.Lock()
        self.connected = False
        self.mode = "offline"          # offline | live | sim
        self.session = {}              # track, session_type, session_num, time...
        self.drivers = {}              # car_idx -> dict
        self.events = []               # Event-Log
        self._event_id = 0
        self.prev_global_flags = 0
        self.prev_car_flags = {}
        self.prev_incidents = {}
        self.prev_pit = {}
        self.admin_confirmed = False
        self.sim_focus = None
        self.last_report_path = None
        self.last_report_time = 0
        self.penalties = []            # Strafen-Tracking
        self._penalty_id = 0
        self.messages = []             # Fahrer-Nachrichten mit Bestätigung
        self._msg_id = 0
        self.dirty = threading.Event()
        self.log_file = os.path.join(
            LOG_DIR, f"race-{datetime.now():%Y%m%d-%H%M%S}.jsonl")

    def add_event(self, etype, text, car=None, session_time=0.0,
                  session_num=0, lap=None, level="info"):
        with self.lock:
            self._event_id += 1
            ev = {
                "id": self._event_id,
                "type": etype,          # flag | car_flag | incident | command | system
                "level": level,         # info | warn | alert
                "text": text,
                "car": car,             # Startnummer (String) oder None
                "session_time": round(float(session_time), 2),
                "session_num": int(session_num),
                "lap": lap,
                "wall_clock": datetime.now().strftime("%H:%M:%S"),
            }
            self.events.append(ev)
            if len(self.events) > 2000:
                self.events = self.events[-2000:]
        try:
            with open(self.log_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")
        except Exception:
            pass
        self.dirty.set()
        return ev

    def add_penalty(self, car, name, kind, session_time, session_num, lap):
        with self.lock:
            self._penalty_id += 1
            p = {
                "id": self._penalty_id, "car": car, "name": name,
                "kind": kind, "status": "offen",
                "given_time": round(float(session_time), 2),
                "given_num": int(session_num),
                "given_lap": lap,
                "given_clock": datetime.now().strftime("%H:%M:%S"),
                "done_time": None, "done_num": None,
                "done_lap": None, "done_clock": None,
            }
            self.penalties.append(p)
        self.dirty.set()
        return p

    def resolve_penalties(self, car, status, session_time, session_num, lap):
        """Alle offenen Strafen eines Autos auf erledigt/geloescht setzen."""
        resolved = []
        with self.lock:
            for p in self.penalties:
                if p["car"] == car and p["status"] == "offen":
                    p["status"] = status
                    p["done_time"] = round(float(session_time), 2)
                    p["done_num"] = int(session_num)
                    p["done_lap"] = lap
                    p["done_clock"] = datetime.now().strftime("%H:%M:%S")
                    resolved.append(p)
        if resolved:
            self.dirty.set()
        return resolved

    def add_message(self, car, name, text, session_time, session_num, lap):
        with self.lock:
            self._msg_id += 1
            m = {
                "id": self._msg_id, "car": car, "name": name, "text": text,
                "status": "offen",
                "sent_time": round(float(session_time), 2),
                "sent_num": int(session_num), "sent_lap": lap,
                "sent_clock": datetime.now().strftime("%H:%M:%S"),
                "ack_clock": None,
            }
            self.messages.append(m)
        self.dirty.set()
        return m

    def confirm_message(self, msg_id):
        with self.lock:
            for m in self.messages:
                if m["id"] == int(msg_id) and m["status"] == "offen":
                    m["status"] = "bestätigt"
                    m["ack_clock"] = datetime.now().strftime("%H:%M:%S")
                    self.dirty.set()
                    return m
        return None

    def reset_session(self):
        """Kompletter Reset bei Wechsel auf eine neue Session."""
        with self.lock:
            self.drivers = {}
            self.events = []
            self._event_id = 0
            self.penalties = []
            self._penalty_id = 0
            self.messages = []
            self._msg_id = 0
            self.prev_global_flags = 0
            self.prev_car_flags = {}
            self.prev_incidents = {}
            self.prev_pit = {}
            self.last_report_path = None
            self.log_file = os.path.join(
                LOG_DIR, f"race-{datetime.now():%Y%m%d-%H%M%S}.jsonl")
        self.dirty.set()

    def snapshot(self):
        with self.lock:
            return {
                "connected": self.connected,
                "mode": self.mode,
                "session": dict(self.session),
                "drivers": sorted(
                    self.drivers.values(),
                    key=lambda d: (d.get("position") or 999)),
                "events": self.events[-300:],
                "penalties": [dict(p) for p in self.penalties],
                "messages": [dict(m) for m in self.messages],
                "zone": ZONES.get((self.session.get("track") or ""), None),
                "status": {
                    "admin": self.admin_confirmed,
                    "sim_focus": self.sim_focus,
                    "last_report": self.last_report_path,
                },
            }


STATE = RaceState()

# ----------------------------------------------------------- live client ----

class LiveClient(threading.Thread):
    """Liest iRacing per pyirsdk und pflegt RaceState."""

    def __init__(self, state: RaceState):
        super().__init__(daemon=True)
        self.state = state
        self.ir = irsdk.IRSDK() if HAS_IRSDK else None
        self.stop_flag = threading.Event()
        self.cmd_lock = threading.Lock()
        self._prev_surface = {}
        self._offtrack_cooldown = {}
        # Incident-Zaehler werden PRO QUELLE getrennt verfolgt
        # (CurDriverIncidentCount / TeamIncidentCount / ResultsPositions),
        # damit eine eingefrorene Quelle die anderen nicht ueberdeckt.
        self._inc_sources = {}       # car_idx -> {quelle: letzter Wert}
        self._prev_session_num = None
        self._flags_baselined = False  # 1. Flaggenstand nur als Basis nehmen
        self._blue_cooldown = {}       # car_idx -> letzte Blauflaggen-Meldung
        self._stopped = {}             # car_idx -> (letzter pct, steht seit)
        self._stall_time = {}          # car_idx -> Standzeit eigene Box (s)
        # Letzter bekannter Stand pro Fahrer: haelt Rundenzeiten/Incidents
        # fest, auch wenn der Fahrer den Server verlaesst (sonst wird
        # alles zu "–", sobald die Telemetrie -1 liefert)
        self._driver_cache = {}

    # ---- Verbindung ----
    def run(self):
        interval = 1.0 / max(1, CONFIG.get("poll_hz", 4))
        while not self.stop_flag.is_set():
            if not self.ir:
                time.sleep(2)
                continue
            if not (self.ir.is_initialized and self.ir.is_connected):
                if self.state.connected:
                    self._on_disconnect()
                if self.ir.startup() and self.ir.is_connected:
                    self._on_connect()
                else:
                    time.sleep(2)
                    continue
            try:
                self.ir.freeze_var_buffer_latest()
                self._tick()
            except Exception as e:
                self.state.add_event("system", f"Telemetrie-Fehler: {e}",
                                     level="warn")
            finally:
                try:
                    self.ir.unfreeze_var_buffer_latest()
                except Exception:
                    pass
            time.sleep(interval)

    def _on_connect(self):
        with self.state.lock:
            self.state.connected = True
            self.state.mode = "live"
            self.state.prev_global_flags = 0
            self.state.prev_car_flags = {}
            self.state.prev_incidents = {}
            self.state.prev_pit = {}
            self.state.drivers = {}
        self._prev_surface = {}
        self._offtrack_cooldown = {}
        self._inc_sources = {}
        self._prev_session_num = None
        self._driver_cache = {}
        self._flags_baselined = False
        self._blue_cooldown = {}
        self._stopped = {}
        self._stall_time = {}
        self.state.add_event("system", "Mit iRacing verbunden")

    def _on_disconnect(self):
        with self.state.lock:
            self.state.connected = False
            self.state.mode = "offline"
        self.state.add_event("system", "Verbindung zu iRacing getrennt",
                             level="warn")
        try:
            self.ir.shutdown()
        except Exception:
            pass

    # ---- Datenzyklus ----
    def _tick(self):
        ir = self.ir
        session_time = ir["SessionTime"] or 0.0
        session_num = ir["SessionNum"] or 0

        weekend = ir["WeekendInfo"] or {}

        # Sessionwechsel erkennen: alte Session sichern, alles zuruecksetzen
        uid = f"{weekend.get('SessionID', '')}-{weekend.get('SubSessionID', '')}"
        if getattr(self, "_session_uid", None) is None:
            self._session_uid = uid
        elif uid != self._session_uid:
            self._session_uid = uid
            self._prev_surface = {}
            self._offtrack_cooldown = {}
            self._inc_sources = {}
            self._prev_session_num = None
            self._driver_cache = {}
            self._flags_baselined = False
            self._blue_cooldown = {}
            self._stopped = {}
            self._stall_time = {}
            safe_auto_report("Sessionwechsel")
            self.state.reset_session()
            self.state.add_event(
                "system", "Neue Session erkannt – Daten zurückgesetzt")
            return

        sessions = (ir["SessionInfo"] or {}).get("Sessions", [])
        stype, laps_total = "", None
        if 0 <= session_num < len(sessions):
            stype = sessions[session_num].get("SessionType", "")
            sl = str(sessions[session_num].get("SessionLaps", "")).strip()
            if sl.isdigit():
                laps_total = int(sl)

        # Wechsel Practice -> Quali -> Race auf demselben Server:
        # iRacing setzt die Incident-Zaehler pro Session zurueck. Ohne
        # diesen Reset waeren die alten (hoeheren) Werte die Vergleichsbasis
        # und es wuerden KEINE neuen Incidents mehr erkannt, bis der alte
        # Stand wieder ueberschritten ist. (Das war der Grund, warum das
        # Event-Log im Rennen leer blieb.)
        if self._prev_session_num is None:
            self._prev_session_num = session_num
        elif session_num != self._prev_session_num:
            self._prev_session_num = session_num
            self._inc_sources = {}
            self._driver_cache = {}
            with self.state.lock:
                self.state.prev_incidents = {}
            self.state.add_event(
                "system",
                f"Session gewechselt zu '{stype or session_num}' – "
                f"Incident-Zähler starten neu bei 0",
                session_time=session_time, session_num=session_num)

        # Live-Ergebnisliste: hierueber verteilt iRacing Incidents/Runden
        # der anderen Autos auch in offiziellen Sessions (gleiche Quelle
        # wie die Entries-Ansicht der iRacing-UI)
        results_map = {}
        if 0 <= session_num < len(sessions):
            for rp in (sessions[session_num].get("ResultsPositions") or []):
                ci = rp.get("CarIdx")
                if ci is not None:
                    results_map[ci] = rp

        time_remain = ir["SessionTimeRemain"]
        session_state = ir["SessionState"] or 0   # 4 = Rennen laeuft
        if time_remain is None or time_remain > 7 * 86400:
            time_remain = None  # unbegrenzt

        # Fokus-Check max. 1x pro Sekunde
        now = time.time()
        if now - getattr(self, "_focus_ts", 0) > 1.0:
            self._focus_ts = now
            self.state.sim_focus = sim_has_focus()

        drv_info = ir["DriverInfo"] or {}
        drivers_yaml = {d.get("CarIdx"): d
                        for d in drv_info.get("Drivers", [])
                        if not d.get("CarIsPaceCar")}

        pos = ir["CarIdxPosition"] or []
        laps = ir["CarIdxLap"] or []
        on_pit = ir["CarIdxOnPitRoad"] or []
        last_lt = ir["CarIdxLastLapTime"] or []
        best_lt = ir["CarIdxBestLapTime"] or []
        car_flags = ir["CarIdxSessionFlags"] or []
        dist_pct = ir["CarIdxLapDistPct"] or []
        surface = ir["CarIdxTrackSurface"] or []

        track_len_km = None
        try:
            tl = str(weekend.get("TrackLength", "")).lower().replace("km", "").strip()
            if tl:
                track_len_km = float(tl)
        except Exception:
            track_len_km = None

        with self.state.lock:
            self.state.session = {
                "track": (weekend.get("TrackDisplayName", "") + " " +
                          (weekend.get("TrackConfigName") or "")).strip(),
                "track_len_km": track_len_km,
                "session_type": stype,
                "session_num": session_num,
                "session_time": round(session_time, 1),
                "time_remain": round(time_remain, 1) if time_remain is not None else None,
                "laps_total": laps_total,
            }

        leader_lap = None
        new_drivers = {}
        for idx, d in drivers_yaml.items():
            if idx is None:
                continue
            p = pos[idx] if idx < len(pos) else 0
            lap = laps[idx] if idx < len(laps) else 0
            if p == 1:
                leader_lap = lap
            rp = results_map.get(idx) or {}
            # Incidents aus allen verfuegbaren Quellen einsammeln – welche
            # Quelle live aktualisiert wird, haengt von Sessiontyp und
            # Rolle (Fahrer/Spectator) ab. Deshalb werden alle getrennt
            # verfolgt statt nur das Maximum zu nehmen.
            inc_vals = {}
            for src, v in (("cur", d.get("CurDriverIncidentCount")),
                           ("team", d.get("TeamIncidentCount")),
                           ("res", rp.get("Incidents"))):
                try:
                    iv = int(v)
                except (TypeError, ValueError):
                    continue
                if iv >= 0:
                    inc_vals[src] = iv
            inc_raw = max(inc_vals.values()) if inc_vals else -1
            # Runden-Fallback aus der Ergebnisliste (Auto nicht auf Strecke)
            if lap is None or lap < 0:
                lc = rp.get("LapsComplete")
                if isinstance(lc, (int, float)) and lc >= 0:
                    lap = int(lc)
            if (not p or p <= 0) and rp.get("Position"):
                p = int(rp["Position"])
            # Rundenzeiten: Telemetrie liefert -1 wenn unbekannt (-1 ist in
            # Python "wahr" und hat frueher den Ergebnislisten-Fallback
            # blockiert -> alles zeigte "–")
            llt = last_lt[idx] if idx < len(last_lt) else 0
            if not llt or llt <= 0:
                llt = rp.get("LastTime") or 0
            blt = best_lt[idx] if idx < len(best_lt) else 0
            if not blt or blt <= 0:
                blt = rp.get("FastestTime") or 0
            # Letzter bekannter Stand als Netz: haelt Werte, wenn weder
            # Telemetrie noch Ergebnisliste noch etwas liefern
            cached = self._driver_cache.get(idx) or {}
            if not llt or llt <= 0:
                llt = cached.get("last_lap") or 0
            if not blt or blt <= 0:
                blt = cached.get("best_lap") or 0
            if inc_raw < 0 and cached.get("incidents") is not None:
                inc_raw = cached["incidents"]
            if (lap is None or lap < 0) and cached.get("lap") is not None:
                lap = cached["lap"]
            if (not p or p <= 0) and cached.get("position"):
                p = cached["position"]
            new_drivers[idx] = {
                "car_idx": idx,
                "number": str(d.get("CarNumber", "")).strip('"'),
                "name": d.get("UserName", "?"),
                "team": d.get("TeamName") or "",
                "irating": d.get("IRating"),
                "license": d.get("LicString", ""),
                "position": p if p and p > 0 else None,
                "lap": lap if (lap is not None and lap >= 0) else None,
                "dist_pct": round((dist_pct[idx] if idx < len(dist_pct) else 0) * 100, 1),
                "on_pit": bool(on_pit[idx]) if idx < len(on_pit) else False,
                "surf": surface[idx] if idx < len(surface) else -1,
                "last_lap": llt if llt and llt > 0 else 0,
                "best_lap": blt if blt and blt > 0 else 0,
                "incidents": inc_raw if inc_raw >= 0 else None,
                "_inc_vals": inc_vals,   # interne Quellwerte (nicht fuer UI)
                "flags": flags_to_names(car_flags[idx]) if idx < len(car_flags) else [],
            }

        # --- Ereignisse ableiten ---
        gflags = ir["SessionFlags"] or 0
        # Erster Durchlauf nach dem Verbinden: den vorgefundenen Flaggen-
        # stand nur als Basis uebernehmen. Frueher wurde er als "GESETZT"
        # gemeldet – inkl. Phantom-Zielflagge, die sofort einen (falschen)
        # Auto-Report ausgeloest hat.
        if not self._flags_baselined:
            self._flags_baselined = True
            self.state.prev_global_flags = gflags
            names = flags_to_names(gflags)
            if names:
                self.state.add_event(
                    "system",
                    f"Flaggenstand beim Verbinden: {', '.join(names)} "
                    f"(nur Basis, kein Ereignis)",
                    session_time=session_time, session_num=session_num)
        prev = self.state.prev_global_flags
        changed = gflags ^ prev
        for key, label in GLOBAL_FLAG_ORDER:
            mask = FLAG_BITS[key]
            if changed & mask:
                onoff = bool(gflags & mask)
                lvl = "alert" if key in ("red", "caution", "caution_waving") and onoff else "info"
                self.state.add_event(
                    "flag",
                    f"{label} {'GESETZT' if onoff else 'aufgehoben'}",
                    session_time=session_time, session_num=session_num,
                    lap=leader_lap, level=lvl)
                if key == "checkered" and onoff:
                    threading.Timer(20.0, safe_auto_report,
                                    args=("Zielflagge",)).start()
        self.state.prev_global_flags = gflags

        with self.state.lock:
            self.state.session["leader_lap"] = leader_lap

        for idx, drv in new_drivers.items():
            cf = car_flags[idx] if idx < len(car_flags) else 0
            pcf = self.state.prev_car_flags.get(idx, 0)
            if cf != pcf:
                for key, label in PER_CAR_FLAGS:
                    mask = FLAG_BITS[key]
                    if (cf ^ pcf) & mask and (cf & mask):
                        self.state.add_event(
                            "car_flag",
                            f"#{drv['number']} {drv['name']}: {label}",
                            car=drv["number"], session_time=session_time,
                            session_num=session_num, lap=drv["lap"],
                            level="warn")
                # Schwarze Flagge weg -> offene Strafe gilt als abgesessen
                if (pcf & FLAG_BITS["black"]) and not (cf & FLAG_BITS["black"]):
                    done = self.state.resolve_penalties(
                        drv["number"], "erledigt", session_time,
                        session_num, drv["lap"])
                    for p in done:
                        extra, lvl = "", "info"
                        if p.get("sg_watch") and p.get("target_s"):
                            got = float(p.get("progress_s") or 0)
                            tgt = float(p["target_s"])
                            extra = (f" – gemessene Standzeit in der Box: "
                                     f"{got:.0f}s von {tgt:.0f}s")
                            if got + 0.5 < tgt:
                                extra += (" ⚠ Standzeit NICHT voll erfüllt – "
                                          "vermutlich mit Boxenstopp/Service "
                                          "verrechnet, bitte prüfen")
                                lvl = "warn"
                        self.state.add_event(
                            "command",
                            f"Strafe erledigt: #{p['car']} {p['kind']} "
                            f"(vergeben Rd {p['given_lap'] or '?'}){extra}",
                            car=p["car"], session_time=session_time,
                            session_num=session_num, lap=drv["lap"],
                            level=lvl)
            self.state.prev_car_flags[idx] = cf

            inc = drv["incidents"]
            inc_vals = drv.pop("_inc_vals", {})
            srcs = self._inc_sources.get(idx)
            if srcs is None:
                # Erstes Mal gesehen: Basis setzen, evtl. Startstand melden
                self._inc_sources[idx] = dict(inc_vals)
                if inc is not None and inc > 0:
                    self.state.add_event(
                        "incident",
                        f"#{drv['number']} {drv['name']}: Startstand {inc}x "
                        f"Incidents (vor Tool-Verbindung aufgelaufen)",
                        car=drv["number"], session_time=session_time,
                        session_num=session_num, lap=drv["lap"])
            else:
                delta = 0
                for src, v in inc_vals.items():
                    pv = srcs.get(src)
                    if pv is None:
                        pass          # Quelle neu aufgetaucht: nur Basis setzen
                    elif v < pv:
                        pass          # Zaehler-Reset (neue Session/Fahrerwechsel)
                    elif v - pv > delta:
                        delta = v - pv
                    srcs[src] = v
                if delta > 0:
                    self.state.add_event(
                        "incident",
                        f"#{drv['number']} {drv['name']}: +{delta}x Incident "
                        f"(gesamt {inc if inc is not None else '?'})",
                        car=drv["number"], session_time=session_time,
                        session_num=session_num, lap=drv["lap"], level="warn")
            self.state.prev_incidents[idx] = inc

            # Live-Abflugerkennung (geht ohne Admin, in jeder Session):
            # TrackSurface: -1 nicht in der Welt, 0 off track, 1 Pit-Stall,
            # 2 Boxeneinfahrt, 3 auf der Strecke
            surf = surface[idx] if idx < len(surface) else -1
            psurf = self._prev_surface.get(idx, -1)
            if psurf == 3 and surf == 0:
                last = self._offtrack_cooldown.get(idx, -999)
                if session_time - last > 8:
                    self._offtrack_cooldown[idx] = session_time
                    self.state.add_event(
                        "offtrack",
                        f"#{drv['number']} {drv['name']}: Abflug / Off-Track",
                        car=drv["number"], session_time=session_time,
                        session_num=session_num, lap=drv["lap"],
                        level="warn")
            self._prev_surface[idx] = surf

            pit = drv["on_pit"]
            # Standzeit in der eigenen Box mitzaehlen (fuer Stop&Go-Kontrolle
            # und Transparenz im Log)
            if surf == 1:
                self._stall_time[idx] = (self._stall_time.get(idx, 0.0) +
                                         1.0 / max(1, CONFIG.get("poll_hz", 4)))
            ppit = self.state.prev_pit.get(idx)
            if ppit is not None and pit != ppit:
                extra = ""
                if not pit:
                    st_box = self._stall_time.pop(idx, 0.0)
                    if st_box >= 1.0:
                        extra = f" (Standzeit in Box: {st_box:.0f}s)"
                self.state.add_event(
                    "pit",
                    f"#{drv['number']} {drv['name']}: "
                    f"{'Box rein' if pit else 'Box raus'}{extra}",
                    car=drv["number"], session_time=session_time,
                    session_num=session_num, lap=drv["lap"])
            self.state.prev_pit[idx] = pit

        # Abgeleitete Situationen: Blauflaggen + stehende Autos.
        # iRacing verteilt blaue Flaggen anderer Autos NICHT per Telemetrie
        # (nur Schwarz/Meatball/DQ kommen durch) und lokale Gelbphasen an
        # Rundkursen stehen nicht in SessionFlags. Beides wird deshalb –
        # wie in iRaceControl – selbst aus Position/Abstand berechnet.
        try:
            self._derive_situations(new_drivers, surface, session_state,
                                    session_time, session_num)
        except Exception as e:
            self.state.add_event("system", f"Ableitungs-Fehler: {e}",
                                 level="warn")

        try:
            self.last_debug = {
                "SessionState": ir["SessionState"],
                "SessionType": stype,
                "SessionNum": session_num,
                "SessionTime": round(session_time, 1),
                "PlayerCarIdx": ir["PlayerCarIdx"],
                "AnzahlFahrerYAML": len(drivers_yaml),
                "CarIdxLap_0bis9": list(laps[:10]) if laps else [],
                "CarIdxPosition_0bis9": list(pos[:10]) if pos else [],
                "CarIdxLapDistPct_0bis9": [round(x, 3) for x in dist_pct[:10]] if dist_pct else [],
                "CarIdxLastLapTime_0bis9": [round(x, 2) for x in last_lt[:10]] if last_lt else [],
                "CarIdxOnPitRoad_0bis9": list(on_pit[:10]) if on_pit else [],
                "ResultsPositions_Anzahl": len(results_map),
                "ResultsPositions_Beispiele": [
                    {k: rp.get(k) for k in
                     ("CarIdx", "Position", "Incidents", "LapsComplete",
                      "FastestTime", "LastTime")}
                    for rp in list(results_map.values())[:4]],
                "DriverInfo_IncidentFelder": [
                    {"CarIdx": i,
                     "Nr": str(dd.get("CarNumber", "")).strip('"'),
                     "CurDriverIncidentCount": dd.get("CurDriverIncidentCount"),
                     "TeamIncidentCount": dd.get("TeamIncidentCount"),
                     "ResultsIncidents": (results_map.get(i) or {}).get("Incidents"),
                     "ToolQuellen": self._inc_sources.get(i)}
                    for i, dd in list(drivers_yaml.items())[:8]],
            }
        except Exception as e:
            self.last_debug = {"fehler": str(e)}

        # Fahrer, die den Server verlassen haben, bleiben mit ihrem letzten
        # Stand als "OUT" im Grid stehen (Rundenzeiten, Incidents, Position)
        for idx, cached in self._driver_cache.items():
            if idx in new_drivers:
                continue
            gone = dict(cached)
            gone["left"] = True
            gone["on_pit"] = False
            gone["flags"] = []
            new_drivers[idx] = gone
            if not cached.get("_left_logged"):
                cached["_left_logged"] = True
                self.state.add_event(
                    "system",
                    f"#{gone.get('number', '?')} {gone.get('name', '?')} "
                    f"hat die Session verlassen",
                    car=gone.get("number"), session_time=session_time,
                    session_num=session_num, lap=gone.get("lap"))
        for idx, drv in new_drivers.items():
            if not drv.get("left"):
                c = {k: v for k, v in drv.items() if k != "_inc_vals"}
                c["_left_logged"] = False
                self._driver_cache[idx] = c

        with self.state.lock:
            self.state.drivers = new_drivers
        process_timed_penalties(self.state, session_time, session_num,
                                1.0 / max(1, CONFIG.get("poll_hz", 4)))
        self.state.dirty.set()

    def _derive_situations(self, drivers, surface, session_state,
                           session_time, session_num):
        """Blauflaggen (Ueberrundung steht an) und stehende Autos auf der
        Strecke (lokale Gelbphase) selbst berechnen – nur waehrend das
        Rennen laeuft (SessionState 4)."""
        gap_pct = float(CONFIG.get("blue_flag_gap_pct", 1.2))
        cd_blue = float(CONFIG.get("blue_flag_cooldown_s", 45))
        min_stop = float(CONFIG.get("stopped_min_s", 5))
        cd_stop = float(CONFIG.get("stopped_cooldown_s", 120))

        # --- stehende Autos (in Rennen UND Quali/Practice sinnvoll) ---
        for idx, d in drivers.items():
            if d.get("left"):
                continue
            surf = surface[idx] if idx < len(surface) else -1
            pct = float(d.get("dist_pct") or 0.0)
            rec = self._stopped.get(idx)
            # 0.02 %/Tick entspricht grob Schrittgeschwindigkeit
            moving = rec is None or abs(pct - rec["pct"]) > 0.02
            if surf != 3 or d.get("on_pit") or moving:
                self._stopped[idx] = {"pct": pct, "since": session_time,
                                      "warned": (rec or {}).get("warned", -1e9)}
                continue
            rec["pct"] = pct
            if (session_time - rec["since"] >= min_stop and
                    session_time - rec["warned"] >= cd_stop):
                rec["warned"] = session_time
                self.state.add_event(
                    "stopped",
                    f"#{d['number']} {d['name']}: steht auf der Strecke "
                    f"(bei {pct:.1f}% der Runde) – lokale Gelbphase",
                    car=d["number"], session_time=session_time,
                    session_num=session_num, lap=d.get("lap"), level="warn")

        # --- Blauflaggen: nur im laufenden Rennen ---
        if session_state != 4:
            return
        cars = []
        for idx, d in drivers.items():
            if d.get("left") or d.get("on_pit") or d.get("lap") is None:
                continue
            surf = surface[idx] if idx < len(surface) else -1
            if surf != 3:
                continue
            pct = float(d.get("dist_pct") or 0.0)
            cars.append((idx, d, d["lap"] + pct / 100.0, pct))
        for ai, ad, atot, apct in cars:
            for bi, bd, btot, bpct in cars:
                if bi == ai:
                    continue
                # B liegt (fast) eine Runde oder mehr vorn ...
                if btot - atot < 0.9 or (bd["lap"] - ad["lap"]) < 1:
                    continue
                # ... und sitzt auf der Strecke dicht hinter A
                rel = (apct - bpct) % 100.0
                if rel > gap_pct:
                    continue
                if "blue" not in ad["flags"]:
                    ad["flags"].append("blue")
                if session_time - self._blue_cooldown.get(ai, -1e9) >= cd_blue:
                    self._blue_cooldown[ai] = session_time
                    self.state.add_event(
                        "car_flag",
                        f"#{ad['number']} {ad['name']}: Blaue Flagge – "
                        f"#{bd['number']} {bd['name']} setzt zur "
                        f"Überrundung an",
                        car=ad["number"], session_time=session_time,
                        session_num=session_num, lap=ad.get("lap"))
                break

    # ---- Befehle Richtung Sim ----
    def send_chat(self, text):
        """Holt das iRacing-Fenster in den Vordergrund, verifiziert das,
        und tippt erst dann. Wird niemals in ein fremdes Fenster getippt."""
        if not (self.ir and self.ir.is_connected):
            return False, "Nicht mit iRacing verbunden"
        if not HAS_KEYBOARD:
            return False, "Python-Paket 'keyboard' fehlt"
        with self.cmd_lock:
            prev_hwnd = None
            try:
                import ctypes
                prev_hwnd = ctypes.windll.user32.GetForegroundWindow()
            except Exception:
                pass
            if not focus_sim_window():
                return False, ("iRacing-Fenster nicht gefunden oder konnte "
                               "nicht in den Vordergrund geholt werden - "
                               "Befehl NICHT gesendet")
            try:
                # Evtl. offen haengenden Chat erst schliessen, dann frisch oeffnen
                self.ir.chat_command(irsdk.ChatCommandMode.cancel)
                time.sleep(0.08)
                self.ir.chat_command(irsdk.ChatCommandMode.begin_chat)
                time.sleep(CONFIG.get("type_delay_ms", 40) / 1000.0)
                if sim_has_focus() is not True:
                    self.ir.chat_command(irsdk.ChatCommandMode.cancel)
                    return False, ("Fokus während des Sendens verloren - "
                                   "Befehl abgebrochen")
                keyboard.write(text, delay=0.01)
                keyboard.send("enter")
                # Fokus zurueck zum vorherigen Fenster (Browser/Tool)
                if CONFIG.get("return_focus", True) and prev_hwnd:
                    time.sleep(0.15)
                    focus_hwnd(prev_hwnd)
                return True, None
            except Exception as e:
                try:
                    self.ir.chat_command(irsdk.ChatCommandMode.cancel)
                except Exception:
                    pass
                return False, str(e)

    def find_birdseye_group(self):
        """Kameragruppe mit Vogelperspektive suchen (Blimp/Chopper)."""
        want = str(CONFIG.get("photo_camera_group", "") or "").strip().lower()
        try:
            groups = (self.ir["CameraInfo"] or {}).get("Groups", []) or []
        except Exception:
            groups = []
        # 1. explizit konfigurierte Gruppe, 2. Blimp, 3. Chopper
        for target in ([want] if want else []) + ["blimp", "chopper"]:
            for g in groups:
                if target and target in str(g.get("GroupName", "")).lower():
                    return int(g.get("GroupNum", 0)), g.get("GroupName", "?")
        return None, None

    def zone_photo(self, car):
        """Kamera in Vogelperspektive auf das Auto am Strafpunkt schalten
        und ein Beweisfoto des iRacing-Fensters speichern."""
        if not (self.ir and self.ir.is_connected):
            return False, "Nicht mit iRacing verbunden", None
        try:
            # aktuelle Kamera merken, um sie danach zurueckzuschalten
            prev = (self.ir["CamGroupNumber"], self.ir["CamCarIdx"])
        except Exception:
            prev = (None, None)
        grp, gname = self.find_birdseye_group()
        try:
            if grp is not None:
                self.ir.cam_switch_num(str(car), grp)
            else:
                self.ir.cam_switch_num(str(car))
                gname = "aktuelle Kamera (keine Blimp/Chopper-Gruppe gefunden)"
        except Exception as e:
            return False, f"Kamerawechsel fehlgeschlagen: {e}", None
        time.sleep(max(0.3, float(CONFIG.get("photo_delay_s", 1.2))))
        PHOTOS_DIR.mkdir(exist_ok=True)
        with self.state.lock:
            track = (self.state.session.get("track") or "strecke")
        safe_track = re.sub(r"[^A-Za-z0-9_-]+", "-", track)[:40]
        fname = (f"strafpunkt-{safe_track}-"
                 f"{datetime.now().strftime('%Y%m%d-%H%M%S')}.png")
        ok, err = screenshot_sim_window(PHOTOS_DIR / fname)
        # Kamera zurueck auf den vorherigen Stand
        try:
            if prev[0] is not None and prev[1] is not None and prev[1] >= 0:
                with self.state.lock:
                    pd = self.state.drivers.get(prev[1]) or {}
                if pd.get("number"):
                    self.ir.cam_switch_num(str(pd["number"]), int(prev[0]))
        except Exception:
            pass
        if not ok:
            return False, err, None
        return True, gname, fname

    def replay_jump(self, session_num, session_time, car=None):
        if not (self.ir and self.ir.is_connected):
            return False, "Nicht mit iRacing verbunden"
        try:
            self.ir.replay_search_session_time(
                int(session_num), int(float(session_time) * 1000))
            try:
                if car:
                    # Kamera auf das betroffene Auto schalten
                    self.ir.cam_switch_num(str(car))
                self.ir.replay_set_play_speed(1)
            except Exception:
                pass
            return True, None
        except Exception as e:
            return False, str(e)


# ------------------------------------------------------------ sim client ----

SIM_NAMES = [
    "Max Schneider", "Leon Weber", "Jonas Fuchs", "Tim Wagner",
    "Felix Braun", "Nico Keller", "Paul Richter", "Luca Hoffmann",
    "Erik Sommer", "Jan Berger", "Tom Winter", "Ben Krause",
]

class SimClient(threading.Thread):
    """Fake-Daten zum Testen der Oberflaeche ohne iRacing."""

    def __init__(self, state: RaceState):
        super().__init__(daemon=True)
        self.state = state
        self.stop_flag = threading.Event()
        self.t0 = time.time()
        self.gflags = FLAG_BITS["green"]
        self.cars = []
        for i, name in enumerate(SIM_NAMES):
            self.cars.append({
                "car_idx": i, "number": str(i + 11), "name": name,
                "team": "SPR", "irating": random.randint(1200, 4200),
                "license": random.choice(["A 3.44", "B 2.87", "C 3.12"]),
                "position": i + 1, "lap": 1, "dist_pct": random.random() * 100,
                "on_pit": False, "last_lap": 0, "best_lap": 0,
                "incidents": 0, "flags": [], "pace": random.uniform(95, 99),
            })

    def run(self):
        with self.state.lock:
            self.state.connected = True
            self.state.mode = "sim"
        self.state.add_event(
            "system", "SIMULATIONSMODUS aktiv (Fake-Daten, kein iRacing)")
        last_lap_shuffle = 0
        while not self.stop_flag.is_set():
            st = time.time() - self.t0
            for c in self.cars:
                if not c["on_pit"]:
                    c["dist_pct"] += random.uniform(0.8, 1.4)
                if c["dist_pct"] >= 100:
                    c["dist_pct"] -= 100
                    c["lap"] += 1
                    lt = c["pace"] + random.uniform(-0.4, 0.9)
                    c["last_lap"] = lt
                    if not c["best_lap"] or lt < c["best_lap"]:
                        c["best_lap"] = lt
                if random.random() < 0.004:
                    add = random.choice([1, 2, 4])
                    c["incidents"] += add
                    self.state.add_event(
                        "incident",
                        f"#{c['number']} {c['name']}: +{add}x Incident "
                        f"(gesamt {c['incidents']})",
                        car=c["number"], session_time=st, lap=c["lap"],
                        level="warn")
                if random.random() < 0.002:
                    self.state.add_event(
                        "offtrack",
                        f"#{c['number']} {c['name']}: Abflug / Off-Track",
                        car=c["number"], session_time=st, lap=c["lap"],
                        level="warn")
                if random.random() < 0.001:
                    self.state.add_event(
                        "car_flag",
                        f"#{c['number']} {c['name']}: Meatball (Reparatur)",
                        car=c["number"], session_time=st, lap=c["lap"],
                        level="warn")
                if random.random() < 0.003:
                    c["on_pit"] = not c["on_pit"]
                    self.state.add_event(
                        "pit",
                        f"#{c['number']} {c['name']}: "
                        f"{'Box rein' if c['on_pit'] else 'Box raus'}",
                        car=c["number"], session_time=st, lap=c["lap"])
            if time.time() - last_lap_shuffle > 6:
                last_lap_shuffle = time.time()
                order = sorted(self.cars,
                               key=lambda c: (-c["lap"], -c["dist_pct"]))
                for p, c in enumerate(order):
                    c["position"] = p + 1
            if random.random() < 0.002:
                on = not bool(self.gflags & FLAG_BITS["caution"])
                self.gflags ^= FLAG_BITS["caution"]
                self.state.add_event(
                    "flag",
                    f"Full Course Yellow {'GESETZT' if on else 'aufgehoben'}",
                    session_time=st, level="alert" if on else "info")
            # [SIM] offene Strafen nach ~20s automatisch "absitzen"
            for p in list(self.state.penalties):
                if p["status"] == "offen" and st - p["given_time"] > 20:
                    car = next((c for c in self.cars
                                if c["number"] == p["car"]), None)
                    done = self.state.resolve_penalties(
                        p["car"], "erledigt", st, 0,
                        car["lap"] if car else None)
                    for q in done:
                        self.state.add_event(
                            "command",
                            f"Strafe erledigt: #{q['car']} {q['kind']} "
                            f"(vergeben Rd {q['given_lap'] or '?'})",
                            car=q["car"], session_time=st,
                            lap=car["lap"] if car else None)
            process_timed_penalties(self.state, st, 0, 0.5)
            with self.state.lock:
                self.state.session = {
                    "track": "Hockenheimring GP (SIM)",
                    "track_len_km": 4.57,
                    "session_type": "Race", "session_num": 0,
                    "session_time": round(st, 1),
                    "time_remain": max(0, round(2700 - st, 1)),
                    "laps_total": 30,
                    "leader_lap": max(c["lap"] for c in self.cars),
                }
                self.state.sim_focus = True
                self.state.drivers = {
                    c["car_idx"]: {k: v for k, v in c.items() if k != "pace"}
                    for c in self.cars
                }
            self.state.dirty.set()
            time.sleep(0.5)

    def send_chat(self, text):
        self.state.add_event("command", f"[SIM] Befehl getippt: {text}")
        return True, None

    def replay_jump(self, session_num, session_time, car=None):
        self.state.add_event(
            "command",
            f"[SIM] Replay-Sprung zu t={session_time}s"
            + (f" (Kamera auf #{car})" if car else ""))
        return True, None


# ---------------------------------------------------------------- server ----

from contextlib import asynccontextmanager


@asynccontextmanager
async def _lifespan(app_):
    asyncio.get_event_loop().create_task(broadcaster())
    yield


app = FastAPI(title="Snail Pace Racing Racecontrol", lifespan=_lifespan)
CLIENT: object = None
RELAY: object = None            # Remote-Bridge (relay_bridge.py), optional
WS_CLIENTS: set = set()
_LAST_CMD = {"text": "", "ts": 0.0}
CMD_COOLDOWN_S = 2.0


@app.get("/")
async def index():
    return FileResponse(os.path.join(BASE_DIR, "static", "index.html"))


@app.get("/api/state")
async def api_state():
    return JSONResponse(STATE.snapshot())


@app.post("/api/command")
async def api_command(payload: dict):
    if not authed():
        return deny()
    action = payload.get("action", "")
    tpl = CONFIG["commands"].get(action)
    if not tpl:
        return JSONResponse({"ok": False, "error": f"Unbekannte Aktion: {action}"},
                            status_code=400)

    # Stop&Go: iRacing addiert einen festen Aufschlag -> vorher abziehen,
    # damit ingame genau die gewuenschte Zeit steht
    sg_wanted = None
    if action == "black_time":
        try:
            sg_wanted = max(1, int(float(payload.get("time", 0))))
            off = int(CONFIG.get("stopgo_offset_s", 0))
            payload["time"] = str(max(1, sg_wanted - off))
        except Exception:
            sg_wanted = None

    try:
        text = tpl.format(car=payload.get("car", ""),
                          time=payload.get("time", ""),
                          text=payload.get("text", ""))
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"Template-Fehler: {e}"},
                            status_code=400)

    # Schutz gegen Doppel-/Dauerfeuer: identischer Befehl innerhalb von 2s
    now = time.time()
    if text == _LAST_CMD["text"] and now - _LAST_CMD["ts"] < CMD_COOLDOWN_S:
        return JSONResponse({"ok": False,
                             "error": "Doppelter Befehl ignoriert (Schutz)"})
    _LAST_CMD["text"] = text
    _LAST_CMD["ts"] = now

    ok, err = CLIENT.send_chat(text)
    lap = None
    car_no = str(payload.get("car", "") or "")
    reason = str(payload.get("reason", "") or "").strip()[:100]
    with STATE.lock:
        for d in STATE.drivers.values():
            if d.get("number") == car_no:
                lap = d.get("lap")
                break
    STATE.add_event(
        "command",
        f"Race Control: {text}" +
        (f"  [Grund: {reason}]" if reason else "") +
        ("" if ok else f"  [FEHLER: {err}]"),
        car=car_no or None,
        session_time=STATE.session.get("session_time", 0),
        session_num=STATE.session.get("session_num", 0),
        lap=lap, level="info" if ok else "warn")

    # Grund als Chat-Nachricht hinterherschicken, damit der Fahrer ihn
    # sofort sieht (nur bei Strafaktionen mit ausgewaehltem Auto)
    PENALTY_ACTIONS = {"black_dt": "Drive-Through",
                       "black_time": "Stop&Go",
                       "dq": "Disqualifikation",
                       "remove": "Remove",
                       "eol": "End of Line"}
    if ok and reason and car_no and action in PENALTY_ACTIONS:
        try:
            note = CONFIG["commands"]["msg_car"].format(
                car=car_no,
                text=f"RACE CONTROL: {PENALTY_ACTIONS[action]} - Grund: {reason}",
                time="")
            CLIENT.send_chat(note)
        except Exception:
            pass

    # Strafen-Tracking
    if ok:
        stime = STATE.session.get("session_time", 0)
        snum = STATE.session.get("session_num", 0)
        name = ""
        with STATE.lock:
            for d in STATE.drivers.values():
                if d.get("number") == car_no:
                    name = d.get("name", "")
                    break
        if action == "black_dt":
            p = STATE.add_penalty(car_no, name, "Drive-Through",
                                  stime, snum, lap)
            if reason:
                with STATE.lock:
                    p["reason"] = reason
        elif action == "black_time":
            p = STATE.add_penalty(car_no, name,
                                  f"Stop&Go {sg_wanted or payload.get('time', '?')}s",
                                  stime, snum, lap)
            with STATE.lock:
                if reason:
                    p["reason"] = reason
                if sg_wanted:
                    p["sg_watch"] = True
                    p["target_s"] = float(sg_wanted)
                    p["progress_s"] = 0.0
                    p["stand_ok"] = False
        elif action == "clear":
            STATE.resolve_penalties(car_no, "gelöscht", stime, snum, lap)
        elif action == "msg_car":
            STATE.add_message(car_no, name, payload.get("text", ""),
                              stime, snum, lap)
        elif action == "clear_all":
            with STATE.lock:
                cars = {p["car"] for p in STATE.penalties
                        if p["status"] == "offen"}
            for c in cars:
                STATE.resolve_penalties(c, "gelöscht", stime, snum, lap)
    return JSONResponse({"ok": ok, "error": err, "sent": text})


@app.post("/api/replay")
async def api_replay(payload: dict):
    back = float(CONFIG.get("replay_backoff_s", 8))
    t = max(0.0, float(payload.get("session_time", 0)) - back)
    ok, err = CLIENT.replay_jump(payload.get("session_num", 0), t,
                                 payload.get("car") or None)
    return JSONResponse({"ok": ok, "error": err, "jumped_to": t})


def process_timed_penalties(state, session_time, session_num, interval):
    """Ueberwacht offene Zeitstrafen: steht das Auto in der Strafzone
    (bzw. Boxengasse, falls keine Zone definiert), laeuft die Zeit."""
    with state.lock:
        track = state.session.get("track") or ""
        track_len_km = state.session.get("track_len_km")
        pens = [p for p in state.penalties
                if p["status"] == "offen" and
                (p.get("timed") or p.get("sg_watch"))]
        drivers = {d["number"]: dict(d) for d in state.drivers.values()}
    if not pens:
        return
    zone = ZONES.get(track)
    # Bewegungs-Schwelle von Metern in Runden-% umrechnen
    move_m = float(CONFIG.get("still_move_m", 1.0))
    if track_len_km:
        move_thr = move_m / (track_len_km * 1000.0) * 100.0
    else:
        move_thr = 0.006
    win = float(CONFIG.get("still_window_s", 1.0))
    arm = float(CONFIG.get("still_arm_s", 1.5))
    for p in pens:
        d = drivers.get(p["car"])
        if not d or d.get("left"):
            continue
        pct = float(d.get("dist_pct") or 0.0)
        # Positions-Historie: Stillstand wird ueber ein ZEITFENSTER geprueft,
        # nicht von Tick zu Tick. Grund: iRacing aktualisiert die Position
        # entfernter Autos nur unregelmaessig - zwischen zwei Updates sieht
        # ein FAHRENDES Auto sonst faelschlich "stehend" aus und die Uhr
        # lief beim fahrenden Auto mit.
        hist = p.setdefault("_hist", [])
        hist.append([round(float(session_time), 2), pct])
        cutoff = float(session_time) - max(win * 3, 3.0)
        while hist and hist[0][0] < cutoff:
            hist.pop(0)
        recent = [h for h in hist if float(session_time) - h[0] <= win]
        span_ok = (len(recent) >= 3 and
                   float(session_time) - recent[0][0] >= win * 0.7)
        moved = (max(h[1] for h in recent) - min(h[1] for h in recent)
                 if span_ok else 999.0)
        if span_ok and moved <= move_thr:
            if p.get("_still_since") is None:
                p["_still_since"] = float(session_time)
            stationary = (float(session_time) - p["_still_since"]) >= arm
        else:
            p["_still_since"] = None
            stationary = False
        surf = d.get("surf", -1)          # 1 = eigene Box, 2 = Fast Lane
        if p.get("sg_watch"):
            # Stop&Go: nur ECHTER STILLSTAND in der EIGENEN BOX zaehlt.
            # Einfahren/Rollen in der Boxengasse laesst die Uhr NICHT laufen.
            in_area = surf == 1
            ort = "eigene Box (Stop&Go)"
        elif zone:
            center = float(zone.get("center", 0))
            if "back" in zone:
                # kompakte Zone: Bereich HINTER der Markierung + kleine
                # Toleranz davor (Ueberschiessen). Gilt ueber die gesamte
                # Streckenbreite - seitliche Position ist nicht messbar.
                behind = (center - pct) % 100.0
                ahead = (pct - center) % 100.0
                in_area = (behind <= float(zone.get("back", 0.2)) or
                           ahead <= float(zone.get("fwd", 0.05)))
            else:
                # alte symmetrische Zone (±width) weiter unterstuetzen
                diff = abs(pct - center)
                diff = min(diff, 100 - diff)
                in_area = diff <= float(zone.get("width", 1.5))
            ort = "Strafzone"
        else:
            mode = str(CONFIG.get("pit_penalty_where", "any")).lower()
            if mode == "stall":
                in_area = surf == 1
            elif mode == "lane":
                in_area = bool(d.get("on_pit")) and surf != 1
            else:
                in_area = bool(d.get("on_pit"))
            ort = "eigene Box" if surf == 1 else "Boxengasse (Fast Lane)"
        stand_ok_now = False
        with state.lock:
            if stationary and in_area:
                p["progress_s"] = round(p.get("progress_s", 0) + interval, 2)
                if p.get("sg_watch"):
                    # erledigt wird ein Stop&Go erst, wenn iRacing die
                    # schwarze Flagge zuruecknimmt - hier nur die reine
                    # Standzeit messen und das Erreichen protokollieren
                    done = False
                    if (not p.get("stand_ok") and
                            p["progress_s"] >= p.get("target_s", 9e9)):
                        p["stand_ok"] = True
                        stand_ok_now = True
                else:
                    done = p["progress_s"] >= p.get("target_s", 9e9)
                if done:
                    p["status"] = "erledigt"
                    p["done_time"] = round(float(session_time), 2)
                    p["done_num"] = int(session_num)
                    p["done_lap"] = d.get("lap")
                    p["done_clock"] = datetime.now().strftime("%H:%M:%S")
                    p["done_where"] = ort
            else:
                done = False
        if stand_ok_now:
            state.add_event(
                "command",
                f"Stop&Go-Standzeit erfüllt: #{p['car']} stand "
                f"{p.get('target_s', 0):.0f}s in der eigenen Box",
                car=p["car"], session_time=session_time,
                session_num=session_num, lap=d.get("lap"))
        if done:
            state.add_event(
                "command",
                f"Zeitstrafe abgesessen: #{p['car']} {p['kind']} – in {ort}",
                car=p["car"], session_time=session_time,
                session_num=session_num, lap=d.get("lap"))
    state.dirty.set()


def safe_auto_report(reason=""):
    """Report speichern, wenn genug Events da sind (max. 1x pro Minute)."""
    try:
        if len(STATE.events) < 5:
            return None
        if time.time() - STATE.last_report_time < 60:
            return STATE.last_report_path
        from report import build_report
        path = build_report(STATE, LOG_DIR)
        STATE.last_report_path = os.path.basename(path)
        STATE.last_report_time = time.time()
        STATE.add_event("system",
                        f"Race-Report gespeichert{(' (' + reason + ')') if reason else ''}: "
                        f"logs/{os.path.basename(path)}")
        return path
    except Exception as e:
        STATE.add_event("system", f"Report-Fehler: {e}", level="warn")
        return None


@app.post("/api/report")
async def api_report():
    if not authed():
        return deny()
    try:
        from report import build_report
        path = build_report(STATE, LOG_DIR)
        STATE.last_report_path = os.path.basename(path)
        STATE.last_report_time = time.time()
        STATE.add_event("system",
                        f"Race-Report gespeichert: logs/{os.path.basename(path)}")
        return JSONResponse({"ok": True, "file": os.path.basename(path)})
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


AUTH_STATE = {"ok": False, "name": None}


def auth_required():
    a = CONFIG.get("auth", {}) or {}
    return bool(a.get("enabled")) and bool(a.get("worker_url"))


def authed():
    return (not auth_required()) or AUTH_STATE["ok"]


def deny():
    return JSONResponse({"ok": False, "error": "Nicht angemeldet"},
                        status_code=401)


@app.get("/api/debug")
async def api_debug():
    dbg = getattr(CLIENT, "last_debug", None)
    return JSONResponse({
        "modus": "live" if isinstance(CLIENT, LiveClient) else "sim",
        "verbunden": STATE.connected,
        "rohdaten": dbg or "noch keine Daten - ist eine Session aktiv?",
    })


@app.get("/api/auth_status")
async def api_auth_status():
    a = CONFIG.get("auth", {}) or {}
    return JSONResponse({
        "required": auth_required(),
        "ok": authed(),
        "name": AUTH_STATE["name"],
        "login_url": (a.get("worker_url", "").rstrip("/") + "/login")
                     if a.get("worker_url") else None,
    })


@app.post("/api/auth_login")
async def api_auth_login(payload: dict):
    token = payload.get("token", "")
    a = CONFIG.get("auth", {}) or {}
    if not (token and a.get("worker_url")):
        return JSONResponse({"ok": False, "error": "Kein Token/Worker"})
    try:
        import urllib.request
        import urllib.error
        req = urllib.request.Request(
            a["worker_url"].rstrip("/") + "/verify",
            data=json.dumps({"token": token}).encode(),
            headers={"Content-Type": "application/json",
                     "User-Agent": "Mozilla/5.0 (SPR-Racecontrol)"},
            method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                res = json.loads(r.read().decode())
        except urllib.error.HTTPError as he:
            detail = ""
            try:
                detail = he.read().decode()[:200]
            except Exception:
                pass
            return JSONResponse({"ok": False,
                                 "error": f"Worker antwortet {he.code}: {detail or he.reason}"})
        if res.get("ok"):
            AUTH_STATE["ok"] = True
            AUTH_STATE["name"] = res.get("name")
            STATE.add_event("system",
                            f"Discord-Login: {res.get('name', '?')} angemeldet")
            return JSONResponse({"ok": True, "name": res.get("name")})
        return JSONResponse({"ok": False,
                             "error": res.get("error", "Abgelehnt")})
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)})


@app.get("/auth")
async def auth_page():
    from fastapi.responses import HTMLResponse
    return HTMLResponse("""<html><body style="background:#0b0e13;color:#e8edf5;
font-family:sans-serif;display:flex;height:100vh;align-items:center;
justify-content:center"><div id=m>Anmeldung wird geprüft …</div>
<script>
const t = (location.hash||"").replace("#token=","");
fetch("/api/auth_login",{method:"POST",headers:{"Content-Type":"application/json"},
body:JSON.stringify({token:t})}).then(r=>r.json()).then(r=>{
  if(r.ok){ location.href="/"; }
  else{ document.getElementById("m").textContent="Anmeldung abgelehnt: "+(r.error||"?"); }
});
</script></body></html>""")


@app.post("/api/zone_set")
async def api_zone_set(payload: dict):
    if not authed():
        return deny()
    car = str(payload.get("car", "") or "")
    with STATE.lock:
        track = STATE.session.get("track") or ""
        d = next((x for x in STATE.drivers.values()
                  if x.get("number") == car), None)
    if not track:
        return JSONResponse({"ok": False, "error": "Keine Session aktiv"})
    if not d:
        return JSONResponse({"ok": False,
                             "error": "Fahrer nicht gefunden - im Grid auswählen"})
    # iRacing liefert -1 (= -100%), wenn das Auto gerade keine gueltige
    # Streckenposition hat (nicht im Auto, OUT, Sessionumbau). Ohne diese
    # Pruefung wurde eine unbrauchbare Zone "bei -100%" gespeichert.
    raw_pct = float(d.get("dist_pct") or 0)
    if d.get("left") or raw_pct < 0 or raw_pct > 100:
        return JSONResponse({"ok": False, "error":
                             f"#{car} hat gerade keine gültige Streckenposition "
                             f"(muss dafür auf der Strecke fahren)"})
    with STATE.lock:
        track_len_km = STATE.session.get("track_len_km")
    back_m = max(2.0, float(CONFIG.get("zone_back_m", 10)))
    fwd_m = max(0.0, float(CONFIG.get("zone_fwd_m", 2)))
    if track_len_km:
        tl = track_len_km * 1000.0
        back_pct = round(back_m / tl * 100.0, 4)
        fwd_pct = round(fwd_m / tl * 100.0, 4)
        desc = (f"{int(back_m)} m dahinter (≈2 Autolängen) "
                f"+ {int(fwd_m)} m Toleranz davor")
    else:
        # Streckenlaenge unbekannt: konservativer Prozent-Fallback
        back_pct, fwd_pct = 0.2, 0.05
        desc = f"{back_pct}% dahinter + {fwd_pct}% davor"
    ZONES[track] = {"center": round(raw_pct, 3),
                    "back": back_pct, "fwd": fwd_pct,
                    "back_m": int(back_m) if track_len_km else None,
                    "fwd_m": int(fwd_m) if track_len_km else None}
    save_zones()
    STATE.add_event("system",
                    f"Strafzone für '{track}' dauerhaft gespeichert: "
                    f"Markierung bei {ZONES[track]['center']}% der Runde, "
                    f"{desc} (Position von #{car}; Zone gilt über die "
                    f"gesamte Streckenbreite)")
    STATE.dirty.set()
    return JSONResponse({"ok": True, "zone": ZONES[track]})


@app.post("/api/zone_photo")
async def api_zone_photo(payload: dict):
    """Kamera in Vogelperspektive auf das Auto am Strafpunkt schalten und
    ein Beweisfoto speichern (nur Live-Modus)."""
    if not authed():
        return deny()
    car = str(payload.get("car", "") or "")
    if not car:
        return JSONResponse({"ok": False, "error": "Kein Auto angegeben"})
    if not isinstance(CLIENT, LiveClient):
        return JSONResponse({"ok": False,
                             "error": "Zonen-Foto geht nur im Live-Modus"})
    ok, info, fname = await asyncio.to_thread(CLIENT.zone_photo, car)
    if not ok:
        return JSONResponse({"ok": False, "error": info})
    with STATE.lock:
        stime = STATE.session.get("session_time", 0)
        snum = STATE.session.get("session_num", 0)
    STATE.add_event("system",
                    f"Strafpunkt-Foto gespeichert: /photos/{fname} "
                    f"(Vogelperspektive '{info}' auf #{car})",
                    car=car, session_time=stime, session_num=snum)
    STATE.dirty.set()
    return JSONResponse({"ok": True, "file": f"/photos/{fname}",
                         "camera": info})


@app.get("/photos/{fname}")
async def get_photo(fname: str):
    safe = os.path.basename(fname)
    p = PHOTOS_DIR / safe
    if not p.is_file():
        return JSONResponse({"ok": False, "error": "Foto nicht gefunden"},
                            status_code=404)
    return FileResponse(p, media_type="image/png")


@app.post("/api/zone_clear")
async def api_zone_clear(payload: dict):
    if not authed():
        return deny()
    with STATE.lock:
        track = STATE.session.get("track") or ""
    if not track or track not in ZONES:
        return JSONResponse({"ok": False,
                             "error": "Keine Zone für diese Strecke gespeichert"})
    ZONES.pop(track, None)
    save_zones()
    STATE.add_event("system",
                    f"Strafzone für '{track}' gelöscht – Zeitstrafen zählen "
                    f"wieder in der Boxengasse")
    STATE.dirty.set()
    return JSONResponse({"ok": True})


@app.post("/api/timed_penalty")
async def api_timed_penalty(payload: dict):
    if not authed():
        return deny()
    car = str(payload.get("car", "") or "")
    try:
        secs = max(1, int(float(payload.get("seconds", 0))))
    except Exception:
        return JSONResponse({"ok": False, "error": "Ungültige Sekunden"})
    if not car:
        return JSONResponse({"ok": False, "error": "Kein Fahrer ausgewählt"})
    msg = CONFIG.get("timed_msg", "{time}s Zeitstrafe").format(time=secs)
    reason = str(payload.get("reason", "") or "").strip()[:100]
    if reason:
        msg += f" - Grund: {reason}"
    text = CONFIG["commands"]["msg_car"].format(car=car, text=msg, time="")
    now = time.time()
    if text == _LAST_CMD["text"] and now - _LAST_CMD["ts"] < CMD_COOLDOWN_S:
        return JSONResponse({"ok": False,
                             "error": "Doppelter Befehl ignoriert (Schutz)"})
    _LAST_CMD["text"] = text
    _LAST_CMD["ts"] = now
    ok, err = CLIENT.send_chat(text)
    stime = STATE.session.get("session_time", 0)
    snum = STATE.session.get("session_num", 0)
    lap, name = None, ""
    with STATE.lock:
        for x in STATE.drivers.values():
            if x.get("number") == car:
                lap, name = x.get("lap"), x.get("name", "")
                break
    STATE.add_event(
        "command",
        f"Race Control: {text}" + ("" if ok else f"  [FEHLER: {err}]"),
        car=car, session_time=stime, session_num=snum, lap=lap,
        level="info" if ok else "warn")
    if ok:
        p = STATE.add_penalty(car, name, f"Zeitstrafe {secs}s",
                              stime, snum, lap)
        with STATE.lock:
            p["timed"] = True
            p["target_s"] = secs
            p["progress_s"] = 0.0
            if reason:
                p["reason"] = reason
        STATE.dirty.set()
    return JSONResponse({"ok": ok, "error": err, "sent": text})


@app.post("/api/msg_confirm")
async def api_msg_confirm(payload: dict):
    if not authed():
        return deny()
    m = STATE.confirm_message(payload.get("id", 0))
    if m:
        STATE.add_event(
            "command",
            f"Nachricht bestätigt: #{m['car']} \u201e{m['text']}\u201c",
            car=m["car"],
            session_time=STATE.session.get("session_time", 0),
            session_num=STATE.session.get("session_num", 0))
        return JSONResponse({"ok": True})
    return JSONResponse({"ok": False, "error": "Nachricht nicht gefunden"})


@app.post("/api/admin_toggle")
async def api_admin_toggle():
    if not authed():
        return deny()
    STATE.admin_confirmed = not STATE.admin_confirmed
    STATE.dirty.set()
    return JSONResponse({"ok": True, "admin": STATE.admin_confirmed})


@app.post("/api/shutdown")
async def api_shutdown(payload: dict):
    if not authed():
        return deny()
    fname = None
    if payload.get("save"):
        path = safe_auto_report("Beenden")
        fname = os.path.basename(path) if path else None
    STATE.add_event("system", "Tool wird beendet")
    threading.Timer(0.8, lambda: os._exit(0)).start()
    return JSONResponse({"ok": True, "file": fname})


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    WS_CLIENTS.add(ws)
    try:
        await ws.send_text(json.dumps(STATE.snapshot(), ensure_ascii=False))
        while True:
            await asyncio.sleep(60)
            await ws.send_text('{"ping": true}')
    except (WebSocketDisconnect, Exception):
        pass
    finally:
        WS_CLIENTS.discard(ws)


async def broadcaster():
    loop = asyncio.get_event_loop()
    while True:
        await loop.run_in_executor(None, STATE.dirty.wait, 1.0)
        if not STATE.dirty.is_set():
            continue
        STATE.dirty.clear()
        snap = json.dumps(STATE.snapshot(), ensure_ascii=False)
        if RELAY:
            try:
                RELAY.push_state(snap)
            except Exception:
                pass
        dead = []
        for ws in list(WS_CLIENTS):
            try:
                await ws.send_text(snap)
            except Exception:
                dead.append(ws)
        for ws in dead:
            WS_CLIENTS.discard(ws)
        await asyncio.sleep(0.4)


def choose_client():
    mode = CONFIG.get("sim_mode", "auto")
    if mode == "on" or (mode == "auto" and not HAS_IRSDK):
        return SimClient(STATE)
    return LiveClient(STATE)


def main():
    global CLIENT, RELAY
    import atexit
    atexit.register(lambda: safe_auto_report("Automatisch beim Beenden"))
    CLIENT = choose_client()
    CLIENT.start()
    port = CONFIG.get("port", 8777)
    # ---- Remote-Modus (steward.snailpaceracing.org/racecontrol/) ----
    rc = CONFIG.get("remote", {}) or {}
    if rc.get("enabled") and rc.get("relay_url") and rc.get("host_key"):
        try:
            from relay_bridge import RelayBridge
            RELAY = RelayBridge(rc, STATE, LOG_DIR, str(PHOTOS_DIR), port)
            RELAY.start()
            # Zugriffsschutz uebernimmt im Remote-Modus der Relay-Worker
            # (Steward-Discord-Login). Der lokale Server lauscht weiterhin
            # NUR auf 127.0.0.1, daher hier freischalten, damit die von
            # der Bridge weitergereichten Befehle durchkommen.
            AUTH_STATE["ok"] = True
            AUTH_STATE["name"] = "Remote-Modus (Web-Stewards)"
            print("  Remote: Relay aktiviert ->", rc.get("relay_url"))
        except Exception as e:
            print(f"  Remote: Bridge konnte nicht starten: {e}")
    url = f"http://localhost:{port}"
    print("=" * 60)
    print("  Snail Pace Racing Racecontrol")
    print(f"  UI: {url}")
    print(f"  Modus: {'LIVE (pyirsdk)' if isinstance(CLIENT, LiveClient) else 'SIMULATION'}")
    print("=" * 60)
    if CONFIG.get("open_browser", True):
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    if CONFIG.get("minimize_console", True) and os.name == "nt":
        def _minimize():
            try:
                import ctypes
                hwnd = ctypes.windll.kernel32.GetConsoleWindow()
                if hwnd:
                    ctypes.windll.user32.ShowWindow(hwnd, 6)  # SW_MINIMIZE
            except Exception:
                pass
        threading.Timer(3.0, _minimize).start()
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
