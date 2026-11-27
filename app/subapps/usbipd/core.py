from __future__ import annotations

from PySide6.QtWidgets import QApplication, QStyle, QWidget

from app.core.base_subapp import BaseSubApp, CommandDef, SubAppState


class UsbipdSubApp(BaseSubApp):
    id = "usbipd"
    name = "USB → WSL"
    hidden = False
    _icon_char = "⇄"

    def __init__(self) -> None:
        super().__init__()
        self.icon = QApplication.style().standardIcon(QStyle.SP_DriveNetIcon)
        self._panel: QWidget | None = None

    def create_body(self) -> QWidget:
        from app.subapps.usbipd.ui import UsbipdPanel
        self._panel = UsbipdPanel()
        self._panel.status_changed.connect(self.status_changed)
        return self._panel

    def get_commands(self) -> list[CommandDef]:
        return [
            CommandDef("usbipd.primary", "USB → WSL: attach / detach selected device",
                       lambda: self._call("primary_action")),
            CommandDef("usbipd.detach_all", "USB → WSL: detach all devices",
                       lambda: self._call("detach_all")),
            CommandDef("usbipd.refresh", "USB → WSL: rescan devices",
                       lambda: self._call("refresh")),
        ]

    def on_activated(self) -> None:
        self.state_changed.emit(SubAppState.READY)
        self.status_changed.emit("USB → WSL")

    def shutdown(self) -> None:
        # Kill the auto-attach / keep-alive children we started.
        if self._panel is not None:
            self._panel.shutdown()  # type: ignore[attr-defined]
