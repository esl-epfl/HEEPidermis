#!/usr/bin/env python3
"""Tests for the Arduino BLE panel's decrypted packet handling.

Run: python3 -m unittest discover -s sw -p 'test_*.py'
"""

import threading
import unittest


class ArduinoPacketTests(unittest.TestCase):
    def panel(self):
        from gui.sdk.arduino.panel import ArduinoGUI

        panel = ArduinoGUI.__new__(ArduinoGUI)
        panel.recording_state = "running"
        panel.first_sample_clock = None
        panel.times, panel.conductance, panel.batch_markers = [], [], []
        panel.fs_hz = 0.0
        panel.lock = threading.Lock()
        logs = []
        panel._log = logs.append
        return panel, logs

    def test_metadata_packet_sets_rate_and_marks_the_batch_with_data(self):
        panel, logs = self.panel()
        panel._handle_line("C,0,4,10,16")
        self.assertEqual(panel.fs_hz, 10.0)
        self.assertEqual(panel.batch_markers, [])  # marker comes with the batch
        self.assertTrue(any("code 4" in message for message in logs))

    def test_conductance_batch_is_converted_to_microsiemens(self):
        panel, _logs = self.panel()
        panel._handle_line("C,0,4,10,16")
        panel._handle_line("S,1000,500")
        self.assertEqual(panel.conductance, [1.0, 0.5])  # nS → µS
        self.assertAlmostEqual(panel.batch_markers[0], 0.2)  # batch end, 2 / 10 Hz
        self.assertEqual(len(panel.times), 2)
        self.assertAlmostEqual(panel.times[1] - panel.times[0], 0.1)  # 1 / 10 Hz

    def test_packets_are_ignored_while_not_recording(self):
        panel, _logs = self.panel()
        panel.recording_state = "stopped"
        panel._handle_line("C,0,4,10,16")
        panel._handle_line("S,1000")
        self.assertEqual(panel.batch_markers, [])
        self.assertEqual(panel.conductance, [])

    def test_invalid_packets_are_logged_without_raising(self):
        panel, logs = self.panel()
        panel._handle_line("S,-5")
        panel._handle_line("garbage")
        self.assertEqual(panel.conductance, [])
        self.assertTrue(len(logs) >= 1)


if __name__ == "__main__":
    unittest.main()
