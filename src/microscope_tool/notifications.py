"""Desktop notifications (libnotify) for background capture/recording feedback."""

from __future__ import annotations

import gi

gi.require_version("Notify", "0.7")
from gi.repository import Notify


class Notifier:
    """Thin wrapper around libnotify that fails gracefully if notification daemon is unavailable."""

    def __init__(self, app_name: str = "USB Microscope Tool") -> None:
        self._available = False
        self._active_notification: Notify.Notification | None = None
        try:
            self._available = bool(Notify.init(app_name))
        except Exception:
            self._available = False

    def send(
        self,
        title: str,
        body: str,
        icon: str = "camera-photo",
        urgent: bool = False,
    ) -> None:
        if not self._available:
            return
        try:
            if self._active_notification is None:
                self._active_notification = Notify.Notification.new(title, body, icon)
            else:
                self._active_notification.update(title, body, icon)
            self._active_notification.set_urgency(
                Notify.Urgency.CRITICAL if urgent else Notify.Urgency.NORMAL
            )
            self._active_notification.show()
        except Exception:
            # Never break capture/recording flow if notification daemon is missing
            pass

    def close(self) -> None:
        if self._available:
            try:
                Notify.uninit()
            except Exception:
                pass
            self._available = False
