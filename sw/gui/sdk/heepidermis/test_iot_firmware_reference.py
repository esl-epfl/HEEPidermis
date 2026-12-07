"""Independent float64 matrix solve and SciPy extrema reference for IoT C code."""
import ctypes
import math
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import numpy as np
from scipy.signal import find_peaks

from .test_iot_firmware import IOT_DIR, patched_config


class Features(ctypes.Structure):
    _fields_ = [("status", ctypes.c_uint32), ("rate", ctypes.c_uint32),
                ("amplitude", ctypes.c_int32), ("slope", ctypes.c_int32)]


def reference_features(tonic, phasic, fs=10, th1=200, th2=10):
    """SciPy extrema plus the documented integer thresholds.

    Carried zero derivatives make a plateau's right edge its extremum.
    The statistical window uses integer mean and RMS variance.
    """
    maxima = find_peaks(phasic, plateau_size=True)[1]["right_edges"]
    minima = find_peaks(-phasic, plateau_size=True)[1]["right_edges"]
    kept = []
    for index in maxima:
        window = phasic[max(0, index - 5):index + 6]
        mean = math.trunc(int(window.sum()) / len(window))
        variance = int((window * window).sum()) // len(window) - mean * mean
        if 100 * (phasic[index] - mean) < th1 * math.isqrt(variance):
            continue
        prev = minima[(minima < index) & (minima >= index - 10)]
        after = minima[(minima > index) & (minima <= index + 10)]
        neighbors = list(prev[-1:]) + list(after[:1])
        if any(phasic[index] - phasic[m] > th2 for m in neighbors):
            kept.append(index)
    rate = len(kept) * fs * 1000 // len(tonic)
    amplitude = math.trunc(int(phasic[kept].sum()) / len(kept)) if kept else 0
    slope = math.trunc(int(tonic[-1] - tonic[0]) * fs * 100 / (len(tonic) - 1))
    return rate, amplitude, slope


@unittest.skipUnless(shutil.which("gcc"), "host GCC required")
class IoTReferenceTests(unittest.TestCase):
    def test_banded_solver_and_features_against_independent_reference(self):
        with tempfile.TemporaryDirectory(prefix="iot-reference-", dir="/tmp/opencode") as d:
            directory = Path(d)
            for name in ("decompose.c", "decompose.h", "features.c", "features.h", "div64.h"):
                shutil.copy(IOT_DIR / name, directory / name)
            (directory / "iot_config.h").write_text(patched_config(2))
            lib = directory / "processing.so"
            subprocess.run(["gcc", "-O2", "-shared", "-fPIC", "-fsanitize=undefined",
                            "-fno-sanitize-recover=all", str(directory / "decompose.c"),
                            str(directory / "features.c"), "-o", str(lib)],
                           check=True, capture_output=True)
            fw = ctypes.CDLL(str(lib))
            u16p = ctypes.POINTER(ctypes.c_uint16)
            fw.iot_decompose.argtypes = [u16p, ctypes.c_uint32]
            fw.iot_decomposition_tonic.restype = u16p
            fw.iot_decomposition_phasic.restype = ctypes.POINTER(ctypes.c_int32)
            result = Features.in_dll(fw, "iot_features")
            rng = np.random.RandomState(2026)
            worst = 0.0
            cases = 0
            for n in (4, 10, 16, 32, 64, 128, 256):
                delta2 = np.diff(np.eye(n), n=2, axis=0)
                signals = [np.zeros(n), np.full(n, 65535), np.linspace(1000, 60000, n),
                           20000 + 10000 * np.sin(np.arange(n) * 0.8),
                           rng.randint(0, 65536, size=n)]
                for weight in (0, 1, 20, 200, 1000):
                    exact = np.linalg.solve(np.eye(n) + weight ** 2 * delta2.T.dot(delta2),
                                            np.array(signals, dtype=np.uint16).T)
                    for col, values in enumerate(signals):
                        with self.subTest(n=n, weight=weight, signal=col):
                            x = np.array(values, dtype=np.uint16)
                            fw.iot_decompose_set_lambda(weight)
                            fw.iot_decompose(x.ctypes.data_as(u16p), n)
                            tonic = np.ctypeslib.as_array(fw.iot_decomposition_tonic(), (n,)).astype(np.int64)
                            phasic = np.ctypeslib.as_array(fw.iot_decomposition_phasic(), (n,)).astype(np.int64)
                            error = float(np.max(abs(tonic - np.clip(exact[:, col], 0, 65535))))
                            worst = max(worst, error)
                            self.assertLessEqual(error, 128.0) # <0.2% of uint16 full scale
                            np.testing.assert_array_equal(phasic, x.astype(np.int64) - tonic)
                            if col < 2:
                                np.testing.assert_array_equal(tonic, x)
                            fw.iot_extract_features(x.ctypes.data_as(u16p), n)
                            self.assertEqual(result.status, 0)
                            self.assertEqual((result.rate, result.amplitude, result.slope),
                                             reference_features(tonic, phasic))
                            cases += 1
            print("IoT independent reference: %d cases, worst tonic error %.6f nS" % (cases, worst))
