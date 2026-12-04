#!/usr/bin/env python3
"""Tray-Icon für den Helmkamera-Dienst (oben rechts in der GNOME-Leiste).

Zeigt Zustand (Symbolfarbe, Aufnahmedauer neben dem Symbol), Kamera, Hotspot, Speicher/Akku und Alarme;
startet/stoppt Aufnahmen und ändert die wichtigsten Einstellungen. Spricht nur mit der lokalen API des
Dienstes (http://127.0.0.1:<port>), braucht also keine Rechte. Läuft mit dem System-Python
(python3-gi + gir1.2-ayatanaappindicator3-0.1), Autostart über ~/.config/autostart/camrec-tray.desktop.
"""
import fcntl
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("AyatanaAppIndicator3", "0.1")
from gi.repository import AyatanaAppIndicator3 as AI  # noqa: E402
from gi.repository import GLib, Gtk  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
ICONS = Path(__file__).resolve().parent / "icons"
STATE_TXT = {"idle": "bereit (Kamera aus)", "starting": "Kamera startet …", "preview": "Vorschau läuft",
             "recording": "AUFNAHME läuft", "reconnecting": "Kamera wird neu verbunden …", "error": "Fehler"}
AWAKE_TXT = {"always": "immer (Rucksack)", "recording": "nur während Aufnahme", "never": "nie"}


def config():
    try:
        return json.loads(Path(os.environ.get("CAMREC_CONFIG", "/etc/camrec.json")).read_text())
    except (OSError, ValueError):
        return {}


def fmt_time(s):
    s = int(s)
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


class Tray:
    def __init__(self):
        cfg = config()
        self.port = int(cfg.get("port", 80))
        self.base = f"http://127.0.0.1:{self.port}"
        self.cam_id = cfg.get("cam_id", "CAM")
        self.web = f"http://{self.cam_id.lower()}-pc.local" + ("" if self.port == 80 else f":{self.port}")
        self.data_dir = cfg.get("data_dir", str(Path.home() / "camrec_data"))
        self.st = None
        self.seen_alarms = set()
        self._updating = False

        self.ind = AI.Indicator.new("camrec-tray", "camrec-offline", AI.IndicatorCategory.HARDWARE)
        self.ind.set_icon_theme_path(str(ICONS))
        self.ind.set_status(AI.IndicatorStatus.ACTIVE)
        self.ind.set_title(f"Helmkamera {self.cam_id}")
        self._build_menu()
        self.refresh()
        GLib.timeout_add_seconds(2, self.refresh)

    # ------------------------------------------------------------------ Menü
    def _info(self, menu):
        it = Gtk.MenuItem(label="–")
        it.set_sensitive(False)
        menu.append(it)
        return it

    def _item(self, menu, label, cb):
        it = Gtk.MenuItem(label=label)
        it.connect("activate", lambda *_: cb())
        menu.append(it)
        return it

    def _check(self, menu, label, key):
        it = Gtk.CheckMenuItem(label=label)
        it.connect("toggled", lambda w: self._updating or self.set_setting(key, w.get_active()))
        menu.append(it)
        return it

    def _radio(self, menu, title, key, options):
        sub = Gtk.Menu()
        head = Gtk.MenuItem(label=title)
        head.set_submenu(sub)
        menu.append(head)
        group, items = None, {}
        for value, label in options:
            it = Gtk.RadioMenuItem.new_with_label_from_widget(group, label)
            group = it
            it.connect("toggled", lambda w, v=value: (not self._updating and w.get_active()) and self.set_setting(key, v))
            sub.append(it)
            items[value] = it
        return head, items

    def _build_menu(self):
        m = Gtk.Menu()
        self.i_state = self._info(m)
        self.i_cam = self._info(m)
        self.i_wifi = self._info(m)
        self.i_time = self._info(m)
        self.i_disk = self._info(m)
        self.i_alarms = [self._info(m) for _ in range(4)]
        m.append(Gtk.SeparatorMenuItem())
        self.i_rec = self._item(m, "● Aufnahme starten", self.toggle_recording)
        self.i_mark = self._item(m, "⚑ Marke setzen", lambda: self.post("/api/mark"))
        self.i_ack = self._item(m, "Alarm quittieren (Ansagen aus)", lambda: self.post("/api/ack"))
        self.i_tsync = self._item(m, "Zeit mit Zeit-Master synchronisieren", lambda: self.post("/api/timesync"))
        m.append(Gtk.SeparatorMenuItem())
        self._item(m, "Webapp öffnen", lambda: self.run(["xdg-open", f"http://localhost:{self.port}"]))

        sm = Gtk.Menu()
        se = Gtk.MenuItem(label="Einstellungen")
        se.set_submenu(sm)
        m.append(se)
        self.c_sound = self._check(sm, "Töne und Ansagen", "sound")
        self.c_info = self._check(sm, "Auch Infos ansagen (Start, Stopp, Kamera …)", "sound_info")
        self.r_vol_head, self.r_vol = self._radio(sm, "Lautstärke bei Alarmen", "sound_volume",
                                                  [(100, "100 %"), (75, "75 %"), (50, "50 %"),
                                                   (0, "nicht ändern (Systemlautstärke)")])
        self._item(sm, "Ton testen", lambda: self.post("/api/soundtest"))
        sm.append(Gtk.SeparatorMenuItem())
        self.c_hot = self._check(sm, f"Automatisch mit Hotspot „{self.cam_id}“ verbinden", "auto_hotspot")
        self.c_tsync = self._check(sm, "Einmal pro Start automatisch mit Zeit-Master abgleichen", "auto_timesync")
        self.r_awake_head, self.r_awake = self._radio(sm, "Ruhezustand/Deckel blockieren", "keep_awake",
                                                      list(AWAKE_TXT.items()))

        dm = Gtk.Menu()
        de = Gtk.MenuItem(label="Dienst")
        de.set_submenu(dm)
        m.append(de)
        self._item(dm, "Aufnahmeordner öffnen", lambda: self.run(["xdg-open", self.data_dir]))
        # -e mit einem einzigen String: verstehen gnome-terminal und terminator gleichermaßen
        self._item(dm, "Log anzeigen", lambda: self.run(
            ["x-terminal-emulator", "-e", "journalctl -u camrec -f -n 100"]))
        self._item(dm, "Dienst neu starten", self.restart)
        dm.append(Gtk.SeparatorMenuItem())
        self._item(dm, "Helmkamera ausschalten (auch nach Neustart) …", self.switch_off)
        m.append(Gtk.SeparatorMenuItem())
        self._item(m, "Tray-Symbol beenden", Gtk.main_quit)
        m.show_all()
        self.menu = m
        self.ind.set_menu(m)

    # ------------------------------------------------------------------ API
    def call(self, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data, method="GET" if body is None else "POST",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=3) as r:
            return json.loads(r.read() or b"{}")

    def post(self, path, body=None):
        try:
            return self.call(path, body or {})
        except urllib.error.HTTPError as ex:
            try:
                msg = json.loads(ex.read()).get("error", str(ex))
            except ValueError:
                msg = str(ex)
            self.dialog(msg)
        except Exception as ex:
            self.dialog(f"Dienst nicht erreichbar: {ex}")
        finally:
            GLib.timeout_add(300, self.refresh_once)

    def set_setting(self, key, value):
        self.post("/api/settings", {key: value})

    def run(self, argv):
        try:
            subprocess.Popen(argv, start_new_session=True)
        except OSError as ex:
            self.dialog(str(ex))

    def dialog(self, text, question=False):
        d = Gtk.MessageDialog(message_type=Gtk.MessageType.QUESTION if question else Gtk.MessageType.WARNING,
                              buttons=Gtk.ButtonsType.YES_NO if question else Gtk.ButtonsType.OK, text=text)
        d.set_title(f"Helmkamera {self.cam_id}")
        d.set_keep_above(True)
        r = d.run()
        d.destroy()
        return r == Gtk.ResponseType.YES

    def toggle_recording(self):
        st = self.st or {}
        if st.get("state") in ("recording", "reconnecting"):
            if self.dialog("Aufnahme wirklich stoppen?", question=True):
                self.post("/api/stop")
        else:
            self.post("/api/start")

    def restart(self):
        st = self.st or {}
        if st.get("state") in ("recording", "reconnecting") and not self.dialog(
                "Es läuft eine Aufnahme – sie wird beim Neustart beendet. Trotzdem neu starten?", question=True):
            return
        r = subprocess.run(["systemctl", "--no-ask-password", "restart", "camrec"], capture_output=True, text=True)
        if r.returncode != 0:
            self.dialog("Neustart nicht erlaubt: " + (r.stderr.strip() or "?"))

    def switch_off(self):
        """Ganz ausschalten (camrec off): im Terminal, weil sudo das Passwort abfragt."""
        if not self.dialog("Helmkamera ganz ausschalten?\n\nDienst, Webapp, Ansagen und Hotspot-Wechsel bleiben aus, "
                           "auch nach einem Neustart. Eine laufende Aufnahme wird sauber beendet.\n\n"
                           "Wieder einschalten: App-Menü → „Helmkamera einschalten“ oder camrec on",
                           question=True):
            return
        self.run(["x-terminal-emulator", "-e", f"{REPO}/tools/camrec off --pause"])

    # ------------------------------------------------------------------ Anzeige
    def refresh_once(self):
        self.refresh()
        return False

    def refresh(self):
        try:
            st = self.call("/api/status")
        except Exception:
            st = None
        self.st = st
        self._updating = True
        try:
            self._render(st)
        finally:
            self._updating = False
        return True

    def _render(self, st):
        if st is None:
            self.ind.set_icon_full("camrec-offline", "Dienst nicht erreichbar")
            self.ind.set_label("", "")
            self.i_state.set_label(f"{self.cam_id}: Dienst nicht erreichbar")
            for it in (self.i_cam, self.i_wifi, self.i_time, self.i_disk, *self.i_alarms):
                it.hide()
            self.i_tsync.hide()
            self.i_rec.set_sensitive(False)
            self.i_mark.set_sensitive(False)
            self.i_ack.hide()
            return
        state = st.get("state", "?")
        rec = st.get("recording")
        alarms = st.get("alarms", [])
        crit = any(a["level"] == "crit" for a in alarms)
        icon = ("camrec-alarm" if crit or state == "error" else "camrec-warn" if alarms or state == "reconnecting"
                else "camrec-recording" if state == "recording" else "camrec-preview" if state == "preview"
                else "camrec-idle")
        self.ind.set_icon_full(icon, STATE_TXT.get(state, state))
        self.ind.set_label(f"● {fmt_time(rec['elapsed_s'])}" if rec else "", "● 0:00:00")

        line = f"{self.cam_id}: {STATE_TXT.get(state, state)}"
        if rec:
            line += f" · {fmt_time(rec['elapsed_s'])} · {rec['size_mb'] / 1000:.1f} GB"
            if rec.get("part", 1) > 1:
                line += f" · Teil {rec['part']}"
        if st.get("message"):
            line += f" – {st['message']}"
        self.i_state.set_label(line)

        usb = st.get("camera_usb_mbps")
        self.i_cam.set_label("Kamera: nicht angesteckt" if usb is None else
                             f"Kamera: angesteckt (USB {'3' if usb >= 5000 else '2 – zu langsam!'})")
        self.i_cam.show()
        hs = st.get("hotspot")
        if hs:
            self.i_wifi.set_label(f"Hotspot „{hs['ssid']}“: " + (f"verbunden ({hs['ip']})" if hs["connected"]
                                                                  else "nicht verbunden"))
            self.i_wifi.show()
        else:
            self.i_wifi.hide()
        self._render_time(st.get("timesync"), state in ("recording", "reconnecting"))
        bat = st.get("battery")
        disk = f"Speicher: {st.get('disk_free_gb', '?')} GB frei"
        if rec and rec.get("remaining_min") is not None:
            disk += f" (≈ {rec['remaining_min'] // 60} h {rec['remaining_min'] % 60} min)"
        if bat:
            disk += f" · Akku {bat['percent']} %" + (" (lädt)" if bat["status"] == "Charging" else "")
        awake = st.get("settings", {}).get("keep_awake")
        if awake and not st.get("keep_awake_active") and awake != "never":
            disk += " · Ruhezustand NICHT blockiert"
        self.i_disk.set_label(disk)
        self.i_disk.show()

        for i, it in enumerate(self.i_alarms):
            if i < len(alarms):
                a = alarms[i]
                it.set_label(("⛔ " if a["level"] == "crit" else "⚠ ") + a["text"] + (" (quittiert)" if a["ack"] else ""))
                it.show()
            else:
                it.hide()
        self.i_ack.set_visible(any(not a["ack"] for a in alarms))
        for a in alarms:  # neue Alarme auch als Desktop-Meldung
            key = (a["text"], a["since"])
            if key not in self.seen_alarms:
                self.seen_alarms.add(key)
                self.run(["notify-send", "-u", "critical" if a["level"] == "crit" else "normal",
                          "-i", str(ICONS / ("camrec-alarm.svg" if a["level"] == "crit" else "camrec-warn.svg")),
                          f"Helmkamera {self.cam_id}", a["text"]])

        recording = state in ("recording", "reconnecting")
        self.i_rec.set_label("■ Aufnahme stoppen" if recording else "● Aufnahme starten")
        self.i_rec.set_sensitive(True)
        self.i_mark.set_sensitive(bool(rec))

        s = st.get("settings", {})
        if s:
            self.c_sound.set_active(bool(s.get("sound")))
            self.c_info.set_active(bool(s.get("sound_info")))
            self.c_info.set_sensitive(bool(s.get("sound")))
            vol = s.get("sound_volume")
            if vol in self.r_vol:
                self.r_vol[vol].set_active(True)
            self.r_vol_head.set_label(f"Lautstärke bei Alarmen: {vol} %" if vol else "Lautstärke bei Alarmen: System")
            self.c_hot.set_active(bool(s.get("auto_hotspot")))
            self.c_tsync.set_active(bool(s.get("auto_timesync", True)))
            aw = s.get("keep_awake")
            if aw in self.r_awake:
                self.r_awake[aw].set_active(True)
            self.r_awake_head.set_label(f"Ruhezustand blockieren: {AWAKE_TXT.get(aw, aw)}")

    def _render_time(self, t, recording):
        if not t:
            self.i_time.hide()
            self.i_tsync.hide()
            return
        if t["is_master"]:
            txt = f"Zeit: dieser Laptop ist der Zeit-Master (WLAN „{t['ssid']}“)"
        elif not t["available"]:
            txt = f"Zeit: {t['problem']}"
        elif t["busy"]:
            txt = f"Zeit: Abgleich läuft – {t['phase']}"
        elif t["synced"]:
            ago = t["last"]["ago_s"] // 60
            txt = f"Zeit: ✓ synchronisiert (vor {ago} min, {t['last']['offset_ms']:+.2f} ms)"
            if t.get("error_bound_ms") is not None:
                txt += f", Fehler jetzt ≤ ±{t['error_bound_ms']:.1f} ms"
            if t.get("pending_recordings"):
                txt += f" – {t['pending_recordings']} Aufnahme(n): Abweichung danach noch messen"
        elif t["master_visible"]:
            txt = f"Zeit: NICHT synchronisiert – Zeit-Master „{t['ssid']}“ erkannt"
        else:
            txt = "Zeit: NICHT synchronisiert – kein Zeit-Master in Reichweite"
        if t.get("error") and not t["busy"]:
            txt += f" (letzter Versuch: {t['error']})"
        self.i_time.set_label(txt)
        self.i_time.show()
        can = t["available"] and t["master_visible"] and not t["is_master"]
        self.i_tsync.set_visible(can)
        self.i_tsync.set_sensitive(can and not t["busy"] and not recording)
        self.i_tsync.set_label("Abweichung messen und neu abgleichen" if t.get("pending_recordings")
                               else "Zeit erneut mit Zeit-Master synchronisieren" if t["synced"]
                               else "Zeit mit Zeit-Master synchronisieren")


def main():
    # nur eine Instanz pro Benutzer
    lock = open(Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "camrec-tray.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("camrec-tray läuft schon")
        return 0
    Tray()
    Gtk.main()
    return 0


if __name__ == "__main__":
    sys.exit(main())
