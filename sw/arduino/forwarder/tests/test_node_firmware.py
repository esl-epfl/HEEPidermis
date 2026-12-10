"""The firmware's KheepNode (C++, built for the host) against protocol.py.

Builds tests/node_driver.cpp with the board's own Crypto library (installed
by setup.sh in .arduino/); skipped when that library or a C++ compiler is
missing.
"""

import shutil
import struct
import subprocess
import unittest
from pathlib import Path

import protocol
from protocol import CLOSE, DATA, OPEN, REPLY, ZERO_SALT, NodeKeys, SessionBook

ROOT = Path(__file__).resolve().parents[1]
CRYPTO = ROOT / ".arduino" / "libraries" / "Crypto-0.4.0" / "src"
DRIVER = ROOT / ".tools" / "node_driver"
SOURCES = ("ChaChaPoly", "ChaCha", "Poly1305", "Crypto", "Cipher", "AuthenticatedCipher")
KEYS = NodeKeys(bytes([0, 0, 0, 1]), bytes(range(32)), bytes(range(32, 64)))
SALT = bytes(range(100, 108))
SESSION, OTHER = bytes(range(8)), bytes(range(8, 16))


def build_driver():
    compiler = shutil.which("c++")
    if compiler is None or not CRYPTO.is_dir():
        return None
    DRIVER.parent.mkdir(exist_ok=True)
    subprocess.run([compiler, "-std=c++11", "-O1", f"-I{CRYPTO}",
                    f"-I{ROOT / 'firmware' / 'ble_forwarder'}",
                    str(ROOT / "tests" / "node_driver.cpp"),
                    *(str(CRYPTO / f"{name}.cpp") for name in SOURCES), "-o", str(DRIVER)],
                   check=True)
    return DRIVER


def run(requests):
    """Requests ("cmd" | "data", bytes) -> per request: (status line, [frames])."""
    stdin = "".join(f"{verb} {data.hex()}\n" for verb, data in requests)
    out = subprocess.run([str(DRIVER), KEYS.node_id.hex(), KEYS.k_data.hex(), KEYS.k_cmd.hex(),
                          SALT.hex()], input=stdin, capture_output=True, text=True, check=True)
    answers, frames = [], []
    for line in out.stdout.splitlines():
        word, _, rest = line.partition(" ")
        if word == "frame":
            frames.append(bytes.fromhex(rest))
        elif word in ("ok", "ignored"):
            answers.append((line, frames))
            frames = []
    return answers


def command(session, salt, counter, plaintext):
    return ("cmd", protocol.build_command(KEYS, session, salt, counter, plaintext))


@unittest.skipIf(build_driver() is None, "no C++ compiler or Crypto library (run setup.sh)")
class NodeFirmwareTests(unittest.TestCase):
    def test_a_whole_session_as_the_dashboard_sees_it(self):
        text = protocol.device_text_payload(0, b"S,@1,1,1000,10,8,1,2500\n")
        answers = run([
            command(SESSION, ZERO_SALT, 0, b"\x01"),  # SESSION_START
            command(SESSION, SALT, 1, b"\x03"),  # START
            ("data", text),
            command(SESSION, SALT, 2, bytes([0x10, 8])),  # SET_CURRENT: for the GUI
            command(SESSION, SALT, 3, b"\x05"),  # READY
            command(SESSION, SALT, 4, b"\x14\x06\x00\x00\x00"),  # SET_BLE: not possible
            command(SESSION, SALT, 5, b"\x02"),  # SESSION_STOP
        ])
        self.assertTrue(all(status == "ok" for status, _ in answers))
        book = SessionBook(KEYS)
        book.starting(SESSION, local=False)
        opened = [book.open(frame) for _, frames in answers for frame in frames]
        types = [parsed.type for _, parsed, _ in opened]
        self.assertEqual(types, [OPEN, REPLY, DATA, REPLY, REPLY, REPLY, CLOSE])
        self.assertEqual([parsed.seq for _, parsed, _ in opened], list(range(7)))
        self.assertEqual(opened[0][0].salt, SALT)
        self.assertEqual(protocol.device_text(opened[2][2].payload), (0, text[6:]))
        replies = [content for _, _, content in opened if content.type == REPLY]
        self.assertEqual([(r.counter, r.status, r.result) for r in replies],
                         [(1, 0, b""), (2, 0, b""), (3, 0, b"\x00\x64"), (4, 3, b"")])
        self.assertEqual(opened[-1][2].reason, 0)  # STOPPED

    def test_the_checks_of_the_node(self):
        answers = run([
            command(SESSION, SALT, 1, b"\x03"),  # no session yet: needs the zero salt
            command(SESSION, ZERO_SALT, 0, b"\x03"),  # zero salt but not SESSION_START
            command(SESSION, ZERO_SALT, 0, b"\x01"),
            command(SESSION, ZERO_SALT, 1, b"\x01"),  # a repeated start of the open session
            command(SESSION, SALT, 0, b"\x03"),  # counter not above SESSION_START's
            command(SESSION, SALT, 1, b"\x03"),
            command(SESSION, SALT, 1, b"\x04"),  # replayed counter
            ("cmd", b"\x01\x10" + bytes(10)),  # malformed
            command(OTHER, ZERO_SALT, 7, b"\x01"),  # another session replaces this one
        ])
        self.assertEqual([status for status, _ in answers], [
            "ignored bad_tag", "ignored wrong_salt", "ok", "ignored bad_tag", "ignored old_counter",
            "ok", "ignored old_counter", "ignored malformed", "ok"])
        book = SessionBook(KEYS)
        book.starting(SESSION, local=False)
        book.starting(OTHER, local=False)
        for _, frames in answers[:-1]:
            for frame in frames:
                book.open(frame)  # the first session's OPEN and REPLY: its salt
        close, opened = (book.open(frame) for frame in answers[-1][1])
        self.assertEqual((close[0].session_id, close[2].reason), (SESSION, 1))  # REPLACED
        self.assertEqual((opened[0].session_id, opened[1].seq, opened[2].counter), (OTHER, 0, 7))

    def test_no_data_without_a_session(self):
        (answer,) = run([("data", protocol.device_text_payload(0, b"x\n"))])
        self.assertEqual(answer, ("ignored no_session", []))


if __name__ == "__main__":
    unittest.main()
