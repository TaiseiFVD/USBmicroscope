"""GTK 3 + GStreamer preview, still capture, and digital zoom application (Phase 3)."""

from __future__ import annotations

from pathlib import Path
import sys
import threading
import time

import cairo
import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gst", "1.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GLib, Gst, Gtk

from . import __version__
from .camera import (
    CAPTURE_PRESETS,
    CameraDevice,
    CameraError,
    CameraMode,
    select_capture_mode,
)
from .capture import IMAGE_FORMATS, CaptureError, save_still_image
from .clipboard import CLIPBOARD_MODES, ClipboardManager
from .config import AppConfig
from .hotkeys import GlobalHotkeyManager, HotkeyError
from .lighting import LightingController, LightingError, probe_lighting_controller
from .notifications import Notifier
from .pipeline import NegotiatedFormat, PreviewPipeline
from .recorder import VIDEO_CODECS, VideoRecorder, available_backends
from .zoom import MAX_ZOOM, MIN_ZOOM, ZoomState, compute_video_rect

MODE_LABELS: dict[str, str] = {
    "1080p": "1080p (高画質・H264)",
    "480p": "480p (低遅延・YUY2)",
}

MIN_DRAG_PIXELS = 8.0


class SelectionOverlay(Gtk.Window):
    """Transparent click-through popup window drawing the zoom drag rectangle above XVideo."""

    def __init__(self, parent: Gtk.Window) -> None:
        super().__init__(type=Gtk.WindowType.POPUP)
        self.set_transient_for(parent)
        self.set_decorated(False)
        self.set_app_paintable(True)
        self.set_accept_focus(False)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)

        screen = self.get_screen()
        visual = screen.get_rgba_visual()
        if visual is not None:
            self.set_visual(visual)

        self._rect: tuple[float, float, float, float] | None = None
        self.connect("draw", self._on_draw)
        self.connect("realize", self._on_realize)

    def _on_realize(self, _widget: Gtk.Widget) -> None:
        # Click-through so all mouse events continue to reach the underlying video widget
        self.input_shape_combine_region(cairo.Region())

    def update_selection(
        self,
        origin_x: int,
        origin_y: int,
        area_w: int,
        area_h: int,
        x0: float,
        y0: float,
        x1: float,
        y1: float,
    ) -> None:
        rx = min(x0, x1)
        ry = min(y0, y1)
        rw = abs(x1 - x0)
        rh = abs(y1 - y0)
        self._rect = (rx, ry, rw, rh)
        self.move(origin_x, origin_y)
        self.resize(max(1, area_w), max(1, area_h))
        if not self.get_visible():
            self.show()
        self.queue_draw()

    def clear(self) -> None:
        self._rect = None
        if self.get_visible():
            self.hide()

    def _on_draw(self, _widget: Gtk.Widget, cr: cairo.Context) -> bool:
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0.0, 0.0, 0.0, 0.0)
        cr.paint()
        if self._rect is None:
            return False
        rx, ry, rw, rh = self._rect
        cr.set_operator(cairo.OPERATOR_OVER)
        cr.set_source_rgba(0.2, 0.7, 1.0, 0.18)
        cr.rectangle(rx, ry, rw, rh)
        cr.fill()
        cr.set_source_rgba(0.2, 0.85, 1.0, 0.95)
        cr.set_line_width(2.0)
        cr.rectangle(rx + 1.0, ry + 1.0, max(0.0, rw - 2.0), max(0.0, rh - 2.0))
        cr.stroke()
        return False


class MicroscopeWindow(Gtk.ApplicationWindow):
    """Main preview window with mode switcher, digital zoom, still capture, and clipboard."""

    def __init__(
        self,
        app: Gtk.Application,
        config: AppConfig,
        device: CameraDevice,
        available_modes: list[CameraMode],
        initial_mode: CameraMode | None,
        initial_preset: str | None,
        sink_pref: str,
        enable_hotkeys: bool,
        on_fatal_error: callable,
    ) -> None:
        super().__init__(
            application=app,
            title=f"USB Microscope Tool v{__version__} - {device.name}",
        )
        self.config = config
        self.device = device
        self.available_modes = available_modes
        self.sink_pref = sink_pref
        self._enable_hotkeys = enable_hotkeys
        self._on_fatal_error = on_fatal_error
        self._switching_mode = False
        self._updating_zoom_ui = False
        self.pipeline: PreviewPipeline | None = None
        self._recorder: VideoRecorder | None = None
        self._recording_finalizing = False
        self._rec_start_mono: float = 0.0
        self._rec_timer_id: int | None = None
        self._base_title: str = f"USB Microscope Tool v{__version__} - {device.name}"
        self._notifier = Notifier("USB Microscope Tool")
        self._clipboard = ClipboardManager()
        self._hotkeys: GlobalHotkeyManager | None = None
        self._tray_icon: Gtk.StatusIcon | None = None
        self._lighting: LightingController = probe_lighting_controller(device.path)
        self._updating_lighting_ui = False

        # Zoom & mouse interaction state
        self.zoom = ZoomState()
        self._frame_w: int = config.camera.width
        self._frame_h: int = config.camera.height
        self._drag_mode: str | None = None  # "select" | "pan" | None
        self._drag_start: tuple[float, float] = (0.0, 0.0)
        self._pan_last: tuple[float, float] = (0.0, 0.0)
        self._selection_overlay = SelectionOverlay(self)

        self.set_default_size(1024, 680)
        self.set_position(Gtk.WindowPosition.CENTER)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.add(root)

        # Top toolbar (row 1: capture, record, mode, zoom)
        toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        toolbar.set_border_width(6)
        root.pack_start(toolbar, False, False, 0)

        # Capture button
        self.capture_button = Gtk.Button(label="撮影")
        self.capture_button.set_tooltip_text("現在のプレビュー（ズーム反映）を静止画保存し、パスをクリップボードへコピー")
        self.capture_button.connect("clicked", self._on_capture_clicked)
        toolbar.pack_start(self.capture_button, False, False, 0)

        # Record button
        self.record_button = Gtk.Button(label="録画開始")
        self.record_button.set_tooltip_text("元画角（ズームなし・音声なし）で動画を録画し、完了後にパスをクリップボードへコピー")
        self.record_button.connect("clicked", self._on_record_clicked)
        toolbar.pack_start(self.record_button, False, False, 0)

        # 1080p / 480p mode selector
        toolbar.pack_start(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL), False, False, 2)
        toolbar.pack_start(Gtk.Label(label="モード:"), False, False, 0)

        self.mode_combo = Gtk.ComboBoxText()
        for key, label in MODE_LABELS.items():
            self.mode_combo.append(key, label)
        if initial_preset in MODE_LABELS:
            self.mode_combo.set_active_id(initial_preset)
        else:
            self.mode_combo.append("custom", f"カスタム ({config.camera.width}x{config.camera.height})")
            self.mode_combo.set_active_id("custom")
        self.mode_combo.connect("changed", self._on_mode_changed)
        toolbar.pack_start(self.mode_combo, False, False, 0)

        # Digital zoom controls
        toolbar.pack_start(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL), False, False, 2)
        toolbar.pack_start(Gtk.Label(label="ズーム:"), False, False, 0)

        self.zoom_scale = Gtk.Scale.new_with_range(
            Gtk.Orientation.HORIZONTAL,
            MIN_ZOOM * 100.0,
            MAX_ZOOM * 100.0,
            10.0,
        )
        self.zoom_scale.set_draw_value(False)
        self.zoom_scale.set_size_request(140, -1)
        self.zoom_scale.set_value(100.0)
        self.zoom_scale.set_tooltip_text("デジタルズーム倍率（左ドラッグ: 範囲拡大 / 右・中ドラッグ: 移動 / ダブルクリック: リセット）")
        self.zoom_scale.connect("value-changed", self._on_zoom_scale_changed)
        toolbar.pack_start(self.zoom_scale, False, False, 0)

        self.zoom_value_label = Gtk.Label(label="100%")
        self.zoom_value_label.set_width_chars(5)
        toolbar.pack_start(self.zoom_value_label, False, False, 0)

        self.zoom_reset_button = Gtk.Button(label="100%")
        self.zoom_reset_button.set_tooltip_text("ズームを等倍（100%）にリセット")
        self.zoom_reset_button.set_sensitive(False)
        self.zoom_reset_button.connect("clicked", self._on_zoom_reset_clicked)
        toolbar.pack_start(self.zoom_reset_button, False, False, 0)

        # Second toolbar row: image/video codec & HW encoder settings
        settings_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        settings_bar.set_border_width(4)
        root.pack_start(settings_bar, False, False, 0)

        settings_bar.pack_start(Gtk.Label(label="静止画:"), False, False, 0)
        self.image_format_combo = Gtk.ComboBoxText()
        for key, (label, _ext) in IMAGE_FORMATS.items():
            self.image_format_combo.append(key, label)
        active_fmt = config.output.image_format.lower()
        if active_fmt == "jpg":
            active_fmt = "jpeg"
        if active_fmt not in IMAGE_FORMATS:
            active_fmt = "png"
        self.image_format_combo.set_active_id(active_fmt)
        self.image_format_combo.connect("changed", self._on_image_format_changed)
        settings_bar.pack_start(self.image_format_combo, False, False, 0)

        settings_bar.pack_start(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL), False, False, 2)
        settings_bar.pack_start(Gtk.Label(label="動画:"), False, False, 0)
        self.video_codec_combo = Gtk.ComboBoxText()
        for key, (label, _ext) in VIDEO_CODECS.items():
            self.video_codec_combo.append(key, label)
        active_vcodec = config.output.video_codec.lower()
        if active_vcodec not in VIDEO_CODECS:
            active_vcodec = "h264"
        self.video_codec_combo.set_active_id(active_vcodec)
        self.video_codec_combo.connect("changed", self._on_video_codec_changed)
        settings_bar.pack_start(self.video_codec_combo, False, False, 0)

        settings_bar.pack_start(Gtk.Label(label="エンコーダ:"), False, False, 0)
        self.video_encoder_combo = Gtk.ComboBoxText()
        backends = available_backends()
        backend_ids = [b_id for b_id, _ in backends]
        for b_id, b_label in backends:
            self.video_encoder_combo.append(b_id, b_label)
        active_enc = config.output.video_encoder.lower()
        if active_enc not in backend_ids:
            active_enc = "auto"
        self.video_encoder_combo.set_active_id(active_enc)
        self.video_encoder_combo.connect("changed", self._on_video_encoder_changed)
        settings_bar.pack_start(self.video_encoder_combo, False, False, 0)

        # UVC/V4L2 illumination controls (disabled/greyed-out when camera does not support it)
        settings_bar.pack_start(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL), False, False, 2)
        settings_bar.pack_start(Gtk.Label(label="照明:"), False, False, 0)

        self.light_toggle = Gtk.ToggleButton(label="ON/OFF")
        self.light_toggle.connect("toggled", self._on_light_toggled)
        settings_bar.pack_start(self.light_toggle, False, False, 0)

        self.light_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0.0, 100.0, 1.0)
        self.light_scale.set_draw_value(False)
        self.light_scale.set_size_request(110, -1)
        self.light_scale.connect("value-changed", self._on_light_scale_changed)
        settings_bar.pack_start(self.light_scale, False, False, 0)

        self._init_lighting_ui()

        # Clipboard output mode selector (full path for local AI vs file content for cloud AI)
        settings_bar.pack_start(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL), False, False, 2)
        settings_bar.pack_start(Gtk.Label(label="クリップボード:"), False, False, 0)

        self.clipboard_mode_combo = Gtk.ComboBoxText()
        for key, label in CLIPBOARD_MODES.items():
            self.clipboard_mode_combo.append(key, label)
        active_cb_mode = config.output.clipboard_mode.lower()
        if active_cb_mode not in CLIPBOARD_MODES:
            active_cb_mode = "path"
        self.config.output.clipboard_mode = active_cb_mode
        self.clipboard_mode_combo.set_active_id(active_cb_mode)
        self.clipboard_mode_combo.set_tooltip_text(
            "撮影・録画完了時にクリップボードへ渡す形式（フルパス: CLI/IDE型AI向け / ファイル本体: Webチャットへ直接貼付向け）"
        )
        self.clipboard_mode_combo.connect("changed", self._on_clipboard_mode_changed)
        settings_bar.pack_start(self.clipboard_mode_combo, False, False, 0)

        # Video area
        self.video_overlay = Gtk.Overlay()
        self.video_overlay.set_hexpand(True)
        self.video_overlay.set_vexpand(True)
        root.pack_start(self.video_overlay, True, True, 0)

        # Compact status bar
        status_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        status_bar.set_border_width(6)
        self.status_label = Gtk.Label(
            label=f"起動中... {device.path} ({device.name})",
            xalign=0.0,
        )
        self.status_label.set_ellipsize(3)  # Pango.EllipsizeMode.END
        status_bar.pack_start(self.status_label, True, True, 0)

        self.feedback_label = Gtk.Label(label="", xalign=1.0)
        status_bar.pack_end(self.feedback_label, False, False, 0)
        root.pack_start(status_bar, False, False, 0)

        self._attach_pipeline(initial_mode)
        self._setup_tray_icon()
        if self._enable_hotkeys:
            self._setup_hotkeys()
        self.connect("delete-event", self._on_delete_event)

    def _setup_tray_icon(self) -> None:
        try:
            icon = Gtk.StatusIcon.new_from_icon_name("camera-photo")
            icon.set_tooltip_text(
                f"USB Microscope Tool (待機中)\n"
                f"撮影: {self.config.hotkeys.capture} / 録画: {self.config.hotkeys.record_toggle}"
            )
            icon.connect("activate", lambda _i: self.present())
            icon.connect("popup-menu", self._on_tray_popup_menu)
            self._tray_icon = icon
        except Exception:
            self._tray_icon = None

    def _update_tray_recording_state(self, recording: bool) -> None:
        if self._tray_icon is None:
            return
        if recording:
            self._tray_icon.set_from_icon_name("media-record")
            self._tray_icon.set_tooltip_text("USB Microscope Tool [録画中]")
        else:
            self._tray_icon.set_from_icon_name("camera-photo")
            self._tray_icon.set_tooltip_text(
                f"USB Microscope Tool (待機中)\n"
                f"撮影: {self.config.hotkeys.capture} / 録画: {self.config.hotkeys.record_toggle}"
            )

    def _on_tray_popup_menu(self, icon: Gtk.StatusIcon, button: int, activate_time: int) -> None:
        menu = Gtk.Menu()
        item_cap = Gtk.MenuItem(label=f"撮影 ({self.config.hotkeys.capture})")
        item_cap.connect("activate", lambda _m: self.capture_still())
        menu.append(item_cap)

        rec_label = "録画停止" if self.is_recording else "録画開始"
        item_rec = Gtk.MenuItem(label=f"{rec_label} ({self.config.hotkeys.record_toggle})")
        item_rec.connect("activate", lambda _m: self.toggle_recording())
        menu.append(item_rec)

        menu.append(Gtk.SeparatorMenuItem())
        item_show = Gtk.MenuItem(label="ウィンドウを表示")
        item_show.connect("activate", lambda _m: self.present())
        menu.append(item_show)

        item_quit = Gtk.MenuItem(label="終了")
        item_quit.connect("activate", lambda _m: self.close())
        menu.append(item_quit)

        menu.show_all()
        menu.popup(None, None, Gtk.StatusIcon.position_menu, icon, button, activate_time)

    def _setup_hotkeys(self) -> None:
        def _dispatch(fn: callable) -> None:
            GLib.idle_add(lambda: (fn(), False)[1])

        mgr = GlobalHotkeyManager(dispatch=_dispatch)
        errors: list[str] = []
        registered: list[str] = []

        for label, spec, cb in (
            ("撮影", self.config.hotkeys.capture, self.capture_still),
            ("録画", self.config.hotkeys.record_toggle, self.toggle_recording),
        ):
            if not spec or not spec.strip():
                continue
            try:
                mgr.register(spec, cb)
                registered.append(f"{label}={spec}")
            except HotkeyError as exc:
                errors.append(str(exc))

        if registered:
            mgr.start()
            self._hotkeys = mgr
            print(f"グローバルホットキー: {', '.join(registered)}", flush=True)
        else:
            mgr.stop()

        if errors:
            combined = "\n".join(errors)
            print(f"ホットキーエラー: {combined}", file=sys.stderr, flush=True)
            self._set_feedback(errors[0], is_error=True)
            self._notifier.send("ホットキー登録エラー", combined, icon="dialog-error", urgent=True)

    def _init_lighting_ui(self) -> None:
        self._updating_lighting_ui = True
        try:
            if not self._lighting.is_supported:
                self.light_toggle.set_label("非対応")
                self.light_toggle.set_sensitive(False)
                self.light_toggle.set_tooltip_text("このカメラは UVC/V4L2 経由の照明制御に対応していません")
                self.light_scale.set_sensitive(False)
                self.light_scale.set_tooltip_text("このカメラは UVC/V4L2 経由の照度調整に対応していません")
                return

            try:
                enabled = self._lighting.get_enabled()
            except LightingError:
                enabled = False
            self.light_toggle.set_active(enabled)
            self.light_toggle.set_label("ON" if enabled else "OFF")
            self.light_toggle.set_sensitive(True)
            self.light_toggle.set_tooltip_text("カメラ照明のオン／オフを切り替え")

            if self._lighting.has_intensity and self._lighting.intensity_ctrl is not None:
                ic = self._lighting.intensity_ctrl
                self.light_scale.set_range(float(ic.minimum), float(ic.maximum))
                self.light_scale.set_increments(float(ic.step), float(max(ic.step * 5, 1)))
                try:
                    cur = self._lighting.get_intensity()
                except LightingError:
                    cur = ic.default_value
                self.light_scale.set_value(float(cur))
                self.light_scale.set_sensitive(enabled)
                self.light_scale.set_tooltip_text(f"照度調整 ({ic.name}: {ic.minimum}〜{ic.maximum})")
            else:
                self.light_scale.set_sensitive(False)
                self.light_scale.set_tooltip_text("このカメラは照度スライダーに対応していません（ON/OFFのみ）")
        finally:
            self._updating_lighting_ui = False

    def _on_light_toggled(self, button: Gtk.ToggleButton) -> None:
        if self._updating_lighting_ui or not self._lighting.is_supported:
            return
        enabled = button.get_active()
        try:
            self._lighting.set_enabled(enabled)
            button.set_label("ON" if enabled else "OFF")
            if self._lighting.has_intensity:
                self.light_scale.set_sensitive(enabled)
        except LightingError as exc:
            self._set_feedback(f"照明制御エラー: {exc}", is_error=True)
            print(f"照明エラー: {exc}", file=sys.stderr, flush=True)

    def _on_light_scale_changed(self, scale: Gtk.Scale) -> None:
        if self._updating_lighting_ui or not self._lighting.has_intensity:
            return
        try:
            self._lighting.set_intensity(int(round(scale.get_value())))
        except LightingError as exc:
            self._set_feedback(f"照度変更エラー: {exc}", is_error=True)
            print(f"照明エラー: {exc}", file=sys.stderr, flush=True)

    def _attach_pipeline(self, mode: CameraMode | None) -> None:
        self._selection_overlay.clear()
        self._drag_mode = None
        if self.pipeline is not None:
            self.pipeline.stop()
            child = self.video_overlay.get_child()
            if child is not None:
                self.video_overlay.remove(child)
            self.pipeline = None

        self.pipeline = PreviewPipeline(
            device=self.device,
            mode=mode,
            width=self.config.camera.width,
            height=self.config.camera.height,
            fps=self.config.camera.fps,
            sink_pref=self.sink_pref,
            on_negotiated=self._on_negotiated,
            on_error=self._on_pipeline_error,
        )
        widget = self.pipeline.preview_widget
        widget.set_hexpand(True)
        widget.set_vexpand(True)
        widget.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
            | Gdk.EventMask.SCROLL_MASK
        )
        widget.connect("button-press-event", self._on_video_button_press)
        widget.connect("motion-notify-event", self._on_video_motion)
        widget.connect("button-release-event", self._on_video_button_release)
        widget.connect("scroll-event", self._on_video_scroll)

        self.video_overlay.add(widget)
        widget.show()

    def start_preview(self) -> None:
        if self.pipeline is not None:
            self.pipeline.start()

    def stop_preview(self) -> None:
        self._selection_overlay.clear()
        if self.pipeline is not None:
            self.pipeline.stop()

    # --- Zoom helpers ---

    def _apply_zoom(self) -> None:
        if self.pipeline is not None:
            left, right, top, bottom = self.zoom.to_crop_margins(self._frame_w, self._frame_h)
            self.pipeline.set_crop(left, right, top, bottom)

        pct = int(round(self.zoom.zoom_factor * 100.0))
        self._updating_zoom_ui = True
        try:
            self.zoom_scale.set_value(float(pct))
            self.zoom_value_label.set_text(f"{pct}%")
            self.zoom_reset_button.set_sensitive(self.zoom.is_zoomed)
        finally:
            self._updating_zoom_ui = False

    def reset_zoom(self) -> None:
        self.zoom.reset()
        self._apply_zoom()

    def _widget_xy_to_video_uv(self, widget: Gtk.Widget, x: float, y: float) -> tuple[float, float]:
        alloc = widget.get_allocation()
        rx, ry, rw, rh = compute_video_rect(alloc.width, alloc.height, self._frame_w, self._frame_h)
        ux = (x - rx) / rw if rw > 0 else 0.0
        uy = (y - ry) / rh if rh > 0 else 0.0
        return (max(0.0, min(1.0, ux)), max(0.0, min(1.0, uy)))

    def _on_zoom_scale_changed(self, scale: Gtk.Scale) -> None:
        if self._updating_zoom_ui:
            return
        factor = scale.get_value() / 100.0
        self.zoom.set_zoom(factor)
        self._apply_zoom()

    def _on_zoom_reset_clicked(self, _button: Gtk.Button) -> None:
        self.reset_zoom()

    def _on_video_button_press(self, widget: Gtk.Widget, event: Gdk.EventButton) -> bool:
        if event.type == Gdk.EventType._2BUTTON_PRESS and event.button == 1:
            self._selection_overlay.clear()
            self._drag_mode = None
            self.reset_zoom()
            return True

        if event.type != Gdk.EventType.BUTTON_PRESS:
            return False

        shift_held = bool(event.state & Gdk.ModifierType.SHIFT_MASK)
        if event.button in (2, 3) or (event.button == 1 and shift_held):
            if self.zoom.is_zoomed:
                self._drag_mode = "pan"
                self._pan_last = (event.x, event.y)
                gdk_win = widget.get_window()
                if gdk_win is not None:
                    gdk_win.set_cursor(Gdk.Cursor.new_from_name(gdk_win.get_display(), "grabbing"))
            return True

        if event.button == 1:
            self._drag_mode = "select"
            self._drag_start = (event.x, event.y)
            return True

        return False

    def _on_video_motion(self, widget: Gtk.Widget, event: Gdk.EventMotion) -> bool:
        if self._drag_mode == "select":
            x0, y0 = self._drag_start
            x1, y1 = event.x, event.y
            if abs(x1 - x0) >= MIN_DRAG_PIXELS or abs(y1 - y0) >= MIN_DRAG_PIXELS:
                gdk_win = widget.get_window()
                if gdk_win is not None:
                    _ok, ox, oy = gdk_win.get_origin()
                    alloc = widget.get_allocation()
                    self._selection_overlay.update_selection(
                        ox, oy, alloc.width, alloc.height, x0, y0, x1, y1
                    )
            return True

        if self._drag_mode == "pan":
            lx, ly = self._pan_last
            self._pan_last = (event.x, event.y)
            alloc = widget.get_allocation()
            _rx, _ry, rw, rh = compute_video_rect(alloc.width, alloc.height, self._frame_w, self._frame_h)
            if rw > 0 and rh > 0:
                self.zoom.pan_by_viewport_delta((event.x - lx) / rw, (event.y - ly) / rh)
                self._apply_zoom()
            return True

        return False

    def _on_video_button_release(self, widget: Gtk.Widget, event: Gdk.EventButton) -> bool:
        if self._drag_mode == "select" and event.button == 1:
            self._selection_overlay.clear()
            self._drag_mode = None
            x0, y0 = self._drag_start
            x1, y1 = event.x, event.y
            if abs(x1 - x0) >= MIN_DRAG_PIXELS and abs(y1 - y0) >= MIN_DRAG_PIXELS:
                ux0, uy0 = self._widget_xy_to_video_uv(widget, x0, y0)
                ux1, uy1 = self._widget_xy_to_video_uv(widget, x1, y1)
                self.zoom.zoom_to_selection(ux0, uy0, ux1, uy1)
                self._apply_zoom()
            return True

        if self._drag_mode == "pan":
            self._drag_mode = None
            gdk_win = widget.get_window()
            if gdk_win is not None:
                gdk_win.set_cursor(None)
            return True

        return False

    def _on_video_scroll(self, widget: Gtk.Widget, event: Gdk.EventScroll) -> bool:
        if event.direction == Gdk.ScrollDirection.UP:
            step = 1.2
        elif event.direction == Gdk.ScrollDirection.DOWN:
            step = 1.0 / 1.2
        else:
            return False

        ux, uy = self._widget_xy_to_video_uv(widget, event.x, event.y)
        anchor = self.zoom.widget_to_frame(ux, uy)
        self.zoom.set_zoom(self.zoom.zoom_factor * step, center=anchor)
        self._apply_zoom()
        return True

    # --- Format & mode callbacks ---

    def _on_image_format_changed(self, combo: Gtk.ComboBoxText) -> None:
        active = combo.get_active_id()
        if active:
            self.config.output.image_format = active

    def _on_video_codec_changed(self, combo: Gtk.ComboBoxText) -> None:
        active = combo.get_active_id()
        if active:
            self.config.output.video_codec = active

    def _on_video_encoder_changed(self, combo: Gtk.ComboBoxText) -> None:
        active = combo.get_active_id()
        if active:
            self.config.output.video_encoder = active

    def _on_clipboard_mode_changed(self, combo: Gtk.ComboBoxText) -> None:
        active = combo.get_active_id()
        if active in CLIPBOARD_MODES:
            self.config.output.clipboard_mode = active

    def _set_recording_ui_locked(self, locked: bool) -> None:
        self.video_codec_combo.set_sensitive(not locked)
        self.video_encoder_combo.set_sensitive(not locked)
        self.mode_combo.set_sensitive(not locked)

    @property
    def is_recording(self) -> bool:
        return self._recorder is not None

    def toggle_recording(self) -> None:
        if self._recording_finalizing:
            return
        if self._recorder is None:
            self.start_recording()
        else:
            self.stop_recording()

    def start_recording(self) -> None:
        if self._recorder is not None or self._recording_finalizing:
            return
        if self.pipeline is None:
            self._set_feedback("録画失敗: パイプライン未起動", is_error=True)
            return

        caps = self.pipeline.get_unzoomed_caps()
        if caps is None:
            msg = "録画開始失敗: まだ映像フレームを受信していません。"
            self._set_feedback(msg, is_error=True)
            print(f"録画エラー: {msg}", file=sys.stderr, flush=True)
            return

        try:
            recorder = VideoRecorder(
                output_dir=self.config.output.resolved_directory,
                codec=self.config.output.video_codec,
                backend=self.config.output.video_encoder,
                caps=caps,
            )
        except CaptureError as exc:
            # Do NOT touch clipboard on failure
            self._set_feedback(f"録画開始失敗: {exc}", is_error=True)
            self._notifier.send("録画開始失敗", str(exc), icon="dialog-error", urgent=True)
            print(f"録画エラー: {exc}", file=sys.stderr, flush=True)
            return

        self._recorder = recorder
        self._rec_start_mono = time.monotonic()
        self.pipeline.set_frame_tap(recorder.push_buffer)
        self._set_recording_ui_locked(True)
        self._update_tray_recording_state(True)
        self.record_button.set_label("● 録画停止 (00:00)")
        self.set_title(f"[REC] {self._base_title}")
        self._set_feedback(f"録画中 ({recorder.spec.label})...", is_error=False)
        self._notifier.send(
            "録画開始",
            f"元画角で録画中です ({recorder.spec.label})\n停止: {self.config.hotkeys.record_toggle}",
            icon="media-record",
        )
        print(f"録画開始 ({recorder.spec.label}): {recorder.output_path}", flush=True)
        self._rec_timer_id = GLib.timeout_add(500, self._on_rec_timer_tick)

    def _on_rec_timer_tick(self) -> bool:
        if self._recorder is None:
            self._rec_timer_id = None
            return False
        elapsed = int(time.monotonic() - self._rec_start_mono)
        mins, secs = divmod(elapsed, 60)
        self.record_button.set_label(f"● 録画停止 ({mins:02d}:{secs:02d})")
        return True

    def stop_recording(self) -> None:
        if self._recorder is None or self._recording_finalizing:
            return
        recorder = self._recorder
        self._recorder = None
        self._recording_finalizing = True
        if self._rec_timer_id is not None:
            GLib.source_remove(self._rec_timer_id)
            self._rec_timer_id = None

        if self.pipeline is not None:
            self.pipeline.set_frame_tap(None)

        self.record_button.set_sensitive(False)
        self.record_button.set_label("録画保存中...")
        self._set_feedback("録画ファイルを確定中（EOS処理）...", is_error=False)

        def _finalize_worker() -> None:
            try:
                saved_path = recorder.stop_and_finalize()
            except CaptureError as exc:
                GLib.idle_add(self._on_record_failed, str(exc))
                return
            except Exception as exc:
                GLib.idle_add(self._on_record_failed, f"予期しない録画終了エラー: {exc}")
                return
            GLib.idle_add(self._on_record_succeeded, str(saved_path))

        threading.Thread(target=_finalize_worker, daemon=True).start()

    def _on_record_clicked(self, _button: Gtk.Button) -> None:
        self.toggle_recording()

    def _copy_saved_to_clipboard(self, path_str: str) -> str:
        mode = self.config.output.clipboard_mode
        self._clipboard.copy(Path(path_str), mode)
        return "ファイル本体をコピー済み" if mode == "file" else "パスをコピー済み"

    def _on_record_succeeded(self, path_str: str) -> bool:
        self._recording_finalizing = False
        self._set_recording_ui_locked(False)
        self._update_tray_recording_state(False)
        self.record_button.set_sensitive(True)
        self.record_button.set_label("録画開始")
        self.set_title(self._base_title)

        copied_note = self._copy_saved_to_clipboard(path_str)

        print(f"録画保存完了（{copied_note}）: {path_str}", flush=True)
        self._set_feedback(f"録画完了 ({copied_note}): {path_str}", is_error=False)
        self._notifier.send(
            "録画完了",
            f"保存しました（{copied_note}）:\n{path_str}",
            icon="video-x-generic",
        )
        return False

    def _on_record_failed(self, error_msg: str) -> bool:
        self._recording_finalizing = False
        self._set_recording_ui_locked(False)
        self._update_tray_recording_state(False)
        self.record_button.set_sensitive(True)
        self.record_button.set_label("録画開始")
        self.set_title(self._base_title)

        # IMPORTANT: Do NOT modify clipboard on recording failure!
        print(f"録画エラー: {error_msg}", file=sys.stderr, flush=True)
        self._set_feedback(f"録画失敗: {error_msg}", is_error=True)
        self._notifier.send("録画失敗", error_msg, icon="dialog-error", urgent=True)
        return False

    def _on_mode_changed(self, combo: Gtk.ComboBoxText) -> None:
        if self._switching_mode:
            return
        preset_key = combo.get_active_id()
        if preset_key not in CAPTURE_PRESETS:
            return

        w, h, fps, fmt_pref = CAPTURE_PRESETS[preset_key]
        self.config.camera.width = w
        self.config.camera.height = h
        self.config.camera.fps = fps

        mode, warning = select_capture_mode(
            modes=self.available_modes,
            width=w,
            height=h,
            fps=fps,
            format_pref=fmt_pref,
        )
        if warning:
            print(warning, file=sys.stderr, flush=True)

        self._switching_mode = True
        try:
            self.zoom.reset()
            self._apply_zoom()
            self.status_label.set_text(f"モード切替中: {MODE_LABELS[preset_key]}...")
            self._attach_pipeline(mode)
            self.start_preview()
        except CameraError as exc:
            self._set_feedback(f"モード切替失敗: {exc}", is_error=True)
            print(f"エラー: {exc}", file=sys.stderr, flush=True)
        finally:
            self._switching_mode = False

    # --- Capture & clipboard ---

    def capture_still(self) -> None:
        """Capture the latest preview frame (including current digital zoom) and save asynchronously."""
        if self.pipeline is None:
            self._set_feedback("撮影失敗: パイプライン未起動", is_error=True)
            return

        sample = self.pipeline.get_last_sample()
        if sample is None:
            msg = "撮影失敗: まだ映像フレームを受信していません。"
            self._set_feedback(msg, is_error=True)
            print(f"エラー: {msg}", file=sys.stderr, flush=True)
            return

        output_dir = self.config.output.resolved_directory
        image_format = self.config.output.image_format
        jpeg_quality = self.config.output.jpeg_quality

        def _worker() -> None:
            try:
                saved_path = save_still_image(
                    sample=sample,
                    output_dir=output_dir,
                    image_format=image_format,
                    jpeg_quality=jpeg_quality,
                )
            except CaptureError as exc:
                GLib.idle_add(self._on_capture_failed, str(exc))
                return
            except Exception as exc:
                GLib.idle_add(self._on_capture_failed, f"予期しない保存エラー: {exc}")
                return
            GLib.idle_add(self._on_capture_succeeded, str(saved_path))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_capture_clicked(self, _button: Gtk.Button) -> None:
        self.capture_still()

    def _on_capture_succeeded(self, path_str: str) -> bool:
        copied_note = self._copy_saved_to_clipboard(path_str)

        print(f"保存完了（{copied_note}）: {path_str}", flush=True)
        self._set_feedback(f"保存完了 ({copied_note}): {path_str}", is_error=False)
        self._notifier.send(
            "撮影完了",
            f"保存しました（{copied_note}）:\n{path_str}",
            icon="camera-photo",
        )
        return False

    def _on_capture_failed(self, error_msg: str) -> bool:
        # IMPORTANT: Do NOT modify clipboard on save failure!
        print(f"保存エラー: {error_msg}", file=sys.stderr, flush=True)
        self._set_feedback(f"保存失敗: {error_msg}", is_error=True)
        self._notifier.send("撮影失敗", error_msg, icon="dialog-error", urgent=True)
        return False

    def _set_feedback(self, text: str, is_error: bool) -> None:
        escaped = GLib.markup_escape_text(text)
        if is_error:
            self.feedback_label.set_markup(f'<span foreground="#e05252" weight="bold">{escaped}</span>')
        else:
            self.feedback_label.set_markup(f'<span foreground="#3da35d">{escaped}</span>')

    def _on_negotiated(self, info: NegotiatedFormat) -> bool:
        self._frame_w = info.width
        self._frame_h = info.height
        self._apply_zoom()
        print(f"カメラ: {info.device_path} ({info.device_name})", flush=True)
        print(f"実際の解像度: {info.summary()}", flush=True)
        self.status_label.set_text(
            f"{info.device_path} ({info.device_name}) | {info.summary()}"
        )
        self._base_title = f"USB Microscope Tool - {info.width}x{info.height} @ {info.fps_str}"
        self.set_title(f"[REC] {self._base_title}" if self.is_recording else self._base_title)
        return False

    def _on_pipeline_error(self, message: str) -> None:
        self._on_fatal_error(message)

    def cleanup_resources(self) -> None:
        if self._hotkeys is not None:
            self._hotkeys.stop()
            self._hotkeys = None
        if self._tray_icon is not None:
            self._tray_icon.set_visible(False)
            self._tray_icon = None
        self._clipboard.destroy()
        self._notifier.close()

    def _on_delete_event(self, _widget: Gtk.Widget, _event: object) -> bool:
        if self._recorder is not None:
            recorder = self._recorder
            self._recorder = None
            if self.pipeline is not None:
                self.pipeline.set_frame_tap(None)
            try:
                recorder.stop_and_finalize(timeout_sec=5.0)
            except CaptureError as exc:
                print(f"終了時の録画確定エラー: {exc}", file=sys.stderr, flush=True)
        self.cleanup_resources()
        self.stop_preview()
        self._selection_overlay.destroy()
        return False


class MicroscopeApp(Gtk.Application):
    """GTK Application managing preview lifecycle and exit status."""

    def __init__(
        self,
        config: AppConfig,
        device: CameraDevice,
        available_modes: list[CameraMode],
        initial_mode: CameraMode | None,
        initial_preset: str | None,
        sink_pref: str = "auto",
        enable_hotkeys: bool = True,
        auto_close_ms: int | None = None,
    ) -> None:
        super().__init__(application_id="local.jiusion.microscope_tool")
        self.config = config
        self.device = device
        self.available_modes = available_modes
        self.initial_mode = initial_mode
        self.initial_preset = initial_preset
        self.sink_pref = sink_pref
        self.enable_hotkeys = enable_hotkeys
        self.auto_close_ms = auto_close_ms
        self.window: MicroscopeWindow | None = None
        self.exit_code: int = 0

    def do_activate(self) -> None:
        if self.window is None:
            try:
                self.window = MicroscopeWindow(
                    app=self,
                    config=self.config,
                    device=self.device,
                    available_modes=self.available_modes,
                    initial_mode=self.initial_mode,
                    initial_preset=self.initial_preset,
                    sink_pref=self.sink_pref,
                    enable_hotkeys=self.enable_hotkeys,
                    on_fatal_error=self._on_fatal_error,
                )
                self.window.show_all()
                self.window.start_preview()
            except CameraError as exc:
                self._on_fatal_error(str(exc))
                return

            if self.auto_close_ms is not None and self.auto_close_ms > 0:
                GLib.timeout_add(self.auto_close_ms, self._on_auto_close)
        if self.window is not None:
            self.window.present()

    def do_shutdown(self) -> None:
        if self.window is not None:
            self.window.cleanup_resources()
            self.window.stop_preview()
        Gtk.Application.do_shutdown(self)

    def _on_fatal_error(self, message: str) -> None:
        print(f"エラー: {message}", file=sys.stderr, flush=True)
        self.exit_code = 1
        self.quit()

    def _on_auto_close(self) -> bool:
        if self.window is not None:
            self.window.cleanup_resources()
            self.window.stop_preview()
        self.quit()
        return False


def run_app(
    config: AppConfig,
    device: CameraDevice,
    available_modes: list[CameraMode],
    initial_mode: CameraMode | None,
    initial_preset: str | None = None,
    sink_pref: str = "auto",
    enable_hotkeys: bool = True,
    auto_close_ms: int | None = None,
) -> int:
    """Initialize GStreamer and run the GTK 3 preview application."""
    Gst.init(None)
    app = MicroscopeApp(
        config=config,
        device=device,
        available_modes=available_modes,
        initial_mode=initial_mode,
        initial_preset=initial_preset,
        sink_pref=sink_pref,
        enable_hotkeys=enable_hotkeys,
        auto_close_ms=auto_close_ms,
    )
    status = app.run(None)
    return app.exit_code if app.exit_code != 0 else status
