"""Copy-paste text for using an attached USB device from Docker in WSL.

Pure functions of a `SnippetContext` (selected device + project facts), so
they're unit-tested and the UI just renders them.

Containers always get USB access the hotplug-safe way: bind-mount /dev and
allow whole device *classes* via cgroup rules. That keeps working when the
board resets or re-enumerates (ESP32-S2/S3/C3 native USB does on every reset;
ttyACM0 can come back as ttyACM1) and covers raw USB for JTAG/OpenOCD. Passing
a single `--device` breaks on the first re-enumeration, so we don't offer it.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from app.subapps.usbipd.project import DEV_MOUNT_COMMENT, NEEDED_MAJORS, RULE_COMMENTS

DEFAULT_IMAGE = "espressif/idf:latest"
ELF_PLACEHOLDER = "build/your_app.elf"


@dataclass(frozen=True)
class JtagTarget:
    key: str
    label: str
    openocd: str     # openocd arguments
    gdb: str         # gdb executable


JTAG_TARGETS: tuple[JtagTarget, ...] = (
    JtagTarget("esp32s3", "ESP32-S3 · built-in USB-JTAG", "-f board/esp32s3-builtin.cfg",
               "xtensa-esp32s3-elf-gdb"),
    JtagTarget("esp32c3", "ESP32-C3 · built-in USB-JTAG", "-f board/esp32c3-builtin.cfg",
               "riscv32-esp-elf-gdb"),
    JtagTarget("esp32c6", "ESP32-C6 · built-in USB-JTAG", "-f board/esp32c6-builtin.cfg",
               "riscv32-esp-elf-gdb"),
    JtagTarget("esp32h2", "ESP32-H2 · built-in USB-JTAG", "-f board/esp32h2-builtin.cfg",
               "riscv32-esp-elf-gdb"),
    JtagTarget("esp32p4", "ESP32-P4 · built-in USB-JTAG", "-f board/esp32p4-builtin.cfg",
               "riscv32-esp-elf-gdb"),
    JtagTarget("esp32-prog", "ESP32 · ESP-Prog (FTDI)", "-f board/esp32-wrover-kit-3.3v.cfg",
               "xtensa-esp32-elf-gdb"),
)
DEFAULT_TARGET = "esp32s3"


def jtag_target(key: str) -> JtagTarget:
    return next((t for t in JTAG_TARGETS if t.key == key), JTAG_TARGETS[0])


@dataclass(frozen=True)
class SnippetContext:
    hardware_id: str = ""     # "303a:1001"
    node: str = ""            # serial node in WSL, by-id path preferred
    raw_node: str = ""        # the plain /dev/ttyACMn behind `node`
    usb_node: str = ""        # /dev/bus/usb/BBB/DDD
    image: str = DEFAULT_IMAGE
    target: str = DEFAULT_TARGET
    elf: str = ""             # firmware ELF, relative to the project folder
    workspace: str = ""       # project folder inside the container
    service: str = ""         # compose service of the dev container
    service_image: str = ""   # that service's image

    @property
    def jtag(self) -> JtagTarget:
        return jtag_target(self.target)

    @property
    def serial(self) -> str:
        return self.raw_node or "/dev/ttyACM0"

    @property
    def elf_or_placeholder(self) -> str:
        return self.elf or ELF_PLACEHOLDER


def _rules(fmt: str) -> list[str]:
    return [fmt.format(rule=f"c {m}:* rmw", comment=RULE_COMMENTS[m]) for m in NEEDED_MAJORS]


# ---------------------------------------------------------------------------
# containers


def docker_run(ctx: SnippetContext) -> str:
    rules = "".join(f"  --device-cgroup-rule='c {m}:* rmw' \\\n" for m in NEEDED_MAJORS)
    comments = "\n".join(_rules("#   {rule:<12} {comment}"))
    return f"""\
# Start a container with USB access. Run in your WSL shell, in the project folder.
#   -v /dev:/dev   {DEV_MOUNT_COMMENT}
# and allow these device classes:
{comments}
# For gdb from outside the container add:  -p 3333:3333
docker run --rm -it \\
  -v /dev:/dev \\
{rules}  --group-add dialout \\
  -v "$PWD":/project -w /project \\
  {ctx.image} bash
"""


def devcontainer_image(_ctx: SnippetContext) -> str:
    rules = ",\n    ".join(f'"--device-cgroup-rule=c {m}:* rmw"' for m in NEEDED_MAJORS)
    return f"""\
// .devcontainer/devcontainer.json — add these two properties to the top-level object
// (merge into "runArgs" / "mounts" if you already have them), then "Rebuild Container".
  "runArgs": [
    {rules}
  ],
  "mounts": ["source=/dev,target=/dev,type=bind"],
"""


def test_in_container(ctx: SnippetContext) -> str:
    shell = (f"docker compose exec {ctx.service} bash" if ctx.service
             else "docker exec -it <container> bash")
    usb = ctx.usb_node or "/dev/bus/usb/*/*"
    return f"""\
# Get a shell in the container: a VS Code terminal in the Dev Container, or from WSL:
#   {shell}

# 1. Are the device nodes there, and usable? (crw-rw-rw- = any user can use them)
ls -l {ctx.serial} {usb}

# 2. Serial: read the console for 5 s (press RESET on the board)
stty -F {ctx.serial} 115200 raw && timeout 5 cat {ctx.serial}

# 3. JTAG: should print both cores and "Listening on port 3333" (Ctrl+C to stop)
openocd {ctx.jtag.openocd}

# Nothing in /dev? Recreate the container after changing its config:
#   Dev Container: "Dev Containers: Rebuild Container" in VS Code
#   compose:       docker compose up -d --force-recreate
"""


# ---------------------------------------------------------------------------
# JTAG


def _bin(elf: str) -> str:
    return elf[:-4] + ".bin" if elf.endswith(".elf") else elf + ".bin"


def jtag_terminal(ctx: SnippetContext) -> str:
    t = ctx.jtag
    elf = ctx.elf_or_placeholder
    where = f" ({ctx.workspace})" if ctx.workspace else ""
    return f"""\
# JTAG debugging — {t.label}
# Run inside the container, in the project folder{where}.

# 1. Start OpenOCD and leave it running
openocd {t.openocd}
#    "openocd: command not found"?  Load ESP-IDF first:  . "$IDF_PATH/export.sh"

# 2. In a second terminal in the same container: connect gdb
{t.gdb} {elf} \\
  -ex "target extended-remote :3333" \\
  -ex "set remote hardware-watchpoint-limit 2" \\
  -ex "monitor reset halt" \\
  -ex "maintenance flush register-cache" \\
  -ex "thb app_main" -ex "continue"

# Flash over JTAG instead of serial (works, but slower over usbip):
openocd {t.openocd} -c "program_esp {_bin(elf)} 0x10000 verify reset exit"

# Problems?
#   LIBUSB_ERROR_ACCESS          -> WSL setup: fix "Device permissions", then Detach + Attach
#   could not find/open device   -> device not attached, or the container lacks the
#                                   /dev mount / "c 189:* rmw" rule (see Docker card)
#   JTAG gone after flashing     -> your firmware uses USB-OTG (TinyUSB), which takes
#                                   over the USB pins; the built-in JTAG disappears
"""


def openocd_service(ctx: SnippetContext) -> str:
    t = ctx.jtag
    image = ctx.service_image or ctx.image
    cmd = (f"""bash -c '[ -f "$$IDF_PATH/export.sh" ] && . "$$IDF_PATH/export.sh" """
           f""">/dev/null; exec openocd {t.openocd} -c "bind_to 0.0.0.0"'""")
    return f"""\
# OpenOCD as its own compose service: always running, and Docker restarts it when the
# board resets. Add under "services:" in docker-compose.yml, then:
#   docker compose up -d openocd
# gdb from another container in this compose file:  target extended-remote openocd:3333
# gdb from WSL or Windows:                          target extended-remote localhost:3333
# Only one OpenOCD can own the JTAG — don't also start one in your dev container.
services:
    openocd:
        image: {image}
        command: {cmd}
        volumes:
            - /dev:/dev
        device_cgroup_rules:
            - "c 189:* rmw"   # {RULE_COMMENTS[189]}
        ports:
            - "3333:3333"     # gdb
            - "4444:4444"     # telnet
        restart: unless-stopped
"""


# ---------------------------------------------------------------------------
# VS Code (cpptools debugger inside the Dev Container)

OPENOCD_TASK = "OpenOCD"


def vscode_task(ctx: SnippetContext) -> dict:
    # Tasks run in a non-interactive shell, which doesn't source ~/.bashrc —
    # load ESP-IDF explicitly when the image has it.
    cmd = ('[ -f "$IDF_PATH/export.sh" ] && . "$IDF_PATH/export.sh" >/dev/null 2>&1; '
           f"exec openocd {ctx.jtag.openocd}")
    return {
        "label": OPENOCD_TASK,
        "type": "shell",
        "command": cmd,
        "isBackground": True,
        "problemMatcher": {
            "owner": "openocd",
            "pattern": {"regexp": "^__no_problems__$"},
            "background": {
                "activatesOnStart": True,
                "beginsPattern": "Open On-Chip Debugger",
                "endsPattern": "Listening on port 3333",
            },
        },
    }


def vscode_launch(ctx: SnippetContext) -> dict:
    t = ctx.jtag
    return {
        "name": f"{t.label.split(' ·')[0]} JTAG (OpenOCD)",
        "type": "cppdbg",
        "request": "launch",
        "program": "${workspaceFolder}/" + ctx.elf_or_placeholder,
        "cwd": "${workspaceFolder}",
        "MIMode": "gdb",
        "miDebuggerPath": t.gdb,
        "miDebuggerServerAddress": "localhost:3333",
        "preLaunchTask": OPENOCD_TASK,
        "stopAtEntry": False,
        "externalConsole": False,
        "setupCommands": [
            {"text": "set remote hardware-watchpoint-limit 2", "ignoreFailures": True},
        ],
        "postRemoteConnectCommands": [
            {"text": "monitor reset halt"},
            {"text": "maintenance flush register-cache"},
            {"text": "thb app_main"},
        ],
    }


def vscode(ctx: SnippetContext) -> str:
    task = json.dumps(vscode_task(ctx), indent=4)
    launch = json.dumps(vscode_launch(ctx), indent=4)
    return f"""\
// F5 debugging in the Dev Container (C/C++ extension). "Add to .vscode" writes these
// for you; by hand: add the first block to "tasks" in .vscode/tasks.json and the
// second to "configurations" in .vscode/launch.json.
// gdb is found via PATH: Dev Containers load ~/.bashrc, which sources ESP-IDF.

// .vscode/tasks.json -> "tasks": [ ... ]
{task}

// .vscode/launch.json -> "configurations": [ ... ]
{launch}
"""
