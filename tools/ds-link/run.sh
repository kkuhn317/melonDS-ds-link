#!/usr/bin/env bash
set -euo pipefail
here="$(cd -- "$(dirname -- "$0")" && pwd)"
optimized=false
if [[ ${1:-} == --optimized ]]; then
    optimized=true
    shift
fi
if [[ $# -lt 2 || ( $optimized == true && $# -ne 3 ) ]]; then
    echo "Usage: $0 /path/to/melonDS --client-mac XX:XX:XX:XX:XX:XX [--adapter NAME]"
    echo "       $0 --optimized /path/to/melonDS INTERFACE CONSOLE_MAC"
    exit 2
fi
emulator=$1
shift
sudo -v
MELONDS_DS_RADIO=1 "$emulator" &
pid=$!
trap 'kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
sleep 1
kill -0 "$pid" 2>/dev/null || { echo "melonDS closed before the radio started."; exit 1; }
if $optimized; then
    sudo bash "$here/rtw88-ds-rate/run-optimized" "$1" "$2" "$pid"
else
    sudo python3 "$here/radio.py" --emulator-pid "$pid" "$@"
fi
