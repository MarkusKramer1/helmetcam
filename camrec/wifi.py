"""Wechselt auf den Handy-Hotspot, sobald er in Reichweite ist.

NetworkManager verbindet sich von selbst nur, wenn gerade kein anderes WLAN aktiv ist; eine höhere
autoconnect-priority wirft ein bestehendes WLAN (z. B. eduroam) nicht raus. Daher prüft dieser Thread
regelmäßig, ob die SSID sichtbar ist, und aktiviert dann die Verbindung camrec-<ID> selbst.

Pausiert, solange der Zeitabgleich (timesync.py) .lock hält oder dieser Laptop selbst das Zeit-Master-WLAN
aufspannt (Verbindung camrec-zeitmaster, siehe tools/timeserver).
"""
import ipaddress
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
    def __init__(self, cam_id, interval=15, on_connect=None):
        self.con = f"camrec-{cam_id}"
        self.on_connect = on_connect
        self.enabled = True     # False: nur beobachten, nicht selbst auf den Hotspot wechseln
        self.interval = interval
        self.ssid = None
        self.ip = None          # IPv4 im Hotspot-Netz, solange verbunden
        self.net = None         # Hotspot-Netz (ipaddress.IPv4Network), z. B. 172.20.10.0/28
        self.device = None
        self._last_msg = None
        self.lock = threading.Lock()        # hält der Zeitabgleich, solange er im Master-WLAN ist
        self._wake = threading.Event()
        self.master_ap = False              # dieser Laptop ist der Zeit-Master (WLAN belegt)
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

    def kick(self):
        """Gleich prüfen statt erst nach dem Intervall (z. B. nach dem Zeitabgleich)."""
        self._wake.set()

    def _active(self):
        """(device, ip) der aktiven Hotspot-Verbindung oder (None, None)."""
        lines = _nm("-t", "-f", "NAME,DEVICE", "connection", "show", "--active").splitlines()
        self.master_ap = any(ln.rpartition(":")[0] == "camrec-zeitmaster" for ln in lines)
        for line in lines:
            name, _, dev = line.rpartition(":")
            if name.replace("\\:", ":") == self.con:
                ip = None
                for addr in _nm("-g", "IP4.ADDRESS", "device", "show", dev).replace("|", "\n").split():
                    ip = addr.split("/")[0]
                    self.net = ipaddress.ip_interface(addr).network
                    break
                return dev, ip
        self.net = None
        return None, None

    def in_hotspot(self, client_ip):
        try:
            return self.device is not None and self.net is not None and ipaddress.ip_address(client_ip) in self.net
        except ValueError:
            return False

    def _visible(self):
        out = _nm("-t", "-f", "SSID", "device", "wifi", "list", "--rescan", "auto", timeout=30)
        return any(s.replace("\\:", ":") == self.ssid for s in out.splitlines())

    def _loop(self):
        was = self.device is not None
        while True:
            try:
                with self.lock:
                    self._step()
            except Exception as ex:
                self._say(f"WLAN: {ex}")
            now = self.device is not None
            if now and not was and self.on_connect:
                self.on_connect()
            was = now
            self._wake.wait(self.interval)
            self._wake.clear()

    def _step(self):
        self.device, self.ip = self._active()
        if not self.device:
            if not self.enabled:
                return
            if self.master_ap:
                self._say("WLAN: dieser Laptop ist Zeit-Master – kein Wechsel auf den Hotspot")
                return
            if not self._visible():
                self._say(f"WLAN: Hotspot {self.ssid} nicht in Reichweite")
                return
            self._say(f"WLAN: Hotspot {self.ssid} in Reichweite – verbinde")
            _nm("--wait", "30", "connection", "up", self.con, timeout=40)
            self.device, self.ip = self._active()
        if self.device:
            self._say(f"WLAN: mit Hotspot {self.ssid} verbunden ({self.device}, {self.ip})")
