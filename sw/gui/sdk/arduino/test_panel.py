#!/usr/bin/env python3
"""Tests for the Arduino BLE panel's decrypted packet handling.

Run: python3 -m unittest discover -s sw -p 'test_*.py'
"""

import threading
import tkinter as tk
import unittest
from unittest.mock import patch


class ArduinoPacketTests(unittest.TestCase):
    def panel(self):
        from gui.sdk.arduino.panel import ArduinoGUI

        panel = ArduinoGUI.__new__(ArduinoGUI)
        panel.recording_state = "running"
        panel.first_sample_clock = None
        panel.times, panel.conductance, panel.batch_markers = [], [], []
        panel.segments = []
        panel.fs_hz = 0.0
        panel.lock = threading.Lock()
        logs = []
        panel._log = lambda message, stream="enc": logs.append(message)
        return panel, logs

    def test_metadata_packet_sets_rate_and_marks_the_batch_with_data(self):
        panel, logs = self.panel()
        panel._handle_line("C,0,4,10,16")
        self.assertEqual(panel.fs_hz, 10.0)
        self.assertEqual(panel.batch_markers, [])  # marker comes with the batch
        self.assertTrue(any("code 4" in message for message in logs))

    def test_metadata_packet_with_diagnostics_fields_is_accepted(self):
        # gui/iot with IOT_DIAG_FIELDS=1 appends four diagnostic fields; the
        # batch settings still come from the first four.
        panel, logs = self.panel()
        panel._handle_line("C,0,8,10,10,756925,0,756925,0")
        self.assertEqual(panel.fs_hz, 10.0)
        self.assertTrue(any("code 8" in message for message in logs))
        self.assertTrue(any("diagnostics" in message for message in logs))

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

    def test_lost_batch_and_size_change_keep_capture_timing_without_other_sources(self):
        panel, _ = self.panel()
        # No C metadata or HEEPidermis panel exists. Arrival times are deliberately
        # unrelated to capture spacing: BLE can deliver queued batches together.
        with patch("gui.sdk.arduino.panel.time.monotonic", return_value=100.0):
            panel._handle_line("S,@1,10,10000,10,8,2,1000,2000")
        with patch("gui.sdk.arduino.panel.time.monotonic", return_value=100.01):
            # Batch 11 lost; batch 12 also changed size from two to three.
            panel._handle_line("S,@1,12,10500,10,8,3,3000,4000,5000")
        self.assertEqual(panel.conductance, [1, 2, 3, 4, 5])
        for actual, expected in zip(panel.times, [0.1, 0.2, 0.5, 0.6, 0.7]):
            self.assertAlmostEqual(actual, expected)
        self.assertEqual(panel.segments, [0, 0, 1, 1, 1])
        self.assertEqual(panel.get_series()["conductance_uS"]["segments"], panel.segments)
        panel._handle_line("S,@1,12,10500,10,8,3,3000,4000,5000")
        self.assertEqual(len(panel.times), 5)  # Duplicate ignored.

    def test_truncated_timed_batch_does_not_plot(self):
        panel, logs = self.panel()
        panel._handle_line("S,@1,1,1000,10,8,3,1000,2000")
        self.assertEqual(panel.conductance, [])
        self.assertTrue(any("sample count" in message for message in logs))

    def test_legacy_batch_loss_uses_arrival_time_instead_of_concatenating(self):
        panel, _ = self.panel()
        with patch("gui.sdk.arduino.panel.time.monotonic", return_value=100.0):
            panel._handle_line("S,1000,2000")
        with patch("gui.sdk.arduino.panel.time.monotonic", return_value=103.0):
            panel._handle_line("S,3000,4000")
        self.assertAlmostEqual(panel.times[-1] - panel.times[1], 3.0)
        self.assertEqual(panel.segments, [0, 0, 1, 1])

    def test_invalid_packets_are_logged_without_raising(self):
        panel, logs = self.panel()
        panel._handle_line("S,-5")
        panel._handle_line("garbage")
        self.assertEqual(panel.conductance, [])
        self.assertTrue(len(logs) >= 1)


class ArduinoMonitorTests(unittest.TestCase):
    def test_queued_messages_reach_both_terminals_and_polling_continues(self):
        from gui.sdk.arduino.panel import ArduinoGUI

        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(str(error))
        root.withdraw()
        panel = ArduinoGUI(root)
        errors = []
        root.report_callback_exception = lambda *args: errors.append(args)
        try:
            panel._set_state("connected")
            panel._log("ENC 58 B  01abcdef")
            panel._log("DEC C,0,8,10,10", "dec")
            # Exercise the scheduled Tk callback, not just the packet parser.
            root.after(150, root.quit)
            root.mainloop()
            self.assertEqual(errors, [])
            self.assertIn("ENC 58 B  01abcdef", panel.log.get("1.0", "end"))
            self.assertIn("DEC C,0,8,10,10", panel.dec_log.get("1.0", "end"))
            self.assertNotIn("DEC C,", panel.log.get("1.0", "end"))
            self.assertEqual(panel.notice.get(), "Connected · ready")

            panel._log("DEC S,1000,500", "dec")
            root.after(150, root.quit)
            root.mainloop()
            self.assertEqual(errors, [])
            self.assertIn("DEC S,1000,500", panel.dec_log.get("1.0", "end"))
        finally:
            panel.close()
            root.destroy()


if __name__ == "__main__":
    unittest.main()
