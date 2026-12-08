#!/usr/bin/env python3
"""Tests for the gui/iot batch packets (C metadata + S conductance lines).

Run: python3 -m unittest discover -s sw -p 'test_*.py'
"""

import threading
import unittest
from functools import partial
from pathlib import Path
from types import SimpleNamespace

from gui.common.timing import AlignedSnapshot
from gui.sdk.heepidermis import panel
from gui.sdk.heepidermis.panel import SerialCapture, VCOGui


def make_gui(**extra):
    """A minimal recording stub: only the attributes the batch handlers touch."""
    gui = SimpleNamespace(
        recording_state="running", first_sample_clock=None, segment_id=5,
        applied_mode=0, applied_dlc=False, applied_sampling_hz=0.0,
        applied_supply_hz=0.0, applied_current_ua=0.0,
        batch_markers=[], recorded=[], samples=[],
        feature_times=[], feature_rate_hz=[], feature_amplitude_ns=[],
        feature_slope_ns_s=[], applied_feature_config=None,
        decomp_times=[], decomp_tonic_ns=[], decomp_phasic_ns=[],
        feature_ids=[], decomp_ids=[],
        iot_debug_stamps={}, iot_feature_last_id=None,
        _stream_current_status=lambda current, code: None,
        _log=lambda *_: None,
    )
    # The real class method only touches the four feature lists above.
    gui._append_feature_point = partial(VCOGui._append_feature_point, gui)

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
    def test_timed_s_survives_missing_c_and_missing_batch(self):
        gui = make_gui()
        VCOGui._handle_acquisition_line(gui, "S,@1,20,10000,10,4,2,1000,500", 100.0)
        VCOGui._handle_acquisition_line(gui, "S,@1,22,10400,10,4,2,1000,500", 100.01)
        self.assertEqual(gui.applied_sampling_hz, 10)
        self.assertAlmostEqual(gui.applied_current_ua, 0.16)
        times = [sample[1]["elapsed_s"] for sample in gui.recorded]
        for actual, expected in zip(times, [0.1, 0.2, 0.5, 0.6]):
            self.assertAlmostEqual(actual, expected)
        self.assertEqual(gui.segment_id, 6)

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
        panel.feature_times, panel.feature_rate_hz = [], []
        panel.feature_amplitude_ns, panel.feature_slope_ns_s = [], []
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
        panel.feature_times, panel.feature_rate_hz = [], []
        panel.feature_amplitude_ns, panel.feature_slope_ns_s = [], []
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
        artifacts, artifact_calls = self.widget()
        panel.control_groups = {"sampling": (sampling,), "dlc": (dlc,), "artifacts": (artifacts,)}
        panel.calls = {"sampling": sampling_calls, "dlc": dlc_calls, "artifacts": artifact_calls}
        return panel

    def test_iot_hides_groups_it_does_not_declare(self):
        from gui.sdk.heepidermis.panel import APPLICATIONS

        panel = self.panel("gui/iot")
        declaration = (APPLICATIONS / "gui" / "iot" / "gui.json").read_text()
        self.assertNotIn("dlc", declaration)
        VCOGui._apply_control_groups(panel)
        self.assertEqual(panel.calls["sampling"], ["show"])
        self.assertEqual(panel.calls["dlc"], ["hide"])
        self.assertEqual(panel.calls["artifacts"], ["show"])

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

    def test_feature_extraction_group_is_iot_only(self):
        from gui.sdk.heepidermis.panel import APPLICATIONS

        iot = (APPLICATIONS / "gui" / "iot" / "gui.json").read_text()
        demo = (APPLICATIONS / "gui" / "demo" / "gui.json").read_text()
        self.assertIn("feature_extraction", iot)
        self.assertNotIn("feature_extraction", demo)


class FeaturePacketTests(unittest.TestCase):
    """gui/iot F feature packets and X one-shot feature identifiers."""

    def test_feature_sums_are_converted_to_natural_units(self):
        gui = make_gui(first_sample_clock=None)
        # 20 samples at 10 Hz (2 s): 3 peaks with rises summing to 450 nS and
        # a tonic change of -30 nS -> 1.5 peaks/s, 150 nS mean, -15 nS/s.
        self.assertTrue(VCOGui._handle_acquisition_line(
            gui, "F,@3,1,2000,10,8,20,0,6,3,450,-30,2,9,15", 102.0))
        self.assertEqual(gui.feature_rate_hz, [1.5])
        self.assertEqual(gui.feature_amplitude_ns, [150.0])
        self.assertEqual(gui.feature_slope_ns_s, [-15.0])

    def test_device_peaks_become_markers_on_the_batch_samples(self):
        gui = make_gui(first_sample_clock=None)
        # Batch 7 (10 samples at 10 Hz) is placed by its S packet; its F
        # reports peaks at sample 3 and at the last sample of batch 6.
        values = ",".join("500" for _ in range(10))
        self.assertTrue(VCOGui._handle_acquisition_line(gui, f"S,@1,7,1000,10,4,10,{values}", 101.0))
        self.assertTrue(VCOGui._handle_acquisition_line(
            gui, "F,@3,7,1000,10,4,10,0,5,2,300,0,3,-1", 101.1))
        sample_times = [kwargs["elapsed_s"] for _args, kwargs in gui.recorded]
        self.assertAlmostEqual(gui.device_peak_times[1], sample_times[3])
        self.assertAlmostEqual(gui.device_peak_times[0], sample_times[0] - (sample_times[1] - sample_times[0]))
        # A batch without peaks adds no markers.
        self.assertTrue(VCOGui._handle_acquisition_line(
            gui, f"F,@3,8,2000,10,4,10,0,3,0,0,0", 102.0))
        self.assertEqual(len(gui.device_peak_times), 2)

    def test_device_peak_markers_only_when_requested(self):
        panel = VCOGui.__new__(VCOGui)
        for name, value in dict(preview=False, samples=[], times=[], prefix_p=[0], prefix_n=[0],
                                prefix_delta=[0], prefix_current=[0], offset_uv=0, filter_size=1,
                                analysis_generation=0, loaded_recording=None,
                                batch_markers=[1.0], device_peak_times=[0.5, 1.5]).items():
            setattr(panel, name, value)
        shown = panel.plot_snapshot(("device_peak_marker",)).get_markers(0.0, 10.0)
        self.assertEqual([(t, label) for t, label, _color in shown], [(0.5, "peak"), (1.5, "peak")])
        both = panel.plot_snapshot(("device_peak_marker", "batch_marker")).get_markers(1.0, 2.0)
        self.assertEqual(sorted(label for _t, label, _c in both), ["batch", "peak"])
        self.assertEqual(panel.plot_snapshot(()).get_markers(0.0, 10.0), [])

    def test_batch_without_peaks_has_zero_amplitude(self):
        gui = make_gui(first_sample_clock=None)
        self.assertTrue(VCOGui._handle_acquisition_line(
            gui, "F,@3,1,1000,10,8,10,0,3,0,0,4", 101.0))
        self.assertEqual(gui.feature_rate_hz, [0.0])
        self.assertEqual(gui.feature_amplitude_ns, [0.0])
        self.assertEqual(gui.feature_slope_ns_s, [4.0])

    def test_feature_identifier_packet_is_one_shot_metadata(self):
        gui = make_gui(first_sample_clock=100.0)
        self.assertTrue(VCOGui._handle_acquisition_line(gui, "X,@2,2,9,6,10", 100.1))
        self.assertEqual(gui.applied_feature_config, (9, 6, 10))
        self.assertEqual(gui.feature_times, [])  # no feature values from X

    def test_malformed_feature_packets_are_consumed_and_dropped(self):
        # Like the other packet handlers: bad lines are logged and swallowed,
        # they never reach the CSV or the plots.
        gui = make_gui(first_sample_clock=100.0)
        for bad in ("F,625,405,7200",                       # legacy, unversioned
                    "F,@2,1,1000,10,8,10,0,3,625,405,7200",  # previous format
                    "F,@3,1,1000,10,8,10,0,3,11,405,0"):     # more peaks than samples
            self.assertTrue(VCOGui._handle_acquisition_line(gui, bad, 101.0))
        # A three-field X is the demo dLC buffer-loss packet: the gui/iot
        # handler declines it so the dLC handler still sees it.
        self.assertFalse(VCOGui._handle_acquisition_line(gui, "X,200,200", 101.0))
        self.assertEqual(gui.feature_times, [])


class DecompositionPacketTests(unittest.TestCase):
    """gui/iot D decomposition packets (processing level 1) and X variants."""

    def test_decomposition_packet_stores_interleaved_components(self):
        gui = make_gui(first_sample_clock=None)
        # 3 samples at 10 Hz arriving at elapsed 0.6 s: two component values
        # represent one sample, so the batch covers 0.3 s and the per-sample
        # stamps walk backwards from the batch end in 0.1 s steps.
        self.assertTrue(VCOGui._handle_acquisition_line(
            gui, "D,@1,7,1000,10,8,6,1000,-50,1001,30,1000,0", 100.6))
        # First batch anchors device time to the arrival clock: end = 0.3 s
        # elapsed (arrival minus the 0.3 s batch), stamps walk back in 0.1 s
        # steps.
        for stamp, expected in zip(gui.decomp_times, (0.1, 0.2, 0.3)):
            self.assertAlmostEqual(stamp, expected)
        self.assertEqual(gui.decomp_tonic_ns, [1000.0, 1001.0, 1000.0])
        self.assertEqual(gui.decomp_phasic_ns, [-50.0, 30.0, 0.0])
        self.assertEqual(gui.first_sample_clock, gui.iot_decomp_clock.origin)
        self.assertEqual(gui.segment_id, 5)  # first batch: no gap

    def test_decomposition_after_level_switch_shares_the_s_timeline(self):
        # Level-0 run, then the device restarts at level 1 (debug: S then D).
        # D must land on the S timeline, not on its own clock's origin.
        gui = make_gui()
        for index in range(30):
            VCOGui._handle_acquisition_line(
                gui, f"S,@1,{index},{(index + 1) * 1000},10,8,1,1000", 100.0 + index)
        VCOGui._handle_acquisition_line(gui, "S,@1,0,1000,10,8,2,1000,1000", 140.0)
        VCOGui._handle_acquisition_line(gui, "D,@1,0,1000,10,8,4,990,10,991,9", 140.01)
        s_times = [kwargs["elapsed_s"] for _args, kwargs in gui.recorded[-2:]]
        for d_time, s_time in zip(gui.decomp_times, s_times):
            self.assertAlmostEqual(d_time, s_time)
        self.assertGreater(gui.decomp_times[0], 30.0)

    def test_skipped_decomposition_batch_is_observed_without_components(self):
        """A count-0 D packet is real capture identity, not empty success."""
        gui = make_gui(first_sample_clock=None)
        self.assertTrue(VCOGui._handle_acquisition_line(gui, "D,@1,7,1000,10,8,0", 100.5))
        self.assertEqual(gui.decomp_times, [])
        # The next batch follows at its device time, contiguous with the
        # skipped one (no gap, no double-wide 0-value window).
        self.assertTrue(VCOGui._handle_acquisition_line(
            gui, "D,@1,8,1100,10,8,2,500,10", 100.8))
        self.assertEqual(len(gui.decomp_times), 1)
        self.assertAlmostEqual(gui.decomp_times[0], 0.1)
        self.assertEqual(gui.segment_id, 5)  # id 7 was observed: no gap

    def test_decomposition_phasic_is_int32_not_uint16(self):
        # Rev-2: tonic is uint16 nS but phasic is int32 nS (conductance
        # minus the saturated tonic), so a phasic magnitude beyond 65535
        # is legal and must not be rejected.
        gui = make_gui(first_sample_clock=None)
        self.assertTrue(VCOGui._handle_acquisition_line(
            gui, "D,@1,9,300,10,8,2,500,-2000000", 100.5))
        self.assertEqual(gui.decomp_phasic_ns, [-2000000.0])
        # But out-of-range values in either lane are rejected: the packet
        # is consumed (logged and dropped), never plotted.
        self.assertTrue(VCOGui._handle_acquisition_line(
            gui, "D,@1,10,400,10,8,2,-1,0", 100.6))
        self.assertTrue(VCOGui._handle_acquisition_line(
            gui, "D,@1,11,500,10,8,2,70000,0", 100.7))
        self.assertTrue(VCOGui._handle_acquisition_line(
            gui, "D,@1,12,600,10,8,2,500,4000000000", 100.8))
        self.assertEqual(len(gui.decomp_times), 1)

    def test_decomposition_batch_size_change_keeps_sample_spacing(self):
        gui = make_gui(first_sample_clock=None)
        # Two 2-sample batches (0.2 s each) then a 4-sample batch: stamps must
        # always step 1/rate, never 2/rate, regardless of the batch length.
        self.assertTrue(VCOGui._handle_acquisition_line(gui, "D,@1,1,200,10,8,4,500,0,500,0", 100.5))
        self.assertTrue(VCOGui._handle_acquisition_line(gui, "D,@1,2,400,10,8,4,500,0,500,0", 100.8))
        self.assertTrue(VCOGui._handle_acquisition_line(gui, "D,@1,3,800,10,8,8,500,0,500,0,500,0,500,0", 101.2))
        self.assertEqual([round(t, 6) for t in gui.decomp_times],
                         [round(t, 6) for t in (0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8)])

    def test_late_or_duplicate_batch_does_not_duplicate_samples(self):
        gui = make_gui(first_sample_clock=None)
        line = "D,@1,7,1000,10,8,2,500,10"
        self.assertTrue(VCOGui._handle_acquisition_line(gui, line, 100.5))
        # Same batch id again: the clock recognises it as a duplicate and
        # place() returns None -> dropped without touching the series.
        self.assertTrue(VCOGui._handle_acquisition_line(gui, line, 100.6))
        self.assertAlmostEqual(gui.decomp_times[0], 0.1)
        self.assertEqual(gui.decomp_tonic_ns, [500.0])

    def test_malformed_decomposition_packets_are_consumed_and_dropped(self):
        gui = make_gui(first_sample_clock=100.0)
        for bad in ("D,@1,7,1000,10,8,2,500",                # count mismatch
                    "D,@1,7,1000,10,8,3,500,10,600",         # odd count
                    "D,@1,7,1000,10,300,2,500,10",           # current code > 255
                    "D,@1,7,1000,10,8,2,500,4000000000",     # phasic beyond int32
                    "D,@1,7,-1,10,8,2,500,10"):              # negative end_ms
            self.assertTrue(VCOGui._handle_acquisition_line(gui, bad, 101.0))
        self.assertEqual(gui.decomp_times, [])

    def test_decomposition_identifier_announces_tonic_windows(self):
        gui = make_gui(first_sample_clock=100.0)
        self.assertTrue(VCOGui._handle_acquisition_line(gui, "X,@2,1,7,7", 100.1))
        self.assertEqual(gui.applied_feature_config, (7, 7, None))
        self.assertEqual(gui.decomp_times, [])  # no values from X

    def test_demo_dlc_event_lines_are_not_claimed_as_decomposition(self):
        # The demo application's dLC event packet also starts with "D,";
        # without the @1 header the acquisition handler must decline it so
        # the dLC handler still sees it.
        gui = make_gui(first_sample_clock=100.0)
        self.assertFalse(VCOGui._handle_acquisition_line(
            gui, "D,0,2000000,520,13,700000,600000,05", 101.0))
        self.assertEqual(gui.decomp_times, [])

    def test_mode_3_metadata_packet_is_rejected_until_implemented(self):
        # Levels 3 (distance to inference boundary) and 4 (inference) are
        # reserved: the GUI must not present them as operational results.
        gui = make_gui(first_sample_clock=100.0)
        self.assertTrue(VCOGui._handle_acquisition_line(gui, "C,3,4,10,10", 100.0))
        self.assertEqual(gui.applied_mode, 0)  # unchanged: the packet was rejected

    def test_versioned_settings_identifier_announces_level_and_values(self):
        gui = make_gui(first_sample_clock=100.0)
        self.assertTrue(VCOGui._handle_acquisition_line(gui, "X,@2,1,7,7", 100.1))
        self.assertEqual(gui.applied_feature_config, (7, 7, None))
        self.assertTrue(VCOGui._handle_acquisition_line(gui, "X,@2,2,9,5,15", 100.2))
        self.assertEqual(gui.applied_feature_config, (9, 5, 15))
        self.assertEqual(gui.decomp_times, [])  # settings, never values
        # Malformed versioned identifiers are consumed and dropped.
        for bad in ("X,@2,1,7", "X,@2,3,7,7", "X,@2,0,7,7", "X,@2,2,7,7,0",
                    "X,@2,1,16,7", "X,@2,1,7,-1"):
            self.assertTrue(VCOGui._handle_acquisition_line(gui, bad, 100.3))
        self.assertEqual(gui.applied_feature_config, (9, 5, 15))


class VersionedFeaturePacketTests(unittest.TestCase):
    """gui/iot F,@3 packets: self-contained timing, status, debug pairing."""

    def test_versioned_feature_packet_uses_its_own_header(self):
        gui = make_gui(first_sample_clock=None)
        # Features-only stream: no C, no S, no D. The F header anchors the
        # receiver clock: the first batch (1 s of samples) ends where it
        # arrives, elapsed 1.0 s.
        self.assertTrue(VCOGui._handle_acquisition_line(
            gui, "F,@3,42,5000,10,8,10,0,5,2,810,72,2,6", 100.5))
        self.assertEqual(gui.feature_times, [1.0])
        self.assertEqual(gui.feature_rate_hz, [2.0])
        self.assertEqual(gui.feature_amplitude_ns, [405.0])
        self.assertEqual(gui.feature_slope_ns_s, [72.0])
        self.assertEqual(gui.first_sample_clock, gui.iot_feature_clock.origin)

    def test_features_only_stream_keeps_device_sample_spacing(self):
        gui = make_gui(first_sample_clock=None)
        for batch_id, end_ms in ((1, 1000), (2, 2000), (3, 3000)):
            self.assertTrue(VCOGui._handle_acquisition_line(
                gui, f"F,@3,{batch_id},{end_ms},10,8,10,0,4,1,50,1,5", 100 + 0.4 * batch_id))
        # Arrivals are irregular (0.4 s apart, queueing behind each other);
        # the stamps follow the device capture times (1 s per 10-sample
        # batch at 10 Hz), so the feature pace stays physically correct.
        self.assertEqual([round(t, 6) for t in gui.feature_times], [1.0, 2.0, 3.0])

    def test_invalid_feature_results_are_never_plotted(self):
        gui = make_gui(first_sample_clock=100.0)
        for status in (1, 2, 3, 4):
            self.assertTrue(VCOGui._handle_acquisition_line(
                gui, f"F,@3,4{status},5000,10,8,10,{status},0", 101.0))
        self.assertEqual(gui.feature_times, [])
        self.assertEqual(gui.feature_rate_hz, [])
        # A valid batch after the invalid ones still plots.
        self.assertTrue(VCOGui._handle_acquisition_line(
            gui, "F,@3,50,5000,10,8,10,0,3,0,0,0", 101.1))
        self.assertEqual(len(gui.feature_times), 1)

    def test_debug_pair_uses_shared_batch_identity_despite_delay(self):
        """S and F of one batch pair by batch_id, however late the F arrives."""
        gui = make_gui()
        # Batch 7: 10 samples at 10 Hz, placed by its S packet.
        values = ",".join("500" for _ in range(10))
        self.assertTrue(VCOGui._handle_acquisition_line(gui, f"S,@1,7,1000,10,4,10,{values}", 100.5))
        batch_end = gui.batch_markers[-1]
        # Batch 8 completes and its F overtakes batch 7's delayed F.
        self.assertTrue(VCOGui._handle_acquisition_line(gui, f"S,@1,8,2000,10,4,10,{values}", 100.9))
        self.assertTrue(VCOGui._handle_acquisition_line(gui, "F,@3,8,2000,10,4,10,0,4,1,50,1,5", 100.95))
        # Batch 7's F finally arrives: it must take batch 7's stamp (device
        # time 1.0 s), not its late arrival time.
        self.assertTrue(VCOGui._handle_acquisition_line(gui, "F,@3,7,1000,10,4,10,0,5,2,810,72,2,6", 101.4))
        stamps = sorted(gui.feature_times)
        self.assertEqual([round(t, 6) for t in stamps],
                         [round(t, 6) for t in sorted([batch_end, gui.batch_markers[-1]])])
        delayed_index = gui.feature_times.index(stamps[0])
        self.assertEqual(gui.feature_rate_hz[delayed_index], 2.0)

    def test_duplicate_feature_packet_is_plotted_once(self):
        gui = make_gui(first_sample_clock=None)
        line = "F,@3,42,5000,10,8,10,0,5,2,810,72,2,6"
        self.assertTrue(VCOGui._handle_acquisition_line(gui, line, 100.5))
        self.assertTrue(VCOGui._handle_acquisition_line(gui, line, 100.7))
        self.assertEqual(len(gui.feature_times), 1)

    def test_debug_pairs_reanchor_after_firmware_restart(self):
        gui = make_gui()
        values = ",".join("500" for _ in range(10))
        self.assertTrue(VCOGui._handle_acquisition_line(gui, f"S,@1,90,30000,10,4,10,{values}", 100.5))
        self.assertTrue(VCOGui._handle_acquisition_line(gui, "F,@3,90,30000,10,4,10,0,4,1,50,1,5", 100.6))
        # Firmware restarts: batch ids reset and the clock re-anchors.
        self.assertTrue(VCOGui._handle_acquisition_line(gui, f"S,@1,0,1000,10,4,10,{values}", 105.0))
        self.assertTrue(VCOGui._handle_acquisition_line(gui, "F,@3,0,1000,10,4,10,0,5,2,120,1,2,6", 105.1))
        self.assertEqual(len(gui.feature_times), 2)
        # The restarted batch's stamp sits after the restart, not at a stale
        # pre-reboot stamp.
        self.assertGreater(gui.feature_times[-1], 4.0)

    def test_invalid_timed_s_batch_is_observed_but_not_plotted(self):
        gui = make_gui(applied_sampling_hz=10.0, applied_current_ua=0.16)
        # Invalid acquisition: timed S with zero values (firmware status != VALID).
        self.assertTrue(VCOGui._handle_acquisition_line(gui, "S,@1,7,1000,10,4,0", 100.5))
        self.assertEqual(gui.recorded, [])
        self.assertEqual(gui.batch_markers, [])
        # The following valid batch is contiguous: batch 7 was on the clock.
        self.assertTrue(VCOGui._handle_acquisition_line(gui, "S,@1,8,1100,10,4,1,1000", 100.8))
        self.assertEqual(len(gui.recorded), 1)
        self.assertEqual(gui.segment_id, 5)  # no gap for the observed batch


class DOnlyFOnlyStreamTests(unittest.TestCase):
    """Selected-stage-only streams are visible without any C/S packets."""

    def panel_with(self, feature_times=(), decomp_times=()):
        panel = VCOGui.__new__(VCOGui)
        panel.preview = False
        panel.samples, panel.times = [], []
        for name in ("prefix_p", "prefix_n", "prefix_delta", "prefix_current"):
            setattr(panel, name, [0])
        panel.offset_uv, panel.filter_size, panel.analysis_generation = 0, 10, 0
        panel.dlc_interpolation = SimpleNamespace(get=lambda: "ZOH")
        panel.compare_dlc = SimpleNamespace(get=lambda: False)
        panel.batch_markers = []
        panel.loaded_recording = None
        panel.first_sample_clock = 100.0
        panel.feature_times = list(feature_times)
        panel.feature_rate_hz = [1.0] * len(panel.feature_times)
        panel.feature_amplitude_ns = [2.0] * len(panel.feature_times)
        panel.feature_slope_ns_s = [3.0] * len(panel.feature_times)
        panel.decomp_times = list(decomp_times)
        panel.decomp_tonic_ns = [500.0] * len(panel.decomp_times)
        panel.decomp_phasic_ns = [10.0] * len(panel.decomp_times)
        return panel

    def test_f_only_stream_is_visible_and_advances_the_timeline(self):
        panel = self.panel_with(feature_times=[1.0, 2.0])
        series = panel.plot_snapshot(()).get_series(0.0, 10.0)
        self.assertEqual(series["peak_rate_hz"]["times"], [1.0, 2.0])
        snapshot = panel.plot_snapshot(())
        self.assertEqual(snapshot.latest, 2.0)  # navigation follows the features
        # The revision tuple carries the feature/decomp counts (positions 1
        # and 2), so the workspace redraws when a new F packet lands even
        # though no raw sample changed.
        self.assertEqual(snapshot.revision[1], 2)
        self.assertEqual(snapshot.revision[2], 0)

    def test_d_only_stream_is_visible_and_advances_the_timeline(self):
        panel = self.panel_with(decomp_times=[0.5, 1.5])
        series = panel.plot_snapshot(()).get_series(0.0, 10.0)
        self.assertEqual(series["device_tonic_ns"]["values"], [500.0, 500.0])
        self.assertEqual(series["device_phasic_ns"]["values"], [10.0, 10.0])
        self.assertEqual(panel.plot_snapshot(()).latest, 1.5)
        # No conductance is invented from the D packet: the desktop trace of
        # that signal stays empty (device results stay distinct).
        self.assertEqual(series["conductance_uS"]["values"], [])


class SerialCapturePathTests(unittest.TestCase):
    """The real capture worker parses D/F streams without Tk or display state."""

    def test_capture_parses_debug_and_payload_only_streams_without_tk(self):
        import queue as queue_module

        configuration = {"motion_enabled": False, "motion_window": 2.0,
                         "motion_threshold_mv": 1.0, "motion_correlation": 0.8}
        panel = SimpleNamespace(
            preview=True, events=queue_module.Queue(),
            _configuration_snapshot=lambda: dict(configuration),
            transfer_curve=[], first_sample_clock=None, batch_markers=[],
            offset_uv=0.0, applied_mode=0, applied_dlc=False,
            applied_sampling_hz=10.0, applied_supply_hz=10.0,
            applied_current_ua=0.16, applied_dlc_buffer_events=64,
            dlc_clock_hz=10000000)
        capture = SerialCapture(panel)
        # Debug pair (S then F of batch 1) plus a payload-only D stream and
        # the versioned settings identifier. In preview mode nothing is
        # written to disk; the parser state must simply exist and advance.
        capture.feed("X,@2,1,7,7", 100.0)
        capture.feed("S,@1,1,1000,10,4,3,1000,1000,1000", 100.5)
        capture.feed("F,@3,1,1000,10,4,3,0,6,3,405,0,0,1,2", 100.6)
        capture.feed("D,@1,2,1100,10,4,2,1000,-5", 100.7)
        self.assertEqual(capture.applied_feature_config, (7, 7, None))
        # SerialCapture keeps only the latest two samples by design (the CSV
        # is the durable record); all three S samples were parsed.
        self.assertEqual(len(capture.samples), 2)
        self.assertEqual(len(capture.feature_times), 1)
        self.assertEqual(len(capture.decomp_times), 1)
        self.assertEqual(capture.feature_rate_hz, [10.0])
        # The demo dLC buffer-loss X is still declined by the batch parser
        # and consumed by the dLC handler instead of raising.
        capture.feed("X,123456,64", 100.8)
        self.assertEqual(capture.applied_feature_config, (7, 7, None))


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
