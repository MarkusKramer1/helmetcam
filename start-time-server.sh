#!/usr/bin/env bash
# Diesen PC zum Zeit-Master für die Helmkameras machen: WLAN "CAMZEIT" (Passwort "CAMZEITCAMZEIT") + NTP-Server.
# Zeigt danach live, welche Laptops sich die Zeit geholt haben. Beenden: ./stop-time-server.sh
exec "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/tools/timeserver" start "$@"
