"""Digital zoom viewport state and coordinate mapping."""

from __future__ import annotations

from dataclasses import dataclass

MIN_ZOOM = 1.0
MAX_ZOOM = 8.0
MIN_CROP_SIZE = 32


def compute_video_rect(
    alloc_w: int,
    alloc_h: int,
    frame_w: int,
    frame_h: int,
) -> tuple[float, float, float, float]:
    """Return (rx, ry, rw, rh) of the aspect-ratio-fitted video inside the widget."""
    if alloc_w <= 0 or alloc_h <= 0:
        return (0.0, 0.0, 1.0, 1.0)
    if frame_w <= 0 or frame_h <= 0:
        return (0.0, 0.0, float(alloc_w), float(alloc_h))

    widget_aspect = alloc_w / alloc_h
    video_aspect = frame_w / frame_h
    if widget_aspect > video_aspect:
        rh = float(alloc_h)
        rw = rh * video_aspect
        rx = (alloc_w - rw) / 2.0
        ry = 0.0
    else:
        rw = float(alloc_w)
        rh = rw / video_aspect
        rx = 0.0
        ry = (alloc_h - rh) / 2.0
    return (rx, ry, rw, rh)


@dataclass
class ZoomState:
    """Normalized [0.0, 1.0] viewport within the full camera frame.

    The viewport always preserves the camera frame aspect ratio, i.e.
    (x1 - x0) == (y1 - y0) == 1.0 / zoom_factor.
    """

    x0: float = 0.0
    y0: float = 0.0
    x1: float = 1.0
    y1: float = 1.0

    @property
    def span(self) -> float:
        return max(1.0 / MAX_ZOOM, min(1.0, self.x1 - self.x0))

    @property
    def zoom_factor(self) -> float:
        return 1.0 / self.span

    @property
    def is_zoomed(self) -> bool:
        return self.zoom_factor > 1.001

    @property
    def center(self) -> tuple[float, float]:
        return ((self.x0 + self.x1) * 0.5, (self.y0 + self.y1) * 0.5)

    def reset(self) -> None:
        self.x0, self.y0, self.x1, self.y1 = 0.0, 0.0, 1.0, 1.0

    def _set_centered(self, cx: float, cy: float, span: float) -> None:
        span = max(1.0 / MAX_ZOOM, min(1.0, span))
        half = span * 0.5
        cx = max(half, min(1.0 - half, cx))
        cy = max(half, min(1.0 - half, cy))
        self.x0 = cx - half
        self.x1 = cx + half
        self.y0 = cy - half
        self.y1 = cy + half

    def set_zoom(self, factor: float, center: tuple[float, float] | None = None) -> None:
        """Set zoom factor (1.0 .. MAX_ZOOM) around current center or given frame point."""
        factor = max(MIN_ZOOM, min(MAX_ZOOM, factor))
        if factor <= 1.001:
            self.reset()
            return
        cx, cy = center if center is not None else self.center
        self._set_centered(cx, cy, 1.0 / factor)

    def widget_to_frame(self, ux: float, uy: float) -> tuple[float, float]:
        """Map viewport-relative normalized coordinates [0, 1] to full-frame [0, 1]."""
        ux = max(0.0, min(1.0, ux))
        uy = max(0.0, min(1.0, uy))
        return (self.x0 + ux * (self.x1 - self.x0), self.y0 + uy * (self.y1 - self.y0))

    def zoom_to_selection(self, ux0: float, uy0: float, ux1: float, uy1: float) -> None:
        """Zoom to the dragged selection rectangle, fitting its longest side to the screen."""
        fx0, fy0 = self.widget_to_frame(ux0, uy0)
        fx1, fy1 = self.widget_to_frame(ux1, uy1)
        frac_w = abs(fx1 - fx0)
        frac_h = abs(fy1 - fy0)
        # Longest side relative to frame dimensions determines the new viewport span
        new_span = max(frac_w, frac_h)
        if new_span <= 1e-6:
            return
        cx = (fx0 + fx1) * 0.5
        cy = (fy0 + fy1) * 0.5
        self._set_centered(cx, cy, new_span)

    def pan_by_viewport_delta(self, dux: float, duy: float) -> None:
        """Pan viewport by dragging: moving mouse right (+dux) shifts viewport left (-dx)."""
        if not self.is_zoomed:
            return
        span = self.span
        cx, cy = self.center
        self._set_centered(cx - dux * span, cy - duy * span, span)

    def to_crop_margins(self, frame_w: int, frame_h: int) -> tuple[int, int, int, int]:
        """Convert normalized viewport to even-aligned GStreamer videocrop (left, right, top, bottom)."""
        if frame_w <= MIN_CROP_SIZE or frame_h <= MIN_CROP_SIZE or not self.is_zoomed:
            return (0, 0, 0, 0)

        left = int(round(self.x0 * frame_w)) & ~1
        top = int(round(self.y0 * frame_h)) & ~1
        crop_w = int(round((self.x1 - self.x0) * frame_w)) & ~1
        crop_h = int(round((self.y1 - self.y0) * frame_h)) & ~1

        crop_w = max(MIN_CROP_SIZE, min(frame_w, crop_w))
        crop_h = max(MIN_CROP_SIZE, min(frame_h, crop_h))

        left = max(0, min(frame_w - crop_w, left)) & ~1
        top = max(0, min(frame_h - crop_h, top)) & ~1
        right = max(0, frame_w - left - crop_w) & ~1
        bottom = max(0, frame_h - top - crop_h) & ~1
        return (left, right, top, bottom)
