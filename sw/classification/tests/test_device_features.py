"""Checks for the HEEPidermis device-feature extractor.

The extractor drives the firmware's own C (decompose.c + features.c,
host-compiled), so its correctness against the algorithm was already proven
by sw/gui/sdk/heepidermis/test_iot_firmware_reference.py (the C code is
compared, sample by sample, against an independent Python model of the
documented firmware behaviour). These tests cover the extractor's wrapper:
the window grid, unit conversion, restarts at gaps/excluded time, and the
dispatch by feature name.

Run: python -m unittest sw.classification.tests.test_device_features
"""

import unittest

import numpy as np

from sw.classification.tools.timeseries import Timeseries
from sw.classification.tools.ts_params import (
    TSP_CHANNELS, TSP_DISCARD, TSP_MAGNITUDE, TSP_PROCESSING, TSP_SUBJECT,
    TSP_UNITS, TSP_VALID, TSP_WINDOW_S,
)
from sw.classification.features.extract import extract_features, feature_unit
from sw.classification.features.features import (
    COASTLINE_RATIO, DEVICE_RATIO_FEATURES, TONIC_RATIO,
)
from sw.classification.features.device_features import (
    DeviceFeatures, device_ratios_to_features,
)

try:
    DeviceFeatures(dict(batch_samples=10, shift_up=3, shift_down=3, history_n=8,
                        fs_hz=10., max_gap_s=.15, min_coverage=1.))
except RuntimeError as error:  # no host GCC
    raise unittest.SkipTest(f"host GCC unavailable: {error}") from error


def series(name, time, data, params=None):
    ts = Timeseries(name, data, time)
    ts.params.update(params or {})
    ts.params[TSP_MAGNITUDE], ts.params[TSP_UNITS] = "conductance", "S"
    ts.params.setdefault(TSP_SUBJECT, name)
    return ts


class DeviceFeatureTests(unittest.TestCase):
    def extract(self, time, data, **options):
        settings = dict(batch_samples=10, shift_up=3, shift_down=3, history_n=8,
                        fs_hz=10., max_gap_s=.15, min_coverage=1.)
        settings.update(options)
        return extract_features(series("sub01", time, data), 
                                feature_names=DEVICE_RATIO_FEATURES, **settings)

    def test_constant_conductance_gives_ratio_one(self):
        time = np.arange(100) / 10.0
        features = self.extract(time, np.full(100, 10e-6))
        tonic, coast = features[TONIC_RATIO], features[COASTLINE_RATIO]
        # 100 samples = 10 full windows; timestamps at every 10th sample's end.
        np.testing.assert_allclose(tonic.time, time[9::10])
        np.testing.assert_allclose(tonic.data, 1.0)
        np.testing.assert_allclose(coast.data, 1.0)  # 0 vs 0 nS: the +1 keeps 1000
        self.assertTrue(np.all(np.asarray(tonic.params[TSP_VALID].data, dtype=bool)))
        self.assertEqual(tonic.params[TSP_WINDOW_S], 1.0)

    def test_step_response_changes_the_ratios(self):
        time = np.arange(200) / 10.0
        data = np.where(time < 10.0, 10e-6, 12e-6)  # +2 µS step at half time
        features = self.extract(time, data)
        tonic = np.asarray(features[TONIC_RATIO].data, dtype=float)
        # The SES shift is 3: after the step the tonic rises toward 12000 nS,
        # so the windows right after it must exceed 1 while the SES state is
        # still catching up.
        self.assertGreater(tonic[10], 1.0)
        self.assertLess(tonic[10], 12.0 / 10.0)
        # By the end the tonic has settled: ratio ~1 again.
        self.assertAlmostEqual(tonic[-1], 1.0, delta=0.01)
        # The step itself is one 2000 nS coastline in its window.
        coast = np.asarray(features[COASTLINE_RATIO].data, dtype=float)
        self.assertEqual(int(np.argmax(coast > 1.5)), 10)

    def test_gap_and_nan_restart_the_state(self):
        time = np.arange(100) / 10.0
        data = np.full(100, 10e-6)
        data[45] = np.nan  # invalid sample: excluded, the state restarts after
        features = self.extract(time, data)
        tonic = features[TONIC_RATIO]
        valid = np.asarray(tonic.params[TSP_VALID].data, dtype=bool)
        # 4 windows before the excluded sample, 5 after it (aligned to the
        # block restart); none of them carries the invalid sample.
        self.assertEqual(list(np.asarray(tonic.time, dtype=float)),
                         [0.9, 1.9, 2.9, 3.9, 5.5, 6.5, 7.5, 8.5, 9.5])
        self.assertTrue(np.all(valid))
        self.assertEqual(np.asarray(tonic.data)[4], 1.0)  # restart after NaN
        # A time gap is a hard boundary too: no windows span it, and the
        # first window after it restarts the history (ratio 1 again).
        time2 = np.r_[time[:50], time[50:] + 1.0]
        features2 = self.extract(time2, np.full(100, 10e-6))
        tonic2 = features2[TONIC_RATIO]
        self.assertEqual(list(tonic2.time), list(time2[9::10]))
        self.assertTrue(np.all(np.asarray(tonic2.params[TSP_VALID].data, dtype=bool)))
        self.assertEqual(np.asarray(tonic2.data)[5], 1.0)  # first after the gap

    def test_discard_time_is_never_processed(self):
        time = np.arange(100) / 10.0
        data = np.full(100, 10e-6)
        extract = extract_features(
            series("sub01", time, data, {TSP_DISCARD: ((2.0, 8.0),)}),
            feature_names=DEVICE_RATIO_FEATURES, batch_samples=10, shift_up=3,
            shift_down=3, history_n=8, fs_hz=10., max_gap_s=.15, min_coverage=1.)
        tonic = extract[TONIC_RATIO]
        # Excluded time is never processed: windows do not span the discard
        # (2 windows before, 2 after — the tail partial one is not reported)
        # and the first window after the discard restarts the device state.
        times = np.asarray(tonic.time, dtype=float)
        self.assertEqual(list(times), [0.9, 1.9, 8.9, 9.9])
        self.assertTrue(np.all(np.asarray(tonic.params[TSP_VALID].data, dtype=bool)))
        self.assertEqual(np.asarray(tonic.data)[2], 1.0)  # restart

    def test_segments_and_partial_windows(self):
        # 5.5 s: 5 full windows + a trailing partial one that is never reported.
        time = np.arange(55) / 10.0
        features = self.extract(time, np.full(55, 10e-6))
        self.assertEqual(len(features[TONIC_RATIO].data), 5)
        # Two segments (30 samples each): each restarts the device state, so
        # 3 + 3 full windows and the fourth window (first of segment 2) has
        # the restart ratio 1 again.
        time = np.arange(60) / 10.0
        segments = Timeseries("segment", np.r_[np.zeros(30), np.ones(30)], time)
        params = {TSP_CHANNELS: {"segment": segments}}
        features = extract_features(
            series("sub01", time, np.full(60, 10e-6), params),
            feature_names=DEVICE_RATIO_FEATURES, batch_samples=10, shift_up=3,
            shift_down=3, history_n=8, fs_hz=10., max_gap_s=.15, min_coverage=1.)
        self.assertEqual(len(features[TONIC_RATIO].data), 6)
        self.assertEqual(np.asarray(features[TONIC_RATIO].data)[3], 1.0)  # restart

    def test_dispatch_by_name_and_units(self):
        time = np.arange(20) / 10.0
        features = extract_features(series("sub01", time, np.full(20, 10e-6)),
                                    feature_names=(TONIC_RATIO,),
                                    batch_samples=10, shift_up=3, shift_down=3,
                                    history_n=8, fs_hz=10., max_gap_s=.15,
                                    min_coverage=1.)
        self.assertEqual(set(features), {TONIC_RATIO})
        self.assertEqual(feature_unit(TONIC_RATIO, {}), "×")
        self.assertEqual(feature_unit(COASTLINE_RATIO, {}), "×")
        with self.assertRaises(ValueError):
            extract_features(series("sub01", time, np.full(20, 10e-6)),
                             feature_names=(TONIC_RATIO, "phasic_peak_amplitude_S"),
                             batch_samples=10, shift_up=3, shift_down=3,
                             history_n=8, fs_hz=10., max_gap_s=.15, min_coverage=1.)


if __name__ == "__main__":
    unittest.main()
