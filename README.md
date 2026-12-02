# SPI Flash Reader/Programmer with ESP32

This project lets you read, write, and erase an SPI flash memory chip
(e.g. Winbond W25Q, JEDEC-compatible) using an ESP32 as a "bridge"
between the chip and your PC.

## Folder structure

```
ESP32_Flash_Tool/
├── FlashTool.py                  Main GUI application (Python + Tkinter)
├── FlashTool.exe                 Appears here after you run build.bat (not shipped)
├── favicon.ico                   App/window icon
├── requirements.txt              Python dependencies (run from source)
├── requirements-build.txt        Adds PyInstaller, used by the build scripts
├── build.bat                     Build FlashTool.exe on Windows
├── build.sh                      Build a native binary on Linux/Mac
├── firmware/
│   └── flash_tool/
│       └── flash_tool.ino        Sketch to upload to the ESP32
├── dumps/                        Flash backups are saved/read here by default
└── README.md
```

> **Note on `firmware/flash_tool/flash_tool.ino`**: the sketch sits one
> level deeper than you might expect — Arduino IDE requires a sketch's
> folder to be named exactly like its `.ino` file, so it lives in
> `firmware/flash_tool/`, not directly in `firmware/`. Always open the
> `flash_tool` folder (or the `.ino` file inside it) in Arduino IDE,
> never the outer `firmware/` folder.


## How it works

- **`firmware/flash_tool/flash_tool.ino`**: sketch to upload to the
  ESP32. It talks to the flash chip over SPI and receives commands
  from the PC over the USB serial port.
- **`FlashTool.py`**: desktop GUI application that runs on the PC. It
  connects to the ESP32 over serial and lets you read the chip ID,
  dump (back up) the flash contents, write a binary file to the chip,
  and erase sectors or the whole chip — all from a graphical window
  with progress bars and a log.
- **`FlashTool.exe`**: the compiled, double-click-to-run version of
  `FlashTool.py` for Windows, built with the `build.bat` script below.
  It is not included in this repository — build it yourself once with
  one command (see "Building the executable").

For the hardware wiring between the chip and the ESP32, see the pin
layout at the top of `firmware/flash_tool/flash_tool.ino`:

```
CS   -> GPIO5
MISO -> GPIO19 (DATA OUT)
MOSI -> GPIO23 (DATA IN)
CLK  -> GPIO18
VCC  -> 3.3V   (NOT 5V)
GND  -> GND
WP, HOLD -> 3.3V (disabled)
```

## 1. Upload the sketch to the ESP32

1. Open **Arduino IDE**. If you haven't set up ESP32 board support yet:
   go to `File > Preferences`, and in the "Additional Boards Manager
   URLs" field paste:
   `https://raw.githubusercontent.com/espressif/arduino-esp32/gh-pages/package_esp32_index.json`
   Then go to `Tools > Board > Boards Manager`, search for "esp32", and
   install the Espressif package.
2. Connect the ESP32 to your PC via USB.
3. In Arduino IDE, use `File > Open...` and select the
   `firmware/flash_tool/flash_tool.ino` file (opening the `flash_tool`
   sub-folder works too).
4. Select the correct board under `Tools > Board` (e.g. "ESP32 Dev
   Module").
5. Select the correct serial port under `Tools > Port`.
6. Click "Upload" (the arrow icon in the top-left corner).
7. Once the upload finishes, **close the Arduino IDE Serial Monitor**
   if you opened it — the port must stay free for the desktop app.

## 2. Building the executable (FlashTool.exe)

A pre-built `.exe` isn't shipped in the release — Windows executables
have to be built on a Windows machine (they can't be reliably
cross-compiled from Linux/Mac). Building it yourself takes under a
minute:

1. Make sure [Python 3](https://www.python.org/downloads/) is
   installed on the Windows PC (tick "Add python.exe to PATH" during
   setup).
2. Double-click **`build.bat`** in this folder.
3. It will install `pyserial` and `pyinstaller`, then compile
   everything into a single **`FlashTool.exe`**, placed right here in
   this same folder, using `favicon.ico` as both the file icon and the
   window icon.

From then on you (or anyone you share this folder with) can just
double-click `FlashTool.exe` — no Python installation needed on the
end-user's machine.

*(On Linux/Mac, `build.sh` does the same thing but produces a native
binary for that OS instead of a Windows `.exe`.)*

If you'd rather run it directly from source without building anything:

```bash
pip install -r requirements.txt
python3 FlashTool.py
```

## 3. Find your serial port name

- **Windows**: open Device Manager and look under "Ports (COM & LPT)"
  for something like "COM5".
- **Linux/Mac**: in a terminal, run `ls /dev/tty*` before and after
  plugging in the ESP32 to see which port appears (e.g.
  `/dev/ttyUSB0` on Linux, `/dev/cu.usbserial-XXXX` on Mac).

## 4. Using the application

Launch `FlashTool.exe` (or `python3 FlashTool.py` from source).

- **Top bar**: pick the serial port (the list refreshes by itself; a
  board you plug in is selected automatically) and click "Connect".
  The chip is identified and scanned right away. "Wiring" shows the
  pin layout. The last entry of the port list, **Demo**, runs the whole
  app on a simulated 4 MB chip, with no hardware attached.
- **Flash chip**: manufacturer, model family, JEDEC ID, size and the
  status registers, with a warning when the block-protect bits are set.
  If the size isn't recognized, type it in "Chip size" (e.g. `4MB`).
- **Memory map**: a compact heat map of the whole chip. Every cell is
  a block of 4 KB sectors; the brighter it is, the fuller it is (more
  bytes different from the erased value `0xFF`). Dark solid cells are
  empty, hollow cells have not been read yet, red cells differ from the
  file after a failed verify. Hover a cell for its address range and
  fill percentage, click it to open the bytes in a hex viewer. The map
  updates live during every operation. "Scan chip" (F5) measures the
  whole chip in a few seconds; "Open file..." shows the map of a dump
  on disk, even without an ESP32 connected.
- **Read**: set start address and length (or "Whole chip") and click
  "Save dump to file...". **Always do this before writing.** With the
  double-check option the dump is compared with checksums computed on
  the chip, so read or transfer errors can't go unnoticed. The SHA-256
  of every dump is written to the log.
- **Write**: choose the file and the start address. With **smart
  erase** (default) a sector is erased only if its content has to
  change, sectors that already match the file are skipped, and data
  around the file inside its first and last sector is preserved.
  "Verify after writing" compares the result with the file; "Verify
  only" compares without writing.
- **Erase**: erase a range (extended to whole 4 KB sectors), or the
  whole chip either with a single command (fastest, cannot be stopped)
  or sector by sector (stoppable, skips sectors that are already blank).
- **Bottom bar**: current operation, progress, speed, time left and
  the **Stop** button (Esc). Stop halts a read, write, verify, scan or
  sector erase at the next safe point; it cannot stop the
  single-command chip erase.
- **Log**: timestamped, colour-coded messages; it can be saved to a
  text file.

## The `dumps/` folder

All flash backups are meant to live in `dumps/`, right next to
`FlashTool.exe`. It ships empty — every dump you make and every file
you write back to the chip is offered from this folder by default, so
your backups stay organized in one place alongside the program.

## Important notes

- **Always make a full backup (dump) before writing** — if the file
  you write is wrong or incomplete, the backup lets you restore the
  original state.
- Writing requires the target sector to be **erased first**: SPI flash
  chips can only flip bits from 1 to 0 during a write; erasing resets
  everything back to 1, allowing a clean new write.
- After connecting, the app switches the serial link to 921600 baud
  (and falls back to 115200 if the USB adapter can't do it). The SPI
  clock is `FLASH_SPI_HZ` (8 MHz) in `flash_tool.ino`; lower it if you
  have long wires or get verify errors.
- The app needs sketch protocol version 3 for the quick scan, the fast
  checksum verify, the dump double-check and the status registers. An
  ESP32 still running the previous sketch (version 2) keeps working
  for everything else, just slower; re-upload `flash_tool.ino` to get
  the new features.
- The firmware addresses up to 16 MB (24-bit). Larger chips are not
  supported yet.
- Settings (port, addresses, options) are saved in `settings.json`
  next to the app. If the app folder is not writable, dumps and
  settings go to `Documents\ESP32_Flash_Tool`.
- If you get timeout errors, first check the wiring (especially that
  MISO/MOSI aren't swapped) and that the chip is powered at 3.3V, not
  5V.
