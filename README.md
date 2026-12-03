# helmetcam – RealSense-Helmkamera mit Handy-Steuerung

Aufnahme einer Intel RealSense D455 (Farbe 1280×800, Tiefe 1280×720, IMU) von einem Laptop im Rucksack,
gesteuert über eine Webapp im Handy-Browser. Fünf Setups: **CAM1 … CAM5**.

```
 Kamera (Helm) ──USB 3──> Laptop (Rucksack, zugeklappt) ──WLAN──> Handy-Hotspot "CAM3"
                                                                      │
                                              Browser: http://cam3-pc.local
```

- **Vorschau** mit AprilTag-Erkennung (36h11, Abstand), Tiefenbild, IMU-Verlauf, Aufnahmestatus
- **Start / Stopp / Zeitmarke** per Knopf, Restzeit nach freiem Speicher, Akkustand
- **Effizient**: Farbe als HEVC über die GPU (VAAPI/NVENC, sonst x264), Tiefe verlustfrei als Disparität
  (FFV1) → ca. **3–4 MB/s, ~12–15 GB pro Stunde** statt ~110 GB roh. Kamera aus, solange niemand
  zuschaut und nicht aufgenommen wird.
- **Robust**: läuft als Systemdienst ab dem Booten, blockiert Ruhezustand und Deckel-Schalter, verbindet sich
  nach einem Wackelkontakt am Kamerakabel selbst neu und nimmt als `…_teil2` weiter auf, stoppt
  rechtzeitig bevor der Speicher voll ist.

## Einrichtung (einmal pro Laptop, ~5 min)

Voraussetzung: Ubuntu 22.04/24.04, Internet, sudo-Rechte.

```bash
git clone https://github.com/MarkusKramer1/helmetcam.git ~/helmetcam
cd ~/helmetcam
./setup.sh CAM3
```

`setup.sh` installiert Pakete und Python-Umgebung, richtet den Kamerazugriff ein, legt die WLAN-Verbindung zum
Hotspot **CAM3** (Passwort **CAM3CAM3**) an und startet den Dienst `camrec`. Erneut ausführen ist unbedenklich,
z. B. um einem Laptop eine andere ID zu geben.

| ID   | Hotspot-Name | Passwort   | Webapp                 |
|------|--------------|------------|------------------------|
| CAM1 | `CAM1`       | `CAM1CAM1` | http://cam1-pc.local   |
| CAM2 | `CAM2`       | `CAM2CAM2` | http://cam2-pc.local   |
| CAM3 | `CAM3`       | `CAM3CAM3` | http://cam3-pc.local   |
| CAM4 | `CAM4`       | `CAM4CAM4` | http://cam4-pc.local   |
| CAM5 | `CAM5`       | `CAM5CAM5` | http://cam5-pc.local   |

(WLAN-Passwörter brauchen mindestens 8 Zeichen, daher die doppelte ID. Der Webname endet auf `-pc`, weil ein
iPhone mit dem Namen `CAM3` im Netz selbst schon `cam3.local` heißt.)

Optionen: `PSK=anderesPasswort ./setup.sh CAM3`, `PORT=8080 …`, `DATA_DIR=/media/ssd/camrec …`,
`LID_IGNORE=1 …` (Deckel-Schalter dauerhaft ignorieren, falls das Blockieren nicht klappt).

## Im Feld

1. **Handy-Hotspot einschalten**: Name `CAM3`, Passwort `CAM3CAM3`.
   iPhone: Einstellungen → Allgemein → Info → Name = `CAM3`; beim Hotspot „Kompatibilität maximieren“ an.
2. **Kamera** per USB-3-Kabel anstecken (blauer Port / SS-Symbol), Laptop einschalten bzw. aufwecken,
   zuklappen, in den Rucksack. Der Laptop verbindet sich von selbst, auch aus einem anderen WLAN heraus
   (der Dienst prüft alle 15 s, ob der Hotspot sichtbar ist).
3. Im Handy-Browser **`cam3-pc.local`** öffnen → Vorschau prüfen (AprilTag, Tiefe, IMU) → **Aufnahme starten**.
4. Unterwegs: **⚑ Marke** setzt eine Zeitmarke. Die Seite darf geschlossen werden, die Aufnahme läuft weiter.
5. **Aufnahme stoppen** in der Webapp. Daten liegen in `~/camrec_data/CAM3_<datum>_<zeit>/`.

Startet man eine Aufnahme ohne Handy: `camrec start` / `camrec stop` im Terminal.

**Android:** Nicht jeder Android-Browser kann `.local`-Adressen auflösen. Falls `cam3-pc.local` nicht lädt:
die IP des Laptops nehmen (Hotspot-Einstellungen → verbundene Geräte, oder am Laptop `hostname -I`),
alternativ Firefox oder eine mDNS-/Bonjour-Browser-App. Auf dem iPhone funktioniert `cam3-pc.local` direkt.

## Töne und Alarme

Der Laptop meldet sich über seine Lautsprecher (Ton + Ansage auf Deutsch), auch wenn er stumm geschaltet ist:
Für Warnungen und Alarme wird kurz auf `sound_volume` (Standard 100 %) gestellt, danach zurück.

| Ton | Wann |
|---|---|
| kurze Melodie + „Kamera 3 bereit“ | Dienst gestartet (nach dem Booten) |
| kurze Melodie + „Mit dem Handy verbunden“ | Hotspot gefunden |
| kurze Melodie + „Aufnahme läuft“ / „Aufnahme gestoppt“ | Start / Stopp |
| einzelner Ton | Marke gesetzt |
| kurze Melodie + „Kamera angeschlossen“ / 3 Pieptöne + „Kamera getrennt“ | Kamera ein-/ausgesteckt (immer, auch ohne Aufnahme); an USB 2 kommt eine Warnung |
| **3 Pieptöne** + Warnung, alle 1–5 min wiederholt | Bildrate zu niedrig, IMU ohne Daten, Laptop kommt nicht hinterher (Bilder verworfen), Speicher < 10 min, Akku ≤ 15 % |
| **Sirene** + Alarm, alle 20–30 s wiederholt | Kamera während der Aufnahme getrennt, Aufnahme vom Dienst gestoppt (Speicher voll, Encoder-Fehler, Akku ≤ 5 %), Dienst war abgestürzt |

- **Behoben** → Ansage hört auf („Kamera wieder verbunden. Aufnahme läuft weiter.“).
- **Quittieren** in der Webapp stoppt die Wiederholungen. Der Alarm bleibt sichtbar, bis er behoben ist.
- **Absturz oder Hänger** des Dienstes: systemd startet ihn neu (Hänger nach 60 s). Eine laufende Aufnahme wird
  als nächster Teil fortgesetzt.
- **Webapp**: Alarme als rote Leiste, „Ton testen“-Knopf, Ton-Status. Antwortet der Laptop nicht mehr, zeigt die
  Seite „Keine Verbindung zum Laptop“, piept und vibriert (Android). Das klappt nur bei offener Seite und
  eingeschaltetem Bildschirm. Den Ton am Handy erlaubt der Browser erst nach einer Berührung der Seite.
- Abschalten: `"sound": false` in `/etc/camrec.json`, dann `camrec restart`.

## Tray-Symbol am Laptop

Oben rechts in der Desktop-Leiste (startet bei der Anmeldung, im App-Menü als „Helmkamera CAMn“):

- **Symbolfarbe:** grau = bereit (Kamera aus), grün = Vorschau, Kamera mit rotem Punkt + Dauer = Aufnahme,
  gelb = Warnung, rot = Alarm/Fehler, durchgestrichen = Dienst läuft nicht.
- **Menü:** Zustand, Kamera (angesteckt? USB 3?), Hotspot, Speicher/Akku, aktive Alarme;
  Aufnahme starten/stoppen, Marke, Alarm quittieren, Webapp öffnen.
- **Einstellungen:** Töne an/aus, auch Infos ansagen, Lautstärke bei Alarmen, Ton testen,
  automatisch mit dem Hotspot verbinden, Ruhezustand blockieren (**immer** für den Rucksack /
  **nur während Aufnahme** / nie). Gespeichert in `~/camrec_data/.einstellungen.json`, gelten sofort.
- **Dienst:** Aufnahmeordner öffnen, Log anzeigen, Dienst neu starten, Helmkamera ausschalten.

## Laptop normal nutzen (aus- und einschalten)

Wird der Laptop zwischendurch normal genutzt, die Helmkamera ganz ausschalten. Sie bleibt dann auch nach einem
Neustart aus:

```bash
./turn-off.sh      # oder: camrec off, oder Tray-Symbol → Dienst → Helmkamera ausschalten
./turn-on.sh       # oder: camrec on,  oder App-Menü → „Helmkamera einschalten“
```

**Aus** heißt: kein Dienst und keine Webapp (Port frei), keine Ansagen, Ruhezustand und Deckel verhalten sich normal,
kein automatischer Wechsel auf den Handy-Hotspot (eine bestehende Hotspot-Verbindung wird getrennt), kein
Tray-Symbol. Eine laufende Aufnahme wird vorher sauber beendet. Beide brauchen einmal das sudo-Passwort.
Eingerichtet bleiben Python-Umgebung, Kamera-Rechte (udev) und Hotspot-Profil, darum ist **on** sofort wieder
einsatzbereit. Alles entfernen: `./uninstall.sh`.

## Fernwartung mit Claude (Tab „Claude“)

Fehlersuche und Reparaturen vom Handy aus: im Tab **Claude** direkt mit Claude Code auf dem Laptop schreiben.

- **Einrichten (einmal):** Claude Code steckt im Python-Paket `claude-agent-sdk` (installiert `setup.sh`).
  **Anmelden** → „Anmeldeseite öffnen“, mit dem eigenen Claude-Konto (Abo) anmelden, den angezeigten Code in der
  Webapp einfügen.
- **Chat:** Claude arbeitet im Repo-Ordner, liest Log und Status selbst (`camrec log`, `camrec status`, …).
  Alles, was etwas verändert (Befehle, Dateien), erscheint vorher als Karte: **Erlauben** / **Immer** (dieses
  Werkzeug für das Gespräch) / **Ablehnen**. **Stopp** bricht ab, **Neues Gespräch** löscht den Verlauf.
- **sudo:** Für jeden einzelnen sudo-Befehl zeigt die Webapp den Befehl und fragt das Passwort des Laptops ab.
  Es wird nur an diesen einen sudo-Aufruf übergeben (`SUDO_ASKPASS`, `sudo -k`) und nirgends gespeichert.
  Ablehnen → der Befehl läuft nicht.
- `camrec restart` geht ohne Passwort. Der Verlauf und das Gespräch überstehen den Neustart.
- Der Tab ist nur aus dem Handy-Hotspot (WPA2) erreichbar, nicht aus anderen Netzen (z. B. eduroam).

## Daten

```
CAM3_20261203_101500/
  color.mkv  color.csv     Farbe 1280×800 @15 fps (HEVC/H.264), Zeile i der CSV = Bild i
  depth.mkv  depth.csv     Tiefe 1280×720 @15 fps, verlustfrei (FFV1), als Disparitätscode gespeichert
  imu_accel.csv            t_s,x,y,z  [m/s²]   ~250 Hz
  imu_gyro.csv             t_s,x,y,z  [rad/s]  ~200 Hz
  events.csv               Zeitmarken
  meta.json                Gerät, Intrinsik, Extrinsik, Kodierung, Zusammenfassung
```

Alle Zeitstempel `t_s` sind globale Gerätezeit in Sekunden (gemeinsame Uhr für Farbe, Tiefe, IMU).
Die Tiefe wird beim Lesen exakt in mm zurückgerechnet (`Z = round(k / code)`, `k` in `meta.json`);
das wird beim Aufnehmen für jedes Bild geprüft (`summary.depth_roundtrip_check`).

```python
from camrec.reader import Recording
r = Recording("~/camrec_data/CAM3_20261203_101500")
for t, bgr in r.images("color", step=5): ...
for t, z_mm in r.images("depth"): ...
t, gyro = r.imu("gyro")
```

Prüfen: `camrec check ~/camrec_data/CAM3_20261203_101500`
Kopieren: `rsync -a --info=progress2 cam3-laptop:camrec_data/ /ziel/`

## Befehle

```
camrec status | start | stop | mark [text] | list | log | restart | update | check <ordner> | off | on
```

`start`/`stop` betreffen die Aufnahme, `off`/`on` die ganze Helmkamera (siehe oben).

`camrec update` = `git pull` + Abhängigkeiten + Neustart des Dienstes.

## Fehlerbehebung

| Problem | Lösung |
|---|---|
| Webapp: „Kamera hängt an USB 2.x“ | USB-3-Kabel/Port verwenden; 1280×720-Tiefe + Farbe passen nicht durch USB 2 |
| „Keine RealSense-Kamera gefunden“ | Kabel prüfen; `lsusb \| grep 8086:0b` |
| `cam3-pc.local` lädt nicht | Laptop im Hotspot? (`nmcli -t -f NAME,DEVICE c show --active`), Android siehe oben |
| Laptop schläft im Rucksack ein | `systemd-inhibit --list \| grep camrec` muss eine Zeile zeigen; sonst `LID_IGNORE=1 ./setup.sh CAM3` |
| Kein Ton | Webapp → „Ton testen“; Ton-Status zeigt den Fehler. Ohne angemeldeten Benutzer geht der Ton direkt an ALSA (Gruppe `audio`, wird von `setup.sh` gesetzt) |
| Log ansehen | `camrec log` bzw. `journalctl -u camrec` |

Entfernen: `./uninstall.sh` (Aufnahmen bleiben erhalten).

## Aufbau

```
camrec/camera.py     Kameradienst: Zustände, Aufnahme, Wiederverbindung, Vorschau, mDNS-Name
camrec/alarm.py      Töne, Sprachansagen, aktive Alarme
camrec/wifi.py       Wechsel auf den Handy-Hotspot
camrec/claude.py     Claude Code anmelden (Tab „Claude“)
camrec/settings.py   Einstellungen zur Laufzeit, Ruhezustand blockieren
tray/                Tray-Symbol (GTK/AppIndicator, System-Python)
camrec/chat.py       Chat mit Claude Code, Freigaben, sudo über die Webapp (tools/askpass)
camrec/encoders.py   ffmpeg-Writer, Encoder-Erkennung, Disparitäts-Kodierung, IMU-CSV
camrec/server.py     HTTP-Server + API (nur Standardbibliothek)
camrec/web/          Webapp (eine HTML-Datei, keine externen Abhängigkeiten)
camrec/reader.py     Aufnahmen lesen
tools/               camrec-CLI, check_recording.py
setup.sh             Einrichtung (Pakete, udev, WLAN, polkit, systemd)
```

API: `GET /api/status`, `GET /api/color.jpg`, `GET /api/depth.jpg`, `GET /api/recordings`,
`POST /api/start`, `POST /api/stop`, `POST /api/mark?label=…`, `POST /api/ack`, `POST /api/soundtest`, `GET|POST /api/settings`,
`GET /api/claude`, `POST /api/claude/{install,login,stop,send}`, `GET /api/claude/chat?since=`,
`POST /api/claude/chat/{send,answer,interrupt,reset}` (nur aus dem Hotspot).
