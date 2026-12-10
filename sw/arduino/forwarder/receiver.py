#!/usr/bin/env python3
"""Receive the HEEPidermis lines from the kHEEP node over BLE, without the GUI or a dashboard.

Opens a session of its own (it is the operator), starts the node, prints the
device's lines, and closes the session on exit::

    python3 receiver.py --keys ../../../../kheep-calm/keys/node/00000001.json [--count 10]
"""

import argparse
import asyncio
from pathlib import Path
import sys

import protocol


class Receiver:
    """The logic without BLE: frames in, lines and commands out."""

    def __init__(self, keys) -> None:
        self.keys = keys
        self.book = protocol.SessionBook(keys)
        self.operator = protocol.LocalOperator(keys)
        self.stream = protocol.TextStream()
        self.lines = 0

    def start(self) -> bytes:
        frame = self.operator.start()
        self.book.starting(self.operator.session.session_id, local=True)
        return frame

    def frame(self, frame: bytes):
        """One node frame -> (lines, command frame to send or None)."""
        try:
            session, parsed, content = self.book.open(frame)
        except protocol.ProtocolError as error:
            print(f"rejected frame: {error}", file=sys.stderr)
            return [], None
        if parsed.type == protocol.OPEN:
            self.operator.session.salt = session.salt
            return [], self.operator.command("START")
        if parsed.type == protocol.DATA:
            piece = protocol.device_text(content.payload)
            if piece is not None:
                lines = self.stream.feed(*piece)
                self.lines += len(lines)
                return lines, None
        if parsed.type == protocol.CLOSE:
            print(f"session closed ({protocol.CLOSE_REASONS.get(content.reason)})", file=sys.stderr)
        return [], None


async def receive(args: argparse.Namespace, keys) -> None:
    from bleak import BleakClient, BleakScanner

    receiver = Receiver(keys)
    if args.address:
        device = await BleakScanner.find_device_by_address(args.address, timeout=args.timeout)
    else:
        device = await BleakScanner.find_device_by_filter(
            lambda _d, ad: protocol.SERVICE_UUID in [u.lower() for u in ad.service_uuids],
            timeout=args.timeout)
    if device is None:
        raise SystemExit("kHEEP node not found")
    done = asyncio.Event()
    outgoing: "asyncio.Queue[bytes]" = asyncio.Queue()
    fragments = protocol.Reassembler()
    async with BleakClient(device) as client:
        def notification(_characteristic, data: bytearray) -> None:
            try:
                frame = fragments.feed(bytes(data))
            except protocol.ProtocolError as error:
                print(f"rejected chunk: {error}", file=sys.stderr)
                return
            if frame is None:
                return
            lines, command = receiver.frame(frame)
            for line in lines:
                print(line.decode("utf-8", "replace"), flush=True)
            if command is not None:
                outgoing.put_nowait(command)
            if args.count and receiver.lines >= args.count:
                done.set()

        async def send(frame: bytes, message_id: int) -> None:
            for chunk in protocol.split(frame, message_id):
                await client.write_gatt_char(protocol.COMMAND_UUID, chunk, response=True)

        await client.start_notify(protocol.DATA_UUID, notification)
        await send(receiver.start(), 0)
        message_id = 1
        try:
            while not done.is_set() and client.is_connected:
                try:
                    frame = await asyncio.wait_for(outgoing.get(), 0.2)
                except asyncio.TimeoutError:
                    continue
                await send(frame, message_id)
                message_id += 1
        finally:
            if client.is_connected and receiver.operator.session.salt is not None:
                await send(receiver.operator.command("SESSION_STOP"), message_id)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--keys", type=Path, required=True,
                        help="kHEEP Calm keys/node/<id>.json or <id>_keys.h")
    parser.add_argument("--address", help="the board's BLE address (default: the first found)")
    parser.add_argument("--count", type=int, default=0, help="stop after this many lines")
    parser.add_argument("--timeout", type=float, default=10.0, help="scan timeout, s")
    args = parser.parse_args()
    try:
        keys = protocol.load_node_keys(args.keys)
    except (OSError, protocol.ProtocolError) as error:
        parser.error(str(error))
    try:
        asyncio.run(receive(args, keys))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
