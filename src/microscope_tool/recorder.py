"""Video recording pipeline with HW/SW encoder selection and clean EOS finalization."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import threading
from typing import Callable

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst

from .capture import CaptureError, generate_unique_path

VIDEO_CODECS: dict[str, tuple[str, str]] = {
    "h264": ("H.264 (MP4)", ".mp4"),
    "h265": ("H.265 / HEVC (MP4)", ".mp4"),
    "vp9": ("VP9 (WebM)", ".webm"),
}

ENCODER_BACKENDS: dict[str, str] = {
    "auto": "自動 (HW優先)",
    "nvenc": "NVIDIA NVENC (HW)",
    "vaapi": "Intel VA-API (HW)",
    "software": "ソフトウェア (CPU)",
}


@dataclass(frozen=True)
class EncoderSpec:
    codec: str
    backend: str
    element_name: str
    pipeline_fragment: str
    extension: str
    label: str


def _has_element(name: str) -> bool:
    Gst.init(None)
    return Gst.ElementFactory.find(name) is not None


def available_backends() -> list[tuple[str, str]]:
    """Return list of (backend_id, display_label) available on this system."""
    result = [("auto", ENCODER_BACKENDS["auto"])]
    if _has_element("nvh264enc") or _has_element("nvh265enc"):
        result.append(("nvenc", ENCODER_BACKENDS["nvenc"]))
    if _has_element("vah264enc") or _has_element("vaapih264enc"):
        result.append(("vaapi", ENCODER_BACKENDS["vaapi"]))
    if _has_element("x264enc") or _has_element("vp9enc") or _has_element("openh264enc"):
        result.append(("software", ENCODER_BACKENDS["software"]))
    return result


def resolve_encoder(codec: str, backend: str) -> EncoderSpec:
    """Resolve (codec, backend) into a concrete GStreamer encoder + muxer fragment."""
    c = codec.lower()
    b = backend.lower()
    if c not in VIDEO_CODECS:
        raise CaptureError(f"未対応の動画圧縮方式です: {codec}")

    # Ordered candidates per (codec, backend)
    # High bitrate (8-12 Mbps) so SMD markings and solder joints stay sharp.
    candidates: list[tuple[str, str, str, str]] = []
    if c == "h264":
        nv = ("nvenc", "nvh264enc", "video/x-raw,format=NV12 ! nvh264enc bitrate=10000 ! h264parse ! mp4mux", "NVENC H.264")
        va_new = ("vaapi", "vah264enc", "video/x-raw,format=NV12 ! vah264enc bitrate=10000 ! h264parse ! mp4mux", "Intel VA-API H.264")
        va_old = ("vaapi", "vaapih264enc", "video/x-raw,format=NV12 ! vaapih264enc bitrate=10000 ! h264parse ! mp4mux", "Intel VA-API H.264")
        sw_x264 = ("software", "x264enc", "video/x-raw,format=I420 ! x264enc speed-preset=veryfast tune=zerolatency bitrate=8000 ! h264parse ! mp4mux", "x264 (CPU)")
        sw_oh = ("software", "openh264enc", "video/x-raw,format=I420 ! openh264enc bitrate=8000000 ! h264parse ! mp4mux", "OpenH264 (CPU)")
        if b == "auto":
            candidates = [nv, va_new, va_old, sw_x264, sw_oh]
        elif b == "nvenc":
            candidates = [nv]
        elif b == "vaapi":
            candidates = [va_new, va_old]
        elif b == "software":
            candidates = [sw_x264, sw_oh]
    elif c == "h265":
        nv = ("nvenc", "nvh265enc", "video/x-raw,format=NV12 ! nvh265enc bitrate=8000 ! h265parse ! mp4mux", "NVENC H.265")
        va = ("vaapi", "vah265enc", "video/x-raw,format=NV12 ! vah265enc bitrate=8000 ! h265parse ! mp4mux", "Intel VA-API H.265")
        sw = ("software", "x265enc", "video/x-raw,format=I420 ! x265enc speed-preset=veryfast bitrate=6000 ! h265parse ! mp4mux", "x265 (CPU)")
        if b == "auto":
            candidates = [nv, va, sw]
        elif b == "nvenc":
            candidates = [nv]
        elif b == "vaapi":
            candidates = [va]
        elif b == "software":
            candidates = [sw]
    elif c == "vp9":
        va = ("vaapi", "vavp9enc", "video/x-raw,format=NV12 ! vavp9enc bitrate=8000 ! webmmux", "Intel VA-API VP9")
        sw = ("software", "vp9enc", "video/x-raw,format=I420 ! vp9enc deadline=1 cpu-used=6 target-bitrate=8000000 ! webmmux", "VP9 (CPU)")
        if b == "auto":
            candidates = [va, sw]
        elif b == "vaapi":
            candidates = [va]
        elif b == "software":
            candidates = [sw]
        elif b == "nvenc":
            candidates = []

    _label, ext = VIDEO_CODECS[c]
    for cand_backend, elem_name, frag, label in candidates:
        if _has_element(elem_name):
            return EncoderSpec(
                codec=c,
                backend=cand_backend,
                element_name=elem_name,
                pipeline_fragment=frag,
                extension=ext,
                label=label,
            )

    raise CaptureError(
        f"選択された組み合わせ（{VIDEO_CODECS[c][0]} / {ENCODER_BACKENDS.get(b, b)}）に"
        "対応するエンコーダがこの環境で利用できません。別の方式または「自動」を選択してください。"
    )


class VideoRecorder:
    """Independent GStreamer recording pipeline fed with un-zoomed frames via appsrc."""

    def __init__(
        self,
        output_dir: Path,
        codec: str,
        backend: str,
        caps: Gst.Caps,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        Gst.init(None)
        self.spec = resolve_encoder(codec, backend)
        self._on_error = on_error
        self._lock = threading.Lock()
        self._active = False
        self._stopping = False
        self._frames_pushed = 0

        # Pre-allocate unique path atomically so permission/directory errors fail immediately
        # before starting the recording pipeline.
        dest_path, fd = generate_unique_path(output_dir, self.spec.extension)
        # Close the placeholder fd; filesink will overwrite the reserved empty file.
        import os

        os.close(fd)
        self.output_path: Path = dest_path

        # Build independent recording pipeline (no audio)
        desc = (
            "appsrc name=rec_src is-live=true format=time do-timestamp=true "
            "! queue name=rec_q max-size-buffers=30 max-size-bytes=0 max-size-time=0 leaky=downstream "
            "! videoconvert n-threads=4 "
            f"! {self.spec.pipeline_fragment} "
            "! filesink name=rec_sink sync=false"
        )
        try:
            self.pipeline = Gst.parse_launch(desc)
        except Exception as exc:
            self._cleanup_empty_file()
            raise CaptureError(f"録画パイプラインの構築に失敗しました: {exc}") from exc

        self._appsrc = self.pipeline.get_by_name("rec_src")
        self._filesink = self.pipeline.get_by_name("rec_sink")
        if self._appsrc is None or self._filesink is None:
            self.pipeline.set_state(Gst.State.NULL)
            self._cleanup_empty_file()
            raise CaptureError("録画パイプラインの要素取得に失敗しました。")

        self._appsrc.set_property("caps", caps)
        self._filesink.set_property("location", str(self.output_path))

        ret = self.pipeline.set_state(Gst.State.PLAYING)
        if ret == Gst.StateChangeReturn.FAILURE:
            self.pipeline.set_state(Gst.State.NULL)
            self._cleanup_empty_file()
            raise CaptureError(
                f"録画の開始に失敗しました（エンコーダ: {self.spec.label}）。"
                "別のエンコーダまたは圧縮方式をお試しください。"
            )
        self._active = True

    def _cleanup_empty_file(self) -> None:
        try:
            if self.output_path.exists() and self.output_path.stat().st_size == 0:
                self.output_path.unlink(missing_ok=True)
        except OSError:
            pass

    def push_buffer(self, buf: Gst.Buffer) -> None:
        """Push a copy of an un-zoomed video frame into the recording pipeline."""
        with self._lock:
            if not self._active or self._stopping:
                return
            buf_copy = buf.copy()
            # Let appsrc(do-timestamp=true) assign clean monotonic timestamps starting at 0
            buf_copy.pts = Gst.CLOCK_TIME_NONE
            buf_copy.dts = Gst.CLOCK_TIME_NONE
            flow = self._appsrc.emit("push-buffer", buf_copy)
            if flow == Gst.FlowReturn.OK:
                self._frames_pushed += 1

    def stop_and_finalize(self, timeout_sec: float = 10.0) -> Path:
        """Send EOS, wait for muxer & filesink to flush completely, then return output Path.

        Must be called from a background worker thread so the GTK UI stays responsive.
        """
        with self._lock:
            if self._stopping:
                return self.output_path
            self._stopping = True
            self._active = False
            frames = self._frames_pushed

        bus = self.pipeline.get_bus()
        error_msg: str | None = None
        try:
            if frames > 0:
                self._appsrc.emit("end-of-stream")
                msg = bus.timed_pop_filtered(
                    int(timeout_sec * Gst.SECOND),
                    Gst.MessageType.EOS | Gst.MessageType.ERROR,
                )
                if msg is None:
                    error_msg = "録画ファイルの終了処理（EOS）がタイムアウトしました。"
                elif msg.type == Gst.MessageType.ERROR:
                    err, _debug = msg.parse_error()
                    error_msg = f"録画中にエラーが発生しました: {err.message}"
            else:
                error_msg = "録画フレームを取得できませんでした。"
        finally:
            self.pipeline.set_state(Gst.State.NULL)

        if error_msg is not None:
            self._cleanup_empty_file()
            raise CaptureError(error_msg)

        if not self.output_path.is_file() or self.output_path.stat().st_size == 0:
            self._cleanup_empty_file()
            raise CaptureError(f"録画ファイルが正常に書き込まれませんでした: {self.output_path}")

        return self.output_path
