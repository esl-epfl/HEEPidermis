#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"
CLI="${ARDUINO_CLI:-$ROOT/.tools/arduino-cli}"
if [[ ! -x "$CLI" ]]; then CLI="$(command -v arduino-cli)"; fi
export ARDUINO_DIRECTORIES_USER="$ROOT/.arduino"
PORT="${1:-/dev/ttyACM0}"
FQBN="arduino:mbed_nano:nano33ble"
python3 provision_key.py
"$CLI" compile --fqbn "$FQBN" --build-path "$ROOT/.build" firmware/ble_forwarder
"$CLI" upload --fqbn "$FQBN" --port "$PORT" --input-dir "$ROOT/.build" firmware/ble_forwarder
