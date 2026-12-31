"""V4L2 camera device discovery, validation, and capability querying."""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import errno
import fcntl
import os
from pathlib import Path
import re

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst

# Linux V4L2 ioctl constants (linux/videodev2.h)
VIDIOC_QUERYCAP = 0x80685600
V4L2_CAP_VIDEO_CAPTURE = 0x00000001
V4L2_CAP_DEVICE_CAPS = 0x80000000


class _V4L2Capability(ctypes.Structure):
    _fields_ = [
        ("driver", ctypes.c_char * 16),
        ("card", ctypes.c_char * 32),
        ("bus_info", ctypes.c_char * 32),
        ("version", ctypes.c_uint32),
        ("capabilities", ctypes.c_uint32),
        ("device_caps", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32 * 3),
    ]


# Built-in quality/latency presets
CAPTURE_PRESETS: dict[str, tuple[int, int, int, str]] = {
    # mode_name: (width, height, fps, format_pref)
    "1080p": (1920, 1080, 30, "h264"),
    "480p": (640, 480, 30, "yuy2"),
}


class CameraError(Exception):
    """User-facing camera error with actionable Japanese message."""


@dataclass(frozen=True)
class CameraDevice:
    path: str
    name: str
    is_capture: bool


@dataclass(frozen=True)
class CameraMode:
    media_type: str  # "MJPEG" or "YUY2"
    caps_mime: str  # "image/jpeg" or "video/x-raw"
    pixel_format: str | None  # None for MJPEG, "YUY2" etc. for raw
    width: int
    height: int
    fps_list: tuple[float, ...]

    @property
    def max_fps(self) -> float:
        return max(self.fps_list) if self.fps_list else 0.0


def normalize_device_path(device: str) -> str:
    """Allow passing '0' as shorthand for '/dev/video0'."""
    dev = device.strip()
    if dev.isdigit():
        return f"/dev/video{dev}"
    return dev


def _query_v4l2_cap(fd: int) -> tuple[str, bool]:
    """Return (card_name, is_video_capture) via VIDIOC_QUERYCAP."""
    cap = _V4L2Capability()
    fcntl.ioctl(fd, VIDIOC_QUERYCAP, cap)
    card = cap.card.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
    caps = cap.device_caps if (cap.capabilities & V4L2_CAP_DEVICE_CAPS) else cap.capabilities
    is_capture = bool(caps & V4L2_CAP_VIDEO_CAPTURE)
    return card, is_capture


def _read_sysfs_name(dev_name: str) -> str:
    name_file = Path("/sys/class/video4linux") / dev_name / "name"
    try:
        return name_file.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return dev_name


def list_video_devices(capture_only: bool = True) -> list[CameraDevice]:
    """List V4L2 video devices sorted by device index."""
    sys_dir = Path("/sys/class/video4linux")
    if not sys_dir.is_dir():
        return []

    def _sort_key(p: Path) -> tuple[int, str]:
        suffix = p.name.removeprefix("video")
        return (int(suffix) if suffix.isdigit() else 9999, p.name)

    devices: list[CameraDevice] = []
    for entry in sorted(sys_dir.glob("video*"), key=_sort_key):
        dev_path = f"/dev/{entry.name}"
        sys_name = _read_sysfs_name(entry.name)
        is_capture = False
        card = sys_name
        try:
            fd = os.open(dev_path, os.O_RDWR | os.O_NONBLOCK)
            try:
                card, is_capture = _query_v4l2_cap(fd)
            finally:
                os.close(fd)
        except OSError:
            # If we can't open (permission/busy), still expose if not filtering strictly
            is_capture = False

        if not capture_only or is_capture:
            devices.append(CameraDevice(path=dev_path, name=card or sys_name, is_capture=is_capture))

    return devices


def _format_available_devices_hint() -> str:
    devs = list_video_devices(capture_only=True)
    if not devs:
        return "利用可能なカメラデバイスが検出されませんでした。USB顕微鏡の接続を確認してください。"
    lines = ["利用可能なカメラデバイス:"]
    for d in devs:
        lines.append(f"  - {d.path}: {d.name}")
    return "\n".join(lines)


def validate_camera_device(device_path: str) -> CameraDevice:
    """Validate that a camera device exists, is accessible, not busy, and supports capture."""
    path = normalize_device_path(device_path)

    if not os.path.exists(path):
        raise CameraError(
            f"カメラデバイスが見つかりません: {path}\n"
            f"USB顕微鏡が接続されているか確認してください。\n"
            f"{_format_available_devices_hint()}"
        )

    try:
        fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    except PermissionError as exc:
        raise CameraError(
            f"カメラデバイスへのアクセス権限がありません: {path}\n"
            "現在のユーザーが video グループに所属しているか確認してください:\n"
            "  sudo usermod -aG video $USER  (再ログイン後に反映)"
        ) from exc
    except OSError as exc:
        if exc.errno == errno.EBUSY:
            raise CameraError(
                f"カメラデバイスは他のアプリケーションで使用中です: {path}\n"
                "他のカメラアプリやブラウザを閉じてから再実行してください。"
            ) from exc
        if exc.errno == errno.ENODEV:
            raise CameraError(
                f"カメラデバイスが取り外されたか応答しません: {path}\n"
                f"{_format_available_devices_hint()}"
            ) from exc
        raise CameraError(
            f"カメラデバイスを開けませんでした: {path} ({exc.strerror or exc})"
        ) from exc

    try:
        card, is_capture = _query_v4l2_cap(fd)
    except OSError as exc:
        raise CameraError(
            f"V4L2 デバイス情報の取得に失敗しました: {path} ({exc.strerror or exc})"
        ) from exc
    finally:
        os.close(fd)

    if not is_capture:
        raise CameraError(
            f"指定されたデバイスは映像キャプチャ非対応ノード（メタデータ用など）です: {path} ({card})\n"
            f"{_format_available_devices_hint()}"
        )

    return CameraDevice(path=path, name=card, is_capture=True)


_FRAMERATE_RE = re.compile(r"framerate=\(fraction\)([^;]+)")
_FRACTION_RE = re.compile(r"(\d+)\s*/\s*(\d+)")


def _extract_fps_list(structure: Gst.Structure) -> tuple[float, ...]:
    if not structure.has_field("framerate"):
        return ()
    # Avoid structure.get_value("framerate") because PyGObject raises
    # TypeError("unknown type GstValueList") for fraction lists.
    ok, num, denom = structure.get_fraction("framerate")
    if ok and denom:
        return (round(num / denom, 2),)

    text = structure.to_string()
    match = _FRAMERATE_RE.search(text)
    if not match:
        return ()
    # Stop at the next field if present (outside braces/brackets)
    segment = match.group(1)
    if "}" in segment:
        segment = segment.split("}", 1)[0]
    elif "]" in segment:
        segment = segment.split("]", 1)[0]
    else:
        segment = segment.split(",", 1)[0]

    fps_values: list[float] = []
    for n_str, d_str in _FRACTION_RE.findall(segment):
        n, d = int(n_str), int(d_str)
        if d > 0:
            fps_values.append(round(n / d, 2))
    return tuple(sorted(set(fps_values), reverse=True))


def query_device_modes(device_path: str) -> list[CameraMode]:
    """Query supported MJPEG and raw video modes using GStreamer v4l2src."""
    Gst.init(None)
    src = Gst.ElementFactory.make("v4l2src", None)
    if src is None:
        raise CameraError("GStreamer の v4l2src プラグインが見つかりません。")

    src.set_property("device", device_path)
    state_ret = src.set_state(Gst.State.READY)
    if state_ret == Gst.StateChangeReturn.FAILURE:
        src.set_state(Gst.State.NULL)
        raise CameraError(f"カメラデバイスの初期化に失敗しました: {device_path}")

    modes_map: dict[tuple[str, str | None, int, int], set[float]] = {}
    try:
        pad = src.get_static_pad("src")
        caps = pad.query_caps(None) if pad is not None else None
        if caps is not None and not caps.is_any():
            for i in range(caps.get_size()):
                st = caps.get_structure(i)
                mime = st.get_name()
                if mime not in ("image/jpeg", "video/x-raw", "video/x-h264"):
                    continue
                ok_w, w = st.get_int("width")
                ok_h, h = st.get_int("height")
                if not (ok_w and ok_h):
                    continue
                pix_fmt = st.get_string("format") if mime == "video/x-raw" else None
                key = (mime, pix_fmt, w, h)
                modes_map.setdefault(key, set()).update(_extract_fps_list(st))
    finally:
        src.set_state(Gst.State.NULL)

    modes: list[CameraMode] = []
    for (mime, pix_fmt, w, h), fps_set in modes_map.items():
        if mime == "image/jpeg":
            media_type = "MJPEG"
        elif mime == "video/x-h264":
            media_type = "H264"
        else:
            media_type = pix_fmt or "RAW"
        modes.append(
            CameraMode(
                media_type=media_type,
                caps_mime=mime,
                pixel_format=pix_fmt,
                width=w,
                height=h,
                fps_list=tuple(sorted(fps_set, reverse=True)),
            )
        )

    modes.sort(key=lambda m: (m.width * m.height, m.max_fps, m.media_type != "MJPEG"), reverse=True)
    return modes


def select_capture_mode(
    modes: list[CameraMode],
    width: int,
    height: int,
    fps: int,
    format_pref: str = "auto",
) -> tuple[CameraMode | None, str | None]:
    """Select the best matching camera mode and an optional warning message.

    In 'auto' mode, prefers raw YUY2 (zero decode latency) when it supports the
    requested resolution at a smooth framerate (>= target fps or >= 25fps),
    otherwise selects MJPEG so high resolutions (1080p / 1440p @ 30fps) work smoothly.
    """
    if not modes:
        return None, None

    pref = format_pref.lower()
    if pref == "mjpeg":
        candidates = [m for m in modes if m.caps_mime == "image/jpeg"]
    elif pref == "yuy2":
        candidates = [m for m in modes if m.caps_mime == "video/x-raw" and m.pixel_format == "YUY2"]
    elif pref == "h264":
        candidates = [m for m in modes if m.caps_mime == "video/x-h264"]
    else:
        # In auto mode, choose between raw (YUY2) and MJPEG unless user explicitly requests h264
        candidates = [m for m in modes if m.caps_mime in ("image/jpeg", "video/x-raw")] or list(modes)

    if not candidates:
        # Graceful fallback when a preset format (e.g. h264) isn't supported by another camera
        candidates = list(modes)
        fallback_note = (
            f"指定された入力形式 ({format_pref}) はこのカメラでサポートされていないため、自動選択にフォールバックします。"
        )
    else:
        fallback_note = None

    def _mode_score(m: CameraMode, want_w: int, want_h: int, want_fps: int) -> tuple[int, int, float, int]:
        exact_res = 1 if (want_w > 0 and want_h > 0 and m.width == want_w and m.height == want_h) else 0
        min_smooth_fps = min(want_fps, 25) if want_fps > 0 else 25
        # Raw YUY2 over USB 2.0 saturates above ~30 MB/s (e.g. 1280x720@30fps = 55 MB/s
        # drops to ~10fps in practice). Prefer YUY2 only when bandwidth fits USB 2.0.
        raw_bps = m.width * m.height * 2 * (m.max_fps or 30.0)
        usb2_raw_ok = (m.caps_mime != "video/x-raw") or (raw_bps <= 30_000_000)
        is_smooth = 1 if (m.max_fps >= min_smooth_fps and usb2_raw_ok) else 0
        prefer_raw = 1 if (pref == "auto" and m.caps_mime == "video/x-raw" and is_smooth) else 0
        if want_w > 0 and want_h > 0:
            dist = abs(m.width - want_w) + abs(m.height - want_h)
            return (exact_res, is_smooth, -dist, prefer_raw)
        return (is_smooth, m.width * m.height, m.max_fps, prefer_raw)

    chosen = max(candidates, key=lambda m: _mode_score(m, width, height, fps))
    warning: str | None = fallback_note
    if width > 0 and height > 0 and (chosen.width != width or chosen.height != height):
        res_warn = (
            f"注意: 指定解像度 {width}x{height} はカメラ非対応のため、"
            f"最も近い {chosen.width}x{chosen.height} ({chosen.media_type}) を使用します。"
        )
        warning = f"{warning}\n{res_warn}" if warning else res_warn
    return chosen, warning
