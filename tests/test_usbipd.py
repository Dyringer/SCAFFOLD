from __future__ import annotations

import json

import pytest

from app.subapps.usbipd import project as proj
from app.subapps.usbipd import snippets as sn
from app.subapps.usbipd import wsl_setup as ws
from app.subapps.usbipd.model import (
    UsbState,
    decode_wsl_output,
    parse_state,
    parse_vid_pid,
    parse_wsl_list,
    parse_wsl_probe,
)
from app.subapps.usbipd.runner import (
    CODE_UAC_DECLINED,
    EXIT_ACCESS_DENIED,
    CmdResult,
    attach_args,
    bind_args,
    detach_args,
    pick_distro,
    run,
    unbind_args,
)
from app.subapps.usbipd.snippets import SnippetContext

# `usbipd state` output shape (usbipd-win 4/5, Usbipd.Automation/Device.cs).
STATE = {
    "Devices": [
        {   # attached ESP32-S3 native USB
            "BusId": "2-3", "ClientIPAddress": "172.27.48.1",
            "Description": "USB Serial Device (COM7), USB JTAG/serial debug unit",
            "InstanceId": "USB\\VID_303A&PID_1001\\34:85:18:AA:BB:CC",
            "IsForced": False, "PersistedGuid": "0c0a8b2e-5d4c-4f2a-9b1e-1234567890ab",
            "StubInstanceId": "USB\\Vid_80EE&Pid_CAFE\\x",
        },
        {   # not shared CP2102
            "BusId": "1-10", "ClientIPAddress": None,
            "Description": "Silicon Labs CP210x USB to UART Bridge (COM5)",
            "InstanceId": "USB\\VID_10C4&PID_EA60\\0001",
            "IsForced": False, "PersistedGuid": None, "StubInstanceId": None,
        },
        {   # shared, unplugged
            "BusId": None, "ClientIPAddress": None,
            "Description": "USB-Enhanced-SERIAL CH9102 (COM9)",
            "InstanceId": "USB\\VID_1A86&PID_55D4\\5", "IsForced": False,
            "PersistedGuid": "11111111-2222-3333-4444-555555555555", "StubInstanceId": None,
        },
        {   # shared keyboard, bus 1-2 (sorts before 1-10)
            "BusId": "1-2", "ClientIPAddress": None, "Description": "USB Input Device, Keyboard",
            "InstanceId": "USB\\VID_046D&PID_C31C\\6&1", "IsForced": True,
            "PersistedGuid": "99999999-2222-3333-4444-555555555555", "StubInstanceId": None,
        },
    ]
}


def test_parse_state_states_and_order():
    devs = parse_state(json.dumps(STATE))
    assert [d.key for d in devs] == [
        "1-2", "1-10", "2-3", "guid:11111111-2222-3333-4444-555555555555"]
    by = {d.key: d for d in devs}
    esp = by["2-3"]
    assert esp.state is UsbState.ATTACHED
    assert (esp.vid, esp.pid, esp.hardware_id) == (0x303A, 0x1001, "303a:1001")
    assert esp.vendor == ("Espressif", "esp")
    assert by["1-10"].state is UsbState.NOT_SHARED
    assert by["1-2"].state is UsbState.SHARED and by["1-2"].forced
    assert by["1-2"].is_risky and not esp.is_risky
    unplugged = by["guid:11111111-2222-3333-4444-555555555555"]
    assert unplugged.state is UsbState.OFFLINE and unplugged.busid == ""


def test_parse_state_tolerates_case_and_empty():
    assert parse_state('{"devices": []}') == []
    assert parse_state("{}") == []
    devs = parse_state('{"devices": [{"busid": "3-1", "description": "x", '
                       '"instanceid": "USB\\\\VID_0403&PID_6001\\\\A"}]}')
    assert devs[0].busid == "3-1" and devs[0].vid == 0x0403


@pytest.mark.parametrize("text", ["", "not json", "[1, 2]"])
def test_parse_state_rejects_garbage(text):
    with pytest.raises(ValueError):
        parse_state(text)


def test_parse_vid_pid():
    assert parse_vid_pid("USB\\VID_2E8A&PID_000A&MI_00\\x") == (0x2E8A, 0x000A)
    assert parse_vid_pid("ROOT\\HUB") == (None, None)


WSL_LIST = """\
  NAME              STATE           VERSION
* Ubuntu-26.04      Running         2
  docker-desktop    Stopped         2
  Legacy            Stopped         1
"""


@pytest.mark.parametrize("raw", [
    WSL_LIST.encode("utf-8"),
    WSL_LIST.encode("utf-16-le"),
    b"\xff\xfe" + WSL_LIST.encode("utf-16-le"),
])
def test_wsl_list_decoding(raw):
    distros = parse_wsl_list(decode_wsl_output(raw))
    assert [(d.name, d.running, d.version, d.default) for d in distros] == [
        ("Ubuntu-26.04", True, 2, True),
        ("docker-desktop", False, 2, False),
        ("Legacy", False, 1, False),
    ]
    assert distros[1].is_docker_internal


def test_pick_distro_skips_docker_and_wsl1():
    distros = parse_wsl_list(WSL_LIST)
    assert pick_distro(distros, "").name == "Ubuntu-26.04"
    assert pick_distro(distros, "docker-desktop").name == "Ubuntu-26.04"
    assert pick_distro(distros, "Legacy").name == "Ubuntu-26.04"
    assert pick_distro([], "x") is None


def test_parse_wsl_probe():
    by_id = "/dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit_34:85:18:AA:BB:CC-if00"
    probe = parse_wsl_probe(
        f"tty /dev/ttyACM0 303a 1001 {by_id} 666\n"
        "tty /dev/ttyUSB0 10c4 ea60 - 660\n"
        "usb /dev/bus/usb/001/003 303a 1001 - 666\n"
        "usb /dev/bus/usb/001/001 1d6b 0002 - 664\n"
        "garbage line\n"
        "#kernel 6.6.87.2-microsoft-standard-WSL2\n"
    )
    assert probe.kernel == "6.6.87.2-microsoft-standard-WSL2"
    [esp] = probe.nodes_for(0x303A, 0x1001)
    assert esp.best_path == by_id and esp.node == "/dev/ttyACM0" and esp.open_to_all
    [cp] = probe.nodes_for(0x10C4, None)
    assert cp.best_path == "/dev/ttyUSB0" and cp.open_to_all is False
    [jtag] = probe.usb_for(0x303A, 0x1001)
    assert jtag.node == "/dev/bus/usb/001/003" and jtag.open_to_all
    assert probe.nodes_for(None, None) == [] and probe.usb_for(0x1234, None) == []


# ---------------------------------------------------------------------------
# runner


def test_argv_builders():
    assert bind_args("u", "1-2") == ["u", "bind", "--busid", "1-2"]
    assert bind_args("u", "1-2", force=True)[-1] == "--force"
    assert unbind_args("u", busid="1-2") == ["u", "unbind", "--busid", "1-2"]
    assert unbind_args("u", guid="g") == ["u", "unbind", "--guid", "g"]
    assert attach_args("u", "1-2") == ["u", "attach", "--wsl", "--busid", "1-2"]
    assert detach_args("u", "1-2") == ["u", "detach", "--busid", "1-2"]
    assert detach_args("u") == ["u", "detach", "--all"]


def test_cmd_result_summary():
    out = "usbipd: info: Using WSL distribution 'Ubuntu'.\n" \
          "usbipd: error: There is no WSL 2 distribution running.\n"
    assert CmdResult(["usbipd"], 1, out).summary() == "There is no WSL 2 distribution running."
    assert "administrator" in CmdResult([], EXIT_ACCESS_DENIED, "").summary()
    assert "declined" in CmdResult([], CODE_UAC_DECLINED, "").summary()
    assert CmdResult([], 5, "").summary() == "exit code 5"
    assert CmdResult([r"C:\x\usbipd.exe", "list"], 0).command == "usbipd list"


def test_run_missing_program_does_not_raise():
    res = run(["definitely-not-a-real-program-xyz"])
    assert not res.ok and res.output


# ---------------------------------------------------------------------------
# WSL setup checks + fix script

FACTS_FRESH = """\
user daniel
groups daniel adm sudo
pid1 init
udevd inactive
docker noaccess
#end
"""

FACTS_GOOD = """\
user daniel
groups daniel adm dialout sudo docker
pid1 systemd
udevd active
rule_tty yes
rule_vids 303a 10c4
docker ok
lsusb yes
wslconf yes
#end
"""


def test_parse_facts():
    f = ws.parse_facts(FACTS_GOOD)
    assert f.user == "daniel" and "dialout" in f.groups and f.pid1 == "systemd"
    assert f.rule_tty and f.rule_vids == {0x303A, 0x10C4} and f.docker == "ok"
    assert f.lsusb and f.wslconf_systemd
    assert ws.parse_facts("user x\n") is None          # script didn't finish


def test_evaluate_all_good_and_missing_vid():
    f = ws.parse_facts(FACTS_GOOD)
    assert all(c.ok for c in ws.evaluate(f, {0x303A}))
    rules = next(c for c in ws.evaluate(f, {0x303A, 0x0483}) if c.key == "rules")
    assert rules.ok is False and rules.fix is ws.Fix.RULES and "0483" in rules.detail


def test_evaluate_fresh_distro():
    checks = {c.key: c for c in ws.evaluate(ws.parse_facts(FACTS_FRESH), {0x303A})}
    assert checks["systemd"].fix is ws.Fix.SYSTEMD
    assert checks["udev"].ok is False and checks["udev"].fix is None
    assert checks["rules"].fix is ws.Fix.RULES
    assert checks["dialout"].fix is ws.Fix.DIALOUT
    assert checks["docker"].fix is ws.Fix.DOCKER_GROUP
    assert checks["lsusb"].ok is None and checks["lsusb"].fix is ws.Fix.USBUTILS


def test_evaluate_systemd_enabled_needs_restart():
    f = ws.parse_facts(FACTS_FRESH.replace("#end", "wslconf yes\n#end"))
    systemd = next(c for c in ws.evaluate(f, set()) if c.key == "systemd")
    assert systemd.ok is False and systemd.fix is None and "restart" in systemd.detail


def test_fix_script():
    script = ws.build_fix_script("daniel", list(ws.Fix), ws.dev_vids({0x1234}))
    assert "U='daniel'" in script
    assert ws.RULES_PATH in script and 'ATTR{idVendor}=="303a"' in script
    assert 'ATTR{idVendor}=="1234"' in script                     # extra vid included
    assert 'KERNEL=="ttyACM[0-9]*|ttyUSB[0-9]*", MODE="0666"' in script
    assert "systemd=true" in script and "usermod -aG dialout" in script
    assert "usermod -aG docker" in script and "apt-get install -y usbutils" in script
    assert script.rstrip().endswith('exit "$rc"')
    with pytest.raises(ValueError):
        ws.build_fix_script("x'; rm -rf / #", [ws.Fix.DIALOUT], [])


# ---------------------------------------------------------------------------
# project: paths, compose analysis + patch, vscode merge

# The real ESP32S3_LCD layout: root compose defines the service, the
# devcontainer adds an override file.
LCD_COMPOSE = """\
# Shared ESP-IDF image
services:
    idf:
        image: esp32s3-idf:6.1
        build: .
        environment:
            - LOCAL_USER_ID=${LOCAL_USER_ID:-1000}
        volumes:
            - .:/workspace
        command: bash -c "while true; do sleep 10; done"
        tty: true
networks:
    default:
        name: docker-shared
        external: true
"""

LCD_OVERRIDE = """\
services:
  idf:
    environment:
      - "LOCAL_USER_ID=${LOCAL_USER_ID:-1000}"
"""

LCD_DEVCONTAINER = """\
// For format details, see https://aka.ms/devcontainer.json
{
\t"name": "esp32_lcd",
\t"dockerComposeFile": [
\t\t"../docker-compose.yml",
\t\t"docker-compose.yml"
\t],
\t"service": "idf",
\t"workspaceFolder": "/workspace",
\t"remoteUser": "docker",
}
"""


@pytest.mark.parametrize("win, linux", [
    (r"\\wsl.localhost\Ubuntu-26.04\home\daniel\projects\ESP32S3_LCD",
     "/home/daniel/projects/ESP32S3_LCD"),
    ("//wsl$/Ubuntu/home/x", "/home/x"),
    (r"D:\projects\fw", "/mnt/d/projects/fw"),
    ("C:\\", "/mnt/c"),
])
def test_to_linux_path(win, linux):
    assert proj.to_linux_path(win) == linux


def test_wsl_distro_of():
    assert proj.wsl_distro_of(r"\\wsl.localhost\Ubuntu-26.04\home") == "Ubuntu-26.04"
    assert proj.wsl_distro_of(r"D:\x") == ""


def test_jsonc():
    data = proj.loads_jsonc(LCD_DEVCONTAINER)
    assert data["service"] == "idf" and data["dockerComposeFile"][0] == "../docker-compose.yml"
    assert proj.loads_jsonc('{"url": "http://x//y", /* c */ "a": [1,],}') == \
        {"url": "http://x//y", "a": [1]}
    assert proj.has_comments(LCD_DEVCONTAINER)
    assert not proj.has_comments('{"a": "//not a comment"}')


def test_analyze_lcd_compose():
    [svc] = proj.analyze_compose(LCD_COMPOSE)
    assert svc.name == "idf" and svc.has_image and svc.image == "esp32s3-idf:6.1"
    assert svc.workdir == "/workspace"
    assert not svc.dev_mount and svc.missing_majors == [166, 188, 189] and not svc.ok
    [override] = proj.analyze_compose(LCD_OVERRIDE)
    assert not override.has_image


def test_patch_lcd_compose_keeps_style_and_is_idempotent():
    patched = proj.patch_compose(LCD_COMPOSE, "idf")
    lines = patched.splitlines()
    # /dev mount appended to the existing volumes list, 4-space style kept
    i = lines.index("            - .:/workspace")
    assert lines[i + 1].startswith("            - /dev:/dev")
    # rules block added at the end of the service, before `networks:`
    j = lines.index("        device_cgroup_rules:")
    assert lines[j - 1] == "        tty: true"
    assert lines[j + 1].startswith('            - "c 166:* rmw"')
    assert lines[j + 3].startswith('            - "c 189:* rmw"')
    assert lines[j + 4] == "networks:"
    # untouched otherwise, and now complete
    assert patched.startswith("# Shared ESP-IDF image\nservices:\n")
    [svc] = proj.analyze_compose(patched)
    assert svc.complete
    assert proj.patch_compose(patched, "idf") is None


LCD_COMPOSE_NOW = LCD_COMPOSE.replace(
    "            - .:/workspace\n",
    "            - .:/workspace\n"
    "            - /dev:/dev                 # USB devices attached via usbipd\n"
    "        device_cgroup_rules:\n"
    '            - "c 189:* rmw"           # /dev/bus/usb  — USB-JTAG for OpenOCD\n'
    '            - "c 166:* rmw"           # /dev/ttyACM*  — console, make flash / monitor\n')


def test_native_usb_service_is_ok_without_ttyusb_rule():
    [svc] = proj.analyze_compose(LCD_COMPOSE_NOW)
    assert svc.ok and not svc.complete and svc.missing_majors == [188]
    patched = proj.patch_compose(LCD_COMPOSE_NOW, "idf")
    added = [ln for ln in patched.splitlines() if "c 188" in ln]
    assert added == ['            - "c 188:* rmw"           '
                     "# /dev/ttyUSB*  serial (CP210x, CH34x, FTDI)"]   # comment aligned
    assert patched.splitlines().index(added[0]) == \
        patched.splitlines().index('            - "c 166:* rmw"           '
                                   "# /dev/ttyACM*  — console, make flash / monitor") + 1
    assert proj.analyze_compose(patched)[0].complete


def test_patch_compose_variants():
    # no volumes key, CRLF line endings, partial rules present
    text = ("services:\r\n  dev:\r\n    image: x\r\n    device_cgroup_rules:\r\n"
            "      - 'c 166:* rmw'\r\n")
    patched = proj.patch_compose(text, "dev")
    assert "\r\n" in patched and "\n" not in patched.replace("\r\n", "")
    [svc] = proj.analyze_compose(patched)
    assert svc.complete and svc.majors == {166, 188, 189}
    assert "    volumes:\r\n      - /dev:/dev" in patched
    # privileged covers the device rules; only the mount is missing
    priv = proj.analyze_compose("services:\n  d:\n    privileged: true\n    volumes:\n"
                                "      - /dev:/dev\n")[0]
    assert priv.ok and priv.complete
    # flow-style list: don't touch
    assert proj.patch_compose("services:\n  d:\n    image: x\n    volumes: [.:/w]\n",
                              "d") is None
    assert proj.patch_compose(LCD_COMPOSE, "nope") is None


def test_compose_additions_text():
    [svc] = proj.analyze_compose(LCD_COMPOSE)
    text = proj.compose_additions(svc, "    ")
    assert "    idf:\n        volumes:\n            - /dev:/dev" in text
    assert text.count("c 1") == 3
    assert proj.indent_unit(LCD_COMPOSE) == 4 and proj.indent_unit(LCD_OVERRIDE) == 2


def test_inspect_lcd_project(tmp_path):
    (tmp_path / "docker-compose.yml").write_text(LCD_COMPOSE, encoding="utf-8")
    (tmp_path / ".devcontainer").mkdir()
    (tmp_path / ".devcontainer" / "devcontainer.json").write_text(LCD_DEVCONTAINER)
    (tmp_path / ".devcontainer" / "docker-compose.yml").write_text(LCD_OVERRIDE)
    build = tmp_path / "_build" / "wt32_sc01_plus" / "debug"
    build.mkdir(parents=True)
    (build / "esp32_lcd.elf").write_bytes(b"\x7fELF")
    (build / "bootloader").mkdir()
    (build / "bootloader" / "bootloader.elf").write_bytes(b"\x7fELF")
    p = proj.inspect_project(str(tmp_path))
    assert p.compose == tmp_path / "docker-compose.yml"      # the one defining the image
    assert p.service.name == "idf" and not p.service.ok
    assert p.devcontainer is not None and not p.devcontainer_image
    assert p.workspace == "/workspace"
    assert p.elfs == ["_build/wt32_sc01_plus/debug/esp32_lcd.elf"]
    assert proj.inspect_project(str(tmp_path / "missing")).error


def test_merge_vscode():
    entry = {"name": "JTAG", "type": "cppdbg"}
    new = json.loads(proj.merge_vscode(None, "launch", entry))
    assert new["version"] == "0.2.0" and new["configurations"] == [entry]
    existing = json.dumps({"version": "0.2.0", "configurations": [
        {"name": "Ceedling TE"}, {"name": "JTAG", "old": True}]})
    merged = json.loads(proj.merge_vscode(existing, "launch", entry))
    assert [c["name"] for c in merged["configurations"]] == ["Ceedling TE", "JTAG"]
    assert "old" not in merged["configurations"][1]
    with pytest.raises(ValueError):
        proj.merge_vscode('// keep me\n{"tasks": []}', "tasks", {"label": "x"})


# ---------------------------------------------------------------------------
# snippets

ESP = SnippetContext(hardware_id="303a:1001",
                     node="/dev/serial/by-id/usb-Espressif-if00", raw_node="/dev/ttyACM0",
                     usb_node="/dev/bus/usb/001/003",
                     elf="_build/wt32_sc01_plus/debug/esp32_lcd.elf", workspace="/workspace",
                     service="idf", service_image="esp32s3-idf:6.1")


def test_docker_run_has_mount_and_all_rules():
    text = sn.docker_run(ESP)
    for major in ("166", "188", "189"):
        assert f"--device-cgroup-rule='c {major}:* rmw'" in text
    assert "-v /dev:/dev" in text and ESP.image in text


def test_devcontainer_image_snippet_is_valid_json_fragment():
    body = "\n".join(ln for ln in sn.devcontainer_image(ESP).splitlines()
                     if not ln.lstrip().startswith("//"))
    data = json.loads("{" + body.rstrip().rstrip(",") + "}")
    assert len(data["runArgs"]) == 3 and data["mounts"] == ["source=/dev,target=/dev,type=bind"]


def test_test_in_container_uses_found_nodes():
    text = sn.test_in_container(ESP)
    assert "docker compose exec idf bash" in text
    assert "ls -l /dev/ttyACM0 /dev/bus/usb/001/003" in text
    assert "openocd -f board/esp32s3-builtin.cfg" in text


@pytest.mark.parametrize("target, cfg, gdb", [
    ("esp32s3", "board/esp32s3-builtin.cfg", "xtensa-esp32s3-elf-gdb"),
    ("esp32c6", "board/esp32c6-builtin.cfg", "riscv32-esp-elf-gdb"),
    ("esp32-prog", "board/esp32-wrover-kit-3.3v.cfg", "xtensa-esp32-elf-gdb"),
    ("unknown", "board/esp32s3-builtin.cfg", "xtensa-esp32s3-elf-gdb"),
])
def test_jtag_terminal_per_target(target, cfg, gdb):
    text = sn.jtag_terminal(SnippetContext(**{**ESP.__dict__, "target": target}))
    assert f"openocd -f {cfg}" in text
    assert f"{gdb} _build/wt32_sc01_plus/debug/esp32_lcd.elf" in text
    assert "program_esp _build/wt32_sc01_plus/debug/esp32_lcd.bin" in text


def test_jtag_placeholder_elf():
    assert sn.ELF_PLACEHOLDER in sn.jtag_terminal(SnippetContext())


def test_openocd_service_uses_project_image_and_escapes_dollars():
    text = sn.openocd_service(ESP)
    assert "image: esp32s3-idf:6.1" in text
    assert '"$$IDF_PATH/export.sh"' in text and 'bind_to 0.0.0.0' in text
    assert '"c 189:* rmw"' in text and "restart: unless-stopped" in text


def test_vscode_entries():
    task, launch = sn.vscode_task(ESP), sn.vscode_launch(ESP)
    assert task["label"] == launch["preLaunchTask"] == sn.OPENOCD_TASK
    assert task["isBackground"] and "esp32s3-builtin.cfg" in task["command"]
    assert launch["program"] == "${workspaceFolder}/_build/wt32_sc01_plus/debug/esp32_lcd.elf"
    assert launch["miDebuggerPath"] == "xtensa-esp32s3-elf-gdb"
    assert launch["miDebuggerServerAddress"] == "localhost:3333"
    # The combined snippet is two valid JSON objects under comment headers.
    blocks = [b for b in sn.vscode(ESP).split("// .vscode/")[1:]]
    assert len(blocks) == 2
    for b in blocks:
        assert json.loads(b.split("\n", 1)[1])
