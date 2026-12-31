"""Still image capture, unique filename generation, and PNG/JPEG encoding."""

from __future__ import annotations

from datetime import datetime
import errno
import os
from pathlib import Path

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst

IMAGE_FORMATS: dict[str, tuple[str, str]] = {
    "png": ("PNG (可逆・高画質)", ".png"),
    "jpeg": ("JPEG (軽量)", ".jpg"),
}


class CaptureError(Exception):
    """User-facing error raised when capturing or saving an image fails."""


def generate_unique_path(output_dir: Path, extension: str, now: datetime | None = None) -> tuple[Path, int]:
    """Atomically create and return (path, fd) with timestamp+ms and collision suffix.

    Uses O_CREAT | O_EXCL so rapid-fire captures can never overwrite an existing file.
    """
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
    except PermissionError as exc:
        raise CaptureError(f"保存先フォルダを作成できません（権限不足）: {output_dir}") from exc
    except OSError as exc:
        raise CaptureError(f"保存先フォルダの準備に失敗しました: {output_dir} ({exc.strerror or exc})") from exc

    ts = now if now is not None else datetime.now()
    ms = ts.microsecond // 1000
    base = ts.strftime("%Y%m%d_%H%M%S") + f"_{ms:03d}"

    for seq in range(1000):
        name = f"{base}{extension}" if seq == 0 else f"{base}_{seq:03d}{extension}"
        candidate = output_dir / name
        try:
            fd = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            return candidate.resolve(), fd
        except FileExistsError:
            continue
        except PermissionError as exc:
            raise CaptureError(f"保存先に書き込めません（権限不足）: {output_dir}") from exc
        except OSError as exc:
            if exc.errno == errno.EACCES or exc.errno == errno.EROFS:
                raise CaptureError(f"保存先に書き込めません（書き込み不可）: {output_dir}") from exc
            raise CaptureError(f"ファイル作成に失敗しました: {candidate} ({exc.strerror or exc})") from exc

    raise CaptureError(f"一意なファイル名を生成できませんでした: {output_dir}")


def encode_sample_to_bytes(
    sample: Gst.Sample,
    image_format: str = "png",
    jpeg_quality: int = 95,
) -> bytes:
    """Encode a Gst.Sample (raw video frame) to PNG or JPEG bytes using GStreamer."""
    Gst.init(None)
    caps = sample.get_caps()
    buf = sample.get_buffer()
    if caps is None or buf is None:
        raise CaptureError("カメラ映像フレームを取得できませんでした。")

    fmt = image_format.lower()
    if fmt == "png":
        enc_desc = "pngenc snapshot=true compression-level=3"
    elif fmt in ("jpeg", "jpg"):
        q = max(1, min(100, int(jpeg_quality)))
        enc_desc = f"jpegenc snapshot=true quality={q}"
    else:
        raise CaptureError(f"未対応の静止画フォーマットです: {image_format}")

    pipeline_desc = (
        f"appsrc name=src is-live=false format=time ! "
        f"videoconvert ! {enc_desc} ! appsink name=sink sync=false max-buffers=1"
    )
    pipe = Gst.parse_launch(pipeline_desc)
    appsrc = pipe.get_by_name("src")
    appsink = pipe.get_by_name("sink")
    if appsrc is None or appsink is None:
        pipe.set_state(Gst.State.NULL)
        raise CaptureError("静止画エンコード用パイプラインの構築に失敗しました。")

    appsrc.set_property("caps", caps)
    try:
        ret = pipe.set_state(Gst.State.PLAYING)
        if ret == Gst.StateChangeReturn.FAILURE:
            raise CaptureError("静止画エンコーダの起動に失敗しました。")

        # Push a copy of the buffer so we don't mutate the live preview buffer
        buf_copy = buf.copy()
        flow = appsrc.emit("push-buffer", buf_copy)
        if flow != Gst.FlowReturn.OK:
            raise CaptureError(f"フレームのエンコード入力に失敗しました ({flow.value_nick}).")
        appsrc.emit("end-of-stream")

        out_sample = appsink.emit("try-pull-sample", 5 * Gst.SECOND)
        if out_sample is None:
            raise CaptureError("静止画のエンコードがタイムアウトしました。")

        out_buf = out_sample.get_buffer()
        if out_buf is None:
            raise CaptureError("エンコード結果のバッファが空です。")
        ok, map_info = out_buf.map(Gst.MapFlags.READ)
        if not ok:
            raise CaptureError("エンコード結果の読み取りに失敗しました。")
        try:
            return bytes(map_info.data)
        finally:
            out_buf.unmap(map_info)
    finally:
        pipe.set_state(Gst.State.NULL)


def save_still_image(
    sample: Gst.Sample,
    output_dir: Path,
    image_format: str = "png",
    jpeg_quality: int = 95,
) -> Path:
    """Encode sample and save atomically to output_dir. Returns absolute Path."""
    fmt = image_format.lower()
    if fmt == "jpg":
        fmt = "jpeg"
    if fmt not in IMAGE_FORMATS:
        raise CaptureError(f"未対応の静止画フォーマットです: {image_format}")
    _label, ext = IMAGE_FORMATS[fmt]

    # Encode first so we don't leave empty files on encoding error
    encoded = encode_sample_to_bytes(sample, image_format=fmt, jpeg_quality=jpeg_quality)
    if not encoded:
        raise CaptureError("エンコードされた画像データが空でした。")

    dest_path, fd = generate_unique_path(output_dir, ext)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(encoded)
            f.flush()
            os.fsync(f.fileno())
    except OSError as exc:
        try:
            dest_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise CaptureError(
            f"画像ファイルの書き込みに失敗しました: {dest_path} ({exc.strerror or exc})"
        ) from exc

    return dest_path
