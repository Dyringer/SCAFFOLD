"""Firmware-image helpers: suggest a flash offset for a chosen .bin file.

ESP-IDF / Arduino / Zephyr builds produce either
  * a *merged* image (bootloader + partition table + app) flashed at 0x0, or
  * separate images: bootloader (chip-dependent, see `BOOTLOADER_OFFSETS`),
    partition table (0x8000) and the app (conventionally 0x10000).

A merged image is recognisable by the partition-table magic (0xAA 0x50) at
offset 0x8000 inside the file; an app/bootloader image starts with the ESP
image magic 0xE9. Anything else is left to the user (returns None).
"""
from __future__ import annotations

from pathlib import Path

ESP_IMAGE_MAGIC = 0xE9
PARTITION_MAGIC = b"\xaa\x50"
PARTITION_TABLE_OFFSET = 0x8000
APP_OFFSET = 0x10000

# Where the 2nd-stage bootloader lives, per esptool `--chip` value (ESP-IDF's
# CONFIG_BOOTLOADER_OFFSET_IN_FLASH). Chips not listed use 0x0.
BOOTLOADER_OFFSETS: dict[str, int] = {
    "esp32": 0x1000, "esp32s2": 0x1000,
    "esp32p4": 0x2000, "esp32c5": 0x2000,
}

# Offsets offered in each image row's picker.
OFFSET_PRESETS: list[int] = [0x0, 0x1000, 0x2000, PARTITION_TABLE_OFFSET, APP_OFFSET]


def bootloader_offset(chip: str) -> int | None:
    """Bootloader flash address for an esptool `--chip` value (None for "auto")."""
    if chip == "auto":
        return None
    return BOOTLOADER_OFFSETS.get(chip, 0x0)


def guess_offset(path: str | Path, *, bootloader_at: int | None = None) -> int | None:
    """Best-effort flash offset for `path`, or None if it can't be told.

    A lone bootloader (an ESP image smaller than 32 KiB) goes to
    `bootloader_at`, which depends on the chip; None leaves it to the user.
    """
    try:
        with open(path, "rb") as f:
            data = f.read(PARTITION_TABLE_OFFSET + len(PARTITION_MAGIC))
    except OSError:
        return None
    if not data:
        return None
    if data[:2] == PARTITION_MAGIC:
        return PARTITION_TABLE_OFFSET
    if data[PARTITION_TABLE_OFFSET:] == PARTITION_MAGIC:
        return 0x0
    if data[0] == ESP_IMAGE_MAGIC:
        if len(data) > PARTITION_TABLE_OFFSET:
            return APP_OFFSET
        return bootloader_at
    return None


def is_bootloader_image(path: str | Path) -> bool:
    """True for a lone bootloader (ESP image magic, under 32 KiB)."""
    try:
        with open(path, "rb") as f:
            data = f.read(PARTITION_TABLE_OFFSET + 1)
    except OSError:
        return False
    return bool(data) and data[0] == ESP_IMAGE_MAGIC and len(data) <= PARTITION_TABLE_OFFSET


def parse_offset(text: str) -> int | None:
    """Parse "0x10000", "10000h", or "65536" (leading token only) -> int."""
    token = text.strip().split()[0] if text.strip() else ""
    if not token:
        return None
    try:
        if token.lower().endswith("h"):
            return int(token[:-1], 16)
        return int(token, 0)
    except ValueError:
        return None
