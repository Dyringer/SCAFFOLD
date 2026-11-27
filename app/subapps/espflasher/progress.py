"""Turn esptool's console output into structured progress events.

esptool has no machine-readable progress mode; it prints human text. When its
stdout is a pipe (not a TTY) every progress update is a full line, flushed
immediately. esptool v5 (bundled; needed for ESP32-P4 / C5 / C61) prints e.g.

    Connecting....
    Chip type:          ESP32-P4 (revision v1.0)
    Erasing flash memory (this may take a while)...
    Writing at 0x00012000 [━━━━━━━━━━━━━━━               ]  50.0% 64.0kB/128.0kB [00:01]
    Wrote 131072 bytes (61234 compressed) at 0x00010000 in 1.9 seconds (550.1 kbit/s).
    Hash of data verified.
    Reading from 0x00040000 [━━━━━━━━                    ]  25.0% 256.0kB/1.00MB [00:03]
    Read 1048576 bytes from 0x00000000 in 12.1 seconds (693.2 kbit/s) to 'b.bin'.
    Hard resetting via RTS pin...
    ERROR: A fatal error occurred: Failed to connect to ESP32-P4: No serial data received.

(the bar glyphs depend on the console encoding). The v4 forms — "Chip is …",
"Writing at 0x00010000... (3 %)", read_flash's "12345 (7 %)" counter — are
still recognised.

`parse_line` maps one such line to a `FlashEvent` (or None for chatter we
don't act on). It is pure so it can be unit-tested without a device.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum


class Stage(Enum):
    CONNECTING = "Connecting"
    CHIP = "Chip detected"
    ERASING = "Erasing"
    WRITING = "Writing"
    WROTE = "Wrote"          # one image finished (esptool repeats per image)
    READING = "Reading"      # read_flash: "<bytes> (<pct> %)"
    READ = "Read"            # read_flash finished
    VERIFIED = "Verified"
    RESETTING = "Resetting"
    ERROR = "Error"
    SERIAL_ERROR = "Serial error"   # port-level failure (pySerial)


@dataclass(frozen=True)
class FlashEvent:
    stage: Stage
    percent: int | None = None
    detail: str = ""


# "<bar> 12.5% …" (v5) or "(12 %)" (v4): the first number followed by a percent sign.
_PCT = r".*?(?P<pct>\d+(?:\.\d+)?) ?%"

_RULES: list[tuple[re.Pattern[str], Stage]] = [
    (re.compile(r"^Connecting"), Stage.CONNECTING),
    (re.compile(r"^Chip (?:is|type:) *(?P<detail>.+)$"), Stage.CHIP),
    (re.compile(r"^Erasing (flash|region)"), Stage.ERASING),
    (re.compile(r"^Writing at 0x[0-9a-fA-F]+\b" + _PCT), Stage.WRITING),
    (re.compile(r"^Wrote \d+ bytes"), Stage.WROTE),
    (re.compile(r"^\d+ \((?P<pct>\d+) %\)$"), Stage.READING),
    (re.compile(r"^Reading from 0x[0-9a-fA-F]+\b" + _PCT), Stage.READING),
    (re.compile(r"^Read \d+ bytes"), Stage.READ),
    (re.compile(r"^Hash of data verified"), Stage.VERIFIED),
    (re.compile(r"^Hard resetting"), Stage.RESETTING),
    (re.compile(r"A fatal error occurred: (?P<detail>.+)$"), Stage.ERROR),
    # pySerial failure; after a reset on USB-OTG it's just the port vanishing.
    (re.compile(r"A serial exception error occurred: (?P<detail>.+)$"), Stage.SERIAL_ERROR),
]


def parse_line(line: str) -> FlashEvent | None:
    line = line.strip()
    if not line:
        return None
    for pattern, stage in _RULES:
        m = pattern.search(line)
        if m is None:
            continue
        groups = m.groupdict()
        if stage in (Stage.WRITING, Stage.READING):
            # Truncate, so "99.9%" doesn't read as done.
            return FlashEvent(stage, percent=max(0, min(100, int(float(groups["pct"])))))
        if stage in (Stage.WROTE, Stage.READ):
            return FlashEvent(stage, percent=100)
        return FlashEvent(stage, detail=(groups.get("detail") or "").strip())
    return None
