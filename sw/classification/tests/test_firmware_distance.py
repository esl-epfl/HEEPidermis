"""Check exported geometric distance against the actual firmware C."""

import ctypes
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest

import numpy as np

from sw.classification.features.device_features import IOT_DIR
from sw.classification.tools.train_device_ratios import export_firmware_header


class FirmwareDistanceTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("gcc"), "host GCC required")
    def test_normalized_distance_and_invalid_status(self):
        # Standardization must be folded into the normal before normalizing.
        svc = SimpleNamespace(kernel="linear", coef_=np.array([[6., 8.]]),
                              intercept_=np.array([3.]), classes_=["not stress", "stress"])
        scaler = SimpleNamespace(scale_=np.array([2., 2.]), mean_=np.array([1., 1.]))
        model = {"pipeline": SimpleNamespace(named_steps={"svc": svc, "standardscaler": scaler},
                                             classes_=svc.classes_),
                 "decision_threshold": 1., "feature_names": ("tonic_ratio", "coastline_ratio")}
        options = dict(batch_samples=300, fs_hz=10., shift_up=3, shift_down=3, history_n=8)
        with tempfile.TemporaryDirectory(prefix="distance-", dir="/tmp/opencode") as directory:
            directory = Path(directory)
            export_firmware_header(model, options, directory / "svm_model.h")
            for name in ("classify.c", "classify.h", "features.h", "div64.h"):
                shutil.copy(IOT_DIR / name, directory / name)
            config = re.sub(r"#define IOT_PROCESSING_LEVEL \d+", "#define IOT_PROCESSING_LEVEL 3",
                            (IOT_DIR / "iot_config.h").read_text())
            (directory / "iot_config.h").write_text(config)
            (directory / "stub.c").write_text('#include "features.h"\niot_features_t iot_features;\n')
            subprocess.run(["gcc", "-shared", "-fPIC", "-O2", str(directory / "classify.c"),
                            str(directory / "stub.c"), "-o", str(directory / "test.so")], check=True)
            lib = ctypes.CDLL(str(directory / "test.so"))
            features = (ctypes.c_uint32 * 5).in_dll(lib, "iot_features")
            class Result(ctypes.Structure):
                _fields_ = [("status", ctypes.c_uint32), ("label", ctypes.c_uint32),
                            ("distance", ctypes.c_int32)]
            result = Result.in_dll(lib, "iot_inference")
            for tonic, coast in ((1000, 1000), (0, 0), (1000, 500), (1000000, 1000000),
                                 (0xffffffff, 0xffffffff)):
                features[0], features[1], features[2] = 0, tonic, coast
                lib.iot_classify()
                # Folded boundary: (3*x + 4*y - 5) / 5.
                x, y = min(tonic, 1000000) / 1000., min(coast, 1000000) / 1000.
                expected = (3*x + 4*y - 5) / 5
                self.assertAlmostEqual(result.distance / 1000., expected, places=3)
                # Independently rounded inference coefficients may put an
                # exact floating-point boundary point on either side.
                if expected != 0:
                    self.assertEqual(result.label, int(expected > 0))
            features[0] = 4
            lib.iot_classify()
            self.assertEqual(result.status, 4)
