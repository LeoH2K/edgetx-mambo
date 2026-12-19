# edgetx-mambo

**Unofficial custom branch of EdgeTX 2.12 for the TBS Mambo radio.**
Not affiliated with or endorsed by the EdgeTX project or Team BlackSheep (TBS).
See [NOTICE.md](NOTICE.md).

- **Install it:** <https://LeoH2K.github.io/edgetx-mambo/> has a step-by-step guide and an
  in-browser flasher (Chrome or Edge on a computer; nothing to install).
- **EdgeTX source for the firmware:** <https://github.com/LeoH2K/edgetx/tree/mambo>
  (a fork of [EdgeTX/edgetx](https://github.com/EdgeTX/edgetx)).
- **This repository:** the flasher and SD card tools, the emulator tests, the website,
  and the development notes.

## What works

Tested on a TBS Mambo with its built-in TBS Tracer transmitter, Tracer firmware 6.17
and 6.48 (0x0630):

- EdgeTX 2.12 menus, models, mixer, Lua, SD card, USB.
- The built-in Tracer runs unchanged: the TBS transmitter firmware stays on the radio
  and EdgeTX hosts it, the way TBS's FreedomTX does. The Crossfire/Tracer Lua menus
  work, including bind and the over-the-air receiver update.
- Mixer at 500 Hz for the internal Tracer; 12 channels from new models by default
  (sticks, SA–SF, both pots), receiver output measured at 250 Hz, 100 % link quality.

Not supported: anything other than the TBS Mambo; replacing the TBS bootloader or the
TBS transmitter firmware (both stay as TBS made them).

## How it fits together

| Flash area | What | Who writes it |
|---|---|---|
| 0x08000000–0x0800BFFF | TBS bootloader | never touched |
| 0x0800C000–0x080BFFFF | radio firmware: FreedomTX from TBS, or this EdgeTX | TBS bootloader, PAGE mode |
| 0x080C0000–0x080FFFFF | TBS Tracer transmitter firmware ("XF") | TBS Agent only (MENU mode) |

The EdgeTX side lives in `radio/src/targets/taranis/mambo/` of the fork: `xf_shim.cpp`
runs the TBS transmitter firmware as an EdgeTX task and provides the interface it
expects, `xf_sd.cpp` serves its SD card requests (settings, receiver update files).

## Repository layout

| Path | |
|---|---|
| `docs/` | the website (GitHub Pages): guide, WebHID flasher, receiver-file converter |
| `tools/mambo_fw.py` | command-line flasher (PAGE mode only), `pack`, `check`, `info`, `flash`, `ota` |
| `tools/crsf_sniff.py` | CRSF sniffer for a receiver's output (rate, gaps, channel ranges) |
| `tools/sd/` | optional SD card extras (CRSF monitor Lua tool) |
| `tests/mambo/` | Python + Unicorn emulator tests: EdgeTX code against the real TBS bootloader and transmitter firmware |
| `tests/web/` | Node tests for the web flasher |
| `MAMBO_EDGETX_PORT.md` | development notes: how the radio works and how the port was made |

## Building

The firmware is built from the EdgeTX fork with the standard EdgeTX toolchain
(arm-none-eabi GCC, CMake, Ninja), target `PCB=X7 PCBREV=MAMBO`; `tools/build.ps1` shows the
exact options. `tools/mambo_fw.py pack` wraps `firmware.bin` into the file format the TBS
bootloader accepts.

## Tests

`tests/mambo` runs the compiled EdgeTX code, the TBS bootloader and the TBS transmitter
firmware in an emulator. The TBS images are **not** in this repository: each developer
supplies them from their own radio or from TBS (see `tests/mambo/README.md`); tests that
need a missing image are skipped.

```
python -m pytest tests/mambo -q
node --test "tests/web/*.test.mjs"
```

## Licence

GNU General Public License v2 (see [LICENSE](LICENSE)), like EdgeTX. No warranty.
