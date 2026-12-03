#!/usr/bin/env bash
# Turn the helmet camera back on: service, hotspot switching, tray icon. Off: ./turn-off.sh
exec "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/tools/camrec" on "$@"
