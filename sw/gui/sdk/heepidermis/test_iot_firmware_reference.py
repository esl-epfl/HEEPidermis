"""Independent Python reference for the IoT decomposition and features C code.

The C code (decompose.c + features.c, level 2 with the tonic stored) is built
as a shared library and fed long random conductance streams split into random
batches, with random tonic windows, peak thresholds and occasional invalid
batches. It must match, exactly:
  - a Python model of the documented algorithm (Q16 exponential smoothing
    with rise/fall shifts, valley/peak detector with hysteresis), and, within
    1 nS, a floating-point exponential moving mean (independent of the Q16
    fixed point).
"""
import ctypes
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import numpy as np

from .test_iot_firmware import IOT_DIR, patched_config


class Features(ctypes.Structure):
    _fields_ = [("status", ctypes.c_uint32), ("peak_count", ctypes.c_uint32),
                ("amplitude_sum", ctypes.c_uint32), ("tonic_delta", ctypes.c_int32)]


class Reference:
    """Plain-integer model of the documented gui/iot processing."""

    def __init__(self):
        self.tonic_q16 = None  # None = restart at the next sample
        self.tracking = False
        self.rising = False
        self.valley = self.peak = 0
        self.peak_at = 0  # index of the followed maximum, relative to this batch

    def batch(self, x, up, down, delta):
        """Return (tonic list, peak_count, amplitude_sum, tonic_delta, peak indices)."""
        if self.tonic_q16 is None:
            self.tonic_q16 = int(x[0]) << 16
        before = (self.tonic_q16 + 0x8000) >> 16
        tonic, count, total, indices = [], 0, 0, []
        for position, value in enumerate(x):
            signal = int(value) << 16
            if signal > self.tonic_q16:
                self.tonic_q16 += (signal - self.tonic_q16) >> up
            else:
                self.tonic_q16 -= (self.tonic_q16 - signal) >> down
            tonic.append((self.tonic_q16 + 0x8000) >> 16)
            phasic = int(value) - tonic[-1]
            if not self.tracking:
                self.valley, self.rising, self.tracking = phasic, False, True
            elif not self.rising:
                if phasic < self.valley:
                    self.valley = phasic
                elif phasic - self.valley >= delta:
                    self.rising, self.peak, self.peak_at = True, phasic, position
            elif phasic > self.peak:
                self.peak, self.peak_at = phasic, position
            elif self.peak - phasic >= delta:
                count += 1
                total += self.peak - self.valley
                indices.append(self.peak_at)
                self.rising, self.valley = False, phasic
        if self.rising:
            self.peak_at -= len(x)  # still rising: re-base on the next batch
        return tonic, count, total, tonic[-1] - before, indices

    def invalid(self):
        self.tonic_q16 = None
        self.tracking = False


def float_ema(x, up, down, start):
    """Floating-point exponential moving mean with rise/fall weights."""
    tonic, out = float(start), []
    for value in x:
        weight = 2.0 ** -(up if value > tonic else down)
        tonic += (value - tonic) * weight
        out.append(tonic)
    return np.array(out)


@unittest.skipUnless(shutil.which("gcc"), "host GCC required")
class IoTReferenceTests(unittest.TestCase):
    def test_smoothing_and_peaks_against_reference(self):
        with tempfile.TemporaryDirectory(prefix="iot-reference-", dir="/tmp/opencode") as d:
            directory = Path(d)
            for name in ("decompose.c", "decompose.h", "features.c", "features.h"):
                shutil.copy(IOT_DIR / name, directory / name)
            (directory / "iot_config.h").write_text(patched_config(2, debug=1))
            lib = directory / "processing.so"
            subprocess.run(["gcc", "-O2", "-shared", "-fPIC", "-fsanitize=undefined",
                            "-fno-sanitize-recover=all", str(directory / "decompose.c"),
                            str(directory / "features.c"), "-o", str(lib)],
                           check=True, capture_output=True)
            fw = ctypes.CDLL(str(lib))
            u16p = ctypes.POINTER(ctypes.c_uint16)
            fw.iot_decompose.argtypes = [u16p, ctypes.c_uint32]
            fw.iot_extract_features.argtypes = [ctypes.c_uint32]
            fw.iot_decomposition_tonic.restype = u16p
            fw.iot_feature_peak_indices.restype = ctypes.POINTER(ctypes.c_int32)
            peaks_seen = straddling = 0
            up_symbol = ctypes.c_uint32.in_dll(fw, "iot_requested_ses_shift_up")
            down_symbol = ctypes.c_uint32.in_dll(fw, "iot_requested_ses_shift_down")
            delta_symbol = ctypes.c_uint32.in_dll(fw, "iot_requested_peak_delta_ns")
            result = Features.in_dll(fw, "iot_features")
            rng = np.random.RandomState(2026)
            reference = Reference()
            batches = worst = 0
            restart_tonic = None  # float model state; like the C state it
            # carries over between streams and only restarts after an invalid batch
            for stream in range(40):
                up, down = int(rng.randint(0, 16)), int(rng.randint(0, 16))
                delta = int(rng.choice([1, 5, 20, 200]))
                # Same path as a GUI request: write the symbols, then commit.
                up_symbol.value, down_symbol.value, delta_symbol.value = up, down, delta
                fw.iot_feature_settings_apply()
                # Slow baseline + random SCR-like bumps + noise, uint16 nS.
                n_total = int(rng.randint(50, 1500))
                t = np.arange(n_total)
                signal = 8000 + 3000 * np.sin(t / rng.uniform(50, 400))
                for start in rng.randint(0, n_total, size=rng.randint(0, 12)):
                    signal += rng.uniform(20, 2000) * np.exp(-np.clip(t - start, 0, None) / 20.0) * (t >= start)
                signal += rng.normal(0, rng.choice([0.5, 5, 50]), n_total)
                x_all = np.clip(np.round(signal), 0, 65535).astype(np.uint16)
                if stream % 7 == 3:  # extremes
                    x_all = rng.choice(np.array([0, 65535], dtype=np.uint16), n_total)
                position = 0
                while position < n_total:
                    n = int(min(rng.randint(1, 301), n_total - position))
                    x = np.ascontiguousarray(x_all[position:position + n])
                    position += n
                    if rng.rand() < 0.05:  # invalid batch: nothing processed
                        fw.iot_decompose(x.ctypes.data_as(u16p), 0)
                        fw.iot_extract_features(0)
                        reference.invalid()
                        self.assertEqual(result.status, 3)
                        restart_tonic = None
                        continue
                    with self.subTest(stream=stream, position=position):
                        if restart_tonic is None:
                            restart_tonic = float(x[0])
                        fw.iot_decompose(x.ctypes.data_as(u16p), n)
                        fw.iot_extract_features(n)
                        tonic = np.ctypeslib.as_array(fw.iot_decomposition_tonic(), (n,)).astype(int)
                        ref_tonic, count, total, change, indices = reference.batch(x, up, down, delta)
                        np.testing.assert_array_equal(tonic, ref_tonic)
                        self.assertEqual((result.status, result.peak_count, result.amplitude_sum,
                                          result.tonic_delta), (0, count, total, change))
                        self.assertEqual(fw.iot_feature_peak_indices()[:count], indices)
                        peaks_seen += count
                        straddling += sum(index < 0 for index in indices)
                        # Independent of the fixed point: a float moving mean
                        # over the same samples stays within 1 nS.
                        exact = float_ema(x, up, down, restart_tonic)
                        error = float(np.max(np.abs(tonic - exact)))
                        worst = max(worst, error)
                        self.assertLess(error, 1.0)
                        restart_tonic = exact[-1]
                        batches += 1
            # The random streams must actually exercise the markers, including
            # peaks whose maximum lies in an earlier batch.
            self.assertGreater(peaks_seen, 100)
            self.assertGreater(straddling, 0)
            print("IoT reference: %d batches, %d peaks (%d straddling a batch boundary), "
                  "worst tonic error vs float %.3f nS" % (batches, peaks_seen, straddling, worst))
