#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"
mkdir -p .tools

if [[ ! -x .tools/arduino-cli ]] && ! command -v arduino-cli >/dev/null; then
  curl --fail --location --retry 3 \
    https://downloads.arduino.cc/arduino-cli/arduino-cli_1.6.0_Linux_64bit.tar.gz \
    -o .tools/arduino-cli.tar.gz
  tar -xzf .tools/arduino-cli.tar.gz -C .tools arduino-cli
fi
CLI="${ARDUINO_CLI:-$ROOT/.tools/arduino-cli}"
if [[ ! -x "$CLI" ]]; then CLI="$(command -v arduino-cli)"; fi

# --without-pip also works on Ubuntu installations missing python3-venv/ensurepip.
if [[ ! -x .venv/bin/python ]]; then python3 -m venv --without-pip .venv; fi
if ! .venv/bin/python -m pip --version >/dev/null 2>&1; then
  curl --fail --location --retry 3 https://bootstrap.pypa.io/get-pip.py -o .tools/get-pip.py
  .venv/bin/python .tools/get-pip.py
fi
.venv/bin/python -m pip install -r requirements.txt

# Keep libraries project-local; reuse the normal Arduino core/toolchain cache.
export ARDUINO_DIRECTORIES_USER="$ROOT/.arduino"
"$CLI" core update-index
"$CLI" core install arduino:mbed_nano@4.2.1
"$CLI" lib update-index
"$CLI" lib install ArduinoBLE@1.4.1 Crypto@0.4.0
# The keys come from kHEEP Calm (make provision there), given to flash.sh.
echo 'Setup complete. Run ./flash.sh /dev/ttyACM0 <kheep-calm>/keys/node/<id>.json,'
echo 'then .venv/bin/python receiver.py --keys <kheep-calm>/keys/node/<id>.json'
