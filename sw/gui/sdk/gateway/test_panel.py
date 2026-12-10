#!/usr/bin/env python3
"""Tests for the Arduino BLE panel's decrypted packet handling.

The packet formats themselves are covered by the heepidermis tests, since both
sources share one decoder.

Run: python3 -m unittest discover -s sw -p 'test_*.py'
"""

import math
from pathlib import Path
import tempfile
import threading
import tkinter as tk
import unittest
from unittest.mock import patch


class ArduinoPacketTests(unittest.TestCase):
    def panel(self):
        from gui.sdk.gateway.panel import GatewayGUI
        from gui.sdk.heepidermis.panel import PacketHistory

        panel = GatewayGUI.__new__(GatewayGUI)
        panel.recording_state = "running"
        panel.new_recording = False
        panel.lock = threading.Lock()
        panel.preview = True  # tests write no autosave files
        panel.debug = True  # debug mode: the lines become its signals
        logs = []
        panel._log = lambda message, stream="info": logs.append(message)
        panel.decoder = PacketHistory(panel._log)
        return panel, logs

    def feed(self, panel, received_at, line):
        with patch("gui.sdk.gateway.panel.time.monotonic", return_value=received_at):
            panel._handle_line(line)

    def assert_values(self, actual, expected):
        self.assertEqual(len(actual), len(expected), actual)
        for value, wanted in zip(actual, expected):
            self.assertAlmostEqual(value, wanted)

    def test_offers_the_same_signals_as_the_heepidermis_source(self):
        from gui.sdk.heepidermis.panel import VCOGui

        panel, _ = self.panel()
        self.assertEqual(panel.signals(), VCOGui.signals(None))

    def test_every_packet_type_reaches_its_signal(self):
        panel, logs = self.panel()
        self.feed(panel, 100.0, "C,2,8,10,2,756925,30000,756925,30000")
        self.feed(panel, 100.0, "S,@1,1,1000,10,8,2,1000,500")
        self.feed(panel, 100.0, "D,@2,1,1000,10,8,4,900,100,600,-100,0")
        self.feed(panel, 100.0, "F,@4,1,1000,10,8,2,0,4,1250,830,9000,450")
        series = panel.get_series()
        self.assertEqual(set(series), set(panel.signals()) - {"batch_marker", "device_peak_marker"})
        self.assert_values(series["conductance_uS"]["values"], [1.0, 0.5])
        self.assertEqual(series["device_phasic_ns"]["values"], [100.0, -100.0])
        self.assert_values(series["tonic_ratio"]["values"], [1.25])
        self.assert_values(series["window_coastline_ns"]["values"], [450.0])
        self.assertFalse(any("Ignored" in m or "Invalid" in m for m in logs), logs)
        self.assertEqual(len(panel.plot_snapshot({"batch_marker"}).get_markers(0, 10)), 1)
        self.assertEqual(panel.recording_snapshot()["count"], 2)

    def test_lost_and_empty_batches_break_every_trace(self):
        # Batch 2 is lost; batch 4 arrives but is invalid (no values).
        panel, _ = self.panel()
        for batch_id in (1, 3, 4, 5):
            header = f"{batch_id},{batch_id * 1000},1,8"
            empty = batch_id == 4
            self.feed(panel, 100.0, f"S,@1,{header},0" if empty else f"S,@1,{header},1,1000")
            self.feed(panel, 100.0, f"D,@2,{header},0,0" if empty else f"D,@2,{header},2,900,100,0")
            self.feed(panel, 100.0, f"F,@4,{header},1,3,0" if empty
                      else f"F,@4,{header},1,0,4,1000,1000,500,50")
        series = panel.get_series()
        for name in ("conductance_uS", "device_tonic_ns", "device_phasic_ns", "tonic_ratio"):
            segments = series[name]["segments"]
            self.assertEqual(len(set(segments)), 3, (name, segments))
            self.assertFalse(any(math.isnan(v) for v in series[name]["values"]), name)

    def test_pause_keeps_the_data_and_stop_starts_a_new_recording(self):
        panel, _ = self.panel()
        self.feed(panel, 100.0, "S,@1,1,1000,10,8,1,1000")
        panel.transport("pause")
        self.feed(panel, 101.0, "S,@1,2,2000,10,8,1,2000")  # ignored while paused
        panel.transport("start")
        self.feed(panel, 105.0, "S,@1,6,6000,10,8,1,3000")
        data = panel.get_series()["conductance_uS"]
        self.assert_values(data["values"], [1.0, 3.0])
        self.assertAlmostEqual(data["times"][1] - data["times"][0], 5.0)
        self.assertNotEqual(*data["segments"])
        panel.transport("stop")
        self.assertEqual(len(panel.get_series()["conductance_uS"]["values"]), 2)
        panel.transport("start")
        self.assertEqual(panel.get_series(), {})

    def test_saved_workspace_loads_back(self):
        from gui import app
        from gui.common.session import read_session, write_session
        from gui.sdk.heepidermis.recording import read_recording

        panel, _ = self.panel()
        for batch_id in (1, 3):
            header = f"{batch_id},{batch_id * 1000},1,8"
            self.feed(panel, 100.0, f"S,@1,{header},1,1000")
            self.feed(panel, 100.0, f"D,@2,{header},2,900,100,0")
            self.feed(panel, 100.0, f"F,@4,{header},1,0,4,1000,1000,500,50")
        saved = panel.get_series()
        offset = 2.5  # workspace alignment, included in exported signal times
        exported = [{"device": "gateway", "signal": name,
                     "data": dict(data, times=[t + offset for t in data["times"]])}
                    for name, data in saved.items()]
        with tempfile.TemporaryDirectory() as folder:
            path = write_session(Path(folder) / "session.csv", {"version": 1, "workspace": {}},
                                 {"gateway": panel.recording_snapshot()}, exported)
            directory, _config, files, notes = read_session(
                path, {"gateway": read_recording},
                preparers={"gateway": app.VCOGui.prepare_loaded_recording})
            with directory:
                loaded, _ = self.panel()
                loaded.load_prepared_recording(files["gateway"], notes["prepared"]["gateway"])
                loaded.restore_device_signals(notes["device_signals"]["gateway"], offset)
        restored = loaded.get_series()
        self.assertEqual(set(restored), set(saved))
        for name, data in saved.items():
            self.assert_values(restored[name]["times"], data["times"])
            self.assert_values(restored[name]["values"], data["values"])
            self.assertEqual(len(set(restored[name]["segments"])), 2, name)

    def test_packets_are_ignored_outside_debug_mode(self):
        panel, _ = self.panel()
        panel.debug = False
        panel._handle_line("S,@1,1,1000,10,8,1,2500")
        self.assertEqual(panel.get_series(), {})
        self.assertEqual(panel.signals(), {})

    def test_unknown_and_invalid_packets_are_logged_without_raising(self):
        panel, logs = self.panel()
        panel._handle_line("S,-5")
        panel._handle_line("garbage")
        self.assertEqual(panel.get_series(), {})
        self.assertTrue(any("Invalid" in message for message in logs))
        self.assertTrue(any("Ignored packet" in message for message in logs))

    def test_the_longest_batch_survives_the_ble_line_stream(self):
        from gui.sdk.gateway.panel import load_protocol

        protocol = load_protocol()
        line = ("S,@1,4294967295,99999999999,10,255,2048," + ",".join(["65535"] * 2048)).encode()
        data, stream, lines = line + b"\n", protocol.TextStream(), []
        for start in range(0, len(data), 486):  # the node's largest device_text piece
            lines += stream.feed(start, data[start:start + 486])
        self.assertEqual(lines, [line])

    def test_batches_with_a_moving_p_reference_are_not_rejected(self):
        # The P reference changes between batches; N is derived from it, which
        # must not be read as a movement artifact.
        panel, _ = self.panel()
        for batch_id, p_hz in enumerate((684000, 753000) * 3, 1):
            self.feed(panel, 100.0, f"C,0,22,10,2,1,1,{p_hz},1")
            self.feed(panel, 100.0, f"S,@1,{batch_id},{batch_id * 200},10,22,2,6000,6000")
        self.assert_values(panel.get_series()["conductance_uS"]["values"], [6.0] * 12)
        self.assertEqual(panel.invalid_spans(), [])


class GatewayMonitorTests(unittest.TestCase):
    def test_queued_messages_reach_their_terminals_and_polling_continues(self):
        from gui.sdk.gateway.panel import GatewayGUI

        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(str(error))
        root.withdraw()
        panel = GatewayGUI(root)
        errors = []
        root.report_callback_exception = lambda *args: errors.append(args)
        try:
            panel._set_state("connected")
            panel._log("ENC 58 B  01abcdef", "enc")
            panel._log("Scanning")
            panel._log("DEC C,0,8,10,10", "dec")
            # Exercise the scheduled Tk callback, not just the packet parser.
            root.after(150, root.quit)
            root.mainloop()
            self.assertEqual(errors, [])
            self.assertIn("ENC 58 B  01abcdef", panel.log.get("1.0", "end"))
            self.assertIn("DEC C,0,8,10,10", panel.dec_log.get("1.0", "end"))
            self.assertNotIn("DEC C,", panel.log.get("1.0", "end"))
            self.assertIn("Scanning", panel.info_log.get("1.0", "end"))
            self.assertNotIn("Scanning", panel.log.get("1.0", "end"))
            self.assertEqual(panel.connection(), ("ok", "Connected · ready"))
            self.assertEqual(panel.rows["node"][1].get(), "connected")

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
