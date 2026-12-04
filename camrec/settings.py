"""Einstellungen, die sich im Betrieb ändern lassen (Tray-Icon, Webapp) und erhalten bleiben.

Grundwerte kommen aus /etc/camrec.json (root, von setup.sh); Änderungen landen in
<data_dir>/.einstellungen.json (gehört dem Benutzer) und überschreiben die Grundwerte.
"""
import json
import shutil
import subprocess
import threading
import time
from pathlib import Path

from .camera import log

DEFAULTS = {
    "sound": True,            # Töne und Ansagen
    "sound_volume": 100,      # Lautstärke für Warnungen/Alarme (0 = nicht anfassen)
    "sound_info": True,       # auch Infos ansagen ("Aufnahme läuft", "Kamera angeschlossen", ...)
    "auto_hotspot": True,     # selbst auf den Handy-Hotspot wechseln, sobald er in Reichweite ist
    "auto_timesync": True,    # einmal pro Systemstart selbst mit dem Zeit-Master abgleichen, sobald er da ist
    "keep_awake": "always",   # Ruhezustand/Deckel blockieren: always | recording | never
}
CHOICES = {"keep_awake": ("always", "recording", "never")}


class Settings:
    def __init__(self, cfg):
        self.path = Path(cfg["data_dir"]).expanduser() / ".einstellungen.json"
        self.values = {k: cfg.get(k, v) for k, v in DEFAULTS.items()}
        try:
            self.values.update({k: v for k, v in json.loads(self.path.read_text()).items() if k in DEFAULTS})
        except (OSError, ValueError):
            pass
        cfg.update(self.values)
        self.listeners = []

    def update(self, changes):
        new = dict(self.values)
        for k, v in changes.items():
            if k not in DEFAULTS:
                raise ValueError(f"unbekannte Einstellung: {k}")
            t = type(DEFAULTS[k])
            if t is bool:
                v = v if isinstance(v, bool) else str(v).lower() in ("1", "true", "ja", "on")
            elif t is int:
                v = max(0, min(100, int(v)))
            elif k in CHOICES and v not in CHOICES[k]:
                raise ValueError(f"{k}: erlaubt sind {', '.join(CHOICES[k])}")
            new[k] = v
        changed = {k: v for k, v in new.items() if self.values.get(k) != v}
        self.values = new
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.values, indent=2))
        tmp.replace(self.path)
        if changed:
            log("Einstellungen geändert:", changed)
            for fn in self.listeners:
                fn(changed)
        return self.values


class KeepAwake:
    """Hält systemd-inhibit (Ruhezustand, Leerlauf, Deckel-Schalter) je nach Einstellung und Aufnahme."""

    def __init__(self, settings, cam):
        self.settings, self.cam = settings, cam
        self.proc = None
        self.error = None
        threading.Thread(target=self._loop, daemon=True, name="keep-awake").start()

    @property
    def active(self):
        return self.proc is not None and self.proc.poll() is None

    def _want(self):
        mode = self.settings.values["keep_awake"]
        return mode == "always" or (mode == "recording" and self.cam.want_recording)

    def _loop(self):
        while True:
            try:
                want = self._want()
                if want and not self.active:
                    self._start()
                elif not want and self.active:
                    self.proc.terminate()
                    self.proc.wait(5)
                    self.proc = None
                    log("Ruhezustand wieder erlaubt")
            except Exception as ex:
                log("keep-awake:", ex)
            time.sleep(2)

    def _start(self):
        if shutil.which("systemd-inhibit") is None:
            self.error = "systemd-inhibit fehlt"
            return
        p = subprocess.Popen(["systemd-inhibit", "--what=sleep:idle:handle-lid-switch", "--who=camrec",
                              "--why=Helmkamera bereit", "--mode=block", "sleep", "infinity"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        time.sleep(0.5)
        if p.poll() is not None:
            err = p.stderr.read().decode().strip()
            if err != self.error:
                log("Warnung: Ruhezustand konnte nicht blockiert werden:", err)
            self.error = err
            time.sleep(30)
            return
        self.proc, self.error = p, None
        log("Ruhezustand und Deckel-Schalter blockiert")

    def stop(self):
        if self.active:
            self.proc.terminate()
