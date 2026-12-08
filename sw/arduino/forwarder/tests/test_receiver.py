import argparse
import contextlib
import io
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

from protocol import DATA_UUID, MODE_UUID, RAW_DATA_UUID
from receiver import receive


class ReceiverTests(unittest.IsolatedAsyncioTestCase):
    async def run_receiver(self, raw, notifications, key=None):
        events = []
        device = SimpleNamespace(name="TestUART", address="00:11:22:33:44:55")

        class Client:
            services = SimpleNamespace(get_characteristic=lambda _uuid: object())

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                pass

            async def start_notify(self, uuid, callback):
                events.append(("subscribe", uuid))
                self.callback = callback
                if not raw:
                    for packet in notifications:
                        callback(None, bytearray(packet))

            async def write_gatt_char(self, uuid, value, response):
                events.append(("write", uuid, value, response))
                if raw:
                    for packet in notifications:
                        self.callback(None, bytearray(packet))

        args = argparse.Namespace(raw=raw, count=1, address=None, timeout=1)
        output = io.StringIO()
        with patch("receiver.BleakScanner.find_device_by_filter", new=AsyncMock(return_value=device)), \
             patch("receiver.BleakClient", return_value=Client()), \
             contextlib.redirect_stdout(output):
            await receive(args, key)
        return events, output.getvalue()

    async def test_raw_forwards_non_utf8_and_control_bytes_without_key(self):
        payload = b"no newline\x00\xff\x1b\r"
        with patch("receiver.decrypt_frame", side_effect=AssertionError("raw must not decrypt")):
            events, output = await self.run_receiver(True, [payload])
        self.assertEqual(events, [
            ("subscribe", RAW_DATA_UUID), ("write", MODE_UUID, b"\x01", True),
        ])
        self.assertIn(payload.hex(" "), output)
        self.assertIn(repr(payload), output)
        self.assertNotIn("\x1b", output)
        self.assertNotIn("Decrypted:", output)

    async def test_default_mode_still_authenticates_and_decrypts_lines(self):
        key = bytes(range(32))
        nonce = bytes(range(12))
        frame = b"\x01" + nonce + ChaCha20Poly1305(key).encrypt(nonce, b"temperature=23.5", b"\x01")
        count = (len(frame) + 15) // 16
        chunks = [bytes([0, 0, index, count]) + frame[index * 16:(index + 1) * 16]
                  for index in range(count)]
        events, output = await self.run_receiver(False, chunks, key)
        self.assertEqual(events, [
            ("write", MODE_UUID, b"\x00", True), ("subscribe", DATA_UUID),
        ])
        self.assertIn('Decrypted: "temperature=23.5"', output)


if __name__ == "__main__":
    unittest.main()
