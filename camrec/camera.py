"""Kameradienst: besitzt die RealSense, liefert Vorschau und nimmt auf Anfrage auf.

Zustände:
    idle          Kamera aus (spart Strom); startet, sobald jemand die Webseite offen hat
    starting      Kamera wird eingeschaltet
    preview       Kamera läuft, keine Aufnahme
    recording     Aufnahme läuft
    reconnecting  Kamera während der Aufnahme verloren -> wird neu verbunden, Aufnahme geht als
                  neuer Teil (<name>_teil2, ...) weiter
    error         Kamera fehlt / falsch angeschlossen (Meldung in .message)
"""
import csv
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import traceback
from collections import deque
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
import pyrealsense2 as rs

from . import encoders as enc

COLOR_W, COLOR_H = 1280, 800   # D455-Maximum Farbe
DEPTH_W, DEPTH_H = 1280, 720   # D455-Maximum Tiefe (Z16)
IDLE_TIMEOUT_S = 30            # Kamera aus, wenn so lange niemand zuschaut und nicht aufgenommen wird
STALL_S = 3.0                  # so lange ohne Bild -> Kamera gilt als getrennt
RESUME_MAX_AGE_S = 600         # nach einem Absturz nur so frische Aufnahmen automatisch fortsetzen
BATTERY_WARN, BATTERY_STOP = 15, 5   # % beim Entladen: warnen / Aufnahme sauber beenden


class CamError(Exception):
    pass


def log(*a):
    print(datetime.now().strftime("%H:%M:%S"), *a, flush=True)


def dir_size(path):
    try:
        return sum(f.stat().st_size for f in Path(path).iterdir() if f.is_file())
    except OSError:
        return 0


def sd_notify(msg):
    """systemd benachrichtigen (Type=notify, WatchdogSec): hängt der Dienst, startet systemd ihn neu."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.sendto(msg.encode(), addr)
    except OSError:
        pass


class _NoAlarms:
    """Ersatz ohne Ton (Tests, Skripte)."""
    class speaker:
        state = None

        @staticmethod
        def say(*a, **k):
            pass

    def raise_(self, *a, **k): pass
    def clear(self, *a, **k): pass
    def tick(self): pass
    def ack(self): pass
    def is_active(self, key): return False
    def list(self): return []


def usb_camera():
    """USB-Geschwindigkeit (Mbit/s) einer angesteckten RealSense oder None – ohne die Kamera zu öffnen."""
    for d in Path("/sys/bus/usb/devices").iterdir():
        try:
            if (d / "idVendor").read_text().strip() == "8086" and (d / "idProduct").read_text().startswith("0b"):
                return int(float((d / "speed").read_text()))
        except (OSError, ValueError):
            continue
    return None


def battery():
    for b in sorted(Path("/sys/class/power_supply").glob("BAT*")):
        try:
            return {"percent": int((b / "capacity").read_text()), "status": (b / "status").read_text().strip()}
        except (OSError, ValueError):
            pass
    return None


class CameraService:
    def __init__(self, cfg, alarms=None):
        self.cfg = cfg
        self.alarms = alarms if alarms is not None else _NoAlarms()
        self.cam_id = cfg["cam_id"]
        self.data_dir = Path(cfg["data_dir"]).expanduser()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.fps = int(cfg.get("fps", 15))
        self.min_free_gb = float(cfg.get("min_free_gb", 5))
        self.marker_size = float(cfg.get("marker_size_m", 0.16))
        self.lock = threading.RLock()

        self.state, self.message = "idle", ""
        self.pipe = self.profile = None
        self.device = {}
        self.color_fmt = None
        self.K = None
        self.k_disp = None
        self.started_at = self.last_frame = 0.0
        self.last_client = 0.0
        self._starting = False
        self._last_attempt = 0.0
        self._cb_err = ("", 0.0)
        self.cam_lock = threading.Lock()   # serialisiert Kamera an/aus (nie self.lock darin anfordern)

        # vom Callback befüllt
        self.latest = {}                 # "color"/"depth" -> (format, w, h, bytes, t_ms)
        self.imu = {"accel": deque(maxlen=2000), "gyro": deque(maxlen=2000)}  # (t_s, x, y, z)
        self.counts = {"video": 0, "accel": 0, "gyro": 0}
        self.rates = {"video": 0.0, "accel": 0.0, "gyro": 0.0}
        self.dropped = 0
        self._last_no = {}
        self._last_ref_no = None
        self.t_dev_ms = None
        self._writers = {}
        self._imu_writer = None

        # Aufnahme
        self.rec = None                  # dict, solange eine Aufnahme (Teil) offen ist
        self.want_recording = False      # Nutzer will aufnehmen (für automatische Wiederverbindung)
        self.session = None              # Basisname der Aufnahme
        self.part = 0
        self.last_result = None          # Zusammenfassung der zuletzt beendeten Aufnahme
        self.active_file = self.data_dir / ".aktive_aufnahme.json"  # fehlt nach sauberem Stopp; sonst Absturz
        self._resumed_after_crash = False
        self.meta_extra = None           # callable -> dict, zusätzlich in meta.json (z. B. Zeitabgleich)

        # Vorschau
        self._jpeg_cache = {}
        self.tags = []
        self._tag_det = cv2.aruco.ArucoDetector(cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_APRILTAG_36h11))

        log("Suche Farb-Encoder ...")
        self.color_encoder = enc.detect_color_encoder(self.fps, int(cfg.get("color_quality", 22)))
        log("Farb-Encoder:", self.color_encoder[0])
        self._resume_after_crash()
        threading.Thread(target=self._watchdog, name="watchdog", daemon=True).start()

    def _resume_after_crash(self):
        """Lief beim letzten Ende des Dienstes noch eine Aufnahme (Absturz, Hänger, kill), dort weitermachen."""
        try:
            info = json.loads(self.active_file.read_text())
            age = time.time() - self.active_file.stat().st_mtime
        except (OSError, ValueError):
            return
        if age > RESUME_MAX_AGE_S:
            log(f"Alte unterbrochene Aufnahme {info.get('session')} ({age / 60:.0f} min) – nicht fortgesetzt")
            self.active_file.unlink(missing_ok=True)
            return
        self.session, self.part = info["session"], int(info["part"])
        self.want_recording = True
        self._resumed_after_crash = True
        self.state, self.message = "reconnecting", "Dienst war abgestürzt – Aufnahme wird fortgesetzt"
        log(f"Aufnahme {self.session} Teil {self.part} wurde unterbrochen (Dienst abgestürzt) – setze fort")
        self.alarms.raise_("crash", "crit", "Achtung: Der Aufnahmedienst war abgestürzt. Aufnahme wird fortgesetzt.",
                           repeat=0)

    def _save_active(self):
        try:
            self.active_file.write_text(json.dumps({"session": self.session, "part": self.part}))
        except OSError as ex:
            log("aktive Aufnahme merken:", ex)

    # ------------------------------------------------------------------ Kamera
    def _start_camera(self):
        with self.cam_lock:
            if self.pipe is not None:
                return
            self._start_camera_locked()

    def _start_camera_locked(self):
        ctx = rs.context()
        devs = ctx.query_devices()
        if len(devs) == 0:
            raise CamError("Keine RealSense-Kamera gefunden – Kabel prüfen")
        d = devs[0]
        info = {k: d.get_info(getattr(rs.camera_info, k)) for k in
                ("name", "serial_number", "firmware_version", "usb_type_descriptor")
                if d.supports(getattr(rs.camera_info, k))}
        usb = info.get("usb_type_descriptor", "?")
        if not usb.startswith("3"):
            raise CamError(f"Kamera hängt an USB {usb} – USB-3-Kabel/Port verwenden")
        pipe = rs.pipeline(ctx)
        cfg = rs.config()
        cfg.enable_device(info["serial_number"])
        cfg.enable_stream(rs.stream.depth, DEPTH_W, DEPTH_H, rs.format.z16, self.fps)
        color_fmt = None
        for fmt in (rs.format.yuyv, rs.format.bgr8):
            t = rs.config()
            t.enable_device(info["serial_number"])
            t.enable_stream(rs.stream.color, COLOR_W, COLOR_H, fmt, self.fps)
            if t.can_resolve(rs.pipeline_wrapper(pipe)):
                color_fmt = fmt
                break
        if color_fmt is None:
            raise CamError(f"Farbmodus {COLOR_W}x{COLOR_H}@{self.fps} nicht verfügbar")
        cfg.enable_stream(rs.stream.color, COLOR_W, COLOR_H, color_fmt, self.fps)
        t = rs.config()
        t.enable_device(info["serial_number"])
        t.enable_stream(rs.stream.accel, rs.format.motion_xyz32f, 250)
        t.enable_stream(rs.stream.gyro, rs.format.motion_xyz32f, 200)
        if t.can_resolve(rs.pipeline_wrapper(pipe)):
            cfg.enable_stream(rs.stream.accel, rs.format.motion_xyz32f, 250)
            cfg.enable_stream(rs.stream.gyro, rs.format.motion_xyz32f, 200)
        else:
            cfg.enable_stream(rs.stream.accel)
            cfg.enable_stream(rs.stream.gyro)
        if not cfg.can_resolve(rs.pipeline_wrapper(pipe)):
            raise CamError("Stream-Konfiguration wird nicht unterstützt")

        self._last_no, self._last_ref_no = {}, None
        self.latest = {}
        self.started_at = self.last_frame = time.monotonic()
        profile = pipe.start(cfg, self._callback)
        try:
            for s in profile.get_device().query_sensors():
                if s.supports(rs.option.global_time_enabled):
                    s.set_option(rs.option.global_time_enabled, 1)
                if "RGB" in s.get_info(rs.camera_info.name) and s.supports(rs.option.auto_exposure_priority):
                    s.set_option(rs.option.auto_exposure_priority, 0)  # konstante Bildrate
                if s.is_depth_sensor() and s.supports(rs.option.emitter_enabled):
                    s.set_option(rs.option.emitter_enabled, 1)
            ci = profile.get_stream(rs.stream.color).as_video_stream_profile().get_intrinsics()
            self.K = np.array([[ci.fx, 0, ci.ppx], [0, ci.fy, ci.ppy], [0, 0, 1.0]])
            ds = profile.get_device().first_depth_sensor()
            fx = profile.get_stream(rs.stream.depth).as_video_stream_profile().get_intrinsics().fx
            base_m = ds.get_option(rs.option.stereo_baseline) / 1000.0 if ds.supports(rs.option.stereo_baseline) else 0.095
            self.k_disp = (32 * fx * base_m / ds.get_depth_scale(), fx, base_m)
        except Exception:
            pipe.stop()
            raise
        self.device, self.color_fmt, self.profile = info, color_fmt, profile
        self.pipe = pipe
        log(f"Kamera an: {info.get('name')} SN {info.get('serial_number')} USB {usb}")

    def _stop_camera(self):
        with self.cam_lock:
            pipe, self.pipe, self.profile = self.pipe, None, None
            if pipe is not None:
                try:
                    pipe.stop()
                except Exception as ex:
                    log("pipe.stop:", ex)
                log("Kamera aus")

    def _callback(self, frame):
        try:
            now = time.monotonic()
            if frame.is_frameset():
                writers = self._writers
                ref = None
                for f in frame.as_frameset():
                    st = f.get_profile().stream_type()
                    key = "color" if st == rs.stream.color else "depth" if st == rs.stream.depth else None
                    if key is None:
                        continue
                    no = f.get_frame_number()
                    if self._last_no.get(key) == no:
                        continue
                    self._last_no[key] = no
                    vf = f.as_video_frame()
                    data = np.asanyarray(vf.get_data()).tobytes()
                    t_ms = vf.get_timestamp()
                    w = writers.get(key)
                    if w is not None:
                        w.put(no, t_ms, data)
                    self.latest[key] = (vf.get_profile().format(), vf.get_width(), vf.get_height(), data, t_ms)
                    if key == "depth" or ref is None:
                        ref = (no, t_ms)
                if ref is not None:
                    if self._last_ref_no is not None and ref[0] > self._last_ref_no + 1:
                        self.dropped += ref[0] - self._last_ref_no - 1
                    self._last_ref_no = ref[0]
                    self.t_dev_ms = ref[1]
                    self.counts["video"] += 1
                    self.last_frame = now
            elif frame.is_motion_frame():
                m = frame.as_motion_frame()
                v = m.get_motion_data()
                kind = "gyro" if m.get_profile().stream_type() == rs.stream.gyro else "accel"
                t_ms = m.get_timestamp()
                iw = self._imu_writer
                if iw is not None:
                    iw.add(kind, t_ms, v.x, v.y, v.z)
                self.imu[kind].append((t_ms / 1000.0, v.x, v.y, v.z))
                self.counts[kind] += 1
        except Exception as ex:  # Callback darf nie werfen; gleiche Meldung höchstens alle 10 s
            msg, now = str(ex), time.monotonic()
            if msg != self._cb_err[0] or now - self._cb_err[1] > 10:
                self._cb_err = (msg, now)
                log("callback:", msg)

    def touch(self):
        """Webseite ist offen -> Kamera (im Hintergrund) einschalten."""
        self.last_client = time.monotonic()
        with self.lock:
            if self.pipe is not None or self._starting or self.state in ("reconnecting",):
                return
            if time.monotonic() - self._last_attempt < 3:  # Fehlversuche nicht im Sekundentakt wiederholen
                return
            self._last_attempt = time.monotonic()
            self._starting = True
            if self.state != "error":  # bei Neuversuchen die Fehlermeldung stehen lassen
                self.state, self.message = "starting", "Kamera wird eingeschaltet"
        threading.Thread(target=self._bg_start, daemon=True).start()

    def _bg_start(self):
        try:
            self._start_camera()
            with self.lock:
                if self.state in ("starting", "error", "idle"):
                    self.state, self.message = "preview", ""
        except Exception as ex:
            with self.lock:
                changed = self.message != str(ex)
                self.state, self.message = "error", str(ex)
            if changed:  # gleiche Meldung nicht bei jedem Neuversuch ins Log
                log("Kamera-Start fehlgeschlagen:", ex)
        finally:
            self._starting = False

    # ------------------------------------------------------------------ Aufnahme
    def start_recording(self):
        with self.lock:
            if self.rec is not None or self.want_recording:
                return
            free = shutil.disk_usage(self.data_dir).free / 1e9
            if free < self.min_free_gb + 1:
                raise CamError(f"Zu wenig Speicher ({free:.1f} GB frei)")
            while self._starting:
                self.lock.release()
                time.sleep(0.1)
                self.lock.acquire()
            if self.pipe is None:
                self._start_camera()
            self.want_recording = True
            self.session = f"{self.cam_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
            self.part = 1
            self._open_part()
        for k in ("stopped", "crash"):
            self.alarms.clear(k)
        self.alarms.speaker.say("info", "Aufnahme läuft.")

    def _open_part(self):
        name = self.session if self.part == 1 else f"{self.session}_teil{self.part}"
        out = self.data_dir / name
        out.mkdir(parents=True, exist_ok=True)
        pre, cargs = self.color_encoder[1], self.color_encoder[2]
        pix = {rs.format.yuyv: "yuyv422", rs.format.bgr8: "bgr24"}[self.color_fmt]
        k, fx, base_m = self.k_disp
        codec = enc.DisparityCodec(k)
        writers = {
            "color": enc.StreamWriter(out, "color", COLOR_W, COLOR_H, self.fps, pix, pre, cargs),
            "depth": enc.StreamWriter(out, "depth", DEPTH_W, DEPTH_H, self.fps, "gray16le", [], enc.LOSSLESS,
                                      transform=codec.encode),
        }
        files = {
            "color": {"video": "color.mkv", "timestamps": "color.csv", "width": COLOR_W, "height": COLOR_H,
                      "fps": self.fps, "codec": self.color_encoder[0], "input": pix, "decode_pix_fmt": "bgr24"},
            "depth": {"video": "depth.mkv", "timestamps": "depth.csv", "width": DEPTH_W, "height": DEPTH_H,
                      "fps": self.fps, "codec": "ffv1", "lossless": True, "decode_pix_fmt": "gray16le",
                      "encoding": "disparity", "disparity_q": 32, "disparity_k": k, "fx": fx, "baseline_m": base_m,
                      "note": "Z[depth units] = round(disparity_k / code); code 0 = ungültig (Z=0), "
                              "code 65535 = Z 65535"},
            "imu": {"accel": "imu_accel.csv", "gyro": "imu_gyro.csv"},
        }
        self._write_meta(out, files)
        ev = open(out / "events.csv", "w", newline="")
        ev.write("host_time_unix_s,device_time_s,label\n")
        imu_writer = enc.ImuWriter(out)
        self.rec = {"dir": out, "name": name, "t0": time.time(), "mono0": time.monotonic(), "writers": writers,
                    "imu": imu_writer, "codec": codec, "events": ev, "n_events": 0, "size": 0,
                    "dropped0": self.dropped}
        self._imu_writer = imu_writer
        self._writers = writers
        self.state, self.message = "recording", ""
        self._save_active()
        log("Aufnahme läuft ->", out)

    def _write_meta(self, out, files):
        p = self.profile
        streams, sp = {}, {}
        for s in p.get_streams():
            sp[s.stream_name()] = s
            e = {"format": str(s.format()), "fps": s.fps()}
            if s.is_video_stream_profile():
                i = s.as_video_stream_profile().get_intrinsics()
                e["intrinsics"] = {"width": i.width, "height": i.height, "fx": i.fx, "fy": i.fy, "ppx": i.ppx,
                                   "ppy": i.ppy, "model": str(i.model), "coeffs": list(i.coeffs)}
            if s.is_motion_stream_profile():
                try:
                    mi = s.as_motion_stream_profile().get_motion_intrinsics()
                    e["motion_intrinsics"] = {"data": [list(r) for r in mi.data],
                                              "noise_variances": list(mi.noise_variances),
                                              "bias_variances": list(mi.bias_variances)}
                except RuntimeError:
                    pass
            streams[s.stream_name()] = e
        ref = sp.get("Color")
        extr = {}
        for n, s in sp.items():
            if ref is not None and n != "Color":
                x = s.get_extrinsics_to(ref)
                extr[f"{n}->Color"] = {"rotation_colmajor": list(x.rotation), "translation_m": list(x.translation)}
        meta = {
            "format": "compact",
            "cam_id": self.cam_id,
            "host": socket.gethostname(),
            "session": self.session,
            "part": self.part,
            "created": datetime.now().isoformat(timespec="seconds"),
            "t_start_unix": round(time.time(), 3),   # Laptop-Uhr; für zeit.json (Abweichung zum Zeit-Master)
            "device": self.device,
            "librealsense": getattr(rs, "__version__", "?"),
            "depth_scale_m": p.get_device().first_depth_sensor().get_depth_scale(),
            "streams": streams,
            "extrinsics": extr,
            "files": files,
            "marker": {"family": "apriltag_36h11", "size_m": self.marker_size},
        }
        if self.meta_extra is not None:
            try:
                meta.update(self.meta_extra())
            except Exception as ex:
                log("meta.json: Zusatzangaben:", ex)
        (out / "meta.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False))

    def stop_recording(self, reason="gestoppt", user=True, announce=True):
        with self.lock:
            was_recording = self.want_recording
            if user:
                self.want_recording = False
                self.active_file.unlink(missing_ok=True)
            rec, self.rec = self.rec, None
            self._writers, self._imu_writer = {}, None
            if self.state == "recording":
                self.state = "preview" if self.pipe is not None else "idle"
        if rec is not None:
            log("Aufnahme beendet:", reason)
            threading.Thread(target=self._finalize, args=(rec, reason), daemon=True).start()
        if user and was_recording:
            for k in ("camera", "fps", "imu", "encoder", "disk", "battery", "crash"):
                self.alarms.clear(k)
            if announce:
                self.alarms.speaker.say("info", "Aufnahme gestoppt.")

    def _abort(self, reason, spoken):
        """Aufnahme vom Dienst selbst beendet (nicht vom Nutzer) -> Alarm, bis quittiert oder neu gestartet."""
        self.stop_recording(reason, announce=False)
        self.message = f"Aufnahme gestoppt: {reason}"
        self.alarms.raise_("stopped", "crit", f"Achtung: Aufnahme gestoppt. {spoken}", repeat=30)

    def _finalize(self, rec, reason):
        try:
            for w in rec["writers"].values():
                w.close()
            rec["imu"].close()
            rec["events"].close()
            dur = time.time() - rec["t0"]
            size = dir_size(rec["dir"])
            summary = {"reason": reason, "duration_s": round(dur, 1), "t_end_unix": round(time.time(), 3),
                       "size_bytes": size,
                       "frames": {k: w.n for k, w in rec["writers"].items()},
                       "encoder_dropped": {k: w.dropped for k, w in rec["writers"].items()},
                       "camera_dropped": self.dropped - rec["dropped0"], "events": rec["n_events"],
                       "depth_roundtrip_check": rec["codec"].stats()}
            mp = rec["dir"] / "meta.json"
            meta = json.loads(mp.read_text())
            meta["summary"] = summary
            mp.write_text(json.dumps(meta, indent=2, ensure_ascii=False))
            self.last_result = {"name": rec["name"], **summary}
            log("Abgeschlossen:", rec["name"], json.dumps(summary))
        except Exception:
            log("Abschluss fehlgeschlagen:\n" + traceback.format_exc())

    def mark(self, label=None):
        with self.lock:
            rec = self.rec
            if rec is None:
                raise CamError("Keine Aufnahme aktiv")
            rec["n_events"] += 1
            label = (label or f"mark{rec['n_events']}").replace(",", " ").replace("\n", " ")[:80]
            t_dev = self.t_dev_ms / 1000.0 if self.t_dev_ms else ""
            rec["events"].write(f"{time.time():.6f},{t_dev},{label}\n")
            rec["events"].flush()
            return rec["n_events"]

    # ------------------------------------------------------------------ Überwachung
    def _watchdog(self):
        last_counts, last_t = dict(self.counts), time.monotonic()
        next_retry = 0.0
        usb_seen, usb_pending, usb_count = usb_camera(), None, 0
        sd_notify("READY=1")
        while True:
            time.sleep(1.0)
            sd_notify("WATCHDOG=1")
            try:
                now = time.monotonic()
                c = dict(self.counts)
                dt = now - last_t
                self.rates = {k: (c[k] - last_counts[k]) / dt for k in c}
                last_counts, last_t = c, now
                rec = self.rec
                if rec is not None:
                    rec["imu"].flush()
                    rec["size"] = dir_size(rec["dir"])
                    free = shutil.disk_usage(self.data_dir).free / 1e9
                    if free < self.min_free_gb:
                        self._abort(f"Speicher voll ({free:.1f} GB frei)", "Der Speicher ist voll.")
                    elif any(w.error for w in rec["writers"].values()):
                        err = next(w.error for w in rec["writers"].values() if w.error)
                        self._abort(f"Encoder-Fehler: {err}", "Fehler beim Speichern der Videos.")
                    else:
                        self._check_health(now, rec, free)
                # Kamera ein-/ausgesteckt? (immer ansagen; während der Aufnahme übernimmt der Alarm "camera")
                usb = usb_camera()
                if (usb is None) != (usb_seen is None):
                    usb_count = usb_count + 1 if (usb is None) == (usb_pending is None) else 1
                    usb_pending = usb
                    if usb_count >= 2:  # 2 s stabil
                        usb_seen = usb
                        self._announce_usb(usb)
                else:
                    usb_count = 0
                # Kamera getrennt?
                if self.pipe is not None and now - self.last_frame > STALL_S and now - self.started_at > 5:
                    log("Keine Bilder mehr – Kamera getrennt?")
                    if self.rec is not None:
                        self.stop_recording("Kamera getrennt", user=False)
                    if self.want_recording:
                        self.alarms.raise_("camera", "crit", "Achtung: Kamera getrennt. Aufnahme unterbrochen.",
                                           repeat=20)
                    self._stop_camera()
                    with self.lock:
                        if self.want_recording:
                            self.state, self.message = "reconnecting", "Kamera getrennt – verbinde neu"
                        else:
                            self.state, self.message = "error", "Kamera getrennt"
                    next_retry = now + 2
                # Aufnahme fortsetzen, sobald die Kamera wieder da ist
                if self.want_recording and self.rec is None and now >= next_retry:
                    next_retry = now + 3
                    try:
                        with self.lock:
                            if self.pipe is None:
                                self._start_camera()
                            self.part += 1
                            self._open_part()
                        self.alarms.clear("camera", say="Kamera wieder verbunden. Aufnahme läuft weiter.")
                        if self._resumed_after_crash:
                            self._resumed_after_crash = False
                            self.alarms.speaker.say("info", "Aufnahme läuft wieder.")
                    except Exception as ex:
                        with self.lock:
                            self.state, self.message = "reconnecting", f"Warte auf Kamera: {ex}"
                # Strom sparen: Kamera aus, wenn niemand zuschaut
                if (self.pipe is not None and self.rec is None and not self.want_recording
                        and now - self.last_client > IDLE_TIMEOUT_S):
                    self._stop_camera()
                    with self.lock:
                        if self.state in ("preview", "error"):
                            self.state, self.message = "idle", ""
                if self.want_recording:
                    if self.active_file.exists() and time.time() - self.active_file.stat().st_mtime > 10:
                        os.utime(self.active_file)  # Lebenszeichen für die Fortsetzung nach Absturz
                    self._check_battery()
                self.alarms.tick()
            except Exception:
                log("watchdog:\n" + traceback.format_exc())

    def _announce_usb(self, speed):
        if speed is None:
            if not self.want_recording:
                self.alarms.raise_("unplugged", "warn", "Kamera getrennt.", repeat=0)
            return
        self.alarms.clear("unplugged")
        if speed < 5000:
            self.alarms.raise_("usb2", "warn", "Kamera hängt an USB 2. Bitte einen USB 3 Anschluss verwenden.",
                               repeat=0)
        else:
            self.alarms.clear("usb2")
            if not self.alarms.is_active("camera"):  # während der Aufnahme kommt "wieder verbunden" vom Neustart
                self.alarms.speaker.say("info", "Kamera angeschlossen.")

    def _check_health(self, now, rec, free_gb):
        """Laufende Aufnahme prüfen; Probleme ansagen, behobene wieder entfernen."""
        h = rec.setdefault("health", {"bad_fps": 0, "bad_imu": 0, "enc": [], "ok_fps": 0, "ok_imu": 0})
        if now - rec["mono0"] < 5:   # Anlaufen abwarten
            return
        a = self.alarms
        # Bildrate
        if self.rates["video"] < 0.6 * self.fps:
            h["bad_fps"], h["ok_fps"] = h["bad_fps"] + 1, 0
            if h["bad_fps"] >= 5:
                a.raise_("fps", "warn", "Warnung: Bildrate zu niedrig.", repeat=60)
        else:
            h["bad_fps"], h["ok_fps"] = 0, h["ok_fps"] + 1
            if h["ok_fps"] >= 5:
                a.clear("fps")
        # IMU
        if min(self.rates["accel"], self.rates["gyro"]) < 100:
            h["bad_imu"], h["ok_imu"] = h["bad_imu"] + 1, 0
            if h["bad_imu"] >= 5:
                a.raise_("imu", "warn", "Warnung: IMU liefert keine Daten.", repeat=60)
        else:
            h["bad_imu"], h["ok_imu"] = 0, h["ok_imu"] + 1
            if h["ok_imu"] >= 5:
                a.clear("imu")
        # Encoder kommt nicht hinterher (verworfene Bilder in den letzten 10 s / keine mehr seit 30 s)
        dropped = sum(w.dropped for w in rec["writers"].values())
        h["enc"].append((now, dropped))
        h["enc"] = [x for x in h["enc"] if now - x[0] <= 30]
        recent = [d for t, d in h["enc"] if now - t <= 10]
        if dropped - recent[0] >= 5:
            a.raise_("encoder", "warn", "Warnung: Der Laptop kommt nicht hinterher, Bilder gehen verloren.",
                     repeat=60)
        elif dropped == h["enc"][0][1] and now - h["enc"][0][0] >= 29:
            a.clear("encoder")
        # Speicher
        el = now - rec["mono0"]
        if el > 30 and rec["size"] > 0:
            remaining_min = (free_gb - self.min_free_gb) * 1e9 / (rec["size"] / el) / 60
            if remaining_min < 10:
                a.raise_("disk", "warn", "Warnung: Speicher reicht nur noch für etwa zehn Minuten.", repeat=300)

    def _check_battery(self):
        b = battery()
        if not b:
            return
        if b["status"] != "Discharging":
            self.alarms.clear("battery")
            return
        if b["percent"] <= BATTERY_STOP and self.rec is not None:
            self._abort(f"Akku fast leer ({b['percent']} %)", "Der Akku ist fast leer.")
        elif b["percent"] <= BATTERY_WARN:
            self.alarms.raise_("battery", "warn", f"Warnung: Akku schwach, {b['percent']} Prozent.", repeat=300)

    # ------------------------------------------------------------------ Vorschau
    def color_jpeg(self, width=640):
        item = self.latest.get("color")
        if item is None or self.K is None:
            return None
        fmt, w, h, data, t_ms = item
        key = ("color", t_ms, width)
        if key in self._jpeg_cache:
            return self._jpeg_cache[key]
        a = np.frombuffer(data, np.uint8)
        img = cv2.cvtColor(a.reshape(h, w, 2), cv2.COLOR_YUV2BGR_YUYV) if fmt == rs.format.yuyv else a.reshape(h, w, 3)
        s = width / w
        img = cv2.resize(img, (width, int(round(h * s))), interpolation=cv2.INTER_AREA)
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        corners, ids, _ = self._tag_det.detectMarkers(gray)
        tags = []
        if ids is not None:
            K = self.K.copy()
            K[:2] *= s
            hs = self.marker_size / 2
            obj = np.array([[-hs, hs, 0], [hs, hs, 0], [hs, -hs, 0], [-hs, -hs, 0]], np.float32)
            cv2.aruco.drawDetectedMarkers(img, corners, ids)
            for cn, i in zip(corners, ids.ravel()):
                ok, rv, tv = cv2.solvePnP(obj, cn.reshape(4, 2), K, None, flags=cv2.SOLVEPNP_IPPE_SQUARE)
                d = float(np.linalg.norm(tv)) if ok else None
                tags.append({"id": int(i), "dist_m": round(d, 2) if d else None})
                if ok:
                    cv2.drawFrameAxes(img, K, None, rv, tv, self.marker_size * 0.5)
                    p = cn.reshape(4, 2).min(0).astype(int)
                    cv2.putText(img, f"{d:.2f} m", (int(p[0]), max(int(p[1]) - 18, 12)), cv2.FONT_HERSHEY_SIMPLEX,
                                0.55, (0, 255, 255), 2, cv2.LINE_AA)
        self.tags = tags
        ok, jpg = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 70])
        self._jpeg_cache = {key: jpg.tobytes()}
        return self._jpeg_cache[key]

    def depth_jpeg(self):
        item = self.latest.get("depth")
        if item is None:
            return None
        _, w, h, data, t_ms = item
        key = ("depth", t_ms)
        if key in self._jpeg_cache:
            return self._jpeg_cache[key]
        z = np.frombuffer(data, np.uint16).reshape(h, w)[::4, ::4]
        vis = cv2.applyColorMap(cv2.convertScaleAbs(z, alpha=255.0 / 6000.0), cv2.COLORMAP_TURBO)
        vis[z == 0] = 0
        ok, jpg = cv2.imencode(".jpg", vis, [cv2.IMWRITE_JPEG_QUALITY, 70])
        self._jpeg_cache[key] = jpg.tobytes()
        return self._jpeg_cache[key]

    # ------------------------------------------------------------------ Status
    def status(self, imu_since=None):
        rec = self.rec
        du = shutil.disk_usage(self.data_dir)
        r = {
            "cam_id": self.cam_id, "state": self.state, "message": self.message,
            "camera": self.device, "encoder": self.color_encoder[0],
            "rates": {k: round(v, 1) for k, v in self.rates.items()},
            "dropped": self.dropped, "tags": self.tags if self.pipe is not None else [],
            "disk_free_gb": round(du.free / 1e9, 1), "battery": battery(),
            "time": time.time(), "last_result": self.last_result,
            "alarms": self.alarms.list(), "sound": self.alarms.speaker.state,
            "camera_usb_mbps": usb_camera(),  # steckt die Kamera? (auch wenn sie im Leerlauf aus ist)
        }
        if rec is not None:
            el = time.monotonic() - rec["mono0"]
            rate = rec["size"] / el / 1e6 if el > 3 else None
            r["recording"] = {
                "name": rec["name"], "part": self.part, "elapsed_s": round(el, 1), "size_mb": round(rec["size"] / 1e6, 1),
                "rate_mb_s": round(rate, 2) if rate else None,
                "remaining_min": round((du.free / 1e9 - self.min_free_gb) * 1000 / rate / 60) if rate else None,
                "events": rec["n_events"],
                "encoder_dropped": sum(w.dropped for w in rec["writers"].values()),
                "camera_dropped": self.dropped - rec["dropped0"],
            }
        # IMU seit dem letzten Abruf, ausgedünnt auf ~50 Hz
        imu = {}
        for kind, step in (("gyro", 4), ("accel", 5)):
            dq = list(self.imu[kind])
            if imu_since is not None:
                dq = [s for s in dq if s[0] > imu_since]
            else:
                dq = dq[-250:]
            imu[kind] = [[round(t, 3), round(x, 3), round(y, 3), round(z, 3)] for t, x, y, z in dq[::step]]
        r["imu"] = imu
        return r

    def recordings(self, limit=30):
        out = []
        for d in sorted((p for p in self.data_dir.iterdir() if p.is_dir()), reverse=True)[:limit]:
            item = {"name": d.name, "size_mb": round(dir_size(d) / 1e6, 1)}
            try:
                s = json.loads((d / "meta.json").read_text()).get("summary")
                if s:
                    item["duration_s"] = s["duration_s"]
                    item["reason"] = s["reason"]
            except (OSError, ValueError):
                pass
            out.append(item)
        return out

    def shutdown(self, clean=True):
        """clean=False (unerwarteter Fehler): .aktive_aufnahme.json bleibt -> Fortsetzung beim Neustart."""
        rec = self.rec
        if rec is not None or self.want_recording:
            self.stop_recording("Dienst beendet", user=clean, announce=False)
        if rec is not None:
            # Abschluss abwarten, damit die Videodateien sauber geschlossen sind
            t_end = time.time() + 60
            while (rec["dir"] / "meta.json").exists() and time.time() < t_end:
                try:
                    if "summary" in json.loads((rec["dir"] / "meta.json").read_text()):
                        break
                except (OSError, ValueError):
                    pass
                time.sleep(0.2)
        self._stop_camera()


def web_name(cam_id):
    """Webname des Laptops. Nicht <cam_id>.local: das iPhone mit Hotspot "CAM3" heißt im Netz selbst cam3.local."""
    return f"{cam_id.lower()}-pc"


class MdnsPublisher:
    """Veröffentlicht <cam_id>-pc.local per avahi auf der aktuellen IP (ohne den Rechnernamen zu ändern)."""

    def __init__(self, cam_id, port, ip_source=None):
        self.name = f"{web_name(cam_id)}.local"
        self.ip_source = ip_source  # z. B. IP im Hotspot-Netz; Vorrang vor der Standardroute
        self.cam_id, self.port = cam_id, port
        self.proc = self.svc = None
        self.ip = None
        self._failed_ip = None
        self._retry_at = 0.0
        self.disabled = socket.gethostname().lower() == web_name(cam_id)  # avahi kennt den Namen dann schon
        if shutil.which("avahi-publish") is None:
            log("avahi-publish fehlt – mDNS-Name wird nicht veröffentlicht")
            self.disabled = True
        threading.Thread(target=self._loop, daemon=True).start()

    @staticmethod
    def current_ip():
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("192.0.2.1", 9))  # keine Pakete; liefert die Quelladresse der Standardroute
            ip = s.getsockname()[0]
            s.close()
            return ip
        except OSError:
            return None

    def _loop(self):
        while True:
            try:
                ip = (self.ip_source() if self.ip_source else None) or self.current_ip()
                if not self.disabled:
                    died = self.proc is not None and self.proc.poll() is not None
                    if died:
                        err = (self.proc.stderr.read() or b"").decode(errors="replace")
                        self.proc = None
                        if "collision" in err.lower():
                            if self._failed_ip != ip:
                                log(f"mDNS: {self.name} ist im Netz schon vergeben (anderes Gerät mit diesem Namen?)")
                            self._failed_ip = ip
                            self._retry_at = time.time() + 60
                    if ip != self.ip:
                        self._failed_ip = None
                    retry = self._failed_ip is None or time.time() >= self._retry_at  # Konflikt: 1x/min neu
                    if ip and (ip != self.ip or (self.proc is None and retry)):
                        self._kill()
                        self.ip = ip
                        self.proc = subprocess.Popen(["avahi-publish", "-a", "-R", self.name, ip],
                                                     stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                        if self._failed_ip is None:
                            log(f"mDNS: {self.name} -> {ip}")
                if self.svc is None or self.svc.poll() is not None:
                    if shutil.which("avahi-publish"):
                        self.svc = subprocess.Popen(
                            ["avahi-publish", "-s", f"{self.cam_id} Kamera", "_http._tcp", str(self.port)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception as ex:
                log("mDNS:", ex)
            time.sleep(10)

    def _kill(self):
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None
