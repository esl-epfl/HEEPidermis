"""2-D feature map: the classifier's two feature axes with a live point.

The workspace docks this at the bottom of the plot column. Each device
feature window is one point (x = tonic ratio, y = coastline ratio, both in
×, 1 = unchanged); the point under the workspace cursor is highlighted, and
when a linear classification model on exactly these two features is loaded
its decision boundary is drawn as a line, with the predicted-POSITIVE half
shaded.

Pure display: all values arrive ready to draw (see Workspace._compute_frame),
no data access here.
"""

import tkinter as tk

BACKGROUND = "#1e1e1e"
FOREGROUND = "#c8c8c8"
MUTED = "#707070"
TRAIL = "#4a9fd8"
CURRENT = "#ffd54a"
BOUNDARY = "#ff6b6b"
POSITIVE_SHADE = "#33201f"  # very dark red: the boundary's POSITIVE half

MARGIN_L, MARGIN_R, MARGIN_T, MARGIN_B = 44, 12, 10, 32


def _blend(foreground, background, alpha):
    """'#rrggbb' of *foreground* at *alpha* (0..1) over *background*."""
    mixed = [round(int(foreground[i:i + 2], 16) * alpha + int(background[i:i + 2], 16) * (1 - alpha))
             for i in (1, 3, 5)]
    return "#%02x%02x%02x" % tuple(mixed)


class FeatureMap(tk.Canvas):
    def __init__(self, master, x_label, y_label, height=150, **kwargs):
        super().__init__(master, height=height, highlightthickness=0,
                         background=BACKGROUND, **kwargs)
        self.x_label, self.y_label = x_label, y_label
        self._frame = None
        self.bind("<Configure>", lambda _e: self._redraw())

    def set_frame(self, points, current, boundary):
        """points: [(x, y)] oldest first; current: (x, y) | None;
        boundary: (w_x, w_y, b) | None — w_x*x + w_y*y + b = 0."""
        frame = (list(points), current, boundary)
        if frame == self._frame:
            return
        self._frame = frame
        self._redraw()

    # ------------------------------------------------------------- drawing

    def _bounds(self, points, current, boundary):
        """(x0, x1, y0, y1): the min/max of the plotted points, padded 8 %.

        The limits follow the data only (the 1× reference and the boundary
        are drawn when they fall inside); with no points a 0..2 view is used.
        """
        xs = [p[0] for p in points] + ([current[0]] if current else [])
        ys = [p[1] for p in points] + ([current[1]] if current else [])
        if not xs:
            return 0.0, 2.0, 0.0, 2.0

        def padded(values):
            low, high = min(values), max(values)
            span = max(high - low, 0.05)  # a single point still gets a usable scale
            pad = 0.08 * span
            centre = (low + high) / 2
            return min(low, centre - span / 2) - pad, max(high, centre + span / 2) + pad

        x0, x1 = padded(xs)
        y0, y1 = padded(ys)
        return x0, x1, y0, y1

    def _redraw(self):
        self.delete("all")
        width, height = self.winfo_width(), self.winfo_height()
        if width < MARGIN_L + MARGIN_R + 40 or height < MARGIN_T + MARGIN_B + 30:
            return
        points, current, boundary = self._frame or ([], None, None)
        if not points and current is None and boundary is None:
            self.create_text(width // 2, height // 2, text="Feature map · waiting for window results",
                             fill=MUTED, font=("Helvetica", 9))
            return
        x0, x1, y0, y1 = self._bounds(points, current, boundary)

        def px(x):
            return MARGIN_L + (x - x0) / (x1 - x0) * (width - MARGIN_L - MARGIN_R)

        def py(y):
            return height - MARGIN_B - (y - y0) / (y1 - y0) * (height - MARGIN_T - MARGIN_B)

        # POSITIVE half shaded, then the frame and the boundary on top.
        if boundary is not None:
            wx, wy, b = boundary
            rect = [(px(x0), py(y0)), (px(x1), py(y0)), (px(x1), py(y1)), (px(x0), py(y1))]
            # Sutherland–Hodgman clip of the plot rectangle against the
            # single half-plane w·p + b > 0.
            clipped = []
            count = len(rect)
            for index in range(count):
                ax, ay = rect[index]
                bx, by = rect[(index + 1) % count]
                a_in = wx * ax + wy * ay + b > 0
                b_in = wx * bx + wy * by + b > 0
                if a_in != b_in:
                    t = (b + wx * ax + wy * ay) / (wx * (ax - bx) + wy * (ay - by))
                    clipped.append((ax + t * (bx - ax), ay + t * (by - ay)))
                if a_in:
                    clipped.append((ax, ay))
            if len(clipped) > 2:
                self.create_polygon([c for point in clipped for c in point],
                                    fill=POSITIVE_SHADE, outline="")
        self.create_rectangle(px(x0), py(y1), px(x1), py(y0), outline=MUTED)
        # The 1× reference ("unchanged"), only where it falls inside the view.
        if y0 <= 1.0 <= y1:
            self.create_line(px(x0), py(1.0), px(x1), py(1.0), fill=MUTED, dash=(2, 4))
        if x0 <= 1.0 <= x1:
            self.create_line(px(1.0), py(y0), px(1.0), py(y1), fill=MUTED, dash=(2, 4))
            self.create_text(px(1.0), py(y1) + 8, text="1×", fill=MUTED, font=("Helvetica", 8))
        if boundary is not None:
            wx, wy, b = boundary
            line = []
            if abs(wy) > 1e-12:  # y = -(wx*x + b)/wy at the x edges
                line = [(px(x0), py(min(y1, max(y0, -(wx * x0 + b) / wy)))),
                        (px(x1), py(min(y1, max(y0, -(wx * x1 + b) / wy))))]
            elif abs(wx) > 1e-12:
                xc = -b / wx
                line = [(px(xc), py(y0)), (px(xc), py(y1))]
            if line:
                self.create_line(*line, fill=BOUNDARY, dash=(4, 3))
        # Trail: the newest point has alpha 1 and every newer sample placed
        # after it takes another 1 % off (age 0 -> 1.0, age 100 -> gone).
        # Tk has no alpha, so the colour is blended toward the background.
        for index, (x, y) in enumerate(points):
            alpha = 1.0 - 0.01 * (len(points) - 1 - index)
            if alpha <= 0:
                continue
            self.create_oval(px(x) - 2, py(y) - 2, px(x) + 2, py(y) + 2,
                             fill="", outline=_blend(TRAIL, BACKGROUND, alpha), width=1)
        if current is not None:
            x, y = current
            self.create_oval(px(x) - 4, py(y) - 4, px(x) + 4, py(y) + 4,
                             fill=CURRENT, outline=CURRENT)
        # Axis labels: units and the current values.
        for value, anchor in ((y1, "ne"), (y0, "se")):
            self.create_text(MARGIN_L - 4, py(value), text=f"{value:.2f}", fill=MUTED,
                             font=("Helvetica", 8), anchor=anchor)
        for value, anchor in ((x0, "nw"), (x1, "ne")):
            self.create_text(px(value), py(y0) + 2, text=f"{value:.2f}", fill=MUTED,
                             font=("Helvetica", 8), anchor=anchor)
        self.create_text((MARGIN_L + width - MARGIN_R) // 2, height - 6,
                         text=f"{self.x_label}" + (f" · now {current[0]:.2f}" if current else ""),
                         fill=FOREGROUND, font=("Helvetica", 8))
        self.create_text(MARGIN_L // 2 + 4, (MARGIN_T + height - MARGIN_B) // 2,
                         text=f"{self.y_label}" + (f" · now {current[1]:.2f}" if current else ""),
                         fill=FOREGROUND, font=("Helvetica", 8), angle=90)
