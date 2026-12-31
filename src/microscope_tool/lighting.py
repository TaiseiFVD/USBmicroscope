"""UVC / V4L2 camera illumination (LED / Torch) detection and control."""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import fcntl
import os
import re

# Linux V4L2 ioctl constants (linux/videodev2.h)
VIDIOC_QUERYCTRL = 0xC0445624
VIDIOC_G_CTRL = 0xC008561B
VIDIOC_S_CTRL = 0xC008561C
V4L2_CTRL_FLAG_NEXT_CTRL = 0x80000000
V4L2_CTRL_FLAG_DISABLED = 0x0001
V4L2_CTRL_FLAG_READ_ONLY = 0x0004
V4L2_CTRL_FLAG_INACTIVE = 0x0010

V4L2_CTRL_TYPE_INTEGER = 1
V4L2_CTRL_TYPE_BOOLEAN = 2
V4L2_CTRL_TYPE_MENU = 3

# Standard V4L2 Flash/Torch CIDs
V4L2_CID_FLASH_LED_MODE = 0x009C0901
V4L2_CID_FLASH_TORCH_INTENSITY = 0x009C0908

# Match only explicit illumination/LED controls — never generic Brightness/Exposure/Backlight.
_LIGHTING_NAME_RE = re.compile(r"\b(led|led\d+|torch|illuminat\w*|lamp)\b", re.IGNORECASE)
_INTENSITY_HINT_RE = re.compile(r"(intens|bright|level|power|dim|current|duty)", re.IGNORECASE)


class _V4L2QueryCtrl(ctypes.Structure):
    _fields_ = [
        ("id", ctypes.c_uint32),
        ("type", ctypes.c_uint32),
        ("name", ctypes.c_char * 32),
        ("minimum", ctypes.c_int32),
        ("maximum", ctypes.c_int32),
        ("step", ctypes.c_int32),
        ("default_value", ctypes.c_int32),
        ("flags", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32 * 2),
    ]


class _V4L2Control(ctypes.Structure):
    _fields_ = [
        ("id", ctypes.c_uint32),
        ("value", ctypes.c_int32),
    ]


@dataclass(frozen=True)
class V4L2ControlInfo:
    cid: int
    ctrl_type: int
    name: str
    minimum: int
    maximum: int
    step: int
    default_value: int


class LightingError(Exception):
    """Raised when reading or writing a V4L2 lighting control fails."""


def enumerate_v4l2_controls(device_path: str) -> list[V4L2ControlInfo]:
    """Enumerate writable V4L2 controls exposed by device_path."""
    controls: list[V4L2ControlInfo] = []
    try:
        fd = os.open(device_path, os.O_RDWR | os.O_NONBLOCK)
    except OSError:
        return controls

    try:
        q = _V4L2QueryCtrl()
        q.id = V4L2_CTRL_FLAG_NEXT_CTRL
        while True:
            try:
                fcntl.ioctl(fd, VIDIOC_QUERYCTRL, q)
            except OSError:
                break
            cid = q.id
            if not (q.flags & (V4L2_CTRL_FLAG_DISABLED | V4L2_CTRL_FLAG_READ_ONLY)):
                name = q.name.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
                controls.append(
                    V4L2ControlInfo(
                        cid=cid,
                        ctrl_type=q.type,
                        name=name,
                        minimum=q.minimum,
                        maximum=q.maximum,
                        step=max(1, q.step),
                        default_value=q.default_value,
                    )
                )
            q.id = cid | V4L2_CTRL_FLAG_NEXT_CTRL
    finally:
        os.close(fd)
    return controls


def detect_lighting_controls(
    controls: list[V4L2ControlInfo],
) -> tuple[V4L2ControlInfo | None, V4L2ControlInfo | None]:
    """Select (power_ctrl, intensity_ctrl) from a list of V4L2 controls.

    Returns (None, None) when the camera does not expose UVC/V4L2 illumination controls.
    """
    power_ctrl: V4L2ControlInfo | None = None
    intensity_ctrl: V4L2ControlInfo | None = None

    # 1. Prefer standard V4L2 Flash/Torch CIDs if present
    for ctrl in controls:
        if ctrl.cid == V4L2_CID_FLASH_LED_MODE:
            power_ctrl = ctrl
        elif ctrl.cid == V4L2_CID_FLASH_TORCH_INTENSITY:
            intensity_ctrl = ctrl

    # 2. Fallback to vendor/UVC extension controls explicitly named for LED/Torch/Lamp/Illumination
    for ctrl in controls:
        if not _LIGHTING_NAME_RE.search(ctrl.name):
            continue
        if ctrl.ctrl_type in (V4L2_CTRL_TYPE_BOOLEAN, V4L2_CTRL_TYPE_MENU):
            if power_ctrl is None:
                power_ctrl = ctrl
        elif ctrl.ctrl_type == V4L2_CTRL_TYPE_INTEGER and ctrl.maximum > ctrl.minimum:
            if intensity_ctrl is None and (_INTENSITY_HINT_RE.search(ctrl.name) or power_ctrl is not None):
                intensity_ctrl = ctrl
            elif intensity_ctrl is None:
                intensity_ctrl = ctrl

    return power_ctrl, intensity_ctrl


class LightingController:
    """Controls UVC/V4L2 illumination power and intensity if supported by the camera."""

    def __init__(
        self,
        device_path: str,
        power_ctrl: V4L2ControlInfo | None,
        intensity_ctrl: V4L2ControlInfo | None,
    ) -> None:
        self.device_path = device_path
        self.power_ctrl = power_ctrl
        self.intensity_ctrl = intensity_ctrl
        self._last_nonzero_intensity: int | None = None

    @property
    def is_supported(self) -> bool:
        return self.power_ctrl is not None or self.intensity_ctrl is not None

    @property
    def has_intensity(self) -> bool:
        return self.intensity_ctrl is not None

    def _get_ctrl(self, cid: int) -> int:
        try:
            fd = os.open(self.device_path, os.O_RDWR | os.O_NONBLOCK)
        except OSError as exc:
            raise LightingError(f"照明制御のためデバイスを開けませんでした: {exc.strerror or exc}") from exc
        try:
            c = _V4L2Control(id=cid, value=0)
            fcntl.ioctl(fd, VIDIOC_G_CTRL, c)
            return int(c.value)
        except OSError as exc:
            raise LightingError(f"照明状態の取得に失敗しました: {exc.strerror or exc}") from exc
        finally:
            os.close(fd)

    def _set_ctrl(self, cid: int, value: int) -> None:
        try:
            fd = os.open(self.device_path, os.O_RDWR | os.O_NONBLOCK)
        except OSError as exc:
            raise LightingError(f"照明制御のためデバイスを開けませんでした: {exc.strerror or exc}") from exc
        try:
            c = _V4L2Control(id=cid, value=int(value))
            fcntl.ioctl(fd, VIDIOC_S_CTRL, c)
        except OSError as exc:
            raise LightingError(f"照明設定の変更に失敗しました: {exc.strerror or exc}") from exc
        finally:
            os.close(fd)

    def _power_on_value(self) -> int:
        assert self.power_ctrl is not None
        if self.power_ctrl.cid == V4L2_CID_FLASH_LED_MODE:
            # 2 = V4L2_FLASH_LED_MODE_TORCH (continuous light)
            return min(2, self.power_ctrl.maximum)
        return self.power_ctrl.maximum

    def _power_off_value(self) -> int:
        assert self.power_ctrl is not None
        return self.power_ctrl.minimum

    def get_enabled(self) -> bool:
        if self.power_ctrl is not None:
            return self._get_ctrl(self.power_ctrl.cid) != self._power_off_value()
        if self.intensity_ctrl is not None:
            return self._get_ctrl(self.intensity_ctrl.cid) > self.intensity_ctrl.minimum
        return False

    def set_enabled(self, enabled: bool) -> None:
        if not self.is_supported:
            return
        if self.power_ctrl is not None:
            val = self._power_on_value() if enabled else self._power_off_value()
            self._set_ctrl(self.power_ctrl.cid, val)
            return
        if self.intensity_ctrl is not None:
            if enabled:
                restore = self._last_nonzero_intensity
                if restore is None or restore <= self.intensity_ctrl.minimum:
                    restore = max(self.intensity_ctrl.default_value, self.intensity_ctrl.minimum + self.intensity_ctrl.step)
                self._set_ctrl(self.intensity_ctrl.cid, min(self.intensity_ctrl.maximum, restore))
            else:
                cur = self._get_ctrl(self.intensity_ctrl.cid)
                if cur > self.intensity_ctrl.minimum:
                    self._last_nonzero_intensity = cur
                self._set_ctrl(self.intensity_ctrl.cid, self.intensity_ctrl.minimum)

    def get_intensity(self) -> int:
        if self.intensity_ctrl is None:
            return 0
        val = self._get_ctrl(self.intensity_ctrl.cid)
        if val > self.intensity_ctrl.minimum:
            self._last_nonzero_intensity = val
        return val

    def set_intensity(self, value: int) -> None:
        if self.intensity_ctrl is None:
            return
        clamped = max(self.intensity_ctrl.minimum, min(self.intensity_ctrl.maximum, int(value)))
        self._set_ctrl(self.intensity_ctrl.cid, clamped)
        if clamped > self.intensity_ctrl.minimum:
            self._last_nonzero_intensity = clamped


def probe_lighting_controller(device_path: str) -> LightingController:
    """Probe V4L2 controls on device_path and return a LightingController."""
    controls = enumerate_v4l2_controls(device_path)
    power_ctrl, intensity_ctrl = detect_lighting_controls(controls)
    return LightingController(device_path, power_ctrl, intensity_ctrl)
