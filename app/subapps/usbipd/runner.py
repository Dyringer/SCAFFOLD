"""Run usbipd / wsl.exe / winget for the USB → WSL subapp.

Everything goes through `subprocess` with CREATE_NO_WINDOW rather than
QProcess: the app is a windowed build and polls `usbipd state` every couple of
seconds, and a console program started from a GUI process flashes a console
window otherwise. Blocking calls (`run`, `run_elevated`, `take_snapshot`) are
meant for the worker pool (app.core.async_runner); long-lived ones
(`usbipd attach --auto-attach`, the WSL keep-alive) use `BackgroundProcess`.

`bind` / `unbind` need administrator rights. Rather than asking the user to
run the whole app elevated, `run_elevated` launches just that one command via
ShellExecuteEx("runas") — one UAC prompt — and captures its output through a
temp file, since an elevated child's pipes can't be inherited.
"""
from __future__ import annotations

import contextlib
import ctypes
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import QObject, Signal

from app.subapps.usbipd.model import (
    WSL_PROBE_SCRIPT,
    UsbDevice,
    WslDistro,
    WslProbe,
    decode_wsl_output,
    parse_state,
    parse_wsl_list,
    parse_wsl_probe,
)

log = logging.getLogger(__name__)

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# usbipd exit codes (Usbipd/ExitCode.cs).
EXIT_ACCESS_DENIED = 3
# Our own pseudo exit codes.
CODE_NOT_FOUND = -1
CODE_TIMEOUT = -2
CODE_UAC_DECLINED = -3

WINGET_PACKAGE = "dorssel.usbipd-win"


def _program_files() -> Path:
    return Path(os.environ.get("PROGRAMW6432") or os.environ.get("PROGRAMFILES")
                or r"C:\Program Files")


def find_usbipd() -> str | None:
    """usbipd on PATH, else the default install folder (PATH of an already
    running app isn't refreshed after a fresh install)."""
    found = shutil.which("usbipd")
    if found:
        return found
    default = _program_files() / "usbipd-win" / "usbipd.exe"
    return str(default) if default.is_file() else None


def find_wsl() -> str | None:
    found = shutil.which("wsl")
    if found:
        return found
    default = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "wsl.exe"
    return str(default) if default.is_file() else None


def is_admin() -> bool:
    if sys.platform != "win32":
        return os.geteuid() == 0 if hasattr(os, "geteuid") else False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def decode(raw: bytes) -> str:
    """Console output: UTF-8 if it is, else the OEM code page."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("oem" if sys.platform == "win32" else "latin-1", "replace")
    # winget/progress spinners redraw with CR and backspaces.
    return text.replace("\r\n", "\n").replace("\b", "").replace("\r", "\n")


@dataclass
class CmdResult:
    argv: list[str]
    code: int
    output: str = ""

    @property
    def ok(self) -> bool:
        return self.code == 0

    @property
    def command(self) -> str:
        """Display form: program stem + args."""
        if not self.argv:
            return ""
        return " ".join([Path(self.argv[0]).stem, *self.argv[1:]])

    def summary(self) -> str:
        """The most useful single line: the last error, else the last line."""
        if self.code == CODE_UAC_DECLINED:
            return "The administrator prompt was declined."
        if self.code == EXIT_ACCESS_DENIED:
            return "Access denied — this needs administrator rights."
        lines = [ln.strip() for ln in self.output.splitlines() if ln.strip()]
        errors = [ln for ln in lines if "error" in ln.lower()]
        line = (errors or lines or [f"exit code {self.code}"])[-1]
        for prefix in ("usbipd: error:", "usbipd: warning:", "usbipd: info:"):
            if line.lower().startswith(prefix):
                line = line[len(prefix):].strip()
        return line


def run(argv: list[str], *, timeout: float = 30.0, stdin: str | None = None,
        env: dict[str, str] | None = None,
        decoder: Callable[[bytes], str] = decode) -> CmdResult:
    """Run to completion without a console window; never raises."""
    try:
        proc = subprocess.run(
            argv,
            input=stdin.encode() if stdin is not None else None,
            stdin=None if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            env=env,
            creationflags=_NO_WINDOW,
        )
    except FileNotFoundError:
        return CmdResult(argv, CODE_NOT_FOUND, f"{argv[0]} not found")
    except subprocess.TimeoutExpired:
        return CmdResult(argv, CODE_TIMEOUT, f"timed out after {timeout:.0f} s")
    except OSError as e:
        return CmdResult(argv, CODE_NOT_FOUND, str(e))
    return CmdResult(argv, proc.returncode, decoder(proc.stdout or b""))


# ---------------------------------------------------------------------------
# elevation


def _shell_execute_runas(file: str, params: str, timeout_s: float, hwnd: int = 0) -> int:
    """ShellExecuteEx(verb="runas"), wait, return the exit code.

    Returns CODE_UAC_DECLINED if the user says no, CODE_TIMEOUT if it doesn't
    finish in time.
    """
    from ctypes import wintypes

    class ShellExecuteInfo(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD), ("fMask", wintypes.ULONG),
            ("hwnd", wintypes.HWND), ("lpVerb", wintypes.LPCWSTR),
            ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
            ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int),
            ("hInstApp", wintypes.HINSTANCE), ("lpIDList", ctypes.c_void_p),
            ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
            ("dwHotKey", wintypes.DWORD), ("hIconOrMonitor", wintypes.HANDLE),
            ("hProcess", wintypes.HANDLE),
        ]

    see_mask_nocloseprocess, see_mask_noasync, sw_hide = 0x40, 0x100, 0
    error_cancelled, wait_timeout = 1223, 0x102

    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(ShellExecuteInfo)]
    shell32.ShellExecuteExW.restype = wintypes.BOOL
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    info = ShellExecuteInfo()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = see_mask_nocloseprocess | see_mask_noasync
    info.hwnd = hwnd or None
    info.lpVerb = "runas"
    info.lpFile = file
    info.lpParameters = params
    info.nShow = sw_hide
    if not shell32.ShellExecuteExW(ctypes.byref(info)):
        err = ctypes.get_last_error()
        if err == error_cancelled:
            return CODE_UAC_DECLINED
        raise OSError(err, ctypes.FormatError(err))
    if not info.hProcess:
        return 0
    try:
        if kernel32.WaitForSingleObject(info.hProcess, int(timeout_s * 1000)) == wait_timeout:
            return CODE_TIMEOUT
        code = wintypes.DWORD()
        kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(code))
        return int(code.value)
    finally:
        kernel32.CloseHandle(info.hProcess)


def run_elevated(argv: list[str], *, timeout: float = 120.0, hwnd: int = 0) -> CmdResult:
    """Run `argv` as administrator (one UAC prompt); runs directly if we
    already are. Output is captured via a temp file."""
    if is_admin() or sys.platform != "win32":
        return run(argv, timeout=timeout)
    fd, out_path = tempfile.mkstemp(prefix="scaffold-usbipd-", suffix=".log")
    os.close(fd)
    # cmd /s /c "<line>" strips exactly the outer quotes, keeping the inner ones.
    line = f'{subprocess.list2cmdline(argv)} > "{out_path}" 2>&1'
    comspec = os.environ.get("COMSPEC", "cmd.exe")
    try:
        code = _shell_execute_runas(comspec, f'/d /s /c "{line}"', timeout, hwnd)
    except OSError as e:
        return CmdResult(argv, CODE_NOT_FOUND, f"Could not elevate: {e}")
    finally:
        try:
            output = decode(Path(out_path).read_bytes())
        except OSError:
            output = ""
        with contextlib.suppress(OSError):
            Path(out_path).unlink()
    if code == CODE_TIMEOUT:
        output += f"\ntimed out after {timeout:.0f} s"
    return CmdResult(argv, code, output)


# ---------------------------------------------------------------------------
# polling


def _wsl_env() -> dict[str, str]:
    env = dict(os.environ)
    env["WSL_UTF8"] = "1"     # wsl.exe's own messages in UTF-8, not UTF-16
    return env


def list_distros(wsl: str) -> list[WslDistro]:
    res = run([wsl, "--list", "--verbose"], timeout=15, env=_wsl_env(),
              decoder=decode_wsl_output)
    return parse_wsl_list(res.output) if res.ok else []


def probe_wsl(wsl: str, distro: str) -> WslProbe | None:
    """USB serial nodes (and kernel version) inside `distro`; None on failure."""
    res = run([wsl, "--distribution", distro, "--exec", "sh", "-s"],
              stdin=WSL_PROBE_SCRIPT, timeout=15, env=_wsl_env())
    return parse_wsl_probe(res.output) if res.ok else None


def wsl_check(wsl: str, distro: str) -> CmdResult:
    """Run the setup checks (wsl_setup.CHECK_SCRIPT) as the distro's default user."""
    from app.subapps.usbipd.wsl_setup import CHECK_SCRIPT
    return run([wsl, "--distribution", distro, "--exec", "sh", "-s"],
               stdin=CHECK_SCRIPT, timeout=40, env=_wsl_env())


def wsl_root_script(wsl: str, distro: str, script: str, *, timeout: float = 600) -> CmdResult:
    """Run a shell script as root in `distro` (WSL allows this without a password)."""
    return run([wsl, "--distribution", distro, "--user", "root", "--exec", "sh", "-s"],
               stdin=script, timeout=timeout, env=_wsl_env())


def terminate_distro(wsl: str, distro: str) -> CmdResult:
    return run([wsl, "--terminate", distro], timeout=60, env=_wsl_env(),
               decoder=decode_wsl_output)


@dataclass
class Snapshot:
    devices: list[UsbDevice] | None = None   # None = usbipd unavailable / failed
    error: str = ""
    distros: list[WslDistro] = field(default_factory=list)
    probe: WslProbe | None = None
    probed_distro: str = ""


def pick_distro(distros: list[WslDistro], preferred: str) -> WslDistro | None:
    """`preferred` if present, else the default (skipping Docker Desktop's
    internal distros), else the first WSL 2 one."""
    usable = [d for d in distros if d.version == 2 and not d.is_docker_internal]
    for d in usable:
        if d.name == preferred:
            return d
    return next((d for d in usable if d.default), usable[0] if usable else None)


def take_snapshot(usbipd: str | None, wsl: str | None, preferred_distro: str,
                  want_probe: bool) -> Snapshot:
    """Blocking: `usbipd state`, `wsl -l -v`, and optionally the /dev probe."""
    snap = Snapshot()
    if usbipd:
        res = run([usbipd, "state"], timeout=15)
        if res.ok:
            try:
                snap.devices = parse_state(res.output)
            except ValueError as e:
                snap.error = str(e)
        else:
            snap.error = res.summary()
    if wsl:
        snap.distros = list_distros(wsl)
        distro = pick_distro(snap.distros, preferred_distro)
        if want_probe and distro is not None and distro.running:
            snap.probe = probe_wsl(wsl, distro.name)
            snap.probed_distro = distro.name
    return snap


# ---------------------------------------------------------------------------
# long-running children


class BackgroundProcess(QObject):
    """A console child kept running in the background (no window), with its
    output streamed line by line. Used for `usbipd attach --auto-attach` and
    the WSL keep-alive. Signals are emitted from a reader thread; Qt queues
    them to the GUI thread."""

    output = Signal(str)     # one line, without newline
    exited = Signal(int)     # exit code (after stop(): whatever the kill gave)

    def __init__(self, argv: list[str], *, env: dict[str, str] | None = None,
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.argv = argv
        self._env = env
        self._proc: subprocess.Popen[bytes] | None = None
        self.stopping = False

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self) -> bool:
        if self.is_running:
            return True
        self.stopping = False
        try:
            self._proc = subprocess.Popen(
                self.argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, env=self._env, creationflags=_NO_WINDOW,
            )
        except OSError as e:
            log.warning("could not start %s: %s", self.argv, e)
            self._emit(self.output, f"could not start: {e}")
            return False
        log.info("background: %s (pid %s)", " ".join(self.argv), self._proc.pid)
        threading.Thread(target=self._pump, args=(self._proc,), daemon=True,
                         name=f"bg-{Path(self.argv[0]).stem}").start()
        return True

    def stop(self) -> None:
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return
        self.stopping = True
        with contextlib.suppress(OSError):
            proc.kill()

    def _pump(self, proc: subprocess.Popen[bytes]) -> None:
        assert proc.stdout is not None
        for raw in iter(proc.stdout.readline, b""):
            line = decode(raw).strip()
            if line:
                self._emit(self.output, line)
        code = proc.wait()
        self._emit(self.exited, code)

    @staticmethod
    def _emit(signal, value) -> None:
        # The owner may already be gone at app exit.
        with contextlib.suppress(RuntimeError):
            signal.emit(value)


def auto_attach_process(usbipd: str, busid: str, parent: QObject | None = None
                        ) -> BackgroundProcess:
    return BackgroundProcess([usbipd, "attach", "--wsl", "--busid", busid, "--auto-attach"],
                             parent=parent)


def keepalive_process(wsl: str, distro: str, parent: QObject | None = None
                      ) -> BackgroundProcess:
    """Holds a WSL session open so the VM (and attached devices) stay up."""
    return BackgroundProcess([wsl, "--distribution", distro, "--exec", "sleep", "infinity"],
                             env=_wsl_env(), parent=parent)


# ---------------------------------------------------------------------------
# argv builders (pure)


def bind_args(usbipd: str, busid: str, *, force: bool = False) -> list[str]:
    return [usbipd, "bind", "--busid", busid, *(["--force"] if force else [])]


def unbind_args(usbipd: str, *, busid: str = "", guid: str = "") -> list[str]:
    if guid and not busid:
        return [usbipd, "unbind", "--guid", guid]
    return [usbipd, "unbind", "--busid", busid]


def attach_args(usbipd: str, busid: str) -> list[str]:
    return [usbipd, "attach", "--wsl", "--busid", busid]


def detach_args(usbipd: str, busid: str = "") -> list[str]:
    return [usbipd, "detach", *(["--busid", busid] if busid else ["--all"])]


def winget_install_args() -> list[str]:
    return ["winget", "install", "--exact", "--id", WINGET_PACKAGE,
            "--accept-source-agreements", "--accept-package-agreements",
            "--disable-interactivity"]
