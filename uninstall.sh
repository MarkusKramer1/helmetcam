#!/usr/bin/env bash
# Entfernt Dienst, WLAN-Verbindung und Systemdateien der Helmkamera. Aufnahmen bleiben erhalten.
set -euo pipefail
sudo systemctl disable --now camrec 2>/dev/null || true
"$(dirname "$(readlink -f "$0")")/tools/timeserver" stop >/dev/null 2>&1 || true
sudo rm -f /etc/systemd/system/camrec.service /usr/local/bin/camrec /etc/camrec.json \
  /etc/udev/rules.d/99-camrec-realsense.rules /etc/polkit-1/rules.d/50-camrec.rules \
  /etc/polkit-1/localauthority/50-local.d/50-camrec.pkla /etc/systemd/logind.conf.d/50-camrec.conf \
  /etc/sudoers.d/camrec-chrony /etc/chrony/conf.d/camrec-client.conf /etc/chrony/conf.d/camrec-master.conf \
  /etc/chrony/camrec-client.conf.aus-wegen-master /usr/local/sbin/camrec-timeserver /etc/camrec-timeserver.conf
# Internet-Zeitserver wieder an (chrony selbst bleibt installiert)
if [[ -f /etc/chrony/chrony.conf ]]; then
  sudo sed -i -E 's/^#camrec# //' /etc/chrony/chrony.conf
  sudo systemctl restart chrony 2>/dev/null || true
fi
sudo systemctl daemon-reload
pkill -f "[c]amrec_tray.py" 2>/dev/null || true
rm -f "$HOME/.config/autostart/camrec-tray.desktop" "$HOME/.local/share/applications/camrec-tray.desktop"
while IFS=: read -r uuid name; do
  [[ -n "$uuid" ]] && { sudo nmcli connection delete uuid "$uuid" >/dev/null || true; }
done < <(nmcli -t -f UUID,NAME connection show | grep -E '^[^:]+:camrec-' || true)
echo "Entfernt. Aufnahmen (~/camrec_data) und dieses Repo bleiben bestehen."
