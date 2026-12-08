import struct
import unittest
from unittest.mock import patch

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

from protocol import LineStream, Reassembler, decrypt_frame


class ProtocolTests(unittest.TestCase):
    def test_split_lines_recover_after_a_whole_encrypted_frame_is_lost(self):
        stream = LineStream()
        self.assertEqual(stream.feed(b"S,@1,1,1000,10,8,3,1000,", 10), [])
        # Nonce 11 was dropped. Do not interpret the surviving suffix as data.
        self.assertEqual(stream.feed(b"3000\n", 12), [])
        self.assertEqual(stream.feed(b"S,@1,2,1300,10,8,1,4000\n", 13),
                         [b"S,@1,2,1300,10,8,1,4000"])

    def test_split_line_and_rejected_fragment_recovery(self):
        stream = LineStream()
        self.assertEqual(stream.feed(b"S,1000,", 1), [])
        self.assertEqual(stream.feed(b"2000\n", 2), [b"S,1000,2000"])
        stream.feed(b"S,3000,", 3)
        stream.lost()
        self.assertEqual(stream.feed(b"4000\n", 4), [])
        self.assertEqual(stream.feed(b"S,5000\n", 5), [b"S,5000"])

    def setUp(self):
        self.key = bytes(range(32))
        self.nonce = bytes(range(12))

    def frame(self, plaintext):
        return b"\x01" + self.nonce + ChaCha20Poly1305(self.key).encrypt(self.nonce, plaintext, b"\x01")

    def chunks(self, frame, message_id=42):
        count = (len(frame) + 15) // 16
        return [struct.pack("<HBB", message_id, index, count) + frame[index * 16:(index + 1) * 16]
                for index in range(count)]

    def test_boundary_sizes_and_utf8(self):
        for plaintext in [b"", b"hello", b"x" * 128, "Hello, café 👋".encode()]:
            with self.subTest(length=len(plaintext)):
                assembler = Reassembler()
                chunks = self.chunks(self.frame(plaintext))
                for chunk in chunks[:-1]:
                    self.assertIsNone(assembler.feed(chunk))
                frame = assembler.feed(chunks[-1])
                self.assertEqual(decrypt_frame(self.key, frame), plaintext)

    def test_tampering_and_wrong_key_never_return_plaintext(self):
        frame = self.frame(b"secret")
        for offset in [1, 13, len(frame) - 1]:
            modified = bytearray(frame)
            modified[offset] ^= 1
            with self.assertRaises(InvalidTag):
                decrypt_frame(self.key, bytes(modified))
        with self.assertRaises(InvalidTag):
            decrypt_frame(bytes(32), frame)
        with self.assertRaises(ValueError):
            decrypt_frame(self.key, b"\x02" + frame[1:])

    def test_fragment_loss_duplicate_and_recovery(self):
        chunks = self.chunks(self.frame(b"x" * 60))
        for bad_chunk in [chunks[3], chunks[1]]:
            assembler = Reassembler()
            assembler.feed(chunks[0])
            assembler.feed(chunks[1])
            with self.assertRaises(ValueError):
                assembler.feed(bad_chunk)
            result = None
            for chunk in chunks:
                result = assembler.feed(chunk)
            self.assertEqual(decrypt_frame(self.key, result), b"x" * 60)

    def test_timeout_and_limits(self):
        assembler = Reassembler()
        chunks = self.chunks(self.frame(b"hello"))
        with patch("protocol.time.monotonic", return_value=100):
            assembler.feed(chunks[0])
        with patch("protocol.time.monotonic", return_value=104):
            with self.assertRaises(ValueError):
                assembler.feed(chunks[1])
        for invalid in [b"", b"x" * 21, struct.pack("<HBB", 0, 0, 255) + b"x"]:
            with self.assertRaises(ValueError):
                assembler.feed(invalid)
        with self.assertRaises(ValueError):
            for chunk in self.chunks(self.frame(b"x" * 129)):
                assembler.feed(chunk)


if __name__ == "__main__":
    unittest.main()
