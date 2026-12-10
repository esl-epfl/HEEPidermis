"""End-to-end checks for the Classification device's live inference (inference.py).

Trains a small model exactly like the pipeline tests do, then runs
``compute_outputs`` the way the GUI worker does: a synthetic workspace series
in microsiemens in, device signals out.
"""

import sys
import threading
import unittest
from pathlib import Path

# The module is importable both as gui.sdk.classification.inference (the GUI
# runs from sw/) and via direct sw.classification imports (repo root on path).
REPO = Path(__file__).resolve().parents[4]
for path in (str(REPO / "sw"), str(REPO)):
    if path not in sys.path:
        sys.path.insert(0, path)

import numpy as np

from gui.sdk.classification import inference
from gui.sdk.classification.panel import validate_configuration

from sw.classification.classification.features_to_classification import (
    classify_features, train_svm)
from sw.classification.datasets.raw_to_timeseries import annotations_from_intervals
from sw.classification.features.conductance_S_to_features import conductance_S_to_features
from sw.classification.tools.timeseries import Timeseries
from sw.classification.tools.ts_params import (
    TSP_DECISION, TSP_MAGNITUDE, TSP_SUBJECT, TSP_UNITS,
)

OPTIONS = dict(sample_rate_Hz=4., window_s=30., step_s=15., threshold_noise_multiplier=.5)
CLASSES = {0: "control", 1: "stress"}
NAMES = ("peak_rate_per_min", "level_mean_S")


def training_series(subject, scale):
    """60 s of 2 µS conductance with a soft response after 30 s, in siemens."""
    time = np.arange(241) / 4.
    data = np.full(len(time), 2e-6)
    if scale:
        triangle = 1 - np.abs(np.arange(10) - 4.5) / 4.5
        data[120:] += scale * np.tile(triangle, 13)[:121]
    ts = Timeseries(subject, data, time)
    ts.params[TSP_MAGNITUDE], ts.params[TSP_UNITS] = "conductance", "S"
    ts.params[TSP_SUBJECT] = subject
    return ts


def live_series_uS(base_uS, response_uS, samples=244):
    """Workspace-style series (times in s, values in µS) with a step response."""
    times = np.arange(samples) / 4.
    values = np.full(samples, base_uS)
    values[120:] += response_uS
    return list(times), list(values)


class InferenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        feature_sets, annotations = {}, {}
        for subject, scale in (("a", 4e-7), ("b", 8e-7)):
            ts = training_series(subject, scale)
            feature_sets[subject] = conductance_S_to_features(ts, **OPTIONS)
            annotations[subject] = annotations_from_intervals(ts, [(0., 30., 0), (30., 60., 1)],
                                                              CLASSES)
        cls.model = train_svm(feature_sets, annotations, feature_names=NAMES)
        cls.times, cls.values = live_series_uS(2., .8)

    def test_compute_outputs_features_and_units(self):
        outputs = inference.compute_outputs(self.model, 0., self.times, self.values, "µS")
        self.assertEqual(outputs["windows_valid"], 3)   # Windows ending at 30, 45, 60 s.
        self.assertEqual(outputs["window_times"], [30., 45., 60.])
        self.assertEqual(set(outputs["features"]), set(NAMES))
        self.assertEqual(outputs["features"]["peak_rate_per_min"]["unit"], "peaks/min")
        self.assertEqual(outputs["features"]["level_mean_S"]["unit"], "µS")
        # Feature values match a direct pipeline run of the same conversion chain.
        conductance = inference.classification_modules().data_to_conductance_S(
            inference.input_timeseries("live", self.times, self.values, "µS"))
        direct = conductance_S_to_features(conductance, feature_names=NAMES, **OPTIONS)
        np.testing.assert_allclose(outputs["features"]["level_mean_S"]["values"],
                                   np.asarray(direct["level_mean_S"].data) * 1e6)
        np.testing.assert_allclose(outputs["features"]["peak_rate_per_min"]["values"],
                                   direct["peak_rate_per_min"].data)

    def test_margin_is_raw_and_threshold_signal_is_constant(self):
        for threshold in (0., 3.):
            outputs = inference.compute_outputs(self.model, threshold, self.times,
                                                self.values, "µS")
            conductance = inference.classification_modules().data_to_conductance_S(
                inference.input_timeseries("live", self.times, self.values, "µS"))
            direct = classify_features(
                self.model, conductance_S_to_features(conductance, feature_names=NAMES,
                                                      **OPTIONS), 0.)
            # classify_features stores margin - threshold; the device restores
            # the raw decision function, independent of the inference threshold.
            np.testing.assert_allclose(outputs["margin"]["values"],
                                       direct.params[TSP_DECISION].data)
            self.assertEqual(outputs["margin_threshold"]["values"],
                             [threshold] * len(outputs["window_times"]))
            # The decision is 0/1 exactly where the raw margin crosses the
            # inference-time threshold.
            raw = np.asarray(outputs["margin"]["values"])
            expected = np.where(np.isfinite(raw), (raw > threshold).astype(float), np.nan)
            np.testing.assert_allclose(outputs["decision"]["values"], expected)

    def test_threshold_override_shifts_decision_not_margin(self):
        base = inference.compute_outputs(self.model, 0., self.times, self.values, "µS")
        shifted = inference.compute_outputs(self.model, 3., self.times, self.values, "µS")
        # The exposed margin stays raw; the operating point moves via the
        # constant margin-threshold signal and the POSITIVE cut.
        np.testing.assert_allclose(shifted["margin"]["values"], base["margin"]["values"])
        raw = np.asarray(base["margin"]["values"])
        self.assertEqual(np.count_nonzero(np.asarray(shifted["decision"]["values"]) == 1.),
                         np.count_nonzero(raw > 3.))
        self.assertEqual(np.count_nonzero(np.asarray(base["decision"]["values"]) == 1.),
                         np.count_nonzero(raw > 0.))

    def test_adaptive_threshold_moves_the_cut_per_window(self):
        outputs = inference.compute_outputs(self.model, 0., self.times, self.values, "µS",
                                            adaptive_window_s=60.)
        raw = np.asarray(outputs["margin"]["values"])
        cut = np.asarray(outputs["margin_threshold"]["values"])
        times = np.asarray(outputs["window_times"])
        self.assertEqual(len(cut), len(times))
        # The first window has no trailing history: it falls back to the
        # constant cut; every later cut is the mean + 1 std of the preceding
        # raw margins within the trailing minute.
        self.assertEqual(cut[0], 0.)
        for n in (1, 2):
            history = raw[(times >= times[n] - 60.) & (times < times[n])]
            self.assertAlmostEqual(cut[n], float(history.mean() + history.std()), places=12)
        expected = np.where(np.isfinite(raw), (raw > cut).astype(float), np.nan)
        np.testing.assert_allclose(outputs["decision"]["values"], expected)
        # The constant-threshold run keeps a constant cut signal.
        base = inference.compute_outputs(self.model, 0., self.times, self.values, "µS")
        self.assertEqual(base["margin_threshold"]["values"], [0.] * len(base["window_times"]))
        # The sigma count passes through to the cut (0 sigmas = trailing mean).
        mean_cut = inference.compute_outputs(self.model, 0., self.times, self.values, "µS",
                                             adaptive_window_s=60., adaptive_sigmas=0.)
        for n in (1, 2):
            history = raw[(times >= times[n] - 60.) & (times < times[n])]
            self.assertAlmostEqual(mean_cut["margin_threshold"]["values"][n],
                                   float(history.mean()), places=12)

    def test_windowing_overrides_change_windows_and_features(self):
        base = inference.compute_outputs(self.model, 0., self.times, self.values, "µS")
        self.assertEqual(base["window_times"], [30., 45., 60.])   # Trained options.
        overrides = dict(sample_rate_Hz=4., window_s=20., step_s=10.,
                         threshold_noise_multiplier=.5)
        outputs = inference.compute_outputs(self.model, 0., self.times, self.values, "µS",
                                            window_s=20., step_s=10.)
        self.assertEqual(outputs["window_times"], [20., 30., 40., 50., 60.])
        conductance = inference.classification_modules().data_to_conductance_S(
            inference.input_timeseries("live", self.times, self.values, "µS"))
        direct = conductance_S_to_features(conductance, feature_names=NAMES, **overrides)
        np.testing.assert_allclose(outputs["features"]["level_mean_S"]["values"],
                                   np.asarray(direct["level_mean_S"].data) * 1e6)
        # The resampling-rate override re-extracts on the new grid.
        resampled = inference.compute_outputs(self.model, 0., self.times, self.values,
                                              "µS", sample_rate_Hz=8.)
        direct = conductance_S_to_features(
            conductance, feature_names=NAMES, sample_rate_Hz=8., window_s=30., step_s=15.,
            threshold_noise_multiplier=.5)
        np.testing.assert_allclose(resampled["features"]["level_mean_S"]["values"],
                                   np.asarray(direct["level_mean_S"].data) * 1e6)
        # Overrides never leak into the model's stored training options.
        self.assertEqual(self.model["feature_options"]["window_s"], 30.)
        self.assertEqual(self.model["feature_options"]["step_s"], 15.)
        self.assertEqual(self.model["feature_options"]["sample_rate_Hz"], 4.)

    def test_positive_spans_run_merge_and_window_lead(self):
        # Window ends 60/75/90 s; 60 s windows lead each run by one window and
        # the two runs overlap, so they merge into one span.
        times = np.array([60., 75., 90.])
        self.assertEqual(inference.positive_spans(times, np.array([1., -1., 1.]), 60.),
                         [(0., 90.)])
        self.assertEqual(inference.positive_spans(times, np.array([-1., -1., -1.]), 60.), [])
        self.assertEqual(inference.positive_spans(times, np.array([np.nan, 1., 1.]), 60.),
                         [(15., 90.)])
        # A start before zero clips at 0.
        self.assertEqual(inference.positive_spans(np.array([10.]), np.array([1.]), 60.),
                         [(0., 10.)])
        # The threshold parameter moves the POSITIVE cut; the single POSITIVE
        # window ending at 75 s spans (75 - 60, 75).
        self.assertEqual(inference.positive_spans(times, np.array([1., 3., 1.]), 60., 2.),
                         [(15., 75.)])

    def test_input_timeseries_units_and_rejections(self):
        series = inference.input_timeseries("x", [0., 1.], [2., 3.], "µS")
        self.assertEqual(series.params[TSP_MAGNITUDE], "conductance")
        self.assertEqual(series.params[TSP_UNITS], "µS")
        series = inference.input_timeseries("x", [0.], [500.], "kohm")
        self.assertEqual(series.params[TSP_MAGNITUDE], "resistance")
        with self.assertRaisesRegex(ValueError, "Unsupported source unit"):
            inference.input_timeseries("x", [0.], [1.], "mV")
        with self.assertRaisesRegex(ValueError, "Unsupported source unit"):
            inference.compute_outputs(self.model, 0., self.times, self.values, "V")

    def test_load_model_rejects_foreign_files(self):
        with self.assertRaises(Exception):
            inference.load_model("/dev/null")


class ConfigurationTests(unittest.TestCase):
    """validate_configuration guards the saved windowing parameters too."""

    def test_accepts_windowing_options(self):
        values = validate_configuration({"threshold": .5, "window_s": 30,
                                         "step_s": 15, "sample_rate_Hz": 4.})
        self.assertEqual(values["window_s"], 30)
        self.assertEqual(values["sample_rate_Hz"], 4.)
        self.assertEqual(validate_configuration({"adaptive_window_min": 2})["adaptive_window_min"], 2.)
        self.assertEqual(validate_configuration({"adaptive_window_min": 0})["adaptive_window_min"], 0.)
        self.assertEqual(validate_configuration({"adaptive_sigmas": 2})["adaptive_sigmas"], 2.)
        self.assertEqual(validate_configuration({"adaptive_sigmas": 0})["adaptive_sigmas"], 0.)

    def test_rejects_invalid_windowing_options(self):
        for key, value in (("window_s", 0), ("step_s", -1), ("window_s", None),
                           ("step_s", "15 s"), ("sample_rate_Hz", "fast"),
                           ("adaptive_window_min", -1), ("adaptive_window_min", "soon"),
                           ("adaptive_sigmas", -1), ("adaptive_sigmas", "loud")):
            with self.assertRaisesRegex(ValueError, key):
                validate_configuration({key: value})
        self.assertEqual(validate_configuration({}), {})   # Legacy bundles stay valid.


class WorkerRevisionTests(unittest.TestCase):
    """The inference worker must not rebuild source series when nothing changed."""

    @staticmethod
    def panel(revision):
        from types import SimpleNamespace
        import threading
        import queue
        from gui.sdk.classification.panel import ClassificationPanel
        panel = ClassificationPanel.__new__(ClassificationPanel)
        panel._lock = threading.Lock()
        panel._results = queue.Queue()
        panel.connected, panel.closed = True, False
        panel._threshold_value, panel._model = .5, object()
        panel._adaptive_value = 0.
        panel._sigmas_value = 1.
        panel._model_version, panel._fingerprint = 0, None
        panel._source_value = "heepidermis:conductance_uS"
        panel._model_path_value = "model.joblib"
        panel._window_value, panel._step_value, panel._rate_value = 60., 15., 4.
        snapshot = SimpleNamespace(revision=revision)
        calls = []
        snapshot.get_series = lambda: calls.append(1) or {
            "conductance_uS": {"times": [0., 1.], "values": [2., 2.]}}
        panel.series_provider = lambda: ({ "heepidermis": snapshot}, {})
        return panel, calls

    def test_unchanged_revision_skips_series_rebuild(self):
        panel, calls = self.panel(revision=(7,))
        panel._fingerprint = ("heepidermis:conductance_uS", (7,), .5, 0., 1., 0, "model.joblib",
                              60., 15., 4., "")
        self.assertTrue(panel._update_once())
        self.assertEqual(calls, [])   # Series never rebuilt; no new windows.

    def test_changed_revision_recomputes(self):
        from unittest.mock import patch
        from gui.sdk.classification import inference
        panel, calls = self.panel(revision=(8,))
        panel._fingerprint = ("heepidermis:conductance_uS", (7,), .5, 0., 1., 0, "model.joblib",
                              60., 15., 4., "")
        with patch.object(inference, "compute_outputs", return_value={"windows_valid": 0}) as compute:
            self.assertTrue(panel._update_once())
        self.assertEqual(calls, [1])
        compute.assert_called_once()
        kind, payload = panel._results.get_nowait()
        self.assertEqual(kind, "outputs")


class TrainingTests(unittest.TestCase):
    """train_model + model_summary on a tiny prepared dataset folder.

    This pins the GUI↔pipeline alignment: the retrained model must record the
    same feature options compute_outputs() later applies, and the summary must
    state the extractor/decomposition that produced the features.
    """

    @classmethod
    def setUpClass(cls):
        import tempfile
        cls.directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        cls.model_path = str(Path(cls.directory.name) / "retrained.joblib")
        recordings, annotations = {}, {}
        for subject, scale in (("a", 4e-7), ("b", 8e-7)):
            ts = training_series(subject, scale)
            recordings[subject] = ts
            annotations[subject] = annotations_from_intervals(
                ts, [(0., 30., 0), (30., 60., 1)], CLASSES)
        for subject, ts in recordings.items():
            ts.dump(cls.directory.name + "/", subject)
            annotations[subject].dump(cls.directory.name + "/", "ann_" + subject)

    def test_train_model_trains_saves_and_evaluates(self):
        model, lopo = inference.train_model(
            self.directory.name, NAMES, dict(window_s=30., step_s=15.),
            kernel="linear", C=1., threshold=0., model_path=self.model_path)
        self.assertEqual(tuple(model["feature_names"]), NAMES)
        self.assertEqual(model["feature_options"]["window_s"], 30.)
        self.assertGreater(lopo.get("scored_windows", 0), 0)
        self.assertIn("balanced_accuracy", lopo)
        loaded = inference.load_model(self.model_path)
        self.assertEqual(loaded["feature_names"], model["feature_names"])

    def test_setz_summary_and_gui_summary_name_their_extractors(self):
        model, _lopo = inference.train_model(
            self.directory.name, NAMES, dict(window_s=30., step_s=15.))
        summary = inference.model_summary(model)
        self.assertIn("linear SVM", summary)
        self.assertIn("peak_rate_per_min", summary)
        self.assertIn("Setz 2010", summary)
        self.assertIn("30.0 s every 15.0 s", summary)
        gui_names = ("phasic_peak_rate_per_min", "phasic_peak_amplitude_S", "tonic_slope_S_per_s")
        gui_model, _lopo = inference.train_model(
            self.directory.name, gui_names,
            dict(window_s=30., step_s=15., smoothing=200., prominence_uS=.01,
                 min_coverage=.9, max_gap_s=1.))
        gui_summary = inference.model_summary(gui_model)
        self.assertIn("GUI smoothness prior, λ 200.0", gui_summary)
        self.assertIn("identical to the workspace Features rows", gui_summary)
        # The stored options are exactly what live inference re-applies.
        self.assertEqual(gui_model["feature_options"]["smoothing"], 200.)
        self.assertEqual(gui_model["feature_options"]["prominence_uS"], .01)


DEVICE_OPTIONS = dict(batch_samples=10, shift_up=3, shift_down=3, history_n=8,
                      fs_hz=10., max_gap_s=.15, min_coverage=1.)


def device_training_series(subject, step_uS):
    """60 s of 2 µS conductance stepping to base+step at 30 s, in siemens."""
    time = np.arange(600) / 10.
    data = np.where(time < 30., 2e-6, (2. + step_uS) * 1e-6)
    ts = Timeseries(subject, data, time)
    ts.params[TSP_MAGNITUDE], ts.params[TSP_UNITS] = "conductance", "S"
    ts.params[TSP_SUBJECT] = subject
    return ts


class DeviceStageTests(unittest.TestCase):
    """Stage-aware inference: the GUI only performs the steps the device skips.

    At processing level 2 the device reports the features themselves (F@4):
    ``compute_outputs_from_features`` must classify them without extracting
    anything on the host. At level 1 the GUI reconstructs g = tonic + phasic
    from the D packets. The panel's ``_stage_aware_outputs`` picks the path
    from the chosen source; ``decision_boundary`` exposes the model's line to
    the workspace feature map.
    """

    @classmethod
    def setUpClass(cls):
        try:
            from sw.classification.features.device_features import device_ratios_to_features
            from sw.classification.features.features import COASTLINE_RATIO, TONIC_RATIO
        except RuntimeError as error:  # no host GCC
            raise unittest.SkipTest(f"host GCC unavailable: {error}") from error
        cls.ratio_names = (TONIC_RATIO, COASTLINE_RATIO)
        feature_sets, annotations = {}, {}
        for subject, step in (("a", 0.2), ("b", 1.0)):
            ts = device_training_series(subject, step)
            feature_sets[subject] = device_ratios_to_features(ts, **DEVICE_OPTIONS)
            annotations[subject] = annotations_from_intervals(
                ts, [(0., 30., 0), (30., 60., 1)], CLASSES)
        cls.model = train_svm(feature_sets, annotations, feature_names=cls.ratio_names)
        # A live-like recording whose device features the host mirror computes.
        live = device_training_series("live", 0.8)
        cls.device_features = device_ratios_to_features(live, **DEVICE_OPTIONS)
        cls.live_times, cls.live_values = (list(np.arange(600) / 10.),
                                           list((2. + 0.4 * (np.arange(600) / 10. > 30.)) * 2.))

    def device_series_map(self):
        """Workspace-style series map carrying the device's F@4 results.

        Keys are bare signal names: the worker resolves ``heepidermis:x`` to
        ``x`` inside its device snapshot's get_series().
        """
        tonic = self.device_features[self.ratio_names[0]]
        coast = self.device_features[self.ratio_names[1]]
        return {
            "tonic_ratio": {"times": list(np.asarray(tonic.time, dtype=float)),
                            "values": list(np.asarray(tonic.data, dtype=float))},
            "coastline_ratio": {"times": list(np.asarray(coast.time, dtype=float)),
                                "values": list(np.asarray(coast.data, dtype=float))},
            "device_tonic_ns": {"times": list(np.arange(600) / 10.),
                                "values": [2000. + (0. if t < 30. else 800.)
                                           for t in np.arange(600) / 10.]},
            "device_phasic_ns": {"times": list(np.arange(600) / 10.),
                                 "values": [0.0] * 600},
        }

    def test_compute_outputs_from_features_matches_direct_classification(self):
        from sw.classification.classification.features_to_classification import classify_features
        feature_series = {name: (list(np.asarray(ts.time, dtype=float)),
                                 list(np.asarray(ts.data, dtype=float)))
                          for name, ts in self.device_features.items()}
        outputs = inference.compute_outputs_from_features(self.model, 0., feature_series)
        direct = classify_features(self.model, self.device_features, 0.)
        np.testing.assert_allclose(outputs["margin"]["values"],
                                   direct.params[TSP_DECISION].data)
        self.assertEqual(outputs["windows_valid"], len(outputs["window_times"]))
        # Feature values pass through unconverted (already in ×).
        np.testing.assert_allclose(
            outputs["features"][self.ratio_names[0]]["values"],
            np.asarray(self.device_features[self.ratio_names[0]].data, dtype=float))
        self.assertEqual(outputs["features"][self.ratio_names[0]]["unit"], "×")

    def test_invalid_device_windows_are_nan_and_skipped(self):
        times = list(np.asarray(self.device_features[self.ratio_names[0]].time, dtype=float))
        values = [1.0] * len(times)
        values[2] = np.nan  # a window the device reported invalid
        outputs = inference.compute_outputs_from_features(
            self.model, 0., {name: (times, values) for name in self.ratio_names})
        self.assertTrue(np.isnan(outputs["margin"]["values"][2]))
        self.assertEqual(outputs["windows_valid"], len(times) - 1)

    def test_stage_aware_paths(self):
        from types import SimpleNamespace
        from gui.sdk.classification.panel import ClassificationPanel
        stub = SimpleNamespace(applied_feature_config=None)
        series_map = self.device_series_map()
        data = series_map["tonic_ratio"]
        # Level 2: the source carries the device's ratio features -> classify
        # them directly; the margins match compute_outputs_from_features.
        direct = inference.compute_outputs_from_features(
            self.model, 0., {name: (series_map[name]["times"], series_map[name]["values"])
                             for name in self.ratio_names})
        outputs = ClassificationPanel._stage_aware_outputs(
            stub, self.model, "heepidermis:tonic_ratio", series_map, data,
            {"heepidermis:tonic_ratio": "×"}, 0., None, 1., None, None, None)
        np.testing.assert_allclose(outputs["margin"]["values"], direct["margin"]["values"])
        # A device whose announced configuration differs from the training
        # settings must never be classified silently.
        shifted = SimpleNamespace(applied_feature_config=(4, 3, 7, 8))
        with self.assertRaises(ValueError):
            ClassificationPanel._stage_aware_outputs(
                shifted, self.model, "heepidermis:tonic_ratio", series_map, data,
                {"heepidermis:tonic_ratio": "×"}, 0., None, 1., None, None, None)
        # The matching configuration classifies.
        matching = SimpleNamespace(applied_feature_config=(3, 3, 7, 8))
        outputs = ClassificationPanel._stage_aware_outputs(
            matching, self.model, "heepidermis:tonic_ratio", series_map, data,
            {"heepidermis:tonic_ratio": "×"}, 0., None, 1., None, None, None)
        np.testing.assert_allclose(outputs["margin"]["values"], direct["margin"]["values"])
        # Level 1: the phasic source reconstructs g = tonic + phasic (nS) and
        # runs the model's own extractor over it.
        data = series_map["device_phasic_ns"]
        outputs = ClassificationPanel._stage_aware_outputs(
            stub, self.model, "heepidermis:device_phasic_ns", series_map, data,
            {"heepidermis:device_phasic_ns": "nS"}, 0., None, 1., None, None, None)
        self.assertEqual(outputs["features"][self.ratio_names[0]]["unit"], "×")
        self.assertGreater(outputs["windows_valid"], 0)
        # Mismatched tonic/phasic times are rejected, not silently classified.
        # (Without the device's own ratio series — otherwise the level-2 path
        # takes precedence and the reconstruction is never needed.)
        broken = {name: entry for name, entry in series_map.items()
                  if name not in ("tonic_ratio", "coastline_ratio")}
        broken["device_tonic_ns"] = {"times": [0., 1.], "values": [1., 2.]}
        with self.assertRaises(ValueError):
            ClassificationPanel._stage_aware_outputs(
                stub, self.model, "heepidermis:device_phasic_ns", broken, data,
                {"heepidermis:device_phasic_ns": "nS"}, 0., None, 1., None, None, None)

    def test_decision_boundary_from_a_device_model(self):
        from gui.sdk.classification.panel import ClassificationPanel
        panel = ClassificationPanel.__new__(ClassificationPanel)
        panel._lock, panel._model = threading.Lock(), self.model
        wx, wy, b = panel.decision_boundary()
        # The line must reproduce the model's margins at the probed points.
        import numpy as np
        mods = inference.classification_modules()
        for x, y in ((0., 0.), (1., 0.), (0., 1.), (2., 3.)):
            margin = float(mods.plane_margins(self.model, self.ratio_names,
                                              np.array([x]), np.array([y]))[0])
            self.assertAlmostEqual(wx * x + wy * y + b, margin, places=6)
        # A model on other features draws no boundary.
        other = dict(self.model, feature_names=NAMES)
        panel._model = other
        self.assertIsNone(panel.decision_boundary())
        panel._model = None
        self.assertIsNone(panel.decision_boundary())


if __name__ == "__main__":
    unittest.main()
