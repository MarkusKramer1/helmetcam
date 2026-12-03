#!/usr/bin/env bash
# Entfernt Dienst, WLAN-Verbindung und Systemdateien der Helmkamera. Aufnahmen bleiben erhalten.
set -euo pipefail
sudo systemctl disable --now camrec 2>/dev/null || true
sudo rm -f /etc/systemd/system/camrec.service /usr/local/bin/camrec /etc/camrec.json \
  /etc/udev/rules.d/99-camrec-realsense.rules /etc/polkit-1/rules.d/50-camrec.rules \
  /etc/polkit-1/localauthority/50-local.d/50-camrec.pkla /etc/systemd/logind.conf.d/50-camrec.conf
sudo systemctl daemon-reload
pkill -f "[c]amrec_tray.py" 2>/dev/null || true
rm -f "$HOME/.config/autostart/camrec-tray.desktop" "$HOME/.local/share/applications/camrec-tray.desktop"
while read -r con; do
  [[ -n "$con" ]] && sudo nmcli connection delete "$con" >/dev/null
done < <(nmcli -t -f NAME connection show | grep '^camrec-' || true)
echo "Entfernt. Aufnahmen (~/camrec_data) und dieses Repo bleiben bestehen."
