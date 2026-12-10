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

# The firmware's inference level (IOT_PROCESSING_LEVEL 4) compiles this
# header. It is written from the model whose configuration is listed here:
# the device must run with the same batch size, shifts and history.
FIRMWARE_MODEL = "device_ratios_30s.joblib"
FIRMWARE_HEADER = REPO / "sw" / "applications" / "gui" / "iot" / "svm_model.h"
# Feature values above this (in thousandths, i.e. 1000x the previous mean)
# are clamped by the firmware before the dot product, which bounds the
# 64-bit accumulator (see export_firmware_header).
FEATURE_MAX_MILLI = 1_000_000


def linear_boundary(model):
    """The fitted linear SVM as margin = offset + sum(weight_i * x_i).

    x_i are the raw features in × (1 = unchanged). The pipeline is
    imputer -> StandardScaler -> linear SVC; the imputer never acts on valid
    device windows, and the scaler folds into the weights:
        w·((x - mean)/scale) + b = sum(w_i/scale_i * x_i) + (b - sum(w_i*mean_i/scale_i)).
    The model's decision_threshold is subtracted from the offset, so
    margin > 0 means the positive class (classes_[1]).
    """
    pipeline = model["pipeline"]
    svc = pipeline.named_steps["svc"]
    if svc.kernel != "linear":
        raise ValueError("Only linear SVMs can be exported to the firmware.")
    scaler = pipeline.named_steps["standardscaler"]
    weights = svc.coef_[0] / scaler.scale_
    offset = svc.intercept_[0] - np.sum(svc.coef_[0] * scaler.mean_ / scaler.scale_)
    return weights, offset - model["decision_threshold"]


def export_firmware_header(model, options, path=FIRMWARE_HEADER):
    """Write the decision boundary as fixed-point C constants.

    The firmware receives the features in thousandths (x_milli = 1000 x), so
    margin = offset + sum(weight_i / 1000 * x_milli_i). Everything is scaled
    by 2^SHIFT and rounded to integers: SHIFT is the largest value that keeps
    every |weight_i/1000 * 2^SHIFT| * FEATURE_MAX_MILLI and the offset below
    2^60, so the int64 sum of the products cannot overflow. Only the sign of
    the margin is used, so the scale itself does not matter.
    """
    weights, offset = linear_boundary(model)
    weights_milli = weights / 1000.0
    largest = max(np.max(np.abs(weights_milli)) * FEATURE_MAX_MILLI, abs(offset), 1e-30)
    shift = min(40, int(np.floor(np.log2(2.0 ** 60 / largest))))
    # Keep the weights within int32 (the bias may use the full int64).
    shift = min(shift, int(np.floor(np.log2((2.0 ** 31 - 1) / max(np.max(np.abs(weights_milli)), 1e-30)))))
    coef = [int(round(w * 2.0 ** shift)) for w in weights_milli]
    bias = int(round(offset * 2.0 ** shift))
    positive = model["pipeline"].classes_[1]
    # Euclidean distance in the raw ratio plane (1 = unchanged), not in
    # standardized coordinates. Accumulate nano-units, report thousandths.
    norm = np.linalg.norm(weights)
    if not np.isfinite(norm) or norm == 0:
        raise ValueError("Cannot export distance for a zero/nonfinite normal.")
    distance_coef = np.rint(weights / norm * 1e6).astype(np.int64)
    distance_bias = int(round(offset / norm * 1e9))
    if abs(distance_bias) + sum(abs(int(w)) * FEATURE_MAX_MILLI for w in distance_coef) >= 2**63:
        raise ValueError("Distance accumulator would overflow int64.")
    if (abs(distance_bias) + sum(abs(int(w)) * FEATURE_MAX_MILLI for w in distance_coef)) // 1000000 > 2147483647:
        raise ValueError("Distance result would overflow int32.")
    names = model["feature_names"]
    text = f"""// Generated by sw/classification/tools/train_device_ratios.py; do not edit.
//
// Linear SVM decision boundary for the gui/iot inference level
// (IOT_PROCESSING_LEVEL 4), trained on the device's own features:
//   margin = IOT_SVM_BIAS + IOT_SVM_W_TONIC * tonic_ratio_milli
//                         + IOT_SVM_W_COAST * coast_ratio_milli
// in units of 2^-{shift}. margin > 0 -> class 1 ("{positive}"), else 0.
// Features are clamped to IOT_SVM_FEATURE_MAX_MILLI first, so the int64 sum
// cannot overflow.
//
// Floating-point boundary (features in x, 1 = unchanged):
//   margin = {offset:.9g} + {weights[0]:.9g} * {names[0]} + {weights[1]:.9g} * {names[1]}
// (decision threshold {model['decision_threshold']:g} already included)
//
// Trained with: batch_samples={options['batch_samples']}, fs_hz={options['fs_hz']:g},
// shift_up={options['shift_up']}, shift_down={options['shift_down']}, history_n={options['history_n']}.
// The device must run with the same settings for the boundary to be valid.

#ifndef SVM_MODEL_H_
#define SVM_MODEL_H_

#define IOT_SVM_SHIFT {shift}
#define IOT_SVM_BIAS ({bias}LL)
#define IOT_SVM_W_TONIC ({coef[0]})
#define IOT_SVM_W_COAST ({coef[1]})
#define IOT_SVM_FEATURE_MAX_MILLI {FEATURE_MAX_MILLI}U

// Signed geometric distance: (bias + weights * ratio_milli) / 1000000
// gives thousandths of a ratio unit. Positive = stress side.
#define IOT_SVM_DISTANCE_BIAS ({distance_bias}LL)
#define IOT_SVM_DISTANCE_W_TONIC ({distance_coef[0]})
#define IOT_SVM_DISTANCE_W_COAST ({distance_coef[1]})

// Training configuration (informative).
#define IOT_SVM_TRAINED_BATCH_SAMPLES {options['batch_samples']}
#define IOT_SVM_TRAINED_SHIFT_UP {options['shift_up']}
#define IOT_SVM_TRAINED_SHIFT_DOWN {options['shift_down']}
#define IOT_SVM_TRAINED_HISTORY_N {options['history_n']}

#endif // SVM_MODEL_H_
"""
    Path(path).write_text(text)
    return coef, bias, shift


def firmware_predictions(coef, bias, tonic_milli, coast_milli):
    """Python copy of the firmware's integer decision (for checking the export)."""
    t = np.minimum(np.asarray(tonic_milli, dtype=object), FEATURE_MAX_MILLI)
    c = np.minimum(np.asarray(coast_milli, dtype=object), FEATURE_MAX_MILLI)
    return np.array([int(bias + coef[0] * a + coef[1] * b > 0) for a, b in zip(t, c)])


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

        if model_name == FIRMWARE_MODEL:
            coef, bias, shift = export_firmware_header(model, options)
            print(f"Wrote {FIRMWARE_HEADER} (shift {shift})")
            # The integer decision must match the model on every training
            # window (the device reports the features in thousandths).
            x = np.vstack([np.column_stack([features[name].data for name in FEATURE_NAMES])
                           for features in feature_sets.values()])
            x = x[np.isfinite(x).all(axis=1)]
            milli = np.rint(x * 1000).astype(np.int64)
            reference = (model["pipeline"].decision_function(x)
                         > model["decision_threshold"]).astype(int)
            fixed = firmware_predictions(coef, bias, milli[:, 0], milli[:, 1])
            print(f"Firmware integer decision agrees with the model on "
                  f"{np.mean(fixed == reference):.2%} of {len(x)} training windows")


if __name__ == "__main__":
    main()
