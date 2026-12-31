"""CLI entry point for USB microscope tool."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

from . import __version__
from .camera import (
    CAPTURE_PRESETS,
    CameraError,
    list_video_devices,
    normalize_device_path,
    query_device_modes,
    select_capture_mode,
    validate_camera_device,
)
from .config import DEFAULT_CONFIG_PATH, load_config


def _parse_resolution(value: str) -> tuple[int, int]:
    text = value.lower().strip()
    if "x" not in text:
        raise argparse.ArgumentTypeError(
            f"解像度は WIDTHxHEIGHT 形式で指定してください（例: 1920x1080）: {value}"
        )
    w_str, h_str = text.split("x", 1)
    try:
        w, h = int(w_str), int(h_str)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"解像度に数値以外が含まれています: {value}"
        ) from exc
    if w <= 0 or h <= 0:
        raise argparse.ArgumentTypeError(
            f"解像度は正の整数で指定してください: {value}"
        )
    return w, h


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="usb-microscope",
        description="USBデジタル顕微鏡の低遅延プレビュー・撮影・録画ツール。",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help=f"TOML 設定ファイルパス（既定: {DEFAULT_CONFIG_PATH}）",
    )
    parser.add_argument(
        "-d",
        "--device",
        type=str,
        default=None,
        help="カメラデバイス（例: /dev/video0 または 0）",
    )
    parser.add_argument(
        "-m",
        "--mode",
        choices=tuple(CAPTURE_PRESETS.keys()),
        default=None,
        help="動作モードプリセット: 1080p (高画質・H264) / 480p (低遅延・YUY2)",
    )
    parser.add_argument(
        "-r",
        "--resolution",
        type=_parse_resolution,
        default=None,
        metavar="WxH",
        help="希望解像度（例: 1920x1080, 2560x1440, 1280x720）",
    )
    parser.add_argument(
        "--fps",
        type=int,
        default=None,
        help="希望フレームレート（例: 30）",
    )
    parser.add_argument(
        "--format",
        choices=("auto", "mjpeg", "yuy2", "h264"),
        default=None,
        help="カメラ入力形式の優先設定（既定: モードに連動）",
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        type=Path,
        default=None,
        help="画像・動画の保存先フォルダ（既定: ~/Pictures/microscope）",
    )
    parser.add_argument(
        "--image-format",
        choices=("png", "jpeg"),
        default=None,
        help="静止画の初期圧縮方式（既定: png）",
    )
    parser.add_argument(
        "--clipboard-mode",
        choices=("path", "file"),
        default=None,
        help="クリップボード連携モード: path (フルパス・CLI/IDE型AI向け) / file (ファイル本体・Webチャット向け)",
    )
    parser.add_argument(
        "--capture-hotkey",
        type=str,
        default=None,
        help="静止画撮影のグローバルホットキー（例: '<Ctrl><Alt>p', 'F9'）",
    )
    parser.add_argument(
        "--record-hotkey",
        type=str,
        default=None,
        help="録画開始/停止のグローバルホットキー（例: '<Ctrl><Alt>r', 'F10'）",
    )
    parser.add_argument(
        "--no-hotkeys",
        action="store_true",
        help="X11 グローバルホットキー登録を無効化",
    )
    parser.add_argument(
        "--sink",
        choices=("auto", "xv", "gtk"),
        default="auto",
        help="プレビュー描画バックエンド（既定: auto=xvimagesink優先）",
    )
    parser.add_argument(
        "--list-devices",
        action="store_true",
        help="利用可能なカメラデバイス一覧を表示して終了",
    )
    parser.add_argument(
        "--list-formats",
        action="store_true",
        help="指定カメラの対応フォーマット・解像度一覧を表示して終了",
    )
    parser.add_argument(
        "--auto-close-ms",
        type=int,
        default=None,
        help="指定ミリ秒後に自動終了（動作確認用）",
    )
    return parser


def _print_devices() -> int:
    devices = list_video_devices(capture_only=True)
    if not devices:
        print("利用可能なカメラデバイスが見つかりませんでした。")
        return 1
    print("利用可能なカメラデバイス:")
    for dev in devices:
        print(f"  {dev.path}: {dev.name}")
    return 0


def _print_formats(device_path: str) -> int:
    dev = validate_camera_device(device_path)
    modes = query_device_modes(dev.path)
    print(f"対応フォーマット: {dev.path} ({dev.name})")
    if not modes:
        print("  (対応フォーマットを取得できませんでした)")
        return 0
    for m in modes:
        fps_str = ", ".join(
            f"{int(f)}" if f.is_integer() else f"{f:.1f}" for f in m.fps_list
        )
        print(f"  {m.media_type:6s} {m.width:4d}x{m.height:<4d}  fps: {fps_str or '?'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.list_devices:
        return _print_devices()

    config = load_config(args.config)
    if args.device is not None:
        config.camera.device = normalize_device_path(args.device)
    else:
        config.camera.device = normalize_device_path(config.camera.device)

    # Determine preset vs explicit resolution/format
    preset_key: str | None = args.mode
    if preset_key is None and args.resolution is None and args.format is None:
        # Default to 1080p preset (1920x1080 H.264) when no explicit resolution/format is given
        if config.camera.width == 640 and config.camera.height == 480:
            preset_key = "480p"
        elif config.camera.width == 1920 and config.camera.height == 1080:
            preset_key = "1080p"

    format_pref = "auto"
    if preset_key in CAPTURE_PRESETS:
        pw, ph, pfps, pfmt = CAPTURE_PRESETS[preset_key]
        config.camera.width = pw
        config.camera.height = ph
        config.camera.fps = pfps
        format_pref = pfmt

    if args.resolution is not None:
        config.camera.width, config.camera.height = args.resolution
        preset_key = None
    if args.fps is not None:
        config.camera.fps = args.fps
    if args.format is not None:
        format_pref = args.format
        if args.mode is None:
            preset_key = None

    if args.output_dir is not None:
        config.output.directory = str(args.output_dir)
    if args.image_format is not None:
        config.output.image_format = args.image_format
    if args.clipboard_mode is not None:
        config.output.clipboard_mode = args.clipboard_mode
    if args.capture_hotkey is not None:
        config.hotkeys.capture = args.capture_hotkey
    if args.record_hotkey is not None:
        config.hotkeys.record_toggle = args.record_hotkey

    try:
        if args.list_formats:
            return _print_formats(config.camera.device)

        device = validate_camera_device(config.camera.device)
        modes = query_device_modes(device.path)
        mode, warning = select_capture_mode(
            modes=modes,
            width=config.camera.width,
            height=config.camera.height,
            fps=config.camera.fps,
            format_pref=format_pref,
        )
        if warning:
            print(warning, file=sys.stderr, flush=True)
    except CameraError as exc:
        print(f"エラー: {exc}", file=sys.stderr, flush=True)
        return 1

    from .app import run_app

    return run_app(
        config=config,
        device=device,
        available_modes=modes,
        initial_mode=mode,
        initial_preset=preset_key,
        sink_pref=args.sink,
        enable_hotkeys=not args.no_hotkeys,
        auto_close_ms=args.auto_close_ms,
    )


if __name__ == "__main__":
    sys.exit(main())
