"""Zeitabgleich mit einem Zeit-Master-PC (NTP über chrony, eigenes WLAN).

Ein beliebiger PC startet mit ./start-time-server.sh das WLAN „CAMZEIT“ (Passwort „CAMZEITCAMZEIT“) und
einen NTP-Server (chrony) unter 10.42.0.1. Dieser Dienst

  - sucht alle 20 s nach diesem WLAN („Zeit-Master erkannt“),
  - wechselt auf Knopfdruck (Webapp, Tray, `camrec zeit`) – oder einmal pro Systemstart automatisch, sobald
    der Master in Reichweite ist – kurz in dieses WLAN, stellt die Uhr mit chrony auf die des Masters und
    wechselt zurück (Handy-Hotspot bzw. vorheriges WLAN). Die Webapp ist dabei ca. 1 min nicht erreichbar.
  - zeigt an: nicht abgeglichen / abgeglichen um …, Abweichung beim Abgleich, geschätzter Fehler jetzt.
  - misst bei jedem Abgleich zuerst selbst (SNTP, timedrift.py), wie weit die Uhr seit dem letzten Abgleich
    weggelaufen ist, und schreibt das in <data_dir>/zeitabgleich.csv und als zeit.json in jede Aufnahme seit
    dem letzten Abgleich. Nach Aufnahmen misst der Dienst automatisch, sobald der Master wieder in Reichweite ist.

Dieser Laptop kann auch selbst Zeit-Master werden (Knopf in der Webapp, set_master): der Dienst ruft dann die
root-eigene Kopie von tools/timeserver auf (sudo -n /usr/local/sbin/camrec-timeserver start --no-watch | stop,
beides von setup.sh eingerichtet). Die WLAN-Karte spannt dann „CAMZEIT“ auf, der Handy-Hotspot ist so lange getrennt;
das Handy erreicht die Webapp im WLAN des Masters unter http://10.42.0.1.

Während einer Aufnahme wird weder das WLAN gewechselt noch die Uhr gestellt (Zeitsprung in den Daten).
Der letzte Abgleich steht in <data_dir>/.zeitsync.json und gilt bis zum nächsten Neustart des Laptops.

chrony-Befehle, die etwas ändern (online, burst, makestep), laufen über sudo; setup.sh erlaubt genau diese
in /etc/sudoers.d/camrec-chrony. Lesen (tracking, sources) geht ohne Rechte.
"""
import json
import shutil
import subprocess
import threading
import time
from contextlib import nullcontext
from pathlib import Path

from . import timedrift
from .camera import CamError, log

CLIENT_CON = "camrec-zeit"          # WLAN-Profil zum Master (von setup.sh, autoconnect aus)
MASTER_CON = "camrec-zeitmaster"    # WLAN-Profil des Masters selbst (von tools/timeserver)
TS_HELPER = "/usr/local/sbin/camrec-timeserver"           # root-eigene Kopie von tools/timeserver (setup.sh)
MASTER_CONF = Path("/etc/chrony/conf.d/camrec-master.conf")  # liegt nur da, solange der Zeit-Master läuft
MASTER_DELAY_S = 5          # vor dem WLAN-Wechsel warten, damit die Webapp den Hinweis noch anzeigen kann
DEFAULT_SSID = "CAMZEIT"
DEFAULT_SERVER = "10.42.0.1"
SCAN_S = 20                 # so oft nach dem Master-WLAN suchen
SEEN_TTL_S = 75             # so lange gilt der Master nach dem letzten Sehen als „erkannt“
RETRY_AUTO_S = 180          # nach einem Fehlschlag frühestens dann wieder automatisch versuchen
GOOD_OFFSET_S = 0.001       # Abgleich fertig, wenn chrony so nah am Master ist ...
SETTLE_S = 20               # ... und nach dem Stellen so lange weiter gemessen hat (besserer Gang der Uhr)
MAX_CLOCK_ERR_PPM = 1.0     # wie chrony (maxclockerror): zusätzliche Gangunsicherheit ohne Master
AUTO_AFTER_REC_S = 120      # nach dem Ende einer Aufnahme so lange warten, bevor automatisch gemessen wird


def _run(args, timeout=15):
    r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip() or f"{args[0]} Fehler {r.returncode}")
    return r.stdout


def _nm(*args, timeout=15):
    return _run(["nmcli", *args], timeout=timeout)


def boot_id():
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def parse_tracking(csv_line):
    """`chronyc -n -c tracking` -> dict (Sekunden)."""
    f = csv_line.strip().split(",")
    if len(f) < 14:
        return None
    return {"ref_id": f[0], "ref": f[1], "stratum": int(f[2]), "ref_time": float(f[3]),
            "system_s": float(f[4]), "last_offset_s": float(f[5]), "rms_offset_s": float(f[6]),
            "freq_ppm": float(f[7]), "skew_ppm": float(f[9]), "root_delay_s": float(f[10]),
            "root_dispersion_s": float(f[11]), "leap": f[13]}


def parse_sources(text):
    """`chronyc -n -c sources` -> {adresse: {"state", "reach", "offset_s", ...}}."""
    out = {}
    for line in text.splitlines():
        f = line.strip().split(",")
        if len(f) < 10:
            continue
        try:
            out[f[2]] = {"mode": f[0], "state": f[1], "stratum": int(f[3]), "reach": int(f[5], 8),
                         "offset_s": float(f[7]), "error_s": float(f[9])}
        except ValueError:
            continue
    return out


class TimeSync:
    def __init__(self, cfg, cam, settings, wifi=None, alarms=None):
        self.cam, self.settings, self.wifi, self.alarms = cam, settings, wifi, alarms
        self.ssid = cfg.get("timesync_ssid", DEFAULT_SSID)
        self.psk = cfg.get("timesync_psk", self.ssid * 2)    # nur für den Hinweis in der Webapp (Handy verbinden)
        self.server = cfg.get("timesync_server", DEFAULT_SERVER)
        self.cam_id = cfg.get("cam_id", "CAM?")
        self.data_dir = Path(cfg["data_dir"]).expanduser()
        self.state_file = self.data_dir / ".zeitsync.json"
        self.pending = 0             # Aufnahmen seit dem letzten Abgleich (Abweichung danach noch nicht gemessen)
        self.pending_settled = 0     # davon solche, deren Ende AUTO_AFTER_REC_S zurückliegt
        self.chronyc = shutil.which("chronyc") or "/usr/bin/chronyc"
        self.problem = None          # Grund, warum kein Abgleich möglich ist (fehlt etwas?)
        self.is_master = False       # dieser Laptop spannt selbst das Master-WLAN auf
        self.port = int(cfg.get("port", 80))
        self.master_problem = self._check_master_helper()   # Grund, warum er nicht per Knopf Master werden kann
        self.master_busy = False     # Zeit-Master wird gerade gestartet/beendet
        self.master_phase = ""
        self.master_error = None
        self.seen_at = 0.0           # zuletzt Master-WLAN gesehen (time.time)
        self.busy = False
        self.phase = ""
        self.error = None            # Fehler beim letzten Versuch
        self.failed_at = 0.0
        self.tracking = None
        self.last = self._load()     # letzter erfolgreicher Abgleich (seit dem Booten)
        self._lock = threading.Lock()
        self._wake = threading.Event()
        threading.Thread(target=self._loop, daemon=True, name="timesync").start()

    # ------------------------------------------------------------------ Zustand
    def _load(self):
        try:
            d = json.loads(self.state_file.read_text())
            if d.get("boot_id") == boot_id():
                return d
        except (OSError, ValueError):
            pass
        return None

    def _save(self, d):
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, indent=2))
        tmp.replace(self.state_file)

    @property
    def master_visible(self):
        return time.time() - self.seen_at < SEEN_TTL_S

    def status(self):
        now = time.time()
        tr = self.tracking
        err_ms = None
        if tr and tr["leap"] != "Not synchronised" and tr["ref"] == self.server:
            # noch im Master-WLAN: Schranke von chrony selbst
            err_ms = round((tr["root_delay_s"] / 2 + tr["root_dispersion_s"] + abs(tr["system_s"])) * 1000, 2)
        elif self.last and self.last.get("bound0_ms") is not None:
            # ohne Master meldet chrony nach ~30 s „nicht synchronisiert“; die Uhr läuft mit dem gemessenen Gang
            # weiter. Schätzung wie chrony: Fehler beim Abgleich + (Gangunsicherheit + 1 ppm) × Zeit seitdem
            ppm = (self.last.get("skew_ppm") or 0) + MAX_CLOCK_ERR_PPM
            err_ms = round(self.last["bound0_ms"] + ppm * 1e-3 * (now - self.last["at"]), 1)
        last = None
        if self.last:
            last = {k: self.last.get(k) for k in ("at", "offset_ms", "unsicherheit_ms", "rms_ms", "server",
                                                  "master_host", "drift_ppm", "since_s", "recordings")}
            last["ago_s"] = round(now - self.last["at"])
            last["before_ms"] = (self.last.get("before") or {}).get("offset_ms")
        return {
            "available": self.problem is None, "problem": self.problem,
            "ssid": self.ssid, "server": self.server, "is_master": self.is_master,
            "master_visible": self.master_visible or self.is_master,
            "master_seen_ago_s": round(now - self.seen_at) if self.seen_at else None,
            "synced": self.last is not None, "last": last, "pending_recordings": self.pending,
            "busy": self.busy, "phase": self.phase, "error": self.error,
            "ref": tr["ref"] if tr else None, "error_bound_ms": err_ms,
            "auto": bool(self.settings.values.get("auto_timesync", True)),
            "master": {"available": self.master_problem is None, "problem": self.master_problem,
                       "busy": self.master_busy, "phase": self.master_phase, "error": self.master_error,
                       "psk": self.psk,
                       "url": f"http://{self.server}" + ("" if self.port == 80 else f":{self.port}")},
        }

    def summary(self):
        """Für meta.json einer Aufnahme."""
        s = self.status()
        d = {k: s[k] for k in ("synced", "ref", "error_bound_ms", "is_master", "server")}
        d["last"] = dict(self.last, boot_id=None) if self.last else None
        d["note"] = ("error_bound_ms: geschätzte Obergrenze der Abweichung zur Uhr des Zeit-Masters beim Start "
                     "dieses Teils; Zeitstempel t_s = Gerätezeit der Kamera, von librealsense auf die Uhr des "
                     "Laptops abgebildet (global time)")
        return d

    # ------------------------------------------------------------------ Hintergrund
    def _check_setup(self):
        if shutil.which("chronyc") is None:
            return "chrony ist nicht installiert – ./setup.sh erneut ausführen"
        if shutil.which("nmcli") is None:
            return "nmcli fehlt"
        try:
            _nm("-g", "connection.id", "connection", "show", CLIENT_CON)
        except Exception:
            if not self.is_master:
                return f"WLAN-Profil {CLIENT_CON} fehlt – ./setup.sh erneut ausführen"
        return None

    def _check_master_helper(self):
        if not Path(TS_HELPER).exists():
            return f"{TS_HELPER} fehlt – ./setup.sh erneut ausführen"
        try:
            _run(["/usr/bin/sudo", "-n", "-l", TS_HELPER, "stop"], timeout=5)
        except Exception:
            return "sudo-Regel für den Zeit-Master fehlt – ./setup.sh erneut ausführen"
        return None

    def in_master_net(self, ip):
        """Client im WLAN, das dieser Laptop als Zeit-Master aufspannt (10.42.0.0/24)?"""
        return self.is_master and ip.rpartition(".")[0] == self.server.rpartition(".")[0]

    def _active_cons(self):
        out = []
        for line in _nm("-t", "-f", "NAME,TYPE,DEVICE", "connection", "show", "--active").splitlines():
            parts = line.replace("\\:", "\0").split(":")
            if len(parts) >= 3:
                out.append(tuple(p.replace("\0", ":") for p in parts[:3]))
        return out

    def _scan(self):
        out = _nm("-t", "-f", "SSID", "device", "wifi", "list", "--rescan", "auto", timeout=30)
        return any(s.replace("\\:", ":") == self.ssid for s in out.splitlines())

    def _read_tracking(self):
        try:
            self.tracking = parse_tracking(_run([self.chronyc, "-n", "-c", "tracking"], timeout=5))
        except Exception:
            self.tracking = None
        return self.tracking

    def _cleanup_stale_master(self):
        """Zeit-Master-Einstellung von chrony übrig, das WLAN aber aus (z. B. Neustart als Master): aufräumen,
        sonst folgt die Uhr nicht mehr dem Master und dieser Laptop gibt weiter seine eigene Zeit aus."""
        try:
            if not MASTER_CONF.exists() or self.master_problem:
                return
            if MASTER_CON in [c[0] for c in self._active_cons()]:
                return
            log("Zeit: Zeit-Master-Einstellung übrig, WLAN aber aus – räume auf")
            self._helper("stop")
        except Exception as ex:
            log("Zeit: Aufräumen Zeit-Master:", ex)

    def _helper(self, *args, timeout=150):
        r = subprocess.run(["/usr/bin/sudo", "-n", TS_HELPER, *args], capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            lines = [ln.strip() for ln in (r.stderr + "\n" + r.stdout).splitlines() if ln.strip()]
            msg = next((ln for ln in reversed(lines) if ln.startswith("FEHLER")), lines[-1] if lines else "")
            raise RuntimeError(msg.removeprefix("FEHLER: ") or f"camrec-timeserver {args[0]}: Fehler {r.returncode}")
        return r.stdout

    def _loop(self):
        announced = False
        self._cleanup_stale_master()
        while True:
            try:
                names = [c[0] for c in self._active_cons()]
                self.is_master = MASTER_CON in names
                self.problem = self._check_setup()
                # während einer Aufnahme nicht scannen (kann die Verbindung zum Handy kurz stören)
                if not self.busy and not self.master_busy and not self.cam.want_recording:
                    if CLIENT_CON in names or self.is_master or self._scan():
                        if not self.master_visible and not self.last and not announced and not self.is_master:
                            announced = True
                            log(f"Zeit: Zeit-Master (WLAN {self.ssid}) erkannt")
                            if self.alarms:
                                self.alarms.speaker.say("info", "Zeit-Master gefunden.")
                        self.seen_at = time.time()
                if self.problem is None:
                    self._read_tracking()
                since = self.last["at"] if self.last else timedrift.boot_time()
                now = time.time()
                recs = [r for r in timedrift.recordings_between(self.data_dir, since, now)
                        if r["end"] and not r["master"]]
                self.pending = len(recs)
                self.pending_settled = sum(1 for r in recs if now - r["end"] >= AUTO_AFTER_REC_S)
                if self._want_auto():
                    self.start(auto=True)
            except Exception as ex:
                log("Zeit:", ex)
            self._wake.wait(SCAN_S)
            self._wake.clear()

    def _want_auto(self):
        return (self.settings.values.get("auto_timesync", True) and self.problem is None and not self.busy
                and not self.master_busy
                and not self.is_master and (self.last is None or self.pending_settled > 0) and self.master_visible
                and not self.cam.want_recording and time.time() - self.failed_at > RETRY_AUTO_S)

    # ------------------------------------------------------------------ Abgleich
    def start(self, auto=False):
        """Abgleich im Hintergrund starten. Wirft CamError, wenn es gerade nicht geht."""
        if self.is_master:
            raise CamError("Dieser Laptop ist selbst der Zeit-Master")
        if self.problem:
            raise CamError(self.problem)
        if self.cam.want_recording:
            raise CamError("Nicht während einer Aufnahme (WLAN-Wechsel und Zeitsprung) – erst stoppen")
        with self._lock:
            if self.busy:
                return False
            if self.master_busy:
                raise CamError("Zeit-Master wird gerade gestartet oder beendet")
            self.busy, self.error, self.phase = True, None, "Startet …"
        threading.Thread(target=self._sync, args=(auto,), daemon=True, name="timesync-run").start()
        return True

    def _sudo_chronyc(self, *args):
        try:
            _run(["/usr/bin/sudo", "-n", self.chronyc, "-n", *args], timeout=10)
        except Exception as ex:
            raise RuntimeError(f"chronyc {' '.join(args)}: {ex} (sudo-Regel fehlt? ./setup.sh erneut ausführen)")

    def _sources(self):
        return parse_sources(_run([self.chronyc, "-n", "-c", "sources"], timeout=5))

    def _sync(self, auto):
        log(f"Zeit: Abgleich mit Master {self.server} über WLAN {self.ssid}" + (" (automatisch)" if auto else ""))
        hold = self.wifi.lock if self.wifi is not None else nullcontext()
        prev, left = None, False
        try:
            self.phase = f"Wechsle gleich ins WLAN „{self.ssid}“ – Webapp ca. 1 min nicht erreichbar"
            time.sleep(4)   # die Webapp soll das noch anzeigen, bevor die Verbindung weg ist
            with hold:
                if self.cam.want_recording:
                    raise CamError("Aufnahme wurde gestartet – Abgleich abgebrochen")
                prev = next((c[0] for c in self._active_cons() if c[1] == "802-11-wireless"), None)
                if prev != CLIENT_CON:
                    self.phase = f"Verbinde mit WLAN „{self.ssid}“ …"
                    _nm("--wait", "30", "connection", "up", CLIENT_CON, timeout=40)
                # 1. messen, wie weit die Uhr weggelaufen ist – bevor chrony etwas korrigiert (chrony braucht
                #    nach dem Verbinden mehrere Sekunden für die erste Korrektur, die Messung ~2 s)
                self.phase = "Messe die Abweichung der Uhr …"
                t_conn = time.time()
                before = timedrift.sntp_measure(self.server)
                note = ""
                chk = self._read_tracking()
                if chk and chk["ref"] == self.server and chk["ref_time"] > t_conn - 1:
                    note = "chrony hatte während der Messung schon korrigiert – Abweichung evtl. zu klein"
                log(f"Zeit: Abweichung vor dem Abgleich {before['offset_ms']:+.3f} ms "
                    f"(±{before['unsicherheit_ms']:.2f} ms, {before['n']} Messungen) {note}")
                # 2. Uhr stellen
                self.phase = f"Abweichung {before['offset_ms']:+.1f} ms gemessen – stelle die Uhr …"
                self._sudo_chronyc("online")
                self._sudo_chronyc("burst", "4/8")
                deadline = time.monotonic() + 40
                while True:
                    src = self._sources().get(self.server)
                    if src and src["reach"] and src["state"] in "*+":
                        break
                    if time.monotonic() > deadline:
                        raise RuntimeError(f"Zeit-Master {self.server} antwortet nicht auf NTP "
                                           "(läuft ./start-time-server.sh?)")
                    time.sleep(1)
                if self.cam.want_recording:
                    raise CamError("Aufnahme wurde gestartet – Uhr nicht gestellt")
                self._sudo_chronyc("makestep")
                self.phase = "Messe nach …"
                t_step = time.monotonic()
                deadline = t_step + 45
                tr = None
                while time.monotonic() < deadline:
                    time.sleep(1)
                    tr = self._read_tracking()
                    ok = tr and tr["ref"] == self.server and abs(tr["last_offset_s"]) < GOOD_OFFSET_S \
                        and abs(tr["system_s"]) < GOOD_OFFSET_S
                    if ok and time.monotonic() - t_step >= SETTLE_S:
                        break
                if not tr or tr["ref"] != self.server:
                    raise RuntimeError("chrony hat den Zeit-Master nicht als Quelle übernommen")
                # 3. Rest-Abweichung nach dem Stellen, mit demselben Verfahren
                self.phase = "Messe die Rest-Abweichung …"
                try:
                    after = timedrift.sntp_measure(self.server, n=16)
                except RuntimeError as ex:
                    after = None
                    log("Zeit: Nachmessung fehlgeschlagen:", ex)
                res = timedrift.record(self.data_dir, self.cam_id, self.last, before, after, note)
                if res["recordings"]:
                    log(f"Zeit: zeit.json geschrieben für {', '.join(res['recordings'])} "
                        f"(Drift {res['drift_ppm']} ppm)")
                master_host = None
                try:
                    master_host = _run(["getent", "hosts", self.server], timeout=3).split()[1]
                except Exception:
                    pass
                self.last = {"at": time.time(), "boot_id": boot_id(), "server": self.server, "ssid": self.ssid,
                             "master_host": master_host,
                             "before": before, "after": after, "note": note,
                             "drift_ppm": res["drift_ppm"], "since_s": res["since_s"],
                             "recordings": res["recordings"],
                             "offset_ms": after["offset_ms"] if after else round(tr["last_offset_s"] * 1000, 3),
                             "unsicherheit_ms": after["unsicherheit_ms"] if after else None,
                             "rms_ms": round(tr["rms_offset_s"] * 1000, 3),
                             "stratum": tr["stratum"], "freq_ppm": round(tr["freq_ppm"], 3),
                             "skew_ppm": round(tr["skew_ppm"], 3),
                             "bound0_ms": round((tr["root_delay_s"] / 2 + tr["root_dispersion_s"]
                                                 + abs(tr["last_offset_s"])) * 1000, 3)}
                self._save(self.last)
                log(f"Zeit: abgeglichen – vorher {before['offset_ms']:+.3f} ms, jetzt {self.last['offset_ms']:+.3f} ms")
                self.phase = "Zurück ins vorige WLAN …"
                self._leave(prev)
                left = True
            if self.alarms:
                self.alarms.speaker.say("info", "Zeit gemessen und synchronisiert.")
        except Exception as ex:
            self.error = str(ex)
            self.failed_at = time.time()
            log("Zeit: Abgleich fehlgeschlagen:", ex)
            if not left:
                with hold:
                    self._leave(prev)
            if self.alarms:
                self.alarms.speaker.say("warn", "Zeitabgleich fehlgeschlagen.")
        finally:
            self.busy, self.phase = False, ""
            if self.wifi is not None:
                self.wifi.kick()

    def _leave(self, prev):
        try:
            if CLIENT_CON in [c[0] for c in self._active_cons()]:
                _nm("connection", "down", CLIENT_CON, timeout=20)
        except Exception as ex:
            log("Zeit: WLAN trennen:", ex)
        # zurück ins vorige WLAN (meist der Handy-Hotspot; sonst holt ihn der HotspotWatcher nach dem kick)
        if prev and prev != CLIENT_CON:
            try:
                _nm("--wait", "30", "connection", "up", prev, timeout=40)
            except Exception as ex:
                log(f"Zeit: zurück zu {prev}:", ex)

    # ------------------------------------------------------------------ dieser Laptop als Zeit-Master
    def set_master(self, on):
        """Zeit-Master starten (on=True) oder beenden, im Hintergrund. Wirft CamError, wenn es gerade nicht geht."""
        if self.master_problem:
            raise CamError(self.master_problem)
        if self.cam.want_recording:
            raise CamError("Nicht während einer Aufnahme (WLAN-Wechsel) – erst stoppen")
        with self._lock:
            if self.busy:
                raise CamError("Zeitabgleich läuft gerade – gleich noch einmal versuchen")
            if self.master_busy or bool(on) == self.is_master:
                return False
            self.master_busy, self.master_error = True, None
            self.master_phase = (f"Wechsle gleich ins eigene WLAN „{self.ssid}“ – Handy-Hotspot wird getrennt" if on
                                 else "Beende gleich den Zeit-Master – zurück zum Handy-Hotspot")
        threading.Thread(target=self._master_run, args=(bool(on),), daemon=True, name="timemaster").start()
        return True

    def _master_run(self, on):
        hold = self.wifi.lock if self.wifi is not None else nullcontext()
        say = self.alarms.speaker.say if self.alarms else (lambda *a: None)
        try:
            time.sleep(MASTER_DELAY_S)   # die Webapp soll den Hinweis noch zeigen, bevor die Verbindung weg ist
            with hold:
                if on:
                    if self.cam.want_recording:
                        raise CamError("Aufnahme wurde gestartet – Zeit-Master nicht gestartet")
                    self.master_phase = f"Starte Zeit-Master (WLAN „{self.ssid}“) …"
                    log(f"Zeit: starte Zeit-Master (WLAN {self.ssid}, NTP {self.server})")
                    try:
                        self._helper("start", "--no-watch")
                    except Exception:
                        try:                    # halb gestartet: chrony und WLAN wieder wie vorher
                            self._helper("stop")
                        except Exception as ex2:
                            log("Zeit: Aufräumen nach Fehlstart:", ex2)
                        raise
                    self.is_master = True
                    log("Zeit: dieser Laptop ist jetzt Zeit-Master")
                    say("info", "Zeit-Master gestartet.")
                else:
                    self.master_phase = "Beende Zeit-Master …"
                    log("Zeit: beende Zeit-Master")
                    self._helper("stop")
                    self.is_master = False
                    log("Zeit: Zeit-Master beendet")
                    say("info", "Zeit-Master beendet.")
        except Exception as ex:
            self.master_error = str(ex)
            log("Zeit: Zeit-Master " + ("starten" if on else "beenden") + " fehlgeschlagen:", ex)
            say("warn", "Zeit-Master " + ("starten" if on else "beenden") + " fehlgeschlagen.")
        finally:
            self.master_busy, self.master_phase = False, ""
            if self.wifi is not None:
                self.wifi.kick()
            self._wake.set()
