"""Pure data + parsing for the USB → WSL subapp (unit-tested without usbipd).

Sources of truth:

* `usbipd state` — JSON (usbipd-win ≥ 4), root `{"Devices": [...]}`; each
  device has `BusId`, `ClientIPAddress`, `Description`, `InstanceId`,
  `IsForced`, `PersistedGuid`, `StubInstanceId`. A device is
  *connected* when `BusId` is set, *shared* (bound) when `PersistedGuid` is
  set and *attached* when `ClientIPAddress` is set.
* `wsl.exe -l -v` — distro table (UTF-16 unless `WSL_UTF8=1`).
* our own probe script run inside WSL (see `WSL_PROBE_SCRIPT`), one line per
  serial node: `<node> <vid> <pid> <by-id path or ->`.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from enum import Enum


class UsbState(Enum):
    NOT_SHARED = "Not shared"
    SHARED = "Shared"
    ATTACHED = "Attached to WSL"
    OFFLINE = "Shared · unplugged"   # bound, but not plugged in right now


# USB vendor id -> (short label, badge kind). Kinds map to #Badge[kind=...] QSS.
VENDORS: dict[int, tuple[str, str]] = {
    0x303A: ("Espressif", "esp"),
    0x10C4: ("CP210x", "bridge"),
    0x1A86: ("CH34x", "bridge"),
    0x0403: ("FTDI", "bridge"),
    0x067B: ("Prolific", "bridge"),
    0x2E8A: ("Raspberry Pi", "bridge"),
    0x0483: ("STMicro", "bridge"),
    0x1366: ("SEGGER", "bridge"),
    0x0D28: ("DAPLink", "bridge"),
    0x1FC9: ("NXP", "bridge"),
    0x1915: ("Nordic", "bridge"),
    0x2341: ("Arduino", "bridge"),
    0x239A: ("Adafruit", "bridge"),
    0x03EB: ("Microchip", "bridge"),
    0x04D8: ("Microchip", "bridge"),
    0x0451: ("TI", "bridge"),
    0x1D50: ("OpenMoko/OSS", "bridge"),
}

# Descriptions of devices that are usually a bad idea to take away from
# Windows (sharing them detaches them from the host).
_RISKY = re.compile(
    r"keyboard|mouse|bluetooth|touch|fingerprint|webcam|camera|hub|"
    r"input device|audio|headset|wireless|smart card",
    re.I,
)

_VIDPID = re.compile(r"VID_([0-9A-F]{4})&PID_([0-9A-F]{4})", re.I)


@dataclass(frozen=True)
class UsbDevice:
    busid: str            # "" when unplugged (persisted only)
    description: str
    instance_id: str
    vid: int | None
    pid: int | None
    guid: str             # persisted guid ("" when not bound)
    client_ip: str        # "" when not attached
    forced: bool = False

    @property
    def key(self) -> str:
        """Stable list key: bus id when plugged in, else the persisted guid."""
        return self.busid or f"guid:{self.guid}"

    @property
    def hardware_id(self) -> str:
        """`303a:1001` style id ("" when unknown)."""
        if self.vid is None or self.pid is None:
            return ""
        return f"{self.vid:04x}:{self.pid:04x}"

    @property
    def state(self) -> UsbState:
        if not self.busid:
            return UsbState.OFFLINE
        if self.client_ip:
            return UsbState.ATTACHED
        if self.guid:
            return UsbState.SHARED
        return UsbState.NOT_SHARED

    @property
    def vendor(self) -> tuple[str, str] | None:
        return VENDORS.get(self.vid) if self.vid is not None else None

    @property
    def is_risky(self) -> bool:
        """True for HID/Bluetooth/camera-like devices you rarely want in WSL."""
        return bool(_RISKY.search(self.description))


def parse_vid_pid(instance_id: str) -> tuple[int | None, int | None]:
    m = _VIDPID.search(instance_id or "")
    if m is None:
        return None, None
    return int(m.group(1), 16), int(m.group(2), 16)


def _get(d: dict, name: str):
    """Case-insensitive key lookup (the JSON is PascalCase today)."""
    if name in d:
        return d[name]
    lower = name.lower()
    for k, v in d.items():
        if k.lower() == lower:
            return v
    return None


def parse_state(text: str) -> list[UsbDevice]:
    """Parse `usbipd state` JSON. Raises ValueError on malformed output.

    Order: plugged-in devices by bus id (numerically), then unplugged ones.
    """
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise ValueError(f"usbipd state: invalid JSON ({e})") from e
    if not isinstance(data, dict):
        raise ValueError("usbipd state: unexpected JSON root")
    devices = []
    for raw in _get(data, "Devices") or []:
        if not isinstance(raw, dict):
            continue
        instance = str(_get(raw, "InstanceId") or "")
        vid, pid = parse_vid_pid(instance)
        devices.append(UsbDevice(
            busid=str(_get(raw, "BusId") or ""),
            description=str(_get(raw, "Description") or "Unknown USB device"),
            instance_id=instance,
            vid=vid,
            pid=pid,
            guid=str(_get(raw, "PersistedGuid") or ""),
            client_ip=str(_get(raw, "ClientIPAddress") or ""),
            forced=bool(_get(raw, "IsForced")),
        ))
    return sorted(devices, key=_sort_key)


def _sort_key(d: UsbDevice) -> tuple:
    if not d.busid:
        return (1, (), d.description.lower())
    parts = tuple(int(p) if p.isdigit() else 0 for p in re.split(r"[-.]", d.busid))
    return (0, parts, "")


# ---------------------------------------------------------------------------
# WSL


@dataclass(frozen=True)
class WslDistro:
    name: str
    running: bool
    version: int
    default: bool

    @property
    def is_docker_internal(self) -> bool:
        return self.name.lower().startswith("docker-desktop")


def decode_wsl_output(raw: bytes) -> str:
    """wsl.exe prints UTF-16LE unless WSL_UTF8=1 took effect; handle both."""
    if len(raw) >= 2 and (raw[:2] == b"\xff\xfe" or raw[1:2] == b"\x00"):
        text = raw.decode("utf-16-le", "replace")
    else:
        text = raw.decode("utf-8", "replace")
    return text.replace("﻿", "").replace("\x00", "")


def parse_wsl_list(text: str) -> list[WslDistro]:
    """Parse `wsl -l -v`:

        NAME            STATE           VERSION
      * Ubuntu-26.04    Running         2
        docker-desktop  Stopped         2
    """
    out = []
    for line in text.replace("\r", "").split("\n"):
        stripped = line.strip()
        if not stripped or stripped.upper().startswith("NAME"):
            continue
        default = stripped.startswith("*")
        parts = stripped.lstrip("*").split()
        if len(parts) < 3 or not parts[-1].isdigit():
            continue
        # Names can't contain spaces, but be lenient: state is the second-last.
        name = " ".join(parts[:-2])
        out.append(WslDistro(name=name, running=parts[-2].lower() == "running",
                             version=int(parts[-1]), default=default))
    return out


# One line per device node, POSIX sh only:
#   tty <node> <vid> <pid> <by-id or -> <mode>   — serial nodes (sysfs walked up
#                                                  from the tty to its USB device)
#   usb <node> <vid> <pid> - <mode>              — raw USB nodes (libusb: OpenOCD)
WSL_PROBE_SCRIPT = r"""
for n in /dev/ttyACM* /dev/ttyUSB*; do
  [ -e "$n" ] || continue
  d=$(readlink -f "/sys/class/tty/${n#/dev/}/device" 2>/dev/null)
  while [ -n "$d" ] && [ "$d" != "/" ] && [ ! -f "$d/idVendor" ]; do d=${d%/*}; done
  v=-; p=-
  [ -f "$d/idVendor" ] && v=$(cat "$d/idVendor") && p=$(cat "$d/idProduct")
  b=-
  for l in /dev/serial/by-id/*; do
    [ -e "$l" ] && [ "$(readlink -f "$l")" = "$n" ] && b=$l && break
  done
  echo "tty $n $v $p $b $(stat -c %a "$n")"
done
for d in /sys/bus/usb/devices/*; do
  [ -f "$d/idVendor" ] && [ -f "$d/busnum" ] && [ -f "$d/devnum" ] || continue
  n=$(printf '/dev/bus/usb/%03d/%03d' "$(cat "$d/busnum")" "$(cat "$d/devnum")")
  [ -e "$n" ] || continue
  echo "usb $n $(cat "$d/idVendor") $(cat "$d/idProduct") - $(stat -c %a "$n")"
done
echo "#kernel $(uname -r)"
"""


@dataclass(frozen=True)
class WslNode:
    node: str          # /dev/ttyACM0 or /dev/bus/usb/001/003
    vid: int | None
    pid: int | None
    by_id: str = ""    # /dev/serial/by-id/... or "" (tty only)
    mode: str = ""     # octal permissions, e.g. "666"

    @property
    def best_path(self) -> str:
        """Stable by-id path when udev provides one, else the raw node."""
        return self.by_id or self.node

    @property
    def open_to_all(self) -> bool | None:
        """True if any user (e.g. a non-root container user) can read+write it."""
        if not self.mode or not self.mode.isdigit():
            return None
        return int(self.mode[-1]) & 6 == 6


@dataclass(frozen=True)
class WslProbe:
    nodes: tuple[WslNode, ...] = ()       # serial (tty) nodes
    usb: tuple[WslNode, ...] = ()         # raw USB device nodes
    kernel: str = ""

    @staticmethod
    def _match(nodes, vid: int | None, pid: int | None) -> list[WslNode]:
        if vid is None:
            return []
        return [n for n in nodes if n.vid == vid and (pid is None or n.pid == pid)]

    def nodes_for(self, vid: int | None, pid: int | None) -> list[WslNode]:
        return self._match(self.nodes, vid, pid)

    def usb_for(self, vid: int | None, pid: int | None) -> list[WslNode]:
        return self._match(self.usb, vid, pid)


def _hex(s: str) -> int | None:
    try:
        return int(s, 16)
    except ValueError:
        return None


def parse_wsl_probe(text: str) -> WslProbe:
    tty, usb, kernel = [], [], ""
    for line in text.replace("\r", "").split("\n"):
        line = line.strip()
        if line.startswith("#kernel"):
            kernel = line[len("#kernel"):].strip()
            continue
        parts = line.split()
        if len(parts) != 6 or parts[0] not in ("tty", "usb") or not parts[1].startswith("/dev/"):
            continue
        kind, node, vid, pid, by_id, mode = parts
        entry = WslNode(node, _hex(vid), _hex(pid), "" if by_id == "-" else by_id, mode)
        (tty if kind == "tty" else usb).append(entry)
    return WslProbe(tuple(tty), tuple(usb), kernel)
