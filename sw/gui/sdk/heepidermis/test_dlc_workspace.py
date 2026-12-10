"""dLC transport/display/feature integration regressions (no hardware needed)."""

from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from gui import app
from gui.common import eda
from gui.common.plots import TimePlot, Trace
from gui.common.timing import AlignedSnapshot
from gui.sdk.heepidermis.panel import VCOGui
from gui.sdk.heepidermis.processing import reconstruct_conductance
from gui.sdk.heepidermis.recording import Sample


class DLCWorkspaceTests(unittest.TestCase):
    def panel(self, mode="ZOH", compare=False):
        panel = VCOGui.__new__(VCOGui)
        # Raw comparison deliberately disagrees with every reconstructed value.
        entries = [(0, 1, 5, None, 1), (.5, 99, None, None, 0),
                   (1, 3, 5, None, 1), (1.5, 300, 4, "time_overflow", 0),
                   (2, 1, 7, "amplitude_down", -1), (3, 2, 5, None, 1),
                   (4, 500, None, "heartbeat", 0)]
        panel.samples = [Sample(t, 700000, 600000, current_ua=1, source="dlc",
                                measured_delta_uv=1e6 / value, dlc_byte=byte,
                                dlc_kind=kind, dlc_level=1, dlc_level_change=change,
                                p_count=10 if t == .5 else None)
                         for t, value, byte, kind, change in entries]
        panel.times = [s.time_s for s in panel.samples]
        for name in ("prefix_p", "prefix_n", "prefix_delta", "prefix_current", "prefix_p_hz",
                     "prefix_n_hz", "prefix_p_hz_count", "prefix_n_hz_count"):
            setattr(panel, name, [0])
        for sample in panel.samples:
            panel._append_prefixes(sample)
        panel.offset_uv, panel.filter_size, panel.analysis_generation = 0, 10, 0
        panel.dlc_interpolation = SimpleNamespace(get=lambda: mode)
        panel.compare_dlc = SimpleNamespace(get=lambda: compare)
        # Batch/feature/decomposition state the snapshot reads directly; the
        # tests only exercise the raw and dLC reconstruction traces.
        panel.batch_markers = []
        panel.feature_times = []
        for name in ("feature_tonic_ratio", "feature_coast_ratio",
                     "feature_tonic_ns", "feature_coast_ns",
                     "decomp_times", "decomp_tonic_ns", "decomp_phasic_ns"):
            setattr(panel, name, [])
        return panel

    def test_snapshot_interpolation_ignores_raw_and_overflow_values(self):
        for mode in eda.DLC_INTERPOLATION_MODES:
            with self.subTest(mode=mode):
                panel = self.panel(mode)
                data = panel.plot_snapshot().get_series()["conductance_uS"]
                expected = eda.interpolate_signal([0, 1, 2, 3], [1, 3, 1, 2],
                                                  np.clip(data["times"], 0, 3), mode)
                np.testing.assert_allclose(data["values"], expected)
                self.assertEqual(data["values"][-1], 2)
                self.assertNotIn("raw_comparison", data)
                # A viewport inside a spline uses the same surrounding knots.
                window = panel.plot_snapshot().get_series(1.2, 1.8)["conductance_uS"]
                self.assertEqual(window, data)
                compared = self.panel(mode, True).plot_snapshot().get_series()["conductance_uS"]
                np.testing.assert_allclose(compared["values"], data["values"])
                self.assertEqual(compared["raw_comparison"], {"times": [.5], "values": [10.]})

    def test_workspace_decomposition_receives_selected_reconstruction(self):
        workspace = app.Workspace.__new__(app.Workspace)
        workspace.feature_cache = {}
        row = app.SignalRow(device="features", signal="Tonic conductance",
                            source_a="heepidermis:conductance_uS")
        for mode in eda.DLC_INTERPOLATION_MODES:
            snapshot = self.panel(mode).plot_snapshot()
            workspace.panels = {"heepidermis": snapshot}
            data = snapshot.get_series()["conductance_uS"]
            with patch("gui.common.eda.decompose", wraps=eda.decompose) as solver:
                tonic, phasic = workspace._cached_decomposition(row, data)
            uniform = solver.call_args[0][0]
            expected = eda.interpolate_signal([0, 1, 2, 3], [1, 3, 1, 2],
                                              np.clip(np.linspace(0, 4, 41), 0, 3), mode)
            np.testing.assert_allclose(uniform, expected)
            np.testing.assert_allclose(tonic + phasic, data["values"])

    def test_sub_hz_heartbeat_extends_constant_reconstruction_without_crossings(self):
        samples = [Sample(t, 700000, 600000, source="dlc", sample_hz=.1,
                          dlc_kind="heartbeat") for t in (0, 1)]
        data = reconstruct_conductance(samples, [2., 99.], "Spline")
        self.assertEqual(data["times"], [0., 1.])
        self.assertEqual(data["values"], [2., 2.])

    def test_alignment_and_trace_preserve_markers_and_raw_overlay(self):
        snapshot = self.panel("ZOH", True).plot_snapshot()
        data = AlignedSnapshot(snapshot, 12).get_series()["conductance_uS"]
        self.assertEqual(data["axis_events"][0][0], 12)
        self.assertEqual(data["raw_comparison"]["times"], [12.5])
        workspace = app.Workspace.__new__(app.Workspace)
        workspace.panels = {"heepidermis": snapshot}
        row = app.SignalRow(device="heepidermis", signal="conductance_uS", transform="spline")
        trace = workspace._build_trace(row, {"heepidermis:conductance_uS": data})
        self.assertTrue(trace["steps"])
        self.assertFalse(trace["spline"])
        self.assertEqual(trace["axis_events"], data["axis_events"])
        self.assertEqual(trace["raw_comparison"], data["raw_comparison"])

    def test_axis_markers_include_both_directions_and_time_overflow(self):
        canvas = SimpleNamespace(create_line=Mock(), create_oval=Mock())
        trace = Trace([], [], "#ffffff", axis_events=[(1, 1, None),
                      (1, -1, "amplitude_down"), (1, 0, "time_overflow"), (20, 1, None)])
        TimePlot._draw_axis_events(canvas, [(trace, [])], lambda t: 100 * t, 0, 5, 200)
        self.assertEqual(canvas.create_line.call_count, 2)
        self.assertEqual(canvas.create_oval.call_count, 1)
        down, up = [call[0] for call in canvas.create_line.call_args_list]
        self.assertGreater(down[3], down[1])
        self.assertLess(up[3], up[1])

    def test_live_checkbox_sends_uart_control_and_saves_build_default(self):
        panel = self.panel(compare=False)
        panel.configuration_loading, panel.loaded_recording = False, None
        panel.project = SimpleNamespace(get=lambda: "gui/demo")
        panel.recording_state, panel.firmware_is_demo = "running", True
        panel.serial_port = SimpleNamespace(write=Mock())
        with patch("gui.sdk.heepidermis.panel.write_defines") as save:
            panel._compare_dlc_changed(apply=True)
            self.assertEqual(save.call_args[0][0], {"GSR_DLC_COMPARE_RAW": 0})
            panel.serial_port.write.assert_called_with(b"C=0\n")
            panel.compare_dlc = SimpleNamespace(get=lambda: True)
            panel._compare_dlc_changed(apply=True)
            panel.serial_port.write.assert_called_with(b"C=1\n")


if __name__ == "__main__":
    unittest.main()
