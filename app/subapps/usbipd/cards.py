"""Widgets of the USB → WSL page. The panel (ui.py) owns the state and logic;
these cards only display it and emit what the user asked for."""
from __future__ import annotations

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QFont, QGuiApplication
from PySide6.QtWidgets import (
    QComboBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from app.core.settings_store import settings_store
from app.subapps.usbipd.model import UsbDevice, UsbState, WslDistro
from app.subapps.usbipd.snippets import DEFAULT_IMAGE, DEFAULT_TARGET, JTAG_TARGETS
from app.subapps.usbipd.wsl_setup import Check
from app.ui.widgets import Card, ElidedLabel, badge, button, field_label, repolish

EM_DASH = "—"


def _hint(text: str = "") -> QLabel:
    lbl = QLabel(text)
    lbl.setObjectName("Hint")
    lbl.setWordWrap(True)
    return lbl


def _set_badge(lbl: QLabel, text: str, kind: str) -> None:
    lbl.setText(text)
    if lbl.property("kind") != kind:
        lbl.setProperty("kind", kind)
        repolish(lbl)
    lbl.setVisible(bool(text))


# status kind -> (badge text, badge kind)
STATUS_BADGES = {
    "ok": ("OK", "live"),
    "fix": ("TO DO", "rec"),
    "warn": ("NOTE", "esp"),
    "busy": ("…", ""),
    "": ("", ""),
}


class DeviceItem(QWidget):
    """[●] description            [vendor] [state]
           bus id · vid:pid"""

    def __init__(self, dev: UsbDevice, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("PortItem")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 7, 10, 7)
        lay.setSpacing(1)
        top = QHBoxLayout()
        top.setSpacing(6)
        state = dev.state
        dot = QLabel("●")
        dot.setObjectName("PortDot")
        dot.setProperty("state", {UsbState.ATTACHED: "live",
                                  UsbState.SHARED: "open"}.get(state, ""))
        top.addWidget(dot)
        name = ElidedLabel(dev.description, Qt.ElideRight)
        name.setObjectName("PortName")
        top.addWidget(name, 1)
        if dev.vendor is not None:
            top.addWidget(badge(*dev.vendor))
        state_badge = {
            UsbState.ATTACHED: ("WSL", "live"),
            UsbState.SHARED: ("shared", ""),
            UsbState.OFFLINE: ("unplugged", ""),
        }.get(state)
        if state_badge is not None:
            top.addWidget(badge(*state_badge))
        lay.addLayout(top)
        where = dev.busid or "not plugged in"
        desc = ElidedLabel(f"{where}  ·  {dev.hardware_id or 'unknown id'}", Qt.ElideRight)
        desc.setObjectName("PortDesc")
        lay.addWidget(desc)


class SnippetTabs(QTabWidget):
    """Tabs of read-only monospace text; each tab may carry extra widgets
    above its text (e.g. the docker run image field)."""

    def __init__(self, settings_key: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._key = settings_key
        self._edits: list[QPlainTextEdit] = []
        self.currentChanged.connect(lambda i: settings_store.set(self._key, i))

    def add(self, title: str, top: QWidget | None = None) -> int:
        page = QWidget()
        page.setObjectName("Plain")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 4, 0, 0)
        lay.setSpacing(6)
        if top is not None:
            lay.addWidget(top)
        edit = QPlainTextEdit()
        edit.setObjectName("Console")
        edit.setReadOnly(True)
        edit.setFont(QFont("Consolas", 9))
        edit.setLineWrapMode(QPlainTextEdit.NoWrap)
        edit.setMinimumHeight(230)
        lay.addWidget(edit, 1)
        self._edits.append(edit)
        return self.addTab(page, title)

    def restore(self) -> None:
        idx = int(settings_store.get(self._key, 0) or 0)
        if 0 <= idx < self.count():
            self.setCurrentIndex(idx)

    def set_text(self, index: int, text: str) -> None:
        edit = self._edits[index]
        if edit.toPlainText() != text:
            edit.setPlainText(text)

    def current_text(self) -> str:
        return self._edits[self.currentIndex()].toPlainText()


def copy_button(get_text) -> QWidget:
    btn = button("Copy", tip="Copy this text")

    def copy() -> None:
        QGuiApplication.clipboard().setText(get_text())
        btn.setText("Copied ✓")
        QTimer.singleShot(1500, lambda: btn.setText("Copy"))

    btn.clicked.connect(copy)
    return btn


class StatusLine(QWidget):
    """[BADGE] explanatory text."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Plain")
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.badge = badge("")
        row.addWidget(self.badge, 0, Qt.AlignTop)
        self.text = QLabel("")
        self.text.setWordWrap(True)
        self.text.setTextFormat(Qt.PlainText)
        row.addWidget(self.text, 1)

    def set(self, kind: str, text: str) -> None:
        _set_badge(self.badge, *STATUS_BADGES.get(kind, ("", "")))
        self.text.setText(text)


# ---------------------------------------------------------------------------


class SetupCard(Card):
    """WSL side: distro, usbipd/WSL facts, and the prerequisite checklist."""

    distro_changed = Signal(str)
    recheck_requested = Signal()
    fix_requested = Signal()
    restart_requested = Signal()
    install_requested = Signal()
    shell_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__("WSL setup", parent)
        self.header.addWidget(button("⟳", self.recheck_requested.emit,
                                     tip="Check again", name="IconBtn"))
        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(4)
        grid.addWidget(field_label("WSL distro"), 0, 0)
        self.distro_combo = QComboBox()
        self.distro_combo.setToolTip(
            "The distro your Docker runs in. All WSL 2 distros share one kernel,\n"
            "so an attached device shows up in each; this one is checked and set up.")
        self.distro_combo.currentIndexChanged.connect(
            lambda _i: self.distro_changed.emit(self.distro_name()))
        grid.addWidget(self.distro_combo, 1, 0)
        self.values: dict[str, ElidedLabel] = {}
        for col, (key, caption) in enumerate(
                (("usbipd", "usbipd-win"), ("wsl", "WSL"), ("rights", "Windows rights")), 1):
            grid.addWidget(field_label(caption), 0, col)
            value = ElidedLabel(EM_DASH)
            value.setObjectName("StatValue")
            grid.addWidget(value, 1, col)
            self.values[key] = value
        for c in range(4):
            grid.setColumnStretch(c, 1)
        self.body.addLayout(grid)

        self._checks_box = QGridLayout()
        self._checks_box.setHorizontalSpacing(10)
        self._checks_box.setVerticalSpacing(5)
        self._checks_box.setColumnStretch(2, 1)
        self.body.addLayout(self._checks_box)
        self._checks_hint = _hint("")
        self.body.addWidget(self._checks_hint)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.fix_btn = button("Fix WSL setup", self.fix_requested.emit, name="PrimaryBtn",
                              tip="Apply the missing items as root inside WSL (asks first)")
        self.fix_btn.setProperty("compact", True)
        self.restart_btn = button("Restart WSL…", self.restart_requested.emit,
                                  tip="wsl --terminate <distro>: needed after enabling "
                                      "systemd or changing your groups")
        self.install_btn = button("Install usbipd-win", self.install_requested.emit,
                                  tip="winget install --exact dorssel.usbipd-win")
        self.shell_btn = button("Open WSL shell", self.shell_requested.emit,
                                tip="Open a terminal in the selected distro")
        for b in (self.fix_btn, self.restart_btn):
            row.addWidget(b)
        row.addStretch(1)
        row.addWidget(self.install_btn)
        row.addWidget(self.shell_btn)
        self.body.addLayout(row)
        self.restart_btn.hide()
        self.fix_btn.hide()

    # -- distros ---------------------------------------------------------

    def set_distros(self, usable: list[WslDistro], selected: str) -> None:
        names = [d.name for d in usable]
        if names == [self.distro_combo.itemData(i) for i in range(self.distro_combo.count())]:
            return
        self.distro_combo.blockSignals(True)
        self.distro_combo.clear()
        for d in usable:
            self.distro_combo.addItem(d.name + ("  (default)" if d.default else ""), d.name)
        idx = self.distro_combo.findData(selected)
        self.distro_combo.setCurrentIndex(max(idx, 0))
        self.distro_combo.blockSignals(False)

    def distro_name(self) -> str:
        return str(self.distro_combo.currentData() or "")

    # -- checks ----------------------------------------------------------

    def set_checks(self, checks: list[Check] | None, hint: str) -> None:
        while self._checks_box.count():
            item = self._checks_box.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        for r, c in enumerate(checks or []):
            kind = "ok" if c.ok else ("fix" if c.ok is False else "warn")
            text, bkind = STATUS_BADGES[kind]
            b = badge(text, bkind)
            self._checks_box.addWidget(b, r, 0, Qt.AlignLeft | Qt.AlignVCenter)
            title = QLabel(c.title)
            title.setObjectName("FileName")
            self._checks_box.addWidget(title, r, 1)
            detail = ElidedLabel(c.detail, Qt.ElideRight)
            detail.setObjectName("FileDir")
            self._checks_box.addWidget(detail, r, 2)
        self._checks_hint.setText(hint)
        self._checks_hint.setVisible(bool(hint))
        fixable = [c for c in checks or [] if c.fix is not None and not c.ok]
        self.fix_btn.setVisible(bool(fixable))
        self.fix_btn.setText(f"Fix WSL setup ({len(fixable)})" if fixable else "Fix WSL setup")


class DockerCard(Card):
    """Your container: project folder → its Docker setup → what's missing."""

    project_changed = Signal(str)
    apply_requested = Signal()
    options_changed = Signal()

    TAB_PROJECT, TAB_RUN, TAB_TEST = 0, 1, 2

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__("Docker container", parent)
        self.body.addWidget(_hint(
            "Your container needs access to the USB devices. Pick your project folder: "
            "the app reads its docker-compose.yml / .devcontainer and adds what's missing."))

        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(field_label("Project folder"))
        self.path_edit = QLineEdit(str(settings_store.get("usbipd.project", "") or ""))
        self.path_edit.setPlaceholderText(
            r"\\wsl.localhost\Ubuntu\home\you\project — the folder with docker-compose.yml")
        self.path_edit.editingFinished.connect(self._on_path_edited)
        row.addWidget(self.path_edit, 1)
        self.browse_btn = button("📂", self._browse, tip="Choose folder…", name="IconBtn")
        row.addWidget(self.browse_btn)
        row.addWidget(button("⟳", lambda: self.project_changed.emit(self.path()),
                             tip="Read the project again", name="IconBtn"))
        self.body.addLayout(row)

        status_row = QHBoxLayout()
        status_row.setSpacing(10)
        self.status = StatusLine()
        status_row.addWidget(self.status, 1)
        self.apply_btn = button("Apply", self.apply_requested.emit, name="PrimaryBtn")
        self.apply_btn.setProperty("compact", True)
        self.apply_btn.hide()
        status_row.addWidget(self.apply_btn, 0, Qt.AlignTop)
        self.body.addLayout(status_row)

        image_row = QWidget()
        image_row.setObjectName("Plain")
        il = QHBoxLayout(image_row)
        il.setContentsMargins(0, 0, 0, 0)
        il.addWidget(field_label("Docker image"))
        self.image_edit = QLineEdit(str(settings_store.get("usbipd.image", DEFAULT_IMAGE)))
        self.image_edit.setPlaceholderText(DEFAULT_IMAGE)
        self.image_edit.setToolTip("The image you develop in — e.g. espressif/idf:latest "
                                   "or your own (docker images lists them).")
        self.image_edit.editingFinished.connect(self._on_image_edited)
        il.addWidget(self.image_edit, 1)

        self.tabs = SnippetTabs("usbipd.docker_tab")
        self.tabs.add("Your project")
        self.tabs.add("docker run (no project)", image_row)
        self.tabs.add("Test in container")
        self.tabs.restore()
        self.header.addWidget(copy_button(self.tabs.current_text))
        self.body.addWidget(self.tabs)

    def path(self) -> str:
        return self.path_edit.text().strip().strip('"')

    def image(self) -> str:
        return self.image_edit.text().strip() or DEFAULT_IMAGE

    def set_status(self, kind: str, text: str, apply_label: str = "") -> None:
        self.status.set(kind, text)
        self.apply_btn.setVisible(bool(apply_label))
        if apply_label:
            self.apply_btn.setText(apply_label)
            # Required change: accent button. Optional extra (status OK): plain.
            name = "PrimaryBtn" if kind != "ok" else ""
            if self.apply_btn.objectName() != name:
                self.apply_btn.setObjectName(name)
                repolish(self.apply_btn)

    def _on_path_edited(self) -> None:
        if self.path() != str(settings_store.get("usbipd.project", "") or ""):
            settings_store.set("usbipd.project", self.path())
            self.project_changed.emit(self.path())

    def _on_image_edited(self) -> None:
        settings_store.set("usbipd.image", self.image())
        self.options_changed.emit()

    def _browse(self) -> None:
        from PySide6.QtWidgets import QFileDialog
        start = self.path() or self.property("default_dir") or ""
        path = QFileDialog.getExistingDirectory(self, "Project folder", str(start))
        if path:
            self.path_edit.setText(path.replace("/", "\\") if path.startswith("//") else path)
            self._on_path_edited()


class JtagCard(Card):
    """OpenOCD + gdb for the chip, from a terminal or VS Code."""

    options_changed = Signal()
    vscode_requested = Signal()

    TAB_TERMINAL, TAB_VSCODE, TAB_SERVICE = 0, 1, 2

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__("JTAG debugging · OpenOCD", parent)
        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(4)
        grid.addWidget(field_label("Target"), 0, 0)
        self.target_combo = QComboBox()
        for t in JTAG_TARGETS:
            self.target_combo.addItem(t.label, t.key)
        idx = self.target_combo.findData(settings_store.get("usbipd.jtag_target",
                                                            DEFAULT_TARGET))
        self.target_combo.setCurrentIndex(max(idx, 0))
        self.target_combo.currentIndexChanged.connect(self._on_changed)
        grid.addWidget(self.target_combo, 1, 0)
        grid.addWidget(field_label("Firmware ELF (in the project folder)"), 0, 1)
        self.elf_combo = QComboBox()
        self.elf_combo.setEditable(True)
        self.elf_combo.setInsertPolicy(QComboBox.NoInsert)
        self.elf_combo.setToolTip("Found automatically after a build; newest first.\n"
                                  "Debug builds give the best stepping.")
        self.elf_combo.setEditText(str(settings_store.get("usbipd.jtag_elf", "") or ""))
        self.elf_combo.currentTextChanged.connect(self._on_changed)
        grid.addWidget(self.elf_combo, 1, 1)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 2)
        self.body.addLayout(grid)

        status_row = QHBoxLayout()
        status_row.setSpacing(10)
        self.status = StatusLine()
        status_row.addWidget(self.status, 1)
        self.vscode_btn = button("Add to .vscode", self.vscode_requested.emit,
                                 name="PrimaryBtn",
                                 tip="Write the OpenOCD task and the debug configuration\n"
                                     "into the project's .vscode/tasks.json and launch.json")
        self.vscode_btn.setProperty("compact", True)
        status_row.addWidget(self.vscode_btn, 0, Qt.AlignTop)
        self.body.addLayout(status_row)

        self.tabs = SnippetTabs("usbipd.jtag_tab")
        self.tabs.add("Terminal")
        self.tabs.add("VS Code (F5)")
        self.tabs.add("OpenOCD service")
        self.tabs.restore()
        self.header.addWidget(copy_button(self.tabs.current_text))
        self.body.addWidget(self.tabs)

    def target(self) -> str:
        return str(self.target_combo.currentData() or DEFAULT_TARGET)

    def elf(self) -> str:
        return self.elf_combo.currentText().strip().replace("\\", "/")

    def set_elfs(self, elfs: list[str]) -> None:
        current = self.elf()
        if [self.elf_combo.itemText(i) for i in range(self.elf_combo.count())] == elfs:
            return
        self.elf_combo.blockSignals(True)
        self.elf_combo.clear()
        self.elf_combo.addItems(elfs)
        self.elf_combo.setEditText(current if current else (elfs[0] if elfs else ""))
        self.elf_combo.blockSignals(False)
        if not current and elfs:
            self._on_changed()

    def _on_changed(self, *_args) -> None:
        settings_store.set_many({"usbipd.jtag_target": self.target(),
                                 "usbipd.jtag_elf": self.elf()})
        self.options_changed.emit()
