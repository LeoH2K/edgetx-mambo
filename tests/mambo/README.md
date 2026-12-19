# TBS Mambo EdgeTX test suite

These tests run on the PC, with no radio attached. They check the built image (`build/mambo/firmware.elf`) and run its
**real compiled ARM code** in a Cortex-M4 emulator (Unicorn), together with the real TBS bootloader (first 48 KB of
the stock `FIRMWARE.BIN`) and the real XF Tracer 6.17 image (`re/agent_fw/tracer_mambo_tx_fw0611.bin`).
Peripherals are modelled only as far as the code under test needs (RCC ready bits, PWR flags, a running TIM5,
bit-band). FreeRTOS calls that would block or switch tasks are replaced by Python recorders. Every other
instruction is the one that would run on the radio.

```powershell
.\tools\test.ps1            # run the suite
.\tools\test.ps1 -Build     # rebuild the firmware first
.\tools\test.ps1 -k trims -v
```

Files that are missing (firmware not built, no XF image, no `FIRMWARE.BIN`) make the tests that need them skip, not fail.

| File | What it checks |
|---|---|
| `test_image.py` | **Image layout:** vector table at 0x0800C000; image below the XF window (0x080C0000); every section in its region; nothing in the shared CCM block or in XF's RAM; heap stops at 0x20015000; the SysTick / EXTI15_10 / TIM8_UP_TIM13 / DMA1_Stream2 vectors go to the shim; XF image layout; **no flash write/erase code and no flash or option-byte unlock key in the image** (the chip is RDP level 1, so SWD can't repair the TBS bootloader or XF). |
| `test_boot.py` | **Real TBS bootloader → EdgeTX handoff:** the bootloader jumps to EdgeTX's `Reset_Handler` with EdgeTX's SP; it leaves the clock XF requires (HSE, M=4, N=168, P=2, Q=7, APB1/4, APB2/2), the FPU on, SysTick off and no IRQ enabled; PAGE or MENU held keeps it in update mode; EdgeTX startup reaches `main()` with `SystemCoreClock` = 168 MHz without touching the shared block or XF's RAM. |
| `test_xf_clock.py` | **XF's own `HAL_Init` + `SystemClock_Config`:** they accept the handoff clock, and reject another PLL split of the same 168 MHz (negative control). XF leaves SysTick at priority 0, which is why the shim's SysTick guard exists, and sets PRIGROUP 3. |
| `test_shim_data.py` | **Data paths:** `xfInit` (ABI 0x103, trampolines, task-flag ids, clearing, sticks start "unset"); the RF flag; sticks (0..2047 → 0..4095, clamped, LH/LV/RV/RH order, not copied until XF publishes them); the trim ladder (all 8 buttons, the 4/5 swap, ADC noise, nothing pressed); the CRSF serial driver (channels to `channels[]`, other frames to `crsf_rx` with 0xC8, truncated or garbage frames, FIFO full drops whole frames, telemetry read with wrap-around, the SD task is woken when XF queues bytes, idle callback, deinit); `mixer_schedule` clearing. |
| `test_shim_rtos.py` | **CoOS emulation and interrupts:** `CoWaitForSingleFlag` (immediate, timeout, timeout across early wake-ups, wait forever, manual-reset, invalid id, call from an ISR, SysTick repair); `CoClearFlag`; `SysTick_Handler` guard; EXTI / TIM13 / TIM8 / DMA forwarding with the enable-bit checks; the settings-save handshake (needs the SD card mounted and not on USB, 1 s timeout) and the power-off handshake (RF-off step, skipped when RF is off, 2 s timeout, no XF task). |
| `test_xf_sd.py` | **XF remote SD service:** requests are built by **XF's own frame packer** and replies decoded by **XF's own unpacker** (in the XF image), against a fake FatFS. Mount status; open (existing file, creates parent dirs, any case, 53-byte path with no terminator, paths outside `/CROSSFIRE/` or with `..` refused); read (whole file, out of order, after close, past EOF, no open file); write (the `EEPROM.bin` save pattern, `f_sync` per chunk, out-of-range and short frames ignored); erase; no card / USB storage mode; task flag 1 set after every request; reply dropped whole when `crsf_rx` is full; SD frames removed from a mixed stream with telemetry kept unchanged and in order, also when a request is split across two runs. |
| `test_boot_diag.py` | **Boot diagnostics** (only with `MAMBO_BUILD=build/mambo_diag`, skipped otherwise): time-stamped log and LCD lines, long lines cut, a full RAM ring drops and counts the oldest unsaved lines; the SysTick sampler counts ticks per task with the interrupted PC, is off until the monitor starts and ignores ticks while XF owns SysTick; XF flag waits are counted. Writing `/BOOTLOG.TXT` (FatFS) is not covered. |
| `test_flasher.py` | **`tools/mambo_fw.py` against the real TBS bootloader** in update mode (only its USB stack init and `HAL_Delay` are stubbed; frames go in as 64-byte HID reports through its own receive ring, parser and router; sector erases are modelled on `FLASH_CR`). Device info in PAGE and MENU mode; a ping changes nothing; full updates (small images, range and chunk edges, the real EdgeTX image, the FreedomTX restore image) are accepted with the radio's own CRC check, erase sectors 3–9 only, leave the bootloader and the XF window untouched and leave the rest of the window erased; lost data frames are resent from the radio's range report; MENU mode is refused before anything but a ping is sent, and the bootloader itself refuses a radio header in MENU mode; a wrong CRC is reported; wrong hardware ID, oversized, undersized or wrongly linked images are refused; file format round trip, and Agent's cached XF file parses and is refused. |

**Not covered here:**
- anything on the real hardware: pins, LCD, ADC wiring, stick directions, USB, SD;
- the Windows HID transport of `mambo_fw.py` (only its device search runs here; `mambo_fw.py info` with the radio in PAGE mode is its first real test, and it writes nothing);
- FreeRTOS scheduling itself;
- XF's runtime behaviour beyond its clock setup and its SD frame packing (whether it really reloads `EEPROM.bin` at boot is a hardware check);
- real FatFS on a real card;
- the bootloader-icon reset path (it needs the LCD and storage).

Those are for the first SWD session on the radio.
