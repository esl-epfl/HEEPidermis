"""HEEPidermis device features: the firmware's own processing, on the host.

The gui/iot firmware (sw/applications/gui/iot) decomposes the conductance
stream with a dual-rate exponential moving mean (simple exponential
smoothing, Q16 fixed point) and computes, per window — one DMA batch of
``batch_samples`` samples — the two classifier features:

- ``tonic_ratio``: the tonic at the window's end divided by the mean of the
  previous N windows' tonics (thousandths on the wire, × here; 1 = unchanged);
- ``coastline_ratio``: the same for the coastline, the window's sum of
  |g[i] - g[i-1]| in nS.

The device is authoritative: instead of re-implementing the algorithm in
Python, the actual C (decompose.c + features.c) is compiled once on the host
and driven through ctypes, so training and offline analysis produce
bit-exact the values the device computes live.

Windows follow the device's rules: fixed non-overlapping batches, timestamps
at the batch's last sample (the firmware reports the capture end), a history
that restarts whenever the processing settings change or a window is invalid.
On a host recording the same restarts apply at NaN samples (excluded time,
which belongs to no window at all), acquisition-segment changes and time gaps
larger than ``max_gap_s`` — the live device either receives those samples or
reports an invalid batch, which restarts it too. A trailing partial window is
never reported (the device always sends full batches).
"""

from __future__ import annotations

import ctypes
import hashlib
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

import numpy as np

from ..tools.timeseries import Timeseries
from ..tools.ts_params import (
    TSP_CHANNELS, TSP_COVERAGE, TSP_DISCARD, TSP_FEATURE, TSP_MAGNITUDE,
    TSP_PROCESSING, TSP_SUBJECT, TSP_UNITS, TSP_VALID, TSP_WINDOW_S,
)
from .features import COASTLINE_RATIO, DEVICE_RATIO_FEATURES, TONIC_RATIO

# Same values as the firmware's iot_config.h defaults; every one of them is
# also a run-time symbol on the device, so a model records the configuration
# it was trained with and the live device must match (the X packet announces
# it). batch_samples is the device's IOT_REPORT_SAMPLES: windows of 10
# samples at 10 Hz (1 s) while testing, 300 (30 s) for the real protocol.
DEFAULTS = dict(batch_samples=10., shift_up=3, shift_down=3, history_n=8,
                fs_hz=10., max_gap_s=.15, min_coverage=1.)

FEATURE_UNITS = {TONIC_RATIO: "×", COASTLINE_RATIO: "×"}

# Host compilation of the firmware sources (relative to sw/).
IOT_DIR = Path(__file__).resolve().parents[2] / "applications" / "gui" / "iot"
LIBRARY_SOURCES = ("decompose.c", "decompose.h", "features.c", "features.h", "div64.h")


def _settings(options):
    if set(options) - set(DEFAULTS):
        raise ValueError(f"Unknown feature options: {set(options) - set(DEFAULTS)}")
    settings = {**DEFAULTS, **options}
    if not all(np.isfinite(value) and value >= 0 for value in settings.values()):
        raise ValueError("Feature parameters must be finite and nonnegative.")
    if not 1 <= settings["batch_samples"] <= 300 or settings["batch_samples"] % 1:
        raise ValueError("batch_samples must be a whole number of samples in 1..300.")
    if not 0 <= settings["shift_up"] <= 15 or not 0 <= settings["shift_down"] <= 15:
        raise ValueError("The tonic windows must be 2^shift with shift in 0..15.")
    if not 1 <= settings["history_n"] <= 8:
        raise ValueError("history_n must be in 1..8.")
    if settings["fs_hz"] <= 0:
        raise ValueError("fs_hz must be positive.")
    if settings["max_gap_s"] <= 0:
        raise ValueError("max_gap_s must be positive.")
    if not 0 < settings["min_coverage"] <= 1:
        raise ValueError("min_coverage must be in (0, 1].")
    return {key: int(value) if key in ("batch_samples", "shift_up", "shift_down", "history_n")
            else value for key, value in settings.items()}


def _identity(data):
    return {key: data.params[key] for key in (TSP_SUBJECT,) if key in data.params}


def _source_hash():
    sha = hashlib.sha256()
    for name in LIBRARY_SOURCES:
        sha.update((IOT_DIR / name).read_bytes())
    return sha.hexdigest()[:16]


def _patched_config():
    """The repository iot_config.h with level 2 pinned (features enabled).

    The decomposition/feature code is identical at every level; the pin only
    enables the compile-time feature block. The run-time settings (shifts,
    history) stay symbols and are set per extraction.
    """
    config = (IOT_DIR / "iot_config.h").read_text()
    config, count = re.subn(r"#define IOT_PROCESSING_LEVEL \d+",
                            "#define IOT_PROCESSING_LEVEL 2", config)
    assert count == 1, "IOT_PROCESSING_LEVEL define not found"
    return config


_LIBRARY = None


def device_library():
    """The compiled firmware processing as a ctypes shared library.

    Compiled once per process (and cached on disk by source hash); requires
    a host GCC, like the firmware's host tests.
    """
    global _LIBRARY
    if _LIBRARY is not None:
        return _LIBRARY
    if shutil.which("gcc") is None:
        raise RuntimeError("host GCC is required to run the device feature code.")
    digest = _source_hash()
    directory = Path(tempfile.gettempdir()) / f"heepidermis-device-{digest}"
    library = directory / "processing.so"
    if not library.is_file():
        directory.mkdir(parents=True, exist_ok=True)
        for name in LIBRARY_SOURCES:
            shutil.copy(IOT_DIR / name, directory / name)
        (directory / "iot_config.h").write_text(_patched_config())
        subprocess.run(["gcc", "-O2", "-shared", "-fPIC",
                        str(directory / "decompose.c"), str(directory / "features.c"),
                        "-o", str(library)], check=True, capture_output=True)
    lib = ctypes.CDLL(str(library))
    u16p = ctypes.POINTER(ctypes.c_uint16)
    lib.iot_decompose.argtypes = [u16p, ctypes.c_uint32]
    lib.iot_extract_features.argtypes = [u16p, ctypes.c_uint32]
    lib.iot_decomposition_tonic.restype = u16p
    lib.iot_decomposition_peak_indices.restype = ctypes.POINTER(ctypes.c_int32)
    _LIBRARY = lib
    return lib


class _DeviceFeatures(ctypes.Structure):
    """The firmware's iot_features struct (see features.h)."""
    _fields_ = [("status", ctypes.c_uint32),
                ("tonic_ratio_milli", ctypes.c_uint32),
                ("coast_ratio_milli", ctypes.c_uint32),
                ("tonic_ns", ctypes.c_uint32),
                ("coast_ns", ctypes.c_uint32)]


class DeviceFeatures:
    """One device pipeline instance: settings, then windows fed one by one.

    Mirrors the firmware's batch loop exactly: set the requested symbols and
    apply them (which restarts the feature history), then per window call
    run() with the window's conductance samples in nS (or run_invalid() for
    an invalid batch — both restart the tonic and the history, like the
    device after a bad acquisition).
    """

    def __init__(self, settings):
        self.lib = device_library()
        self._features = _DeviceFeatures.in_dll(self.lib, "iot_features")
        symbols = {"ses_shift_up": settings["shift_up"], "ses_shift_down": settings["shift_down"],
                   "history_n": settings["history_n"]}
        for name, value in symbols.items():
            setattr(self.lib, "iot_requested_" + name, value)
        self.lib.iot_feature_settings_apply()
        self._buffer = (ctypes.c_uint16 * settings["batch_samples"])()

    def run(self, samples_ns):
        """Process one window; returns (status, tonic_ratio_milli, coast_ratio_milli)."""
        count = len(samples_ns)
        if count:
            self._buffer[:count] = samples_ns
        pointer = self._buffer if count else None
        self.lib.iot_decompose(pointer, count)
        self.lib.iot_extract_features(pointer, count)
        features = self._features
        return features.status, features.tonic_ratio_milli, features.coast_ratio_milli

    def run_invalid(self):
        """An invalid batch: nothing is processed, the state restarts."""
        return self.run([])


def device_ratios_to_features(data, feature_names=None, **options):
    """Return {feature_name: Timeseries} from the device pipeline on *data*.

    *data* is the conductance Timeseries in siemens (data_to_conductance_S);
    the samples are converted to the device's uint16 nS. Windows are the
    device's fixed batches of consecutive valid samples; every timestamp is
    its window's last sample. Excluded samples (NaN, Discard) belong to no
    window, and a segment change or time gap starts a new block: the device
    state restarts there, exactly like the firmware after an invalid batch.
    """
    p = _settings(options)
    selected = DEVICE_RATIO_FEATURES if feature_names is None else tuple(feature_names)
    unknown = [name for name in selected if name not in DEVICE_RATIO_FEATURES]
    if unknown:
        raise ValueError(f"Unknown feature names {unknown}; available: {list(DEVICE_RATIO_FEATURES)}")
    if data.params[TSP_MAGNITUDE] != "conductance" or data.params[TSP_UNITS] != "S":
        raise ValueError("Device features require conductance in siemens (data_to_conductance_S).")
    time = np.asarray(data.time, dtype=float)
    if len(time) < 2:
        raise ValueError("Device features require at least two samples.")
    # The device converts to uint16 nS with saturation; large host values
    # would wrap otherwise.
    values = np.clip(np.rint(np.asarray(data.data, dtype=float) * 1e9), 0, 65535)
    values[np.asarray(data.data, dtype=float) != np.asarray(data.data, dtype=float)] = np.nan
    for start, end in data.params.get(TSP_DISCARD, ()):
        values[(time >= start) & (time < end)] = np.nan
    segments = data.params.get(TSP_CHANNELS, {}).get("segment")
    ids = np.zeros(len(time))
    if segments is not None:
        if not np.array_equal(segments.time, time):
            raise ValueError("Segment timestamps must match conductance timestamps.")
        ids = np.asarray(segments.data, dtype=float)
    # Excluded samples (NaN, Discard) belong to no window at all; a segment
    # change or time gap at index i starts a new block with sample i in it.
    # Both restart the device state (see the module docstring).
    excluded = ~np.isfinite(values)
    for start, end in data.params.get(TSP_DISCARD, ()):
        excluded |= (time >= start) & (time < end)
    restart = np.zeros(len(time), dtype=bool)
    if segments is not None:
        restart |= ids != np.r_[ids[0], ids[:-1]]
    restart[1:] |= np.diff(time) > p["max_gap_s"]

    n = p["batch_samples"]
    pipeline = DeviceFeatures(p)
    times, columns = [], {name: [] for name in DEVICE_RATIO_FEATURES}
    valid_flags, coverage = [], []
    block_start = None
    for index in range(len(time)):
        if excluded[index]:
            block_start = None
            continue
        if block_start is None or restart[index]:
            block_start = index
        offset = index - block_start
        if (offset + 1) % n:
            continue  # not at a full window's end within this block yet
        first = index + 1 - n
        chunk = values[first:index + 1]
        fraction = float(np.isfinite(chunk).mean())
        if fraction >= p["min_coverage"] and np.isfinite(chunk).all():
            status, tonic_milli, coast_milli = pipeline.run(chunk.astype(np.uint16))
            usable = status == 0
        else:
            usable = False
            pipeline.run_invalid()
        times.append(time[index])
        columns[TONIC_RATIO].append(tonic_milli / 1000.0 if usable else np.nan)
        columns[COASTLINE_RATIO].append(coast_milli / 1000.0 if usable else np.nan)
        valid_flags.append(usable)
        coverage.append(fraction)
    params = {**_identity(data), TSP_WINDOW_S: n / p["fs_hz"],
              TSP_PROCESSING: {**p, "input_units": "S",
                               "Decomposition": "HEEPidermis firmware "
                                                "(sw/applications/gui/iot, host-compiled)"}}
    for key, flags, magnitude in ((TSP_VALID, valid_flags, "validity"),
                                  (TSP_COVERAGE, coverage, "coverage")):
        ts = Timeseries(data.name, flags, times)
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
