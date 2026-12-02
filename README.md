# S.C.A.F.F.O.L.D.

**S**ome **C**ross-platform **A**pp **F**ramework **F**or **O**rganising **L**oosely-coupled **D**evelopment

A PySide6 desktop shell that hosts pluggable sub-apps behind custom chrome.
One window, one tray icon, one settings page — drop in a new sub-app and it
shows up in the sidebar.

---

## What's in the box

| Sub-app | What it does |
|---|---|
| **Scratchpad** | Markdown notepad with live preview, tag chips, auto-continuing lists, full-text search |
| **Programmer Calculator** | DEC / HEX / BIN with bitwise ops and on-screen keypad |
| **Games Hub** | Tetris, Snake, Breakout, Space Invaders, Pong, Bomberman, Icy Tower, Asteroids, Asteroid Bomber, Stacker — with per-game high scores |
| **Serial Terminal** | UART console with ANSI colour, hex view, live plotting and session capture |
| **ESP Flasher** | Flash ESP32 / ESP32-S3 / ESP32-P4 firmware via esptool, with progress and auto-open console |
| **ESP OTA** | Push firmware to a running ESP over Wi-Fi: saved device list, online check, reboot and wait-until-back-online (CLI: `python -m app.subapps.esp_ota.ota_push`) |
| **USB → WSL** | Share USB devices with WSL 2 / Docker via usbipd-win: one-click attach, auto re-attach after resets, WSL setup checklist with one-click fix, reads your project's compose/devcontainer and adds USB access, JTAG/OpenOCD + VS Code F5 debugging |
| **Settings** | Aggregated per-sub-app settings, themes, tray behaviour |

Under the hood: extensible sub-app registry, typed message bus, command palette,
toast notifications, system tray, in-app log panel, theme manager.

---

## Screenshots

All screenshots use the dark theme (toggle with the half-moon button in the title bar).

### Scratchpad
Markdown notes stored as plain `.md` files. Tag notes with `#hashtags` and filter by tag chips, pin important notes, switch between Edit and live Preview (tables, checklists, code blocks). Lists auto-continue as you type and full-text search finds anything.
![Scratchpad: markdown notes with tags and live preview](media/scratchpad.png)

### Games Hub
Ten arcade classics in one launcher, each with per-player high scores. Pick a game from the grid and play with the keyboard.
![Games Hub: games with per-player high scores](media/games-hub.png)

### Asteroids: Bot mode
A neural network learns to play Asteroids in the background while you watch.
![Asteroids running in Bot mode with a live-evolving neural network](media/asteroids.png)

### Programmer Calculator
Calculator for embedded work: see a value in DEC, HEX and BIN at once, use bitwise operators (AND, OR, XOR, NOT, shifts) and type on the on-screen keypad or the keyboard.
![Programmer Calculator: DEC/HEX/BIN with bitwise ops](media/programmer-calculator.png)

### Serial Terminal
UART console for development boards. Renders ANSI colours, switches to a hex view, plots numeric output live and captures a session to a file.
![Serial Terminal: UART console with hex view and plotting](media/serial-terminal.png)

### ESP Flasher
Flashes ESP32 / ESP32-S3 / ESP32-P4 firmware via esptool. Add the bootloader, partition table and app images with their offsets, watch progress, and the serial console opens automatically when it's done.
![ESP Flasher: multi-image flashing via esptool](media/esp-flasher.png)

### ESP OTA
Updates firmware on a running ESP over Wi-Fi. Keep a list of devices, check whether they're online, pick an app `.bin` (or drop it on the page), then upload; it can reboot the device and wait until it's back online.
![ESP OTA: firmware update over Wi-Fi](media/esp-ota.png)

### USB → WSL
Shares USB devices with WSL 2 / Docker through usbipd-win. Attach with one click, re-attach automatically after a device reset, and fix WSL setup from a checklist. It can also add USB access to your project's compose/devcontainer files and set up JTAG/OpenOCD debugging with VS Code F5.
![USB to WSL: usbipd-win device sharing](media/usb-wsl.png)

### Settings
Settings from every sub-app on one page, plus theme (light/dark) and tray behaviour.
![Settings: themes, tray and per-sub-app options](media/settings.png)

---

## Requirements

- Python 3.14
- pip (ships with Python)

## Quick start

```powershell
# 1. Create and activate a venv
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. Install dependencies
pip install -r requirements.txt

# 3. Run
python main.py
```

> If PowerShell blocks the activate script, run once:
> `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`

Or skip steps 1–2 with the one-shot setup script, then activate and run:

```powershell
.\setup.ps1
.\.venv\Scripts\Activate.ps1
python main.py
```

---

## Dependencies

| File | Package | Purpose |
|---|---|---|
| `requirements.txt`     | PySide6 ≥ 6.7    | Qt bindings (UI framework)     |
| `requirements-dev.txt` | ruff ≥ 0.9       | Linter / formatter             |
|                        | pytest ≥ 8.0     | Test runner                    |
|                        | pytest-qt ≥ 4.4  | Qt widget testing helpers      |
|                        | pyinstaller ≥ 6  | Standalone executable packager |

Install dev tools with:

```powershell
pip install -r requirements-dev.txt
```

---

## Development

```powershell
# Lint / format
python -m ruff check .
python -m ruff format .

# Tests
python -m pytest

# Standalone executable (output in dist/)
pyinstaller main.py --name scaffold --windowed --onefile
```

---

## License

[MIT](LICENSE) © 2026 Daniel Dyringer

In human words: take it, fork it, ship it, flash it onto a toaster. Just keep
the copyright notice in, and don't call me when the toaster becomes self-aware.

- ✅ Use it commercially, privately, or at 3 a.m. while debugging a UART
- ✅ Modify it, even the parts that are clearly perfect
- ❌ No warranty. If the ESP Flasher bricks your board, the board had it coming
- ❌ High scores are not legally binding
