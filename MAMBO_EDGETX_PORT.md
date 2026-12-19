# TBS Mambo → EdgeTX port: findings and plan

_Analysis date: 2026-12-03. Sources: `FIRMWARE.BIN` (your radio's stock image), TBS FreedomTX source (`freedomtx/`, branch `2.3-tbs`), EdgeTX `main` @ 19f0bf7adc._

## 1. What the stock firmware actually is

| Fact | Evidence |
|---|---|
| Stock firmware is **FreedomTX 1.3.0**, TBS's GPL fork of OpenTX 2.3, commit `f7c45ebf` (2021-07-22). | `FIRMWARE.TXT`; strings `opentx-mambo-TBS-1.3.0 (f7c45ebf)`, `FreedomTX is a fork of Open…`, build path `TBS/freedom_tx_helper/modules/opentx_tbs/…` |
| The commit `f7c45ebf` is **not** published, but branch `2.3-tbs` (2021-10-06) contains the full Mambo target. | `git cat-file` fails for f7c45ebf; `radio/src/targets/tbs/` has `RADIO_MAMBO` code |
| MCU: **STM32F407, 1 MB flash**, 8 MHz HSE, 128x64 mono LCD on SPI3. | `targets/tbs/CMakeLists.txt`, `hal.h`, linker script |

### Flash layout

```
0x08000000 ─ 0x0800BFFF  TBS crsf_bootloader (closed, 48 KB)   ← inside FIRMWARE.BIN
0x0800C000 ─ 0x080BFFFF  OpenTX/FreedomTX application          ← inside FIRMWARE.BIN (768 KB total)
0x080C0000 ─ 0x080FFFFF  TBS "XF" (Crossfire) firmware, closed  ← NOT in FIRMWARE.BIN, flashed separately
```

## 2. The key architectural problem: the closed XF blob

The Mambo STM32 runs **two programs**. OpenTX starts the closed TBS XF code as an RTOS task
(`RTOS_CREATE_TASK(..., CROSSFIRE_TASK_ADDRESS = 0x080C0020, ...)`) and they talk through a
shared struct at **`0x10000000`** (start of CCM RAM, 1 KB reserved).

**The XF blob reads the hall gimbals.** OpenTX never samples the sticks itself: its ADC DMA starts at
`POT1`, and stick values arrive in `crossfireSharedData.sticks[]`. The XF side also does CRSF routing
(TBS Agent, CRSF "device" menus), the Wi-Fi module link (`ESP_SERIAL`, enable pin PA15; on the Tango 2 this is an ESP-12S / ESP8266 per the FCC photos), power/RF flags
and bootloader hand-off.

### ABI verified against your binary (Ghidra, `re/mambo_xf_decomp.c`)

`CrossfireSharedData` @ 0x10000000, matching `freedomtx` `io/crsf/crossfire.h` on branch `2.3-tbs`:

| Offset | Field | Confirmed in binary |
|---|---|---|
| 0x000 | `rtosApiVersion = 0x103` | `FUN_0804e4a0`: `_DAT_10000000 = 0x103` |
| 0x004 | `uint32_t *trampoline` ([3]=CoWaitForSingleFlag, [4]=CoClearFlag) | same fn writes table ptr to 0x10000004, fills +0xC/+0x10 |
| 0x008 | `uint8_t taskFlag[10]` (CoOS flags XF / CRSF_SD / BOOTLOADER_ICON) | `FUN_08014c00` creates 3 flags, copies 10 bytes to 0x10000008 |
| 0x014 | `volatile uint32_t crsfFlag` | mixer loop tests bit0 of 0x10000014 (CRSF_FLAG_SHOW_BOOTLOADER_ICON) |
| 0x018 | reserved1[16] | |
| 0x058 | `Fifo<uint8_t,256> crsf_tx` (XF → OpenTX) | |
| 0x160 | `Fifo<uint8_t,256> crsf_rx` (OpenTX → XF) | |
| 0x268 | reserved2[64] | |
| 0x368 | `int16_t sticks[4]` | |
| 0x370 | bitfield: `stick_state:5, gim_select:2, mixer_schedule:1` | `FUN_080147e4` polls `DAT_10000370 & 0x80` |
| 0x374 | `int32_t channels[16]` | |

The 1.3.0 build uses **CoOS** (no FreeRTOS markers). TBS's later `2.3-tbs-freeRTOS` branch changed
the ABI (`taskSem[]` semaphores instead of CoOS flags). **The XF version on your radio has to match
the shim EdgeTX provides.** If you update XF through TBS Agent you may get the FreeRTOS ABI.
Check `rtosApiVersion` expectations before flashing.

## 3. Hardware map (from `freedomtx/radio/src/targets/tbs/hal.h`, `RADIO_MAMBO`)

| Function | Pins / peripheral |
|---|---|
| Keys MENU/EXIT/PAGE/ENTER | PD13 / PD14 / PD12 / PD4 |
| Rotary encoder | PA8 / PA10 (EXTI9_5, TIM10) |
| Switches A–D | **analog**: PA6 (IN6), PA7 (IN7), PA5 (IN5), PA3 (IN3) |
| Switches E, F | digital PE5, PE4 |
| Pots 1/2 | PC4 (IN14), PA2 (IN2) |
| Trims | **all trims on one ADC resistor ladder** PC1 (IN11), `HARDWARE_TRIMS` |
| Battery | PB1 (IN9), `ADC_VREF_PREC2 300` |
| Gimbals | **not wired to the app; read by the XF blob → shared memory** |
| Power switch / hold | PB14 (active high) / PB12 |
| Charger state | PD11 (no fault pin) |
| Ext. module | PWR PE2, TX PC6 (TIM8 CH1 / USART6), RX PC7 |
| Telemetry (S.Port) | USART2 PD5/PD6, DIR PB13, TX-inv PB2, RX-inv PB11 |
| AUX serial | USART3 PD8/PD9 |
| LCD (SPI3) | MOSI PB5, CLK PB3, A0 PD0, CS PD1, RST PD3, DMA1 Stream7 |
| Backlight | PD15 TIM4 CH4 |
| SD (SDIO) | detect PC5, DMA2 Stream3 |
| Audio | DAC PA4, TIM6, DMA1 Stream5, mute PE0 |
| Haptic | PB0 |
| USB | PA9 VBUS, PA11/PA12 |
| ESP (Wi-Fi module) | EN PA15, RX DMA1 Stream2 |

PCB revisions V1/V2 exist (`PCBREV_Mambo_V1/V2`, read through `crsfGetHWID()`). Diff the `board.h` branches for any per-rev pin changes.

## 4. Recommended port: EdgeTX + XF shim (keep the TBS blob)

Fully replacing XF needs a dump of 0x080C0000–0x080FFFFF (only possible over SWD), plus
reverse-engineering the gimbal hardware from it. Keeping XF and reproducing its ABI is far less work,
and it keeps the hall gimbals working.

Work items, in EdgeTX (`edgetx/radio/src`):

1. **Target**: add `PCBREV MAMBO` under `PCB X7` in `targets/taranis/CMakeLists.txt` (`STM32F407xG`, 128x64,
   rotary nav). Add the Mambo block to `targets/taranis/hal.h` (EdgeTX LL-style pin macros; hw-defs JSON is
   generated from it).
2. **Linker script**: app at **0x0800C000**, end **≤ 0x080C0000** (720 KB max), and reserve **CCM 0x10000000–0x100003FF**.
   Embed the TBS bootloader (first 0xC000 bytes of `FIRMWARE.BIN`) as `.bootloader`, as FreedomTX does,
   or produce an app-only image if the TBS bootloader flashes only from 0xC000. Verify before flashing.
3. **ADC driver**: custom `etx_hal_adc_driver_t` (pattern: `targets/c14/board.cpp`) that fills sticks from
   `crossfireSharedData.sticks[]` and the rest from ADC1 (pots, analog switches, trim ladder, battery).
4. **Switches**: A–D as `SWITCH_HW_ADC` (EdgeTX supports this); E/F as GPIO.
5. **Trims**: EdgeTX has no analog trim-ladder support. Port `HARDWARE_TRIMS` decoding from FreedomTX
   (`keys_driver.cpp`) into the Mambo keys/trims driver.
6. **XF shim**: port `io/crsf/*` (`crsfInit`, shared FIFOs, `crsfThisDevice`, HWID/serial backup registers)
   and the trampoline/flag API. EdgeTX uses FreeRTOS, so implement `CoWaitForSingleFlag` / `CoClearFlag`
   semantics on FreeRTOS event groups, at ABI 0x103. Start the XF task at 0x080C0020 with its own stack,
   and honor `mixer_schedule` (XF drives mixer timing). Keep the TBS ISR hooks: TIM13 and EXTI15_10
   "crossfire interrupt", DIO trampoline.
7. **LCD**: Mambo's LCD uses an A0 (data/command) pin. Port FreedomTX `lcd_driver_spi.cpp` init sequence
   (contrast cmd 0x81, H/V invert).
8. **Power / charger / backlight / haptic / audio-mute**: small ports from `targets/tbs/board.cpp`,
   `usb_charger_driver.cpp`, `backlight_driver.cpp`.
9. **Simulator + Companion**: add the radio to the simulator first. The UI and inputs can be exercised
   there before any hardware flash.

## 5. Safety: do this before flashing anything

- **Get SWD access** (ST-Link to the Mambo's SWD pads) and back up **all 1 MB of flash plus option bytes**.
  This is your only guaranteed recovery path, and it captures the XF blob for analysis.
- Note the XF version shown in TBS Agent. Don't update XF while running the port.
- First hardware test: a minimal EdgeTX build that only initializes LCD + keys, with the XF task
  start compiled out, flashed over SWD (not the TBS bootloader).

## 5a. Full-flash dump: what to look for and how

**No FCC filing exists for the Mambo.** TBS (grantee code `QOS`) has 13 grants, none for the Mambo.
(Correction: the Mambo *does* have built-in RF. The XF blob is the **TBS Tracer Mambo TX** firmware; see 5c.) The closest reference is the **Tango 2 (`QOS-TANGO2`)**: same `targets/tbs` code, same
bootloader/XF split. Its internal photos are in `re/fcc_tango2/` (`img07.jpg` = main board back,
`img08/10.jpg` = front, `img14.jpg` = MCU close-up).

From the Tango 2 photos:
- MCU is **STM32F407VGT6** (LQFP100, 1 MB). The Mambo's 1 MB layout implies the same part.
- The back of the board has many `TPxx` test pads. One bottom-right cluster is labeled **3V3 / GND / RST**,
  which is the usual neighborhood for SWDIO/SWCLK. The scan is too low-res to read the rest.
- There's a labeled 3-pin header near the board center (text unreadable at this resolution).
- Schematics and block diagram are confidential (not published).

**On the Mambo board, find these MCU pins (LQFP100):**

| Signal | MCU pin | Notes |
|---|---|---|
| SWDIO | PA13, pin 72 | not used by FreedomTX, so SWD stays live |
| SWCLK | PA14, pin 76 | not used by FreedomTX |
| NRST | pin 14 | usually goes to a pad or the reset cap |
| BOOT0 | pin 94 | normally pulled to GND by a resistor; high at power-up = ST ROM DFU |
| VDD 3V3 / GND | many | use as target VREF only, don't power the board from the probe |

Look for a cluster of 4–6 test pads or an unpopulated 1.27/2.54 mm header labeled SWD, DIO/CLK, 3V3, GND, RST.
Confirm with a multimeter (continuity, power off) from each pad to pins 72/76/14.

**Read-protection risk:** neither the bootloader nor the app contains the option-byte unlock keys
(`0x08192A3B`/`0x4C5D6E7F`), so software never changes RDP. TBS may still have set RDP at the factory.
**Read option bytes first.** RDP = 0xAA means readable. Any other value (level 1) blocks flash reads over
SWD and DFU. Do **not** clear it: going from level 1 to level 0 mass-erases the chip, XF blob included.

**Measured 2026-12-04 (ST-Link V2 clone, STM32CubeProgrammer 2.24, SWD hot-plug, 480 kHz):**
- The probe sees an STM32F405/407 (device ID 0x413, rev Y), but only with the radio's own battery in.
- **RDP = 0x55, i.e. level 1.** Write protection is off on every sector, BOR is level 2, and the watchdog is software-started.
- **So SWD (and ST ROM DFU) can neither read nor program flash.** Routes 1 and 2 below are closed.
- **Never regress RDP.** Going to level 0 would erase the TBS bootloader, XF and the per-radio XF settings area.
- After any SWD connection, unplug the probe and remove the battery, so a power-on reset clears the debug lock on flash.
- Code that runs from flash can still read the whole flash, and the TBS bootloader can still program the app window.
- The remaining backup route is therefore an image flashed through the TBS bootloader in PAGE mode that dumps
  0x08000000–0x080FFFFF itself, to the SD card or to UART3.

**Dump routes:**
1. **SWD (preferred):** ST-Link → GND, SWDIO, SWCLK, NRST (+3V3 sense). Radio powered from its own battery.
   Read option bytes, then 0x08000000–0x080FFFFF (1 MB). Also save OTP 0x1FFF7800 (528 B) and option bytes 0x1FFFC000.
2. **ST ROM DFU (no SWD needed):** tie BOOT0 (pin 94) to 3V3 through ~10 kΩ at power-up; the radio's USB-C
   (PA11/PA12) then enumerates as `STM32 BOOTLOADER` (0483:df11), and `dfu-util -U` reads flash.
   Catch: the ROM loader won't drive the power-hold pin PB12, so keep USB plugged in or hold the power button.
3. The TBS bootloader can't dump flash. See 5b.

## 5b. TBS bootloader (0x08000000–0x0800BFFF), decompiled (`re/bootloader_decomp.c`)

- Over USB it shows up as HID **VID 04D8 / PID F94C, "TBS Mambo"** (descriptor @0x080050AC; confirmed on the
  connected radio 2026-12-04). It carries CRSF frames (sync 0xC8, CRC8 poly 0xD5; frame types 0x28 ping, 0x29 device info,
  0x38 firmware update).
- **The key held at power-up picks the target** (`FUN_08002548`, GPIOD IDR):
  - **PAGE (PD12)** → CRSF addr **0xEA** (radio), writes **0x0800C000–0x080BFFFF** (FreedomTX app).
  - **MENU (PD13)** → CRSF addr **0xEE** (TX module), writes **0x080C0000–0x080FFFFF** (**closed XF firmware**).
  - The app can also request a target through RTC backup registers (`boardReboot2bootloader`). Device-ID table @0x08007F00:
    HW IDs 0x41001 (radio) / 0xB1001 (XF).
- **Update state machine** (`FUN_08000abc`): erase every sector in the window (with % progress) →
  receive data in 0x1800 chunks and program it in 512-byte blocks, refusing anything past the window end → compare CRC → success/fail
  reply. **No state or frame type reads flash back**, so this is a write-only path. No signature check was seen, only CRC.
- **Recovery:** a PAGE-mode flash never touches the bootloader or the XF region, and the app window is sector-aligned
  (sectors 3–9). A bad EdgeTX build can be recovered by holding PAGE + USB and re-flashing FreedomTX with TBS Agent.
  So EdgeTX images must start at 0x0800C000, fit below 0x080C0000, and must **never** include or overwrite the bootloader sectors.
- **Erasing only starts on a host command** (`FUN_08000828`, frame handler recovered from a gap Ghidra missed; `re/bl_gap.c`):
  the update state @0x2000027C goes to 1 (erase) only when the PC sends CRSF frame **0x38 sub-command 0x01** with a HW ID
  matching the selected target (top 24 bits). Otherwise it goes to 8 (rejected). Sub-command 0x03 = data chunk, 0x04 = finish.
  Ping 0x28 just returns device info. Entering PAGE/MENU mode and enumerating is harmless.
- Received bytes go through CRC and are programmed directly (`FUN_0800064c` → `FUN_080005c8`), with **no decryption step**.
  An XF update image sent by TBS Agent is therefore the plain flash contents. If Agent keeps a copy on disk (possibly encrypted
  at rest), that could be a source of the XF blob that doesn't need SWD.
- **Never flash in MENU mode** unless you mean to replace XF. That erases the closed blob, and there's no backup yet.

Read the flash twice and compare hashes. The first 768 KB should match `FIRMWARE.BIN` if FreedomTX hasn't been updated since.

## Updates pulled (2026-12-18)

**EdgeTX.** Fetched `origin`. v2.12.6 (our base) is still the newest stable tag; new are v3.0.0-rc2 (2026-12-18) and
5 fixes on the `2.12` branch. Merged `origin/2.12` into `tbs-mambo` (merge commit 279144eb9d, no conflicts): mixer
flight-mode settle at startup (#8168, touches `mixer_task.cpp` / `edgetx.cpp`), PXX1 S.Port polls (#8203), Lua
sportTelemetryPush to PXX2 (#8210), CN/TW fonts, CMake 4.4 build fix. Our 5 uncommitted files are untouched.
Tests unchanged after the merge: standard 212 passed / 18 skipped, diag 230 passed. Diag image:
`build/mambo/edgetx_mambo_diag11.bin`, CRC 0xBB14BA49 (not flashed). 3.0 restructures the targets (`hal.h`,
`hw_defs` pot/switch tables), so moving the Mambo port to 3.0 is a separate port.

**TBS firmware server** (`firmware.blacksheep.com.sg`, the lists Agent requests; saved in `re/agent_fw_2026-12-18/`,
each download's md5 matches the server's `signature`):
- **No bootloader file is published.** The list's `bootloader` field (3.06 / 3.08 / 0.00) is the bootloader version
  Agent uses to pick the checksum (`isUseLegacyChecksum`), not a download. Agent's "3-updating-bootloader" step is
  for old-HID devices: it flashes a fixed firmware version (`FORCE_OLD_HID_BOOT_LOADER_TARGET_VERSION`), and none of
  the 7 FreedomTX Mambo files carries a bootloader (no `TBS BOOTLOADER` / `crsf_bootloader` string; all start at
  0x0800C000). The only bootloader copy we have is the first 0xC000 of `FIRMWARE.BIN` (md5 3e6648e0...). We never
  write sectors 0-2 anyway.
- FreedomTX Mambo (0x0410xx): 0x011D, 0x011E (public, 2022-01-10, **= the app in our stock `FIRMWARE.BIN`**), 0x011F,
  0x0121, 0x0122, 0x0123, 0x0128 (beta, 2026-07-09, 408,064 B).
- Tracer Mambo TX = XF (0x0B10xx): newest **0x0630** (public, 2026-07-01, "fix channel mapping for CRSFv3 on RX
  side"), 124,936 B, ends 0x080DE808 (6.17 ended 0x080DE000). Same SP/reset (0x20020000 / 0x080C0021), 0x103 literal x2
  (rtosApiVersion), CCM refs 14 (6.17: 10). Our re-download of 0x0611 is byte-identical to the XF on the radio.
  Moving to 0x0630 means redoing the XF analysis the shim and tests rely on (timing, `0x2001B4A1` live flag,
  `0x20016000`, CH9-12 alternation); not done.
- Tracer Nano RX (0x0B60xx): newest 0x0630 (same date and note). Flashed to the receiver by Agent, not the radio.
- **mitmproxy capture of Agent 4.5.4** (`build/agent-capture.flow`, 22:02-22:04, no update clicked): Agent only
  talks to `agent.blacksheep.com.sg` (its own updater: `update/latest.yml`, then a differential download of
  "TBS Agent Setup 4.5.5.exe", released 2026-12-15), `api.agent.blacksheep.com.sg` (`/ping` every 30 s,
  `POST /v4/devices` with hardwareId / firmwareId / serialNumber / CRSF address of each device it sees) and
  `firmware.blacksheep.com.sg` (`/json/<agentId>?id=0x000B10xx`, byte-identical to the list above). No other host,
  no bootloader download. Devices it reported: 0x38001 = `CLOUD_MAMBO` (the radio's WiFi module, firmwareId 0x129,
  CRSF address 0x12) and 0xB1001 = Tracer Mambo TX (firmwareId 0, address 0xEE). Every 5 s it also tries WiFi
  discovery (`tbs-wifi.local`, 192.168.4.1), which fails. Cloud Mambo firmware list: 0x0201, 0x0202, 0x0205
  (2021-11-09, newest), saved as `list_0x000380xx.json`.

## Tracer TX 0x0630 (6.48) on the radio (2026-12-18)

The user flashed Tracer TX 0x0630 (`0x000B10xx_0x0630.bin`, Agent). EdgeTX (diag10) boots, XF starts and answers
pings ("Mambo Tracer", "Mambo Wifi"), but the receiver never appears (6.17 boots: Nano RX 0xEC device info over RF).
Analysis: Ghidra 12.2 headless decompiles `re/xf_0611_decomp.c` / `re/xf_0630_decomp.c`, function map
`re/xf_0611_to_0630_map.json`, shared-block diff `re/xf_0630_shared_diff.md`.

- **Shared-block ABI unchanged**: 0x103 check, pointer at 0x2001507C, trampoline indices 0/1/5 written, 3/4 read,
  task flags 0-2, crsfFlag bits, FIFO layout, sticks/0x370 bits, channels at 0x374.
- **Cause found: new SD request 0x08 LIST** (FreedomTX 1.40+: `num16 size32 name[]`, 0x09 READ_FILE_CONTENT is not
  implemented there either). When another device (the Mambo WiFi module 0x12) asks XF for a listing, XF 0x0630
  (0x080CBA98 -> 0x080C6A10) asks the radio and **repeats the request until the radio answers**. Our `xf_sd.cpp`
  answered only 1..7, so XF spun in that loop: the 0x0630 boots' hottest XF PCs are that loop's memset/send
  (0x080D7428.., 0x080C6610, 0x080C5BE6).
- **Fix (diag11)**: `xf_sd.cpp` serves LIST like FreedomTX 1.41 (count with num 0, n-th entry with num n, below
  /CROSSFIRE only, always answered, also without the card), and only frames addressed to 0xEA are requests (0x0630
  sends sub 7..9 as replies to other devices). Tests: `test_xf_sd.py` LIST tests incl. layout checked against XF
  0x0630's own packer/unpacker.
- Other 0x0630 changes: no HAL_Init / SystemClock_Config / SysTick (SystemCoreClock fixed at 168 MHz: EdgeTX's clock
  must already be right, it is); 16 channels sent, scale `ssat16(v<<5)`; channels 1-8 set the live flag (6.17: 5-8);
  crsf_tx push waits for room for 0x38 and 0x3A sub < 10 frames; receiver OTA image looked up as
  `/CROSSFIRE/OTA/B60_0630.bin` ("Update RX %s to V%d.%02d?", "Missing file. Reload TX FW").
- **Receiver OTA file** (diag11 on the radio: bind showed "Missing file. Reload TX FW", XF had OPENed an empty
  `B60_0630.bin`). The card copy is the TBS download re-framed: header[11] | crc8(header) | content | crc8(content)
  (XF FUN_080C49D4 reads the 12-byte header; the FreedomTX+Agent `B60_0611.bin` matches the download byte for byte
  this way). `tools/mambo_fw.py ota FILE --sd E:\` writes it; tests in `test_flasher.py`. B60_0630.bin (213,005 B)
  written to the card 2026-12-18.
- Tests are XF-version-aware (`MAMBO_XF=re/agent_fw/tracer_mambo_tx_fw0630.bin`, `emu.XF_VERSIONS`). diag build:
  6.17 246 passed / 1 skipped, 0x0630 242 passed / 5 skipped (clock tests).
- Images: `build/mambo/edgetx_mambo_diag11.bin` CRC 0xA27FE22C, standard `edgetx_mambo.bin` CRC 0x96111810.

## 5c. What XF really is, and getting it from TBS Agent (Agent 4.5.4, `app.asar` analyzed statically)

- Agent's `HARDWARE_IDS` table: **0x41001 = `FREEDOMTX_MAMBO_REV1`**, **0xB1001 = `TRACER_MAMBO_TX_V1`** (0xB1002 = V2).
  These are exactly the two IDs in the bootloader's table @0x08007F00. **So the closed XF region holds the internal TBS Tracer
  2.4 GHz transmitter firmware**, which also reads the gimbals. EdgeTX *must* keep and run it, or the radio has no RF link.
  This strongly favors the "keep XF + shim" plan in section 4.
- Agent calls FreedomTX the "handset" firmware and Tracer/XF the "radio" firmware.
- Firmware list: `GET https://firmware.blacksheep.com.sg/json/<agentId>?agentId=<agentId>`. The JSON entries hold
  tag, masked hardwareid (`0x000B10xx`), firmwareid, filename, publishDate, releaseNote. Server file names follow
  `<0xHHHHHHxx>_<0xMMNN><ext>`.
- **Firmware file format** (`checkFirmwareFile`): byte 0 type, bytes 1–4 hardware ID (checked with mask 0xFFFFFF00),
  bytes 7–10 content length N, bytes 11..11+N **content**, then a checksum byte (file length = 12 + N).
  The content is sent unchanged (**no decryption anywhere in Agent**), and the bootloader programs it directly. So a
  `0x000B10xx` file's content is the plain image for 0x080C0000.
- **Confirmed against both cached files (2026-12-04):**
  - all fields are big-endian;
  - bytes 5–6 are the firmware version (`06 11` = 6.17);
  - the last byte is **CRC8, poly 0xD5, init 0, over every byte before it**.
  - Example header: `00 | 00 0B 10 00 | 06 11 | 00 01 E0 00`.
- Agent pre-caches firmware through its service worker (`PRECACHE_FIRMWARE`, prefix = firmware origin), so files land
  in `%APPDATA%\@tbs\agent\Service Worker\CacheStorage\` after Agent runs online (possibly only when signed in).
  It also supports "Import from local files".

## 5d. XF image obtained (2026-12-04, Agent update to Tracer 6.17), no SWD needed

- Source: Agent's HTTP cache, `%APPDATA%\@tbs\agent\Cache\Cache_Data\f_000001` (copied read-only).
- `re/agent_fw/tracer_mambo_tx_fw0611.bin`: header type 0, hwid 0x0B1000 (TRACER_MAMBO_TX), fwid 0x0611 (= **v6.17**),
  content length 122,880 bytes (0x1E000), checksum OK. Loads at **0x080C0000–0x080DDFFF**.
  - Vector words: SP 0x20020000, reset 0x080C0021, matching `CROSSFIRE_TASK_ADDRESS` 0x080C0020 (Thumb bit set).
  - Literal pool refs: shared memory 0x10000000 ×10, the value 0x103 (rtosApiVersion) ×2, SPI2 ×9, UART4 ×3,
    USART1 ×1, USART3 ×1, TIM13 ×3, GPIOE ×12, GPIOC ×6, FLASH ×9. **No ADC1/2/3 literals**, so the gimbals are
    probably read over SPI2 (Hall gimbals / external ADC) rather than the STM32 ADC. To confirm in Ghidra (base 0x080C0000).
  - Strings: "Mambo Tracer", "wifi tx", "wifi rx", "Firmware:", "Bootloader:", "MAVLink mode", "Region", "Frequency".
- `re/agent_fw/tracer_nano_rx_fw0611_scrambled.bin`: the second file Agent downloaded (hwid 0x0B6000, Agent name
  TRACER_NANO_RX, 202,752-byte content, not plain ARM code). It is most likely the "Subsystems (1/1)" step Agent runs
  after "Radio". It does not go to the STM32's XF window.
- Still missing: 0x080DE000–0x080FFFFF (the end of the XF window). It likely holds per-radio Tracer settings
  (binding, region, calibration). Only an SWD dump captures it, along with the bootloader, option bytes and the
  FreedomTX EEPROM/settings.
- To do: confirm XF 6.17 still checks `rtosApiVersion == 0x103` and find where it writes `sticks` (0x10000368).
  Check that Agent did not also change FreedomTX (it would download a `0x000410xx` file; none was in the cache).

## 5e. EdgeTX Mambo target: build status (2026-12-04)

**It builds, but has not been run on hardware yet.** Build with:

```powershell
& '.\tools\build.ps1' -PcbRev MAMBO          # -> build\mambo\firmware.bin / .elf / .map
```

Image check (from `firmware.elf`):

| Item | Value | Limit |
|---|---|---|
| Vectors / start | 0x0800C000 | must be 0x0800C000 |
| Code end | 0x0807F550 (≈461 KB) | < 0x080C0000 (720 KB) |
| Main SRAM used by EdgeTX | 0x20000000–0x20014FFF (heap ends at 0x20015000) | XF owns 0x20015000+ |
| CCM used by EdgeTX | from 0x10000400 | 0x10000000–0x100003FF is the shared block |

Only `.bss` is zeroed at startup, so the shared block is never cleared by the startup code; `xfInit()` initialises it.
The vector table entries for SysTick, EXTI15_10, TIM8_UP_TIM13 and DMA1_Stream2 point at the shim's handlers.

**Files added / changed** (all in `edgetx/radio/src`):

- `targets/taranis/mambo/hal_mambo.h`: pin map (included from `targets/taranis/hal.h` for `RADIO_MAMBO`).
- `targets/taranis/mambo/xf_shim.{h,cpp}`:
  - shared block (ABI 0x103, `static_assert`ed offsets);
  - CoOS `CoWaitForSingleFlag` / `CoClearFlag` emulated on FreeRTOS task notifications (manual-reset flags);
  - XF task at 0x080C0020, top FreeRTOS priority;
  - IRQ forwarding to XF;
  - SysTick guard;
  - `XFSharedSerialDriver`: CRSF over the shared FIFOs, channels copied to `channels[16]`. Frames to XF are queued
    whole (all or nothing), never interleaved with SD replies;
  - "XF SD" task (priority 2, 3 KB stack in CCM): woken whenever XF queues bytes in `crsf_tx` (or every 2 ticks), it
    splits the stream into frames, serves SD requests (`xf_sd.cpp`) and passes everything else to EdgeTX telemetry
    unchanged and in order;
  - RF on/off, `xfSaveSettings()` (EEPROM_SAVE handshake), power-off handshake, backup SRAM helpers (BKPSRAM clock
    and backup regulator are enabled in `xfInit`, since XF keeps its live settings there);
  - XF "bootloader icon" request handler: save, then reset.
- `targets/taranis/mambo/xf_sd.cpp`: remote SD card service for XF (see "XF remote SD" below).
- Start/stop order (`edgetx.cpp`, `tasks.cpp`), as in FreedomTX: XF is started from `edgeTxInit()` **after** the SD card
  is mounted (so XF can read `/CROSSFIRE/EEPROM.bin` at boot), and the first mixer run waits up to 1 s for XF's first
  gimbal values (`sticks[]` start at -32768 = "not published" and are not copied until XF writes them). At shutdown
  `xfSaveSettings()` runs before `edgeTxClose()` unmounts the card; `boardOff()` then only does the RF-off step.
- `targets/taranis/mambo/mambo_inputs.cpp`: analog trim ladder on RAW1 (PC1), ported from FreedomTX.
- `targets/common/arm/stm32/f4/system_clock.c`: 8 MHz HSE uses **PLLM=4, PLLN=168** (see below). Note that the
  EdgeTX *application* never runs this function. Only an EdgeTX bootloader does (`Reset_Handler`, `#if defined(BOOT)`).
  On the Mambo the clock comes from the TBS bootloader. The change only matters if an EdgeTX bootloader is ever built for it.
- `boards/generic_stm32/linker/stm32f40x_mambo/layout.ld`, `targets/taranis/CMakeLists.txt` (`PCBREV MAMBO`),
  `FreeRTOSConfig.h`, `tasks.cpp`, `targets/taranis/board.cpp`, `boards/generic_stm32/{analog_inputs,module_ports}.cpp`,
  `stm32_pulse_driver.cpp`, `pwr_driver.cpp`, `lcd_driver_spi.cpp`, `board.h`, `util/hw_defs/*`.

**XF constraints found in the XF 6.17 disassembly:**

- **Clock must match exactly.** XF's `HAL_RCC_OscConfig` (0x080D5FFC) runs while the PLL is already the system clock.
  It compares the PLLCFGR source and M/N/P/Q fields with its own values (HSE, M=4, N=168, P=2, Q=7) and fails on any
  difference; XF then executes `cpsid i`. EdgeTX's usual 8 MHz setting (M=8, N=336) gives the same 168 MHz but would
  trip this check. APB1/4 and APB2/2 also match.
  **Emulation shows that the TBS bootloader itself programs exactly this** (PLLCFGR 0x07402A04, CFGR 0x940A). It also
  enables the FPU, stops SysTick and leaves no IRQ enabled before it jumps to 0x0800C000. EdgeTX's app inherits that
  clock (`SystemCoreClockUpdate` → 168 MHz), and XF's own `SystemClock_Config` accepts it (`tests/mambo/test_boot.py`,
  `test_xf_clock.py`).
- **XF reprograms SysTick.** `HAL_Init` and `HAL_RCC_ClockConfig` call `HAL_InitTick`, which sets SysTick priority 0 and
  a reload taken from XF's own clock variable. `SysTick_Handler` in the shim notices this, restores priority 15 and the
  1 ms reload, re-pends the tick, and only then calls FreeRTOS. The flag-wait trampoline also checks it.
- XF's `HAL_GetTick` reads a hardware timer's CNT / 42000, not SysTick. XF's HAL timeouts therefore keep working.
- XF's entry (0x080C0020): `ldr sp,=0x20020000`, `cpsid i`, copy `.data`, zero `.bss`, run C++ ctors, `cpsie i`, `main`.
  It never writes `SCB->VTOR`.
- XF enables only IRQ40 (EXTI15_10, priority 13), IRQ44 (TIM8_UP_TIM13, priority 14) and IRQ13 (DMA1_Stream2). All three
  sit at or below FreeRTOS's syscall priority (5), so the shim may call `...FromISR` in them.

**Open items, to check on hardware:**

- **XF remote SD: implemented** (`xf_sd.cpp`, 2026-12-04). Port of FreedomTX `crsfRemoteRelatedHandler`
  (`io/crsf/crossfire.cpp` 324–605).
  - XF sends CRSF frames of type **0x3A** (OPENTX_RELATED): OPEN, CLOSE, READ, WRITE, WRITE_ACK, ERASE, MOUNT_STATUS
    (path 53 bytes, payload 44 bytes per chunk, big-endian fields). The radio does the FatFS call, replies into
    `crsf_rx` (source address 0xEA) and sets task flag **1** (`CRSF_SD_TASK_FLAG`) after every request. XF polls that
    flag with a 1-tick timeout and loops until each file operation completes.
  - **XF settings:** live copy in backup SRAM (two 0x260-byte banks at 0x40024040 / 0x400242A0); the copy that
    survives power loss and XF updates is **`/CROSSFIRE/EEPROM.bin`** (0x258 data + 4 check bytes = 604 B; string at
    0x080D7607 in XF 6.17). Receiver OTA images: `/CROSSFIRE/OTA/%03X_%04X.bin`.
  - Hardening over FreedomTX: only paths below `/CROSSFIRE/` (any case) are served, no `..`, `:` or `\`; frame and
    field lengths are checked; nothing is served while the card is unmounted or exported over USB (MOUNT_STATUS then
    answers 0); every write is `f_sync`ed, since the radio can be switched off before XF closes the file.
  - Verified in the emulator against XF's own packer (0x080CAC8E) and reply unpacker (0x080CACE4):
    `tests/mambo/test_xf_sd.py`.
  - The user's SD backup (`sdcardBK/`, 2026-12-04) has `CROSSFIRE/EEPROM.bin` (604 B) and `CROSSFIRE/OTA/B60_0611.bin`;
    copy the `CROSSFIRE/` folder to the EdgeTX SD card. TBS's own SD notice says to keep that file.
  - To check on hardware: XF boots with the saved region/bind settings; a change in the XF menu (via the CRSF Lua
    script) is still there after a power cycle; `EEPROM.bin` keeps its 604 B size.
- **Not implemented:**
  - the TBS Agent USB link (FreedomTX `agentHandler`);
  - honouring `mixer_schedule`: the bit is cleared, and EdgeTX runs the mixer from its own timer
    (2 ms with the internal Tracer, see "Mixer rate" below).
- **Not checked:**
  - stick, pot and encoder directions;
  - which pot each ADC input is;
  - telemetry polarity pins (PB2, PB11);
  - LCD contrast default.
- **Stick scale (fixed 2026-12-04, after diag3):** XF's `sticks[]` are signed and centred on 0, not 0..2047. FreedomTX's `anaIn()` passes them through and calibrates around them; the user's FreedomTX calibration (`sdcardBK/RADIO/radio.bin`: `otx` header, size, then version, variant, `calib[]`) has mid 0 and spans of 3969/3919, 4524/3323, 3831/3990, 3869/3956 for the four sticks. The first shim doubled the value and clamped at 0, so every stick only reached the top-right quadrant. `xfSticksToAdc` now maps +-4608 (`XF_STICK_FULL_SCALE`) onto 0..4095 with the centre at 2048. Recalibrate after flashing.
- **Lua CRSF tools (2026-12-05, open):** with Internal RF = CRSF, the ExpressLRS script (r18) never gets a device-info (0x29) answer: its title stays at the placeholder "Lua r18 Internal TX...". TBS Agent Lite 0.90 from the FreedomTX SD card cannot run at all: it ships only Lua 5.2 bytecode (`LuaR`), EdgeTX is Lua 5.3 (`TBSAgentLite.lua:8 attempt to call a nil value`, `loadScript` returns nil). `edgetx_mambo_diag5.bin` (CRC 0x77927067) logs the CRSF frames: `>` to XF (`>!` = crsf_rx full), `<` from XF, first 40 extended frames each way in hex, and a `crsf >in/ext!drop <out/ext i<idle cb> g<parsed> b<bad>` heartbeat line. Lua pushes go to the internal module whenever it is CRSF; to reach an external ELRS module with a Lua script, Internal RF must be OFF.
- **Lua CRSF tools, diag5 result (2026-12-05):** XF answers every ping within ~1 ms (device info "Mambo Tracer" from 0xEE, "Mambo Wifi" from 0x12), but EdgeTX parsed 16 of ~430 frames. Its CRSF parser (`crossfireProcessFrame`) drops a chunk that does not begin with a frame header, and the shim's `copyRxBuffer` cut frames at any byte count. EdgeTX never saw device info, so it kept pinging every mixer cycle (500 Hz once the Tracer runs), which flooded the 256-byte telemetry buffer. Fixed: frames go into the buffer whole or not at all (`XfFifo::write`), `copyRxBuffer` hands out whole frames only, and the idle callback repeats while frames wait. `edgetx_mambo_diag6.bin`. The 500 Hz mixer rate seen with the Tracer is EdgeTX's own setting (see "Mixer rate" below); the mixer stayed at 250 Hz with the JR module selected.
- **Lua CRSF tools, diag6 result (2026-12-05):** the whole-frame fix worked (EdgeTX's module query completed after 3 frames, no parse errors), but 10 s after the module started EdgeTX stopped reading for good: the idle callback kept firing (500/s, buffer never empty) while the parsed-frame count stood still and XF kept answering every Lua ping. Cause: the shim called EdgeTX's idle handler from the XF SD task with interrupts on. That handler (`telemetryFrameTrigger_ISR` -> `async_call_isr`) queues `_poll_frame` on the timer task and *then* sets `_poll_frame_queued`; the timer task has the SD task's priority, so it can run `_poll_frame` (which clears the mark) between the two steps. The mark is then set with nothing queued and nothing ever clears it. Fixed in `xfNotifyEdgeTx()`: the handler is called inside a critical section, as from an interrupt. `edgetx_mambo_diag7.bin` (CRC 0x2888383A), standard image CRC 0x73480CB7. Heartbeat line is now `rx i<idle cb> c<copyRxBuffer calls> g<parsed> b<bad> f<dropped>`. Tests: `test_edgetx_keeps_reading_when_the_timer_task_is_quick`, `test_idle_callback_runs_with_interrupts_masked`. `tools/sd/SCRIPTS/TOOLS/crsfmon.lua` (Tools: "CRSF Monitor") pings once a second, shows the devices and frames a Lua script receives, and appends them to `/LOGS/crsfmon.txt`. Note: black and white radios have no Lua `table` library.
- **diag7 result (2026-12-05): internal Tracer works.** CRSF Monitor got both device-info answers for every ping (`build/mambo/crsfmon-8.txt`), the ELRS script and TBS Agent read and wrote parameters (0x2C / 0x2D frames in `BOOTLOG-8-new.TXT`), no stall.
- **External module bay (2026-12-05, fix not yet tested on the radio):** with External RF = CRSF (Internal off) the monitor got nothing from the ELRS module. The S.Port pin's polarity control lines PB.02 (TX) and PB.11 (RX) were never driven (a TODO in `hal_mambo.h`). FreedomTX (`targets/tbs/telemetry_driver.cpp`, `telemetryInitDirPin()`) sets both high at every port init and never changes them; CRSF to an external module goes out through `sportSendBuffer()` on USART2 (PD5/PD6, DIR PB13), not through USART6. Now defined as `TELEMETRY_TX_REV_GPIO` / `TELEMETRY_RX_REV_GPIO`: EdgeTX's `_sport_set_inverted()` drives them high for normal polarity (CRSF, S.Port) and low for `ETX_Pol_Inverted` protocols. `edgetx_mambo_diag8.bin` (CRC 0x277E0AE0), standard image CRC 0x56937BD4. New heartbeat line while the bay is powered: `ext d<PB13> inv<PB2><PB11> ue<USART2 enabled> brr<USART2 BRR>`. Test: `test_sport_polarity_pins_driven_high_like_freedomtx`.
- **External module bay, diag8 result (2026-12-05):** the user reports the ELRS module in the bay works.
- **Mixer rate (2026-12-05).**
  - Internal Tracer: the mixer already runs at about 497 Hz (`BOOTLOG-8-new.TXT`, 178 s). The 2 ms period is
    EdgeTX's table value for the internal module's "baud rate" setting (`CROSSFIRE_FRAME_PERIODS`, default
    index 2 = 921k), not something XF asked for: XF sent no timing frame (0x3A / 0x10) in any log. About 3
    cycles a second are skipped (500 expected).
  - External: 4 ms at the default 400k baud until the module sends timing frames; EdgeTX then follows the
    module's packet rate (`crossfireSetupMixerScheduler`). Not yet read from a log.
  - CPU at 500 Hz (1 kHz tick samples, same log): XF about 50 % (it is the top-priority task and calls its
    flag wait about 16500 times a second), mixer 10-15 %, menus 5-8 %, idle 25-35 %.
  - FreedomTX triggers its mixer when XF sets `mixer_schedule` (`tasks.cpp` 371-374); the shim only clears
    the bit.
  - `edgetx_mambo_diag9.bin` measures, changes no timing: `mix p<period us> n<runs> avg<us> max<us>` per
    heartbeat, and `sch n<XF requests> min<gap us> max<gap us>`. The bit is now cleared (interrupts masked)
    where XF waits, so each request is seen; the standard build still clears it in the 10 ms timer, now
    also with interrupts masked. Tests: `test_boot_diag.py` (2 new).
  - **Decision (user, 2026-12-05): 500 Hz is the maximum.** `mixer_scheduler.h` sets `MIN_REFRESH_RATE` and
    the USB joystick period to 2000 us for `MAMBO_XF` (EdgeTX's usual values: 850 us and 1000 us), so a
    module asking for more (ELRS at 1000 Hz) gets 500 Hz. Tests: `tests/mambo/test_mixer_rate.py`. In both
    builds, including diag9; not yet run on the radio.
  - **diag9 result (2026-12-05, `build/mambo/BOOTLOG-9-new.TXT` from line 904, 211 s, external ELRS module
    only, Internal RF off):**
    - XF sets `mixer_schedule` 250 times a second (gaps from 3.8 ms), from 4.6 s after power-on and also
      with Internal RF off. About once a second there is a gap of 12-26 ms (3 requests fewer than 4 ms
      spacing gives); the diag task runs at XF's priority and writes its lines once a second, so this may
      be the measurement itself.
    - One mixer run: average 0.33-0.54 ms, longest usually 0.6-0.9 ms. Every 15-20 s one run takes about
      12 ms (cause not found; the time includes waiting for the mixer lock).
    - External at 400k baud (BRR 105): period 4000 us, 249-250 runs/s; one sample showed 4144 us, so the
      module's timing frames arrive and are followed. The user then changed the baud rate (BRR 22 = 1.87M,
      then BRR 45 = 921k); the last 10 s ran at 2000 us (4796 runs) and CRSF errors went from 6 to 30 in
      those 10 s. The log ends there: too short to say whether 921k / 500 Hz is clean.
    - CPU with the external module at 250 Hz: XF 36-49 %, idle 42-57 %, mixer 2-10 %, menus 2-4 %.
    - The internal Tracer was not run in this boot.
  - Note: `mambo_fw.py`'s crc32 is the bootloader's own CRC, which only reflects the bytes after the last
    run of 32 one-bits; two different images can show the same value (the standard image did).
- **Receiver sends no channels (2026-12-05, found with `tools/crsf_sniff.py` on the Tracer receiver's CRSF
  output).** With diag9 and the EdgeTX default model the link was up (LQ 100 %, link statistics about 5 a second)
  but the receiver sent no RC channel frames.
  - Cause in XF 6.17 (checked in the disassembly, 2026-12-06): `0x080C7630` scales shared `channels[0..11]`
    (`value * 5 / 4 + 3750`) and sets a byte at `0x2001B4A1` once any of channels 5-8 is not exactly 3750. Nothing
    clears it. `0x080C77EC` returns it; its inverse goes into bit 6 of a status byte in a packet built at
    `0x080D29D2`, and `0x080D26EC` ignores its 3-position switch channel until it is set. The packer for the RC
    payload (`0x080C77F8`) does not look at it. That the receiver holds its channel output back on that bit is an
    inference: the receiver firmware is scrambled.
  - FreedomTX never meets this: its default model mixes the switches to channels 5 and up
    (`applyDefaultTemplate`, `RADIO_FAMILY_TBS`). The EdgeTX default model mixes the four sticks only.
  - Fix in the shim (`xfUpdateChannels`): when channels 5-8 of the internal module are all exactly 0, channel 5
    goes to XF as 1 (of 1024). Tests run XF's own routine on the shared block (`test_shim_data.py`,
    "XF's own view of the channels"): without the fix XF's flag stays 0, with it the flag is 1.
  - `edgetx_mambo_diag10.bin` (tool CRC 0x09ED04CA, repacked 2026-12-18 with the changes below) and the
    standard image (0x0A2BCECD) have the fix. **Not yet run on the
    radio.** Check without flashing: on diag9, mix a switch to CH5 and move it; the receiver should start
    sending channels.
- **Default mixes for all 12 channels (2026-12-18).** `setDefaultMixes()` (model_init.cpp, `RADIO_MAMBO`) now gives
  a new model CH1-4 = sticks (inputs I1-I4, as before), CH5-10 = SA, SB, SC, SD, SE, SF, CH11-12 = pots S1, S2,
  weight 100, active in every flight mode. Same order as FreedomTX's `applyDefaultTemplate` (whose pot branch
  never ran). Applies to new models and to the blank model EdgeTX builds when a model file fails to load;
  models already on the SD card keep their mixes. Tests: `tests/mambo/test_model_defaults.py`.
- **500 Hz follow-up (2026-12-18, three analysis agents, findings checked against the code / disassembly):**
  - **Sync bug from the 2000 us cap (fixed):** `ModuleSyncStatus::update` turned a module rate of 1000 us into
    1000 (`1000 * (2000 / 1001)`); `getAdjustedRefreshRate` then clamped each run to 2000 and took 1000 off the
    int16 `currentLag`, which wrapped after ~33 runs: one ~33 ms period after every ELRS timing frame at
    F1000. Now the smallest multiple of the module period >= 2000 us (`MAMBO_XF` only). Test:
    `test_mixer_rate.py::test_sync_never_stalls_the_mixer`.
  - **Internal period pinned (fixed):** the internal Tracer's mixer period came from the internal "baud rate"
    radio setting (400k gave 250 Hz, 115k 62.5 Hz), which means nothing for the shared-memory link.
    `crossfireSetupMixerScheduler` now uses 2000 us for the internal module on `MAMBO_XF`. No emulator test
    (the function is static); check `mix p2000` in the log with each setting.
  - **Diag task priority (fixed):** the diag task ran at XF's priority and the SDIO driver busy-waits while it
    writes; that write is the likely cause of diag9's ~12 ms mixer runs and the once-a-heartbeat gap in XF's
    requests. `DIAG_PRIO` is now 3 (below the mixer); the tick sampler and WWDG feed run in interrupts.
  - **Not done:** negative sync corrections are still never applied (a correction below 2000 us is clamped
    and kept in `currentLag`), so with ELRS at 500 Hz the phase can drift instead of locking. Options: a lower
    floor for single corrections (e.g. 1500 us), or waiting a whole extra period. Decide after a log.
  - **XF timing (disassembly):** XF reads its gimbals (MLX90393-like hall sensors, inferred) on a free-running
    ~4 ms cycle, writes `sticks[]` and sets `mixer_schedule` in the same call (`0x080C49CC` -> `0x080C4BAA` ->
    `0x080C7544`). Its RF loop reads `channels[]` at each RF frame (`0x080D28C8` -> `0x080C77F8` -> `0x080C7630`),
    250 Hz (168042 TIM5 ticks = 4.001 ms; no 2 ms frame period found), not phase-locked to the bit. Running the
    mixer on the bit would use a fresh stick sample (saves ~1-2 ms on average) but cannot remove the 0-4 ms
    wait until the next RF frame. Faster than 250 Hz gains little for the internal module.
  - **CH9-12 over the air:** the packer sends CH1-4 every frame plus CH5-8 or CH9-12 (8 x 10 bits); it only
    alternates to CH9-12 when a link/receiver flag is set (`0x080D2D8A`, flag set at `0x080D2B7E`/`0x080D2B8C`),
    otherwise CH9-12 never leave the radio. To check on the radio with the sniffer.
  - XF byte `0x20016000` != 0 makes XF take CH1-4 straight from `sticks[]`, bypassing EdgeTX's mixer.
  - External port: 921k is needed for 500 Hz (a 64-byte telemetry frame takes 1.6 ms at 400k). BRR 45 gives
    933.3k (+1.27 %), a possible cause of the errors seen at 921k in diag9.
  - `tools/crsf_sniff.py` now measures RC frame intervals (mean/min/max/sd/p99, gaps), per-channel min/max
    (`r` resets), a timed run with PASS/FAIL (`-d 60 --expect-hz 250`) and a CSV log. Set the FTDI latency
    timer to 1 ms for interval numbers.
- **diag10 result (2026-12-18, `build/mambo/BOOTLOG-10-new.TXT`: three diag9 boots from Dec 5-6 at lines 2, 820,
  2029, then diag10 boots at 3237, 4294, 5323; `crsfmon-10.txt`).**
  - **Long mixer runs gone:** diag9 boots had 10-23 heartbeats with a ~12 ms run (and XF request gaps up to
    35 ms); the three diag10 boots have none (longest run 1.25 ms internal, 0.71 ms external). Confirms the
    diag task's SD writes as the cause.
  - **Internal Tracer:** `mix p2000`, 5006 runs per 10 s, average 0.45-0.51 ms, max 0.7-1.25 ms; XF requests 250/s
    with gaps 3.3-4.6 ms (15-17 ms only when the module starts). CRSF `b` 0, `f` flat. CPU at 500 Hz: XF 42-54 %,
    mixer 20-29 %, idle 18-28 %, menus 3-5 %. Boot 2: the module restarted at 24 s (baud setting changed,
    inferred) and the period stayed 2000 us.
  - With no internal module (new model, boot 1 31-171 s, inferred) XF asks for a mixer run every ~2.4 ms
    (417/s): its RF-off path restarts the gimbal cycle as soon as the bit is cleared.
  - **External ELRS (boot 3):** 400k: 4000 us, then 3003 us (module timing frames, 333 Hz; one 3243 us
    correction seen). 921k / 500 Hz from 62 s: `p2000`, 5005-5015 runs per 10 s, no stall. CRSF bad-frame
    counter `b` rises about 0.7 a second at 921k (2/s at 333 Hz) against 10-18 good frames a second; it stayed
    0 at 400k (short window). diag9 at 921k showed the same. F1000 was not run (user, 2026-12-18): the sync
    stall fix is tested in the emulator only.
  - `crsfmon-10.txt`: the Tracer Nano RX (0xEC, firmware 0x0611) answers pings through the internal Tracer.
  - Not in the log: the receiver-side sniffer results (CH1-12, rate), the ELRS Lua bad/good figures.
- **Receiver output, diag10 (2026-12-18, `tools/crsf_sniff.py` on the Tracer Nano RX CRSF pad, 300 s,
  `build/mambo/sniff-10.csv` / `sniff-10.txt`):** the receiver now sends RC channels (the CH5 fix and the
  12-channel defaults). 248.3 frames/s (74482 frames; 250 expected, ~0.7 % single frames missing: ~490 intervals of
  7-8 ms), 0 CRC errors, no gap of 50 ms or more, longest 12 ms. Uplink LQ mean 100 %, min 95 %; downlink LQ min
  85 %. CH5-CH8 (SA-SD) each 988 / 1500 / 2011, CH9-CH10 (SE, SF) 988 / 2011, each moving alone: XF does send
  CH9-12 on this link. Sticks: CH1 only reached 988-1649, CH2 1110-2011, CH4 1022-2011, CH3 full; to recheck
  with full throws (calibration?). CH11 / CH12 (pots S1, S2) stayed at 1492-1499 / 1510-1512.
  Rerun, 60 s with full throws (`sniff-10b.csv`): every one of CH1-CH12 reached 988-2011 (SB only 988 / 1500 that
  run, 2011 in the first), each control moving only its own channel; 248.7 frames/s, 0 CRC errors, LQ 100 %,
  longest gap 8.9 ms. Sticks and pots work; the first run's short ranges were the movements, not the radio.
- **XF IWDG:** XF also uses IWDG. If XF sets a shorter timeout than EdgeTX's refresh rate, the radio will reset.

**Tests (no hardware needed):** `.\tools\test.ps1` (add `-Build` to rebuild first). The suite checks the image
layout and runs the real compiled code in a Cortex-M4 emulator together with the real TBS bootloader and the real XF
image. It covers the boot handoff, XF clock acceptance, `xfInit`, the CRSF driver, sticks, the trim ladder, CoOS flag
emulation, IRQ forwarding, the SysTick guard, settings save and power-off, and the XF remote-SD service (driven by
XF's own frame packer/unpacker). See `tests/mambo/README.md`.

**Flashing plan (do not skip steps):**

SWD is ruled out because the chip is at RDP level 1 (section 5a, measured 2026-12-04), so every write goes
through the TBS bootloader in **PAGE** mode.
1. Delivery path: **`tools/mambo_fw.py`** (done 2026-12-04, see "PAGE-mode flasher" below):
   - `pack` wraps `build\mambo\firmware.bin` as `build\mambo\edgetx_mambo.bin` (Agent file format, HW ID 0x41000);
   - `restore` makes `build\mambo\freedomtx_restore.bin` from the stock `FIRMWARE.BIN` (offline way back);
   - `info` pings the radio and prints its mode; it writes nothing;
   - `flash FILE` checks the file and the radio's mode, asks for `YES`, then flashes.
2. Optional, and skipped by decision on 2026-12-04: back up the flash with a small dumper image flashed through PAGE
   mode. At RDP 1 with no debugger attached, code running from flash can read all of it and send it to SD or UART3.
   See "Risk without a flash backup" below for why skipping is acceptable.
3. Keep a copy of the SD card (done: `sdcardBK/`), above all `CROSSFIRE/EEPROM.bin` (XF settings). Put the
   `CROSSFIRE/` folder back on the EdgeTX SD card. FreedomTX models aren't needed (user's decision).
4. Radio off → hold **PAGE** → switch on, keep PAGE held ≥ 2 s (the bootloader wants it for 1 s) → plug USB →
   `mambo_fw.py info` must print `PAGE mode` → `mambo_fw.py flash build\mambo\edgetx_mambo.bin`. Use UART3 as the
   debug console.
5. Recovery: the same with `build\mambo\freedomtx_restore.bin`, or TBS Agent's own FreedomTX update in PAGE mode.
6. **Never use MENU mode** for this; that mode erases the XF region. **Never write the bootloader sectors.**

**PAGE-mode flasher (`tools/mambo_fw.py`, tested against the real bootloader in `tests/mambo/test_flasher.py`):**
- **Why not TBS Agent.** Agent 4.5.4 can send a local file (Settings → Developer mode → local firmware file; any
  file name), and its format and protocol are the ones the bootloader takes. But:
  - it needs a TBS sign-in and the online firmware list;
  - the local file is only swapped in during Agent's FreedomTX update flow, which picks versions from the server
    and can decide to update the Tracer (XF, MENU-mode) firmware in the same run;
  - once EdgeTX runs, Agent can't see the radio at all (no FreedomTX `agentHandler`), only the bare bootloader.
  Agent stays the fallback for putting FreedomTX back.
- **Protocol** (CRSF frames in 64-byte HID reports, VID 04D8 / PID F94C, host address 0x10, radio 0xEA):
  ping 0x28 → device info 0x29 (`'TBS BOOTLOADER'`, HW ID 0x41001 from 0xEA in PAGE mode, 0xB1001 from 0xEE in
  MENU mode); 0x38 sub-commands: 01 header (type, HW ID, version, length, CRC), 07 erase progress, 02 ask for
  [start, end), 03 data (chunk id, chunk count, 48 bytes), 04 range done, 05 range report (bitmap of received
  chunks, start, end), 06 finished. Ranges are 0x1800 bytes (128 chunks).
  The broadcast ping also reaches the Mambo's WiFi module through the bootloader, which may answer first
  (`'Mambo Wifi'` at 0x12, HW ID 0x38001, firmware 0x129; seen 2026-12-04): only replies from 0xEA/0xEE count.
- **Safety checks**, in this order: the file must carry HW ID 0x41000, start at 0x0800C000 (reset vector inside
  the image, SP in RAM) and end below 0x080C0000; the radio must answer as PAGE mode, otherwise nothing but a
  ping is sent; the operator types `YES`. The bootloader itself also refuses a 0x41000 header in MENU mode before
  erasing anything (tested).
- **Bootloader facts found in emulation** (all handled by the tool):
  - the image CRC is a TBS variant: feedback when the CRC top bit **or** the data bit is set (Agent's
    `CRC32_FW_UPDATE_LEGACY`), not zlib CRC-32. 32 one-bits in a row wipe its history, so it is a weak check: the
    per-frame CRC8 is the real transport protection;
  - the first range is always 0x1800 bytes whatever the length, so images must be ≥ 6 KB;
  - flash is programmed in 512-byte blocks and a short last block takes stale bytes, so images are padded to
    512 bytes with **0x00** (0xFF padding would make the final CRC a constant);
  - on a CRC mismatch the radio asks for the last range again and stops; the tool reports it. The window is then
    erased: re-run `flash`, or restore FreedomTX.
  - on success it sends "finished" ~100 times, sets its mode byte (0x20000258) to 4, switches USB off and jumps to
    the new firmware. That is the only place in update mode that drops USB. On the real radio (2026-12-04 first
    flash) none of those last frames reached the PC before USB went away (Windows error 1167), so the tool takes a
    USB loss after the last range as success.
- Built 2026-12-04: `edgetx_mambo.bin` 472,576 B (CRC 0x8280DF05), `freedomtx_restore.bin` 388,608 B (CRC 0x5E31EF87).

**First boot on the radio (2026-12-04):** the flash succeeded. On power-on the radio showed the four startup squares
(so `pwrOn()` ran), then froze, and the power button did nothing. No log yet.

**Boot diagnostics build (`MAMBO_BOOT_DIAG`, off by default):**
- Code: `targets/taranis/mambo/boot_diag.{h,cpp}`.
  - `BOOT_DIAG(...)` breadcrumbs are in `main`, `menusTask`, every `edgeTxInit` step and `xfTaskStart`.
  - Counters: menus loop, mixer loop, and XF `CoWaitForSingleFlag` calls (with the last flag and timeout).
  - Without the option, all of this compiles to nothing.
- **"diag" task.**
  - It runs at XF's priority (`configMAX_PRIORITIES - 1`), so time slicing still gives it the CPU if XF never blocks.
  - LCD: after the startup animation it shows the last 7 breadcrumbs plus a status line. The status line is `S`/`-`/`E` (SD card mounted, not mounted, or a write error), then `m` menus loops, `x` mixer loops, `w` XF waits, and the busiest task. It stops drawing once the main loop has run 20 times.
  - SD card: it appends everything to `/BOOTLOG.TXT`.
  - Heartbeat: every second for 90 s, then every 10 s up to 5 min. It logs the counters, plus one `cpu <task> <ticks> pc <addr>` line for each task that SysTick interrupted. The sampling hook is in `SysTick_Handler`: it reads the task's stacked PC from the PSP.
  - If the screen and the log both stop, interrupts are off (for example XF's `cpsid i`).
- Build:
  1. Configure into `build/mambo_diag` with `-DMAMBO_BOOT_DIAG=ON`, using the same cmake line as `tools/build.ps1`.
  2. Pack: `mambo_fw.py pack build/mambo_diag/firmware.bin -o build/mambo/edgetx_mambo_diag.bin`. Result: 475,136 B, CRC 0xB64B0C30.
- Tests: `$env:MAMBO_BUILD='build/mambo_diag'` runs the whole suite against that build, including `test_boot_diag.py`.
- **First diag run (2026-12-04, log saved as `build/mambo/BOOTLOG-1.TXT`):**
  - Boot is fine up to `xf task created` at 3.26 s: clocks are right (PLLCFGR 0x07402A04, CFGR 0x940A), radio.yml is read and the SD card mounts.
  - From then on XF has the CPU 99% of the time (383 of 387 ticks). It sits in its millisecond delay loop at 0x080C31B4, which polls TIM5->CNT / 42000 and kicks the IWDG. In the same time it made 22 `CoWaitForSingleFlag(1, 1)` calls.
  - About 0.4 s later everything stops, including the diag task, which runs at XF's own priority. The LCD keeps the last frame (`S m0 x0 w22`). So this is most likely a full lockup (interrupts off, a fault loop, or a stuck ISR), not just starvation.
  - Ruled out:
    - Unforwarded IRQs: XF enables only IRQ13, IRQ40 and IRQ44, all forwarded.
    - Empty trampoline slots: XF calls only wait and clear.
    - SysTick being stopped: XF's `SysTick_Config` writes CTRL=7 at priority 0xF0.
    - DMA1 Stream 7 and SPI3: XF touches only Stream 2's flags.
    - EdgeTX using SPI2, I2C1 or their pins.
  - XF disables interrupts in two places worth knowing about:
    - The SX1280 SPI transfer at 0x080C46A4 runs with PRIMASK set. Its byte routine at 0x080C59BC polls TXE, then RXNE, with no timeout.
    - At 0x080D4552, if XF's I2C1 init fails (0x40005400, 100 kHz), it executes `cpsid i` and carries on.
- **Lockup catcher (diag build 2, flashed 2026-12-04):** `edgetx_mambo_diag2.bin`, 476,672 B, CRC 0xE3096848.
  - **Sampler.** The 1 ms timer IRQ (TIM14, priority 0) goes through a naked wrapper that reads the interrupted frame (MSP or PSP, per EXC_RETURN). Each call records PC, LR, xPSR and the task name into `pm`. `pm` lives in `.ccm`, which is not cleared at start-up and which the TBS bootloader does not use. Two rings: 32 × 1 ms and 40 × 50 ms.
  - **Window watchdog.** WWDG is set to 50 ms with no window and armed in `bootDiagStart`. The sampler feeds it only while SysTick ran in the last 200 ms. EdgeTX's `watchdogReset()` feeds it too, so the shutdown loop in `boardOff()` doesn't trigger a reset.
  - **Faults.** HardFault and `default_isr_handler` record CFSR, HFSR, BFAR, MMFAR and the frame, stop feeding the WWDG, and wait for the reset. If a second failure comes right after a lockup reset, they freeze instead, to avoid a reset loop.
  - **After a WWDG reset:**
    - `bootDiagEarly()` in `main` turns the power latch on at once and copies the record.
    - `abnormal_reboot.cpp` reports the reset as software, so there is no startup animation and the SD card mounts as normal.
    - `xfTaskStart` is skipped.
    - The monitor shows a summary on the LCD for 20 s and writes every sample to `/BOOTLOG.TXT`.
  - Tests: `test_boot_diag.py`, 14 in all with the lockup ones.
- **Root cause found (second log, `build/mambo/BOOTLOG-2.TXT`).**
  - What the catcher recorded:
    - XF ran its delay loop until 3.65 s.
    - Then the CPU stayed in exception 56, which is IRQ 40 (EXTI15_10, the SX1280 DIO line), at 0x0801507C. That address is the `configASSERT` in `vPortEnterCritical` (port.c:488).
    - The RTOS tick had been dead for 248 ms when the WWDG fired.
  - Cause: XF's DIO interrupt handler calls the CoOS `CoClearFlag` trampoline. `xfCoClearFlag` used `taskENTER_CRITICAL()`, which asserts when called from an interrupt. The assert spins with BASEPRI raised, above SysTick, so nothing else runs.
  - Fix: in an interrupt (IPSR ≠ 0), `xfCoClearFlag` now uses `taskENTER/EXIT_CRITICAL_FROM_ISR`.
  - Test: `test_shim_rtos.py::test_clear_flag_from_xf_interrupt_handler` runs the real port code with VECTACTIVE set. It hangs on the old build and passes on the fixed one.
  - Rebuilt: normal `edgetx_mambo.bin` CRC 0x705741D8; `edgetx_mambo_diag3.bin` CRC 0x8349A01E.
  - With the stick-scale fix: normal `edgetx_mambo.bin` CRC 0x87604634; `edgetx_mambo_diag4.bin` CRC 0x8BA5D3DC.
- The lockup reboot (no XF) came up into EdgeTX's main loop, which shows the rest of EdgeTX works.
  - "calib needed 1": `radio.yml` has no EdgeTX calibration yet.
  - Sticks and switches were dead because the gimbals are read by XF, which was skipped on that boot. The wheel and menu keys are plain GPIO and worked.
  - `storageReadAll` took about 6 s with the CPU idle. Look at this later.
- TIM5 was checked as a suspect and ruled out.
  - XF reads TIM5's counter as a free-running clock.
  - The Mambo encoder uses TIM2 (`hal_mambo.h`), and nothing in EdgeTX touches TIM5.

**Risk without a flash backup (assessed 2026-12-04):**
- **Bootloader (sectors 0–2), the recovery path.**
  - PAGE mode erases only sectors 3–9 (`FUN_08002548`: first sector 3, last 9).
  - EdgeTX's "Flash bootloader" SD-manager action is compiled out for MAMBO_XF (`io/bootloader_flash.cpp`, `radio_sdmanager.cpp`).
  - `test_image.py` fails if any flash write/erase code or flash/option unlock key is ever linked in.
- **The FreedomTX app.** Agent can re-flash it, and `FIRMWARE.BIN` holds it too (with a copy of the bootloader).
- **XF settings area (0x080DE000–0x080FFFFF).**
  - MENU mode erases sectors 10–11 entirely (first sector 10, last 11), and the 6.17 image ends at 0x080DE000.
  - So the Agent XF update in 5d already wiped this area; what is there now was regenerated by XF.
  - It holds no factory data. If it is lost: re-flash XF with Agent, then re-bind and set the region.
  - XF's real settings file is `/CROSSFIRE/EEPROM.bin` on the SD card, and a copy is in `sdcardBK/`.
- **Option bytes / RDP.** Nothing in EdgeTX can change them: there are no option keys in the image.
- **Worst case, chip unbootable** (only via hardware fault or power loss with the bootloader damaged; no software path exists):
  - RDP regression over SWD mass-erases the chip;
  - then write `FIRMWARE.BIN` at 0x08000000 and the XF 6.17 image at 0x080C0000.
  - Unknown: whether the TBS code ties itself to the chip (e.g. its UID). Nothing like that was seen in the bootloader.

## 6. Artifacts

- `re/ghidra_project/` – Ghidra 12.2 project (raw ARM Cortex, base 0x08000000, 2033 functions)
- `re/mambo_xf_decomp.c` – decompiled XF/shared-memory functions
- `re/MamboXf.java` – headless script used to seed and decompile
- `freedomtx/` – TBS GPL source (checked out at `origin/2.3-tbs`)
- `re/bootloader_decomp.c`, `re/bl_gap.c` – decompiled TBS bootloader
- `re/agent_fw/` – firmware taken from Agent's cache (XF Tracer Mambo TX 6.17 plain image, Nano RX image)
