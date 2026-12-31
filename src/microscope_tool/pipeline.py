"""Low-latency GStreamer preview pipeline for USB microscope."""

from __future__ import annotations

from dataclasses import dataclass
import threading
from typing import Callable

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("GdkX11", "3.0")
gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GdkX11, GLib, Gst, GstVideo, Gtk  # noqa: F401

from .camera import CameraDevice, CameraError, CameraMode


@dataclass(frozen=True)
class NegotiatedFormat:
    device_path: str
    device_name: str
    width: int
    height: int
    fps_num: int
    fps_den: int
    input_format: str
    sink_name: str

    @property
    def fps_str(self) -> str:
        if self.fps_den <= 0:
            return "?"
        fps = self.fps_num / self.fps_den
        if fps.is_integer():
            return f"{int(fps)}fps"
        return f"{fps:.2f}fps"

    def summary(self) -> str:
        return f"{self.width}x{self.height} @ {self.fps_str} (入力: {self.input_format}, 描画: {self.sink_name})"


def _build_caps_string(mode: CameraMode | None, width: int, height: int, fps: int) -> str | None:
    if mode is not None:
        parts = [mode.caps_mime]
        if mode.pixel_format:
            parts.append(f"format={mode.pixel_format}")
        parts.append(f"width={mode.width}")
        parts.append(f"height={mode.height}")
        if fps > 0 and any(abs(f - fps) < 0.5 for f in mode.fps_list):
            parts.append(f"framerate={fps}/1")
        elif mode.fps_list:
            best_fps = int(round(mode.fps_list[0]))
            if best_fps > 0:
                parts.append(f"framerate={best_fps}/1")
        return ",".join(parts)

    if width > 0 and height > 0:
        parts = ["video/x-raw", f"width={width}", f"height={height}"]
        if fps > 0:
            parts.append(f"framerate={fps}/1")
        return ",".join(parts)

    return None


def _translate_gst_error(err: GLib.Error, debug: str, device_path: str) -> str:
    msg = f"{err.message} {debug}".lower()
    if "busy" in msg or "resource busy" in msg:
        return (
            f"カメラデバイスは他のアプリケーションで使用中です: {device_path}\n"
            "他のカメラアプリやブラウザを閉じてから再実行してください。"
        )
    if "permission" in msg or "not permitted" in msg:
        return (
            f"カメラデバイスへのアクセス権限がありません: {device_path}\n"
            "video グループへの所属を確認してください。"
        )
    if "no such file" in msg or "cannot identify device" in msg or "no device" in msg:
        return f"カメラデバイスが見つかりません: {device_path}"
    if "disconnected" in msg or "no such device" in msg or "failed to allocate" in msg:
        return f"カメラデバイスとの接続が切れました: {device_path}"
    if "not-negotiated" in msg or "could not negotiate" in msg:
        return (
            f"指定された解像度またはフォーマットでカメラを初期化できませんでした: {device_path}\n"
            "`--list-formats` で対応解像度を確認してください。"
        )
    return f"カメラ映像の取得中にエラーが発生しました ({device_path}): {err.message}"


class PreviewPipeline:
    """Manages a low-latency V4L2 -> X11/GTK preview GStreamer pipeline.

    Uses xvimagesink (XVideo hardware YUV overlay via GstVideoOverlay) by default
    to avoid CPU color conversion (videoconvert) and GTK Cairo main-thread paint
    overhead, falling back to gtksink when xvimagesink is unavailable.
    """

    def __init__(
        self,
        device: CameraDevice,
        mode: CameraMode | None,
        width: int,
        height: int,
        fps: int,
        sink_pref: str = "auto",
        on_negotiated: Callable[[NegotiatedFormat], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        Gst.init(None)
        self.device = device
        self.mode = mode
        self._on_negotiated = on_negotiated
        self._on_error = on_error
        self._reported_caps = False
        self._xid: int | None = None
        self._crop_lock = threading.Lock()
        self._pending_crop: tuple[int, int, int, int] | None = None
        self._applied_crop: tuple[int, int, int, int] = (0, 0, 0, 0)
        self._sample_lock = threading.Lock()
        self._latest_sample: Gst.Sample | None = None
        self._raw_caps_lock = threading.Lock()
        self._raw_caps: Gst.Caps | None = None
        self._frame_tap: Callable[[Gst.Buffer], None] | None = None

        self.pipeline = Gst.Pipeline.new("microscope-preview")
        if self.pipeline is None:
            raise CameraError("GStreamer パイプラインの作成に失敗しました。")

        src = self._make_element("v4l2src", "src")
        src.set_property("device", device.path)

        capsfilter = self._make_element("capsfilter", "src_caps")
        caps_str = _build_caps_string(mode, width, height, fps)
        if caps_str:
            caps = Gst.Caps.from_string(caps_str)
            if caps is None:
                raise CameraError(f"無効なキャプチャ設定です: {caps_str}")
            capsfilter.set_property("caps", caps)

        use_mjpeg = mode is not None and mode.caps_mime == "image/jpeg"
        use_h264 = mode is not None and mode.caps_mime == "video/x-h264"

        decoders: list[Gst.Element] = []
        if use_mjpeg:
            jpegdec = self._make_element("jpegdec", "jpegdec")
            jpegdec.set_property("idct-method", 1)  # ifast: faster decode
            jpegdec.set_property("qos", False)
            decoders.append(jpegdec)
        elif use_h264:
            h264parse = self._make_element("h264parse", "h264parse")
            h264dec = self._make_element("avdec_h264", "h264dec")
            # max-threads=1 avoids multi-frame threading latency
            h264dec.set_property("max-threads", 1)
            h264dec.set_property("qos", False)
            decoders.extend([h264parse, h264dec])

        tee = self._make_element("tee", "tee")

        # Low-latency preview queue: never buffer more than 1 frame, drop stale frames
        preview_queue = self._make_element("queue", "preview_queue")
        preview_queue.set_property("max-size-buffers", 1)
        preview_queue.set_property("max-size-bytes", 0)
        preview_queue.set_property("max-size-time", 0)
        preview_queue.set_property("leaky", 2)  # downstream (drop old frames)

        # Choose video sink: prefer xvimagesink (hardware YUV, zero videoconvert, direct X11)
        use_xv = False
        if sink_pref in ("auto", "xv") and Gst.ElementFactory.find("xvimagesink") is not None:
            use_xv = True

        elements: list[Gst.Element] = [src, capsfilter]
        elements.extend(decoders)
        elements.extend([tee, preview_queue])

        # Dynamic digital zoom on the preview branch only (upstream tee stays un-zoomed for recording).
        # Lock output caps after videoscale to the fixed source resolution so xvimagesink
        # NEVER reallocates XVideo SHM buffers during zoom/pan (prevents Xorg/GPU crashes).
        videocrop = self._make_element("videocrop", "videocrop")
        videoscale = self._make_element("videoscale", "videoscale")
        videoscale.set_property("method", 1)  # bilinear
        videoscale.set_property("add-borders", False)

        scale_caps = self._make_element("capsfilter", "scale_caps")
        target_w = mode.width if mode is not None else width
        target_h = mode.height if mode is not None else height
        if target_w > 0 and target_h > 0:
            fixed_caps = Gst.Caps.from_string(
                f"video/x-raw,width={target_w},height={target_h},pixel-aspect-ratio=1/1"
            )
            if fixed_caps is not None:
                scale_caps.set_property("caps", fixed_caps)

        elements.extend([videocrop, videoscale, scale_caps])

        if use_xv:
            self.sink_name = "xvimagesink"
            # videoconvert runs in zero-copy passthrough for I420 (MJPEG/H264 decode)
            # and converts YUY2 -> I420/NV12 only when the Xv adaptor requires it.
            videoconvert = self._make_element("videoconvert", "videoconvert")
            videoconvert.set_property("n-threads", 4)
            preview_sink = self._make_element("xvimagesink", "preview_sink")
            preview_sink.set_property("sync", False)
            preview_sink.set_property("qos", False)
            preview_sink.set_property("async", False)
            # Keep double-buffer=True (safe for Intel/NVIDIA XVideo drivers)
            preview_sink.set_property("double-buffer", True)
            preview_sink.set_property("max-lateness", -1)
            preview_sink.set_property("force-aspect-ratio", True)
            # Let Gtk.DrawingArea handle mouse events for drag-zoom and panning
            preview_sink.set_property("handle-events", False)
            elements.extend([videoconvert, preview_sink])

            area = Gtk.DrawingArea()
            area.set_double_buffered(False)
            area.connect("realize", self._on_drawing_area_realize)
            area.connect("draw", self._on_drawing_area_draw)
            self.preview_widget: Gtk.Widget = area
        else:
            self.sink_name = "gtksink"
            videoconvert = self._make_element("videoconvert", "videoconvert")
            videoconvert.set_property("n-threads", 4)
            preview_sink = self._make_element("gtksink", "preview_sink")
            preview_sink.set_property("sync", False)
            preview_sink.set_property("qos", False)
            preview_sink.set_property("force-aspect-ratio", True)
            elements.extend([videoconvert, preview_sink])
            self.preview_widget = preview_sink.props.widget

        for elem in elements:
            self.pipeline.add(elem)

        for a, b in zip(elements, elements[1:]):
            if not a.link(b):
                raise CameraError(
                    f"GStreamer パイプラインの接続に失敗しました: {a.get_name()} -> {b.get_name()}"
                )

        self._src = src
        self._videocrop = videocrop
        self._scale_caps = scale_caps
        self._preview_sink = preview_sink
        self._use_xv = use_xv

        # Apply pending crop atomically on the streaming thread before each buffer enters videocrop
        crop_sink_pad = videocrop.get_static_pad("sink")
        if crop_sink_pad is not None:
            crop_sink_pad.add_probe(Gst.PadProbeType.BUFFER, self._on_crop_sink_buffer)

        # Keep a zero-copy reference to the native cropped frame (before upscaling) for still capture
        crop_src_pad = videocrop.get_static_pad("src")
        if crop_src_pad is not None:
            crop_src_pad.add_probe(Gst.PadProbeType.BUFFER, self._on_crop_src_buffer)

        # Tap un-zoomed full-FoV frames upstream of videocrop (at tee sink) for video recording
        tee_sink_pad = tee.get_static_pad("sink")
        if tee_sink_pad is not None:
            tee_sink_pad.add_probe(Gst.PadProbeType.BUFFER, self._on_tee_sink_buffer)

        src_pad = src.get_static_pad("src")
        if src_pad is not None:
            src_pad.connect("notify::caps", self._on_src_caps_notify)

        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message::error", self._on_bus_error)
        bus.connect("message::state-changed", self._on_state_changed)
        if use_xv:
            bus.enable_sync_message_emission()
            bus.connect("sync-message::element", self._on_sync_message)

    @staticmethod
    def _make_element(factory: str, name: str) -> Gst.Element:
        elem = Gst.ElementFactory.make(factory, name)
        if elem is None:
            raise CameraError(
                f"GStreamer 要素 '{factory}' が見つかりません。必要な GStreamer プラグインを確認してください。"
            )
        return elem

    def _on_drawing_area_realize(self, widget: Gtk.Widget) -> None:
        gdk_win = widget.get_window()
        if gdk_win is not None and hasattr(gdk_win, "get_xid"):
            self._xid = gdk_win.get_xid()
            if self._use_xv:
                GstVideo.VideoOverlay.set_window_handle(self._preview_sink, self._xid)

    def _on_drawing_area_draw(self, _widget: Gtk.Widget, cr: object) -> bool:
        # Fill letterbox background black; xvimagesink paints over the video region
        cr.set_source_rgb(0.0, 0.0, 0.0)
        cr.paint()
        if self._use_xv and self._xid is not None:
            GstVideo.VideoOverlay.expose(self._preview_sink)
        return False

    def _on_sync_message(self, _bus: Gst.Bus, msg: Gst.Message) -> None:
        st = msg.get_structure()
        if st is None or st.get_name() != "prepare-window-handle":
            return
        if self._xid is not None:
            GstVideo.VideoOverlay.set_window_handle(msg.src, self._xid)

    def start(self) -> None:
        ret = self.pipeline.set_state(Gst.State.PLAYING)
        if ret == Gst.StateChangeReturn.FAILURE:
            self.stop()
            raise CameraError(
                f"カメラプレビューの開始に失敗しました: {self.device.path}\n"
                "カメラが他のアプリで使用中か、指定解像度が非対応の可能性があります。"
            )

    def stop(self) -> None:
        self.pipeline.set_state(Gst.State.NULL)

    def _on_crop_sink_buffer(self, _pad: Gst.Pad, _info: Gst.PadProbeInfo) -> Gst.PadProbeReturn:
        with self._crop_lock:
            pending = self._pending_crop
            self._pending_crop = None
        if pending is not None and pending != self._applied_crop:
            left, right, top, bottom = pending
            self._videocrop.set_property("left", left)
            self._videocrop.set_property("right", right)
            self._videocrop.set_property("top", top)
            self._videocrop.set_property("bottom", bottom)
            self._applied_crop = pending
        return Gst.PadProbeReturn.OK

    def _on_crop_src_buffer(self, pad: Gst.Pad, info: Gst.PadProbeInfo) -> Gst.PadProbeReturn:
        buf = info.get_buffer()
        caps = pad.get_current_caps()
        if buf is not None and caps is not None:
            sample = Gst.Sample.new(buf, caps, None, None)
            with self._sample_lock:
                self._latest_sample = sample
        return Gst.PadProbeReturn.OK

    def _on_tee_sink_buffer(self, pad: Gst.Pad, info: Gst.PadProbeInfo) -> Gst.PadProbeReturn:
        caps = pad.get_current_caps()
        if caps is not None:
            with self._raw_caps_lock:
                self._raw_caps = caps
        tap = self._frame_tap
        if tap is not None:
            buf = info.get_buffer()
            if buf is not None:
                tap(buf)
        return Gst.PadProbeReturn.OK

    def get_unzoomed_caps(self) -> Gst.Caps | None:
        """Return the caps of the un-zoomed full-FoV stream upstream of videocrop."""
        with self._raw_caps_lock:
            return self._raw_caps

    def set_frame_tap(self, callback: Callable[[Gst.Buffer], None] | None) -> None:
        """Attach or detach a callback receiving un-zoomed frames for video recording."""
        self._frame_tap = callback

    def get_last_sample(self) -> Gst.Sample | None:
        """Return the latest native cropped preview frame (before upscaling) without stalling."""
        with self._sample_lock:
            if self._latest_sample is not None:
                return self._latest_sample
        return self._preview_sink.get_property("last-sample")

    def set_crop(self, left: int, right: int, top: int, bottom: int) -> None:
        """Queue digital zoom crop margins to be applied atomically on the streaming thread."""
        with self._crop_lock:
            self._pending_crop = (left, right, top, bottom)

    def _emit_negotiated_if_ready(self) -> None:
        if self._reported_caps:
            return
        src_pad = self._src.get_static_pad("src")
        if src_pad is None:
            return
        caps = src_pad.get_current_caps()
        if caps is None or caps.get_size() == 0:
            return
        st = caps.get_structure(0)
        ok_w, width = st.get_int("width")
        ok_h, height = st.get_int("height")
        if not (ok_w and ok_h):
            return
        ok_fps, fps_num, fps_den = st.get_fraction("framerate")
        if not ok_fps:
            fps_num, fps_den = 0, 1
        mime = st.get_name()
        if mime == "image/jpeg":
            in_fmt = "MJPEG"
        elif mime == "video/x-h264":
            in_fmt = "H264"
        else:
            in_fmt = st.get_string("format") or mime

        self._reported_caps = True
        info = NegotiatedFormat(
            device_path=self.device.path,
            device_name=self.device.name,
            width=width,
            height=height,
            fps_num=fps_num,
            fps_den=fps_den,
            input_format=in_fmt,
            sink_name=self.sink_name,
        )
        if self._on_negotiated is not None:
            GLib.idle_add(self._on_negotiated, info)

    def _on_src_caps_notify(self, _pad: Gst.Pad, _pspec: object) -> None:
        self._emit_negotiated_if_ready()

    def _on_state_changed(self, _bus: Gst.Bus, msg: Gst.Message) -> None:
        if msg.src != self.pipeline:
            return
        _old, new, _pending = msg.parse_state_changed()
        if new == Gst.State.PLAYING:
            self._emit_negotiated_if_ready()

    def _on_bus_error(self, _bus: Gst.Bus, msg: Gst.Message) -> None:
        err, debug = msg.parse_error()
        translated = _translate_gst_error(err, debug or "", self.device.path)
        self.stop()
        if self._on_error is not None:
            self._on_error(translated)
