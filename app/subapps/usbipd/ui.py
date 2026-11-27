from __future__ import annotations

import difflib
import logging
import shutil
import subprocess
import time
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QScrollArea,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from app.core.async_runner import async_runner
from app.core.notification_bus import notification_bus
from app.core.settings_store import settings_store
from app.subapps.usbipd import project as proj_mod
from app.subapps.usbipd import runner, snippets, wsl_setup
from app.subapps.usbipd.cards import EM_DASH, DeviceItem, DockerCard, JtagCard, SetupCard
from app.subapps.usbipd.model import UsbDevice, UsbState, WslDistro, WslNode, WslProbe
from app.subapps.usbipd.project import Project
from app.subapps.usbipd.runner import BackgroundProcess, CmdResult, Snapshot
from app.subapps.usbipd.snippets import SnippetContext
from app.subapps.usbipd.wsl_setup import Check, WslFacts
from app.ui.widgets import (
    Card,
    ElidedLabel,
    HeroCard,
    OutputCard,
    ToggleSwitch,
    button,
    field_label,
    mark_modern,
    set_state,
)

log = logging.getLogger(__name__)

_POLL_VISIBLE_MS = 2000
_POLL_HIDDEN_MS = 5000        # only while auto-attach / keep-alive need watching
_RESTART_BACKOFF_S = 10.0     # min gap between restarts of a background child
_RESULT_HOLD_S = 4.0          # keep an op's result in the hero before the live state
_LOG_MAX_LINES = 3000

_K_AUTO = "usbipd.auto_attach"      # list of bus ids
_K_KEEP = "usbipd.keep_wsl"
_K_DISTRO = "usbipd.distro"
_K_SELECTED = "usbipd.selected"


def _perm(node: WslNode) -> str:
    return {True: "  ✓", False: "  ✗ root only"}.get(node.open_to_all, "")


class UsbipdPanel(QWidget):
    """Share Windows USB devices with WSL 2 and the Docker containers in it.

    Left: every USB device usbipd knows. Right, top to bottom, the path a
    device takes: attach it to WSL (hero: Share & attach / Detach, auto
    re-attach, WSL keep-alive) → what it became in WSL (device card) → WSL
    prerequisites with a one-click fix (setup card) → USB access for the
    user's container, read from and written into their project (Docker card)
    → OpenOCD/gdb debugging (JTAG card).
    """

    status_changed = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Usbipd")
        mark_modern(self)

        self._usbipd = runner.find_usbipd()
        self._wsl = runner.find_wsl()
        self._admin = runner.is_admin()
        self._version = ""

        self._devices: list[UsbDevice] = []
        self._distros: list[WslDistro] = []
        self._probe: WslProbe | None = None
        self._error = ""
        self._loaded = False          # first snapshot arrived
        self._busy = False            # an op (bind/attach/fix/...) is running
        self._polling = False         # a snapshot is in flight
        self._pending = ""            # refresh requested meanwhile: "", "plain", "probe"
        self._result_until = 0.0

        self._facts: WslFacts | None = None
        self._checks_running = False
        self._checked_distro = ""     # distro the facts belong to
        self._restart_hint = False    # a fix needs a WSL restart to apply

        self._project: Project | None = None
        self._project_loading = ""    # path being read

        self._auto: set[str] = set(settings_store.get(_K_AUTO) or [])
        self._auto_procs: dict[str, BackgroundProcess] = {}
        self._auto_next: dict[str, float] = {}
        self._keepalive: BackgroundProcess | None = None
        self._keepalive_next = 0.0

        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 12, 12, 12)
        splitter = QSplitter(Qt.Horizontal)
        splitter.setHandleWidth(12)
        splitter.addWidget(self._build_left())
        splitter.addWidget(self._build_right())
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 6)
        splitter.setSizes([300, 760])
        outer.addWidget(splitter, 1)

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(_POLL_HIDDEN_MS)
        self._poll_timer.timeout.connect(self._tick)
        self._poll_timer.start()

        if self._usbipd is None:
            self._output.append(
                "usbipd-win was not found (PATH or Program Files\\usbipd-win).\n"
                "Click “Install usbipd-win” — it runs:\n"
                f"  {' '.join(runner.winget_install_args())}\n")
        if self._wsl is None:
            self._output.append("wsl.exe was not found — install WSL 2: `wsl --install`\n")
        self._load_version()
        self._update_view()
        self.refresh()
        if self._docker.path():
            self.load_project(self._docker.path())

    # ------------------------------------------------------------------
    # construction

    def _build_left(self) -> QWidget:
        card = Card("USB devices")
        card.header.addWidget(button("⟳", lambda: self.refresh(probe=True),
                                     tip="Rescan", name="IconBtn"))
        self._list = QListWidget()
        self._list.setObjectName("PortList")
        self._list.setVerticalScrollMode(QListWidget.ScrollPerPixel)
        self._list.currentItemChanged.connect(self._on_selection)
        card.body.addWidget(self._list, 1)
        self._empty = QLabel("Scanning…")
        self._empty.setObjectName("Hint")
        self._empty.setAlignment(Qt.AlignCenter)
        self._empty.setWordWrap(True)
        card.body.addWidget(self._empty, 1)
        legend = QLabel()
        legend.setObjectName("Hint")
        legend.setTextFormat(Qt.RichText)
        legend.setText('<span style="color:#22c55e">●</span> attached to WSL &nbsp;&nbsp;'
                       '<span style="color:#4ea1f3">●</span> shared')
        card.body.addWidget(legend)
        return card

    def _build_right(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setObjectName("Scroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        content = QWidget()
        content.setObjectName("Plain")
        col = QVBoxLayout(content)
        col.setContentsMargins(0, 0, 4, 0)
        col.setSpacing(12)
        col.addWidget(self._build_hero())
        col.addWidget(self._build_device_card())

        self._setup = SetupCard()
        self._setup.distro_changed.connect(self._on_distro_changed)
        self._setup.recheck_requested.connect(lambda: self.run_checks(force=True))
        self._setup.fix_requested.connect(self.fix_wsl)
        self._setup.restart_requested.connect(self.restart_wsl)
        self._setup.install_requested.connect(self.install_usbipd)
        self._setup.shell_requested.connect(self.open_shell)
        col.addWidget(self._setup)

        self._docker = DockerCard()
        self._docker.project_changed.connect(self.load_project)
        self._docker.apply_requested.connect(self.apply_compose)
        self._docker.options_changed.connect(self._update_snippets)
        col.addWidget(self._docker)

        self._jtag = JtagCard()
        self._jtag.options_changed.connect(self._update_snippets)
        self._jtag.vscode_requested.connect(self.add_vscode)
        col.addWidget(self._jtag)

        self._output = OutputCard("usbipd.show_output", max_lines=_LOG_MAX_LINES,
                                  min_height=140)
        col.addWidget(self._output, 1)
        scroll.setWidget(content)
        return scroll

    def _build_hero(self) -> QWidget:
        hero = self._hero = HeroCard("Attach to WSL", "Attach", self.primary_action,
                                     lambda: None)
        hero.cancel_btn.hide()   # usbipd commands are short; nothing to cancel
        opts = QHBoxLayout()
        opts.setSpacing(20)
        self._auto_chk = ToggleSwitch("Auto re-attach")
        self._auto_chk.setToolTip(
            "Runs `usbipd attach --auto-attach` for this device while the app is open:\n"
            "re-attaches it to WSL after a reset, re-enumeration (ESP32-S2/S3/C3 native\n"
            "USB) or replug — no clicking after every flash.")
        self._auto_chk.toggled.connect(self._on_auto_toggled)
        opts.addWidget(self._auto_chk)
        self._keep_chk = ToggleSwitch("Keep WSL running")
        self._keep_chk.setChecked(bool(settings_store.get(_K_KEEP, False)))
        self._keep_chk.setToolTip(
            "Holds a background WSL session open while the app runs. WSL shuts its VM\n"
            "down when idle, which detaches every device; attach also needs it running.")
        self._keep_chk.toggled.connect(self._on_keep_toggled)
        opts.addWidget(self._keep_chk)
        opts.addStretch(1)
        self._unshare_btn = button("Unshare", self.unshare,
                                   tip="Detach and give the device back to Windows "
                                       "(usbipd unbind, needs admin)")
        self._detach_all_btn = button("Detach all", self.detach_all,
                                      tip="Detach every device from WSL (usbipd detach --all)")
        opts.addWidget(self._unshare_btn)
        opts.addWidget(self._detach_all_btn)
        hero.body.addLayout(opts)
        return hero

    def _build_device_card(self) -> QWidget:
        card = Card("Device")
        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(4)
        self._dev_values: dict[str, ElidedLabel] = {}
        tiles = [
            ("description", "Description", 0, 0, 4),
            ("busid", "Bus ID", 3, 0, 1), ("hwid", "VID:PID", 3, 1, 1),
            ("vendor", "Vendor", 3, 2, 1), ("state", "State", 3, 3, 1),
            ("node", "Serial port in WSL", 6, 0, 1), ("usb", "USB / JTAG node", 6, 1, 1),
            ("by_id", "Stable serial path", 6, 2, 2),
        ]
        for key, caption, row, c, span in tiles:
            grid.addWidget(field_label(caption), row, c, 1, span)
            value = ElidedLabel(EM_DASH)
            value.setObjectName("StatValue")
            grid.addWidget(value, row + 1, c, 1, span)
            self._dev_values[key] = value
        for c in range(4):
            grid.setColumnStretch(c, 1)
        for r in (2, 5):
            grid.setRowMinimumHeight(r, 6)
        card.body.addLayout(grid)
        return card

    # ------------------------------------------------------------------
    # polling

    def showEvent(self, event) -> None:  # noqa: N802 (Qt override)
        super().showEvent(event)
        self._poll_timer.setInterval(_POLL_VISIBLE_MS)
        self.refresh(probe=True)

    def hideEvent(self, event) -> None:  # noqa: N802 (Qt override)
        super().hideEvent(event)
        self._poll_timer.setInterval(_POLL_HIDDEN_MS)

    def _tick(self) -> None:
        # Hidden: only keep watching if background children depend on it.
        if self.isVisible() or self._auto or self._keep_chk.isChecked():
            self.refresh()

    def refresh(self, *, probe: bool = False) -> None:
        if self._busy:
            return
        if self._polling:
            # The in-flight snapshot may predate whatever asked for this one.
            self._pending = "probe" if probe else (self._pending or "plain")
            return
        attached = any(d.state is UsbState.ATTACHED for d in self._devices)
        want_probe = (probe or attached) and self.isVisible()
        usbipd, wsl, distro = self._usbipd, self._wsl, self._distro_name()
        self._polling = True
        async_runner.run(
            lambda: runner.take_snapshot(usbipd, wsl, distro, want_probe),
            self._on_snapshot, self._on_snapshot_error)

    def _on_snapshot_error(self, exc: Exception) -> None:
        self._polling = False
        self._pending = ""
        log.exception("usbipd snapshot failed", exc_info=exc)

    def _on_snapshot(self, snap: Snapshot) -> None:
        self._polling = False
        self._loaded = True
        if self._usbipd is not None and snap.devices is None and snap.error != self._error:
            self._output.append(f"usbipd state failed: {snap.error}\n")
        self._error = snap.error if snap.devices is None else ""
        devices = snap.devices or []
        if devices != self._devices:
            self._devices = devices
            self._rebuild_list()
        if snap.probed_distro or not any(d.state is UsbState.ATTACHED for d in devices):
            self._probe = snap.probe
        if snap.distros != self._distros:
            self._distros = snap.distros
            usable = [d for d in self._distros if d.version == 2 and not d.is_docker_internal]
            picked = runner.pick_distro(self._distros, self._distro_name())
            self._setup.set_distros(usable, picked.name if picked else "")
            if picked is not None:
                self._docker.setProperty("default_dir", rf"\\wsl.localhost\{picked.name}\home")
        distro = self._distro()
        if distro is not None and distro.running and self._checked_distro != distro.name:
            self.run_checks()
        self._manage_background()
        self._update_view()
        pending, self._pending = self._pending, ""
        if pending:
            self.refresh(probe=pending == "probe")

    # ------------------------------------------------------------------
    # list

    def _rebuild_list(self) -> None:
        current = self._selected_key() or settings_store.get(_K_SELECTED)
        self._list.blockSignals(True)
        self._list.clear()
        for dev in self._devices:
            item = QListWidgetItem()
            item.setData(Qt.UserRole, dev.key)
            widget = DeviceItem(dev)
            item.setSizeHint(widget.sizeHint())
            self._list.addItem(item)
            self._list.setItemWidget(item, widget)
            if dev.key == current:
                self._list.setCurrentItem(item)
        if self._list.currentItem() is None and self._list.count():
            # Prefer what's attached, then a dev board (known vendor) over
            # keyboards and webcams.
            idx = next((i for i, d in enumerate(self._devices)
                        if d.state is UsbState.ATTACHED),
                       next((i for i, d in enumerate(self._devices) if d.vendor), 0))
            self._list.setCurrentRow(idx)
        self._list.blockSignals(False)
        self._on_selection()

    def _selected_key(self) -> str | None:
        item = self._list.currentItem()
        return item.data(Qt.UserRole) if item is not None else None

    def _selected(self) -> UsbDevice | None:
        key = self._selected_key()
        return next((d for d in self._devices if d.key == key), None)

    def _on_selection(self, *_args) -> None:
        dev = self._selected()
        if dev is not None:
            settings_store.set(_K_SELECTED, dev.key)
        self._auto_chk.blockSignals(True)
        self._auto_chk.setChecked(dev is not None and dev.busid in self._auto)
        self._auto_chk.blockSignals(False)
        self._result_until = 0.0
        self._update_view()

    # ------------------------------------------------------------------
    # distros

    def _distro_name(self) -> str:
        name = self._setup.distro_name() if hasattr(self, "_setup") else ""
        return name or str(settings_store.get(_K_DISTRO, "") or "")

    def _distro(self) -> WslDistro | None:
        name = self._distro_name()
        return next((d for d in self._distros if d.name == name), None)

    def _wsl_running(self) -> bool:
        return any(d.running and d.version == 2 for d in self._distros)

    def _on_distro_changed(self, name: str) -> None:
        if name:
            settings_store.set(_K_DISTRO, name)
        if self._keepalive is not None and self._keepalive.argv[2:3] != [name]:
            self._stop_keepalive()
        self._facts = None
        self._checked_distro = ""
        self._manage_background()
        self.refresh(probe=True)

    # ------------------------------------------------------------------
    # view

    def _primary(self, dev: UsbDevice | None) -> tuple[str, str, bool]:
        """(button text, button state, enabled) for the hero's main button."""
        if self._usbipd is None:
            return "⬇  Install usbipd-win", "", True
        if dev is None:
            return "Attach to WSL", "", False
        return {
            UsbState.NOT_SHARED: ("⇄  Share & attach", "", True),
            UsbState.SHARED: ("⇄  Attach to WSL", "", True),
            UsbState.ATTACHED: ("Detach", "danger", True),
            UsbState.OFFLINE: ("Forget", "danger", True),
        }[dev.state]

    def _hero_view(self, dev: UsbDevice | None) -> tuple[str, str, str]:
        """(title, detail, state) describing the selection right now."""
        if self._usbipd is None:
            return ("usbipd-win is not installed",
                    "It shares USB devices with WSL 2. Install it with winget "
                    "(one UAC prompt), then come back here.", "error")
        if self._error:
            return "usbipd is not responding", self._error, "error"
        if not self._loaded:
            return "Scanning…", "", "idle"
        if dev is None:
            if not self._devices:
                return "No USB devices", "Plug in a board — the list refreshes itself.", "idle"
            return "Select a device", "", "idle"
        wsl_note = "" if self._wsl_running() else \
            "  No WSL distro is running — turn on “Keep WSL running” or open a WSL shell."
        state = dev.state
        if state is UsbState.NOT_SHARED:
            uac = "" if self._admin else " Sharing asks for admin rights once (UAC)."
            return ("Owned by Windows",
                    f"Share it with usbipd, then attach it to WSL.{uac}{wsl_note}", "idle")
        if state is UsbState.SHARED:
            if dev.busid in self._auto and self._auto_alive(dev.busid):
                return ("Waiting to re-attach…",
                        "Auto re-attach is watching this device." + wsl_note, "busy")
            return ("Shared — not attached",
                    "Windows apps (ESP Flasher, Serial Terminal) can still use it until you "
                    f"attach it.{wsl_note}", "idle")
        if state is UsbState.ATTACHED:
            nodes = self._nodes_for(dev) + self._usb_for(dev)
            where = "  ".join(n.node for n in self._nodes_for(dev)) or \
                ("USB/JTAG only (no serial port)" if self._usb_for(dev) else "")
            blocked = any(n.open_to_all is False for n in nodes)
            if blocked:
                return ("Attached — no access yet",
                        f"{where}  ·  only root can open it: fix “Device permissions” in "
                        "WSL setup below.", "error")
            auto = "  ·  auto re-attach on" if dev.busid in self._auto else ""
            return ("Attached to WSL",
                    f"{where or 'in WSL'}{auto}  ·  hidden from Windows until detached", "ok")
        return ("Unplugged",
                "Still shared. Plug it back in, or Forget to restore its Windows driver.",
                "idle")

    def _show_hero(self, title: str, detail: str, state: str) -> None:
        """Live state (not a job): full bar for ok/error, spinner for busy."""
        bar = self._hero.progress
        if state == "busy":
            bar.setRange(0, 0)
        else:
            bar.setRange(0, 100)
            bar.setValue(100 if state in ("ok", "error") else 0)
        set_state(bar, state)
        self._hero.set(title, detail, state)
        self._hero.percent.setText("")

    def _update_view(self) -> None:
        dev = self._selected()
        hero = self._hero
        text, btn_state, enabled = self._primary(dev)
        hero.start_btn.setText(text)
        set_state(hero.start_btn, btn_state)
        hero.start_btn.setEnabled(enabled and not self._busy)
        if not self._busy and time.monotonic() >= self._result_until:
            self._show_hero(*self._hero_view(dev))

        has_dev = dev is not None and self._usbipd is not None
        shared = has_dev and dev.state in (UsbState.SHARED, UsbState.ATTACHED)
        self._auto_chk.setEnabled(has_dev and dev.state is not UsbState.OFFLINE
                                  and not self._busy)
        self._keep_chk.setEnabled(self._wsl is not None and bool(self._distro_name()))
        self._unshare_btn.setEnabled(shared and not self._busy)
        self._detach_all_btn.setEnabled(
            self._usbipd is not None and not self._busy
            and any(d.state is UsbState.ATTACHED for d in self._devices))

        self._empty.setVisible(self._list.count() == 0)
        self._list.setVisible(self._list.count() > 0)
        if self._usbipd is None:
            self._empty.setText("usbipd-win is not installed.\n"
                                "Use “Install usbipd-win” in WSL setup →")
        elif self._loaded:
            self._empty.setText("No USB devices found.\nPlug in a board — the list\n"
                                "refreshes automatically.")

        self._update_device_tiles(dev)
        self._update_setup_card()
        self._update_docker_card()
        self._update_snippets()

    def _nodes_for(self, dev: UsbDevice | None) -> list[WslNode]:
        if dev is None or self._probe is None or dev.state is not UsbState.ATTACHED:
            return []
        return self._probe.nodes_for(dev.vid, dev.pid)

    def _usb_for(self, dev: UsbDevice | None) -> list[WslNode]:
        if dev is None or self._probe is None or dev.state is not UsbState.ATTACHED:
            return []
        return self._probe.usb_for(dev.vid, dev.pid)

    def _update_device_tiles(self, dev: UsbDevice | None) -> None:
        v = self._dev_values
        if dev is None:
            for label in v.values():
                label.set_full_text(EM_DASH)
            return
        nodes, usb = self._nodes_for(dev), self._usb_for(dev)
        v["description"].set_full_text(dev.description)
        v["busid"].set_full_text(dev.busid or "unplugged")
        v["hwid"].set_full_text(dev.hardware_id or EM_DASH)
        v["vendor"].set_full_text(dev.vendor[0] if dev.vendor else EM_DASH)
        v["state"].set_full_text(dev.state.value)
        v["node"].set_full_text(", ".join(n.node + _perm(n) for n in nodes) or EM_DASH)
        v["usb"].set_full_text(", ".join(n.node + _perm(n) for n in usb) or EM_DASH)
        v["by_id"].set_full_text(", ".join(n.by_id for n in nodes if n.by_id) or EM_DASH)

    # ------------------------------------------------------------------
    # WSL setup

    def _needed_vids(self) -> set[int]:
        """Vendors the udev rule must open up: what's attached (or about to be),
        minus keyboards/webcams nobody debugs over libusb."""
        devs = [d for d in self._devices if d.state is UsbState.ATTACHED]
        sel = self._selected()
        if sel is not None and sel.state is UsbState.SHARED:
            devs.append(sel)
        return {d.vid for d in devs if d.vid is not None and not d.is_risky}

    def _checks(self) -> list[Check] | None:
        if self._facts is None:
            return None
        return wsl_setup.evaluate(self._facts, self._needed_vids())

    def _update_setup_card(self) -> None:
        s = self._setup
        s.values["usbipd"].set_full_text(
            self._version or ("installed" if self._usbipd else "not installed"))
        distro = self._distro()
        if self._wsl is None:
            wsl = "not installed"
        elif distro is None:
            wsl = "no WSL 2 distro" if self._loaded else EM_DASH
        else:
            wsl = "Running" if distro.running else "Stopped"
            if self._probe is not None and self._probe.kernel and distro.running:
                wsl += f"  ·  {self._probe.kernel}"
        s.values["wsl"].set_full_text(wsl)
        s.values["rights"].set_full_text("Administrator" if self._admin else "Standard user")
        s.values["rights"].setToolTip("" if self._admin else
                                      "Share / Unshare / Forget ask for admin rights (UAC);\n"
                                      "attach and detach don't.")
        s.install_btn.setText("Update usbipd-win" if self._usbipd else "Install usbipd-win")
        s.install_btn.setEnabled(not self._busy)
        s.shell_btn.setEnabled(self._wsl is not None and bool(self._distro_name()))
        s.fix_btn.setEnabled(not self._busy)

        checks = self._checks()
        if self._checks_running and checks is None:
            hint = "Checking WSL…"
        elif checks is None:
            hint = ("Start WSL (Keep WSL running, or Open WSL shell) to check its setup."
                    if self._wsl else "")
        elif all(c.ok is not False for c in checks):
            hint = "All set — devices attached to WSL can be used in your containers."
        else:
            hint = ""
        restart = self._restart_hint or any(
            c.key == "systemd" and c.ok is False and c.fix is None for c in checks or [])
        if restart:
            hint = (hint + "  " if hint else "") + \
                "Restart WSL so the changes take effect (stops its running containers)."
        s.set_checks(checks, hint)
        s.restart_btn.setVisible(restart)
        s.restart_btn.setEnabled(not self._busy)

    def run_checks(self, *, force: bool = False) -> None:
        distro = self._distro()
        if self._wsl is None or distro is None or self._checks_running:
            return
        if not distro.running and not force:
            return
        self._checks_running = True
        wsl, name = self._wsl, distro.name
        self._update_setup_card()

        def done(res: CmdResult) -> None:
            self._checks_running = False
            self._checked_distro = name
            facts = wsl_setup.parse_facts(res.output)
            if facts is None:
                self._output.append(f"WSL check failed: {res.summary()}\n")
            self._facts = facts
            self._update_view()

        def failed(exc: Exception) -> None:
            self._checks_running = False
            log.exception("WSL check failed", exc_info=exc)

        async_runner.run(lambda: runner.wsl_check(wsl, name), done, failed)

    def fix_wsl(self) -> None:
        checks = self._checks() or []
        fixes = [c.fix for c in checks if c.fix is not None and not c.ok]
        distro = self._distro_name()
        if not fixes or self._facts is None or self._wsl is None or not distro or self._busy:
            return
        try:
            script = wsl_setup.build_fix_script(
                self._facts.user, fixes, wsl_setup.dev_vids(self._needed_vids()))
        except ValueError as e:
            self._output.append(f"Can't fix automatically: {e}\n")
            return
        restart = any(f in wsl_setup.NEEDS_RESTART for f in fixes)
        items = "\n".join(f"•  {f.value}" for f in fixes)
        if not self._confirm(
                "Fix WSL setup", f"Apply these changes in {distro}?",
                f"{items}\n\nRuns as root inside WSL (no password needed). "
                + ("Some changes need a WSL restart afterwards. " if restart else "")
                + "“Show Details” has the exact script.",
                script, "Apply"):
            return
        wsl = self._wsl

        def after() -> None:
            if restart:
                self._restart_hint = True
            self._facts = None
            self.run_checks(force=True)

        self._run_op("Fixing WSL setup…", f"running as root in {distro}",
                     lambda: [runner.wsl_root_script(wsl, distro, script)],
                     success="WSL setup applied", then=after)

    def restart_wsl(self) -> None:
        distro = self._distro_name()
        if self._wsl is None or not distro or self._busy:
            return
        if not self._confirm(
                "Restart WSL", f"Restart the {distro} distro?",
                "Its running containers and open WSL shells stop. Attached USB devices "
                "may drop off — Auto re-attach brings them back.\n\n"
                f"Same as: wsl --terminate {distro}", "", "Restart"):
            return
        wsl = self._wsl

        def after() -> None:
            self._restart_hint = False
            self._facts = None
            self._checked_distro = ""
            self.run_checks(force=True)   # also boots the distro again

        self._run_op("Restarting WSL…", f"wsl --terminate {distro}",
                     lambda: [runner.terminate_distro(wsl, distro)],
                     success="WSL restarted", then=after)

    # ------------------------------------------------------------------
    # project (Docker + JTAG cards)

    def load_project(self, path: str) -> None:
        path = path.strip()
        if not path:
            self._project = None
            self._update_view()
            return
        self._project_loading = path

        def done(p: Project) -> None:
            if self._project_loading != path:
                return            # a newer request superseded this one
            self._project_loading = ""
            self._project = p
            self._jtag.set_elfs(p.elfs)
            self._update_view()

        def failed(exc: Exception) -> None:
            self._project_loading = ""
            self._output.append(f"Could not read {path}: {exc}\n")
            self._update_view()

        async_runner.run(lambda: proj_mod.inspect_project(path), done, failed)
        self._update_view()

    def _compose_patch(self) -> str | None:
        p = self._project
        if p is None or p.compose is None or p.service is None or p.service.complete:
            return None
        return proj_mod.patch_compose(p.compose_text, p.service.name)

    def _selected_vendor(self) -> str:
        bridges = [d for d in self._devices if d.vid in proj_mod.BRIDGE_VIDS and d.vendor]
        return bridges[0].vendor[0] if bridges else "USB-serial"

    def _bridge_in_use(self) -> bool:
        """A USB-serial bridge (→ /dev/ttyUSB*, cgroup major 188) is shared/attached."""
        if self._probe is not None and any(n.node.startswith("/dev/ttyUSB")
                                           for n in self._probe.nodes):
            return True
        return any(d.vid in proj_mod.BRIDGE_VIDS for d in self._devices
                   if d.state in (UsbState.SHARED, UsbState.ATTACHED))

    def _update_docker_card(self) -> None:
        d, p = self._docker, self._project
        if not d.path():
            d.set_status("", "No project chosen — pick its folder, or use the “docker run” tab.")
            return
        if self._project_loading:
            d.set_status("busy", "Reading the project…")
            return
        if p is None:
            d.set_status("", "")
            return
        if p.error:
            d.set_status("fix", f"{d.path()}: {p.error}")
            return
        rebuild = ("rebuild the Dev Container (VS Code: “Dev Containers: Rebuild Container”)"
                   if p.devcontainer else "recreate it: docker compose up -d --force-recreate")
        if p.compose is not None and p.service is not None:
            name = p.compose.name
            svc = p.service
            bridge_missing = 188 in svc.missing_majors
            if svc.complete or (svc.ok and not self._bridge_in_use()):
                note = (" USB-serial adapters (CP210x, CH34x, FTDI → /dev/ttyUSB*) aren't "
                        "allowed yet; Apply adds that rule if you'll use one."
                        if bridge_missing else "")
                d.set_status("ok", f"Service “{svc.name}” in {name} has USB access (serial "
                                   f"+ JTAG).{note} Changed it just now? Then {rebuild}.",
                             "Add ttyUSB rule" if bridge_missing and self._compose_patch()
                             else "")
            elif svc.ok:
                d.set_status("fix", f"Your {self._selected_vendor()} adapter shows up as "
                                    f"/dev/ttyUSB*, which service “{svc.name}” doesn't allow "
                                    f"yet. Apply adds the rule, then {rebuild}.",
                             f"Apply to {name}" if self._compose_patch() else "")
            elif self._compose_patch() is not None:
                d.set_status("fix", f"Service “{p.service.name}” in {name} can't see USB "
                                    f"devices yet. Apply adds the lines below, then {rebuild}.",
                             f"Apply to {name}")
            else:
                d.set_status("fix", f"Service “{p.service.name}” in {name} can't see USB "
                                    "devices yet. Add the lines below by hand (the file's "
                                    f"layout is too unusual to edit safely), then {rebuild}.")
            return
        if p.devcontainer is not None and p.devcontainer_image:
            text = proj_mod.read_text(p.devcontainer)
            if "device-cgroup-rule" in text and "/dev" in text:
                d.set_status("ok", "Your devcontainer.json passes USB devices in.")
            else:
                d.set_status("fix", "Your devcontainer.json doesn't pass USB devices in yet. "
                                    "Add the lines below, then rebuild the Dev Container.")
            return
        d.set_status("warn", "No docker-compose.yml or .devcontainer here. Pick the right "
                             "folder, or use the “docker run” tab.")

    def apply_compose(self) -> None:
        p = self._project
        patched = self._compose_patch()
        if p is None or p.compose is None or patched is None or self._busy:
            return
        diff = "".join(difflib.unified_diff(
            p.compose_text.splitlines(keepends=True), patched.splitlines(keepends=True),
            fromfile=p.compose.name, tofile=f"{p.compose.name} (new)"))
        added = sum(1 for ln in diff.splitlines() if ln.startswith("+") and
                    not ln.startswith("+++"))
        if not self._confirm(
                "Give the container USB access", f"Add {added} lines to {p.compose.name}?",
                f"Service “{p.service.name}” gets /dev mounted and the serial + JTAG device "
                "classes allowed. Recreate the container afterwards. “Show Details” has the "
                "diff.", diff, "Apply"):
            return
        try:
            if proj_mod.read_text(p.compose) != p.compose_text:
                self._output.append(f"{p.compose} changed on disk — re-read it, then retry.\n")
                self.load_project(self._docker.path())
                return
            p.compose.write_text(patched, encoding="utf-8", newline="")
        except OSError as e:
            self._output.append(f"Could not write {p.compose}: {e}\n")
            notification_bus.notify.emit("error", "Could not update compose file", str(e))
            return
        self._output.append(f"— updated {p.compose} —\n{diff}\n")
        nxt = ("In VS Code: “Dev Containers: Rebuild Container”." if p.devcontainer else
               f"In WSL: cd {p.linux_root} && docker compose up -d --force-recreate")
        self._output.append(f"Next: recreate the container. {nxt}\n")
        notification_bus.notify.emit("info", "Container config updated", nxt)
        self.load_project(self._docker.path())

    def add_vscode(self) -> None:
        p = self._project
        if p is None or p.error:
            self._output.append("Pick the project folder in the Docker card first.\n")
            return
        ctx = self._snippet_context()
        vsdir = p.root / ".vscode"
        plans: list[tuple[Path, str, str]] = []   # (path, old, new)
        for name, kind, entry in (("tasks.json", "tasks", snippets.vscode_task(ctx)),
                                  ("launch.json", "launch", snippets.vscode_launch(ctx))):
            path = vsdir / name
            old = proj_mod.read_text(path) if path.is_file() else ""
            try:
                new = proj_mod.merge_vscode(old, kind, entry)
            except ValueError as e:
                self._output.append(f"Not changing {path}: {e}. Copy the “VS Code” tab into "
                                    "it by hand.\n")
                return
            plans.append((path, old, new))
        details = "\n".join(
            "".join(difflib.unified_diff(old.splitlines(keepends=True),
                                         new.splitlines(keepends=True),
                                         fromfile=f".vscode/{path.name}",
                                         tofile=f".vscode/{path.name} (new)"))
            for path, old, new in plans)
        if not ctx.elf:
            extra = "\n\nNo firmware ELF is selected yet — the config uses a placeholder path."
        else:
            extra = ""
        config_name = snippets.vscode_launch(ctx)["name"]
        if not self._confirm(
                "Add VS Code debugging", "Add “OpenOCD” task and a JTAG debug config?",
                f"Writes .vscode/tasks.json and .vscode/launch.json in {p.root.name}. "
                f"Then, inside the Dev Container, press F5 → “{config_name}”."
                + extra, details, "Add"):
            return
        try:
            vsdir.mkdir(exist_ok=True)
            for path, _old, new in plans:
                path.write_text(new, encoding="utf-8", newline="\n")
        except OSError as e:
            self._output.append(f"Could not write to {vsdir}: {e}\n")
            return
        self._output.append(f"— wrote {vsdir / 'tasks.json'} and launch.json —\n")
        notification_bus.notify.emit("info", "VS Code debugging added",
                                     "Inside the Dev Container: F5 starts OpenOCD + gdb.")

    def _snippet_context(self) -> SnippetContext:
        dev = self._selected()
        nodes, usb = self._nodes_for(dev), self._usb_for(dev)
        node = nodes[0] if nodes else None
        p = self._project
        svc = p.service if p is not None else None
        return SnippetContext(
            hardware_id=dev.hardware_id if dev else "",
            node=node.best_path if node else "",
            raw_node=node.node if node else "",
            usb_node=usb[0].node if usb else "",
            image=self._docker.image(),
            target=self._jtag.target(),
            elf=self._jtag.elf(),
            workspace=p.workspace if p is not None else "",
            service=svc.name if svc is not None else "",
            service_image=svc.image if svc is not None else "",
        )

    def _project_snippet(self, ctx: SnippetContext) -> str:
        p = self._project
        if p is None or p.error:
            return ("# Pick your project folder above (where docker-compose.yml or\n"
                    "# .devcontainer/ lives). The app reads it and shows here exactly\n"
                    "# what your container still needs for USB access.\n#\n"
                    "# No project? The “docker run” tab starts a container by hand.\n")
        if p.compose is not None and p.service is not None:
            name = p.compose.name
            if p.service.complete:
                return (f"# Nothing to add: service “{p.service.name}” in {name} already has\n"
                        "# the /dev mount and the device rules. Check it from inside the\n"
                        "# container with the “Test in container” tab.\n")
            if p.service.ok:
                indent = " " * proj_mod.indent_unit(p.compose_text)
                return (f"# Service “{p.service.name}” in {name} is ready for native-USB boards "
                        "and JTAG.\n# Optional — only for USB-serial adapters (CP210x, CH34x, "
                        "FTDI → /dev/ttyUSB*):\n"
                        + proj_mod.compose_additions(p.service, indent))
            indent = " " * proj_mod.indent_unit(p.compose_text)
            how = ("“Apply” above adds them for you" if self._compose_patch() is not None
                   else "add them by hand")
            return (f"# {name}: lines to add to service “{p.service.name}” ({how}).\n"
                    "# If the service already has volumes: / device_cgroup_rules:, add the\n"
                    "# list items to those.\n"
                    + proj_mod.compose_additions(p.service, indent))
        if p.devcontainer is not None and p.devcontainer_image:
            return snippets.devcontainer_image(ctx)
        return snippets.docker_run(ctx)

    def _update_snippets(self) -> None:
        ctx = self._snippet_context()
        d, j = self._docker, self._jtag
        d.tabs.set_text(DockerCard.TAB_PROJECT, self._project_snippet(ctx))
        d.tabs.set_text(DockerCard.TAB_RUN, snippets.docker_run(ctx))
        d.tabs.set_text(DockerCard.TAB_TEST, snippets.test_in_container(ctx))
        j.tabs.set_text(JtagCard.TAB_TERMINAL, snippets.jtag_terminal(ctx))
        j.tabs.set_text(JtagCard.TAB_VSCODE, snippets.vscode(ctx))
        j.tabs.set_text(JtagCard.TAB_SERVICE, snippets.openocd_service(ctx))

        p = self._project
        j.vscode_btn.setEnabled(p is not None and not p.error)
        j.vscode_btn.setToolTip("" if p is not None and not p.error else
                                "Pick the project folder in the Docker card first.")
        dev = self._selected()
        usb = self._usb_for(dev)
        if p is not None and p.service is not None and not p.service.ok:
            j.status.set("fix", "The container can't reach the JTAG yet — give it USB "
                                "access in the Docker card first.")
        elif dev is not None and dev.state is UsbState.ATTACHED and usb and \
                any(n.open_to_all is False for n in usb):
            j.status.set("fix", "The USB/JTAG node is root-only — fix “Device permissions” "
                                "in WSL setup.")
        elif dev is not None and dev.state is UsbState.ATTACHED and usb:
            j.status.set("ok", f"JTAG device ready in WSL: {usb[0].node}. Start OpenOCD in "
                               "the container (Terminal tab), or use F5 in VS Code.")
        elif not ctx.elf:
            j.status.set("warn", "Build the firmware, then pick its .elf (debug build) above.")
        else:
            j.status.set("warn", "Attach the board to WSL first (button at the top).")

    # ------------------------------------------------------------------
    # operations

    def _confirm(self, window_title: str, text: str, info: str, details: str,
                 ok_text: str) -> bool:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle(window_title)
        box.setText(text)
        box.setInformativeText(info)
        if details:
            box.setDetailedText(details)
        ok = box.addButton(ok_text, QMessageBox.AcceptRole)
        box.addButton(QMessageBox.Cancel)
        box.setDefaultButton(ok)
        box.exec()
        return box.clickedButton() is ok

    def _run_op(self, title: str, detail: str, steps, *, success: str,
                then=None) -> None:
        """Run `steps()` (blocking, returns [CmdResult]) on the worker pool."""
        if self._busy:
            return
        self._busy = True
        self._hero.begin(title, detail)
        self._update_view()
        self.status_changed.emit(title)
        async_runner.run(
            steps,
            lambda results: self._on_op_done(title, results, success, then),
            lambda exc: self._on_op_done(title, [CmdResult([], -1, str(exc))], success, None),
        )

    def _on_op_done(self, title: str, results: list[CmdResult], success: str,
                    then) -> None:
        self._busy = False
        for r in results:
            if r.argv:
                self._output.append(f"$ {r.command}\n")
            if r.output.strip():
                self._output.append(r.output.rstrip() + "\n")
        failed = next((r for r in results if not r.ok), None)
        if failed is None:
            self._hero.finish("ok")
            self._hero.set(success, "", "ok")
            self._output.append(f"— {success} —\n")
            self.status_changed.emit(success)
            if then is not None:
                then()
        else:
            summary = failed.summary()
            if "no wsl" in summary.lower() or "distribution running" in summary.lower():
                summary += "  —  turn on “Keep WSL running” and retry."
            self._hero.finish("error")
            self._hero.set("Failed", summary, "error")
            self._output.append(f"— failed: {summary} —\n")
            self.status_changed.emit(f"{title} failed")
            if failed.code != runner.CODE_UAC_DECLINED:
                notification_bus.notify.emit("error", f"{title} failed", summary)
        self._result_until = time.monotonic() + _RESULT_HOLD_S
        self._update_view()
        self.refresh(probe=True)
        QTimer.singleShot(int(_RESULT_HOLD_S * 1000) + 50, self._update_view)

    def _hwnd(self) -> int:
        try:
            return int(self.window().winId())
        except (RuntimeError, TypeError, ValueError):
            return 0

    def primary_action(self) -> None:
        if self._usbipd is None:
            self.install_usbipd()
            return
        dev = self._selected()
        if dev is None or self._busy:
            return
        state = dev.state
        if state is UsbState.NOT_SHARED:
            self.share_and_attach(dev)
        elif state is UsbState.SHARED:
            self.attach(dev)
        elif state is UsbState.ATTACHED:
            self.detach(dev)
        else:
            self.forget(dev)

    def _confirm_risky(self, dev: UsbDevice) -> bool:
        if not dev.is_risky:
            return True
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle("Share this device?")
        box.setText(f"Share “{dev.description}” with WSL?")
        box.setInformativeText(
            "While shared and attached, Windows can't use it. For a keyboard, mouse, "
            "Bluetooth adapter or webcam that usually means it stops working on this PC "
            "until you detach it (or unplug it).")
        share = box.addButton("Share anyway", QMessageBox.DestructiveRole)
        cancel = box.addButton(QMessageBox.Cancel)
        box.setDefaultButton(cancel)
        box.exec()
        return box.clickedButton() is share

    def share_and_attach(self, dev: UsbDevice) -> None:
        if not self._confirm_risky(dev):
            return
        usbipd, busid, hwnd = self._usbipd, dev.busid, self._hwnd()
        auto = busid in self._auto

        def steps() -> list[CmdResult]:
            out = [runner.run_elevated(runner.bind_args(usbipd, busid), hwnd=hwnd)]
            if out[-1].ok and not auto:
                out.append(runner.run(runner.attach_args(usbipd, busid), timeout=60))
            return out

        self._run_op(f"Sharing {busid}…", "usbipd bind (admin), then attach to WSL", steps,
                     success="Attached to WSL",
                     then=(lambda: self._start_auto(busid)) if auto else self._after_attach)

    def _after_attach(self) -> None:
        # A new vendor may need the udev rule; re-check what WSL can do.
        self.run_checks()

    def attach(self, dev: UsbDevice) -> None:
        busid = dev.busid
        if busid in self._auto:
            self._start_auto(busid)
            self._output.append(f"— auto re-attach started for {busid} —\n")
            self.refresh(probe=True)
            return
        usbipd = self._usbipd
        self._run_op(f"Attaching {busid}…", "usbipd attach --wsl",
                     lambda: [runner.run(runner.attach_args(usbipd, busid), timeout=60)],
                     success="Attached to WSL", then=self._after_attach)

    def detach(self, dev: UsbDevice) -> None:
        busid = dev.busid
        if busid in self._auto:
            # Otherwise usbipd would re-attach it straight away.
            self._set_auto(busid, False)
            self._output.append(f"— auto re-attach turned off for {busid} —\n")
        usbipd = self._usbipd
        self._run_op(f"Detaching {busid}…", "usbipd detach",
                     lambda: [runner.run(runner.detach_args(usbipd, busid))],
                     success="Detached — back on Windows")

    def unshare(self) -> None:
        dev = self._selected()
        if dev is None or self._usbipd is None or dev.state not in (
                UsbState.SHARED, UsbState.ATTACHED):
            return
        busid, usbipd, hwnd = dev.busid, self._usbipd, self._hwnd()
        attached = dev.state is UsbState.ATTACHED
        self._set_auto(busid, False)

        def steps() -> list[CmdResult]:
            out = []
            if attached:
                out.append(runner.run(runner.detach_args(usbipd, busid)))
            out.append(runner.run_elevated(runner.unbind_args(usbipd, busid=busid), hwnd=hwnd))
            return out

        self._run_op(f"Unsharing {busid}…", "usbipd unbind (admin)", steps,
                     success="Unshared — Windows owns it again")

    def forget(self, dev: UsbDevice) -> None:
        usbipd, guid, hwnd = self._usbipd, dev.guid, self._hwnd()
        self._run_op("Forgetting device…", "usbipd unbind --guid (admin)",
                     lambda: [runner.run_elevated(runner.unbind_args(usbipd, guid=guid),
                                                  hwnd=hwnd)],
                     success="Forgotten")

    def detach_all(self) -> None:
        if self._usbipd is None or self._busy:
            return
        for busid in list(self._auto):
            self._set_auto(busid, False)
        usbipd = self._usbipd
        self._run_op("Detaching all…", "usbipd detach --all",
                     lambda: [runner.run(runner.detach_args(usbipd))],
                     success="All devices detached")

    def install_usbipd(self) -> None:
        if self._busy:
            return
        if shutil.which("winget") is None:
            self._output.append(
                "winget not found. Install usbipd-win manually from\n"
                "https://github.com/dorssel/usbipd-win/releases (the .msi), then restart.\n")
            return
        self._run_op("Installing usbipd-win…",
                     "winget — accept the UAC prompt when it appears (can take a minute)",
                     lambda: [runner.run(runner.winget_install_args(), timeout=900)],
                     success="usbipd-win installed", then=self._after_install)

    def _after_install(self) -> None:
        self._usbipd = runner.find_usbipd()
        if self._usbipd is None:
            self._output.append("Installed, but usbipd.exe wasn't found — restart the app.\n")
        self._load_version()

    def open_shell(self) -> None:
        distro = self._distro_name()
        if self._wsl is None or not distro:
            return
        wt = shutil.which("wt")
        argv = ([wt, "wsl.exe", "--distribution", distro, "--cd", "~"] if wt
                else [self._wsl, "--distribution", distro, "--cd", "~"])
        try:
            subprocess.Popen(argv, creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
        except OSError as e:
            self._output.append(f"Could not open a WSL shell: {e}\n")
            return
        # The distro is (about to be) running — pick that up soon.
        QTimer.singleShot(2500, lambda: self.refresh(probe=True))

    def _load_version(self) -> None:
        usbipd = self._usbipd
        if usbipd is None:
            self._version = ""
            return

        def done(res: CmdResult) -> None:
            first = res.output.strip().splitlines()[0] if res.ok and res.output.strip() else ""
            # "5.1.0+42.Branch.master.Sha.abc" -> "5.1.0"
            self._version = first.split("+")[0]
            self._update_setup_card()

        async_runner.run(lambda: runner.run([usbipd, "--version"], timeout=10), done)

    # ------------------------------------------------------------------
    # auto-attach + keep-alive children

    def _on_auto_toggled(self, on: bool) -> None:
        dev = self._selected()
        if dev is None or not dev.busid:
            return
        self._set_auto(dev.busid, on)
        if on:
            if dev.state in (UsbState.SHARED, UsbState.ATTACHED):
                self._start_auto(dev.busid)
            else:
                self._output.append(f"— auto re-attach for {dev.busid} starts once it's "
                                    "shared (Share & attach) —\n")
        self._update_view()

    def _set_auto(self, busid: str, on: bool) -> None:
        if on:
            self._auto.add(busid)
        else:
            self._auto.discard(busid)
            proc = self._auto_procs.pop(busid, None)
            if proc is not None:
                proc.stop()
        settings_store.set(_K_AUTO, sorted(self._auto))
        dev = self._selected()
        if dev is not None and dev.busid == busid:
            self._auto_chk.blockSignals(True)
            self._auto_chk.setChecked(on)
            self._auto_chk.blockSignals(False)

    def _auto_alive(self, busid: str) -> bool:
        proc = self._auto_procs.get(busid)
        return proc is not None and proc.is_running

    def _start_auto(self, busid: str) -> None:
        if self._usbipd is None or self._auto_alive(busid):
            return
        proc = runner.auto_attach_process(self._usbipd, busid, self)
        proc.output.connect(lambda line, b=busid: self._output.append(f"[auto {b}] {line}\n"))
        proc.exited.connect(lambda code, b=busid, p=proc: self._on_auto_exited(b, p, code))
        self._auto_procs[busid] = proc
        self._auto_next[busid] = time.monotonic() + _RESTART_BACKOFF_S
        proc.start()

    def _on_auto_exited(self, busid: str, proc: BackgroundProcess, code: int) -> None:
        if self._auto_procs.get(busid) is proc:
            del self._auto_procs[busid]
        if not proc.stopping:
            self._output.append(f"[auto {busid}] exited (code {code}); retrying while "
                                "auto re-attach is on\n")
        self._update_view()

    def _on_keep_toggled(self, on: bool) -> None:
        settings_store.set(_K_KEEP, on)
        if on:
            self._keepalive_next = 0.0
            self._manage_background()
            QTimer.singleShot(2500, lambda: self.refresh(probe=True))
        else:
            self._stop_keepalive()
        self._update_view()

    def _stop_keepalive(self) -> None:
        if self._keepalive is not None:
            self._keepalive.stop()
            self._keepalive = None

    def _manage_background(self) -> None:
        """Start/restart children the toggles ask for (with backoff)."""
        now = time.monotonic()
        if self._keep_chk.isChecked() and self._wsl is not None:
            distro = self._distro_name()
            alive = self._keepalive is not None and self._keepalive.is_running
            if distro and not alive and now >= self._keepalive_next:
                self._keepalive_next = now + _RESTART_BACKOFF_S
                self._keepalive = runner.keepalive_process(self._wsl, distro, self)
                self._keepalive.output.connect(
                    lambda line: self._output.append(f"[keep-alive] {line}\n"))
                self._keepalive.start()
                self._output.append(f"— keeping WSL ({distro}) running —\n")
        # Auto re-attach: needs the device shared + plugged in, and WSL up.
        wsl_up = self._wsl_running()
        by_bus = {d.busid: d for d in self._devices if d.busid}
        for busid in sorted(self._auto):
            dev = by_bus.get(busid)
            if dev is None or dev.state not in (UsbState.SHARED, UsbState.ATTACHED):
                continue
            if not wsl_up or self._auto_alive(busid) or now < self._auto_next.get(busid, 0.0):
                continue
            self._start_auto(busid)

    # ------------------------------------------------------------------
    # public API

    def shutdown(self) -> None:
        """Stop our children. Attached devices stay attached (that's usbipd's
        state, not ours); they just won't be re-attached automatically."""
        self._poll_timer.stop()
        for proc in self._auto_procs.values():
            proc.stop()
        self._auto_procs.clear()
        self._stop_keepalive()
