#!/usr/bin/env python3
"""The GUI as the kHEEP node's host: routing, reading and the frames log (no BLE, no Tk).

The board is simulated with protocol.seal_node_frame, as the firmware seals.

Run: python3 -m unittest discover -s sw -p 'test_*.py'
"""

import csv
from pathlib import Path
import struct
import tempfile
import unittest


def protocol():
    from gui.sdk.arduino.panel import load_protocol

    return load_protocol()


class Board:
    """What the firmware answers, sealed with the node's keys."""

    def __init__(self, p, keys, salt=bytes(range(100, 108))):
        self.p, self.keys, self.salt = p, keys, salt
        self.session, self.seq = None, 0

    def receive(self, frame):
        p = self.p
        parsed = p.parse_command(frame)
        own = self.session == parsed.session_id
        plaintext = p.unseal_command(self.keys, parsed, self.salt if own else p.ZERO_SALT)
        if plaintext[0] == 0x01:
            self.session, self.seq = parsed.session_id, 0
            return self.seal(p.OPEN, struct.pack("<II", 1, parsed.counter))
        return self.seal(p.REPLY, struct.pack("<II", 2, parsed.counter) + b"\x00")

    def seal(self, frame_type, plaintext):
        frame = self.p.seal_node_frame(self.keys, self.session, self.salt, frame_type, self.seq,
                                       plaintext)
        self.seq += 1
        return frame

    def text(self, offset, text):
        return self.seal(self.p.DATA, struct.pack("<I", 3) + self.p.device_text_payload(offset, text))


class NodeHostTests(unittest.TestCase):
    def setUp(self):
        from gui.sdk.arduino.node_link import NodeHost

        self.p = protocol()
        self.keys = self.p.NodeKeys(bytes([0, 0, 0, 1]), bytes(range(32)), bytes(range(32, 64)))
        self.host = NodeHost(self.p, self.keys)
        self.board = Board(self.p, self.keys)

    def dashboard_session(self):
        session_id = bytes(range(8))
        start = self.p.build_command(self.keys, session_id, self.p.ZERO_SALT, 0, b"\x01")
        self.host.from_gateway(start)
        routed = self.host.from_node(self.board.receive(start))
        self.assertTrue(routed.forward and routed.type == "OPEN")
        return session_id

    def test_dashboard_frames_are_forwarded_and_read(self):
        self.dashboard_session()
        first = self.host.from_node(self.board.text(0, b"C,2,8,10,2\nS,@1,1,10"))
        second = self.host.from_node(self.board.text(20, b"00,10,8,1,2500\n"))
        self.assertTrue(first.forward and second.forward)
        self.assertEqual([line for _, line in first.lines + second.lines],
                         [b"C,2,8,10,2", b"S,@1,1,1000,10,8,1,2500"])
        self.assertIn("offset 20", second.decrypted)

    def test_a_device_command_runs_once_the_node_accepted_it(self):
        session_id = self.dashboard_session()
        salt = self.board.salt
        command = self.p.build_command(self.keys, session_id, salt, 1, bytes([0x15, 2, 1]))
        self.host.from_gateway(command)
        routed = self.host.from_node(self.board.receive(command))
        self.assertEqual(routed.execute, ("SET_PROCESSING", ("features", True)))
        start = self.p.build_command(self.keys, session_id, salt, 2, b"\x03")
        self.host.from_gateway(start)
        self.assertIsNone(self.host.from_node(self.board.receive(start)).execute)  # node's own

    def test_a_local_session_is_not_forwarded(self):
        opened = self.host.from_node(self.board.receive(self.host.local_start()))
        self.assertFalse(opened.forward)
        self.assertTrue(opened.opened_local and self.host.local_open)
        self.board.receive(self.host.local_command("START"))
        data = self.host.from_node(self.board.text(0, b"[i] hi\n"))
        self.assertFalse(data.forward)
        self.assertEqual([line for _, line in data.lines], [b"[i] hi"])

    def test_frames_of_an_unknown_session_still_go_to_the_gateway(self):
        other = Board(self.p, self.keys)
        other.session = bytes(8)
        routed = self.host.from_node(other.text(0, b"x\n"))
        self.assertTrue(routed.forward and routed.lines == [])
        self.assertEqual(self.host.foreign_frames, 1)


class AutosaveTests(unittest.TestCase):
    def test_lines_and_frames_are_saved_encrypted_and_decrypted(self):
        from gui.sdk.heepidermis.panel import PacketHistory

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "arduino_last_output.csv"
            history = PacketHistory(lambda message: None, path=path)
            history.record_frame("node→pc", "DATA", 3, "1a2b3c4d", b"\x01\x02",
                                 "t=3 ms, offset 0: b'S,...'")
            history.feed("S,@1,1,1000,10,8,2,2500,2600", 100.0)
            history.close()
            with open(str(path) + ".frames.csv", newline="") as stream:
                rows = list(csv.reader(stream))
            self.assertEqual(rows[0][1:], ["direction", "type", "seq_or_counter", "session",
                                           "encrypted_hex", "decrypted"])
            self.assertEqual(rows[1][1:6], ["node→pc", "DATA", "3", "1a2b3c4d", "0102"])
            self.assertIn("S,@1,1,1000", Path(str(path) + ".uart.log").read_text())
            self.assertGreaterEqual(len(path.read_text().splitlines()), 3)  # header + 2 samples

    def test_demo_mode_writes_nothing(self):
        from gui.sdk.heepidermis.panel import PacketHistory

        history = PacketHistory(lambda message: None)
        history.record_frame("node→pc", "DATA", 0, "", b"\x00", "")
        history.feed("S,@1,1,1000,10,8,1,2500", 100.0)
        self.assertIsNone(history.csv_file)


if __name__ == "__main__":
    unittest.main()
