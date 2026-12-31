"""X11 clipboard helper supporting full-path mode (local AI) and file-content mode (cloud AI)."""

from __future__ import annotations

from pathlib import Path

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GdkPixbuf, Gtk

CLIPBOARD_MODES: dict[str, str] = {
    "path": "フルパス (CLI・IDE型AI)",
    "file": "ファイル本体 (Webチャット)",
}

_TARGET_IMAGE_PNG = 1
_TARGET_IMAGE_JPEG = 2
_TARGET_URI_LIST = 3
_TARGET_GNOME_COPIED = 4


class ClipboardManager:
    """Manages X11 CLIPBOARD ownership for both plain-text path and file/image payloads."""

    def __init__(self) -> None:
        self._owner = Gtk.Invisible()
        self._owner.realize()
        self._owner.connect("selection-get", self._on_selection_get)
        self._current_path: Path | None = None
        self._current_bytes: bytes = b""
        self._current_mime: str = ""
        self._png_fallback_bytes: bytes | None = None

    def copy_path(self, path: Path) -> None:
        """Copy absolute file path as plain text (for local AI / terminal)."""
        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        clipboard.set_text(str(path.resolve()), -1)

    def copy_file(self, path: Path) -> None:
        """Copy file itself onto X11 CLIPBOARD (image bytes + URI list for cloud AI & apps)."""
        resolved = path.resolve()
        suffix = resolved.suffix.lower()
        self._current_path = resolved
        self._png_fallback_bytes = None

        targets: list[Gtk.TargetEntry] = []
        if suffix == ".png":
            self._current_bytes = resolved.read_bytes()
            self._current_mime = "image/png"
            targets.append(Gtk.TargetEntry.new("image/png", 0, _TARGET_IMAGE_PNG))
        elif suffix in (".jpg", ".jpeg"):
            self._current_bytes = resolved.read_bytes()
            self._current_mime = "image/jpeg"
            targets.append(Gtk.TargetEntry.new("image/jpeg", 0, _TARGET_IMAGE_JPEG))
            # Also advertise image/png because some web apps prefer image/png on paste
            targets.append(Gtk.TargetEntry.new("image/png", 0, _TARGET_IMAGE_PNG))
        else:
            self._current_bytes = b""
            self._current_mime = ""

        # Advertise file URI targets for browsers (video/file paste) and file managers
        targets.append(Gtk.TargetEntry.new("text/uri-list", 0, _TARGET_URI_LIST))
        targets.append(
            Gtk.TargetEntry.new("x-special/gnome-copied-files", 0, _TARGET_GNOME_COPIED)
        )

        Gtk.selection_clear_targets(self._owner, Gdk.SELECTION_CLIPBOARD)
        Gtk.selection_add_targets(self._owner, Gdk.SELECTION_CLIPBOARD, targets)
        Gtk.selection_owner_set(self._owner, Gdk.SELECTION_CLIPBOARD, Gdk.CURRENT_TIME)

    def copy(self, path: Path, mode: str) -> None:
        if mode == "file":
            self.copy_file(path)
        else:
            self.copy_path(path)

    def _get_png_bytes(self) -> bytes:
        if self._current_mime == "image/png":
            return self._current_bytes
        if self._png_fallback_bytes is None and self._current_path is not None:
            pixbuf = GdkPixbuf.Pixbuf.new_from_file(str(self._current_path))
            ok, data = pixbuf.save_to_bufferv("png", [], [])
            self._png_fallback_bytes = bytes(data) if ok else b""
        return self._png_fallback_bytes or b""

    def _on_selection_get(
        self,
        _widget: Gtk.Widget,
        selection_data: Gtk.SelectionData,
        info: int,
        _time: int,
    ) -> None:
        if self._current_path is None:
            return
        uri = self._current_path.as_uri()
        if info == _TARGET_IMAGE_PNG:
            data = self._get_png_bytes()
            if data:
                selection_data.set(Gdk.Atom.intern("image/png", False), 8, data)
        elif info == _TARGET_IMAGE_JPEG:
            if self._current_bytes:
                selection_data.set(Gdk.Atom.intern("image/jpeg", False), 8, self._current_bytes)
        elif info == _TARGET_URI_LIST:
            selection_data.set_uris([uri])
        elif info == _TARGET_GNOME_COPIED:
            payload = f"copy\n{uri}".encode("utf-8")
            selection_data.set(
                Gdk.Atom.intern("x-special/gnome-copied-files", False),
                8,
                payload,
            )

    def destroy(self) -> None:
        self._owner.destroy()
