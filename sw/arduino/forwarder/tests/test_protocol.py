import json
import os
import struct
import tempfile
import unittest
from pathlib import Path

import protocol
from protocol import (
    CLOSE, DATA, OPEN, REPLY, ZERO_SALT, AuthError, LocalOperator, NodeKeys, ProtocolError,
    Reassembler, SessionBook, TextStream,
)

KEYS = NodeKeys(bytes([0, 0, 0, 1]), bytes(range(32)), bytes(range(32, 64)))
SESSION = bytes(range(8))
SALT = bytes([7]) * 8


def node_frame(frame_type, seq, plaintext, session=SESSION, salt=SALT, keys=KEYS):
    return protocol.seal_node_frame(keys, session, salt, frame_type, seq, plaintext)


class ChunkTests(unittest.TestCase):
    def test_round_trip_up_to_the_largest_frame(self):
        for size in (22, 100, protocol.MAX_FRAME):
            frame = os.urandom(size)
            fragments = Reassembler()
            out = [fragments.feed(chunk) for chunk in protocol.split(frame, 9)]
            self.assertEqual(out[-1], frame)
            self.assertTrue(all(o is None for o in out[:-1]))

    def test_out_of_order_and_oversized_are_rejected(self):
        chunks = protocol.split(bytes(40), 1)
        fragments = Reassembler()
        with self.assertRaises(ProtocolError):
            fragments.feed(chunks[1])
        with self.assertRaises(ProtocolError):
            protocol.split(bytes(protocol.MAX_FRAME + 1), 1)
        self.assertEqual([fragments.feed(c) for c in chunks][-1], bytes(40))


class KeyFileTests(unittest.TestCase):
    def test_kheep_calm_json_and_header_give_the_same_keys(self):
        with tempfile.TemporaryDirectory() as folder:
            as_json = Path(folder) / "00000001.json"
            as_json.write_text(json.dumps({"node_id": "00000001", "k_data": KEYS.k_data.hex(),
                                           "k_cmd": KEYS.k_cmd.hex(), "status": "active"}))
            header = Path(folder) / "kheep_keys.h"
            header.write_text(protocol.keys_header(KEYS))
            self.assertEqual(protocol.load_node_keys(as_json), KEYS)
            self.assertEqual(protocol.load_node_keys(header), KEYS)

    def test_revoked_or_broken_files_are_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "n.json"
            path.write_text(json.dumps({"node_id": "00000001", "k_data": "00" * 32,
                                        "k_cmd": "00" * 32, "status": "revoked"}))
            with self.assertRaises(ProtocolError):
                protocol.load_node_keys(path)
            path.write_text("{}")
            with self.assertRaises(ProtocolError):
                protocol.load_node_keys(path)

    def test_fingerprint_reveals_no_key(self):
        fingerprint = KEYS.fingerprint()
        self.assertTrue(fingerprint.startswith("00000001"))
        self.assertNotIn(KEYS.k_data.hex()[:8], fingerprint)


class FrameTests(unittest.TestCase):
    def test_a_session_is_followed_from_its_open(self):
        book = SessionBook(KEYS)
        book.starting(SESSION, local=False)
        session, parsed, content = book.open(node_frame(OPEN, 0, struct.pack("<II", 5, 0)))
        self.assertEqual((parsed.type, session.salt, content.counter), (OPEN, SALT, 0))
        payload = protocol.device_text_payload(0, b"S,@1\n")
        _, parsed, content = book.open(node_frame(DATA, 1, struct.pack("<I", 6) + payload))
        self.assertEqual(protocol.device_text(content.payload), (0, b"S,@1\n"))
        _, _, reply = book.open(node_frame(REPLY, 2, struct.pack("<II", 7, 3) + b"\x00"))
        self.assertEqual((reply.counter, reply.status), (3, 0))
        _, _, close = book.open(node_frame(CLOSE, 3, struct.pack("<II", 8, 4) + b"\x00"))
        self.assertTrue(session.closed and close.reason == 0)

    def test_a_frame_of_another_session_or_key_is_refused(self):
        book = SessionBook(KEYS)
        book.starting(SESSION, local=False)
        book.open(node_frame(OPEN, 0, struct.pack("<II", 5, 0)))
        with self.assertRaises(AuthError):
            book.open(node_frame(DATA, 1, b"\0" * 10, session=bytes(8)))
        other = NodeKeys(KEYS.node_id, bytes(32), KEYS.k_cmd)
        with self.assertRaises(AuthError):
            book.open(node_frame(DATA, 1, b"\0" * 10, keys=other))

    def test_commands_round_trip_and_decode_as_kheep_calm(self):
        frame = protocol.build_command(KEYS, SESSION, SALT, 4, bytes([0x15, 1, 1]))
        parsed = protocol.parse_command(frame)
        self.assertEqual((parsed.session_id, parsed.counter), (SESSION, 4))
        plaintext = protocol.unseal_command(KEYS, parsed, SALT)
        self.assertEqual(protocol.unpack_command(plaintext),
                         ("SET_PROCESSING", ("decomposition", True)))
        with self.assertRaises(AuthError):
            protocol.unseal_command(KEYS, parsed, ZERO_SALT)
        self.assertEqual(protocol.unpack_command(bytes([0x10, 8])), ("SET_CURRENT", 320))
        self.assertEqual(protocol.unpack_command(bytes([0x11, 0xE8, 0x03])), ("SET_RATE", 1000))
        self.assertEqual(protocol.unpack_command(bytes([0x12, 1])), ("SET_PROC", "edge_pc"))
        for bad in (bytes([0x10]), bytes([0x15, 3, 0]), bytes([0x15, 0, 2]), bytes([0x7E])):
            with self.assertRaises(ProtocolError):
                protocol.unpack_command(bad)

    def test_local_operator_opens_with_the_zero_salt(self):
        operator = LocalOperator(KEYS)
        start = protocol.parse_command(operator.start())
        self.assertEqual(start.counter, 0)
        self.assertEqual(protocol.unseal_command(KEYS, start, ZERO_SALT), b"\x01")
        with self.assertRaises(ProtocolError):
            operator.command("START")
        operator.session.salt = SALT
        frame = protocol.parse_command(operator.command("START"))
        self.assertEqual((frame.counter, protocol.unseal_command(KEYS, frame, SALT)), (1, b"\x03"))


class TextStreamTests(unittest.TestCase):
    def test_lines_across_pieces_and_a_loss(self):
        stream = TextStream()
        self.assertEqual(stream.feed(0, b"C,2,8\r\nS,@1,"), [b"C,2,8"])
        self.assertEqual(stream.feed(12, b"1,2\nF"), [b"S,@1,1,2"])
        # bytes 17..20 lost: the F line is cut and dropped, the next one kept
        self.assertEqual(stream.feed(21, b"tail\nX,@3\n"), [b"X,@3"])
        self.assertEqual(stream.lost, 4)
        self.assertEqual(stream.feed(0, b"old"), [])
        self.assertEqual(stream.late, 1)


if __name__ == "__main__":
    unittest.main()
