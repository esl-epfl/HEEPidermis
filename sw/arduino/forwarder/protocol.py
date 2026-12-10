"""Wire format of the kHEEP node (firmware/ble_forwarder), for the PC side.

The board speaks the kHEEP Calm end-to-end protocol (kheep-calm
docs/SECURITY.md section 6; PROTOCOL.md here). This module is the PC's end of
it in Python 3.8, standard library plus ``cryptography``, with no import of
kheep-calm (whose Python is 3.12): the HEEPidermis GUI and receiver.py use
it, and kheep-calm's tests check it against kheep-calm's own implementation.

- BLE chunks: ``split`` / ``Reassembler``.
- Keys: ``load_node_keys`` (kHEEP Calm's ``keys/node/<id>.json`` or
  ``<id>_keys.h``), ``keys_header`` (the firmware's kheep_keys.h).
- Node frames: ``parse_node_frame``, ``unseal_node_frame``, ``unpack_content``.
- Commands: ``build_command``, ``parse_command``, ``unseal_command``,
  ``pack_command`` / ``unpack_command``.
- The device's text: ``TextStream`` (device_text pieces back into lines).
- ``LocalOperator``: a session opened by this PC itself, when no dashboard
  does (the GUI on its own, receiver.py).

``cryptography`` is imported where it is used, so provision_key.py runs on a
bare Python.
"""

from __future__ import annotations

import json
import os
import re
import struct
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Tuple

SERVICE_UUID = "7e400001-b5a3-f393-e0a9-e50e24dcca9e"
DATA_UUID = "7e400002-b5a3-f393-e0a9-e50e24dcca9e"  # notify: node frames
COMMAND_UUID = "7e400005-b5a3-f393-e0a9-e50e24dcca9e"  # write: command frames

VERSION = 1
NODE_ID_SIZE, SESSION_ID_SIZE, SALT_SIZE = 4, 8, 8
KEY_SIZE, NONCE_SIZE, TAG_SIZE = 32, 12, 16
MAX_FRAME = 512
CHUNK_HEADER = struct.Struct("<HBB")  # message_id, index, count
CHUNK_DATA = 16
MAX_CHUNKS = (MAX_FRAME + CHUNK_DATA - 1) // CHUNK_DATA

# Frame types
OPEN, DATA, REPLY, CLOSE, CMD = 0x01, 0x02, 0x03, 0x04, 0x10
FRAME_NAMES = {OPEN: "OPEN", DATA: "DATA", REPLY: "REPLY", CLOSE: "CLOSE", CMD: "CMD"}
NODE_HEADER = struct.Struct("<BBI")  # version, type, seq
CMD_HEADER = struct.Struct("<BB8sI12s")  # version, type, session_id, counter, nonce
ZERO_SALT = bytes(SALT_SIZE)

# REPLY status, CLOSE reason
STATUS = {0: "OK", 1: "UNKNOWN_COMMAND", 2: "BAD_ARGUMENT", 3: "FAILED"}
CLOSE_REASONS = {0: "STOPPED", 1: "REPLACED"}

# DATA payload kinds: only the device's text is read here
KIND_DEVICE_TEXT, DEVICE_TEXT_VERSION = 4, 1

# Opcodes (kheep-calm kheep/commands/)
OPCODES = {
    "SESSION_START": 0x01, "SESSION_STOP": 0x02, "START": 0x03, "STOP": 0x04, "READY": 0x05,
    "SET_CURRENT": 0x10, "SET_RATE": 0x11, "SET_PROC": 0x12, "SET_MODE": 0x13, "SET_BLE": 0x14,
    "SET_PROCESSING": 0x15,
}
NAMES = {code: name for name, code in OPCODES.items()}
PROC_OPTIONS = ("full_pc", "edge_pc", "full_edge")
MODE_OPTIONS = ("gsr", "eis")
PROCESSING_LEVELS = ("acquisition", "decomposition", "features")
IDAC_STEP_NA = 40

MAX_LINE = 16384


class ProtocolError(ValueError):
    """A frame, chunk or key file that does not follow the format."""


class AuthError(ProtocolError):
    """A tag that does not verify: forged, changed, or another key / session."""


# ---- BLE chunks ----------------------------------------------------------------


def split(frame: bytes, message_id: int) -> List[bytes]:
    """A whole frame -> its 20-byte chunks."""
    count = (len(frame) + CHUNK_DATA - 1) // CHUNK_DATA
    if not 1 <= count <= MAX_CHUNKS:
        raise ProtocolError(f"a frame of {len(frame)} bytes does not fit")
    return [
        CHUNK_HEADER.pack(message_id & 0xFFFF, index, count)
        + frame[index * CHUNK_DATA:(index + 1) * CHUNK_DATA]
        for index in range(count)
    ]


class Reassembler:
    """Ordered 20-byte chunks back into whole frames; anything out of place drops the frame."""

    def __init__(self, timeout_s: float = 3.0) -> None:
        self.timeout_s = timeout_s
        self.reset()

    def reset(self) -> None:
        self.message_id = None
        self.count = 0
        self.next_index = 0
        self.started = 0.0
        self.buffer = bytearray()

    def reject(self, reason: str) -> None:
        self.reset()
        raise ProtocolError(reason)

    def feed(self, chunk: bytes) -> Optional[bytes]:
        if not CHUNK_HEADER.size < len(chunk) <= CHUNK_HEADER.size + CHUNK_DATA:
            self.reject("invalid chunk length")
        message_id, index, count = CHUNK_HEADER.unpack_from(chunk)
        data = chunk[CHUNK_HEADER.size:]
        if not 1 <= count <= MAX_CHUNKS or index >= count:
            self.reject("invalid chunk index/count")
        if index < count - 1 and len(data) != CHUNK_DATA:
            self.reject("short chunk before the last")
        now = time.monotonic()
        if index == 0:
            self.reset()
            self.message_id, self.count, self.started = message_id, count, now
        if (message_id != self.message_id or count != self.count or index != self.next_index
                or now - self.started > self.timeout_s):
            self.reject("missing, late or out-of-order chunk")
        self.buffer += data
        self.next_index += 1
        if self.next_index < self.count:
            return None
        frame = bytes(self.buffer)
        self.reset()
        return frame


# ---- Keys ----------------------------------------------------------------------


@dataclass(frozen=True)
class NodeKeys:
    """A node's identity and its two keys, as kHEEP Calm's provisioning made them."""

    node_id: bytes
    k_data: bytes
    k_cmd: bytes

    @property
    def node_id_hex(self) -> str:
        return self.node_id.hex()

    def fingerprint(self) -> str:
        """A short name for these keys that reveals nothing of them (for the GUI)."""
        import hashlib

        digest = hashlib.sha256(self.node_id + self.k_data + self.k_cmd).hexdigest()
        return f"{self.node_id_hex} · {digest[:8]}"


C_ARRAY = r"(?:static\s+)?const\s+uint8_t\s+{name}\s*\[\s*{size}\s*\]\s*=\s*\{{([^}}]*)\}}"


def load_node_keys(path) -> NodeKeys:
    """kHEEP Calm's node key file: ``keys/node/<id>.json`` or ``keys/node/<id>_keys.h``."""
    path = Path(path)
    text = path.read_text()
    if path.suffix == ".json":
        try:
            raw = json.loads(text)
            keys = NodeKeys(bytes.fromhex(raw["node_id"]), bytes.fromhex(raw["k_data"]),
                            bytes.fromhex(raw["k_cmd"]))
        except (KeyError, TypeError, ValueError) as error:
            raise ProtocolError(f"{path.name}: not a kHEEP Calm node key file ({error})") from error
        if raw.get("status", "active") != "active":
            raise ProtocolError(f"{path.name}: the keys of node {raw['node_id']} are revoked")
    else:
        values = {}
        for name, size in (("NODE_ID", NODE_ID_SIZE), ("K_DATA", KEY_SIZE), ("K_CMD", KEY_SIZE)):
            match = re.search(C_ARRAY.format(name=name, size=size), text)
            if match is None:
                raise ProtocolError(f"{path.name}: no {name}[{size}]")
            values[name] = bytes(int(byte, 16) for byte in re.findall(r"0x([0-9a-fA-F]{2})",
                                                                         match.group(1)))
        keys = NodeKeys(values["NODE_ID"], values["K_DATA"], values["K_CMD"])
    if (len(keys.node_id), len(keys.k_data), len(keys.k_cmd)) != (NODE_ID_SIZE, KEY_SIZE, KEY_SIZE):
        raise ProtocolError(f"{path.name}: wrong key or node_id size")
    return keys


def keys_header(keys: NodeKeys) -> str:
    """firmware/ble_forwarder/kheep_keys.h for these keys (the layout of kHEEP Calm's)."""

    def c_bytes(data: bytes) -> str:
        rows = [", ".join(f"0x{b:02x}" for b in data[i:i + 8]) for i in range(0, len(data), 8)]
        return "{" + ",\n    ".join(rows) + "}"

    return "\n".join([
        "/* Generated by provision_key.py from kHEEP Calm's node keys: do not edit by hand. */",
        "/* SECRET: holds the node's keys. Never commit it (.gitignore). */",
        "#ifndef KHEEP_NODE_KEYS_H",
        "#define KHEEP_NODE_KEYS_H",
        "",
        "#include <stdint.h>",
        "",
        f'#define KHEEP_NODE_ID_HEX "{keys.node_id_hex}"',
        "/* These 4 bytes go into the AAD as they are (not a little-endian uint32_t). */",
        f"static const uint8_t NODE_ID[{NODE_ID_SIZE}] = {c_bytes(keys.node_id)};",
        "/* K_data: node -> operator (data frames, replies). ChaCha20-Poly1305. */",
        f"static const uint8_t K_DATA[{KEY_SIZE}] = {c_bytes(keys.k_data)};",
        "/* K_cmd: operator -> node (commands). ChaCha20-Poly1305. */",
        f"static const uint8_t K_CMD[{KEY_SIZE}] = {c_bytes(keys.k_cmd)};",
        "",
        "#endif /* KHEEP_NODE_KEYS_H */",
        "",
    ])


def _seal(key: bytes, nonce: bytes, plaintext: bytes, aad: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

    return ChaCha20Poly1305(key).encrypt(nonce, plaintext, aad)


def _unseal(key: bytes, nonce: bytes, sealed: bytes, aad: bytes) -> bytes:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

    try:
        return ChaCha20Poly1305(key).decrypt(nonce, sealed, aad)
    except InvalidTag as error:
        raise AuthError("tag does not verify") from error


# ---- Node frames (node -> PC) ----------------------------------------------------


class NodeFrame(NamedTuple):
    type: int
    seq: int
    salt: Optional[bytes]  # OPEN only
    sealed: bytes


def parse_node_frame(frame: bytes) -> NodeFrame:
    """The clear header of a node frame (no key needed)."""
    if len(frame) < NODE_HEADER.size + TAG_SIZE:
        raise ProtocolError(f"node frame too short ({len(frame)} bytes)")
    version, frame_type, seq = NODE_HEADER.unpack_from(frame)
    if version != VERSION or frame_type not in (OPEN, DATA, REPLY, CLOSE):
        raise ProtocolError(f"not a node frame (version {version}, type {frame_type})")
    rest = frame[NODE_HEADER.size:]
    salt = None
    if frame_type == OPEN:
        if len(rest) < SALT_SIZE + TAG_SIZE:
            raise ProtocolError("OPEN frame too short")
        salt, rest = rest[:SALT_SIZE], rest[SALT_SIZE:]
    return NodeFrame(frame_type, seq, salt, rest)


def node_aad(keys: NodeKeys, session_id: bytes, frame_type: int, seq: int) -> bytes:
    return keys.node_id + session_id + NODE_HEADER.pack(VERSION, frame_type, seq)


def unseal_node_frame(keys: NodeKeys, frame: NodeFrame, session_id: bytes,
                      salt: Optional[bytes] = None) -> bytes:
    """Check and decrypt; ``salt`` is the session's (an OPEN carries its own)."""
    salt = frame.salt if frame.type == OPEN else salt
    if salt is None:
        raise ProtocolError("no salt for this session")
    nonce = salt + struct.pack("<I", frame.seq)
    return _unseal(keys.k_data, nonce, frame.sealed,
                   node_aad(keys, session_id, frame.type, frame.seq))


def seal_node_frame(keys: NodeKeys, session_id: bytes, salt: bytes, frame_type: int, seq: int,
                    plaintext: bytes) -> bytes:
    """What the board does (for tests and simulators)."""
    header = NODE_HEADER.pack(VERSION, frame_type, seq) + (salt if frame_type == OPEN else b"")
    nonce = salt + struct.pack("<I", seq)
    return header + _seal(keys.k_data, nonce, plaintext,
                          node_aad(keys, session_id, frame_type, seq))


class Content(NamedTuple):
    """The plaintext of a node frame: ``counter``/``status``/``reason`` as the type has them."""

    type: int
    node_time: int  # ms, the node's millis()
    counter: Optional[int] = None
    status: Optional[int] = None
    result: bytes = b""
    reason: Optional[int] = None
    payload: bytes = b""


def unpack_content(frame_type: int, plaintext: bytes) -> Content:
    if len(plaintext) < 4:
        raise ProtocolError("content too short")
    (node_time,) = struct.unpack_from("<I", plaintext)
    if frame_type == DATA:
        return Content(DATA, node_time, payload=plaintext[4:])
    if len(plaintext) < 8:
        raise ProtocolError("content too short")
    (counter,) = struct.unpack_from("<I", plaintext, 4)
    rest = plaintext[8:]
    if frame_type == OPEN:
        return Content(OPEN, node_time, counter)
    if frame_type == REPLY and rest:
        return Content(REPLY, node_time, counter, status=rest[0], result=rest[1:])
    if frame_type == CLOSE and len(rest) == 1:
        return Content(CLOSE, node_time, counter, reason=rest[0])
    raise ProtocolError(f"malformed {FRAME_NAMES.get(frame_type)} content")


def device_text(payload: bytes) -> Optional[Tuple[int, bytes]]:
    """A DATA payload -> (offset, text) if it is the device's text, else None."""
    if len(payload) > 6 and payload[0] == KIND_DEVICE_TEXT and payload[1] == DEVICE_TEXT_VERSION:
        return struct.unpack_from("<I", payload, 2)[0], bytes(payload[6:])
    return None


def device_text_payload(offset: int, text: bytes) -> bytes:
    return bytes([KIND_DEVICE_TEXT, DEVICE_TEXT_VERSION]) + struct.pack("<I", offset) + text


# ---- Commands (PC -> node) -------------------------------------------------------


class CommandFrame(NamedTuple):
    session_id: bytes
    counter: int
    nonce: bytes
    sealed: bytes


def command_aad(keys: NodeKeys, session_id: bytes, salt: bytes, counter: int) -> bytes:
    return (keys.node_id + struct.pack("<BB", VERSION, CMD) + session_id + salt
            + struct.pack("<I", counter))


def build_command(keys: NodeKeys, session_id: bytes, salt: bytes, counter: int,
                  plaintext: bytes, nonce: Optional[bytes] = None) -> bytes:
    nonce = os.urandom(NONCE_SIZE) if nonce is None else nonce
    sealed = _seal(keys.k_cmd, nonce, plaintext, command_aad(keys, session_id, salt, counter))
    return CMD_HEADER.pack(VERSION, CMD, session_id, counter, nonce) + sealed


def parse_command(frame: bytes) -> CommandFrame:
    """The clear header of a command frame (no key needed)."""
    if len(frame) < CMD_HEADER.size + TAG_SIZE:
        raise ProtocolError("command frame too short")
    version, frame_type, session_id, counter, nonce = CMD_HEADER.unpack_from(frame)
    if version != VERSION or frame_type != CMD:
        raise ProtocolError("not a command frame")
    return CommandFrame(session_id, counter, nonce, frame[CMD_HEADER.size:])


def unseal_command(keys: NodeKeys, frame: CommandFrame, salt: bytes) -> bytes:
    return _unseal(keys.k_cmd, frame.nonce, frame.sealed,
                   command_aad(keys, frame.session_id, salt, frame.counter))


def pack_command(name: str, value=None) -> bytes:
    """A command and its value -> plaintext (only what this PC sends itself)."""
    opcode = OPCODES[name]
    if name in ("SESSION_START", "SESSION_STOP", "START", "STOP", "READY"):
        return bytes([opcode])
    if name == "SET_CURRENT":
        return bytes([opcode, value // IDAC_STEP_NA])
    raise ProtocolError(f"{name} is not sent by this PC")


def unpack_command(plaintext: bytes) -> Tuple[str, object]:
    """Plaintext -> (name, value), as kheep-calm's commands decode them."""
    if not plaintext:
        raise ProtocolError("empty command")
    opcode, args = plaintext[0], plaintext[1:]
    name = NAMES.get(opcode)
    if name is None:
        raise ProtocolError(f"unknown opcode 0x{opcode:02x}")

    def need(size: int) -> None:
        if len(args) != size:
            raise ProtocolError(f"{name}: {len(args)} bytes of arguments, expected {size}")

    def choice(index: int, options: Tuple[str, ...]) -> str:
        if index >= len(options):
            raise ProtocolError(f"{name}: option {index} out of range")
        return options[index]

    if name in ("SESSION_START", "SESSION_STOP", "START", "STOP", "READY"):
        need(0)
        return name, None
    if name == "SET_CURRENT":
        need(1)
        return name, args[0] * IDAC_STEP_NA
    if name == "SET_RATE":
        need(2)
        return name, struct.unpack("<H", args)[0]
    if name == "SET_PROC":
        need(1)
        return name, choice(args[0], PROC_OPTIONS)
    if name == "SET_MODE":
        need(1)
        return name, choice(args[0], MODE_OPTIONS)
    if name == "SET_BLE":
        need(4)
        interval, latency = struct.unpack("<HH", args)
        return name, (interval * 1.25, latency)
    need(2)  # SET_PROCESSING
    if args[1] > 1:
        raise ProtocolError(f"{name}: debug must be 0 or 1")
    return name, (choice(args[0], PROCESSING_LEVELS), bool(args[1]))


# ---- The device's text -----------------------------------------------------------


class TextStream:
    """device_text pieces back into lines; lost bytes never join two lines.

    The same rules as kheep-calm's kheep/devices/stream.py.
    """

    def __init__(self) -> None:
        self.expected = 0
        self.buffer = bytearray()
        self.discarding = False
        self.lost = 0
        self.late = 0

    def feed(self, offset: int, text: bytes) -> List[bytes]:
        end = offset + len(text)
        if end <= self.expected:
            self.late += 1
            return []
        if offset > self.expected:
            self.lost += offset - self.expected
            self.buffer.clear()
            self.discarding = True
        elif offset < self.expected:
            text = text[self.expected - offset:]
        self.expected = end
        self.buffer += text
        lines = []
        while b"\n" in self.buffer:
            line, _, rest = bytes(self.buffer).partition(b"\n")
            self.buffer[:] = rest
            if self.discarding:
                self.discarding = False
            else:
                lines.append(line.rstrip(b"\r"))
        if len(self.buffer) > MAX_LINE:
            self.lost += len(self.buffer)
            self.buffer.clear()
            self.discarding = True
        return lines


# ---- Sessions as the PC sees them ------------------------------------------------


@dataclass
class Session:
    """A session the PC knows: its id, its salt once OPEN arrived, who opened it."""

    session_id: bytes
    local: bool  # opened by this PC (LocalOperator), not by a dashboard
    salt: Optional[bytes] = None
    closed: bool = False


class LocalOperator:
    """The PC as the operator, when no dashboard is: opens a session, sends commands.

    ``start()`` -> SESSION_START; feed the node's OPEN to ``opened``; then
    ``command("START")`` and so on. Counters and nonces as the dashboard's.
    """

    def __init__(self, keys: NodeKeys) -> None:
        self.keys = keys
        self.session = None  # type: Optional[Session]
        self.counter = 0

    def start(self) -> bytes:
        self.session = Session(os.urandom(SESSION_ID_SIZE), local=True)
        self.counter = 0
        return build_command(self.keys, self.session.session_id, ZERO_SALT, 0,
                             pack_command("SESSION_START"))

    def command(self, name: str, value=None) -> bytes:
        if self.session is None or self.session.salt is None:
            raise ProtocolError("the session is not open yet")
        self.counter += 1
        return build_command(self.keys, self.session.session_id, self.session.salt,
                             self.counter, pack_command(name, value))


class SessionBook:
    """Every session the PC has seen a SESSION_START for: decrypts the node's frames.

    The PC sees each command go by (it writes them to the board), so it knows
    each session_id; the salt comes in clear in the session's OPEN. A frame is
    tried against the most recent sessions first.
    """

    def __init__(self, keys: NodeKeys, keep: int = 4) -> None:
        self.keys = keys
        self.keep = keep
        self.sessions = []  # type: List[Session]

    def starting(self, session_id: bytes, local: bool) -> Session:
        for session in self.sessions:
            if session.session_id == session_id:
                return session
        session = Session(session_id, local)
        self.sessions = ([session] + self.sessions)[:self.keep]
        return session

    def find(self, session_id: bytes) -> Optional[Session]:
        return next((s for s in self.sessions if s.session_id == session_id), None)

    def open(self, frame: bytes) -> Tuple[Session, NodeFrame, Content]:
        """Verify and decrypt a node frame; ``AuthError`` if no known session's keys fit."""
        parsed = parse_node_frame(frame)
        for session in self.sessions:
            salt = parsed.salt if parsed.type == OPEN else session.salt
            if salt is None:
                continue
            try:
                plaintext = unseal_node_frame(self.keys, parsed, session.session_id, salt)
            except AuthError:
                continue
            if parsed.type == OPEN:
                session.salt = parsed.salt
            content = unpack_content(parsed.type, plaintext)
            if parsed.type == CLOSE:
                session.closed = True
            return session, parsed, content
        raise AuthError("no known session opens this frame")

    def unseal_command(self, frame: bytes) -> Tuple[Session, int, bytes]:
        """A command this PC passed to the node, once the node accepted it: its plaintext."""
        parsed = parse_command(frame)
        session = self.find(parsed.session_id)
        if session is None or session.salt is None:
            raise ProtocolError("the command's session is not known")
        return session, parsed.counter, unseal_command(self.keys, parsed, session.salt)


def describe(frame_type: int) -> str:
    return FRAME_NAMES.get(frame_type, f"type {frame_type}")


def as_dict(content: Content) -> Dict[str, object]:
    out = {"type": describe(content.type), "node_time": content.node_time}
    if content.counter is not None:
        out["counter"] = content.counter
    if content.status is not None:
        out["status"] = STATUS.get(content.status, content.status)
    if content.reason is not None:
        out["reason"] = CLOSE_REASONS.get(content.reason, content.reason)
    return out
