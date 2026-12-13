# camera_levels.py — Robust display levels and a log-count histogram panel for the camera view.
# External deps: numpy, pyqtgraph.

import numpy as np
import pyqtgraph as pg

CLIP_CHOICES = ["0.1%", "0.5%", "1%", "2%", "5%"]
DEFAULT_CLIP = "0.5%"


def robust_levels(gray: np.ndarray, clip_pct: float) -> tuple[float, float]:
    """Levels at the clip_pct / (100 - clip_pct) percentiles, so hot pixels and
    small reflections don't stretch the display range."""
    # Every 4th pixel each way: ~16x faster, percentiles are unchanged for camera frames.
    sample = gray[::4, ::4] if gray.ndim == 2 and min(gray.shape) >= 64 else gray
    lo, hi = np.percentile(sample, (clip_pct, 100.0 - clip_pct))
    lo, hi = float(lo), float(hi)
    if hi <= lo:
        hi = lo + 1.0
    return lo, hi


class CameraHistogramItem(pg.HistogramLUTItem):
    """HistogramLUTItem for a light theme that draws sqrt(count) — the dark-background
    peak no longer flattens the rest of the distribution, while the shape stays
    readable (log scaling turns it into a block) — and never auto-sets levels itself."""

    def __init__(self):
        super().__init__(fillHistogram=False)
        self.disableAutoHistogramRange()
        # ...which also froze the count axis; keep that one auto-scaling.
        self.vb.enableAutoRange(self.vb.XAxis)
        self.plot.setPen(pg.mkPen("#3b5b8c", width=1))
        self.plot.setFillLevel(0)
        self.plot.setBrush(pg.mkBrush(59, 91, 140, 90))
        self.region.setBrush(pg.mkBrush(245, 158, 11, 45))
        self.region.setHoverBrush(pg.mkBrush(245, 158, 11, 80))
        for line in self.region.lines:
            line.setPen(pg.mkPen("#d97706", width=2))
            line.setHoverPen(pg.mkPen("#b45309", width=3))
        self.axis.setPen(pg.mkPen("#555"))
        self.axis.setTextPen(pg.mkPen("#333"))
        # Colormap editing isn't used for this camera; hide the gradient so its
        # tick handles can't be dragged by accident.
        self.layout.removeItem(self.gradient)
        self.gradient.hide()
        self.vb.setMaximumWidth(10_000)

    def imageChanged(self, autoLevel=False, autoRange=False):
        img = self.imageItem()
        if img is None:
            return
        x, y = img.getHistogram()
        if x is None:
            return
        self.plot.setData(x, np.sqrt(y.astype(float)))
        if img.levels is not None:
            mn, mx = img.levels
            self.region.setRegion([mn, mx])

    def paint(self, p, *args):
        pass   # base class draws connector lines to the (removed) gradient bar

    def frame_levels(self, lo: float, hi: float):
        """Zoom the histogram axis so the level region fills the middle ~60% of the
        panel, leaving room to grab both handles."""
        span = max(hi - lo, 1.0)
        self.setHistogramRange(lo - 0.35 * span, hi + 0.35 * span, padding=0)

    def needs_reframe(self, lo: float, hi: float) -> bool:
        """True if the levels left the visible axis or shrank to a sliver of it."""
        bottom, top = self.vb.viewRange()[1]
        return lo < bottom or hi > top or (hi - lo) < 0.25 * (top - bottom)
