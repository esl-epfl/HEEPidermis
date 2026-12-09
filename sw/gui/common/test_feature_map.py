"""Tests for the workspace feature map canvas (2-D classifier view)."""

import sys
import tkinter as tk
import unittest

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[2]))

try:
    root = tk.Tk()
    root.withdraw()
    root.update_idletasks()
    root.destroy()
except tk.TclError as error:  # headless CI or a missing python3-tk
    raise unittest.SkipTest(f"Tk display unavailable: {error}") from error

from gui.common.feature_map import FeatureMap


class FeatureMapTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.map = FeatureMap(self.root, "x", "y", height=150)
        # A withdrawn root is never mapped, so winfo_width/height stay 1:
        # stub the canvas geometry the drawing uses.
        self.map.winfo_width = lambda: 400
        self.map.winfo_height = lambda: 150
        self.addCleanup(self.map.destroy)

    def items(self):
        return self.map.find_all()

    def test_empty_state_shows_waiting_text(self):
        self.map.set_frame([], None, None)
        self.root.update()
        self.assertEqual(len(self.items()), 1)
        self.assertIn("waiting", self.map.itemcget(self.items()[0], "text"))

    def test_points_and_reference_are_drawn(self):
        self.map.set_frame([(1.0, 1.0), (1.2, 0.8), (1.4, 1.1)], (1.4, 1.1), None)
        self.root.update()
        # Frame, two dashed reference lines, 1x label, 3 trail dots,
        # current dot, 2 axis labels: at least the dots must be there.
        ovals = [item for item in self.items() if self.map.type(item) == "oval"]
        self.assertEqual(len(ovals), 4)  # 3 trail + 1 current
        texts = " ".join(self.map.itemcget(item, "text") for item in self.items()
                         if self.map.type(item) == "text")
        self.assertIn("1×", texts)
        self.assertIn("now 1.40", texts)

    def test_limits_follow_the_min_and_max_of_the_points(self):
        x0, x1, y0, y1 = self.map._bounds([(1.2, 0.5), (1.6, 0.9), (1.4, 0.7)], (1.4, 0.7), None)
        # Data span 0.4 in x and 0.4 in y, padded by 8 % each side.
        self.assertAlmostEqual(x0, 1.2 - 0.032)
        self.assertAlmostEqual(x1, 1.6 + 0.032)
        self.assertAlmostEqual(y0, 0.5 - 0.032)
        self.assertAlmostEqual(y1, 0.9 + 0.032)
        # A single point still gets a usable (non-zero) scale around it.
        x0, x1, _y0, _y1 = self.map._bounds([(2.0, 2.0)], None, None)
        self.assertLess(x0, 2.0)
        self.assertGreater(x1, 2.0)
        # The 1x reference is not forced into view: its label only appears
        # when it lies inside the limits.
        self.map.set_frame([(3.0, 3.0), (3.5, 3.2)], None, None)
        self.root.update()
        texts = " ".join(self.map.itemcget(item, "text") for item in self.items()
                         if self.map.type(item) == "text")
        self.assertNotIn("1×", texts)

    def test_boundary_line_and_positive_side_are_drawn(self):
        # Positive where coast > tonic: w = (-1, 1, 0). The shaded polygon
        # plus the dashed boundary line must appear.
        self.map.set_frame([(1.0, 1.0)], (1.0, 1.5), (-1.0, 1.0, 0.0))
        self.root.update()
        polygons = [item for item in self.items() if self.map.type(item) == "polygon"]
        self.assertTrue(polygons, "POSITIVE half-plane not shaded")
        lines = [item for item in self.items() if self.map.type(item) == "line"]
        self.assertTrue(any(self.map.itemcget(item, "fill") != "" and
                            self.map.itemcget(item, "dash") != "" for item in lines))

    def test_same_frame_is_not_redrawn(self):
        self.map.set_frame([(1.0, 1.0)], None, None)
        self.root.update()
        before = len(self.items())
        self.map.set_frame([(1.0, 1.0)], None, None)
        self.root.update()
        self.assertEqual(len(self.items()), before)


if __name__ == "__main__":
    unittest.main()
