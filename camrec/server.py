"""HTTP-Server: Webapp + JSON-API. Nur Python-Standardbibliothek, ein Prozess.

    GET  /                  Webapp
    GET  /api/status        Zustand, Raten, Akku, Speicher, IMU seit ?imu_since=<t>; ?live=1 schaltet die Kamera ein
    GET  /api/color.jpg     Vorschau Farbe mit AprilTag-Erkennung (?w=640)
    GET  /api/depth.jpg     Vorschau Tiefe (320x180, 0-6 m)
    GET  /api/recordings    letzte Aufnahmen
    POST /api/start | /api/stop | /api/mark (?label=...)
    POST /api/timesync      Uhr mit dem Zeit-Master abgleichen (Stand in /api/status unter "timesync")
    POST /api/timemaster?on=1|0   diesen Laptop zum Zeit-Master machen / Zeit-Master beenden
                            (nur lokal, aus dem Handy-Hotspot oder aus dem WLAN des Masters selbst)
"""
import argparse
import json
import os
import signal
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .camera import CameraService, CamError, MdnsPublisher, log, web_name
from .wifi import HotspotWatcher
from .alarm import Alarms, Speaker
from .claude import ClaudeManager
from .chat import ClaudeChat
from .settings import KeepAwake, Settings
from .timesync import TimeSync

WEB = Path(__file__).parent / "web"
DEFAULT_CONFIG = "/etc/camrec.json"


def make_handler(cam, alarms, claude, chat, claude_allowed, index_html, settings=None, extra_status=None,
                 timesync=None):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):  # kein Zugriffslog (Vorschau = viele Anfragen)
            pass

        def _send(self, code, body, ctype="application/json"):
            if isinstance(body, (dict, list)):
                body = json.dumps(body, ensure_ascii=False).encode()
            elif isinstance(body, str):
                body = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            try:
                if u.path in ("/", "/index.html"):
                    return self._send(200, index_html, "text/html; charset=utf-8")
                if u.path == "/api/status":
                    if q.get("live"):
                        cam.touch()
                    since = float(q["imu_since"][0]) if q.get("imu_since") else None
                    st = cam.status(since)
                    if extra_status:
                        st.update(extra_status())
                    return self._send(200, st)
                if u.path == "/api/settings":
                    return self._send(200, settings.values)
                if u.path == "/api/color.jpg":
                    cam.touch()
                    w = min(max(int(q.get("w", ["640"])[0]), 160), 1280)
                    jpg = cam.color_jpeg(w)
                    return self._send(200, jpg, "image/jpeg") if jpg else self._send(503, {"error": "kein Bild"})
                if u.path == "/api/depth.jpg":
                    cam.touch()
                    jpg = cam.depth_jpeg()
                    return self._send(200, jpg, "image/jpeg") if jpg else self._send(503, {"error": "kein Bild"})
                if u.path == "/api/recordings":
                    return self._send(200, cam.recordings())
                if u.path == "/api/claude":
                    if not claude_allowed(self.client_address[0]):
                        return self._send(403, {"error": "Claude nur aus dem Handy-Hotspot erreichbar"})
                    return self._send(200, claude.status())
                if u.path == "/api/claude/chat":
                    if not claude_allowed(self.client_address[0]):
                        return self._send(403, {"error": "Claude nur aus dem Handy-Hotspot erreichbar"})
                    return self._send(200, chat.status(int(q.get("since", ["0"])[0])))
                if u.path == "/favicon.ico":
                    return self._send(204, b"", "image/x-icon")
                self._send(404, {"error": "unbekannt"})
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as ex:
                log("GET", u.path, ex)
                self._send(500, {"error": str(ex)})

        def do_POST(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else b""
            try:
                if u.path == "/api/settings":  # nur lokal (Tray) oder aus dem Hotspot (Webapp)
                    if not claude_allowed(self.client_address[0]):
                        return self._send(403, {"error": "Einstellungen nur lokal oder aus dem Hotspot"})
                    try:
                        return self._send(200, settings.update(json.loads(body or b"{}")))
                    except ValueError as ex:
                        return self._send(400, {"error": str(ex)})
                if u.path.startswith("/api/claude/"):
                    if not claude_allowed(self.client_address[0]):
                        return self._send(403, {"error": "Claude nur aus dem Handy-Hotspot erreichbar"})
                    act = u.path.rsplit("/", 1)[1]
                    d = json.loads(body or b"{}")
                    if u.path.startswith("/api/claude/chat/"):
                        if act == "send":
                            chat.send(str(d.get("text", "")))
                        elif act == "answer":  # Freigabe; bei sudo mit Passwort (nur im Body, nie gespeichert)
                            chat.answer(d.get("id"), str(d.get("decision", "deny")), d.get("password"))
                        elif act == "interrupt":
                            chat.interrupt()
                        elif act == "reset":
                            chat.reset()
                        else:
                            return self._send(404, {"error": "unbekannt"})
                        return self._send(200, {"ok": True})
                    if act == "install":
                        claude.install()
                    elif act == "login":
                        claude.login()
                    elif act == "stop":
                        claude.stop()
                    elif act == "send":  # Text im Body (Anmelde-Code gehört nicht in die URL)
                        claude.send(str(d.get("text", "")), enter=bool(d.get("enter", True)))
                    else:
                        return self._send(404, {"error": "unbekannt"})
                    return self._send(200, {"ok": True, "claude": claude.status()})
                if u.path == "/api/start":
                    cam.start_recording()
                elif u.path == "/api/stop":
                    cam.stop_recording("über Webapp gestoppt")
                elif u.path == "/api/mark":
                    k = cam.mark(q.get("label", [None])[0])
                    alarms.speaker.say("chime")
                    return self._send(200, {"ok": True, "events": k})
                elif u.path == "/api/timesync":
                    if timesync is None:
                        return self._send(409, {"error": "Zeitabgleich nicht verfügbar"})
                    timesync.start()
                    return self._send(200, {"ok": True, "timesync": timesync.status()})
                elif u.path == "/api/timemaster":
                    if timesync is None:
                        return self._send(409, {"error": "Zeitabgleich nicht verfügbar"})
                    ip = self.client_address[0]
                    if not (claude_allowed(ip) or timesync.in_master_net(ip)):
                        return self._send(403, {"error": "Zeit-Master nur lokal, aus dem Hotspot oder aus dem "
                                                         "WLAN des Masters schaltbar"})
                    timesync.set_master(q.get("on", ["1"])[0] not in ("0", "false", "aus"))
                    return self._send(200, {"ok": True, "timesync": timesync.status()})
                elif u.path == "/api/ack":
                    alarms.ack()
                elif u.path == "/api/soundtest":
                    alarms.speaker.say("warn", f"Tontest. Kamera {cam.cam_id[3:] or cam.cam_id}.")
                else:
                    return self._send(404, {"error": "unbekannt"})
                self._send(200, {"ok": True, "status": cam.status()})
            except (CamError, RuntimeError) as ex:
                self._send(409, {"error": str(ex)})
            except Exception as ex:
                log("POST", u.path, ex)
                self._send(500, {"error": str(ex)})

    return Handler


def load_config(path, args):
    cfg = {}
    p = Path(path)
    if p.exists():
        cfg = json.loads(p.read_text())
    for k in ("cam_id", "data_dir", "port"):
        v = getattr(args, k)
        if v is not None:
            cfg[k] = v
    cfg.setdefault("cam_id", "CAM0")
    cfg.setdefault("data_dir", str(Path.home() / "camrec_data"))
    cfg.setdefault("port", 80)
    cfg["cam_id"] = cfg["cam_id"].upper()
    return cfg


def main():
    ap = argparse.ArgumentParser(description="RealSense-Helmkamera: Aufnahmedienst mit Webapp")
    ap.add_argument("--config", default=os.environ.get("CAMREC_CONFIG", DEFAULT_CONFIG))
    ap.add_argument("--cam-id", dest="cam_id")
    ap.add_argument("--data-dir", dest="data_dir")
    ap.add_argument("--port", type=int)
    ap.add_argument("--no-mdns", action="store_true")
    ap.add_argument("--no-wifi", action="store_true", help="nicht selbst auf den Hotspot wechseln")
    ap.add_argument("--no-sound", action="store_true", help="keine Töne/Ansagen")
    ap.add_argument("--allow-sleep", action="store_true", help="Ruhezustand nicht blockieren (zum Testen)")
    args = ap.parse_args()
    cfg = load_config(args.config, args)
    Path(cfg["data_dir"]).expanduser().mkdir(parents=True, exist_ok=True)
    settings = Settings(cfg)
    log(f"{cfg['cam_id']}: Daten -> {cfg['data_dir']}, Port {cfg['port']}, Einstellungen {settings.values}")
    if args.allow_sleep:
        settings.values["keep_awake"] = "never"
    if args.no_sound:
        settings.values["sound"] = cfg["sound"] = False
    alarms = Alarms(Speaker(cfg))
    cam = CameraService(cfg, alarms)
    awake = KeepAwake(settings, cam)
    index_html = (WEB / "index.html").read_text().replace("{{CAM_ID}}", cfg["cam_id"])
    claude = ClaudeManager(cfg["cam_id"])
    chat = ClaudeChat(cfg["cam_id"], cfg["data_dir"])
    wifi_ref = {}
    ts_ref = {}

    def claude_allowed(ip):
        """Fernzugriff auf den Laptop nur aus dem (WPA-geschützten) Handy-Hotspot oder lokal."""
        if ip in ("127.0.0.1", "::1") or cfg.get("claude_any_network"):
            return True
        w = wifi_ref.get("w")
        return w is not None and w.in_hotspot(ip)

    def extra_status():
        w = wifi_ref.get("w")
        ts = ts_ref.get("ts")
        return {"settings": settings.values, "keep_awake_active": awake.active, "keep_awake_error": awake.error,
                "hotspot": {"ssid": w.ssid, "connected": w.device is not None, "ip": w.ip} if w else None,
                "timesync": ts.status() if ts else None}

    class _TimeSyncProxy:  # der Handler entsteht vor dem TimeSync-Objekt (braucht das WLAN)
        def start(self):
            return ts_ref["ts"].start()

        def status(self):
            return ts_ref["ts"].status()

        def set_master(self, on):
            return ts_ref["ts"].set_master(on)

        def in_master_net(self, ip):
            return ts_ref["ts"].in_master_net(ip)

    srv = ThreadingHTTPServer(("0.0.0.0", int(cfg["port"])),
                              make_handler(cam, alarms, claude, chat, claude_allowed, index_html, settings,
                                           extra_status, _TimeSyncProxy()))
    srv.daemon_threads = True
    spoken_id = f"Kamera {cfg['cam_id'][3:]}" if cfg["cam_id"].startswith("CAM") else cfg["cam_id"]
    if not alarms.is_active("crash"):
        alarms.speaker.say("info", f"{spoken_id} bereit.")
    wifi = None if args.no_wifi else HotspotWatcher(
        cfg["cam_id"], on_connect=lambda: alarms.speaker.say("info", "Mit dem Handy verbunden."))
    if wifi is not None:
        wifi.enabled = bool(settings.values["auto_hotspot"])
    wifi_ref["w"] = wifi
    ts = TimeSync(cfg, cam, settings, wifi, alarms)
    ts_ref["ts"] = ts
    cam.meta_extra = lambda: {"timesync": ts.summary()}

    def apply(changed):
        sp = alarms.speaker
        sp.enabled, sp.volume, sp.info = (bool(settings.values["sound"]), int(settings.values["sound_volume"]),
                                          bool(settings.values["sound_info"]))
        if wifi is not None:
            wifi.enabled = bool(settings.values["auto_hotspot"])
        if "sound" in changed and settings.values["sound"]:
            sp.say("info", "Ton an.")
    settings.listeners.append(apply)
    if not args.no_mdns:
        # im Hotspot dessen IP; als Zeit-Master die Adresse im eigenen WLAN (dort gibt es keine Standardroute)
        MdnsPublisher(cfg["cam_id"], int(cfg["port"]),
                      ip_source=lambda: (wifi.ip if wifi else None) or (ts.server if ts.is_master else None))

    clean = {"v": False}

    def stop(*_):
        clean["v"] = True
        log("Beende ...")
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    host = f"{web_name(cfg['cam_id'])}.local" + ("" if int(cfg["port"]) == 80 else f":{cfg['port']}")
    log(f"Webapp: http://{host}")
    try:
        srv.serve_forever(poll_interval=0.5)
    finally:
        claude.shutdown()
        chat.shutdown()
        cam.shutdown(clean=clean["v"])
        awake.stop()
        log("Beendet")
    return 0


if __name__ == "__main__":
    sys.exit(main())
