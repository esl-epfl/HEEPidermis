"""The GUI as the kHEEP node's host: between the board (BLE) and the gateway (TCP).

The board is a kHEEP Calm node (sw/arduino/forwarder): it seals everything it
sends and checks every command. The GUI, which holds the BLE connection, is
the gateway's *node link* (kheep-calm ``gateway --link tcp``)::

    board ──BLE──► GUI ──TCP 127.0.0.1:7733──► gateway ──MQTT──► cloud ──► dashboard
          ◄──────     ◄──────────────────────          ◄──────        ◄──────

- **Node frames** go to the gateway unchanged, except those of a session
  the GUI opened itself (``local``): the dashboard knows nothing of those.
- **Command frames** from the gateway go to the board unchanged.
- The GUI holds the node's keys (kHEEP Calm ``keys/node/<id>.json``), so it
  also **reads** what goes by: it shows the device's lines, logs every frame
  encrypted and decrypted, and, when the board accepts a command meant for
  the HEEPidermis (REPLY OK to SET_CURRENT, SET_RATE, ...), it **runs** it
  (over JTAG, ``device_commands.py``): the board cannot reach the chip.
- With no dashboard, the GUI opens a ``local`` session itself, so the board
  still streams (``LocalOperator``).

``NodeHost`` is the logic, with no BLE, Tk or socket (tested in
test_node_link.py); ``GatewayServer`` is the TCP side, in the BLE worker's loop.
"""

from __future__ import annotations

import asyncio
import struct
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Tuple

LENGTH = struct.Struct("<H")  # kheep-calm kheep/protocol/length_prefix.py
DEFAULT_PORT = 7733
QUEUE_LIMIT = 2000  # node frames kept for a gateway that is not connected
DELEGATED = ("SET_CURRENT", "SET_RATE", "SET_PROC", "SET_MODE", "SET_PROCESSING")


@dataclass
class Routed:
    """What to do with one node frame."""

    frame: bytes
    forward: bool  # to the gateway
    type: str = "?"
    seq: Optional[int] = None
    session: str = ""  # first bytes of the session_id, "local" marked
    decrypted: str = ""  # for the frames log
    lines: List[Tuple[int, bytes]] = field(default_factory=list)  # (node_time ms, line)
    execute: Optional[Tuple[str, object]] = None  # a command the board accepted, for the chip
    answered: Optional[Tuple[str, object, str]] = None  # (command, value, status) of a REPLY
    note: str = ""
    opened_local: bool = False  # the local session's OPEN: time to send START


class NodeHost:
    """Routes and reads the frames between the board and the gateway (no I/O)."""

    def __init__(self, protocol, keys) -> None:
        self.protocol = protocol
        self.keys = keys
        self.book = protocol.SessionBook(keys)
        self.operator = protocol.LocalOperator(keys)
        self.pending = {}  # (session_id, counter) -> command frame, until the node answers
        self.streams = {}  # session_id -> TextStream
        self.foreign_frames = 0  # frames no known session opens (a session opened elsewhere)

    # ---- commands -------------------------------------------------------------

    def from_gateway(self, frame: bytes) -> str:
        """A command frame from the gateway, about to go to the board: remembered."""
        parsed = self.protocol.parse_command(frame)  # ProtocolError if not a command
        self.book.starting(parsed.session_id, local=False)
        self.pending[(parsed.session_id, parsed.counter)] = frame
        return f"CMD #{parsed.counter} session {parsed.session_id.hex()[:8]}"

    def local_start(self) -> bytes:
        frame = self.operator.start()
        self.book.starting(self.operator.session.session_id, local=True)
        self.book.find(self.operator.session.session_id).local = True
        return frame

    def local_command(self, name: str, value=None) -> Optional[bytes]:
        session = self.operator.session
        if session is None or session.closed:
            return None
        known = self.book.find(session.session_id)
        if known is None or known.salt is None or known.closed:
            return None
        session.salt = known.salt
        return self.operator.command(name, value)

    @property
    def local_open(self) -> bool:
        session = self.operator.session
        known = self.book.find(session.session_id) if session else None
        return bool(known and known.salt and not known.closed)

    # ---- node frames ----------------------------------------------------------

    def from_node(self, frame: bytes) -> Routed:
        p = self.protocol
        try:
            session, parsed, content = self.book.open(frame)
        except p.AuthError:
            self.foreign_frames += 1
            try:
                parsed = p.parse_node_frame(frame)
                kind, seq = p.describe(parsed.type), parsed.seq
            except p.ProtocolError:
                kind, seq = "?", None
            return Routed(frame, True, kind, seq, "?", note="not ours to read: forwarded")
        except p.ProtocolError as error:
            return Routed(frame, True, "?", note=f"malformed: {error}")
        routed = Routed(frame, not session.local, p.describe(parsed.type), parsed.seq,
                        ("local " if session.local else "") + session.session_id.hex()[:8])
        routed.decrypted = self._describe(content)
        if parsed.type == p.OPEN:
            self.streams[session.session_id] = p.TextStream()
            routed.opened_local = session.local
        elif parsed.type == p.DATA:
            piece = p.device_text(content.payload)
            if piece is not None:
                offset, text = piece
                stream = self.streams.setdefault(session.session_id, p.TextStream())
                routed.lines = [(content.node_time, line) for line in stream.feed(offset, text)]
                routed.decrypted = f"t={content.node_time} ms, offset {offset}: {text!r}"
        elif parsed.type == p.REPLY:
            routed.answered = self._answered(session, content)
            if routed.answered and routed.answered[2] == "OK" and routed.answered[0] in DELEGATED:
                routed.execute = routed.answered[:2]
        return routed

    def _answered(self, session, content) -> Optional[Tuple[str, object, str]]:
        """The gateway command a REPLY answers: (name, value, status); None for local ones."""
        frame = self.pending.pop((session.session_id, content.counter), None)
        if frame is None:
            return None
        try:
            _, _, plaintext = self.book.unseal_command(frame)
            name, value = self.protocol.unpack_command(plaintext)
        except self.protocol.ProtocolError:
            return None
        return name, value, self.protocol.STATUS.get(content.status, str(content.status))

    def _describe(self, content) -> str:
        info = self.protocol.as_dict(content)
        return ", ".join(f"{key}={value}" for key, value in info.items())


class GatewayServer:
    """The gateway's TCP node link: one gateway at a time, frames length-prefixed both ways.

    Runs in the BLE worker's asyncio loop, only while the board is connected
    (to the gateway, a link that is up is a node it can reach).
    """

    def __init__(self, port: int, on_command: Callable, log: Callable[[str], None],
                 on_state: Callable[[bool], None] = lambda connected: None) -> None:
        self.port = port
        self.on_command = on_command  # async (frame) -> None
        self.log = log
        self.on_state = on_state  # a gateway connected (True) or left (False)
        self.server = None
        self.writer = None
        self.queue: List[bytes] = []

    @property
    def connected(self) -> bool:
        return self.writer is not None

    async def start(self) -> bool:
        try:
            self.server = await asyncio.start_server(self._serve, "127.0.0.1", self.port)
        except OSError as error:
            self.log(f"Gateway link: cannot listen on 127.0.0.1:{self.port} ({error}); "
                     "is the kHEEP emulator running?")
            return False
        self.log(f"Gateway link: listening on 127.0.0.1:{self.port}")
        return True

    async def stop(self) -> None:
        if self.writer is not None:
            self.writer.close()
            self.writer = None
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
            self.server = None

    async def send(self, frame: bytes) -> None:
        if self.writer is None:
            self.queue = (self.queue + [frame])[-QUEUE_LIMIT:]
            return
        try:
            self.writer.write(LENGTH.pack(len(frame)) + frame)
            await self.writer.drain()
        except ConnectionError:
            self.queue.append(frame)

    async def _serve(self, reader, writer) -> None:
        peer = writer.get_extra_info("peername")
        if self.writer is not None:
            self.log(f"Gateway link: refused {peer}, a gateway is already connected")
            writer.close()
            return
        self.writer = writer
        self.log(f"Gateway link: gateway connected from {peer}")
        self.on_state(True)
        queued, self.queue = self.queue, []
        for frame in queued:
            await self.send(frame)
        try:
            while True:
                (size,) = LENGTH.unpack(await reader.readexactly(LENGTH.size))
                await self.on_command(await reader.readexactly(size))
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            if self.writer is writer:
                self.writer = None
            writer.close()
            self.log("Gateway link: gateway disconnected")
            self.on_state(False)
