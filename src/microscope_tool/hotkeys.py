"""X11 global hotkey registration and event listener using python-xlib."""

from __future__ import annotations

from dataclasses import dataclass
import os
import re
import select
import threading
from typing import Callable

from Xlib import X, XK, display as xdisplay, error as xerror

# Ignore CapsLock (LockMask) and NumLock (Mod2Mask) when matching key presses
_LOCK_MASKS = (
    0,
    X.LockMask,
    X.Mod2Mask,
    X.LockMask | X.Mod2Mask,
)
_MODIFIER_FILTER = X.ShiftMask | X.ControlMask | X.Mod1Mask | X.Mod4Mask

_MOD_ALIASES: dict[str, int] = {
    "ctrl": X.ControlMask,
    "control": X.ControlMask,
    "primary": X.ControlMask,
    "alt": X.Mod1Mask,
    "mod1": X.Mod1Mask,
    "shift": X.ShiftMask,
    "super": X.Mod4Mask,
    "win": X.Mod4Mask,
    "meta": X.Mod4Mask,
    "mod4": X.Mod4Mask,
}

_KEY_ALIASES: dict[str, str] = {
    "enter": "Return",
    "return": "Return",
    "esc": "Escape",
    "escape": "Escape",
    "space": "space",
    "tab": "Tab",
    "backspace": "BackSpace",
    "del": "Delete",
    "delete": "Delete",
    "print": "Print",
    "prtsc": "Print",
}

_ANGLE_MOD_RE = re.compile(r"<([^>]+)>")


class HotkeyError(Exception):
    """Raised when a hotkey specification is invalid or conflicts on X11."""


@dataclass(frozen=True)
class ParsedHotkey:
    spec: str
    modifiers: int
    keysym: int


def parse_hotkey_spec(spec: str) -> ParsedHotkey:
    """Parse hotkey string like '<Ctrl><Alt>p', 'Ctrl+Alt+P', or 'F9'."""
    raw = spec.strip()
    if not raw:
        raise HotkeyError("ホットキー指定が空です。")

    modifiers = 0
    if "<" in raw and ">" in raw:
        mod_tokens = _ANGLE_MOD_RE.findall(raw)
        key_part = _ANGLE_MOD_RE.sub("", raw).strip()
    elif "+" in raw:
        parts = [p.strip() for p in raw.split("+") if p.strip()]
        if not parts:
            raise HotkeyError(f"無効なホットキー指定です: {spec}")
        mod_tokens = parts[:-1]
        key_part = parts[-1]
    else:
        mod_tokens = []
        key_part = raw

    for tok in mod_tokens:
        key = tok.lower().strip()
        if key not in _MOD_ALIASES:
            raise HotkeyError(f"不明な修飾キー '{tok}' が含まれています: {spec}")
        modifiers |= _MOD_ALIASES[key]

    if not key_part:
        raise HotkeyError(f"キー名が指定されていません: {spec}")

    normalized_key = _KEY_ALIASES.get(key_part.lower(), key_part)
    keysym = XK.string_to_keysym(normalized_key)
    if keysym == 0 and len(normalized_key) == 1:
        keysym = XK.string_to_keysym(normalized_key.lower())
    if keysym == 0:
        # Try capitalized function keys like f9 -> F9
        keysym = XK.string_to_keysym(normalized_key.upper())
    if keysym == 0:
        raise HotkeyError(f"認識できないキー名 '{key_part}' です: {spec}")

    return ParsedHotkey(spec=raw, modifiers=modifiers, keysym=keysym)


class GlobalHotkeyManager:
    """Registers X11 global hotkeys on the root window and dispatches callbacks."""

    def __init__(self, dispatch: Callable[[Callable[[], None]], None]) -> None:
        """Create manager. `dispatch(fn)` schedules `fn` on the main UI thread."""
        self._dispatch = dispatch
        self._display: xdisplay.Display | None = None
        self._root = None
        self._bindings: dict[tuple[int, int], tuple[str, Callable[[], None]]] = {}
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._wake_r: int | None = None
        self._wake_w: int | None = None

    def open(self) -> None:
        if self._display is not None:
            return
        try:
            self._display = xdisplay.Display()
            self._root = self._display.screen().root
            self._root.change_attributes(event_mask=X.KeyPressMask)
            self._display.flush()
        except Exception as exc:
            self._display = None
            self._root = None
            raise HotkeyError(f"X11 ディスプレイへの接続に失敗しました: {exc}") from exc

    def register(self, spec: str, callback: Callable[[], None]) -> None:
        """Register a single global hotkey. Raises HotkeyError on parse error or X11 conflict."""
        self.open()
        assert self._display is not None and self._root is not None

        parsed = parse_hotkey_spec(spec)
        keycode = self._display.keysym_to_keycode(parsed.keysym)
        if keycode == 0:
            raise HotkeyError(f"キーコードを取得できませんでした: {spec}")

        key_id = (keycode, parsed.modifiers)
        if key_id in self._bindings:
            raise HotkeyError(f"ホットキー '{spec}' が他のアクションと重複しています。")

        grabbed_masks: list[int] = []
        for lock_mask in _LOCK_MASKS:
            catcher = xerror.CatchError(xerror.BadAccess)
            self._root.grab_key(
                keycode,
                parsed.modifiers | lock_mask,
                True,
                X.GrabModeAsync,
                X.GrabModeAsync,
                onerror=catcher,
            )
            self._display.sync()
            if catcher.get_error() is not None:
                # Roll back any lock-mask variants already grabbed for this key
                for prev_mask in grabbed_masks:
                    self._root.ungrab_key(keycode, parsed.modifiers | prev_mask)
                self._display.sync()
                raise HotkeyError(
                    f"グローバルホットキー '{spec}' の登録に失敗しました"
                    "（他アプリまたはデスクトップ環境と競合しています）。"
                    "設定ファイルまたは CLI オプションで割り当てを変更してください。"
                )
            grabbed_masks.append(lock_mask)

        self._bindings[key_id] = (spec, callback)

    def start(self) -> None:
        if self._display is None or self._thread is not None:
            return
        self._stop_event.clear()
        self._wake_r, self._wake_w = os.pipe()
        self._thread = threading.Thread(target=self._run_loop, name="x11-hotkeys", daemon=True)
        self._thread.start()

    def _run_loop(self) -> None:
        assert self._display is not None and self._wake_r is not None
        x_fd = self._display.fileno()
        while not self._stop_event.is_set():
            try:
                readable, _, _ = select.select([x_fd, self._wake_r], [], [])
            except (OSError, ValueError):
                break
            if self._wake_r in readable:
                try:
                    os.read(self._wake_r, 64)
                except OSError:
                    pass
                if self._stop_event.is_set():
                    break
            if x_fd in readable:
                while self._display.pending_events():
                    ev = self._display.next_event()
                    if ev.type == X.KeyPress:
                        clean_mod = ev.state & _MODIFIER_FILTER
                        entry = self._bindings.get((ev.detail, clean_mod))
                        if entry is not None:
                            _spec, cb = entry
                            self._dispatch(cb)

    def stop(self) -> None:
        self._stop_event.set()
        if self._wake_w is not None:
            try:
                os.write(self._wake_w, b"x")
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None
        for fd in (self._wake_r, self._wake_w):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self._wake_r = None
        self._wake_w = None

        if self._display is not None and self._root is not None:
            try:
                for keycode, mods in list(self._bindings.keys()):
                    for lock_mask in _LOCK_MASKS:
                        self._root.ungrab_key(keycode, mods | lock_mask)
                self._display.sync()
                self._display.close()
            except Exception:
                pass
        self._bindings.clear()
        self._display = None
        self._root = None
