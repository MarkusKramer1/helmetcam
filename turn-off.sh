#!/usr/bin/env bash
# Turn the helmet camera off completely, also after reboot (use the laptop normally). Back on: ./turn-on.sh
exec "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/tools/camrec" off "$@"
