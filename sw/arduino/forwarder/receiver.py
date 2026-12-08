#!/usr/bin/env python3
"""Receive encrypted UART lines, or raw UART bytes with --raw, over Bluetooth LE."""

import argparse
import asyncio
from datetime import datetime
import json
from pathlib import Path
import sys

from bleak import BleakClient, BleakScanner
from bleak.exc import BleakError
from cryptography.exceptions import InvalidTag

from protocol import (
    DATA_UUID, MODE_ENCRYPTED, MODE_RAW, MODE_UUID, RAW_DATA_UUID, SERVICE_UUID,
    Reassembler, decrypt_frame,
)

ROOT = Path(__file__).resolve().parent


async def receive(args: argparse.Namespace, key: bytes | None) -> None:
    if not args.raw and key is None:
        raise ValueError("encrypted mode requires a key")
    received = 0
    raw_bytes = 0
    while True:
        try:
            print("Scanning for EncryptedUART...", flush=True)
            if args.address:
                device = await BleakScanner.find_device_by_address(args.address, timeout=args.timeout)
            else:
                device = await BleakScanner.find_device_by_filter(
                    lambda _device, ad: SERVICE_UUID in [uuid.lower() for uuid in ad.service_uuids],
                    timeout=args.timeout,
                )
            if device is None:
                print("Board not found; retrying in 2 seconds.", flush=True)
                await asyncio.sleep(2)
                continue

            disconnected = asyncio.Event()
            finished = asyncio.Event()
            fragments = Reassembler()
            last_nonce = None

            def notification(_characteristic, data: bytearray) -> None:
                nonlocal received, last_nonce
                if finished.is_set():
                    return
                try:
                    frame = fragments.feed(bytes(data))
                    if frame is None:
                        return
                    timestamp = datetime.now().strftime("%H:%M:%S")
                    print(f"\n[{timestamp}] Encrypted (ciphertext + tag, hex): {frame[13:].hex()}", flush=True)
                    print(f"Nonce (hex): {frame[1:13].hex()}", flush=True)
                    plaintext = decrypt_frame(key, frame)
                    nonce = int.from_bytes(frame[1:13], "big")
                    if last_nonce is not None and nonce <= last_nonce:
                        raise ValueError("replayed/out-of-order message within this connection")
                    last_nonce = nonce
                    # Quote control characters so UART input cannot issue terminal escapes.
                    print(f"Decrypted: {json.dumps(plaintext.decode('utf-8'), ensure_ascii=True)}", flush=True)
                    received += 1
                    if args.count and received >= args.count:
                        finished.set()
                except InvalidTag:
                    print("Rejected: authentication failed (wrong key or corrupted data).", file=sys.stderr, flush=True)
                except ValueError as error:
                    print(f"Rejected: {error}", file=sys.stderr, flush=True)

            def raw_notification(_characteristic, data: bytearray) -> None:
                nonlocal received, raw_bytes
                if finished.is_set():
                    return
                payload = bytes(data)
                raw_bytes += len(payload)
                timestamp = datetime.now().strftime("%H:%M:%S")
                print(f"\n[{timestamp}] Raw UART: {len(payload)} bytes ({raw_bytes} total)", flush=True)
                print(f"Hex:  {payload.hex(' ')}", flush=True)
                # bytes repr preserves invalid UTF-8 and escapes terminal controls.
                print(f"Text: {payload!r}", flush=True)
                received += 1
                if args.count and received >= args.count:
                    finished.set()

            async with BleakClient(
                device, disconnected_callback=lambda _client: disconnected.set(), timeout=args.timeout
            ) as client:
                print(f"Connected to {device.name or 'EncryptedUART'} ({device.address}). Ctrl+C to stop.", flush=True)
                if client.services.get_characteristic(MODE_UUID) is None:
                    raise RuntimeError("Board firmware lacks mode selection. Run ./flash.sh and reconnect.")
                if args.raw:
                    # Subscribe first so no raw bytes are sent before we're listening.
                    await client.start_notify(RAW_DATA_UUID, raw_notification)
                    await client.write_gatt_char(MODE_UUID, bytes([MODE_RAW]), response=True)
                    print("RAW mode: forwarding UART bytes unencrypted, without waiting for a newline.", flush=True)
                else:
                    await client.write_gatt_char(MODE_UUID, bytes([MODE_ENCRYPTED]), response=True)
                    await client.start_notify(DATA_UUID, notification)
                    print("Encrypted mode: waiting for newline-terminated UART data.", flush=True)
                waiters = [asyncio.create_task(disconnected.wait()), asyncio.create_task(finished.wait())]
                try:
                    await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in waiters:
                        task.cancel()
                    await asyncio.gather(*waiters, return_exceptions=True)
                if finished.is_set():
                    return
                print("Board disconnected; reconnecting...", flush=True)
        except (BleakError, OSError, asyncio.TimeoutError) as error:
            print(f"Bluetooth: {error}. Retrying in 2 seconds.", file=sys.stderr, flush=True)
        await asyncio.sleep(2)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--key", type=Path, default=ROOT / "shared_key.hex", help="shared hexadecimal key file")
    parser.add_argument("--address", help="connect to a particular BLE address instead of matching the service")
    parser.add_argument("--raw", action="store_true", help="forward raw UART bytes without newline framing or encryption")
    parser.add_argument("--count", type=int, default=0, help="exit after N decrypted messages or raw chunks (default: keep running)")
    parser.add_argument("--timeout", type=float, default=15, help="scan/connect timeout in seconds")
    args = parser.parse_args()
    if args.count < 0 or args.timeout <= 0:
        parser.error("--count must be nonnegative and --timeout must be positive")
    key = None
    if not args.raw:
        try:
            key = bytes.fromhex(args.key.read_text().strip())
            if len(key) != 32:
                raise ValueError("expected a 32-byte key")
        except (OSError, ValueError) as error:
            parser.error(f"cannot load {args.key}: {error}; run python3 provision_key.py")
    try:
        asyncio.run(receive(args, key))
    except KeyboardInterrupt:
        print("\nReceiver stopped.")
    except RuntimeError as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
