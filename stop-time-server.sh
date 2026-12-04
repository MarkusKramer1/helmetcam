#!/usr/bin/env bash
# Zeit-Master beenden (WLAN "CAMZEIT" aus, WLAN-Karte wieder normal). Starten: ./start-time-server.sh
exec "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/tools/timeserver" stop "$@"
