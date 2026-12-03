"""Wechselt auf den Handy-Hotspot, sobald er in Reichweite ist.

NetworkManager verbindet sich von selbst nur, wenn gerade kein anderes WLAN aktiv ist; eine höhere
autoconnect-priority wirft ein bestehendes WLAN (z. B. eduroam) nicht raus. Daher prüft dieser Thread
regelmäßig, ob die SSID sichtbar ist, und aktiviert dann die Verbindung camrec-<ID> selbst.
"""
import shutil
import subprocess
import threading
import time

from .camera import log


def _nm(*args, timeout=10):
    r = subprocess.run(["nmcli", *args], capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip())
    return r.stdout


class HotspotWatcher:
    def __init__(self, cam_id, interval=15):
        self.con = f"camrec-{cam_id}"
        self.interval = interval
        self.ssid = None
        self.ip = None          # IPv4 im Hotspot-Netz, solange verbunden
        self.device = None
        self._last_msg = None
        if shutil.which("nmcli") is None:
            log("nmcli fehlt – Hotspot wird nicht automatisch gewählt")
            return
        try:
            self.ssid = _nm("-g", "802-11-wireless.ssid", "connection", "show", self.con).strip()
        except Exception:
            log(f"WLAN-Verbindung {self.con} nicht vorhanden (setup.sh ausführen) – Hotspot-Wechsel aus")
            return
        try:
            self.device, self.ip = self._active()  # sofort, damit mDNS gleich die Hotspot-IP nimmt
        except Exception:
            pass
        threading.Thread(target=self._loop, daemon=True, name="hotspot").start()

    def _say(self, msg):
        if msg != self._last_msg:
            log(msg)
            self._last_msg = msg

    def _active(self):
        """(device, ip) der aktiven Hotspot-Verbindung oder (None, None)."""
        for line in _nm("-t", "-f", "NAME,DEVICE", "connection", "show", "--active").splitlines():
            name, _, dev = line.rpartition(":")
            if name.replace("\\:", ":") == self.con:
                ip = None
                for addr in _nm("-g", "IP4.ADDRESS", "device", "show", dev).replace("|", "\n").split():
                    ip = addr.split("/")[0]
                    break
                return dev, ip
        return None, None

    def _visible(self):
        out = _nm("-t", "-f", "SSID", "device", "wifi", "list", "--rescan", "auto", timeout=30)
        return any(s.replace("\\:", ":") == self.ssid for s in out.splitlines())

    def _loop(self):
        while True:
            try:
                self.device, self.ip = self._active()
                if self.device:
                    self._say(f"WLAN: mit Hotspot {self.ssid} verbunden ({self.device}, {self.ip})")
                elif self._visible():
                    self._say(f"WLAN: Hotspot {self.ssid} in Reichweite – verbinde")
                    _nm("--wait", "30", "connection", "up", self.con, timeout=40)
                    self.device, self.ip = self._active()
                    if self.device:
                        self._say(f"WLAN: mit Hotspot {self.ssid} verbunden ({self.device}, {self.ip})")
                else:
                    self._say(f"WLAN: Hotspot {self.ssid} nicht in Reichweite")
            except Exception as ex:
                self._say(f"WLAN: {ex}")
            time.sleep(self.interval)
