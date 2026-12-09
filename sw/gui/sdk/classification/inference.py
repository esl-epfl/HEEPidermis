"""Pure live-inference computation for the Classification device.

Every algorithmic step is delegated to ``sw/classification`` — model loading,
unit conversion, feature extraction (whatever extractor defines the model's
features), SVM inference, plane margins and span merging — so GUI behaviour
automatically follows any change there. The functions here only adapt
interfaces: workspace series in, plain display dicts out. No Tk, no threads.

Class naming: the model's positive class (the margin-above-threshold side) is
displayed as POSITIVE, the other as NEGATIVE, whatever the training called it.
"""

from pathlib import Path
from types import SimpleNamespace

import numpy as np

ROOT = Path(__file__).resolve().parents[4]

# Workspace catalogue units the pipeline can convert to siemens, mapped to the
# TSP magnitude data_to_conductance_S expects. Voltage sources are not usable
# here: the conversion needs a time-aligned current channel the workspace
# series do not carry.
SUPPORTED_UNITS = {
    "S": "conductance", "mS": "conductance", "uS": "conductance",
    "µS": "conductance", "nS": "conductance",
    "ohm": "resistance", "kohm": "resistance", "Mohm": "resistance",
}

_MODULES = None


def classification_modules():
    """Import (and cache) the sw/classification functions the device reuses."""
    global _MODULES
    if _MODULES is None:
        if str(ROOT) not in sys_path():
            sys_path().insert(0, str(ROOT))
        from sw.classification.classification.features_to_classification import (
            classify_features, leave_one_person_out, load_model, plane_margins, save_model, train_svm)
        from sw.classification.conversion.data_to_conductance_S import (
            data_to_conductance_S, normalized_conductance)
        from sw.classification.datasets.io import load_dataset
        from sw.classification.features.extract import (
            extract_features, extraction_options, feature_unit)
        from sw.classification.features.features import (
            DEVICE_RATIO_FEATURES, FEATURE_NAMES, GUI_DECOMPOSITION_FEATURES, MIST_LINEAR_FEATURES)
        from sw.classification.plots import _merged_spans, display_transform
        from sw.classification.tools.timeseries import Timeseries
        from sw.classification.tools.ts_params import (
            TSP_ADAPTIVE_SIGMAS, TSP_ADAPTIVE_THRESHOLD, TSP_DECISION, TSP_MAGNITUDE,
            TSP_PROCESSING, TSP_SUBJECT, TSP_UNITS, TSP_VALID, TSP_WINDOW_S)
        _MODULES = SimpleNamespace(
            classify_features=classify_features, load_model=load_model,
            train_svm=train_svm, save_model=save_model, leave_one_person_out=leave_one_person_out,
            load_dataset=load_dataset,
            data_to_conductance_S=data_to_conductance_S,
            normalized_conductance=normalized_conductance,
            extract_features=extract_features, extraction_options=extraction_options,
            feature_unit=feature_unit,
            gui_features=GUI_DECOMPOSITION_FEATURES, setz_features=FEATURE_NAMES,
            device_features=DEVICE_RATIO_FEATURES,
            mist_features=MIST_LINEAR_FEATURES,
            merged_spans=_merged_spans, display_transform=display_transform,
            plane_margins=plane_margins,
            timeseries=Timeseries, tsp_magnitude=TSP_MAGNITUDE, tsp_units=TSP_UNITS,
            tsp_window=TSP_WINDOW_S, tsp_decision=TSP_DECISION,
            tsp_subject=TSP_SUBJECT, tsp_valid=TSP_VALID, tsp_processing=TSP_PROCESSING,
            tsp_adaptive_threshold=TSP_ADAPTIVE_THRESHOLD, tsp_adaptive_sigmas=TSP_ADAPTIVE_SIGMAS)
    return _MODULES


def sys_path():
    import sys
    return sys.path


def load_model(path):
    """Load and structurally validate a saved SVM model (joblib)."""
    model = classification_modules().load_model(path)
    for key in ("pipeline", "feature_names", "feature_options", "classes"):
        if key not in model:
            raise ValueError(f"Not a sw/classification SVM model: missing '{key}'.")
    if len(model["feature_names"]) < 1:
        raise ValueError("The model has no features.")
    return model


def input_timeseries(name, times, values, unit):
    """Workspace series -> conductance/resistance Timeseries in pipeline form."""
    mods = classification_modules()
    magnitude = SUPPORTED_UNITS.get(unit)
    if magnitude is None:
        raise ValueError(f"Unsupported source unit '{unit}'; "
                         f"expected one of {sorted(SUPPORTED_UNITS)}.")
    data = np.array([np.nan if value is None else float(value) for value in values], dtype=float)
    series = mods.timeseries(name, data, np.asarray(times, dtype=float))
    series.params[mods.tsp_magnitude] = magnitude
    series.params[mods.tsp_units] = unit
    return series


def positive_spans(times, raw_margins, window_s, threshold=0.):
    """Disjoint (start, end) spans of POSITIVE windows (raw margin > threshold).

    Timestamps are window ends, so each span starts one window before its
    first POSITIVE prediction; overlapping windows (window longer than step)
    are merged into unions, like the pipeline's prediction spans.
    """
    mods = classification_modules()
    positive = np.isfinite(raw_margins) & (raw_margins > threshold)
    if not positive.any():
        return []
    edges = np.diff(np.r_[False, positive, False].astype(int))
    spans = []
    for a, b in zip(np.flatnonzero(edges == 1), np.flatnonzero(edges == -1)):
        start = times[a] - window_s if window_s else times[max(a - 1, 0)]
        spans.append((max(0., float(start)), float(times[b - 1])))
    return mods.merged_spans(spans)


def _classify_and_format(mods, model, names, processing, overrides, features,
                         threshold, adaptive_window_s, adaptive_sigmas):
    """classify_features + the display dict every inference path returns."""
    # classify_features rejects feature settings that differ from the fitted
    # model; the windowing overrides are deliberate inference-time tuning, so
    # classify against a view of the model that records them.
    classify_model = (dict(model, feature_options={**processing, **overrides})
                      if overrides else model)
    prediction = mods.classify_features(classify_model, features, threshold,
                                        adaptive_window_s, adaptive_sigmas)
    window_s = float(prediction.params.get(mods.tsp_window, 0.) or 0.)
    window_times = [float(value) for value in prediction.time]
    # classify_features stores margins already shifted by the applied
    # threshold (constant, or the per-window adaptive cut); the device exposes
    # the raw margin plus the applied threshold as separate signals.
    shifted = np.asarray(prediction.params[mods.tsp_decision].data, dtype=float)
    applied = prediction.params.get(mods.tsp_adaptive_threshold)
    raw_margins = shifted + (np.asarray(applied.data, dtype=float) if applied is not None
                             else threshold)
    finite = np.isfinite(raw_margins)
    decision_values = np.where(finite, (shifted > 0).astype(float), np.nan)
    scales = {name: mods.display_transform(mods.feature_unit(name, processing)) for name in names}
    return {
        "window_times": window_times,
        "threshold": threshold,
        "features": {name: {"times": window_times,
                            "values": [np.nan if not np.isfinite(value) else float(value) * scales[name][0]
                                       for value in features[name].data],
                            "unit": scales[name][1]}
                     for name in names},
        "margin": {"times": window_times,
                   "values": [np.nan if not np.isfinite(value) else float(value)
                              for value in raw_margins]},
        "margin_threshold": {"times": window_times,
                             "values": [float(value) for value in
                                        (applied.data if applied is not None
                                         else [threshold] * len(window_times))]},
        "decision": {"times": window_times,
                     "values": [np.nan if not np.isfinite(value) else float(value)
                                for value in decision_values],
                     "spans": positive_spans(np.asarray(window_times), shifted,
                                             window_s, 0.)},
        "windows_valid": int(np.count_nonzero(finite)),
    }


def device_feature_series(series_map, names):
    """The device's own feature windows from a snapshot's series, or None.

    ``series_map`` is a device snapshot's get_series() result; when it
    carries every requested feature (the gui/iot panel publishes
    ``tonic_ratio`` and ``coastline_ratio`` per F packet), the paired
    (times, values) series are returned for compute_outputs_from_features.
    """
    out = {}
    for name in names:
        data = series_map.get(name)
        if (not data or not data.get("times")
                or len(data.get("values", ())) != len(data["times"])):
            return None
        out[name] = (data["times"], data["values"])
    return out


def compute_outputs(model, threshold, times, values, unit,
                    window_s=None, step_s=None, sample_rate_Hz=None,
                    adaptive_window_s=None, adaptive_sigmas=1.):
    """One full live inference from a source series snapshot.

    Returns a plain dict with the device's signals (display units) and the
    POSITIVE spans, or raises
    on unusable input. ``threshold`` overrides the model's stored threshold
    (inference-time operating point, as in sw/classification main.py).
    ``window_s``/``step_s``/``sample_rate_Hz``, when given, override the
    windowing the model was trained with (its stored feature options);
    overrides the extractor does not accept are ignored (the GUI-decomposition
    features, for example, always analyze at the recording's own rate).
    ``adaptive_window_s`` (seconds) enables the adaptive threshold: each
    window is POSITIVE above the mean + ``adaptive_sigmas`` std of the
    trailing window's raw margins instead of the constant ``threshold``.
    """
    mods = classification_modules()
    threshold = float(threshold)
    processing = dict(model["feature_options"])
    names = tuple(model["feature_names"])
    overrides = {"window_s": window_s, "step_s": step_s,
                 "sample_rate_Hz": sample_rate_Hz}
    overrides = {key: value for key, value in overrides.items()
                 if value is not None and key in processing}
    options = mods.extraction_options(processing, names)
    options.update(overrides)
    conductance = mods.data_to_conductance_S(input_timeseries("live", times, values, unit))
    if processing.get("input_units") == "normalized":
        conductance = mods.normalized_conductance(conductance)
    features = mods.extract_features(conductance, names, **options)
    return _classify_and_format(mods, model, names, processing, overrides, features,
                                threshold, adaptive_window_s, adaptive_sigmas)


def compute_outputs_from_features(model, threshold, feature_series,
                                  adaptive_window_s=None, adaptive_sigmas=1.):
    """Classify the device's own features (no extraction on the host).

    ``feature_series`` maps the model's feature names to (times, values)
    series straight from the device's F packets: the device computed the
    features, the GUI only runs the SVM. Windows the device reported as
    invalid (no values) become NaN and are skipped, like everywhere else.
    """
    mods = classification_modules()
    threshold = float(threshold)
    names = tuple(model["feature_names"])
    missing = [name for name in names if name not in feature_series]
    if missing:
        raise ValueError(f"Device features missing: {missing}")
    first = feature_series[names[0]]
    times = np.asarray(first[0], dtype=float)
    if not len(times):
        raise ValueError("The device has not reported any feature windows yet.")
    processing = dict(model["feature_options"])
    features = {}
    for name in names:
        feature_times, values = feature_series[name]
        if len(feature_times) != len(times) or not np.array_equal(
                np.asarray(feature_times, dtype=float), times):
            raise ValueError("The device feature windows are not time-aligned.")
        data = np.asarray(values, dtype=float)
        ts = mods.timeseries(name, data, times)
        ts.params[mods.tsp_subject] = "device"
        ts.params[mods.tsp_processing] = processing
        ts.params[mods.tsp_window] = float(processing.get("batch_samples", 0)) / float(
            processing.get("fs_hz", 1) or 1)
        valid = mods.timeseries(name, np.isfinite(data), times)
        valid.params[mods.tsp_magnitude], valid.params[mods.tsp_units] = "validity", "1"
        ts.params[mods.tsp_valid] = valid
        features[name] = ts
    return _classify_and_format(mods, model, names, processing, {}, features,
                                threshold, adaptive_window_s, adaptive_sigmas)


# ------------------------------------------------------------------ training

def feature_sets_catalogue():
    """Named training feature lists, newest/most-aligned option first."""
    mods = classification_modules()
    return (
        ("Device ratios (2) · HEEPidermis firmware features",
         ("tonic_ratio", "coastline_ratio")),
        ("GUI decomposition (3) · same solver as the Features rows",
         tuple(mods.gui_features)),
        ("MIST linear (5) · Setz et al. 2010", tuple(mods.mist_features)),
        ("Setz 2010 · all 16 statistics", tuple(mods.setz_features)),
    )


def _extractor_kind(names):
    """Which extractor a feature list selects ('device', 'gui', 'setz' or None)."""
    mods = classification_modules()
    names = set(names)
    if names <= set(mods.device_features):
        return "device"
    if names <= set(mods.gui_features):
        return "gui"
    if names <= set(mods.setz_features):
        return "setz"
    return None


def model_summary(model):
    """Multi-line description of exactly what a model was trained with.

    This is the alignment contract shown to the user: the decomposition, the
    feature vector and the windowing listed here are the same ones
    compute_outputs() applies live, because both paths run the model's stored
    feature_options through the same extractor.
    """
    names = list(model["feature_names"])
    options = dict(model.get("feature_options", {}))
    svc = model["pipeline"].named_steps.get("svc", None)
    kernel = getattr(svc, "kernel", "?")
    C = getattr(svc, "C", "?")
    classes = " / ".join(str(label) for label in model.get("classes", {}).values())
    lines = [f"{kernel} SVM (C {C}) · threshold {float(model.get('decision_threshold', 0.) or 0.):g} · "
             f"classes: {classes} · trained on {len(model.get('subjects', []))} subject(s)"]
    lines.append(f"Features ({len(names)}): {', '.join(names)}")
    kind = None
    try:
        kind = _extractor_kind(names)
    except Exception:
        pass
    if kind == "device":
        lines.append("Features computed by the HEEPidermis device itself (processing level 2); "
                     "the host mirrors its firmware code only when the device sends raw samples")
    elif kind == "gui":
        lines.append(f"Decomposition: GUI smoothness prior, λ {options.get('smoothing', '?')} · "
                     f"peak prominence {options.get('prominence_uS', '?')} µS "
                     "(identical to the workspace Features rows)")
    elif kind == "setz":
        lines.append("Extraction: Setz 2010 pipeline decomposition "
                     "(4 Hz resample, 5 Hz low-pass, 0.05 Hz high-pass)")
    if kind == "device":
        lines.append(f"Windows: device batches of {options.get('batch_samples', '?')} samples "
                     f"({float(options.get('batch_samples', 0)) / float(options.get('fs_hz', 1)):.1f} s)"
                     f" · history {options.get('history_n', '?')} windows · SES shifts "
                     f"{options.get('shift_up', '?')}/{options.get('shift_down', '?')}")
    else:
        windowing = (f"Windows: {options.get('window_s', '?')} s every {options.get('step_s', '?')} s"
                     + (f" · min coverage {options.get('min_coverage'):.0%}"
                        if isinstance(options.get('min_coverage'), (int, float)) else "")
                     + (f" · max gap {options.get('max_gap_s')} s"
                        if "max_gap_s" in options else "")
                     + (f" · input {options.get('input_units', 'S')}"
                        if options.get("input_units") not in (None, "S") else ""))
        lines.append(windowing)
    return "\n".join(lines)


def train_model(dataset_dir, feature_names, extraction, kernel="linear", C=1.,
                threshold=0., normalized=False, model_path=None, progress=None):
    """Fit an SVM on a prepared dataset folder; returns (model, lopo_metrics).

    ``extraction`` holds every GUI-side knob (window/step/coverage/max gap/
    λ/prominence); ``extraction_options`` keeps only the ones the chosen
    extractor accepts, so one field set serves both extractors. With the
    GUI-decomposition feature list this runs the exact smoothness-prior
    decomposition the workspace Features rows show. ``normalized`` (Setz
    extractor only, as in main.py NORMALIZATION) normalizes each recording's
    conductance before extraction. ``lopo_metrics`` is the
    leave-one-person-out evaluation of the same configuration, or
    {"error": ...} when the dataset cannot support it (fewer than two
    subjects, single-class folds).
    """
    mods = classification_modules()

    def tell(message):
        if progress is not None:
            progress(message)

    names = tuple(feature_names)
    tell(f"Loading dataset {dataset_dir} …")
    recordings, annotations = mods.load_dataset(str(dataset_dir))
    if not recordings:
        raise ValueError(f"No recordings found in {dataset_dir}")
    options = mods.extraction_options(dict(extraction), names)
    if normalized:
        if _extractor_kind(names) == "gui":
            tell("Note: normalization applies to the Setz extractor only; "
                 "GUI decomposition features always run on conductance in S.")
            normalized = False
    tell(f"Extracting {len(names)} feature(s) from {len(recordings)} recording(s) "
         f"({', '.join(f'{key}={value}' for key, value in sorted(options.items()))}) …")
    feature_sets = {}
    for index, (name, ts) in enumerate(sorted(recordings.items()), 1):
        data = mods.data_to_conductance_S(ts)
        if normalized:
            data = mods.normalized_conductance(data)
        feature_sets[name] = mods.extract_features(data, names, **options)
        tell(f"  extracted {name} ({index}/{len(recordings)})")
    tell("Training SVM …")
    model = mods.train_svm(feature_sets, annotations, feature_names=names,
                           kernel=kernel, C=float(C), decision_threshold=float(threshold))
    tell("Leave-one-person-out evaluation …")
    try:
        lopo = mods.leave_one_person_out(feature_sets, annotations, feature_names=names,
                                         kernel=kernel, C=float(C),
                                         decision_threshold=float(threshold))
    except Exception as error:
        lopo = {"error": str(error)}
    if model_path is not None:
        mods.save_model(model, model_path)
        tell(f"Model saved to {model_path}")
    return model, lopo
