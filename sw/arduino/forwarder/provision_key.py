#!/usr/bin/env python3
"""Put a kHEEP Calm node's keys into the firmware build (firmware/ble_forwarder/kheep_keys.h).

The keys are made by kHEEP Calm (``make provision`` there), never here: the
dashboard must hold the same ones. Give this script the node's key file::

    python3 provision_key.py --from ../../../../kheep-calm/keys/node/00000001.json
    python3 provision_key.py --from .../keys/node/00000001_keys.h
    python3 provision_key.py --check      # flash.sh: is there a valid kheep_keys.h?

The header is secret (mode 600, git-ignored); the build outputs in .build/
contain the keys too.
"""

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import protocol  # noqa: E402  (stdlib only at import time)

HEADER_FILE = ROOT / "firmware" / "ble_forwarder" / "kheep_keys.h"


def private_write(path: Path, text: str) -> None:
    # A temporary file also keeps interrupted writes from truncating a key.
    temporary = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as output:
        output.write(text)
    temporary.chmod(0o600)
    temporary.replace(path)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--from", dest="source", type=Path,
                       help="kHEEP Calm keys/node/<id>.json or keys/node/<id>_keys.h")
    group.add_argument("--check", action="store_true", help="check the current kheep_keys.h")
    args = parser.parse_args()
    try:
        if args.check:
            if not HEADER_FILE.exists():
                parser.error("no firmware/ble_forwarder/kheep_keys.h: run with --from <key file>")
            keys = protocol.load_node_keys(HEADER_FILE)
            print(f"Keys of node {keys.fingerprint()} in kheep_keys.h")
            return
        keys = protocol.load_node_keys(args.source)
    except (OSError, protocol.ProtocolError) as error:
        parser.error(str(error))
    private_write(HEADER_FILE, protocol.keys_header(keys))
    print(f"kheep_keys.h: keys of node {keys.fingerprint()} (reflash the board to use them)")


if __name__ == "__main__":
    main()
