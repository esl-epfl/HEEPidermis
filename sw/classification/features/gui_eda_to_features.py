"""Windowed EDA features from the measurement GUI's tonic/phasic decomposition.

The decomposition is the GUI's own: ``sw/gui/common/eda.py`` solves the
smoothness prior (I + lambda**2 D2.T D2) tonic = conductance on every
contiguous valid block and takes the phasic driver as the residual, with the
GUI's default algorithm, smoothing lambda (1.0) and peak prominence
(0.01 uS); peaks need >=0.5 s width and >=1 s separation at up to 10 Hz. Like
in the GUI, the solver runs on microsiemens; feature values are converted
back to siemens to keep the pipeline's conductance-in-S convention.

Windows follow the same conventions as ``conductance_S_to_features``
(timestamps at window ends, coverage requirement, discard exclusion), so both
extractors are interchangeable downstream (feature_matrix,
window_annotations, the plots). Unlike the Setz extractor there is no gap
interpolation: invalid samples get no decomposition output (NaN), so windows
simply lose coverage where data is missing and turn invalid below
``min_coverage``; Discard intervals and time gaps above ``max_gap_s`` are
never bridged at all.

Per window [start, end):

- ``phasic_peak_rate_per_min``: detected phasic peaks inside the window,
  counted per minute.
- ``phasic_peak_amplitude_S``: mean phasic-driver height at those peaks
  (NaN in windows without peaks).
- ``tonic_slope_S_per_s``: least-squares slope of the tonic over the window's
  valid samples.
"""

from __future__ import annotations

import numpy as np

from sw.gui.common.eda import ALGORITHMS, analyze

from ..tools.timeseries import Timeseries
from ..tools.ts_params import (
    TSP_CHANNELS, TSP_COVERAGE, TSP_DISCARD, TSP_FEATURE, TSP_MAGNITUDE,
    TSP_PEAK_COUNT, TSP_PROCESSING, TSP_SOURCE, TSP_SUBJECT, TSP_UNITS,
    TSP_VALID, TSP_WINDOW_S,
)
from .features import (
    GUI_DECOMPOSITION_FEATURES, PHASIC_PEAK_AMPLITUDE_S, PHASIC_PEAK_RATE_PER_MIN,
    TONIC_SLOPE_S_PER_S,
)

DEFAULTS = dict(max_gap_s=1., window_s=60., step_s=15., min_coverage=.9,
                smoothing=1.0, prominence_uS=0.01)

FEATURE_UNITS = {PHASIC_PEAK_RATE_PER_MIN: "peaks/min",
                 PHASIC_PEAK_AMPLITUDE_S: "S",
                 TONIC_SLOPE_S_PER_S: "S/s"}


def _settings(options):
    if set(options) - set(DEFAULTS):
        raise ValueError(f"Unknown feature options: {set(options) - set(DEFAULTS)}")
    settings = {**DEFAULTS, **options}
    if not all(np.isfinite(v) and v >= 0 for v in settings.values()):
        raise ValueError("Feature parameters must be finite and nonnegative.")
    if settings["max_gap_s"] <= 0 or settings["window_s"] <= 0 or settings["step_s"] <= 0:
        raise ValueError("max_gap_s, window_s and step_s must be positive.")
    if settings["prominence_uS"] <= 0:
        raise ValueError("prominence_uS must be positive.")
    if not 0 < settings["min_coverage"] <= 1:
        raise ValueError("min_coverage must be in (0, 1].")
    return settings


def _identity(data):
    return {key: data.params[key] for key in (TSP_SUBJECT, TSP_SOURCE) if key in data.params}


def gui_eda_decompose(data, **options):
    """Decompose conductance (S) with the GUI solver; return Timeseries components.

    Returns a dictionary with the ``tonic`` and ``phasic`` components in S on
    the recording's own sample times (NaN where the GUI decomposition has no
    output) and the detected ``peaks`` as a Timeseries of phasic heights in S
    at the peak times. Like the GUI's workspace feature rows
    (sw/gui/common/features.py), only finite samples reach the solver and the
    acquisition segments separate the analysis blocks; Discard intervals and
    time gaps larger than ``max_gap_s`` additionally become hard block
    boundaries, so no decomposition ever bridges excluded time.
    """
    p = _settings(options)
    if data.params[TSP_MAGNITUDE] != "conductance" or data.params[TSP_UNITS] != "S":
        raise ValueError("GUI decomposition requires conductance in siemens (data_to_conductance_S).")
    time = np.asarray(data.time, dtype=float)
    if len(time) < 2:
        raise ValueError("Decomposition requires at least two samples.")
    values = np.asarray(data.data, dtype=float) * 1e6   # S -> uS, the GUI's unit.
    for start, end in data.params.get(TSP_DISCARD, ()):
        values[(time >= start) & (time < end)] = np.nan   # Excluded time never reaches the solver.
    finite = np.isfinite(values)
    times_f, values_f = time[finite], values[finite]
    ids = np.zeros(len(times_f))
    segments = data.params.get(TSP_CHANNELS, {}).get("segment")
    if segments is not None:
        if not np.array_equal(segments.time, time):
            raise ValueError("Segment timestamps must match conductance timestamps.")
        ids = np.asarray(segments.data, dtype=float)[finite]
    # Hard block boundaries: each large time gap and each Discard edge inserts
    # a step into the block ids, and analyze splits wherever they change.
    ids = ids + np.cumsum(np.r_[0., (np.diff(times_f) > p["max_gap_s"]).astype(float)])
    for start, end in data.params.get(TSP_DISCARD, ()):
        for edge in (start, end):
            ids = ids + (times_f >= edge).astype(float)
    tonic_f, phasic_f, peaks_f = analyze(times_f, values_f, ids, ALGORITHMS[1],
                                         p["smoothing"], p["prominence_uS"])
    tonic = np.full(len(time), np.nan)
    phasic = np.full(len(time), np.nan)
    peaks = np.zeros(len(time), dtype=bool)
    tonic[finite], phasic[finite], peaks[finite] = tonic_f, phasic_f, peaks_f
    params = {**_identity(data),
              TSP_PROCESSING: {**p, "Decomposition": "GUI smoothness prior (sw/gui/common/eda.py)"}}
    result = {}
    for key, component in (("tonic", tonic), ("phasic", phasic)):
        ts = Timeseries(data.name, component * 1e-6, time)
        ts.params.update(params)
        ts.params[TSP_MAGNITUDE], ts.params[TSP_UNITS] = "conductance", "S"
        result[key] = ts
    ts = Timeseries(data.name, phasic[peaks] * 1e-6, time[peaks])
    ts.params.update(params)
    ts.params[TSP_MAGNITUDE], ts.params[TSP_UNITS] = "peak_height", "S"
    result["peaks"] = ts
    return result


def gui_eda_to_features(data, feature_names=None, **options):
    """Return {feature_name: Timeseries} from the GUI decomposition of data.

    feature_names selects entries of GUI_DECOMPOSITION_FEATURES (all of them
    when None); each timestamp is the window's end, and the validity,
    coverage and peak-count quality channels travel in the feature params
    exactly as in conductance_S_to_features. No labels are required.
    """
    p = _settings(options)
    selected = GUI_DECOMPOSITION_FEATURES if feature_names is None else tuple(feature_names)
    unknown = [name for name in selected if name not in GUI_DECOMPOSITION_FEATURES]
    if unknown:
        raise ValueError(f"Unknown feature names {unknown}; available: {list(GUI_DECOMPOSITION_FEATURES)}")
    decomposition = gui_eda_decompose(data, **p)
    tonic, peaks = decomposition["tonic"], decomposition["peaks"]
    time = np.asarray(data.time, dtype=float)
    dt = float(np.median(np.diff(time)))
    end = time[-1] + dt
    starts = np.arange(time[0], end - p["window_s"] + 1e-7, p["step_s"])
    times = starts + p["window_s"]
    columns = {name: [] for name in GUI_DECOMPOSITION_FEATURES}
    valid_flags, coverage, counts = [], [], []
    for start, stop in zip(starts, times):
        inside = (time >= start) & (time < stop)
        window_tonic, window_time = tonic.data[inside], tonic.time[inside]
        good = np.isfinite(window_tonic)
        fraction = good.sum() * dt / (stop - start)
        usable = (fraction >= p["min_coverage"] and
                  not any(start < b and stop > a for a, b in data.params.get(TSP_DISCARD, ())))
        in_window = (peaks.time >= start) & (peaks.time < stop)
        heights = peaks.data[in_window]
        if good.sum() >= 2:
            centered = window_time[good] - window_time[good].mean()
            slope = np.dot(centered, window_tonic[good] - window_tonic[good].mean()) / np.dot(centered, centered)
        else:
            slope = np.nan
        values = {PHASIC_PEAK_RATE_PER_MIN: len(heights) * 60. / (stop - start),
                  PHASIC_PEAK_AMPLITUDE_S: float(np.mean(heights)) if len(heights) else np.nan,
                  TONIC_SLOPE_S_PER_S: slope}
        for name in GUI_DECOMPOSITION_FEATURES:
            columns[name].append(values[name] if usable else np.nan)
        valid_flags.append(usable)
        coverage.append(min(1., fraction))
        counts.append(len(heights))
    params = {**_identity(data), TSP_WINDOW_S: p["window_s"],
              TSP_PROCESSING: {**p, "input_units": "S"}}
    for key, values, magnitude in ((TSP_VALID, valid_flags, "validity"),
                                   (TSP_COVERAGE, coverage, "coverage"),
                                   (TSP_PEAK_COUNT, counts, "peak_count")):
        ts = Timeseries(data.name, values, times)
        ts.params.update(_identity(data))
        ts.params[TSP_MAGNITUDE], ts.params[TSP_UNITS] = magnitude, "1"
        params[key] = ts
    result = {}
    for name in selected:
        ts = Timeseries(data.name, columns[name], times)
        ts.params.update(params)
        ts.params[TSP_MAGNITUDE], ts.params[TSP_UNITS], ts.params[TSP_FEATURE] = "feature", FEATURE_UNITS[name], name
        result[name] = ts
    return result
