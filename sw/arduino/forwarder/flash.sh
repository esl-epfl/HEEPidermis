#!/usr/bin/env bash
# Build and flash the kHEEP node firmware: ./flash.sh [port] [kHEEP Calm node key file]
# Without a key file, the keys already in firmware/ble_forwarder/kheep_keys.h are used.
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"
CLI="${ARDUINO_CLI:-$ROOT/.tools/arduino-cli}"
if [[ ! -x "$CLI" ]]; then CLI="$(command -v arduino-cli)"; fi
export ARDUINO_DIRECTORIES_USER="$ROOT/.arduino"
PORT="${1:-/dev/ttyACM0}"
FQBN="arduino:mbed_nano:nano33ble"
if [[ $# -ge 2 ]]; then
  python3 provision_key.py --from "$2"
else
  python3 provision_key.py --check
fi
"$CLI" compile --fqbn "$FQBN" --build-path "$ROOT/.build" firmware/ble_forwarder
"$CLI" upload --fqbn "$FQBN" --port "$PORT" --input-dir "$ROOT/.build" firmware/ble_forwarder
