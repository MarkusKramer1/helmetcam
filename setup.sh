#!/usr/bin/env bash
# Richtet einen Laptop als Helmkamera ein:  ./setup.sh CAM3
#
#  - Pakete (ffmpeg, avahi, Video-Treiber passend zur GPU), Python-Umgebung (.venv)
#  - Kamerazugriff ohne root (udev)
#  - WLAN: verbindet sich automatisch mit dem Handy-Hotspot "CAM3" (Passwort "CAM3CAM3")
#  - Zeitabgleich: chrony stellt die Uhr nach dem Zeit-Master (WLAN "CAMZEIT", ./start-time-server.sh auf dem
#    Master-PC); Internet-Zeitserver sind dafür aus (TIMESYNC_INTERNET=1 lässt sie an)
#  - Dienst "camrec": startet beim Booten, Webapp unter http://cam3-pc.local, blockiert Ruhezustand/Deckel,
#    meldet Probleme laut über die Lautsprecher (Ton + Ansage)
#
# Erneut ausführbar (z. B. mit anderer ID). Als normaler Benutzer starten, nicht mit sudo.
# Optionen per Umgebungsvariable: PSK=<passwort> PORT=<port> DATA_DIR=<ordner> LID_IGNORE=1 CLAUDE=0
#   TIMESYNC_SSID=<wlan> TIMESYNC_PSK=<passwort> (wie beim Zeit-Master) TIMESYNC_INTERNET=1
set -euo pipefail

ID="${1:-}"
ID="${ID^^}"
if [[ ! "$ID" =~ ^CAM[0-9]+$ ]]; then
  echo "Aufruf: ./setup.sh CAM1   (CAM1 ... CAM5)"
  exit 1
fi
if [[ $EUID -eq 0 ]]; then
  echo "Bitte als normaler Benutzer ausführen (ohne sudo) – sudo wird bei Bedarf selbst aufgerufen."
  exit 1
fi

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
USER_NAME="$(id -un)"
DATA_DIR="${DATA_DIR:-$HOME/camrec_data}"
PSK="${PSK:-${ID}${ID}}"          # WPA2 verlangt mindestens 8 Zeichen
PORT="${PORT:-80}"
NAME="$(echo "$ID" | tr '[:upper:]' '[:lower:]')-pc"   # Webname; cam3.local belegt das iPhone selbst
TS_SSID="${TIMESYNC_SSID:-CAMZEIT}"                    # WLAN des Zeit-Masters (tools/timeserver)
TS_PSK="${TIMESYNC_PSK:-${TS_SSID}${TS_SSID}}"
TS_SERVER=10.42.0.1

if (( ${#PSK} < 8 || ${#TS_PSK} < 8 )); then echo "Passwort muss mindestens 8 Zeichen haben (WPA2)."; exit 1; fi

step() { echo; echo "==> $*"; }
sudo -v   # Passwort einmal am Anfang abfragen

# ---------------------------------------------------------------------------------------------------
step "1/8 Pakete installieren"
sudo apt-get update -qq
PKGS=(ffmpeg python3-venv python3-pip avahi-daemon avahi-utils network-manager iw curl vainfo pciutils
      espeak-ng alsa-utils
      python3-gi gir1.2-ayatanaappindicator3-0.1 gnome-shell-extension-appindicator libnotify-bin)
GPUS="$(lspci -nn 2>/dev/null | grep -Ei 'vga|3d|display' || true)"
if grep -q '\[8086:' <<<"$GPUS"; then
  # non-free-Treiber kann HEVC kodieren; liegt in multiverse, sonst freie Variante
  if apt-cache show intel-media-va-driver-non-free >/dev/null 2>&1; then
    PKGS+=(intel-media-va-driver-non-free)
  else
    PKGS+=(intel-media-va-driver)
  fi
  PKGS+=(i965-va-driver)
fi
if grep -q '\[1002:' <<<"$GPUS"; then PKGS+=(mesa-va-drivers); fi
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${PKGS[@]}" >/dev/null
# natürlichere deutsche Stimme für die Ansagen (liegt in multiverse; ohne sie spricht espeak-ng selbst)
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq mbrola-de6 >/dev/null 2>&1 ||
  echo "   Hinweis: mbrola-de6 nicht installierbar (multiverse aus?) – Ansagen mit Standardstimme"
echo "GPU(s):"; sed 's/^/   /' <<<"$GPUS"

# ---------------------------------------------------------------------------------------------------
step "2/8 Python-Umgebung ($REPO/.venv)"
python3 -m venv "$REPO/.venv"
"$REPO/.venv/bin/pip" install -q --upgrade pip
"$REPO/.venv/bin/pip" install -q -r "$REPO/requirements.txt"
"$REPO/.venv/bin/python" -c "import pyrealsense2, cv2, numpy; print('   pyrealsense2', pyrealsense2.__version__, '| OpenCV', cv2.__version__)"
# Claude Code (Fernwartung vom Handy, Tab "Claude" in der Webapp); geht auch später über die Webapp
if [[ "${CLAUDE:-1}" == "1" ]]; then
  if "$REPO/.venv/bin/python" -c "import sys; sys.path.insert(0, '$REPO'); from camrec.claude import find_claude; sys.exit(0 if find_claude() else 1)" 2>/dev/null; then
    echo "   Claude Code: vorhanden"
  elif curl -fsSL https://claude.ai/install.sh | bash >/dev/null 2>&1; then
    echo "   Claude Code: installiert (~/.local/bin/claude) – anmelden in der Webapp, Tab \"Claude\""
  else
    echo "   Claude Code: Installation fehlgeschlagen – später in der Webapp, Tab \"Claude\""
  fi
fi

# ---------------------------------------------------------------------------------------------------
step "3/8 Kamerazugriff (udev)"
# eigener Dateiname: eine vorhandene offizielle librealsense-Regel (99-realsense-libusb.rules) bleibt unangetastet
sudo install -m 644 "$REPO/system/99-camrec-realsense.rules" /etc/udev/rules.d/
sudo udevadm control --reload-rules
# auch für eine schon eingesteckte Kamera anwenden (USB, Video, IMU)
sudo udevadm trigger --action=add --attr-match=idVendor=8086 || true
sudo udevadm trigger --action=add --subsystem-match=iio || true
sudo udevadm trigger --action=add --subsystem-match=hid || true
sudo udevadm settle || true

# ---------------------------------------------------------------------------------------------------
step "4/8 WLAN: Handy-Hotspot \"$ID\""
# alte camrec-Verbindungen (z. B. andere ID) entfernen; das WLAN eines laufenden Zeit-Masters bleibt
# per UUID löschen: gleichnamige Doppel (z. B. aus einem abgebrochenen Lauf) würden sonst beim ersten
# "delete <name>" alle zusammen verschwinden und der zweite Aufruf mit "unknown connection" scheitern
while IFS=: read -r uuid name; do
  [[ -n "$uuid" ]] && { sudo nmcli connection delete uuid "$uuid" >/dev/null || true; }
done < <(nmcli -t -f UUID,NAME connection show | grep -E '^[^:]+:camrec-(CAM|zeit$)' || true)
sudo nmcli connection add type wifi con-name "camrec-$ID" ssid "$ID" \
  wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$PSK" \
  connection.autoconnect yes connection.autoconnect-priority 100 connection.autoconnect-retries 0 \
  802-11-wireless.powersave 2 >/dev/null
echo "   Verbindung camrec-$ID angelegt (SSID $ID, Passwort $PSK). Der Dienst wechselt auf den Hotspot,"
echo "   sobald er in Reichweite ist – auch weg von einem anderen WLAN."

# ---------------------------------------------------------------------------------------------------
step "5/8 Zeitabgleich: chrony, WLAN \"$TS_SSID\" des Zeit-Masters"
# chrony ersetzt systemd-timesyncd
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq chrony >/dev/null
CHRONYC="$(command -v chronyc)"
sudo mkdir -p /etc/chrony/conf.d
grep -Eq '^\s*(confdir|include)\s+/etc/chrony/conf.d' /etc/chrony/chrony.conf ||
  echo "confdir /etc/chrony/conf.d" | sudo tee -a /etc/chrony/chrony.conf >/dev/null
# solange dieser Laptop selbst Zeit-Master ist, liegt die Datei beiseite (tools/timeserver stellt sie zurück)
CLIENT_CONF=/etc/chrony/conf.d/camrec-client.conf
if nmcli -t -f NAME connection show --active | grep -qx camrec-zeitmaster; then
  CLIENT_CONF=/etc/chrony/camrec-client.conf.aus-wegen-master
fi
sudo tee "$CLIENT_CONF" >/dev/null <<CONF
# camrec: Uhr nach dem Zeit-Master (./start-time-server.sh auf dem Master-PC, WLAN "$TS_SSID").
# Erreichbar nur, während der Laptop zum Abgleich im WLAN des Masters ist (Webapp, Tray, camrec zeit).
server $TS_SERVER iburst minpoll 0 maxpoll 2 prefer
CONF
if [[ "${TIMESYNC_INTERNET:-0}" == "1" ]]; then
  sudo sed -i -E 's/^#camrec# //' /etc/chrony/chrony.conf
  echo "   Internet-Zeitserver bleiben an (TIMESYNC_INTERNET=1)"
else
  # sonst zieht ein Handy-Hotspot mit Internet die Uhr später langsam weg vom Master – mitten in der Aufnahme
  sudo sed -i -E 's/^(pool|server|peer|sourcedir)([[:space:]])/#camrec# \1\2/' /etc/chrony/chrony.conf
  echo "   Uhr folgt nur dem Zeit-Master (Internet-Zeitserver in /etc/chrony/chrony.conf mit #camrec# auskommentiert)"
fi
sudo systemctl enable chrony >/dev/null 2>&1 || true
sudo systemctl restart chrony
sudo nmcli connection add type wifi con-name camrec-zeit ssid "$TS_SSID" \
  wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$TS_PSK" connection.autoconnect no \
  ipv6.method ignore 802-11-wireless.powersave 2 >/dev/null
# Zeit-Master per Knopf in der Webapp: root-eigene Kopie von tools/timeserver (die im Repo ist für den Benutzer
# schreibbar und darf daher nicht ohne Passwort als root laufen), WLAN-Name/Passwort wie oben
TS_HELPER=/usr/local/sbin/camrec-timeserver
sudo install -m 755 -o root -g root "$REPO/tools/timeserver" "$TS_HELPER"
printf 'CONF_SSID=%q\nCONF_PSK=%q\n' "$TS_SSID" "$TS_PSK" | sudo tee /etc/camrec-timeserver.conf >/dev/null
sudo chmod 644 /etc/camrec-timeserver.conf
# der Dienst darf genau diese Befehle ohne Passwort: chrony (Uhr stellen), Zeit-Master an/aus
SUDOERS_TMP="$(mktemp)"
cat >"$SUDOERS_TMP" <<CONF
# camrec: Zeitabgleich mit dem Zeit-Master (camrec/timesync.py)
$USER_NAME ALL=(root) NOPASSWD: $CHRONYC -n online, $CHRONYC -n burst 4/8, $CHRONYC -n makestep
# camrec: diesen Laptop per Webapp zum Zeit-Master machen (camrec/timesync.py, tools/timeserver)
$USER_NAME ALL=(root) NOPASSWD: $TS_HELPER start --no-watch, $TS_HELPER stop
CONF
if sudo visudo -cqf "$SUDOERS_TMP"; then
  sudo install -m 440 "$SUDOERS_TMP" /etc/sudoers.d/camrec-chrony
else
  echo "   WARNUNG: sudo-Regel für chrony ungültig – Zeitabgleich wird scheitern"
fi
rm -f "$SUDOERS_TMP"
echo "   Verbindung camrec-zeit angelegt (SSID $TS_SSID, Passwort $TS_PSK, Master $TS_SERVER)."
echo "   Zeit-Master per Webapp möglich ($TS_HELPER; nach Änderungen an tools/timeserver setup.sh erneut ausführen)."
echo "   Der Dienst gleicht die Uhr ab, sobald der Zeit-Master in Reichweite ist (einmal pro Start, oder per Knopf)."

# ---------------------------------------------------------------------------------------------------
step "6/8 Konfiguration (/etc/camrec.json)"
mkdir -p "$DATA_DIR"
sudo tee /etc/camrec.json >/dev/null <<EOF
{
  "cam_id": "$ID",
  "data_dir": "$DATA_DIR",
  "port": $PORT,
  "fps": 15,
  "min_free_gb": 5,
  "color_quality": 22,
  "marker_size_m": 0.16,
  "sound": true,
  "sound_volume": 100,
  "timesync_ssid": "$TS_SSID",
  "timesync_psk": "$TS_PSK",
  "timesync_server": "$TS_SERVER"
}
EOF
cat /etc/camrec.json | sed 's/^/   /'

# ---------------------------------------------------------------------------------------------------
step "7/8 Erlaubnisse für den Dienst (polkit: Ruhezustand blockieren, WLAN wechseln)"
# Ein Dienst ohne Anmeldesitzung darf den Deckel-Schalter sonst nicht blockieren.
if [[ -d /etc/polkit-1/rules.d ]]; then
  sudo tee /etc/polkit-1/rules.d/50-camrec.rules >/dev/null <<EOF
// camrec: Helmkamera-Dienst darf Ruhezustand/Deckel-Schalter blockieren und auf den Hotspot wechseln
polkit.addRule(function(action, subject) {
  if (subject.user == "$USER_NAME" &&
      (action.id.indexOf("org.freedesktop.login1.inhibit-") == 0 ||
       action.id == "org.freedesktop.NetworkManager.network-control" ||
       action.id == "org.freedesktop.NetworkManager.wifi.scan")) {
    return polkit.Result.YES;
  }
  // camrec start/stop/restart ohne Passwort (auch für Claude bei der Fernwartung)
  if (subject.user == "$USER_NAME" && action.id == "org.freedesktop.systemd1.manage-units" &&
      action.lookup("unit") == "camrec.service" &&
      ["start", "stop", "restart"].indexOf(action.lookup("verb")) >= 0) {
    return polkit.Result.YES;
  }
});
EOF
fi
if [[ -d /etc/polkit-1/localauthority ]]; then   # ältere polkit-Versionen (Ubuntu 22.04)
  sudo mkdir -p /etc/polkit-1/localauthority/50-local.d
  sudo tee /etc/polkit-1/localauthority/50-local.d/50-camrec.pkla >/dev/null <<EOF
[camrec inhibit]
Identity=unix-user:$USER_NAME
Action=org.freedesktop.login1.inhibit-*;org.freedesktop.NetworkManager.network-control;org.freedesktop.NetworkManager.wifi.scan
ResultAny=yes
ResultInactive=yes
ResultActive=yes
EOF
fi
if [[ "${LID_IGNORE:-0}" == "1" ]]; then
  sudo mkdir -p /etc/systemd/logind.conf.d
  printf '[Login]\nHandleLidSwitch=ignore\nHandleLidSwitchExternalPower=ignore\nHandleLidSwitchDocked=ignore\n' |
    sudo tee /etc/systemd/logind.conf.d/50-camrec.conf >/dev/null
  echo "   Deckel-Schalter dauerhaft ignoriert (LID_IGNORE=1) – wird nach Neustart aktiv"
fi
if systemctl is-active --quiet ufw 2>/dev/null && sudo ufw status | grep -q "Status: active"; then
  sudo ufw allow "$PORT/tcp" >/dev/null && sudo ufw allow 5353/udp >/dev/null
  echo "   Firewall: Port $PORT/tcp und mDNS freigegeben"
fi

# ---------------------------------------------------------------------------------------------------
step "8/8 Dienst camrec"
GROUPS_OK=""
for g in video render plugdev audio systemd-journal adm; do getent group "$g" >/dev/null && GROUPS_OK+="$g "; done
sudo tee /etc/systemd/system/camrec.service >/dev/null <<EOF
[Unit]
Description=RealSense-Helmkamera $ID (Webapp http://$NAME.local)
After=network-online.target avahi-daemon.service
Wants=network-online.target avahi-daemon.service

[Service]
Type=notify
NotifyAccess=main
# hängt der Dienst (keine Lebenszeichen), wird er neu gestartet und setzt eine laufende Aufnahme fort
WatchdogSec=60
User=$USER_NAME
WorkingDirectory=$REPO
Environment=PYTHONUNBUFFERED=1
ExecStart=$REPO/.venv/bin/python -m camrec --config /etc/camrec.json
SupplementaryGroups=$GROUPS_OK
AmbientCapabilities=CAP_NET_BIND_SERVICE
# nur der Python-Prozess bekommt SIGTERM und schließt die Videodateien selbst sauber ab
KillMode=mixed
TimeoutStopSec=90
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
sudo ln -sf "$REPO/tools/camrec" /usr/local/bin/camrec

# Tray-Symbol in der Desktop-Leiste (startet bei jeder Anmeldung; auch im App-Menü als "Helmkamera")
TRAY_DESKTOP="[Desktop Entry]
Type=Application
Name=Helmkamera $ID
Comment=Status und Einstellungen der Helmkamera
Exec=/usr/bin/python3 $REPO/tray/camrec_tray.py
Icon=$REPO/tray/icons/camrec-preview.svg
Terminal=false
Categories=Utility;
X-GNOME-Autostart-enabled=true"
mkdir -p "$HOME/.config/autostart" "$HOME/.local/share/applications"
echo "$TRAY_DESKTOP" > "$HOME/.config/autostart/camrec-tray.desktop"
echo "$TRAY_DESKTOP" > "$HOME/.local/share/applications/camrec-tray.desktop"
sudo systemctl daemon-reload
sudo systemctl enable camrec >/dev/null 2>&1
sudo systemctl restart camrec

echo -n "   warte auf Webapp "
for _ in $(seq 40); do
  if curl -s -o /dev/null "http://localhost:$PORT/api/status"; then echo " ok"; break; fi
  echo -n "."; sleep 1
done
sleep 3
if journalctl -u camrec -n 30 --no-pager -o cat 2>/dev/null | grep -q "Ton: Ausgabe"; then
  echo "   Ton: ok ($(journalctl -u camrec -n 30 --no-pager -o cat | grep -o 'Ton: Ausgabe über .*' | tail -1 | sed 's/^Ton: Ausgabe über //'))"
else
  echo "   Ton: noch nicht bestätigt – in der Webapp \"Ton testen\" drücken"
fi
if systemd-inhibit --list --no-pager 2>/dev/null | grep -q camrec; then
  echo "   Ruhezustand/Deckel blockiert: ok"
else
  echo "   WARNUNG: Ruhezustand wird nicht blockiert (siehe: journalctl -u camrec)."
  echo "            Abhilfe: LID_IGNORE=1 ./setup.sh $ID  (Deckel-Schalter dauerhaft ignorieren)"
fi

# Tray-Symbol gleich starten, falls eine Desktop-Sitzung läuft
if [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]]; then
  pkill -f "[c]amrec_tray.py" 2>/dev/null || true
  setsid -f /usr/bin/python3 "$REPO/tray/camrec_tray.py" >/dev/null 2>&1 || true
  echo "   Tray-Symbol: gestartet (oben rechts in der Leiste)"
fi

cat <<EOF

Fertig – $ID ist eingerichtet.

  Handy-Hotspot:  Name "$ID", Passwort "$PSK"
  Zeitabgleich:   mit dem Zeit-Master im WLAN "$TS_SSID" (Master-PC: ./start-time-server.sh)
  Webapp:         http://$NAME.local$( [[ "$PORT" == 80 ]] || echo ":$PORT" )
  Aufnahmen:      $DATA_DIR
  Befehle:        camrec status | start | stop | log | update
  Fernwartung:    Webapp, Tab "Claude" (einmal anmelden, dann direkt mit Claude schreiben)
  Am Laptop:      Tray-Symbol oben rechts (Status, Aufnahme, Einstellungen)

Der Dienst startet automatisch beim Booten. Laptop zuklappen, in den Rucksack, im Handy die Webapp öffnen.
EOF
