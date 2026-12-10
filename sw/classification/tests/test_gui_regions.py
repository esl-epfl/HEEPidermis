"""Explicit GUI regions override task labels and survive the full pipeline."""

import csv
import json
from pathlib import Path
import tempfile
import unittest

import numpy as np

from sw.classification.datasets.raw_to_timeseries import gui_to_timeseries
from sw.classification.conversion.data_to_conductance_S import data_to_conductance_S
from sw.classification.features.conductance_S_to_features import conductance_S_to_features
from sw.classification.classification.features_to_classification import window_annotations
from sw.classification.classification.scoring import sample_scoring, event_scoring
from sw.classification.tests.test_scoring import prediction
from sw.classification.tools.ts_params import TSP_DISCARD, TSP_VALID


class RegionTests(unittest.TestCase):
    def recording(self, folder):
        path = Path(folder) / "regions.csv"
        columns = ["workspace_kind", "workspace_device", "workspace_value", "time_s", "vco_p_uV",
                   "vco_n_uV", "injected_current_uA", "annotation_end_s", "annotation_category"]
        with path.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, columns)
            writer.writeheader()
            writer.writerow({"workspace_kind": "metadata", "workspace_value": json.dumps({
                "configuration": {"time_alignment": {"offsets_s": {"heepidermis": 10.}}}})})
            for stamp in np.arange(0, 240, .25):
                writer.writerow({"workspace_kind": "sample", "workspace_device": "heepidermis",
                                 "time_s": stamp, "vco_p_uV": 300000, "vco_n_uV": 200000,
                                 "injected_current_uA": .5})
            for start, end, category in [(30, 100, "Positive"), (80, 130, "Positive"), (50, 60, "Discard")]:
                writer.writerow({"workspace_kind": "annotation", "time_s": start,
                                 "annotation_end_s": end, "annotation_category": category})
        return path

    def test_discard_precedence_clock_alignment_and_no_gap_interpolation(self):
        with tempfile.TemporaryDirectory(dir="/tmp/opencode") as folder:
            data, labels = gui_to_timeseries(self.recording(folder), "volunteer")
        self.assertEqual(data.time[0], 10.)
        self.assertEqual(labels.time.tolist(), [10., 30., 50., 60., 130., 250.])
        self.assertEqual(labels.data.tolist(), [0., 1., -1., 1., 0., -1.])
        self.assertEqual(data.params[TSP_DISCARD], [(50., 60.)])
        conductance = data_to_conductance_S(data)
        self.assertTrue(np.isnan(conductance.data[(data.time >= 50) & (data.time < 60)]).all())
        features = conductance_S_to_features(conductance, window_s=20., step_s=10., min_coverage=.1)
        feature = features["level_mean_S"]
        overlap = (feature.time > 50) & (feature.time - 20 < 60)
        self.assertTrue((feature.params[TSP_VALID].data[overlap] == 0).all())
        target = window_annotations(labels, feature)
        self.assertTrue((target.data[overlap] == -1).all())
        self.assertIn(0, target.data)
        self.assertIn(1, target.data)

    def test_discard_never_counts_as_false_alarm_or_scoring_duration(self):
        with tempfile.TemporaryDirectory(dir="/tmp/opencode") as folder:
            _, labels = gui_to_timeseries(self.recording(folder), "volunteer")
        output = prediction("volunteer", 10., [60.], ends=[20., 40., 60., 250.])
        sample = sample_scoring(output, labels)
        event = event_scoring(output, labels)
        self.assertEqual(sample["fp"], 0)
        self.assertEqual(event["fp"], 0)
        self.assertEqual(sample["duration_s"], 240.)
        self.assertEqual(event["duration_s"], 240.)


if __name__ == "__main__":
    unittest.main()
