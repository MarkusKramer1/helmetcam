"""Aufnahmen lesen.

    from camrec.reader import Recording
    r = Recording("~/camrec_data/CAM1_20261203_101500")
    for t, bgr in r.images("color"):          ...   # BGR uint8, 1280x800
    for t, z in r.images("depth", t0, t1):    ...   # uint16 in depth units (mm), 1280x720
    t, gyro = r.imu("gyro"); t, acc = r.imu("accel")  # rad/s bzw. m/s², Kamera-IMU-Achsen
    ts, get = r.depth_frames(); z = get(k)              # wahlfreier Zugriff (vorwärts schnell)

Zeiten: globale Gerätezeit in Sekunden (Host-Uhr-Domäne der librealsense, über alle Streams konsistent).
Kalibrierung (Intrinsik, Extrinsik, depth_scale) steht in r.meta.

Mehrere Kameras auf eine Zeit bringen (Zeit-Master, siehe README „Zeitabgleich“):
    t_master = r.to_master(t)      # Laptop-Uhr -> Uhr des Zeit-Masters, aus zeit.json (Drift-Modell)
    r.zeit                         # zeit.json oder None (Abweichung danach noch nicht gemessen)
Benötigt ffmpeg im PATH.
"""
import json
import subprocess
from pathlib import Path

import numpy as np


class _VideoDecoder:
    BYTES = {"bgr24": 3, "gray16le": 2, "gray": 1}

    def __init__(self, path, w, h, fps, pix_fmt, i0=0, post=None):
        self.w, self.h, self.pix, self.post = w, h, pix_fmt, post
        self.size = w * h * self.BYTES[pix_fmt]
        seek = ["-ss", f"{(i0 - 0.5) / fps:.6f}"] if i0 > 0 else []
        self.proc = subprocess.Popen(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", *seek, "-i", str(path),
             "-map", "0:v:0", "-f", "rawvideo", "-pix_fmt", pix_fmt, "pipe:1"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=self.size)
        self.i = i0

    def read(self):
        buf = self.proc.stdout.read(self.size)
        if len(buf) < self.size:
            return None
        self.i += 1
        a = np.frombuffer(buf, np.uint16 if self.pix == "gray16le" else np.uint8)
        img = a.reshape(self.h, self.w, 3) if self.pix == "bgr24" else a.reshape(self.h, self.w)
        return self.post(img) if self.post is not None else img

    def close(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.stdout.close()
        self.proc.wait()


def disparity_to_depth(code, k):
    """Disparitätscode -> Tiefe in depth units (exakte Umkehrung der Kodierung beim Aufnehmen)."""
    z = np.zeros(code.shape, np.uint16)
    m = code > 0
    z[m] = np.minimum(np.rint(k / code[m]), 65535)
    z[code == 65535] = 65535
    return z


class Recording:
    ALIASES = {"color": "color", "color_0": "color", "depth": "depth", "depth_0": "depth",
               "accel": "accel", "accel_0": "accel", "gyro": "gyro", "gyro_0": "gyro"}

    def __init__(self, rec_dir):
        self.dir = Path(rec_dir).expanduser()
        self.meta = json.loads((self.dir / "meta.json").read_text())
        self.files = self.meta["files"]
        self._ts = {}
        zp = self.dir / "zeit.json"
        self.zeit = json.loads(zp.read_text()) if zp.exists() else None

    def time_offset(self, t):
        """Abweichung Laptop-Uhr − Master-Uhr in Sekunden zur Laptop-Zeit t (Skalar oder Array)."""
        if self.zeit is None and (self.meta.get("timesync") or {}).get("is_master"):
            return np.zeros_like(np.asarray(t, dtype=float))   # Laptop war selbst der Zeit-Master
        if self.zeit is None:
            raise ValueError(f"{self.dir.name}: keine zeit.json – Abweichung nach der Aufnahme nicht gemessen "
                             "(Laptop mit dem Zeit-Master abgleichen: Webapp, Tray oder `camrec zeit`)")
        m = self.zeit["modell"]
        return m["a_s"] + m["b"] * (np.asarray(t, dtype=float) - m["t0"])

    def to_master(self, t):
        """Zeitstempel (Laptop-Uhr, z. B. aus timestamps()/imu()) -> Uhr des Zeit-Masters."""
        return np.asarray(t, dtype=float) - self.time_offset(t)

    def _name(self, key):
        return self.ALIASES[key.lower()]

    def timestamps(self, key):
        """Zeitstempel [s] aller Bilder eines Streams ('color' / 'depth')."""
        n = self._name(key)
        if n not in self._ts:
            self._ts[n] = np.loadtxt(self.dir / self.files[n]["timestamps"], delimiter=",", skiprows=1,
                                     usecols=2, ndmin=1)
        return self._ts[n]

    def first_record_time(self, key):
        return float(self.timestamps(key)[0])

    def _decoder(self, n, i0):
        f = self.files[n]
        post = None
        if f.get("encoding") == "disparity":
            k = float(f["disparity_k"])
            post = lambda code: disparity_to_depth(code, k)  # noqa: E731
        return _VideoDecoder(self.dir / f["video"], f["width"], f["height"], f["fps"], f["decode_pix_fmt"], i0, post)

    def images(self, key, t_from=None, t_to=None, step=1):
        """Liefert (t_s, Bild) im Zeitfenster [t_from, t_to]; Farbe BGR, Tiefe uint16."""
        n = self._name(key)
        t = self.timestamps(n)
        i0 = int(np.searchsorted(t, t_from)) if t_from is not None else 0
        i1 = int(np.searchsorted(t, t_to, "right")) if t_to is not None else len(t)
        if i0 >= i1:
            return
        dec = self._decoder(n, i0)
        try:
            for i in range(i0, i1):
                img = dec.read()
                if img is None:
                    break
                if (i - i0) % step == 0:
                    yield float(t[i]), img
        finally:
            dec.close()

    def imu(self, key):
        """(t_s, xyz) für 'accel' (m/s²) bzw. 'gyro' (rad/s)."""
        a = np.loadtxt(self.dir / self.files["imu"][self._name(key)], delimiter=",", skiprows=1, ndmin=2)
        return a[:, 0], a[:, 1:4]

    def events(self):
        """Zeitmarken: Liste (host_time_s, device_time_s, label)."""
        p = self.dir / "events.csv"
        if not p.exists():
            return []
        rows = p.read_text().splitlines()[1:]
        return [(float(r.split(",")[0]), float(r.split(",")[1] or "nan"), r.split(",", 2)[2]) for r in rows if r]

    def depth_frames(self):
        """(t_s, get) – get(k) liefert Tiefenbild k; vorwärts schnell, Rücksprünge starten den Decoder neu."""
        t = self.timestamps("depth")
        state = {"dec": None, "k": -1, "img": None}

        def get(k):
            if k == state["k"]:
                return state["img"]
            dec = state["dec"]
            if dec is None or k < dec.i or k - dec.i > 30:
                if dec is not None:
                    dec.close()
                dec = state["dec"] = self._decoder("depth", k)
            img = None
            while dec.i <= k:
                img = dec.read()
                if img is None:
                    raise IndexError(f"Tiefenbild {k} nicht im Video")
            state["k"], state["img"] = k, img
            return img
        return t, get
