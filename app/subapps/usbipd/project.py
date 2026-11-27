"""Look at the user's project folder and wire USB access into it.

* Finds how the container is started: a compose file (directly, or the one a
  Dev Container references) or an image-based devcontainer.json.
* Checks whether that compose service already has USB access (`/dev` mount +
  device cgroup rules) and, if not, patches the YAML *text* — no YAML library,
  just indentation-aware line insertion for the usual block style. Anything
  unusual (flow style `volumes: [...]`) returns None and the UI falls back to
  copy-paste.
* Finds firmware ELFs for the debugger, and merges VS Code launch/tasks entries.

File reads happen in the worker pool (projects often live on \\\\wsl.localhost,
which is slow); the text functions are pure and unit-tested.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

COMPOSE_NAMES = ("compose.yaml", "compose.yml", "docker-compose.yml", "docker-compose.yaml")

# Device-cgroup majors a dev container can need. 166 (ttyACM) + 189 (raw USB)
# cover native-USB boards and JTAG; 188 (ttyUSB) only matters for USB-serial
# bridge chips, from these vendors.
NEEDED_MAJORS = (166, 188, 189)
ESSENTIAL_MAJORS = (166, 189)
BRIDGE_VIDS = frozenset({0x10C4, 0x0403, 0x067B, 0x1A86})
RULE_COMMENTS = {
    166: "/dev/ttyACM*  serial (ESP native USB, CDC)",
    188: "/dev/ttyUSB*  serial (CP210x, CH34x, FTDI)",
    189: "/dev/bus/usb  raw USB: JTAG / OpenOCD",
}
DEV_MOUNT_COMMENT = "USB devices attached with usbipd (survives resets)"


# ---------------------------------------------------------------------------
# paths


def to_linux_path(win_path: str) -> str:
    r"""\\wsl.localhost\Distro\home\me\x -> /home/me/x ; D:\x\y -> /mnt/d/x/y."""
    p = win_path.strip().replace("/", "\\")
    m = re.match(r"^\\\\wsl(?:\.localhost|\$)\\[^\\]+(\\.*)?$", p, re.I)
    if m:
        return (m.group(1) or "\\").replace("\\", "/")
    m = re.match(r"^([A-Za-z]):\\?(.*)$", p)
    if m:
        rest = m.group(2).replace("\\", "/").rstrip("/")
        return f"/mnt/{m.group(1).lower()}" + (f"/{rest}" if rest else "")
    return win_path.replace("\\", "/")


def wsl_distro_of(win_path: str) -> str:
    m = re.match(r"^[\\/]{2}wsl(?:\.localhost|\$)[\\/]([^\\/]+)", win_path.strip(), re.I)
    return m.group(1) if m else ""


# ---------------------------------------------------------------------------
# JSON with comments (devcontainer.json, .vscode/*.json)


def strip_jsonc(text: str) -> str:
    """Remove // and /* */ comments (outside strings) and trailing commas."""
    out, i, n = [], 0, len(text)
    in_str = False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if c == '"':
                in_str = False
            i += 1
            continue
        if c == '"':
            in_str = True
            out.append(c)
            i += 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
        else:
            out.append(c)
            i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


def loads_jsonc(text: str):
    return json.loads(strip_jsonc(text))


def has_comments(text: str) -> bool:
    return strip_jsonc(text) != re.sub(r",(\s*[}\]])", r"\1", text)


# ---------------------------------------------------------------------------
# compose text analysis


_KEY = re.compile(r"^(\s*)([A-Za-z0-9_.-]+)\s*:\s*(.*?)\s*$")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_blank(line: str) -> bool:
    s = line.strip()
    return not s or s.startswith("#")


def _value(raw: str) -> str:
    """Key's inline value without a trailing comment."""
    return re.sub(r"\s+#.*$", "", raw).strip() if not raw.startswith("#") else ""


@dataclass(frozen=True)
class ServiceBlock:
    name: str
    start: int          # line of "  name:"
    end: int            # exclusive, trailing blank/comment lines excluded
    indent: int         # indent of the service key


def find_services(lines: list[str]) -> list[ServiceBlock]:
    try:
        top = next(i for i, ln in enumerate(lines)
                   if re.match(r"^services\s*:\s*(#.*)?$", ln))
    except StopIteration:
        return []
    starts: list[tuple[int, str]] = []
    svc_indent = None
    end_all = len(lines)
    for i in range(top + 1, len(lines)):
        ln = lines[i]
        if _is_blank(ln):
            continue
        ind = _indent(ln)
        if ind == 0:
            end_all = i
            break
        if svc_indent is None:
            svc_indent = ind
        m = _KEY.match(ln)
        if ind == svc_indent and m:
            starts.append((i, m.group(2)))
    blocks = []
    for k, (s, name) in enumerate(starts):
        e = starts[k + 1][0] if k + 1 < len(starts) else end_all
        while e > s + 1 and _is_blank(lines[e - 1]):
            e -= 1
        blocks.append(ServiceBlock(name, s, e, svc_indent or 0))
    return blocks


_DEV_MOUNT = re.compile(r"""^\s*-\s*["']?/dev:/dev(:[a-z,]+)?["']?\s*(#.*)?$""")
_LONG_SOURCE = re.compile(r"^\s*-?\s*source\s*:\s*[\"']?/dev[\"']?\s*$")
_RULE = re.compile(r"""c\s+(\d+):\*\s+[rwm]+""")
_PRIVILEGED = re.compile(r"^\s*privileged\s*:\s*true\b")
_BIND_ROOT = re.compile(r"""^\s*-\s*["']?(?:\.|\./|\$\{?PWD\}?)/?:(/[^:"'\s]*)""")


@dataclass(frozen=True)
class ServiceUsb:
    name: str
    dev_mount: bool
    majors: frozenset[int]
    privileged: bool
    has_image: bool        # defines image: or build: (vs. an override file)
    image: str
    workdir: str           # container path the project is mounted at ("" unknown)

    def missing_for(self, majors) -> list[int]:
        if self.privileged:
            return []
        return [m for m in NEEDED_MAJORS if m in majors and m not in self.majors]

    @property
    def missing_majors(self) -> list[int]:
        return self.missing_for(NEEDED_MAJORS)

    @property
    def ok(self) -> bool:
        """Usable for native-USB boards + JTAG (ttyACM, raw USB)."""
        return self.dev_mount and not self.missing_for(ESSENTIAL_MAJORS)

    @property
    def complete(self) -> bool:
        """Also allows USB-serial bridges (ttyUSB)."""
        return self.dev_mount and not self.missing_majors


def analyze_service(lines: list[str], block: ServiceBlock) -> ServiceUsb:
    body = lines[block.start + 1:block.end]
    majors = {int(m) for ln in body for m in _RULE.findall(ln)}
    image = ""
    has_image = False
    workdir = ""
    for ln in body:
        m = _KEY.match(ln)
        if m and m.group(2) in ("image", "build"):
            has_image = True
            if m.group(2) == "image":
                image = _value(m.group(3)).strip("'\"")
        b = _BIND_ROOT.match(ln)
        if b and not workdir:
            workdir = b.group(1)
    return ServiceUsb(
        name=block.name,
        dev_mount=any(_DEV_MOUNT.match(ln) or _LONG_SOURCE.match(ln) for ln in body),
        majors=frozenset(majors),
        privileged=any(_PRIVILEGED.match(ln) for ln in body),
        has_image=has_image,
        image=image,
        workdir=workdir,
    )


def analyze_compose(text: str) -> list[ServiceUsb]:
    lines = text.replace("\r\n", "\n").split("\n")
    return [analyze_service(lines, b) for b in find_services(lines)]


# ---------------------------------------------------------------------------
# compose patching


def _child_indent(lines: list[str], block: ServiceBlock) -> int:
    for ln in lines[block.start + 1:block.end]:
        if not _is_blank(ln):
            return _indent(ln)
    return block.indent + (block.indent or 2)


def _find_key(lines: list[str], block: ServiceBlock, key: str, indent: int) -> int | None:
    for i in range(block.start + 1, block.end):
        m = _KEY.match(lines[i])
        if m and m.group(2) == key and len(m.group(1)) == indent:
            return i
    return None


def _region_end(lines: list[str], key_line: int, block_end: int) -> int:
    """Index after the last non-blank line nested under `key_line`."""
    ind = _indent(lines[key_line])
    last = key_line
    for i in range(key_line + 1, block_end):
        if _is_blank(lines[i]):
            continue
        if _indent(lines[i]) <= ind:
            break
        last = i
    return last + 1


def _item_indent(lines: list[str], key_line: int, end: int, default: int) -> int:
    for i in range(key_line + 1, end):
        if lines[i].lstrip().startswith("-"):
            return _indent(lines[i])
    return default


def _comment_column(lines: list[str]) -> int | None:
    """Column where trailing `# comments` of these lines start (the last one wins)."""
    col = None
    for ln in lines:
        m = re.search(r"\s(#)", ln)
        if m and ln[:m.start()].strip():
            col = m.start(1)
    return col


def _align(line: str, col: int | None) -> str:
    """Move `line`'s trailing comment to `col`, matching its neighbours."""
    if col is None or "   # " not in line:
        return line
    value, comment = line.split("   # ", 1)
    value = value.rstrip()
    return f"{value:<{col}}# {comment}" if len(value) < col else line


def _add_list_items(lines: list[str], service: str, key: str, items: list[str]) -> bool:
    """Append `items` to list `key` of `service`, creating the key if needed.
    False if the existing key uses an inline value we won't touch."""
    block = next(b for b in find_services(lines) if b.name == service)
    ci = _child_indent(lines, block)
    unit = max(ci - block.indent, 2)
    k = _find_key(lines, block, key, ci)
    if k is not None:
        inline = _value(_KEY.match(lines[k]).group(3))
        if inline:
            return False
        end = _region_end(lines, k, block.end)
        ii = _item_indent(lines, k, end, ci + unit)
        col = _comment_column(lines[k + 1:end])
        lines[end:end] = [_align(" " * ii + f"- {it}", col) for it in items]
        return True
    lines[block.end:block.end] = [" " * ci + f"{key}:"] + \
        [" " * (ci + unit) + f"- {it}" for it in items]
    return True


def patch_compose(text: str, service: str) -> str | None:
    """`text` with USB access added to `service`; None if already fine, the
    service isn't there, or the YAML is in a shape we don't edit."""
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.replace("\r\n", "\n").split("\n")
    blocks = {b.name: b for b in find_services(lines)}
    if service not in blocks:
        return None
    usb = analyze_service(lines, blocks[service])
    if usb.complete:
        return None
    if not usb.dev_mount and not _add_list_items(
            lines, service, "volumes", [f"/dev:/dev   # {DEV_MOUNT_COMMENT}"]):
        return None
    missing = usb.missing_majors
    if missing and not _add_list_items(
            lines, service, "device_cgroup_rules",
            [f'"c {m}:* rmw"   # {RULE_COMMENTS[m]}' for m in missing]):
        return None
    return newline.join(lines)


def compose_additions(usb: ServiceUsb, indent: str = "    ") -> str:
    """The lines a user would add by hand (for copy-paste)."""
    out = ["services:", f"{indent}{usb.name}:"]
    if not usb.dev_mount:
        out += [f"{indent * 2}volumes:", f"{indent * 3}- /dev:/dev   # {DEV_MOUNT_COMMENT}"]
    if usb.missing_majors:
        out.append(f"{indent * 2}device_cgroup_rules:")
        out += [f'{indent * 3}- "c {m}:* rmw"   # {RULE_COMMENTS[m]}'
                for m in usb.missing_majors]
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# project discovery (does I/O — run in a worker)


@dataclass
class Project:
    root: Path
    compose: Path | None = None          # file to patch (defines the service)
    compose_text: str = ""
    service: ServiceUsb | None = None
    services: list[str] = field(default_factory=list)
    devcontainer: Path | None = None
    devcontainer_image: bool = False     # image/build based (no compose)
    workspace: str = ""                  # project path inside the container
    elfs: list[str] = field(default_factory=list)   # relative to root, newest first
    error: str = ""

    @property
    def linux_root(self) -> str:
        return to_linux_path(str(self.root))


def read_text(path: Path) -> str:
    """File text with its line endings untouched ("" if unreadable), so a
    patch can keep CRLF files CRLF."""
    try:
        with path.open(encoding="utf-8", newline="") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return ""





def indent_unit(compose_text: str) -> int:
    """Indent step used by a compose file (the services' own indent)."""
    blocks = find_services(compose_text.replace("\r\n", "\n").split("\n"))
    return blocks[0].indent if blocks and blocks[0].indent else 2


def _devcontainer_info(root: Path) -> tuple[Path | None, dict]:
    for cand in (root / ".devcontainer" / "devcontainer.json", root / ".devcontainer.json"):
        if cand.is_file():
            try:
                data = loads_jsonc(read_text(cand))
            except ValueError:
                data = {}
            return cand, data if isinstance(data, dict) else {}
    return None, {}


_SKIP_DIRS = {".git", "managed_components", "node_modules", "esp-idf", "CMakeFiles",
              "bootloader", "partition_table", "esp-idf-tools", ".venv", "old"}


def find_elfs(root: Path, *, max_depth: int = 4, limit: int = 40) -> list[str]:
    found: list[tuple[float, str]] = []
    root_depth = len(root.parts)
    for dirpath, dirnames, filenames in os.walk(root):
        depth = len(Path(dirpath).parts) - root_depth
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS and depth < max_depth]
        for f in filenames:
            if f.endswith(".elf") and "bootloader" not in f:
                p = Path(dirpath) / f
                with contextlib.suppress(OSError):
                    found.append((p.stat().st_mtime, p.relative_to(root).as_posix()))
        if len(found) >= limit:
            break
    return [rel for _, rel in sorted(found, reverse=True)]


def inspect_project(root_str: str) -> Project:
    root = Path(root_str)
    proj = Project(root=root)
    if not root.is_dir():
        proj.error = "folder not found"
        return proj
    dc_path, dc = _devcontainer_info(root)
    proj.devcontainer = dc_path
    proj.workspace = str(dc.get("workspaceFolder") or "")
    want_service = str(dc.get("service") or "")

    candidates: list[Path] = []
    refs = dc.get("dockerComposeFile")
    if dc_path is not None and refs:
        for ref in [refs] if isinstance(refs, str) else list(refs):
            # normpath, not resolve(): resolve() turns \\wsl.localhost
            # paths into \\?\UNC\... forms.
            candidates.append(Path(os.path.normpath(dc_path.parent / str(ref))))
    elif dc_path is not None and (dc.get("image") or dc.get("build")
                                  or dc.get("dockerFile")):
        proj.devcontainer_image = True
    candidates += [root / n for n in COMPOSE_NAMES]

    best: tuple[int, Path, str, ServiceUsb, list[str]] | None = None
    for cand in dict.fromkeys(candidates):
        text = read_text(cand) if cand.is_file() else ""
        if not text:
            continue
        services = analyze_compose(text)
        for svc in services:
            # Prefer the requested service, then one that defines image/build.
            score = (2 if svc.name == want_service else 0) + (1 if svc.has_image else 0)
            if best is None or score > best[0]:
                best = (score, cand, text, svc, [s.name for s in services])
    if best is not None:
        _, proj.compose, proj.compose_text, proj.service, proj.services = best
        if not proj.workspace:
            proj.workspace = proj.service.workdir
    proj.elfs = find_elfs(root)
    return proj


# ---------------------------------------------------------------------------
# VS Code


def merge_vscode(existing: str | None, kind: str, entry: dict) -> str:
    """launch.json / tasks.json text with `entry` added (replacing one with the
    same name/label). Raises ValueError for files with comments (we'd lose
    them) or that don't parse."""
    list_key, id_key = ("configurations", "name") if kind == "launch" else ("tasks", "label")
    if existing and existing.strip():
        if has_comments(existing):
            raise ValueError("it has comments, which rewriting would drop")
        data = loads_jsonc(existing)
        if not isinstance(data, dict):
            raise ValueError("unexpected content")
    else:
        data = {"version": "0.2.0" if kind == "launch" else "2.0.0"}
    items = [e for e in data.get(list_key, []) if e.get(id_key) != entry[id_key]]
    data[list_key] = [*items, entry]
    return json.dumps(data, indent=4) + "\n"
