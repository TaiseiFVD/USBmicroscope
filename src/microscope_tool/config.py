"""Configuration loading using Python stdlib tomllib."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import tomllib

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "usb-microscope-tool" / "config.toml"


@dataclass
class CameraConfig:
    device: str = "/dev/video0"
    width: int = 1920
    height: int = 1080
    fps: int = 30


@dataclass
class OutputConfig:
    directory: str = "~/Pictures/microscope"
    image_format: str = "png"
    jpeg_quality: int = 95
    video_codec: str = "h264"
    video_encoder: str = "auto"
    clipboard_mode: str = "path"  # "path" (local AI) | "file" (cloud AI)

    @property
    def resolved_directory(self) -> Path:
        return Path(self.directory).expanduser()


@dataclass
class HotkeyConfig:
    capture: str = "<Ctrl><Alt>p"
    record_toggle: str = "<Ctrl><Alt>r"


@dataclass
class AppConfig:
    camera: CameraConfig = field(default_factory=CameraConfig)
    output: OutputConfig = field(default_factory=OutputConfig)
    hotkeys: HotkeyConfig = field(default_factory=HotkeyConfig)


def load_config(path: Path | None = None) -> AppConfig:
    """Load configuration from TOML file if it exists, otherwise return defaults."""
    config = AppConfig()
    config_path = path if path is not None else DEFAULT_CONFIG_PATH
    if not config_path.is_file():
        return config

    with config_path.open("rb") as f:
        data = tomllib.load(f)

    cam = data.get("camera", {})
    if isinstance(cam, dict):
        config.camera = CameraConfig(
            device=str(cam.get("device", config.camera.device)),
            width=int(cam.get("width", config.camera.width)),
            height=int(cam.get("height", config.camera.height)),
            fps=int(cam.get("fps", config.camera.fps)),
        )

    out = data.get("output", {})
    if isinstance(out, dict):
        config.output = OutputConfig(
            directory=str(out.get("directory", config.output.directory)),
            image_format=str(out.get("image_format", config.output.image_format)),
            jpeg_quality=int(out.get("jpeg_quality", config.output.jpeg_quality)),
            video_codec=str(out.get("video_codec", config.output.video_codec)),
            video_encoder=str(out.get("video_encoder", config.output.video_encoder)),
            clipboard_mode=str(out.get("clipboard_mode", config.output.clipboard_mode)),
        )

    hk = data.get("hotkeys", {})
    if isinstance(hk, dict):
        config.hotkeys = HotkeyConfig(
            capture=str(hk.get("capture", config.hotkeys.capture)),
            record_toggle=str(hk.get("record_toggle", config.hotkeys.record_toggle)),
        )

    return config
