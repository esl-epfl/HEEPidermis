"""Checks for the GUI-decomposition feature extractor and the extractor dispatch.

The decomposition itself (gui_eda_decompose) is exercised against analytically
known behaviour — a constant conductance decomposes exactly into a constant
tonic with zero phasic driver, and excluded time produces no output. The
window statistics (rate, amplitude, slope, coverage) are checked against a
stubbed solver, because with the GUI's default smoothing the smoothness prior
turns clean synthetic bumps into derivative-like doublets that the GUI's own
width filter rejects; real recordings detect peaks from their natural fine
structure instead.
"""

import unittest
from unittest.mock import patch

import numpy as np

from sw.classification.tools.timeseries import Timeseries
from sw.classification.tools.ts_params import (
    TSP_DISCARD, TSP_MAGNITUDE, TSP_PROCESSING, TSP_SUBJECT, TSP_UNITS,
    TSP_VALID, TSP_WINDOW_S,
)
from sw.classification.features.extract import extract_features, extraction_options, feature_unit
from sw.classification.features.features import (
    FEATURE_NAMES, GUI_DECOMPOSITION_FEATURES, PHASIC_PEAK_AMPLITUDE_S,
    PHASIC_PEAK_RATE_PER_MIN, TONIC_SLOPE_S_PER_S,
)
from sw.classification.features.gui_eda_to_features import gui_eda_decompose, gui_eda_to_features


def series(name, time, data, params=None):
    ts = Timeseries(name, data, time)
    ts.params.update(params or {})
    ts.params[TSP_MAGNITUDE], ts.params[TSP_UNITS] = "conductance", "S"
    ts.params.setdefault(TSP_SUBJECT, name)
    return ts


def stub_analyze(times, values, segments, algorithm, smoothing, prominence, *args, **kwargs):
    """GUI-solver stand-in: 2 µS tonic ramping 0.01 µS/s plus one 0.5 µS
    triangular phasic bump (1 s half-width) peaking exactly at t = 75 s."""
    times = np.asarray(times, dtype=float)
    tonic = 2. + times * .01
    phasic = np.zeros(len(times))
    apex = int(np.argmin(np.abs(times - 75.)))
    half = 10                                    # 1 s at the 10 Hz analysis grid.
    for offset in range(-half, half + 1):
        index = apex + offset
        if 0 <= index < len(phasic):
            phasic[index] = .5 * (1. - abs(offset) / half)
    peaks = np.zeros(len(times), dtype=bool)
    peaks[apex] = True
    return tonic, phasic, peaks


class DecompositionTests(unittest.TestCase):
    def test_constant_signal_decomposes_exactly(self):
        time = np.arange(0., 90., .1)
        d = gui_eda_decompose(series("c", time, np.full(len(time), 2e-6)))
        np.testing.assert_allclose(d["tonic"].data, 2e-6, atol=1e-15)
        np.testing.assert_allclose(np.abs(d["phasic"].data), 0., atol=1e-18)
        self.assertEqual(len(d["peaks"].time), 0)
        self.assertEqual((d["tonic"].params[TSP_MAGNITUDE], d["tonic"].params[TSP_UNITS]),
                         ("conductance", "S"))
        self.assertEqual(d["peaks"].params[TSP_UNITS], "S")

    def test_requires_conductance_in_siemens(self):
        ts = series("c", np.arange(4.), np.ones(4))
        ts.params[TSP_UNITS] = "uS"
        with self.assertRaisesRegex(ValueError, "siemens"):
            gui_eda_decompose(ts)

    def test_excluded_time_stays_excluded(self):
        time = np.arange(0., 90., .1)
        values = np.full(len(time), 2e-6)
        values[(time >= 30.) & (time < 40.)] = np.nan   # Missing samples.
        d = gui_eda_decompose(series("g", time, values, {TSP_DISCARD: [(60., 70.)]}))
        self.assertTrue(np.isnan(d["tonic"].data[(time >= 30.) & (time < 40.)]).all())
        self.assertTrue(np.isnan(d["tonic"].data[(time >= 60.) & (time < 70.)]).all())
        covered = ((time < 30.) | ((time >= 40.) & (time < 60.)) | (time >= 70.))
        self.assertTrue(np.isfinite(d["tonic"].data[covered]).all())
        np.testing.assert_allclose(d["tonic"].data[covered], 2e-6, atol=1e-12)


class FeatureWindowTests(unittest.TestCase):
    TIME = np.arange(0., 210., .1)

    @classmethod
    def _extract(cls, data, **options):
        with patch("sw.classification.features.gui_eda_to_features.analyze", stub_analyze):
            return gui_eda_to_features(data, **options)

    def test_rate_amplitude_and_slope_of_known_windows(self):
        features = self._extract(series("s", self.TIME, np.full(len(self.TIME), 2e-6)))
        self.assertEqual(set(features), set(GUI_DECOMPOSITION_FEATURES))
        rate = features[PHASIC_PEAK_RATE_PER_MIN]
        self.assertEqual(rate.name, "s")
        self.assertEqual(rate.params[TSP_WINDOW_S], 60.)
        self.assertEqual(rate.params[TSP_PROCESSING]["input_units"], "S")
        np.testing.assert_allclose(rate.time, np.arange(4., 15.) * 15.)
        np.testing.assert_allclose(rate.params[TSP_VALID].data, 1.)
        # The single peak at t=75 s falls into every window that covers it:
        # with a 60 s window and 15 s step that is (30,90], (45,105], (60,120]
        # and (75,135].
        np.testing.assert_allclose(rate.data, [0., 0., 1., 1., 1., 1., 0., 0., 0., 0., 0.])
        amplitude = features[PHASIC_PEAK_AMPLITUDE_S]
        expected = np.full(len(rate.time), np.nan)
        expected[2:6] = .5e-6
        np.testing.assert_allclose(amplitude.data, expected)
        self.assertEqual(amplitude.params[TSP_UNITS], "S")
        # The tonic ramp is 0.01 uS/s = 1e-8 S/s in every window.
        np.testing.assert_allclose(features[TONIC_SLOPE_S_PER_S].data, 1e-8, rtol=1e-3)
        self.assertEqual(features[TONIC_SLOPE_S_PER_S].params[TSP_UNITS], "S/s")
        self.assertEqual(rate.params[TSP_UNITS], "peaks/min")

    def test_window_options_change_windowing(self):
        features = self._extract(series("s", self.TIME, np.full(len(self.TIME), 2e-6)),
                                 window_s=30., step_s=30.)
        np.testing.assert_allclose(features[PHASIC_PEAK_RATE_PER_MIN].time,
                                   np.arange(30., 211., 30.))

    def test_low_coverage_and_discard_windows_are_invalid(self):
        values = np.full(len(self.TIME), 2e-6)
        values[(self.TIME >= 20.) & (self.TIME < 32.)] = np.nan   # 20% of window 1.
        data = series("s", self.TIME, values, {TSP_DISCARD: [(95., 100.)]})
        features = self._extract(data)
        valid = np.asarray(features[PHASIC_PEAK_RATE_PER_MIN].params[TSP_VALID].data)
        times = features[PHASIC_PEAK_RATE_PER_MIN].time
        # Windows ending 60 and 75 cover their span with a 12 s hole (20 % of
        # the window -> coverage 0.8 < 0.9); the windows ending 105, 120, 135
        # and 150 span (45,105], (60,120], (75,135] and (90,150] and so all
        # overlap the Discard interval (95,100].
        self.assertEqual(list(times[valid == 0]), [60., 75., 105., 120., 135., 150.])
        # Invalid windows carry no feature values.
        self.assertTrue(np.isnan(np.asarray(features[PHASIC_PEAK_RATE_PER_MIN].data)[valid == 0]).all())

    def test_slope_needs_two_tonic_samples(self):
        time = np.arange(0., 60., .1)
        values = np.full(len(time), np.nan)
        values[0] = 2e-6                     # A single valid sample: no slope.
        features = self._extract(series("s", time, values), min_coverage=.001)
        self.assertTrue(np.isfinite(features[PHASIC_PEAK_RATE_PER_MIN].data).all())
        self.assertTrue(np.isnan(features[TONIC_SLOPE_S_PER_S].data).all())


class DispatchTests(unittest.TestCase):
    TIME = np.arange(0., 120., .1)

    def test_extract_features_matches_the_defining_extractor(self):
        data = series("s", self.TIME, np.full(len(self.TIME), 2e-6))
        direct = gui_eda_to_features(data, feature_names=GUI_DECOMPOSITION_FEATURES)
        dispatched = extract_features(data, GUI_DECOMPOSITION_FEATURES)
        for name in GUI_DECOMPOSITION_FEATURES:
            np.testing.assert_allclose(dispatched[name].data, direct[name].data)
            self.assertEqual(dispatched[name].params[TSP_PROCESSING],
                             direct[name].params[TSP_PROCESSING])

    def test_rejects_mixed_or_unknown_selections(self):
        data = series("s", self.TIME, np.full(len(self.TIME), 2e-6))
        for names in (("phasic_peak_rate_per_min", "level_mean_S"), ("not_a_feature",)):
            with self.assertRaisesRegex(ValueError, "mix extractors or do not exist"):
                extract_features(data, names)

    def test_extraction_options_follow_the_extractor(self):
        processing = {"window_s": 60., "smoothing": 2., "lowpass_Hz": 5., "input_units": "S"}
        self.assertEqual(extraction_options(processing, GUI_DECOMPOSITION_FEATURES),
                         {"window_s": 60., "smoothing": 2.})
        self.assertEqual(extraction_options(processing, (FEATURE_NAMES[0],)),
                         {"window_s": 60., "lowpass_Hz": 5.})
        # Legacy calls without feature names keep the Setz default (whose
        # options include window_s).
        self.assertEqual(extraction_options(processing), {"window_s": 60., "lowpass_Hz": 5.})

    def test_feature_unit_dispatch(self):
        self.assertEqual(feature_unit(PHASIC_PEAK_RATE_PER_MIN, {}), "peaks/min")
        self.assertEqual(feature_unit(PHASIC_PEAK_AMPLITUDE_S, {}), "S")
        self.assertEqual(feature_unit(TONIC_SLOPE_S_PER_S, {}), "S/s")
        self.assertEqual(feature_unit("level_mean_S", {}), "S")


if __name__ == "__main__":
    unittest.main()
