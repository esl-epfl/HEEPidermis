#!/usr/bin/env python3
"""Tests for the gui/iot batch packets (C metadata + S conductance lines).

Run: python3 -m unittest discover -s sw -p 'test_*.py'
"""

import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from gui.common.timing import AlignedSnapshot
from gui.sdk.heepidermis import panel
from gui.sdk.heepidermis.panel import VCOGui


def make_gui(**extra):
    """A minimal recording stub: only the attributes the batch handlers touch."""
    gui = SimpleNamespace(
        recording_state="running", first_sample_clock=None, segment_id=5,
        applied_mode=0, applied_dlc=False, applied_sampling_hz=0.0,
        applied_supply_hz=0.0, applied_current_ua=0.0,
        batch_markers=[], recorded=[], samples=[],
        _stream_current_status=lambda current, code: None,
        _log=lambda *_: None,
    )

    def _record_sample(*args, **kwargs):
        gui.recorded.append((args, kwargs))
        # Mirrors the real GUI: recorded samples land in self.samples, where
        # the operating-point update reads the batch's latest voltage drop.
        gui.samples.append(SimpleNamespace(delta_uv=kwargs.get("measured_delta_uv", 0.0)))

    gui._record_sample = _record_sample
    # Matches the real clock origin: elapsed is measured from first_sample_clock.
    gui._elapsed = lambda clock: max(0.0, clock - gui.first_sample_clock)
    for name, value in extra.items():
        setattr(gui, name, value)
    return gui


class BatchMetadataTests(unittest.TestCase):
    def test_metadata_packet_configures_the_stream(self):
        gui = make_gui()
        self.assertTrue(VCOGui._handle_acquisition_line(gui, "C,0,4,10,16", 100.5))
        self.assertEqual(gui.applied_mode, 0)
        self.assertFalse(gui.applied_dlc)
        self.assertEqual(gui.applied_sampling_hz, 10.0)
        self.assertEqual(gui.applied_current_ua, 0.16)  # code 4 · 40 nA
        # The marker is recorded with the data batch, not the metadata packet.
        self.assertEqual(gui.batch_markers, [])

    def test_short_metadata_packet_is_rejected(self):
        gui = make_gui()
        self.assertTrue(VCOGui._handle_acquisition_line(gui, "C,0,4,10", 100.5))
        self.assertEqual(gui.batch_markers, [])

    def test_diagnostic_fields_are_accepted_and_stored(self):
        gui = make_gui()
        line = "C,0,7,10,10,500480,30240,500480,30240"
        self.assertTrue(VCOGui._handle_acquisition_line(gui, line, 100.5))
        self.assertEqual(gui.applied_report_samples, 10)
        self.assertEqual(gui.iot_diag, (500480, 30240, 500480, 30240))
        self.assertEqual(gui.batch_markers, [])


class PlotStub:
    def __init__(self):
        self.device_points = []
        self.targets = []
        self.band = None

    def set_device_point(self, p_mv, n_mv, current_na):
        self.device_points.append((p_mv, n_mv, current_na))

    def set_target(self, target_mv, margin):
        self.targets.append((target_mv, margin))


class TextStub:
    def __init__(self):
        self.values = []

    def set(self, value):
        self.values.append(value)


# Synthetic transfer curve (input mV, frequency kHz) for inversion checks.
CURVE = [(300.0, 30.0), (400.0, 100.0), (500.0, 200.0),
         (600.0, 400.0), (700.0, 700.0), (800.0, 1050.0)]


class DeviceOperatingPointTests(unittest.TestCase):
    def test_c_and_s_packets_drive_operating_point_status_and_plot(self):
        gui = make_gui(transfer_curve=CURVE, transfer_plot=PlotStub(),
                       iot_operating_text=TextStub())
        # The C packet only sets the P reference (700 kHz -> 700 mV); the
        # operating point appears with the batch's conductance.
        self.assertTrue(VCOGui._handle_acquisition_line(gui, "C,0,7,10,10,1,1,700000,30000", 100.0))
        self.assertEqual(gui.iot_p_uv, 700000)
        self.assertEqual(gui.transfer_plot.device_points, [])
        # 280 nA through 1639 nS -> drop 170.8 mV; N = V_p - I/g = 529.2 mV.
        self.assertTrue(VCOGui._handle_acquisition_line(gui, "S,1639,1639", 101.0))
        p_mv, n_mv = gui.iot_operating_point
        self.assertEqual(p_mv, 700.0)
        self.assertAlmostEqual(n_mv, 700.0 - 0.28e9 / 1639 / 1000.0, delta=0.1)
        # The colorbar band is driven by the same ohm's-law N, not by the
        # C packet's chained n_hz.
        self.assertEqual(gui.transfer_plot.device_points[-1], (p_mv, n_mv, 280.0))
        self.assertIn("P 700 mV", gui.iot_operating_text.values[-1])
        self.assertIn("N 529 mV", gui.iot_operating_text.values[-1])

    def test_operating_current_band_maths(self):
        # R = delta/I = 400/280 mV/nA; V_n must reach 600 mV (±10%).
        band = panel.operating_current_band(280.0, 300.0, 400.0, 600.0, 0.10)
        self.assertEqual(band, (70.0, 28.0, 112.0))
        # Degenerate inputs yield no band.
        self.assertIsNone(panel.operating_current_band(0.0, 300.0, 400.0, 600.0, 0.10))
        self.assertIsNone(panel.operating_current_band(280.0, 300.0, 0.0, 600.0, 0.10))

    def test_marker_shape_reflects_band_position(self):
        self.assertEqual(panel.band_marker_shape(20.0, 28.0, 112.0), "up")
        self.assertEqual(panel.band_marker_shape(40.0, 28.0, 112.0), "circle")
        self.assertEqual(panel.band_marker_shape(200.0, 28.0, 112.0), "down")

    def test_bar_colors_center_on_the_target_current(self):
        low, high = 40.0, 10200.0
        self.assertEqual(panel.bar_color_fraction(low, low, high, 70.0), 0.0)
        self.assertEqual(panel.bar_color_fraction(70.0, low, high, 70.0), 0.5)
        self.assertEqual(panel.bar_color_fraction(high, low, high, 70.0), 1.0)
        # Linear axis: the midpoint of 40..70 maps to 0.25.
        self.assertAlmostEqual(panel.bar_color_fraction(55.0, low, high, 70.0), 0.25)
        # Currents beyond the range clamp to the scale ends.
        self.assertEqual(panel.bar_color_fraction(20000.0, low, high, 70.0), 1.0)
        self.assertEqual(panel.bar_color_fraction(1.0, low, high, 70.0), 0.0)
        # The shared scale keeps its end colors.
        self.assertEqual(panel.scale_color(0.0), "#1c4366")
        self.assertEqual(panel.scale_color(1.0), "#e4644d")

    def test_ideal_current_readout_shows_idac_code(self):
        gui = make_gui(transfer_plot=PlotStub(), ideal_current_text=TextStub())
        VCOGui._update_ideal_current_text(gui)
        self.assertIn("waiting", gui.ideal_current_text.values[-1])
        # 204 nA / 40 nA per code -> code 5.
        gui.transfer_plot.band = (204.0, 194.0, 215.0)
        VCOGui._update_ideal_current_text(gui)
        self.assertIn("code 5", gui.ideal_current_text.values[-1])
        self.assertIn("204 nA", gui.ideal_current_text.values[-1])

    def test_batch_samples_get_operating_points_from_the_c_packet(self):
        gui = make_gui(transfer_curve=CURVE)
        # P reference: 700 kHz double-tap -> 700 mV = 700000 uV.
        self.assertTrue(VCOGui._handle_acquisition_line(gui, "C,0,7,10,10,1,1,700000,30000", 100.0))
        # 280 nA through 1639 nS -> drop 170.8 mV; N sits at V_p - I/g.
        drop_uv = 0.28 * 1e9 / 1639
        self.assertTrue(VCOGui._handle_acquisition_line(gui, "S,1639,1639", 101.0))
        self.assertEqual(len(gui.recorded), 2)
        for args, kwargs in gui.recorded:
            self.assertEqual(args[0], 700000)
            self.assertAlmostEqual(args[1], 700000 - drop_uv, delta=1)
            self.assertAlmostEqual(kwargs["measured_delta_uv"], drop_uv, places=3)

    def test_batch_without_c_packet_keeps_markers_at_origin(self):
        gui = make_gui()
        self.assertTrue(VCOGui._handle_acquisition_line(gui, "S,1639", 100.0))
        self.assertEqual(gui.recorded[0][0][:2], (0, 0))


class ConductanceBatchTests(unittest.TestCase):
    def test_delayed_arrivals_and_resized_batches_keep_sample_spacing(self):
        gui = make_gui(applied_sampling_hz=10.0, applied_current_ua=0.16, samples=[])
        gui._record_sample = lambda *args, **kw: gui.samples.append(SimpleNamespace(time_s=kw["elapsed_s"]))
        VCOGui._handle_acquisition_line(gui, "C,0,4,10,2", 100.0)
        VCOGui._handle_acquisition_line(gui, "S,1000,500", 100.2)
        VCOGui._handle_acquisition_line(gui, "C,0,4,10,3", 102.0)
        VCOGui._handle_acquisition_line(gui, "S,500,600,700", 102.3)
        for index, sample in enumerate(gui.samples):
            self.assertAlmostEqual(sample.time_s, (index + 1) / 10)
        self.assertEqual(gui.applied_report_samples, 3)
        self.assertAlmostEqual(gui.batch_markers[-1], 0.5)

    def test_batch_values_become_evenly_spaced_batch_samples(self):
        gui = make_gui(applied_sampling_hz=10.0, applied_current_ua=0.16)
        self.assertTrue(VCOGui._handle_acquisition_line(gui, "S,1000,500", 103.0))
        self.assertEqual(len(gui.recorded), 2)
        self.assertAlmostEqual(gui.batch_markers[0], 0.2)  # batch end, 2 samples / 10 Hz
        (args, kwargs) = gui.recorded[0]
        # p_uv/n_uv are placeholders; the device-reported conductance is kept
        # as the measured voltage drop for the shared plotting maths.
        self.assertEqual(args[:4], (0, 0, None, None))
        self.assertEqual(kwargs["source"], "batch")
        self.assertEqual(kwargs["measured_delta_uv"], 160000.0)  # 0.16 µA / 1 µS
        first_elapsed = kwargs["elapsed_s"]
        second_elapsed = gui.recorded[1][1]["elapsed_s"]
        self.assertAlmostEqual(second_elapsed - first_elapsed, 0.1)  # 1 / 10 Hz
        # The implied delta reproduces the transmitted conductance exactly.
        current_ua, delta = 0.16, kwargs["measured_delta_uv"]
        self.assertAlmostEqual(current_ua * 1e6 / delta, 1.0)  # 1000 nS in µS

    def test_zero_conductance_is_kept_but_plots_invalid(self):
        gui = make_gui(applied_sampling_hz=10.0, applied_current_ua=0.16)
        self.assertTrue(VCOGui._handle_acquisition_line(gui, "S,0", 103.0))
        self.assertEqual(gui.recorded[0][1]["measured_delta_uv"], 0.0)

    def test_negative_value_is_rejected(self):
        gui = make_gui(applied_sampling_hz=10.0, applied_current_ua=0.16)
        self.assertTrue(VCOGui._handle_acquisition_line(gui, "S,1000,-5", 103.0))
        self.assertEqual(gui.recorded, [])

    def test_lines_are_ignored_while_not_recording(self):
        gui = make_gui(recording_state="stopped")
        # Acquisition lines are consumed (True) but not processed when stopped.
        self.assertTrue(VCOGui._handle_acquisition_line(gui, "C,0,4,10,16", 100.5))
        self.assertEqual(gui.batch_markers, [])
        self.assertTrue(VCOGui._handle_acquisition_line(gui, "S,1000", 100.5))
        self.assertEqual(gui.recorded, [])


class BatchMarkerSnapshotTests(unittest.TestCase):
    def panel(self):
        panel = VCOGui.__new__(VCOGui)
        panel.preview = False
        panel.samples, panel.times = [], []
        for name in ("prefix_p", "prefix_n", "prefix_delta", "prefix_current"):
            setattr(panel, name, [0])
        panel.offset_uv, panel.filter_size, panel.analysis_generation = 0, 10, 0
        panel.dlc_interpolation = SimpleNamespace(get=lambda: "ZOH")
        panel.compare_dlc = SimpleNamespace(get=lambda: False)
        panel.batch_markers = [1.0, 2.0]
        panel.loaded_recording = None
        return panel

    def test_markers_only_when_the_batch_marker_row_is_requested(self):
        panel = self.panel()
        # The workspace passes the split signal names of the requested rows.
        shown = panel.plot_snapshot(("batch_marker",))
        self.assertEqual([(t, label) for t, label, _color in shown.get_markers(0.5, 1.5)], [(1.0, "batch")])
        hidden = panel.plot_snapshot(())
        self.assertEqual(hidden.get_markers(0.0, 10.0), [])

    def test_snapshot_markers_are_frozen_against_late_packets(self):
        panel = self.panel()
        shown = panel.plot_snapshot(("batch_marker",))
        panel.batch_markers.append(3.0)
        self.assertEqual([t for t, _label, _color in shown.get_markers(0.0, 10.0)], [1.0, 2.0])


class AlignedSnapshotTests(unittest.TestCase):
    """The workspace consumes markers through AlignedSnapshot (app._refresh):
    series and markers must shift by the same clock-origin offset."""

    def test_aligned_markers_shift_with_the_series(self):
        from gui.sdk.heepidermis.recording import Sample

        panel = VCOGui.__new__(VCOGui)
        panel.preview = False
        panel.samples = [Sample(0.1, 700000, 600000, current_ua=1)]
        panel.times = [0.1]
        for name in ("prefix_p", "prefix_n", "prefix_delta", "prefix_current"):
            setattr(panel, name, [0, 1])
        panel.offset_uv, panel.filter_size, panel.analysis_generation = 0, 10, 0
        panel.dlc_interpolation = SimpleNamespace(get=lambda: "ZOH")
        panel.compare_dlc = SimpleNamespace(get=lambda: False)
        panel.batch_markers = [0.2]
        panel.loaded_recording = None
        panel.first_sample_clock = 1000.0  # device clock origin vs. workspace's
        snapshot = panel.plot_snapshot(("batch_marker",))
        aligned = AlignedSnapshot(snapshot, 500.0)  # origin offset: 1000 − 500
        self.assertEqual([t for t, _label, _color in aligned.get_markers(0.0, 1000.0)],
                         [500.2])
        series = aligned.get_series(0.0, 1000.0)
        self.assertEqual(series["conductance_uS"]["times"], [500.1])


class ControlGroupTests(unittest.TestCase):
    """Applications declare their GUI controls in an optional gui.json."""

    def test_batch_buffer_configuration_limits(self):
        from gui.sdk.heepidermis.configuration import validate_configuration

        for samples in (1, 10, 2048):
            self.assertEqual(validate_configuration({"iot_report_samples": samples}, {}, 10)
                             ["iot_report_samples"], samples)
        for samples in (0, 2049, 1.5):
            with self.assertRaises(ValueError):
                validate_configuration({"iot_report_samples": samples}, {}, 10)

    def test_runtime_symbol_map_layouts(self):
        """JTAG writes resolve symbols in both linker-map layouts."""
        from gui.sdk.heepidermis.panel import RUNTIME_SYMBOL

        # Classic layout: "0x<address> <name>" on one line.
        # LTO layout: ".sdata.<name>" section line, address on the next line.
        text = (" .sdata.iot_requested_samples\n"
                "                0x0000000000002fd0        0x4 /tmp/cc.ltrans.o\n"
                "                0x0000000000001234                gsr_supply_rate_millihz\n")
        matches = {}
        for address, name, alt_name, alt_address in RUNTIME_SYMBOL.findall(text):
            matches[name or alt_name] = int(address or alt_address, 16)
        self.assertEqual(matches, {"iot_requested_samples": 0x2fd0,
                                   "gsr_supply_rate_millihz": 0x1234})

    def widget(self):
        calls = []

        class Widget:
            grid = lambda _self: calls.append("show")
            grid_remove = lambda _self: calls.append("hide")
        return Widget(), calls

    def panel(self, project):
        panel = VCOGui.__new__(VCOGui)
        panel.project = SimpleNamespace(get=lambda: project)
        sampling, sampling_calls = self.widget()
        dlc, dlc_calls = self.widget()
        panel.control_groups = {"sampling": (sampling,), "dlc": (dlc,)}
        panel.calls = {"sampling": sampling_calls, "dlc": dlc_calls}
        return panel

    def test_iot_hides_groups_it_does_not_declare(self):
        from gui.sdk.heepidermis.panel import APPLICATIONS

        panel = self.panel("gui/iot")
        declaration = (APPLICATIONS / "gui" / "iot" / "gui.json").read_text()
        self.assertNotIn("dlc", declaration)
        VCOGui._apply_control_groups(panel)
        self.assertEqual(panel.calls["sampling"], ["show"])
        self.assertEqual(panel.calls["dlc"], ["hide"])

    def test_demo_declares_every_group(self):
        from gui.sdk.heepidermis.panel import APPLICATIONS

        panel = self.panel("gui/demo")
        declaration = (APPLICATIONS / "gui" / "demo" / "gui.json").read_text()
        self.assertIn("dlc", declaration)
        self.assertIn("supply", declaration)
        VCOGui._apply_control_groups(panel)
        self.assertEqual(panel.calls["sampling"], ["show"])
        self.assertEqual(panel.calls["dlc"], ["show"])

    def test_missing_declaration_shows_everything(self):
        panel = self.panel("gui/does_not_exist")
        VCOGui._apply_control_groups(panel)
        self.assertEqual(panel.calls["sampling"], ["show"])
        self.assertEqual(panel.calls["dlc"], ["show"])


class SectionStateTests(unittest.TestCase):
    def test_section_state_round_trip(self):
        import tempfile
        from gui.sdk.heepidermis.panel import load_section_state, save_section_state

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sections.json"
            self.assertEqual(load_section_state(path), {})  # missing file -> defaults
            save_section_state({"HEEPidermis STATUS": True, "FILES": False}, path)
            self.assertEqual(load_section_state(path), {"HEEPidermis STATUS": True, "FILES": False})
            # A corrupted file also falls back to defaults instead of crashing.
            path.write_text("{not json")
            self.assertEqual(load_section_state(path), {})


if __name__ == "__main__":
    unittest.main()
