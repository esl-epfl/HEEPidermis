import struct
import unittest

import protocol
from protocol import NodeKeys
from receiver import Receiver

KEYS = NodeKeys(bytes([0, 0, 0, 1]), bytes(range(32)), bytes(range(32, 64)))
SALT = bytes([9]) * 8


class ReceiverTests(unittest.TestCase):
    def test_opens_starts_and_prints_lines(self):
        receiver = Receiver(KEYS)
        start = protocol.parse_command(receiver.start())
        self.assertEqual(protocol.unseal_command(KEYS, start, protocol.ZERO_SALT), b"\x01")
        session = start.session_id

        def seal(frame_type, seq, plaintext):
            return protocol.seal_node_frame(KEYS, session, SALT, frame_type, seq, plaintext)

        lines, command = receiver.frame(seal(protocol.OPEN, 0, struct.pack("<II", 1, 0)))
        parsed = protocol.parse_command(command)
        self.assertEqual(protocol.unseal_command(KEYS, parsed, SALT), b"\x03")  # START
        text = struct.pack("<I", 2) + protocol.device_text_payload(0, b"S,@1,1\nC,0")
        lines, command = receiver.frame(seal(protocol.DATA, 1, text))
        self.assertEqual((lines, command), ([b"S,@1,1"], None))
        self.assertEqual(receiver.frame(b"\x01\x02" + bytes(30)), ([], None))  # rejected


if __name__ == "__main__":
    unittest.main()
