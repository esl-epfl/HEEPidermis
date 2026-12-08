"""Wire format shared with firmware/ble_forwarder/ble_forwarder.ino."""

from __future__ import annotations

import struct
import time

from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

SERVICE_UUID = "7e400001-b5a3-f393-e0a9-e50e24dcca9e"
DATA_UUID = "7e400002-b5a3-f393-e0a9-e50e24dcca9e"
MODE_UUID = "7e400003-b5a3-f393-e0a9-e50e24dcca9e"
RAW_DATA_UUID = "7e400004-b5a3-f393-e0a9-e50e24dcca9e"
MODE_ENCRYPTED = 0
MODE_RAW = 1
VERSION = 1
MAX_PLAINTEXT = 128
CHUNK_SIZE = 16
MIN_FRAME = 1 + 12 + 16
MAX_FRAME = MIN_FRAME + MAX_PLAINTEXT
MAX_CHUNKS = (MAX_FRAME + CHUNK_SIZE - 1) // CHUNK_SIZE


# Longest UART line, as in the forwarder firmware.
MAX_LINE = 13312


class LineStream:
    """Restore UART lines without joining bytes across lost encrypted frames."""

    def __init__(self):
        self.buffer = bytearray()
        self.last_nonce = None
        self.discarding = False

    def lost(self):
        self.buffer.clear()
        self.discarding = True

    def feed(self, plaintext, nonce):
        if self.last_nonce is not None and nonce != self.last_nonce + 1:
            self.lost()
        self.last_nonce = nonce
        self.buffer.extend(plaintext)
        lines = []
        while b"\n" in self.buffer:
            line, _, remaining = self.buffer.partition(b"\n")
            self.buffer[:] = remaining
            if not self.discarding:
                lines.append(bytes(line).rstrip(b"\r"))
            self.discarding = False
        if len(self.buffer) > MAX_LINE:
            self.lost()
        return lines


class Reassembler:
    """Reassemble bounded, ordered 20-byte BLE notifications, one frame at a time."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.message_id = None
        self.chunk_count = 0
        self.next_index = 0
        self.started = 0.0
        self.buffer = bytearray()

    def reject(self, reason: str) -> None:
        self.reset()
        raise ValueError(reason)

    def feed(self, notification: bytes) -> bytes | None:
        if not 5 <= len(notification) <= 20:
            self.reject("invalid notification length")
        message_id, index, count = struct.unpack_from("<HBB", notification)
        payload = notification[4:]
        if not 2 <= count <= MAX_CHUNKS or index >= count:
            self.reject("invalid fragment index/count")
        if index < count - 1 and len(payload) != CHUNK_SIZE:
            self.reject("short non-final fragment")

        now = time.monotonic()
        if index == 0:
            self.reset()
            self.message_id = message_id
            self.chunk_count = count
            self.started = now
        if now - self.started > 3.0:
            self.reject("incomplete message timed out")
        if (message_id != self.message_id or count != self.chunk_count or index != self.next_index):
            self.reject("missing or out-of-order fragment")

        self.buffer.extend(payload)
        self.next_index += 1
        if len(self.buffer) > MAX_FRAME:
            self.reject("message exceeds maximum size")
        if self.next_index == count:
            frame = bytes(self.buffer)
            self.reset()
            if len(frame) < MIN_FRAME:
                raise ValueError("encrypted frame is too short")
            return frame
        return None


def decrypt_frame(key: bytes, frame: bytes) -> bytes:
    if not MIN_FRAME <= len(frame) <= MAX_FRAME:
        raise ValueError("invalid encrypted frame length")
    if frame[0] != VERSION:
        raise ValueError(f"unsupported protocol version: {frame[0]}")
    # cryptography verifies the tag before returning any plaintext.
    return ChaCha20Poly1305(key).decrypt(frame[1:13], frame[13:], frame[:1])
