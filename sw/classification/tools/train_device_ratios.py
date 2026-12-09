#!/usr/bin/env python3
"""Train the classifier on the HEEPidermis device's own features.

The device is authoritative: the training features come from running the
firmware's processing code (decompose.c + features.c, host-compiled by
device_ratios_to_features) over the recordings, exactly as the device computes
them live at processing level 2. Model: linear SVM on (tonic_ratio,
coastline_ratio), so the workspace feature map can draw its decision boundary.

LOPO over the training subjects (sub01-05) selects/validates; the held-out
test subjects (sub06/07/09) are evaluated once with the final model.

Run from the repo root:
    python sw/classification/tools/train_device_ratios.py
"""

from __future__ import annotations

import json
from pathlib import Path
import sys

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "sw"))

import numpy as np

from sw.classification.classification.features_to_classification import (
    classify_features, decision_threshold_sweep, leave_one_person_out, save_model,
    train_svm, window_annotations)
from sw.classification.conversion.data_to_conductance_S import data_to_conductance_S
from sw.classification.datasets.io import load_dataset
from sw.classification.features.device_features import device_ratios_to_features
from sw.classification.tools.ts_params import TSP_CLASSES, TSP_WINDOW_S

# The device's configurations, both worth a model: 10-sample batches (1 s at
# 10 Hz) match iot_config.h as committed (the testing setup), 300-sample
# batches (30 s) are the production protocol the device moves to for real
# recordings. Every window is used: the device reports each batch regardless
# of coverage, and the excluded-time rules already restart its state.
CONFIGS = (
    ("device_ratios.joblib", dict(batch_samples=10, shift_up=3, shift_down=3,
                                  history_n=8, fs_hz=10., max_gap_s=.15,
                                  min_coverage=1.)),
    ("device_ratios_30s.joblib", dict(batch_samples=300, shift_up=3, shift_down=3,
                                      history_n=8, fs_hz=10., max_gap_s=.15,
                                      min_coverage=1.)),
)
FEATURE_NAMES = ("tonic_ratio", "coastline_ratio")

TRAIN_DIR = REPO / "sw" / "classification" / "datasets" / "training"
TEST_DIR = REPO / "sw" / "classification" / "datasets" / "test"
MODEL_DIR = REPO / "sw" / "classification" / "models"


def extract(directory, options):
    feature_sets, annotations = load_dataset_extract(directory, options)
    for name, features in sorted(feature_sets.items()):
        windows = len(features[FEATURE_NAMES[0]].time)
        print(f"  {name}: {windows} device windows "
              f"({options['batch_samples'] / options['fs_hz']:g} s each)")
    return feature_sets, annotations


def evaluate(model, directory, options, label):
    """Score the saved model on a dataset folder (annotations are sparse steps)."""
    feature_sets, annotations = load_dataset_extract(directory, options)
    per_subject = {}
    total = correct = 0
    for name in sorted(feature_sets):
        prediction = classify_features(model, feature_sets[name], model["decision_threshold"])
        # Annotations are sparse step events: score each window against the
        # class holding at its timestamp, like the pipeline's evaluate_test.
        target = window_annotations(annotations[name], prediction)
        selected = (target.data >= 0) & np.isfinite(prediction.data)
        truth = [target.params[TSP_CLASSES][int(v)] for v in target.data[selected]]
        predicted = [prediction.params[TSP_CLASSES][int(v)] for v in prediction.data[selected]]
        hit = sum(t == p for t, p in zip(truth, predicted))
        total += len(truth)
        correct += hit
        per_subject[name] = dict(windows=len(truth),
                                 accuracy=round(hit / max(1, len(truth)), 3))
    print(f"{label}: {correct}/{total} windows correct "
          f"({correct / max(1, total):.1%}) {per_subject}")
    return per_subject


def load_dataset_extract(directory, options):
    """Recordings + annotations with device features extracted once.

    The dataset recordings are raw acquisition voltage (µV) with a paired
    current channel; data_to_conductance_S applies the device's constant-
    current conversion G = I / (V - offset), then the firmware mirror runs on
    the resulting siemens series — the same chain compute_outputs applies live.
    """
    recordings, annotations = load_dataset(directory)
    feature_sets = {name: device_ratios_to_features(
                        data_to_conductance_S(ts), **options)
                    for name, ts in recordings.items()}
    return feature_sets, annotations


def main():
    for model_name, options in CONFIGS:
        label = (f"{options['batch_samples']}-sample batches "
                 f"({options['batch_samples'] / options['fs_hz']:g} s windows)")
        print(f"\n=== {label} ===")
        print("Extracting device features from the training subjects...")
        feature_sets, annotations = extract(TRAIN_DIR, options)

        print("LOPO (training subjects, linear SVM):")
        lopo = leave_one_person_out(feature_sets, annotations, feature_names=FEATURE_NAMES,
                                    kernel="linear", C=1., decision_threshold=0.)
        print(json.dumps(lopo, indent=2, default=float))

        print("Decision-threshold sweep (LOPO balanced accuracy):")
        sweep = decision_threshold_sweep(feature_sets, annotations, feature_names=FEATURE_NAMES,
                                         thresholds=(0., .5, 1., 1.5, 2.),
                                         kernel="linear", C=1.)
        for threshold, metrics in sweep.items():
            print(f"  threshold {threshold:g}: balanced accuracy "
                  f"{metrics.get('balanced_accuracy', float('nan')):.3f}")

        print("Fitting the final model on all training subjects...")
        model = train_svm(feature_sets, annotations, feature_names=FEATURE_NAMES,
                          kernel="linear", C=1., decision_threshold=0.)
        model_path = MODEL_DIR / model_name
        save_model(model, model_path)
        print(f"Saved {model_path}")

        print("Held-out test subjects (evaluated once):")
        evaluate(model, TEST_DIR, options, "test")


if __name__ == "__main__":
    main()
