"""WSL-side prerequisites for using USB devices in Docker, checked and fixed
from the app instead of copy-pasted shell.

`CHECK_SCRIPT` runs as the distro's default user (no sudo) and prints facts;
`evaluate()` turns them into a checklist; `build_fix_script()` produces the
root script for the failing, fixable items, run via `wsl -u root` (no
password needed — WSL lets Windows run commands as root in its own distros).
All pure, so it's unit-tested.
"""
from __future__ import annotations

import contextlib
import re
from dataclasses import dataclass
from enum import Enum

from app.subapps.usbipd.model import VENDORS

RULES_PATH = "/etc/udev/rules.d/99-usbipd-dev.rules"

CHECK_SCRIPT = r"""
echo "user $(id -un)"
echo "groups $(id -nG)"
echo "pid1 $(cat /proc/1/comm 2>/dev/null)"
echo "udevd $(systemctl is-active systemd-udevd 2>/dev/null || echo inactive)"
f=/etc/udev/rules.d/99-usbipd-dev.rules
if [ -f "$f" ]; then
  grep -q 'ttyACM' "$f" && grep -q '0666' "$f" && echo "rule_tty yes"
  echo "rule_vids $(sed -n 's/.*idVendor}=="\([0-9a-fA-F]\{4\}\)".*/\1/p' "$f" | tr '\n' ' ')"
fi
if command -v docker >/dev/null 2>&1; then
  out=$(timeout 8 docker info 2>&1)
  case "$out" in
    *"permission denied"*) echo "docker noaccess" ;;
    *"Cannot connect"*|*"Is the docker daemon running"*) echo "docker stopped" ;;
    *"Server Version"*) echo "docker ok" ;;
    *) echo "docker unknown" ;;
  esac
else
  echo "docker missing"
fi
command -v lsusb >/dev/null 2>&1 && echo "lsusb yes"
grep -qs '^[[:space:]]*systemd[[:space:]]*=[[:space:]]*true' /etc/wsl.conf && echo "wslconf yes"
echo "#end"
"""


@dataclass(frozen=True)
class WslFacts:
    user: str = ""
    groups: frozenset[str] = frozenset()
    pid1: str = ""
    udevd: str = ""
    rule_tty: bool = False
    rule_vids: frozenset[int] = frozenset()
    docker: str = "missing"      # ok | noaccess | stopped | missing | unknown
    lsusb: bool = False
    wslconf_systemd: bool = False


def parse_facts(text: str) -> WslFacts | None:
    """None if the script didn't run to the end (WSL not reachable)."""
    lines = [ln.strip() for ln in text.replace("\r", "").split("\n") if ln.strip()]
    if "#end" not in lines:
        return None
    kv: dict[str, str] = {}
    for ln in lines:
        key, _, value = ln.partition(" ")
        kv[key] = value.strip()
    vids = set()
    for v in kv.get("rule_vids", "").split():
        with contextlib.suppress(ValueError):
            vids.add(int(v, 16))
    return WslFacts(
        user=kv.get("user", ""),
        groups=frozenset(kv.get("groups", "").split()),
        pid1=kv.get("pid1", ""),
        udevd=kv.get("udevd", ""),
        rule_tty=kv.get("rule_tty") == "yes",
        rule_vids=frozenset(vids),
        docker=kv.get("docker", "missing"),
        lsusb=kv.get("lsusb") == "yes",
        wslconf_systemd=kv.get("wslconf") == "yes",
    )


class Fix(Enum):
    SYSTEMD = "Enable systemd in /etc/wsl.conf"
    RULES = f"Write udev rule {RULES_PATH}"
    DIALOUT = "Add you to the dialout group"
    DOCKER_GROUP = "Add you to the docker group"
    DOCKER_START = "Start the Docker service"
    USBUTILS = "Install usbutils (lsusb)"


# Fixes that only apply to WSL sessions started afterwards.
NEEDS_RESTART = {Fix.SYSTEMD, Fix.DIALOUT, Fix.DOCKER_GROUP}


@dataclass(frozen=True)
class Check:
    key: str
    title: str
    ok: bool | None       # None = warning / not applicable
    detail: str
    fix: Fix | None = None


def evaluate(facts: WslFacts, needed_vids: set[int]) -> list[Check]:
    checks: list[Check] = []
    systemd = facts.pid1 == "systemd"
    if systemd:
        checks.append(Check("systemd", "systemd", True, "running as PID 1"))
    elif facts.wslconf_systemd:
        checks.append(Check("systemd", "systemd", False,
                            "enabled in /etc/wsl.conf — restart WSL to apply"))
    else:
        checks.append(Check("systemd", "systemd", False,
                            "off — udev (device permissions) needs it", Fix.SYSTEMD))

    if facts.udevd == "active":
        checks.append(Check("udev", "udev", True, "systemd-udevd is running"))
    else:
        checks.append(Check("udev", "udev", False,
                            "not running — starts with systemd" if not systemd
                            else f"systemd-udevd is {facts.udevd or 'not running'}"))

    missing = sorted(needed_vids - facts.rule_vids)
    if facts.rule_tty and not missing:
        checks.append(Check("rules", "Device permissions", True,
                            "serial + USB/JTAG nodes usable by any user (containers too)"))
    elif not facts.rule_tty:
        checks.append(Check("rules", "Device permissions", False,
                            "no udev rule — non-root users get “permission denied”, "
                            "OpenOCD LIBUSB_ERROR_ACCESS", Fix.RULES))
    else:
        ids = ", ".join(f"{v:04x}" for v in missing)
        checks.append(Check("rules", "Device permissions", False,
                            f"udev rule doesn't cover USB vendor {ids} (JTAG)", Fix.RULES))

    if "dialout" in facts.groups:
        checks.append(Check("dialout", "dialout group", True,
                            f"{facts.user or 'you'} can open serial ports in WSL"))
    else:
        checks.append(Check("dialout", "dialout group", False,
                            "needed for serial ports in WSL without sudo", Fix.DIALOUT))

    docker = {
        "ok": Check("docker", "Docker", True, "docker works without sudo"),
        "noaccess": Check("docker", "Docker", False,
                          "permission denied on the docker socket", Fix.DOCKER_GROUP),
        "stopped": Check("docker", "Docker", False, "the Docker service isn't running",
                         Fix.DOCKER_START),
        "missing": Check("docker", "Docker", None,
                         "no docker in this distro — install Docker Engine, or enable "
                         "WSL integration in Docker Desktop"),
    }.get(facts.docker, Check("docker", "Docker", None, "couldn't query docker"))
    checks.append(docker)

    checks.append(Check("lsusb", "lsusb", True, "usbutils installed") if facts.lsusb
                  else Check("lsusb", "lsusb", None, "optional — for checking devices",
                             Fix.USBUTILS))
    return checks


def dev_vids(extra: set[int] | None = None) -> list[int]:
    """Vendor ids the udev rule opens up: known dev-board vendors + `extra`."""
    return sorted(set(VENDORS) | (extra or set()))


def udev_rules_text(vids: list[int]) -> str:
    lines = [
        "# Written by SCAFFOLD (USB -> WSL): serial ports and USB debug probes",
        "# usable by any user, including non-root users inside containers.",
        'SUBSYSTEM=="tty", KERNEL=="ttyACM[0-9]*|ttyUSB[0-9]*", MODE="0666"',
    ]
    lines += [f'SUBSYSTEM=="usb", ATTR{{idVendor}}=="{v:04x}", MODE="0666"' for v in vids]
    return "\n".join(lines) + "\n"


_USER = re.compile(r"^[a-z_][a-z0-9_-]{0,31}\$?$")


def build_fix_script(user: str, fixes: list[Fix], vids: list[int]) -> str:
    """Root shell script applying `fixes`. Raises ValueError on a bad user name
    (it's interpolated into the script)."""
    if not _USER.match(user):
        raise ValueError(f"unexpected WSL user name {user!r}")
    out = ["rc=0", f"U='{user}'", 'step() { echo "== $*"; }']
    for fix in fixes:
        out.append(f'step "{fix.value}"')
        if fix is Fix.SYSTEMD:
            out.append(
                "touch /etc/wsl.conf\n"
                "if grep -qs '^[[:space:]]*systemd[[:space:]]*=' /etc/wsl.conf; then\n"
                "  sed -i 's/^[[:space:]]*systemd[[:space:]]*=.*/systemd=true/' /etc/wsl.conf\n"
                "elif grep -qs '^\\[boot\\]' /etc/wsl.conf; then\n"
                "  sed -i '/^\\[boot\\]/a systemd=true' /etc/wsl.conf\n"
                "else\n"
                "  printf '\\n[boot]\\nsystemd=true\\n' >> /etc/wsl.conf\n"
                "fi || rc=1"
            )
        elif fix is Fix.RULES:
            out.append(f"cat > {RULES_PATH} <<'EOF' || rc=1\n{udev_rules_text(vids)}EOF")
            out.append(
                "if systemctl is-active --quiet systemd-udevd 2>/dev/null; then\n"
                "  udevadm control --reload-rules && udevadm trigger || rc=1\n"
                "else\n"
                "  echo 'udev is not running yet; the rule applies after WSL restarts'\n"
                "fi"
            )
        elif fix is Fix.DIALOUT:
            out.append('usermod -aG dialout "$U" || rc=1')
        elif fix is Fix.DOCKER_GROUP:
            out.append('getent group docker >/dev/null || groupadd docker\n'
                       'usermod -aG docker "$U" || rc=1')
        elif fix is Fix.DOCKER_START:
            out.append("systemctl enable --now docker || rc=1")
        elif fix is Fix.USBUTILS:
            out.append("export DEBIAN_FRONTEND=noninteractive\n"
                       "apt-get install -y usbutils || "
                       "{ apt-get update && apt-get install -y usbutils; } || rc=1")
    out.append('[ "$rc" = 0 ] && echo "== done" || echo "== some steps failed"')
    out.append('exit "$rc"')
    return "\n".join(out) + "\n"
