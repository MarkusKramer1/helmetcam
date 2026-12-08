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

## Zeitabgleich mit dem Zeit-Master (chrony)

Damit die Aufnahmen mehrerer Kameras zeitlich zusammenpassen, stellen alle Laptops ihre Uhr nach einem **Zeit-Master**:
irgendein PC mit WLAN-Karte (auch einer der Helmkamera-Laptops) spannt ein eigenes WLAN auf und ist NTP-Server.

```
 Master-PC: ./start-time-server.sh ──> WLAN "CAMZEIT" (Passwort "CAMZEITCAMZEIT"), NTP-Server 10.42.0.1 (chrony)
                                            ▲  ~1 min, danach zurück auf den Handy-Hotspot
 Laptops CAM1 … CAM5 (chrony) ──────────────┘
```

**Am Master-PC** (Repo klonen genügt, `setup.sh` ist dort nicht nötig):

```bash
./start-time-server.sh     # chrony + WLAN einrichten und starten, danach Live-Liste der Laptops (Strg+C schließt nur die Liste)
./stop-time-server.sh      # beenden, WLAN-Karte wieder normal
tools/timeserver status    # wer hat sich die Zeit schon geholt?
```

Hat der Master Internet (z. B. LAN-Kabel), holt er sich selbst die genaue Zeit und gibt sie weiter; ohne Internet gilt seine
eigene Uhr – für den Abgleich der Kameras untereinander reicht das. Die WLAN-Karte des Masters ist währenddessen belegt.

**Ein Helmkamera-Laptop als Master, per Handy:** In der Webapp (Karte **Zeit**) gibt es den Knopf
**„Diesen Laptop zum Zeit-Master machen“**, solange kein anderer Master in Reichweite ist und keine Aufnahme läuft.
Der Laptop verlässt dann den Handy-Hotspot und spannt selbst `CAMZEIT` auf. Das Handy erreicht ihn danach nur noch dort:
Handy mit `CAMZEIT` (Passwort `CAMZEITCAMZEIT`) verbinden – den eigenen Hotspot dafür ggf. ausschalten – und
**`http://10.42.0.1`** öffnen. Dort **„Zeit-Master beenden“**: der Laptop kehrt zum Handy-Hotspot zurück
(Hotspot wieder einschalten, `camN-pc.local` öffnen). Die Webapp zeigt beides vorher an.
Aufnahmen, die der Laptop als Master macht, brauchen keine `zeit.json` (seine Uhr ist die Referenz,
`Recording.to_master()` lässt die Zeitstempel unverändert).
Dafür richtet `setup.sh` eine root-eigene Kopie `/usr/local/sbin/camrec-timeserver` samt sudo-Regel ein – nach
Änderungen an `tools/timeserver` (meldet `camrec update`) `./setup.sh CAMn` erneut ausführen.

**An den Helmkamera-Laptops** (einmal `./setup.sh CAMn` erneut ausführen, das installiert chrony):

- Der Dienst sucht alle 20 s nach dem WLAN `CAMZEIT`. Webapp (Karte **Zeit**) und Tray-Symbol zeigen:
  *nicht synchronisiert – kein Zeit-Master in Reichweite* → *Zeit-Master erkannt* → *Abgleich läuft* →
  **✓ synchronisiert** (wann, Rest-Abweichung, geschätzter Fehler seitdem).
- **Automatisch** einmal pro Systemstart, sobald der Master in Reichweite ist; jederzeit per Knopf
  **„Jetzt mit Zeit-Master synchronisieren“** (Webapp, Tray) oder `camrec zeit`.
- Ablauf: Laptop wechselt ins WLAN des Masters, **misst zuerst selbst die Abweichung seiner Uhr** (24 NTP-Anfragen,
  bevor chrony etwas korrigiert), stellt die Uhr mit chrony (`makestep`), misst ~20 s nach, misst die Rest-Abweichung,
  wechselt zurück. **Die Webapp ist dabei ca. 1 min nicht erreichbar** und zeigt „Zeitabgleich …“ statt eines Alarms.
- **Nie während einer Aufnahme** (kein WLAN-Wechsel, kein Zeitsprung in den Daten).
- Die Uhr folgt nur dem Master: die Internet-Zeitserver sind in `/etc/chrony/chrony.conf` auskommentiert (`#camrec#`),
  sonst würde ein Handy-Hotspot mit mobilen Daten die Uhr später langsam vom Master wegziehen.
  Anders: `TIMESYNC_INTERNET=1 ./setup.sh CAMn`.
- Der Abgleich gilt bis zum nächsten Neustart des Laptops (danach erneut, automatisch sobald der Master da ist).
  Jede Aufnahme speichert den Stand in `meta.json` unter `timesync`.

### Drift nach den Aufnahmen messen (Post-Dataset)

Zwischen zwei Abgleichen läuft jede Laptop-Uhr etwas weg (typisch einige ms pro Stunde). Darum **nach den Aufnahmen
alle Laptops noch einmal mit dem Zeit-Master verbinden**: Master wieder starten (oder laufen lassen) und die Laptops
in Reichweite bringen.

- **Automatisch**: Gibt es Aufnahmen seit dem letzten Abgleich, misst der Laptop ca. 2 min nach der letzten Aufnahme
  von selbst, sobald der Master in Reichweite ist. Die Webapp zeigt bis dahin „Messung offen“.
- **Per Knopf** „Abweichung messen und neu abgleichen“ (Webapp, Tray) oder `camrec zeit`.
- Gemessen wird, **wie weit die Uhr seit dem letzten Abgleich weggelaufen ist** (vor dem Stellen). Danach wird neu
  abgeglichen, die nächste Aufnahmeserie beginnt also wieder genau.
- Der Master darf zwischen Abgleich und Messung danach **nicht neu starten** und seine Uhr nicht verstellt werden
  (sonst misst man die Änderung am Master mit). Ebenso die Laptops: ein Neustart beendet den Abschnitt.

Ergebnis, zum späteren Nachlesen:

| Datei | Inhalt |
|---|---|
| `~/camrec_data/zeitabgleich.csv` | eine Zeile pro Abgleich: Zeitpunkt, Laptop, Abweichung vorher (= Drift seit dem letzten Abgleich) mit Unsicherheit, Zeit seit dem letzten Abgleich, Drift in ppm, Rest-Abweichung nachher, betroffene Aufnahmen (`;`-getrennt, z. B. für Excel/LibreOffice) |
| `<aufnahme>/zeit.json` | für jede Aufnahme zwischen Abgleich und Messung danach: Abweichung bei Start und Ende, lineares Modell zum Umrechnen |

Vorzeichen: **Abweichung = Laptop-Uhr − Master-Uhr** (positiv: Laptop geht vor). Umrechnen der Zeitstempel `t_s` auf
Master-Zeit: `t_master = t_s − (a_s + b · (t_s − t0))` mit `modell` aus `zeit.json`, oder direkt:

```python
r = Recording("~/camrec_data/CAM3_20261203_101500")
t, gyro = r.imu("gyro")
t_master = r.to_master(t)          # alle Kameras auf der Zeitachse des Zeit-Masters
```

Gab es in diesem Systemstart keinen Abgleich vor der Aufnahme, enthält `zeit.json` nur die Messung danach als konstante
Abweichung (Drift unbekannt, `modell.art` sagt das). Fehlt `zeit.json`, wurde nach der Aufnahme nicht gemessen.

Anderer WLAN-Name/Passwort: am Master `SSID=… PSK=… ./start-time-server.sh`, an den Laptops
`TIMESYNC_SSID=… TIMESYNC_PSK=… ./setup.sh CAMn`.

## Töne und Alarme

Der Laptop meldet sich über seine Lautsprecher (Ton + Ansage auf Deutsch), auch wenn er stumm geschaltet ist:
Für Warnungen und Alarme wird kurz auf `sound_volume` (Standard 100 %) gestellt, danach zurück.

| Ton | Wann |
|---|---|
| kurze Melodie + „Kamera 3 bereit“ | Dienst gestartet (nach dem Booten) |
| kurze Melodie + „Mit dem Handy verbunden“ | Hotspot gefunden |
| kurze Melodie + „Aufnahme läuft“ / „Aufnahme gestoppt“ | Start / Stopp |
| kurze Melodie + „Zeit-Master gefunden“ / „Zeit gemessen und synchronisiert“ | Zeitabgleich (3 Pieptöne + „Zeitabgleich fehlgeschlagen“ bei Fehler) |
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

### In die Nextcloud laden (MR Dynamic SLAM Dataset)

```bash
tools/upload_nextcloud.py --link https://…/s/<token>   # einmal pro Rechner: Ablage-Link (bei Markus erfragen)
tools/upload_nextcloud.py 2026-12-05 --dry-run         # zeigt Aufnahmen und was noch fehlt
tools/upload_nextcloud.py 2026-12-05                   # hochladen (abgebrochen? einfach erneut starten)
```

Ziel ist ein Nextcloud-Ablage-Link („Dateien ablegen“) auf den Ordner `helmet_cams` des Datasets, darin
`<JJJJ-MM-TT>/CAMn/<aufnahme>/` plus je Kamera und Tag `aufnahmen.csv` (Übersicht) und `zeitabgleich.csv`
(Drift-Messungen). Der Link steht nicht im Repo, nur lokal in `~/.config/helmetcam/nextcloud.json`.
Die Kamera kommt aus `meta.json`, deshalb geht es direkt auf jedem Helmkamera-Laptop oder auf einem PC mit
eingesammelten Ordnern (`--quelle /pfad/CAM3 --quelle /pfad/CAM4`). Testaufnahmen auslassen: `--min-dauer 60`;
nur einzelne Kameras: `--nur CAM2`.

Über den Link sieht man nicht, was schon oben liegt. Was hochgeladen ist, steht deshalb in
`~/.local/state/helmetcam/nextcloud_uploads.json` – diese Datei nicht löschen, sonst landen Dateien doppelt
in der Nextcloud. Dieselben Aufnahmen also nur von einem Rechner hochladen.

### Laptop danach aufräumen

```bash
./cleanup.py --dry-run      # zeigt, was gelöscht würde
./cleanup.py                # löscht nach Eingabe „löschen“; --nur-daten lässt die Software stehen
./cleanup.py 2026-12-05     # nur diesen Tag prüfen, Aufnahmen aller anderen Tage ungeprüft mitlöschen
```

Gelöscht wird eine Aufnahme nur, wenn jede Datei oben ist: bei lesbarem Freigabelink direkt auf dem Server
geprüft (Größe, SHA1), sonst über das Upload-Journal. Liegt noch etwas nur lokal, bricht das Skript ab
(`--behalten` lässt es liegen und räumt den Rest auf). Danach entfernt es die Software (`uninstall.sh`, Link,
Journal, dieses Repo) und fragt, ob Claude Code abgemeldet werden soll. Ein Repo mit nicht gepushten
Änderungen löscht es nicht.

## Befehle

```
camrec status | start | stop | mark [text] | list | log | restart | update | check <ordner> | off | on | zeit
camrec timeserver start | stop | status      (= ./start-time-server.sh / ./stop-time-server.sh)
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
| Zeit: „chrony ist nicht installiert“ / „WLAN-Profil camrec-zeit fehlt“ | `./setup.sh CAM3` erneut ausführen |
| Zeit: „Zeit-Master antwortet nicht auf NTP“ | Am Master `tools/timeserver status`; läuft eine Firewall, startet `start-time-server.sh` sie mit Freigabe neu |
| Zeit-Master startet nicht („kann keinen Access Point“) | Andere WLAN-Karte/anderen PC als Master nehmen (`iw list` → „Supported interface modes: AP“) |
| Log ansehen | `camrec log` bzw. `journalctl -u camrec` |

Entfernen: `./uninstall.sh` (Aufnahmen bleiben erhalten).

## Aufbau

```
camrec/camera.py     Kameradienst: Zustände, Aufnahme, Wiederverbindung, Vorschau, mDNS-Name
camrec/alarm.py      Töne, Sprachansagen, aktive Alarme
camrec/wifi.py       Wechsel auf den Handy-Hotspot
camrec/timesync.py   Zeitabgleich mit dem Zeit-Master (chrony), Status für Webapp/Tray
camrec/timedrift.py  Abweichung messen (SNTP), zeitabgleich.csv und zeit.json je Aufnahme
tools/timeserver     Zeit-Master: WLAN + NTP-Server (start-time-server.sh / stop-time-server.sh)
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
`POST /api/start`, `POST /api/stop`, `POST /api/mark?label=…`, `POST /api/ack`, `POST /api/timesync`, `POST /api/soundtest`, `GET|POST /api/settings`,
`GET /api/claude`, `POST /api/claude/{install,login,stop,send}`, `GET /api/claude/chat?since=`,
`POST /api/claude/chat/{send,answer,interrupt,reset}` (nur aus dem Hotspot).
