#!/usr/bin/env python3
"""
ESP32 SPI Flash Tool - desktop application.

Requires: pip install pyserial
Uses Tkinter (included with Python by default) for the GUI.

The file has four layers:
  * FlashProgrammer - the serial protocol, no GUI dependency
  * DemoProgrammer  - a simulated chip, to try the app without hardware
  * MemoryMap       - the heat-map widget showing how full the chip is
  * FlashToolGUI    - the Tkinter front end
"""

import contextlib
import hashlib
import json
import os
import queue
import random
import re
import sys
import threading
import time
import traceback
import webbrowser
import zlib

import tkinter as tk
import tkinter.font as tkfont
from tkinter import ttk, filedialog, messagebox

try:
    import serial
    import serial.tools.list_ports
except ImportError:
    print("Error: the pyserial library is missing. Install it with: pip install pyserial")
    sys.exit(1)


APP_NAME = "ESP32 SPI Flash Tool"
APP_VERSION = "3.0"

BAUD_RATE = 115200          # speed the sketch boots with
FAST_BAUD_RATE = 921600     # negotiated right after the handshake
PROTOCOL_VERSION = 3        # matches PROTOCOL_VERSION in flash_tool.ino
MIN_PROTOCOL_VERSION = 2    # older sketch still works, without the fast commands
PAGE_SIZE = 256
SECTOR_SIZE = 4096
READ_CHUNK_SIZE = 4096      # bytes requested per read command, small enough to stop promptly
CRC_BLOCK_SIZE = 65536      # bytes checksummed by the sketch per request
SCAN_BATCH_SECTORS = 32     # sectors analysed by the sketch per request
MAX_ADDRESSABLE = 1 << 24   # the firmware uses 24-bit addressing (16 MB)
IO_TIMEOUT = 5              # seconds, normal serial timeout
CHIP_ERASE_TIMEOUT = 660    # seconds, a bit more than the firmware's own limit
FIRMWARE_BYTE_TIMEOUT = 0.5 # firmware gives up on a partial command after this long

DEFAULT_MAP_SIZE = 4 * 1024 * 1024
BLANK_SECTOR = b"\xff" * SECTOR_SIZE
BLANK_SECTOR_CRC = zlib.crc32(BLANK_SECTOR)

DEMO_PORT = "Demo - simulated chip (no hardware needed)"

GITHUB_URL = "https://github.com/offsettdev/ESP32-SPI-Flash-Tool"  # <-- put your link here

WIRING_TEXT = (
    "Flash chip      ESP32\n"
    "-----------------------------\n"
    "CS         ->   GPIO5\n"
    "DO (MISO)  ->   GPIO19\n"
    "DI (MOSI)  ->   GPIO23\n"
    "CLK        ->   GPIO18\n"
    "VCC        ->   3.3V  (never 5V)\n"
    "GND        ->   GND\n"
    "WP, HOLD   ->   3.3V  (disabled)\n"
)

MANUFACTURERS = {
    0x01: "Spansion / Infineon", 0x0B: "XTX", 0x1C: "Eon", 0x1F: "Adesto / Atmel",
    0x20: "Micron / XMC", 0x5E: "Zbit", 0x68: "Boya", 0x85: "Puya", 0x8C: "ESMT",
    0x9D: "ISSI", 0xA1: "Fudan", 0xBF: "SST / Microchip", 0xC2: "Macronix",
    0xC8: "GigaDevice", 0xEF: "Winbond",
}

# (manufacturer, memory type) -> part family; {} is replaced by the size in Mbit
CHIP_FAMILIES = {
    (0xEF, 0x40): "W25Q{}", (0xEF, 0x60): "W25Q{} (1.8V/DTR)", (0xEF, 0x70): "W25Q{}JV-M",
    (0xC8, 0x40): "GD25Q{}", (0xC8, 0x60): "GD25LQ{}", (0xC2, 0x20): "MX25L{}",
    (0x20, 0xBA): "N25Q{}", (0x20, 0x40): "XM25QH{}", (0x9D, 0x60): "IS25LP{}",
    (0x1C, 0x30): "EN25Q{}", (0x1C, 0x70): "EN25QH{}", (0x0B, 0x40): "XT25F{}",
    (0x85, 0x60): "P25Q{}", (0x68, 0x40): "BY25Q{}", (0x5E, 0x40): "ZB25VQ{}",
}

# ---- colours (one dark theme) -------------------------------------------
BG = "#12151a"        # window background, visible between the cards
PANEL = "#1b2027"     # card surface
FIELD = "#12161c"     # entries, log, map background
RAISED = "#2a323d"    # buttons
HOVER = "#343e4b"
BORDER = "#303946"
TEXT = "#e6eaf0"
MUTED = "#8d98a7"
FAINT = "#5b6675"
ACCENT = "#3d9eea"
ACCENT_HOVER = "#59b1f5"
OK = "#3fcf8e"
WARN = "#f0b429"
ERR = "#ff6b6b"
DANGER = "#b9383f"
DANGER_HOVER = "#d2474e"

# memory map: one hue, darker = emptier, brighter = fuller
MAP_EMPTY = "#27303b"
MAP_RAMP = ((0.0, (0x1c, 0x46, 0x6d)), (0.5, (0x2f, 0x8c, 0xd8)), (1.0, (0xc4, 0xec, 0xff)))
MAP_BAD = ERR


def get_app_dir():
    """
    Folder where the app 'lives': next to the .exe when frozen with
    PyInstaller, or next to this .py file when run from source.
    """
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def resource_path(relative_path):
    """
    Folder where bundled resources (like the icon) live at runtime.
    When frozen as a --onefile exe, PyInstaller unpacks data files into
    a temporary folder (sys._MEIPASS); otherwise it's just APP_DIR.
    """
    base_path = getattr(sys, "_MEIPASS", get_app_dir())
    return os.path.join(base_path, relative_path)


def pick_data_dir():
    """
    Folder for dumps and settings: next to the app if writable, otherwise
    the user's Documents folder (e.g. when installed under Program Files).
    """
    candidates = [
        get_app_dir(),
        os.path.join(os.path.expanduser("~"), "Documents", "ESP32_Flash_Tool"),
    ]
    for base in candidates:
        try:
            os.makedirs(os.path.join(base, "dumps"), exist_ok=True)
            if os.access(os.path.join(base, "dumps"), os.W_OK):
                return base
        except OSError:
            continue
    return get_app_dir()


DATA_DIR = pick_data_dir()
DUMPS_DIR = os.path.join(DATA_DIR, "dumps")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")


def parse_size(text):
    """Parses '4194304', '0x400000', '512KB' or '4MB' into a number of bytes."""
    m = re.fullmatch(r"(0x[0-9a-f]+|\d+)\s*(kb|k|mb|m)?", text.strip().lower())
    if not m:
        raise ValueError(f"Invalid size: '{text.strip()}' (e.g. 4096, 0x1000, 64KB or 4MB)")
    number = m.group(1)
    value = int(number, 16) if number.startswith("0x") else int(number)
    unit = m.group(2)
    if unit in ("k", "kb"):
        value *= 1024
    elif unit in ("m", "mb"):
        value *= 1024 * 1024
    return value


def parse_hex_addr(text):
    try:
        return int(text.strip(), 16)
    except ValueError:
        raise ValueError(f"Invalid hexadecimal address: '{text.strip()}' (e.g. 0x001000)") from None


def size_field(n):
    """Compact form for entry fields: 4194304 -> '4MB'."""
    if n and n % (1024 * 1024) == 0:
        return f"{n // (1024 * 1024)}MB"
    if n and n % 1024 == 0:
        return f"{n // 1024}KB"
    return str(n)


def fmt_bytes(n):
    """Human readable: 4194304 -> '4 MB', 1500000 -> '1.43 MB'."""
    for unit, div in (("MB", 1024 * 1024), ("KB", 1024)):
        if n >= div:
            value = n / div
            return f"{value:.0f} {unit}" if value == int(value) else f"{value:.2f} {unit}"
    return f"{n} bytes"


def fmt_time(seconds):
    seconds = int(seconds + 0.5)
    return f"{seconds // 60}:{seconds % 60:02d}"


def capacity_to_bytes(capacity_byte):
    """
    Estimates the chip size from the JEDEC capacity byte. Most SPI NOR flash
    chips encode it as total_bytes = 2 ^ capacity_byte; a common convention
    but not a guarantee. Returns None when it does not look like a size.
    """
    if 10 <= capacity_byte <= 34:
        return 1 << capacity_byte
    return None


def describe_chip(manufacturer, mem_type, capacity):
    """Best-effort name from the JEDEC ID, e.g. 'Winbond W25Q32'."""
    maker = MANUFACTURERS.get(manufacturer, f"Unknown maker (0x{manufacturer:02X})")
    size = capacity_to_bytes(capacity)
    family = CHIP_FAMILIES.get((manufacturer, mem_type))
    if family and size and size >= 131072:
        return f"{maker} {family.format(size * 8 // (1024 * 1024))}"
    return f"{maker} SPI flash"


def needs_erase(old, new):
    """True when 'new' needs a bit set that is cleared in 'old' (only an erase sets bits)."""
    return bool(int.from_bytes(new, "big") & ~int.from_bytes(old, "big"))


# ----------------------------------------------------------------------
# Serial protocol layer (no GUI)
# ----------------------------------------------------------------------
class OperationError(Exception):
    """The ESP32 answered, but the operation failed. The serial stream is still in sync."""


class ProtocolError(Exception):
    """Timeout or garbled reply. The serial stream may be out of sync and needs resync()."""


class FlashProgrammer:
    def __init__(self):
        self.ser = None
        self.protocol = 0
        self.baud = BAUD_RATE

    @property
    def connected(self):
        return self.ser is not None and self.ser.is_open

    @property
    def has_fast(self):
        """True when the sketch offers the status / usage-scan / CRC commands."""
        return self.protocol >= 3

    # ---- connection -------------------------------------------------
    def open(self, port):
        ser = serial.Serial()
        ser.port = port
        ser.baudrate = BAUD_RATE
        ser.timeout = IO_TIMEOUT
        # keep DTR/RTS low so opening the port does not reset the board
        ser.dtr = False
        ser.rts = False
        ser.open()
        self.ser = ser
        try:
            if not self._handshake(6.0):
                raise ProtocolError(
                    "No response from the ESP32. Check the port, that the flash_tool sketch "
                    "is uploaded, and that the Arduino Serial Monitor is closed."
                )
            self._check_version()
            self._switch_to_fast_baud()
            self.baud = self.ser.baudrate
        except Exception:
            self.close()
            raise

    def close(self):
        if self.ser:
            try:
                self.ser.close()
            except Exception:
                pass
        self.ser = None

    @contextlib.contextmanager
    def _timeout(self, seconds):
        original = self.ser.timeout
        self.ser.timeout = seconds
        try:
            yield
        finally:
            self.ser.timeout = original

    def _handshake(self, timeout_total):
        """
        Sends repeated 'P' (ping) commands, clearing the input buffer before
        each attempt, until a clean 0x01 reply arrives. This flushes any
        leftover boot-log bytes that would otherwise be misread as the reply
        to the first real command.
        """
        end_time = time.time() + timeout_total
        with self._timeout(0.5):
            while time.time() < end_time:
                self.ser.reset_input_buffer()
                self.ser.write(b"P")
                if self.ser.read(1) == b"\x01":
                    # drop any late duplicate reply from an earlier ping, so it
                    # cannot be mistaken for the answer to the next command
                    time.sleep(0.05)
                    self.ser.reset_input_buffer()
                    return True
                time.sleep(0.3)
        return False

    def _check_version(self):
        with self._timeout(1.0):
            self.ser.reset_input_buffer()
            self.ser.write(b"V")
            reply = self.ser.read(1)
        if not reply:
            raise ProtocolError(
                "The sketch did not report its protocol version. "
                "Re-upload the current firmware/flash_tool/flash_tool.ino to the ESP32."
            )
        if not MIN_PROTOCOL_VERSION <= reply[0] <= PROTOCOL_VERSION:
            raise ProtocolError(
                f"Sketch protocol version {reply[0]} is not supported by this app "
                f"(versions {MIN_PROTOCOL_VERSION}-{PROTOCOL_VERSION}). "
                "Re-upload the current flash_tool.ino."
            )
        self.protocol = reply[0]

    def _switch_to_fast_baud(self):
        self.ser.reset_input_buffer()
        self.ser.write(b"B")
        self._send_uint32(FAST_BAUD_RATE)
        with self._timeout(1.0):
            ack = self.ser.read(1)
        if ack != b"\x01":
            return  # the sketch refused: just stay at the slow speed

        time.sleep(0.15)
        self.ser.baudrate = FAST_BAUD_RATE
        if self._handshake(2.0):
            return

        # The fast speed does not work with this USB-serial adapter: pulse the
        # reset line so the sketch restarts at 115200, then go back to it.
        self.ser.baudrate = BAUD_RATE
        self.ser.rts = True
        time.sleep(0.1)
        self.ser.rts = False
        time.sleep(0.5)
        if not self._handshake(6.0):
            raise ProtocolError(
                f"The adapter did not work at {FAST_BAUD_RATE} baud and the board did not "
                "recover. Press the ESP32 EN/reset button and connect again."
            )

    def resync(self):
        """
        Recovers from a timeout or partial command. Waits long enough for the
        firmware to abandon any half-received command, then pings until in sync.
        """
        time.sleep(FIRMWARE_BYTE_TIMEOUT + 0.3)
        self.ser.reset_input_buffer()
        if not self._handshake(3.0):
            raise ProtocolError("Lost sync with the ESP32. Disconnect and connect again.")

    # ---- low level ----------------------------------------------------
    def _send_uint32(self, value):
        self.ser.write(value.to_bytes(4, "big"))

    def _read_exact(self, n):
        data = b""
        while len(data) < n:
            chunk = self.ser.read(n - len(data))
            if not chunk:
                raise ProtocolError(f"Timeout: expected {n} bytes, received {len(data)}")
            data += chunk
        return data

    def _expect_ack(self, what):
        if self._read_exact(1) != b"\x01":
            raise OperationError(
                f"{what} failed (negative reply from the sketch). Possible causes: the area "
                "is write-protected (status register BP bits / WP pin), the chip timed out "
                "or is busy, or there is a wiring/power problem."
            )

    # ---- commands -------------------------------------------------------
    def read_id(self):
        self.ser.write(b"I")
        data = self._read_exact(3)
        return data[0], data[1], data[2]

    def read_status(self):
        """Status registers 1-3 (protocol 3)."""
        self.ser.write(b"S")
        data = self._read_exact(3)
        return data[0], data[1], data[2]

    def read_block(self, addr, length):
        self.ser.write(b"R" + addr.to_bytes(4, "big") + length.to_bytes(4, "big"))
        return self._read_exact(length)

    def usage(self, addr, sectors):
        """Number of programmed (non-0xFF) bytes in each 4 KB sector (protocol 3)."""
        self.ser.write(b"U" + addr.to_bytes(4, "big") + sectors.to_bytes(2, "big"))
        raw = self._read_exact(2 * sectors)
        return [int.from_bytes(raw[i:i + 2], "big") for i in range(0, len(raw), 2)]

    def crc32(self, addr, length):
        """CRC-32 of a range, computed by the sketch without transferring the data (protocol 3)."""
        self.ser.write(b"K" + addr.to_bytes(4, "big") + length.to_bytes(4, "big"))
        return int.from_bytes(self._read_exact(4), "big")

    def write_page(self, addr, data):
        """Programs data (<= 256 bytes) that must not cross a 256-byte page boundary."""
        self.ser.write(b"W" + addr.to_bytes(4, "big") + len(data).to_bytes(2, "big") + data)
        self._expect_ack(f"Write at 0x{addr:06X}")

    def erase_sector(self, addr):
        self.ser.write(b"E" + addr.to_bytes(4, "big"))
        self._expect_ack(f"Erase of sector 0x{addr:06X}")

    def erase_chip(self):
        self.ser.write(b"C")
        with self._timeout(CHIP_ERASE_TIMEOUT):
            self._expect_ack("Full chip erase")


class DemoProgrammer(FlashProgrammer):
    """A simulated 4 MB W25Q32 with realistic content and NOR-flash behaviour."""

    SIZE = 4 * 1024 * 1024

    def __init__(self):
        super().__init__()
        self._open = False
        self.protocol = PROTOCOL_VERSION
        self.baud = FAST_BAUD_RATE
        self.mem = bytearray(b"\xff" * self.SIZE)
        rng = random.Random(32)

        def fill(start, length, density=1.0):
            for a in range(start, start + length, 256):
                if rng.random() < density:
                    n = min(256, start + length - a)
                    self.mem[a:a + n] = rng.getrandbits(8 * n).to_bytes(n, "little")

        fill(0x001000, 0x006200)              # bootloader
        fill(0x008000, 0x000C00, 0.4)         # partition table
        fill(0x009000, 0x005000, 0.15)        # settings storage
        fill(0x010000, 0x0E7400)              # application
        fill(0x110000, 0x064000, 0.75)        # second application slot
        for i in range(0x290000, 0x3B0000, SECTOR_SIZE):   # file system, unevenly full
            fill(i, SECTOR_SIZE, max(0.0, rng.gauss(0.45, 0.35)))

    @property
    def connected(self):
        return self._open

    def open(self, port):
        time.sleep(0.4)
        self._open = True

    def close(self):
        self._open = False

    def resync(self):
        pass

    def read_id(self):
        return 0xEF, 0x40, 0x16

    def read_status(self):
        return 0x00, 0x02, 0x60

    def _peek(self, addr, length):
        # like a real chip, addresses beyond the capacity wrap around
        return bytes(self.mem[(addr + i) % self.SIZE] for i in range(length)) \
            if addr + length > self.SIZE else bytes(self.mem[addr:addr + length])

    def read_block(self, addr, length):
        time.sleep(length / 600000)
        return self._peek(addr, length)

    def usage(self, addr, sectors):
        time.sleep(sectors * 0.0015)
        return [SECTOR_SIZE - self._peek(a, SECTOR_SIZE).count(0xFF)
                for a in range(addr, addr + sectors * SECTOR_SIZE, SECTOR_SIZE)]

    def crc32(self, addr, length):
        time.sleep(length / 2500000)
        return zlib.crc32(self._peek(addr, length))

    def write_page(self, addr, data):
        time.sleep(0.0006)
        addr %= self.SIZE
        for i, b in enumerate(data):
            self.mem[addr + i] &= b   # programming can only clear bits

    def erase_sector(self, addr):
        time.sleep(0.004)
        addr %= self.SIZE
        addr -= addr % SECTOR_SIZE
        self.mem[addr:addr + SECTOR_SIZE] = BLANK_SECTOR

    def erase_chip(self):
        time.sleep(2.5)
        self.mem[:] = b"\xff" * self.SIZE


# ----------------------------------------------------------------------
# Small widgets
# ----------------------------------------------------------------------
class Tooltip:
    """A hint shown after the pointer rests on a widget."""

    def __init__(self, widget, text):
        self.widget, self.text, self.tip, self.job = widget, text, None, None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _schedule(self, _event):
        self.job = self.widget.after(600, self._show)

    def _show(self):
        self.job = None
        if self.tip:
            return
        self.tip = tk.Toplevel(self.widget)
        self.tip.wm_overrideredirect(True)
        tk.Label(self.tip, text=self.text, bg=RAISED, fg=TEXT, justify="left", wraplength=340,
                 padx=8, pady=5, highlightthickness=1, highlightbackground=BORDER).pack()
        x = self.widget.winfo_rootx()
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
        self.tip.wm_geometry(f"+{x}+{y}")

    def _hide(self, _event=None):
        if self.job:
            self.widget.after_cancel(self.job)
            self.job = None
        if self.tip:
            self.tip.destroy()
            self.tip = None


class MemoryMap(tk.Canvas):
    """
    Heat map of the chip: one cell per block of sectors, brighter = fuller
    (more bytes different from the erased value 0xFF). Hollow cells have not
    been read yet; red cells failed a verify.
    """

    MIN_PITCH = 6
    MAX_PITCH = 18

    def __init__(self, master, on_hover, on_click, **kw):
        super().__init__(master, bg=FIELD, highlightthickness=0, **kw)
        self.on_hover, self.on_click = on_hover, on_click
        self.usage = []          # programmed bytes per sector, -1 = not read
        self.bad = set()         # sectors that failed a verify
        self.cells = []          # canvas item per cell
        self.spc = 1             # sectors per cell
        self.cols = 1
        self.pitch = 8
        self.origin = (0, 0)
        self.hover_cell = None
        self._dirty = set()
        self._all_dirty = False
        self._layout_job = None
        self._lut = [self._ramp(i / 64) for i in range(65)]
        self._cursor = self.create_rectangle(0, 0, 0, 0, outline=TEXT, width=1, state="hidden")
        self.bind("<Configure>", self._on_configure)
        self.bind("<Motion>", self._on_motion)
        self.bind("<Leave>", lambda e: self._set_hover(None))
        self.bind("<Button-1>", self._on_click)

    @staticmethod
    def _ramp(t):
        for (t0, c0), (t1, c1) in zip(MAP_RAMP, MAP_RAMP[1:]):
            if t <= t1:
                f = (t - t0) / (t1 - t0)
                return "#%02x%02x%02x" % tuple(round(a + (b - a) * f) for a, b in zip(c0, c1))
        return "#%02x%02x%02x" % MAP_RAMP[-1][1]

    def color_for(self, fraction):
        """Fill colour for a known cell; fraction is 0..1 of programmed bytes."""
        if fraction <= 0:
            return MAP_EMPTY
        return self._lut[min(64, int(fraction * 64 + 0.5))]

    # ---- model --------------------------------------------------------
    def set_model(self, usage, bad):
        self.usage, self.bad = usage, bad
        self._layout()

    def mark(self, first_sector, count=1):
        if not self._all_dirty:
            first = first_sector // self.spc
            last = (first_sector + count - 1) // self.spc
            if last - first > 512:
                self._all_dirty = True
            else:
                self._dirty.update(range(first, last + 1))

    def flush(self):
        """Repaints the cells whose data changed since the last call."""
        if self._all_dirty:
            cells = range(len(self.cells))
        elif self._dirty:
            cells = [c for c in self._dirty if c < len(self.cells)]
        else:
            return
        for c in cells:
            fill, outline = self._cell_style(c)
            self.itemconfigure(self.cells[c], fill=fill, outline=outline)
        self._dirty.clear()
        self._all_dirty = False
        if self.hover_cell is not None:
            self.on_hover(self.cell_info(self.hover_cell))

    def cell_info(self, cell):
        """(first_sector, sector_count, known_sectors, used_bytes, has_mismatch) of a cell."""
        first = cell * self.spc
        values = self.usage[first:first + self.spc]
        known = [v for v in values if v >= 0]
        bad = any(s in self.bad for s in range(first, first + len(values))) if self.bad else False
        return first, len(values), len(known), sum(known), bad

    def _cell_style(self, cell):
        _first, _count, known, used, bad = self.cell_info(cell)
        if bad:
            return MAP_BAD, MAP_BAD
        if not known:
            return FIELD, BORDER
        color = self.color_for(used / (known * SECTOR_SIZE))
        return color, color

    # ---- geometry -----------------------------------------------------
    def _on_configure(self, _event):
        if self._layout_job:
            self.after_cancel(self._layout_job)
        self._layout_job = self.after(60, self._layout)

    def _layout(self):
        self._layout_job = None
        width, height = self.winfo_width(), self.winfo_height()
        for item in self.cells:
            self.delete(item)
        self.cells = []
        self._dirty.clear()
        self._all_dirty = False
        self._set_hover(None)
        sectors = len(self.usage)
        if not sectors or width < 40 or height < 20:
            return

        # the finest grid (fewest sectors per cell) whose cells are still big enough
        spc = 1
        while True:
            n = -(-sectors // spc)
            pitch = next((p for p in range(self.MAX_PITCH, self.MIN_PITCH - 1, -1)
                          if (width // p) * (height // p) >= n), None)
            if pitch:
                break
            spc *= 2
        cols = width // pitch
        rows = -(-n // cols)
        self.spc, self.cols, self.pitch = spc, cols, pitch
        x0 = (width - cols * pitch) // 2
        y0 = (height - rows * pitch) // 2
        self.origin = (x0, y0)
        gap = 1 if pitch < 12 else 2
        for c in range(n):
            x = x0 + (c % cols) * pitch
            y = y0 + (c // cols) * pitch
            fill, outline = self._cell_style(c)
            self.cells.append(self.create_rectangle(
                x, y, x + pitch - gap - 1, y + pitch - gap - 1, fill=fill, outline=outline))
        self.tag_raise(self._cursor)

    def _cell_at(self, x, y):
        col = (x - self.origin[0]) // self.pitch
        row = (y - self.origin[1]) // self.pitch
        if 0 <= col < self.cols and row >= 0:
            cell = row * self.cols + col
            if cell < len(self.cells):
                return cell
        return None

    def _set_hover(self, cell):
        if cell == self.hover_cell:
            return
        self.hover_cell = cell
        if cell is None:
            self.itemconfigure(self._cursor, state="hidden")
            self.on_hover(None)
            return
        x1, y1, x2, y2 = self.coords(self.cells[cell])
        self.coords(self._cursor, x1 - 1, y1 - 1, x2 + 1, y2 + 1)
        self.itemconfigure(self._cursor, state="normal")
        self.on_hover(self.cell_info(cell))

    def _on_motion(self, event):
        self._set_hover(self._cell_at(event.x, event.y))

    def _on_click(self, event):
        cell = self._cell_at(event.x, event.y)
        if cell is not None:
            self.on_click(cell * self.spc)


class HexViewer(tk.Toplevel):
    """Shows one 4 KB sector as a hex dump."""

    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.sector = 0
        self.title("Sector viewer")
        self.configure(bg=BG)
        self.geometry(f"{app.px(690)}x{app.px(520)}")
        self.transient(app)
        try:
            self.iconbitmap(resource_path("favicon.svg"))
        except Exception:
            pass

        bar = ttk.Frame(self, padding=(10, 8))
        bar.pack(fill="x")
        ttk.Button(bar, text="◀  Previous", command=lambda: self.show(self.sector - 1)).pack(side="left")
        ttk.Button(bar, text="Next  ▶", command=lambda: self.show(self.sector + 1)).pack(side="left", padx=6)
        ttk.Label(bar, text="Go to address:").pack(side="left", padx=(12, 4))
        self.addr_entry = ttk.Entry(bar, width=12, font=app.mono)
        self.addr_entry.pack(side="left")
        self.addr_entry.bind("<Return>", self._go)
        self.read_btn = ttk.Button(bar, text="Read from chip", command=self._read)
        self.read_btn.pack(side="right")
        self.info = ttk.Label(self, style="Muted.TLabel", padding=(12, 0, 12, 6))
        self.info.pack(fill="x")

        body = ttk.Frame(self, padding=(10, 0, 10, 10))
        body.pack(fill="both", expand=True)
        self.text = tk.Text(body, font=app.mono, bg=FIELD, fg=TEXT, relief="flat", wrap="none",
                            state="disabled", highlightthickness=1, highlightbackground=BORDER,
                            selectbackground=ACCENT, padx=8, pady=6)
        scroll = ttk.Scrollbar(body, command=self.text.yview)
        self.text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)

    def _go(self, _event=None):
        try:
            self.show(parse_hex_addr(self.addr_entry.get()) // SECTOR_SIZE)
        except ValueError as e:
            messagebox.showerror("Error", str(e), parent=self)

    def _read(self):
        self.app.read_sector_for_viewer(self.sector)

    def show(self, sector):
        sector = max(0, min(sector, len(self.app.usage) - 1))
        self.sector = sector
        addr = sector * SECTOR_SIZE
        self.addr_entry.delete(0, "end")
        self.addr_entry.insert(0, f"0x{addr:06X}")
        data = self.app.sector_data(sector)
        self.read_btn.config(state="normal" if self.app.can_start() else "disabled")
        if data is None:
            used = self.app.usage[sector]
            hint = ("The content of this sector has not been transferred yet. "
                    "Click 'Read from chip' to load it.")
            if used == 0:
                hint = "This sector is blank (all bytes 0xFF)."
            self.info.config(text=f"Sector 0x{addr:06X} - 0x{addr + SECTOR_SIZE - 1:06X}")
            body = hint
        else:
            used = SECTOR_SIZE - data.count(0xFF)
            self.info.config(text=f"Sector 0x{addr:06X} - 0x{addr + SECTOR_SIZE - 1:06X}   ·   "
                                  f"{used:,} of {SECTOR_SIZE:,} bytes programmed "
                                  f"({used * 100 / SECTOR_SIZE:.0f}%)")
            lines = []
            for off in range(0, len(data), 16):
                row = data[off:off + 16]
                hx = " ".join(f"{b:02X}" for b in row)
                asc = "".join(chr(b) if 32 <= b < 127 else "." for b in row)
                lines.append(f"{addr + off:06X}   {hx[:23]}  {hx[24:]}   {asc}")
            body = "\n".join(lines)
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.insert("1.0", body)
        self.text.configure(state="disabled")
        self.lift()


# ----------------------------------------------------------------------
# GUI
# ----------------------------------------------------------------------
class FlashToolGUI(tk.Tk):
    SIZE_CHOICES = ("512KB", "1MB", "2MB", "4MB", "8MB", "16MB")

    def __init__(self):
        super().__init__()
        self.scale = max(1.0, self.winfo_fpixels("1i") / 96.0)

        self.title(APP_NAME)
        self.configure(bg=BG)
        self.geometry(f"{self.px(1060)}x{self.px(700)}")
        self.minsize(self.px(960), self.px(620))
        try:
            self.iconbitmap(resource_path("favicon.ico"))
        except Exception as e:
            print(f"Warning: could not load favicon.ico ({e}). Continuing without an icon.")

        self.prog = FlashProgrammer()
        self.msg_queue = queue.Queue()
        self.worker_thread = None
        self.busy = False
        self.connecting = False
        self.stop_event = threading.Event()

        self.chip_id = None
        self.last_autofilled_length = None  # last dump length filled from the chip size
        self.last_dir = DUMPS_DIR
        self._saved_port = ""
        self._ports = {}                    # combo text -> device name

        # what the memory map shows
        self.map_source = "chip"            # "chip" or the name of a file opened for viewing
        self.usage = []                     # programmed bytes per sector, -1 = not read
        self.have = bytearray()             # 1 where the sector content is in self.cache
        self.cache = bytearray()
        self.bad = set()
        self._summary_dirty = True
        self.hex_viewer = None

        self._phase = None
        self._phase_start = 0.0
        self._phase_first = 0

        self._setup_style()
        self._build_ui()
        self._load_settings()
        self._reset_map(self._chip_size_or_none() or DEFAULT_MAP_SIZE)
        self._refresh_ports()
        self._auto_refresh_ports()
        self._poll_queue()

        self.bind("<Escape>", lambda e: self._on_stop())
        self.bind("<F5>", lambda e: self._on_scan())
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self._log(f"{APP_NAME} {APP_VERSION} ready. Select the serial port and click Connect.")

    def px(self, n):
        return int(n * self.scale)

    # ------------------------------------------------------------------
    # Look and feel
    # ------------------------------------------------------------------
    def _setup_style(self):
        families = set(tkfont.families())
        ui = "Segoe UI" if "Segoe UI" in families else tkfont.nametofont("TkDefaultFont").actual("family")
        mono = next((f for f in ("Consolas", "Menlo", "DejaVu Sans Mono") if f in families), "Courier")
        self.font = (ui, 10)
        self.font_small = (ui, 9)
        self.font_bold = (ui, 10, "bold")
        self.font_title = (ui, 13, "bold")
        self.mono = (mono, 10)
        self.option_add("*Font", self.font)
        self.option_add("*TCombobox*Listbox.background", FIELD)
        self.option_add("*TCombobox*Listbox.foreground", TEXT)
        self.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
        self.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")

        st = ttk.Style(self)
        st.theme_use("clam")
        st.configure(".", background=PANEL, foreground=TEXT, fieldbackground=FIELD, font=self.font,
                     bordercolor=BORDER, lightcolor=PANEL, darkcolor=PANEL, troughcolor=FIELD,
                     focuscolor=PANEL, insertcolor=TEXT, selectbackground=ACCENT,
                     selectforeground="#ffffff")
        st.configure("Muted.TLabel", foreground=MUTED, font=self.font_small)
        st.configure("Title.TLabel", font=self.font_title)
        st.configure("CardTitle.TLabel", foreground=MUTED, font=(self.font[0], 8, "bold"))
        st.configure("Chip.TLabel", font=(self.font[0], 12, "bold"))

        st.configure("TButton", background=RAISED, foreground=TEXT, bordercolor=BORDER,
                     lightcolor=RAISED, darkcolor=RAISED, padding=(12, 5), relief="flat")
        st.map("TButton",
               background=[("disabled", PANEL), ("pressed", BORDER), ("active", HOVER)],
               lightcolor=[("disabled", PANEL), ("active", HOVER)],
               darkcolor=[("disabled", PANEL), ("active", HOVER)],
               foreground=[("disabled", FAINT)])
        for name, base, hover in (("Accent", ACCENT, ACCENT_HOVER), ("Danger", DANGER, DANGER_HOVER)):
            st.configure(f"{name}.TButton", background=base, foreground="#ffffff", bordercolor=base,
                         lightcolor=base, darkcolor=base, font=self.font_bold)
            st.map(f"{name}.TButton",
                   background=[("disabled", PANEL), ("pressed", base), ("active", hover)],
                   lightcolor=[("disabled", PANEL), ("active", hover)],
                   darkcolor=[("disabled", PANEL), ("active", hover)],
                   bordercolor=[("disabled", BORDER)],
                   foreground=[("disabled", FAINT)])

        st.configure("TEntry", padding=4, bordercolor=BORDER, lightcolor=FIELD, darkcolor=FIELD)
        st.map("TEntry", bordercolor=[("focus", ACCENT)], lightcolor=[("focus", FIELD)])
        st.configure("TCombobox", padding=4, arrowcolor=TEXT, background=RAISED,
                     bordercolor=BORDER, lightcolor=FIELD, darkcolor=FIELD)
        st.map("TCombobox",
               fieldbackground=[("readonly", FIELD), ("disabled", PANEL)],
               foreground=[("disabled", FAINT)],
               selectbackground=[("readonly", FIELD)], selectforeground=[("readonly", TEXT)],
               bordercolor=[("focus", ACCENT)], background=[("active", HOVER)])
        st.configure("TCheckbutton", indicatorbackground=FIELD, indicatorforeground="#ffffff",
                     upperbordercolor=BORDER, lowerbordercolor=BORDER, padding=(0, 3))
        st.map("TCheckbutton", background=[("active", PANEL)],
               indicatorbackground=[("selected", ACCENT)],
               upperbordercolor=[("selected", ACCENT)], lowerbordercolor=[("selected", ACCENT)])
        st.configure("TNotebook", background=PANEL, bordercolor=BORDER, tabmargins=(0, 0, 0, 0))
        st.configure("TNotebook.Tab", background=PANEL, foreground=MUTED, padding=(16, 6),
                     bordercolor=BORDER, lightcolor=PANEL, font=self.font_bold)
        st.map("TNotebook.Tab", background=[("selected", RAISED)], foreground=[("selected", TEXT)],
               lightcolor=[("selected", RAISED)], expand=[("selected", (0, 0, 0, 0))])
        st.configure("Horizontal.TProgressbar", background=ACCENT, troughcolor=FIELD,
                     bordercolor=BORDER, lightcolor=ACCENT, darkcolor=ACCENT, thickness=self.px(10))
        st.configure("Vertical.TScrollbar", background=RAISED, troughcolor=FIELD, bordercolor=FIELD,
                     arrowcolor=MUTED, lightcolor=RAISED, darkcolor=RAISED, relief="flat")
        st.map("Vertical.TScrollbar", background=[("active", HOVER)])
        st.configure("TSeparator", background=BORDER)

    def _card(self, parent, title=None):
        """A bordered panel; returns (outer frame to place, inner frame to fill)."""
        outer = tk.Frame(parent, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        if title:
            ttk.Label(outer, text=title.upper(), style="CardTitle.TLabel").pack(
                anchor="w", padx=12, pady=(9, 0))
        body = ttk.Frame(outer)
        body.pack(fill="both", expand=True, padx=12, pady=(6, 10))
        return outer, body

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------
    def _build_ui(self):
        gap = 8
        self.columnconfigure(1, weight=1)
        self.rowconfigure(1, weight=1)

        header, h = self._card(self)
        header.grid(row=0, column=0, columnspan=2, sticky="ew", padx=gap, pady=(gap, 0))
        self._build_header(h)

        left = tk.Frame(self, bg=BG)
        left.grid(row=1, column=0, sticky="ns", padx=(gap, 0), pady=gap)
        chip, c = self._card(left, "Flash chip")
        chip.pack(fill="x")
        self._build_chip(c)
        ops, o = self._card(left, "Operations")
        ops.pack(fill="both", expand=True, pady=(gap, 0))
        self._build_operations(o)

        right = tk.Frame(self, bg=BG)
        right.grid(row=1, column=1, sticky="nsew", padx=gap, pady=gap)
        right.rowconfigure(1, weight=1)
        right.columnconfigure(0, weight=1)
        mapc = tk.Frame(right, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        mapc.grid(row=0, column=0, sticky="ew")
        self._build_map(mapc)
        logc = tk.Frame(right, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        logc.grid(row=1, column=0, sticky="nsew", pady=(gap, 0))
        self._build_log(logc)

        footer, f = self._card(self)
        footer.grid(row=2, column=0, columnspan=2, sticky="ew", padx=gap, pady=(0, gap))
        self._build_footer(f)

        # buttons that need a connected, idle programmer
        self.action_buttons = [
            self.detect_btn, self.scan_btn, self.dump_btn, self.write_btn, self.verify_btn,
            self.erase_range_btn, self.erase_chip_fast_btn, self.erase_chip_stoppable_btn,
        ]
        self._set_actions_enabled(False)

    def _build_header(self, f):
        ttk.Label(f, text=APP_NAME, style="Title.TLabel").pack(side="left")
        ttk.Label(f, text=f"v{APP_VERSION}", style="Muted.TLabel").pack(side="left", padx=(6, 0), pady=(4, 0))

        self.status_dot = tk.Canvas(f, width=self.px(12), height=self.px(12), bg=PANEL, highlightthickness=0)
        d = self.px(12)
        self._dot = self.status_dot.create_oval(1, 1, d - 1, d - 1, fill=FAINT, outline="")
        self.connect_btn = ttk.Button(f, text="Connect", style="Accent.TButton", width=11,
                                      command=self._toggle_connection)
        self.connect_btn.pack(side="right")
        self.port_combo = ttk.Combobox(f, width=40, state="readonly")
        self.port_combo.pack(side="right", padx=8)
        ttk.Label(f, text="Port", style="Muted.TLabel").pack(side="right")
        self.status_label = ttk.Label(f, text="Not connected", foreground=MUTED)
        self.status_label.pack(side="right", padx=(6, 18))
        self.status_dot.pack(side="right")

        help_btn = ttk.Button(f, text="Wiring", command=self._show_wiring)
        help_btn.pack(side="left", padx=(18, 0))
        if "tuo-username" not in GITHUB_URL:  # hidden until a real link is set
            ttk.Button(f, text="GitHub", command=lambda: webbrowser.open(GITHUB_URL)).pack(side="left", padx=6)

    def _build_chip(self, f):
        self.chip_label = ttk.Label(f, text="No chip read yet", style="Chip.TLabel")
        self.chip_label.grid(row=0, column=0, columnspan=3, sticky="w")
        self.chip_detail = ttk.Label(f, text="Connect to identify the chip automatically",
                                     style="Muted.TLabel")
        self.chip_detail.grid(row=1, column=0, columnspan=3, sticky="w")
        self.chip_protect = ttk.Label(f, text="", style="Muted.TLabel", wraplength=self.px(350),
                                      justify="left")
        self.chip_protect.grid(row=2, column=0, columnspan=3, sticky="w")

        ttk.Label(f, text="Chip size").grid(row=3, column=0, sticky="w", pady=(8, 0))
        self.chip_size_entry = ttk.Combobox(f, width=10, values=self.SIZE_CHOICES)
        self.chip_size_entry.grid(row=3, column=1, sticky="w", padx=8, pady=(8, 0))
        for seq in ("<<ComboboxSelected>>", "<Return>", "<FocusOut>"):
            self.chip_size_entry.bind(seq, lambda e: self._apply_chip_size())
        Tooltip(self.chip_size_entry, "Filled in automatically from the chip ID. Type it by hand "
                                      "(e.g. 4MB) when the chip is not recognized.")
        self.detect_btn = ttk.Button(f, text="Detect chip", command=self._on_read_id)
        self.detect_btn.grid(row=3, column=2, sticky="e", pady=(8, 0))
        f.columnconfigure(2, weight=1)

    def _build_operations(self, f):
        nb = ttk.Notebook(f)
        nb.pack(fill="both", expand=True)
        self.notebook = nb
        entry_w = 14

        # ---- Read ----
        t = ttk.Frame(nb, padding=(12, 12))
        nb.add(t, text="Read")
        ttk.Label(t, text="Start address").grid(row=0, column=0, sticky="w", pady=3)
        self.dump_addr_entry = ttk.Entry(t, width=entry_w, font=self.mono)
        self.dump_addr_entry.insert(0, "0x000000")
        self.dump_addr_entry.grid(row=0, column=1, sticky="w", padx=8)
        ttk.Label(t, text="Length").grid(row=1, column=0, sticky="w", pady=3)
        self.dump_len_entry = ttk.Entry(t, width=entry_w, font=self.mono)
        self.dump_len_entry.grid(row=1, column=1, sticky="w", padx=8)
        ttk.Button(t, text="Whole chip", command=self._fill_whole_chip).grid(row=1, column=2, sticky="w")
        ttk.Label(t, text="Bytes, hex, or with a unit: 65536, 0x10000, 64KB, 4MB",
                  style="Muted.TLabel").grid(row=2, column=0, columnspan=3, sticky="w")
        self.dump_check_var = tk.BooleanVar(value=True)
        cb = ttk.Checkbutton(t, text="Double-check the dump against the chip (CRC)",
                             variable=self.dump_check_var)
        cb.grid(row=3, column=0, columnspan=3, sticky="w", pady=(8, 0))
        Tooltip(cb, "After reading, the ESP32 computes checksums of the chip and the app compares "
                    "them with the received data. Catches read and transfer errors.")
        self.dump_btn = ttk.Button(t, text="Save dump to file...", style="Accent.TButton",
                                   command=self._on_dump)
        self.dump_btn.grid(row=4, column=0, columnspan=3, sticky="w", pady=(12, 0))

        # ---- Write ----
        t = ttk.Frame(nb, padding=(12, 12))
        nb.add(t, text="Write")
        t.columnconfigure(1, weight=1)
        ttk.Label(t, text="File").grid(row=0, column=0, sticky="w", pady=3)
        self.write_file_entry = ttk.Entry(t, width=24)
        self.write_file_entry.grid(row=0, column=1, sticky="ew", padx=8)
        ttk.Button(t, text="Browse...", command=self._browse_write_file).grid(row=0, column=2)
        ttk.Label(t, text="Start address").grid(row=1, column=0, sticky="w", pady=3)
        self.write_addr_entry = ttk.Entry(t, width=entry_w, font=self.mono)
        self.write_addr_entry.insert(0, "0x000000")
        self.write_addr_entry.grid(row=1, column=1, sticky="w", padx=8)
        self.auto_erase_var = tk.BooleanVar(value=True)
        cb = ttk.Checkbutton(t, text="Smart erase: only where needed", variable=self.auto_erase_var)
        cb.grid(row=2, column=0, columnspan=3, sticky="w", pady=(8, 0))
        Tooltip(cb, "Erases a 4 KB sector only when its content must change, skips sectors that "
                    "already match the file, and preserves data around the file inside the first "
                    "and last sector. Turn off only to program an area you know is blank.")
        self.verify_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(t, text="Verify after writing", variable=self.verify_var).grid(
            row=3, column=0, columnspan=3, sticky="w")
        row = ttk.Frame(t)
        row.grid(row=4, column=0, columnspan=3, sticky="w", pady=(12, 0))
        self.write_btn = ttk.Button(row, text="Write to chip", style="Accent.TButton", command=self._on_write)
        self.write_btn.pack(side="left")
        self.verify_btn = ttk.Button(row, text="Verify only", command=self._on_verify)
        self.verify_btn.pack(side="left", padx=8)
        Tooltip(self.verify_btn, "Compares the chip with the file, without writing anything. "
                                 "Differences are marked in red on the memory map.")

        # ---- Erase ----
        t = ttk.Frame(nb, padding=(12, 12))
        nb.add(t, text="Erase")
        ttk.Label(t, text="Start address").grid(row=0, column=0, sticky="w", pady=3)
        self.erase_addr_entry = ttk.Entry(t, width=entry_w, font=self.mono)
        self.erase_addr_entry.insert(0, "0x000000")
        self.erase_addr_entry.grid(row=0, column=1, sticky="w", padx=8)
        ttk.Label(t, text="Length").grid(row=1, column=0, sticky="w", pady=3)
        self.erase_len_entry = ttk.Entry(t, width=entry_w, font=self.mono)
        self.erase_len_entry.insert(0, "4KB")
        self.erase_len_entry.grid(row=1, column=1, sticky="w", padx=8)
        self.erase_range_btn = ttk.Button(t, text="Erase range", command=self._on_erase_range)
        self.erase_range_btn.grid(row=1, column=2, sticky="w")
        ttk.Label(t, text="The range is extended to whole 4 KB sectors.",
                  style="Muted.TLabel").grid(row=2, column=0, columnspan=3, sticky="w")
        ttk.Separator(t).grid(row=3, column=0, columnspan=3, sticky="ew", pady=10)
        self.erase_chip_fast_btn = ttk.Button(t, text="Erase whole chip (single command)",
                                              style="Danger.TButton", command=self._on_erase_chip_fast)
        self.erase_chip_fast_btn.grid(row=4, column=0, columnspan=3, sticky="ew")
        Tooltip(self.erase_chip_fast_btn, "The chip erases itself internally. Fastest on a full "
                                          "chip, but it cannot be stopped once started.")
        self.erase_chip_stoppable_btn = ttk.Button(t, text="Erase whole chip (sector by sector)",
                                                   command=self._on_erase_chip_stoppable)
        self.erase_chip_stoppable_btn.grid(row=5, column=0, columnspan=3, sticky="ew", pady=(6, 0))
        Tooltip(self.erase_chip_stoppable_btn, "Can be stopped at any time, and skips the sectors "
                                               "that are already blank.")

    def _build_map(self, card):
        top = ttk.Frame(card)
        top.pack(fill="x", padx=12, pady=(8, 0))
        ttk.Label(top, text="MEMORY MAP", style="CardTitle.TLabel").pack(side="left")
        open_btn = ttk.Button(top, text="Open file...", command=self._on_open_file_in_map)
        open_btn.pack(side="right")
        Tooltip(open_btn, "Shows the memory map of a dump saved on disk, without a chip.")
        self.scan_btn = ttk.Button(top, text="Scan chip", command=self._on_scan)
        self.scan_btn.pack(side="right", padx=6)
        Tooltip(self.scan_btn, "Measures how full every sector of the chip is (F5).")

        # one line: the overall summary, replaced by the cell details while hovering
        self.map_summary = ttk.Label(card, text="", style="Muted.TLabel")
        self.map_summary.pack(fill="x", padx=12, pady=(2, 0))
        self._summary_text = ""

        self.map = MemoryMap(card, self._on_map_hover, self._on_map_click, height=self.px(172))
        self.map.pack(fill="x", padx=12, pady=(6, 0))

        bottom = ttk.Frame(card)
        bottom.pack(fill="x", padx=12, pady=(6, 9))
        legend = tk.Canvas(bottom, bg=PANEL, highlightthickness=0, height=self.px(16), width=self.px(330))
        legend.pack(side="left")
        self._draw_legend(legend)
        ttk.Label(bottom, text="Click a cell to view its bytes", style="Muted.TLabel",
                  foreground=FAINT).pack(side="right")

    def _draw_legend(self, c):
        s = self.px(10)
        y = self.px(3)
        x = 0
        font = self.font_small

        def label(text, pad=10):
            nonlocal x
            item = c.create_text(x + 5, y + s // 2, text=text, anchor="w", fill=MUTED, font=font)
            x = c.bbox(item)[2] + self.px(pad)

        c.create_rectangle(x, y, x + s, y + s, fill=FIELD, outline=BORDER)
        x += s
        label("Not read")
        c.create_rectangle(x, y, x + s, y + s, fill=MAP_EMPTY, outline=MAP_EMPTY)
        x += s
        label("Empty", pad=6)
        steps = 24
        w = self.px(3)
        for i in range(steps):
            color = self.map.color_for((i + 1) / steps)
            c.create_rectangle(x, y, x + w, y + s, fill=color, outline=color)
            x += w
        label("Full")
        c.create_rectangle(x, y, x + s, y + s, fill=MAP_BAD, outline=MAP_BAD)
        x += s
        label("Mismatch", pad=0)
        c.configure(width=x + 2)

    def _build_log(self, card):
        top = ttk.Frame(card)
        top.pack(fill="x", padx=12, pady=(8, 0))
        ttk.Label(top, text="LOG", style="CardTitle.TLabel").pack(side="left")
        ttk.Button(top, text="Save...", command=self._save_log).pack(side="right")
        ttk.Button(top, text="Clear", command=self._clear_log).pack(side="right", padx=6)

        body = ttk.Frame(card)
        body.pack(fill="both", expand=True, padx=12, pady=(6, 10))
        self.log_text = tk.Text(body, height=6, state="disabled", wrap="word", bg=FIELD, fg=TEXT,
                                font=self.mono[:1] + (9,), relief="flat", highlightthickness=1,
                                highlightbackground=BORDER, selectbackground=ACCENT, padx=8, pady=6)
        scroll = ttk.Scrollbar(body, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.log_text.pack(side="left", fill="both", expand=True)
        self.log_text.tag_configure("time", foreground=FAINT)
        self.log_text.tag_configure("ok", foreground=OK)
        self.log_text.tag_configure("warn", foreground=WARN)
        self.log_text.tag_configure("err", foreground=ERR)

    def _build_footer(self, f):
        self.stop_btn = ttk.Button(f, text="Stop", style="Danger.TButton", width=8,
                                   command=self._on_stop, state="disabled")
        self.stop_btn.pack(side="right")
        Tooltip(self.stop_btn, "Halts the running operation at the next safe point (Esc). "
                               "A single-command chip erase cannot be stopped.")
        self.progress_info = ttk.Label(f, text="", style="Muted.TLabel", width=30, anchor="e")
        self.progress_info.pack(side="right", padx=12)
        self.op_label = ttk.Label(f, text="Idle", width=34)
        self.op_label.pack(side="left")
        self.progress = ttk.Progressbar(f, orient="horizontal", mode="determinate")
        self.progress.pack(side="left", fill="x", expand=True, padx=(8, 0))

    def _show_wiring(self):
        win = tk.Toplevel(self)
        win.title("Wiring")
        win.configure(bg=PANEL)
        win.transient(self)
        win.resizable(False, False)
        ttk.Label(win, text="Connect the flash chip to the ESP32 (VSPI bus)",
                  font=self.font_bold).pack(anchor="w", padx=16, pady=(14, 6))
        tk.Label(win, text=WIRING_TEXT, font=self.mono, bg=FIELD, fg=TEXT, justify="left",
                 padx=14, pady=10).pack(padx=16)
        ttk.Label(win, style="Muted.TLabel", justify="left", wraplength=self.px(360),
                  text="The ESP32 must run the flash_tool.ino sketch from the firmware folder. "
                       "Close the Arduino Serial Monitor before connecting. If you get read or "
                       "verify errors, shorten the wires or lower FLASH_SPI_HZ in the sketch."
                  ).pack(anchor="w", padx=16, pady=10)
        ttk.Button(win, text="Close", command=win.destroy).pack(pady=(0, 14))

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------
    def _load_settings(self):
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                s = json.load(f)
            if not isinstance(s, dict):
                return
        except (OSError, ValueError):
            return
        for key, entry in (("dump_addr", self.dump_addr_entry),
                           ("write_addr", self.write_addr_entry),
                           ("write_file", self.write_file_entry),
                           ("erase_addr", self.erase_addr_entry),
                           ("erase_len", self.erase_len_entry)):
            if isinstance(s.get(key), str) and s[key]:
                entry.delete(0, "end")
                entry.insert(0, s[key])
        self.auto_erase_var.set(bool(s.get("auto_erase", True)))
        self.verify_var.set(bool(s.get("verify", True)))
        self.dump_check_var.set(bool(s.get("dump_check", True)))
        self._saved_port = s.get("port", "") if isinstance(s.get("port"), str) else ""
        if isinstance(s.get("last_dir"), str) and os.path.isdir(s["last_dir"]):
            self.last_dir = s["last_dir"]
        geometry = s.get("geometry")
        if isinstance(geometry, str) and re.fullmatch(r"\d+x\d+", geometry):
            self.geometry(geometry)

    def _save_settings(self):
        settings = {
            "port": self._ports.get(self.port_combo.get(), ""),
            "dump_addr": self.dump_addr_entry.get(),
            "write_addr": self.write_addr_entry.get(),
            "write_file": self.write_file_entry.get(),
            "erase_addr": self.erase_addr_entry.get(),
            "erase_len": self.erase_len_entry.get(),
            "auto_erase": self.auto_erase_var.get(),
            "verify": self.verify_var.get(),
            "dump_check": self.dump_check_var.get(),
            "last_dir": self.last_dir,
            "geometry": f"{self.winfo_width()}x{self.winfo_height()}",
        }
        try:
            with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
                json.dump(settings, f, indent=2)
        except OSError:
            pass  # settings are a convenience only

    # ------------------------------------------------------------------
    # Messages from the worker thread
    # ------------------------------------------------------------------
    def _post(self, kind, payload=None):
        self.msg_queue.put((kind, payload))

    def _log(self, message, level="info"):
        self._post("log", (time.strftime("%H:%M:%S"), message, level))

    def _progress(self, done, total, label):
        self._post("progress", (done, total, label))

    def _poll_queue(self):
        try:
            for _ in range(600):  # bounded, so a flood of messages cannot freeze the window
                kind, payload = self.msg_queue.get_nowait()
                try:
                    getattr(self, "_m_" + kind)(payload)
                except Exception:
                    traceback.print_exc()
        except queue.Empty:
            pass
        self.map.flush()
        if self._summary_dirty:
            self._update_summary()
        self.after(40, self._poll_queue)

    def _m_log(self, payload):
        stamp, message, level = payload
        self.log_text.configure(state="normal")
        self.log_text.insert("end", stamp + "  ", "time")
        self.log_text.insert("end", message + "\n", level if level != "info" else ())
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _m_progress(self, payload):
        done, total, label = payload
        now = time.time()
        if label != self._phase:
            self._phase, self._phase_start, self._phase_first = label, now, done
            self._stop_pulse()
            self.op_label.config(text=label + "...", foreground=TEXT)
        self.progress["maximum"] = max(total, 1)
        self.progress["value"] = done
        elapsed = now - self._phase_start
        text = f"{done * 100 // max(total, 1)}%"
        moved = done - self._phase_first
        if elapsed > 0.7 and moved > 0:
            speed = moved / elapsed
            text += f"   {fmt_bytes(int(speed))}/s"
            if done < total:
                text += f"   {fmt_time((total - done) / speed)} left"
        self.progress_info.config(text=text)

    def _m_waiting(self, label):
        """An operation without measurable progress (single-command chip erase)."""
        self._phase = label
        self.op_label.config(text=label + "...", foreground=TEXT)
        self.progress_info.config(text="cannot be stopped")
        self._stop_pulse()
        self.progress.configure(mode="indeterminate")
        self.progress.start(15)
        self._pulsing = True

    def _stop_pulse(self):
        # ttk's stop() also zeroes the bar, so only call it when it is really pulsing
        if getattr(self, "_pulsing", False):
            self.progress.stop()
            self.progress.configure(mode="determinate")
            self._pulsing = False

    def _m_busy(self, busy):
        self.busy = busy
        self._set_actions_enabled(not busy and self.prog.connected)
        # a single-command chip erase is the only thing Stop cannot interrupt
        self.stop_btn.config(state="normal" if busy else "disabled")
        self.connect_btn.config(state="disabled" if busy else "normal")
        if busy:
            self._phase = None
            self.op_label.config(text="Working...", foreground=TEXT)
            self.progress_info.config(text="")
        else:
            self._stop_pulse()
            if str(self.op_label.cget("text")).endswith("..."):
                self.op_label.config(text="Idle", foreground=MUTED)
                self.progress["value"] = 0
                self.progress_info.config(text="")
        if self.hex_viewer and self.hex_viewer.winfo_exists():
            self.hex_viewer.show(self.hex_viewer.sector)

    def _m_done(self, message):
        self.op_label.config(text=message, foreground=OK)
        self.progress["value"] = self.progress["maximum"]
        self.bell()

    def _m_stopped(self, _payload):
        self.op_label.config(text="Stopped", foreground=WARN)

    def _m_error(self, message):
        self.op_label.config(text="Failed", foreground=ERR)
        self._m_log((time.strftime("%H:%M:%S"), message, "err"))
        messagebox.showerror("Error", message)

    def _m_connection_lost(self, message):
        self._disconnect()
        self.op_label.config(text="Connection lost", foreground=ERR)
        messagebox.showerror("Connection lost", f"The serial connection was lost:\n{message}")

    def _m_connect_ok(self, port):
        self._on_connect_ok(port)

    def _m_connect_failed(self, message):
        self._on_connect_failed(message)

    def _m_chip(self, info):
        """Result of 'Detect chip': info is None when no chip answered."""
        if info is None:
            self.chip_id = None
            self.chip_label.config(text="No chip detected")
            self.chip_detail.config(text="Check wiring and power, then click Detect chip")
            self.chip_protect.config(text="")
            return
        changed = info["id"] != self.chip_id
        self.chip_id = info["id"]
        self.chip_label.config(text=info["name"])
        size_text = fmt_bytes(info["size"]) if info["size"] else "size unknown"
        self.chip_detail.config(text="JEDEC ID {:02X} {:02X} {:02X}   ·   {}".format(*info["id"], size_text))
        self.chip_protect.config(text=info["protect"], foreground=info["protect_color"])

        if info["size"]:
            self.chip_size_entry.set(size_field(info["size"]))
            # do not overwrite a dump length the user typed by hand
            current = self.dump_len_entry.get().strip()
            if current in ("", self.last_autofilled_length):
                self.dump_len_entry.delete(0, "end")
                self.dump_len_entry.insert(0, size_field(info["size"]))
                self.last_autofilled_length = size_field(info["size"])
        elif changed:
            self.chip_size_entry.set("")  # stale size from a previous chip
        size = info["size"] or DEFAULT_MAP_SIZE
        if changed or self.map_source != "chip" or size != len(self.usage) * SECTOR_SIZE:
            self._reset_map(size)

    def _m_map_data(self, payload):
        """Bytes known to be on the chip at an address (read, written or verified)."""
        addr, data = payload
        self._ensure_chip_map()
        first = -(-addr // SECTOR_SIZE)                       # first sector fully covered
        last = min((addr + len(data)) // SECTOR_SIZE, len(self.usage))
        for sector in range(first, last):
            start = sector * SECTOR_SIZE
            chunk = data[start - addr:start - addr + SECTOR_SIZE]
            self.cache[start:start + SECTOR_SIZE] = chunk
            self.have[sector] = 1
            self.usage[sector] = SECTOR_SIZE - chunk.count(0xFF)
            self.bad.discard(sector)
        if last > first:
            self.map.mark(first, last - first)
            self._summary_dirty = True

    def _m_map_usage(self, payload):
        """Programmed-byte counts measured by the sketch, without the data itself."""
        first, counts = payload
        self._ensure_chip_map()
        for i, used in enumerate(counts):
            sector = first + i
            if sector >= len(self.usage):
                break
            self.usage[sector] = used
            if used == 0:
                self.cache[sector * SECTOR_SIZE:(sector + 1) * SECTOR_SIZE] = BLANK_SECTOR
                self.have[sector] = 1
            elif self.have[sector] and used != SECTOR_SIZE - self.cache[
                    sector * SECTOR_SIZE:(sector + 1) * SECTOR_SIZE].count(0xFF):
                self.have[sector] = 0  # the cached copy is out of date
        self.map.mark(first, len(counts))
        self._summary_dirty = True

    def _m_map_unknown(self, payload):
        first, count = payload
        self._ensure_chip_map()
        for sector in range(first, min(first + count, len(self.usage))):
            self.usage[sector] = -1
            self.have[sector] = 0
        self.map.mark(first, count)
        self._summary_dirty = True

    def _m_map_bad(self, sectors):
        self.bad.update(s for s in sectors if s < len(self.usage))
        for s in sectors:
            self.map.mark(s)

    def _m_map_clear_bad(self, _payload):
        for s in self.bad:
            self.map.mark(s)
        self.bad.clear()

    def _m_viewer(self, sector):
        if self.hex_viewer and self.hex_viewer.winfo_exists():
            self.hex_viewer.show(sector)

    # ------------------------------------------------------------------
    # Memory map
    # ------------------------------------------------------------------
    def _reset_map(self, size, source="chip"):
        sectors = max(1, -(-size // SECTOR_SIZE))
        self.map_source = source
        self.usage = [-1] * sectors
        self.have = bytearray(sectors)
        self.cache = bytearray(b"\xff" * (sectors * SECTOR_SIZE))
        self.bad = set()
        self.map.set_model(self.usage, self.bad)
        self._summary_dirty = True

    def _ensure_chip_map(self):
        """Switches the map back from a viewed file to the chip."""
        if self.map_source != "chip":
            self._reset_map(self._chip_size_or_none() or DEFAULT_MAP_SIZE)

    def _update_summary(self):
        self._summary_dirty = False
        total_sectors = len(self.usage)
        known = [u for u in self.usage if u >= 0]
        total = total_sectors * SECTOR_SIZE
        prefix = "" if self.map_source == "chip" else f"File {self.map_source}   ·   "
        if not known:
            hint = "click Scan chip" if self.prog.connected else "connect, or open a file"
            text = f"{fmt_bytes(total)}   ·   not read yet, {hint}"
        else:
            used = sum(known)
            span = len(known) * SECTOR_SIZE
            text = f"{prefix}{fmt_bytes(used)} used of {fmt_bytes(span)}   ·   {used * 100 / span:.1f}% full"
            if len(known) < total_sectors:
                text += f"   ·   {len(known)} of {total_sectors} sectors read"
            elif used == 0:
                text = f"{prefix}{fmt_bytes(total)}   ·   completely blank"
        if self.bad:
            text += f"   ·   {len(self.bad)} sector(s) differ from the file"
        self._summary_text = text
        if self.map.hover_cell is None:
            self.map_summary.config(text=text, foreground=MUTED)

    def _on_map_hover(self, info):
        if info is None:
            self.map_summary.config(text=self._summary_text, foreground=MUTED)
            return
        first, count, known, used, bad = info
        start = first * SECTOR_SIZE
        end = (first + count) * SECTOR_SIZE - 1
        text = f"0x{start:06X} - 0x{end:06X}   ·   {fmt_bytes(count * SECTOR_SIZE)}   ·   "
        if not known:
            text += "not read yet"
        else:
            span = known * SECTOR_SIZE
            text += f"{used * 100 / span:.0f}% full ({used:,} of {span:,} bytes programmed)"
        if bad:
            text += "   ·   DIFFERS FROM THE FILE"
        self.map_summary.config(text=text, foreground=TEXT)

    def _on_map_click(self, sector):
        if not (self.hex_viewer and self.hex_viewer.winfo_exists()):
            self.hex_viewer = HexViewer(self)
        self.hex_viewer.show(sector)

    def sector_data(self, sector):
        """Cached content of a sector, or None if it has not been transferred."""
        if 0 <= sector < len(self.have) and self.have[sector]:
            return bytes(self.cache[sector * SECTOR_SIZE:(sector + 1) * SECTOR_SIZE])
        return None

    def can_start(self):
        return self.prog.connected and not self.busy and self.map_source == "chip"

    def read_sector_for_viewer(self, sector):
        def task():
            data = self.prog.read_block(sector * SECTOR_SIZE, SECTOR_SIZE)
            self._post("map_data", (sector * SECTOR_SIZE, data))
            self._post("viewer", sector)
        self._run_in_thread(task)

    def _on_open_file_in_map(self):
        path = filedialog.askopenfilename(
            title="Open a dump to look at its memory map",
            filetypes=[("Binary file", "*.bin"), ("All files", "*.*")],
            initialdir=self.last_dir,
        )
        if not path:
            return
        try:
            if os.path.getsize(path) > 64 * 1024 * 1024:
                raise ValueError("The file is larger than 64 MB.")
            with open(path, "rb") as f:
                data = f.read()
            if not data:
                raise ValueError("The file is empty.")
        except (OSError, ValueError) as e:
            messagebox.showerror("Error", str(e))
            return
        self.last_dir = os.path.dirname(path)
        padded = data + b"\xff" * (-len(data) % SECTOR_SIZE)
        self._reset_map(len(padded), source=os.path.basename(path))
        self.cache[:] = padded
        for sector in range(len(self.usage)):
            self.have[sector] = 1
            self.usage[sector] = SECTOR_SIZE - padded[sector * SECTOR_SIZE:(sector + 1) * SECTOR_SIZE].count(0xFF)
        self.map.set_model(self.usage, self.bad)
        self._log(f"Memory map shows the file {path} ({len(data):,} bytes). "
                  "Any chip operation switches it back to the chip.")

    # ------------------------------------------------------------------
    # Log helpers
    # ------------------------------------------------------------------
    def _clear_log(self):
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    def _save_log(self):
        path = filedialog.asksaveasfilename(
            title="Save log as...", defaultextension=".txt", initialdir=self.last_dir,
            initialfile=time.strftime("flash_tool_log_%Y%m%d_%H%M%S.txt"),
            filetypes=[("Text file", "*.txt"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(self.log_text.get("1.0", "end-1c"))
        except OSError as e:
            messagebox.showerror("Error", str(e))

    def _set_actions_enabled(self, enabled):
        state = "normal" if enabled else "disabled"
        for btn in self.action_buttons:
            btn.config(state=state)

    def _set_status(self, text, color, dot):
        self.status_label.config(text=text, foreground=color)
        self.status_dot.itemconfigure(self._dot, fill=dot)

    # ------------------------------------------------------------------
    # Serial connection
    # ------------------------------------------------------------------
    def _refresh_ports(self):
        ports = {}
        for p in sorted(serial.tools.list_ports.comports(), key=lambda p: p.device):
            desc = p.description if p.description and p.description != "n/a" else ""
            if desc.endswith(f"({p.device})"):
                desc = desc[:-len(p.device) - 2].strip()
            ports[f"{p.device}  -  {desc}" if desc else p.device] = p.device
        ports[DEMO_PORT] = DEMO_PORT
        if list(ports) == list(self._ports):
            return
        previous = self._ports.get(self.port_combo.get())
        if self._ports:  # a board that has just been plugged in gets selected
            known = set(self._ports.values())
            previous = next((d for d in ports.values() if d not in known), previous)
        self._ports = ports
        self.port_combo["values"] = list(ports)
        devices = {device: text for text, device in ports.items()}
        if self.prog.connected or self.connecting:
            return
        # keep the selection; otherwise the saved port, then the first port
        # (a real one when present: the demo entry is always last)
        for wanted in (previous, self._saved_port):
            if wanted in devices:
                self.port_combo.set(devices[wanted])
                return
        self.port_combo.current(0)

    def _auto_refresh_ports(self):
        if not self.prog.connected and not self.connecting:
            try:
                self._refresh_ports()
            except Exception:
                pass  # a port that vanishes mid-enumeration must not stop the timer
        self.after(1500, self._auto_refresh_ports)

    def _toggle_connection(self):
        if not self.prog.connected:
            self._connect()
        else:
            self._disconnect()

    def _connect(self):
        port = self._ports.get(self.port_combo.get())
        if not port:
            messagebox.showwarning("Warning", "Please select a serial port first.")
            return

        self.connecting = True
        self.prog = DemoProgrammer() if port == DEMO_PORT else FlashProgrammer()
        prog = self.prog
        self._set_status("Connecting...", WARN, WARN)
        self.connect_btn.config(state="disabled")
        self.port_combo.config(state="disabled")

        def work():  # the handshake can take many seconds: keep the GUI responsive
            try:
                prog.open(port)
            except Exception as e:
                self._post("connect_failed", str(e))
                return
            self._post("connect_ok", port)

        threading.Thread(target=work, daemon=True).start()

    def _on_connect_failed(self, message):
        self.connecting = False
        self._set_status("Not connected", MUTED, FAINT)
        self.connect_btn.config(state="normal")
        self.port_combo.config(state="readonly")
        self._log(f"Connection failed: {message}", "err")
        messagebox.showerror("Connection error", message)

    def _on_connect_ok(self, port):
        self.connecting = False
        demo = port == DEMO_PORT
        name = "simulated chip" if demo else port
        self._set_status(f"Connected  ·  {name}  ·  {self.prog.baud} baud", OK, OK)
        self._log(f"Connected to {name} at {self.prog.baud} baud "
                  f"(sketch protocol {self.prog.protocol}).", "ok")
        if demo:
            self._log("Demo mode: every operation runs on a simulated 4 MB chip held in memory.", "warn")
        elif not self.prog.has_fast:
            self._log("The ESP32 runs an older sketch: everything works, but the quick scan, fast "
                      "verify, dump double-check and status register need the current "
                      "flash_tool.ino. Re-upload it when convenient.", "warn")
        self.connect_btn.config(text="Disconnect", style="TButton", state="normal")
        self._set_actions_enabled(True)
        self._save_settings()
        self._summary_dirty = True
        self._run_in_thread(self._task_read_id, True)

    def _disconnect(self):
        self.prog.close()
        self.connecting = False
        self._set_status("Not connected", MUTED, FAINT)
        self.connect_btn.config(text="Connect", style="Accent.TButton", state="normal")
        self.port_combo.config(state="readonly")
        self._set_actions_enabled(False)
        self._summary_dirty = True
        self._log("Disconnected.")

    # ------------------------------------------------------------------
    # Input parsing and validation
    # ------------------------------------------------------------------
    def _get_chip_size(self):
        """Chip size from the entry field, or None if it is empty."""
        text = self.chip_size_entry.get().strip()
        if not text:
            return None
        size = parse_size(text)
        if size <= 0:
            raise ValueError("Invalid chip size.")
        return size

    def _chip_size_or_none(self):
        try:
            size = self._get_chip_size()
        except ValueError:
            return None
        return size if size and size <= MAX_ADDRESSABLE else None

    def _apply_chip_size(self):
        """The user edited the chip size: resize the map to match."""
        size = self._chip_size_or_none()
        if size and self.map_source == "chip" and -(-size // SECTOR_SIZE) != len(self.usage):
            self._reset_map(size)

    def _fill_whole_chip(self):
        size = self._chip_size_or_none()
        if not size:
            messagebox.showwarning("Warning", "The chip size is not known yet. Detect the chip or "
                                              "enter its size in the 'Flash chip' panel.")
            return
        self.dump_addr_entry.delete(0, "end")
        self.dump_addr_entry.insert(0, "0x000000")
        self.dump_len_entry.delete(0, "end")
        self.dump_len_entry.insert(0, size_field(size))

    def _validate_range(self, addr, length):
        if length <= 0:
            raise ValueError("Length must be greater than zero.")
        if addr < 0 or addr + length > MAX_ADDRESSABLE:
            raise ValueError("The range exceeds the 16 MB (24-bit) addressing supported by the firmware.")
        size = self._get_chip_size()
        if size is not None and addr + length > size:
            raise ValueError(
                f"The range 0x{addr:06X}-0x{addr + length - 1:06X} exceeds the chip size "
                f"({size:,} bytes)."
            )

    def _stopped(self, message):
        """Called by tasks at safe points: True (and logs) when Stop was pressed."""
        if not self.stop_event.is_set():
            return False
        self._log(message, "warn")
        self._post("stopped")
        return True

    # ------------------------------------------------------------------
    # Action: Detect chip (JEDEC ID + status registers)
    # ------------------------------------------------------------------
    def _on_read_id(self):
        self._run_in_thread(self._task_read_id, False)

    def _task_read_id(self, then_scan):
        manufacturer, mem_type, capacity = self.prog.read_id()
        if (manufacturer, mem_type, capacity) in ((0xFF, 0xFF, 0xFF), (0x00, 0x00, 0x00)):
            self._post("chip", None)
            raise OperationError(
                f"No flash chip detected (ID {manufacturer:02X} {mem_type:02X} {capacity:02X}). "
                "Check the wiring, that the chip is powered at 3.3V, and that MISO/MOSI are not swapped."
            )
        size = capacity_to_bytes(capacity)
        name = describe_chip(manufacturer, mem_type, capacity)
        protect, color = "", MUTED
        if size and size > MAX_ADDRESSABLE:
            protect, color = (f"This chip is {fmt_bytes(size)}: only the first 16 MB can be "
                              "reached by the firmware."), WARN
            size = MAX_ADDRESSABLE
        if self.prog.has_fast:
            sr1, sr2, sr3 = self.prog.read_status()
            status = f"Status registers {sr1:02X} {sr2:02X} {sr3:02X}"
            if sr1 & 0x1C:
                protect, color = (status + ": block-protect bits are set, part of the chip "
                                  "refuses erase and write."), WARN
            elif not protect:
                protect = status + ": not write-protected"
        self._post("chip", {"id": (manufacturer, mem_type, capacity), "name": name, "size": size,
                            "protect": protect, "protect_color": color})
        self._log(f"Chip detected: {name}, JEDEC ID {manufacturer:02X} {mem_type:02X} {capacity:02X}, "
                  + (fmt_bytes(size) if size else "size not recognized, enter it by hand") + ".",
                  "ok" if size else "warn")
        if protect and color == WARN:
            self._log(protect, "warn")
        if then_scan and size and self.prog.has_fast:
            self._task_scan(size)
        else:
            self._post("done", "Chip detected")

    # ------------------------------------------------------------------
    # Action: Scan (how full is each sector)
    # ------------------------------------------------------------------
    def _on_scan(self):
        if not self.prog.connected or self.busy:
            return
        try:
            size = self._get_chip_size()
        except ValueError as e:
            messagebox.showerror("Error", str(e))
            return
        if size is None or size > MAX_ADDRESSABLE:
            messagebox.showwarning("Warning", "Enter a chip size up to 16MB first (or click Detect chip).")
            return
        self._apply_chip_size()
        self._run_in_thread(self._task_scan, size)

    def _task_scan(self, size):
        sectors = -(-size // SECTOR_SIZE)
        started = time.time()
        used = blank = 0
        if not self.prog.has_fast:
            self._log("Scanning by reading the whole chip (the older sketch has no quick scan)...")
        step = SCAN_BATCH_SECTORS if self.prog.has_fast else 1
        for first in range(0, sectors, step):
            if self._stopped(f"Scan stopped at 0x{first * SECTOR_SIZE:06X}."):
                return
            n = min(step, sectors - first)
            if self.prog.has_fast:
                counts = self.prog.usage(first * SECTOR_SIZE, n)
                self._post("map_usage", (first, counts))
            else:
                data = self.prog.read_block(first * SECTOR_SIZE, SECTOR_SIZE)
                counts = [SECTOR_SIZE - data.count(0xFF)]
                self._post("map_data", (first * SECTOR_SIZE, data))
            used += sum(counts)
            blank += counts.count(0)
            self._progress((first + n) * SECTOR_SIZE, sectors * SECTOR_SIZE, "Scanning")
        if used == 0:
            summary = "the chip is completely blank"
        else:
            summary = (f"{fmt_bytes(used)} used of {fmt_bytes(size)} ({used * 100 / size:.1f}%), "
                       f"{blank} of {sectors} sectors blank")
        self._log(f"Scan completed in {time.time() - started:.1f} s: {summary}.", "ok")
        self._post("done", "Scan completed")

    # ------------------------------------------------------------------
    # Action: Dump (stoppable, requested in fixed-size chunks)
    # ------------------------------------------------------------------
    def _on_dump(self):
        try:
            addr = parse_hex_addr(self.dump_addr_entry.get())
            if not self.dump_len_entry.get().strip():
                raise ValueError("Enter the length to read, or click 'Whole chip'.")
            length = parse_size(self.dump_len_entry.get())
            self._validate_range(addr, length)
        except ValueError as e:
            messagebox.showerror("Error", str(e))
            return

        out_file = filedialog.asksaveasfilename(
            title="Save dump as...",
            defaultextension=".bin",
            filetypes=[("Binary file", "*.bin"), ("All files", "*.*")],
            initialdir=self.last_dir,
            initialfile=time.strftime("dump_%Y%m%d_%H%M%S.bin"),
        )
        if not out_file:
            return
        self.last_dir = os.path.dirname(out_file)
        self._save_settings()
        self._run_in_thread(self._task_dump, addr, length, out_file, self.dump_check_var.get())

    def _task_dump(self, addr, length, out_file, check):
        self._log(f"Reading {length:,} bytes from 0x{addr:06X} -> {out_file}")
        started = time.time()
        data = bytearray()
        complete = False
        try:
            while len(data) < length:
                current = addr + len(data)
                if self._stopped(f"Dump stopped at 0x{current:06X} ({len(data):,} of {length:,} bytes)."):
                    return
                # each chunk is a complete, self-contained request/response, so stopping
                # here never leaves the serial protocol out of sync; chunks end on
                # sector boundaries so the memory map can use them
                n = min(length - len(data), READ_CHUNK_SIZE - current % READ_CHUNK_SIZE)
                chunk = self.prog.read_block(current, n)
                data += chunk
                self._post("map_data", (current, chunk))
                self._progress(len(data), length, "Reading")
            complete = True
        finally:
            # whatever happened, keep what was read
            if data:
                with open(out_file, "wb") as f:
                    f.write(data)
                if not complete:
                    self._log(f"The file {out_file} is INCOMPLETE ({len(data):,} of {length:,} bytes).", "warn")

        elapsed = max(time.time() - started, 0.001)
        self._log(f"Read completed in {elapsed:.1f} s ({length / elapsed / 1024:.1f} KB/s).")

        checked = False
        if check and self.prog.has_fast:
            pos = 0
            while pos < length:
                if self._stopped("Double-check stopped: the dump is saved but was not fully checked."):
                    return
                n = min(length - pos, CRC_BLOCK_SIZE - (addr + pos) % CRC_BLOCK_SIZE)
                if self.prog.crc32(addr + pos, n) != zlib.crc32(data[pos:pos + n]):
                    raise OperationError(
                        f"The dump does NOT match the chip around 0x{addr + pos:06X}: the data was "
                        "corrupted while reading. The file was saved but must not be trusted. "
                        "Check the wiring (short wires, solid ground) or lower FLASH_SPI_HZ in the sketch."
                    )
                pos += n
                self._progress(pos, length, "Double-checking")
            checked = True
        elif check:
            self._log("Double-check skipped: it needs the current flash_tool.ino on the ESP32.", "warn")

        digest = hashlib.sha256(data).hexdigest()
        self._log(f"Dump saved{' and checked against the chip' if checked else ''}: {out_file}", "ok")
        self._log(f"SHA-256: {digest}")
        self._post("done", "Dump saved and checked" if checked else "Dump saved")

    # ------------------------------------------------------------------
    # Action: Write (smart erase -> program -> verify)
    # ------------------------------------------------------------------
    def _browse_write_file(self):
        current = self.write_file_entry.get().strip()
        path = filedialog.askopenfilename(
            title="Select the file to write or verify",
            filetypes=[("Binary file", "*.bin"), ("All files", "*.*")],
            initialdir=os.path.dirname(current) if os.path.isfile(current) else self.last_dir,
        )
        if path:
            self.write_file_entry.delete(0, "end")
            self.write_file_entry.insert(0, path)
            self.write_file_entry.xview_moveto(1)
            self.last_dir = os.path.dirname(path)
        return path

    def _load_write_file(self):
        """Returns (address, data, path) from the Write tab, or None after showing the problem."""
        path = self.write_file_entry.get().strip().strip('"')
        if not path:
            path = self._browse_write_file()
            if not path:
                return None
        try:
            addr = parse_hex_addr(self.write_addr_entry.get())
            if os.path.getsize(path) > MAX_ADDRESSABLE:
                raise ValueError("The file is larger than 16 MB.")
            with open(path, "rb") as f:
                data = f.read()
            if not data:
                raise ValueError("The file is empty.")
            self._validate_range(addr, len(data))
        except (OSError, ValueError) as e:
            messagebox.showerror("Error", str(e))
            return None
        return addr, data, path

    def _on_write(self):
        loaded = self._load_write_file()
        if not loaded:
            return
        addr, data, path = loaded
        smart = self.auto_erase_var.get()
        if smart:
            note = ("Sectors are erased only where their content has to change. Data outside "
                    "the file's range is preserved.")
        else:
            note = ("Smart erase is OFF: nothing is erased, so the area must already be blank "
                    "or the result will be corrupted.")
        if not messagebox.askyesno(
            "Confirm write",
            f"Write '{os.path.basename(path)}' ({len(data):,} bytes) to the chip at "
            f"0x{addr:06X}-0x{addr + len(data) - 1:06X}?\n\n{note}\n\n"
            "Make sure you have a backup (dump) of the current content."
        ):
            return
        self._save_settings()
        self._run_in_thread(self._task_write, addr, data, path, smart, self.verify_var.get())

    def _task_write(self, addr, data, path, smart, verify):
        total = len(data)
        end = addr + total
        started = time.time()
        fast = self.prog.has_fast
        self._log(f"Writing {path} ({total:,} bytes) to 0x{addr:06X}"
                  + (" with smart erase." if smart else " without erasing."))
        self._post("map_clear_bad")
        erased = unchanged = pages = 0
        first_sector = addr // SECTOR_SIZE
        last_sector = (end - 1) // SECTOR_SIZE

        for sector in range(first_sector, last_sector + 1):
            base_addr = sector * SECTOR_SIZE
            lo, hi = max(addr, base_addr), min(end, base_addr + SECTOR_SIZE)
            if self._stopped(
                f"Write stopped at 0x{lo:06X} ({lo - addr:,} of {total:,} bytes written). "
                "The chip now holds a PARTIAL image: repeat the write or restore a backup."
            ):
                return
            piece = data[lo - addr:hi - addr]

            if not smart:
                # plain programming; 'current' is unknown, so only blank pages are skipped
                wanted = b"\xff" * (lo - base_addr) + piece + b"\xff" * (base_addr + SECTOR_SIZE - hi)
                current = BLANK_SECTOR
            elif hi - lo == SECTOR_SIZE:
                wanted = piece
                current = None  # None = must be erased
                if fast:
                    chip_crc = self.prog.crc32(base_addr, SECTOR_SIZE)
                    if chip_crc == zlib.crc32(wanted):
                        current = wanted
                    elif chip_crc == BLANK_SECTOR_CRC:
                        current = BLANK_SECTOR
            else:
                # the file covers only part of this sector: keep the rest
                current = self.prog.read_block(base_addr, SECTOR_SIZE)
                wanted = current[:lo - base_addr] + piece + current[hi - base_addr:]
                if needs_erase(current, wanted):
                    current = None

            if current is None:
                self.prog.erase_sector(base_addr)
                current = BLANK_SECTOR
                erased += 1
            if current == wanted:
                unchanged += 1
            else:
                for off in range(0, SECTOR_SIZE, PAGE_SIZE):
                    page = wanted[off:off + PAGE_SIZE]
                    if page != current[off:off + PAGE_SIZE]:
                        self.prog.write_page(base_addr + off, page)
                        pages += 1
            if smart:
                self._post("map_data", (base_addr, wanted))
            else:
                self._post("map_unknown", (sector, 1))
            self._progress(hi - addr, total, "Writing")

        elapsed = max(time.time() - started, 0.001)
        count = last_sector - first_sector + 1
        self._log(f"Write completed in {elapsed:.1f} s: {pages} pages programmed, {erased} of "
                  f"{count} sectors erased" + (f", {unchanged} already up to date." if smart else "."))

        if verify:
            if self._verify(addr, data) is None:
                return  # stopped by the user; a mismatch raises OperationError instead
            self._log("Verify OK: the chip content matches the file.", "ok")
            self._post("done", "Written and verified")
        else:
            self._post("done", "Written (not verified)")

    # ------------------------------------------------------------------
    # Action: Verify chip against a file
    # ------------------------------------------------------------------
    def _on_verify(self):
        loaded = self._load_write_file()
        if not loaded:
            return
        self._save_settings()
        self._run_in_thread(self._task_verify, *loaded)

    def _task_verify(self, addr, data, path):
        self._log(f"Comparing the chip with {path}")
        self._post("map_clear_bad")
        if self._verify(addr, data):
            self._log("Verify OK: the chip content matches the file.", "ok")
            self._post("done", "Chip matches the file")

    def _verify(self, addr, data):
        """
        Compares the chip with 'data'. With the current sketch only checksums
        travel over the serial link; a block is read back only when it differs.
        Returns True on match, None if stopped, raises OperationError on mismatch.
        """
        total = len(data)
        fast = self.prog.has_fast
        block_size = CRC_BLOCK_SIZE if fast else READ_CHUNK_SIZE
        self._log(f"Verifying {total:,} bytes from 0x{addr:06X}...")
        bad_sectors = []
        first_diff = None
        pos = 0
        while pos < total:
            if self._stopped(f"Verify stopped at 0x{addr + pos:06X} ({pos:,} of {total:,} bytes compared)."):
                return None
            n = min(total - pos, block_size - (addr + pos) % block_size)
            expected = data[pos:pos + n]
            if fast and self.prog.crc32(addr + pos, n) == zlib.crc32(expected):
                self._post("map_data", (addr + pos, expected))
            else:
                # read the block back, a sector at a time, to find what differs
                off = 0
                while off < n:
                    m = min(n - off, SECTOR_SIZE - (addr + pos + off) % SECTOR_SIZE)
                    chunk = self.prog.read_block(addr + pos + off, m)
                    self._post("map_data", (addr + pos + off, chunk))
                    want = expected[off:off + m]
                    if chunk != want:
                        i = next(k for k in range(m) if chunk[k] != want[k])
                        if first_diff is None:
                            first_diff = (addr + pos + off + i, want[i], chunk[i])
                        bad_sectors.append((addr + pos + off) // SECTOR_SIZE)
                    off += m
            pos += n
            self._progress(pos, total, "Verifying")

        if bad_sectors:
            self._post("map_bad", bad_sectors)
            where, want, got = first_diff
            raise OperationError(
                f"Verify FAILED: {len(bad_sectors)} sector(s) differ from the file (marked in red "
                f"on the memory map). First difference at 0x{where:06X}: expected 0x{want:02X}, "
                f"read 0x{got:02X}."
            )
        return True

    # ------------------------------------------------------------------
    # Action: Erase a range / the whole chip sector by sector (stoppable)
    # ------------------------------------------------------------------
    def _on_erase_range(self):
        try:
            addr = parse_hex_addr(self.erase_addr_entry.get())
            length = parse_size(self.erase_len_entry.get())
            if length <= 0:
                raise ValueError("Length must be greater than zero.")
            first = addr - addr % SECTOR_SIZE
            end = -(-(addr + length) // SECTOR_SIZE) * SECTOR_SIZE
            self._validate_range(first, end - first)
        except ValueError as e:
            messagebox.showerror("Error", str(e))
            return

        sectors = (end - first) // SECTOR_SIZE
        extra = ""
        if first != addr or end != addr + length:
            extra = "\n\nThe range you entered was extended to whole 4 KB sectors."
        if not messagebox.askyesno(
            "Confirm erase",
            f"Erase 0x{first:06X}-0x{end - 1:06X} ({sectors} sector(s), {fmt_bytes(end - first)})?{extra}"
        ):
            return
        self._save_settings()
        self._run_in_thread(self._task_erase_sectors, first, sectors, "Range erased")

    def _on_erase_chip_stoppable(self):
        try:
            total_size = self._get_chip_size()
        except ValueError:
            messagebox.showerror("Error", "Invalid chip size.")
            return
        if total_size is None:
            messagebox.showwarning("Warning", "Enter the chip size (or click Detect chip to fill it in).")
            return
        if total_size > MAX_ADDRESSABLE:
            messagebox.showerror("Error", "The firmware supports at most 16 MB (24-bit addressing).")
            return

        sectors = -(-total_size // SECTOR_SIZE)
        if not messagebox.askyesno(
            "Confirm FULL erase (sector by sector)",
            f"This erases the whole chip ({fmt_bytes(total_size)}, {sectors} sectors), one 4 KB "
            "sector at a time. You can press Stop at any moment, but sectors already erased "
            "cannot be recovered.\n\n"
            "Have you already made a backup (dump) of the current content?\n\nProceed?",
            icon="warning"
        ):
            return
        self._run_in_thread(self._task_erase_sectors, 0, sectors, "Chip erased")

    def _task_erase_sectors(self, first_addr, sectors, done_message):
        first = first_addr // SECTOR_SIZE
        fast = self.prog.has_fast
        started = time.time()
        erased = 0
        self._log(f"Erasing {sectors} sector(s) from 0x{first_addr:06X}"
                  + (", skipping the ones already blank..." if fast else "..."))
        done = 0
        while done < sectors:
            n = min(SCAN_BATCH_SECTORS, sectors - done)
            # ask the sketch which sectors of this batch actually hold data
            counts = self.prog.usage((first + done) * SECTOR_SIZE, n) if fast else [1] * n
            for i, used in enumerate(counts):
                sector = first + done + i
                if self._stopped(f"Erase stopped before 0x{sector * SECTOR_SIZE:06X} "
                                 f"({done + i} of {sectors} sectors done)."):
                    return
                if used:
                    self.prog.erase_sector(sector * SECTOR_SIZE)
                    erased += 1
                self._post("map_usage", (sector, [0]))
                self._progress((done + i + 1) * SECTOR_SIZE, sectors * SECTOR_SIZE, "Erasing")
            done += n
        self._log(f"Erase completed in {time.time() - started:.1f} s: {erased} sector(s) erased"
                  + (f", {sectors - erased} were already blank." if fast else "."), "ok")
        self._post("done", done_message)

    # ------------------------------------------------------------------
    # Action: Erase entire chip - fast, single command (NOT stoppable)
    # ------------------------------------------------------------------
    def _on_erase_chip_fast(self):
        if not messagebox.askyesno(
            "Confirm FULL erase (single command)",
            "This sends a single chip-erase command to the flash chip. It COMPLETELY erases "
            "the chip and, once started, CANNOT be stopped or undone: the chip processes it "
            "internally and it can take from a few seconds to several minutes.\n\n"
            "Have you already made a backup (dump) of the current content?\n\nProceed?",
            icon="warning"
        ):
            return
        self._run_in_thread(self._task_erase_chip_fast, self._chip_size_or_none())

    def _task_erase_chip_fast(self, size):
        self._log("Erasing the entire chip with a single command (this cannot be stopped)...")
        self._post("waiting", "Erasing the whole chip")
        started = time.time()
        self.prog.erase_chip()
        self._log(f"The chip reports the erase as completed after {time.time() - started:.1f} s. Checking...")
        protected = ("The chip reports a completed erase but data is still present at 0x{:06X}. "
                     "The chip is probably write-protected (BP bits).")
        # the firmware only checks the first 4 KB: look at the rest too
        if size and self.prog.has_fast:
            sectors = -(-size // SECTOR_SIZE)
            for first in range(0, sectors, SCAN_BATCH_SECTORS):
                n = min(SCAN_BATCH_SECTORS, sectors - first)
                counts = self.prog.usage(first * SECTOR_SIZE, n)
                self._post("map_usage", (first, counts))
                self._progress((first + n) * SECTOR_SIZE, sectors * SECTOR_SIZE, "Checking the erase")
                if any(counts):
                    dirty = first + next(i for i, c in enumerate(counts) if c)
                    raise OperationError(protected.format(dirty * SECTOR_SIZE))
        elif size:
            for a in (0, (size // 2) & ~(SECTOR_SIZE - 1), max(size - SECTOR_SIZE, 0)):
                block = self.prog.read_block(a, min(SECTOR_SIZE, size - a))
                if block.count(0xFF) != len(block):
                    raise OperationError(protected.format(a))
            self._post("map_usage", (0, [0] * (-(-size // SECTOR_SIZE))))
        self._log(f"Chip fully erased in {time.time() - started:.1f} s.", "ok")
        self._post("done", "Chip erased")

    # ------------------------------------------------------------------
    # Stop button
    # ------------------------------------------------------------------
    def _on_stop(self):
        if self.busy and not self.stop_event.is_set():
            self.stop_event.set()
            self._log("Stop requested: halting at the next safe point...", "warn")

    # ------------------------------------------------------------------
    # Thread management to keep the GUI responsive
    # ------------------------------------------------------------------
    def _run_in_thread(self, target, *args):
        if self.busy:
            messagebox.showwarning("Warning", "Another operation is already in progress.")
            return
        if not self.prog.connected:
            messagebox.showwarning("Warning", "Please connect to a serial port first.")
            return

        self.stop_event.clear()
        self.busy = True  # set immediately so a double click cannot start two workers
        self._m_busy(True)

        def wrapper():
            try:
                target(*args)
            except OperationError as e:
                self._post("error", str(e))
            except serial.SerialException as e:
                self._post("connection_lost", str(e))
            except Exception as e:
                self._post("error", str(e) or type(e).__name__)
                # only a timeout or garbled reply can leave the stream out of sync
                if not isinstance(e, ProtocolError):
                    if not isinstance(e, OSError):
                        traceback.print_exc()
                    return
                try:
                    self.prog.resync()
                    self._log("Serial link re-synchronized.")
                except serial.SerialException as e2:
                    self._post("connection_lost", str(e2))
                except Exception as e2:
                    # out of sync and unrecoverable: drop the connection instead
                    # of leaving the UI "connected" with a dead link
                    self._post("connection_lost", f"Could not re-synchronize: {e2}")
            finally:
                self._post("busy", False)

        self.worker_thread = threading.Thread(target=wrapper, daemon=True)
        self.worker_thread.start()

    def on_close(self):
        if self.busy and not messagebox.askyesno(
            "Operation in progress",
            "An operation is still running (a full chip erase cannot be interrupted). "
            "Closing now may leave the chip partially erased or written.\n\nClose anyway?"
        ):
            return
        self._save_settings()
        if self.busy:
            self.stop_event.set()
            if self.worker_thread:
                self.worker_thread.join(timeout=2.0)
        self.prog.close()
        self.destroy()


def main():
    if sys.platform == "win32":
        try:  # crisp text on high-DPI screens
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    app = FlashToolGUI()
    app.mainloop()


if __name__ == "__main__":
    main()
