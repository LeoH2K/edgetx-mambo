import os
import struct
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

import emu  # noqa: E402
from emu import (Emulator, ELF_PATH, BIN_PATH, XF_PATH, ROOT, APP_BASE,  # noqa: E402
                 XF_BASE, Symbols, xf_version)

TBS_FIRMWARE = os.path.join(ROOT, "FIRMWARE.BIN")  # stock FreedomTX dump (bootloader + app)

# Addresses of XF internals for the loaded XF image (emu.XF_VERSIONS)
XF = xf_version()


def xf_addr(field):
    """XF's address `field` for the loaded image; skips the test when the image
    is unknown or that XF version has no such thing."""
    need(XF_PATH, "XF image")
    if XF is None:
        pytest.skip(f"unknown XF image (add its sha256 to emu.XF_VERSIONS): {XF_PATH}")
    value = getattr(XF, field)
    if value is None:
        pytest.skip(f"{XF} has no {field}")
    return value


def need(path, what):
    if not os.path.exists(path):
        pytest.skip(f"{what} not found: {path}")


@pytest.fixture(scope="session")
def sym():
    need(ELF_PATH, "firmware.elf (run tools/build.ps1 -PcbRev MAMBO)")
    return Symbols(ELF_PATH)


@pytest.fixture
def e(sym):
    """Fresh emulator with EdgeTX (firmware.elf) and XF loaded."""
    need(XF_PATH, "XF image")
    m = Emulator()
    # the scheduler would be running when the shim is used
    m.w32(m.sym["uxCriticalNesting"], 0)
    m.w32(m.sym["SystemCoreClock"], 168_000_000)
    return m


@pytest.fixture
def shim(e):
    """Emulator after xfInit(), with the FreeRTOS calls the shim makes
    replaced by recorders."""
    e.call("xfInit")
    e.tick = 0
    e.current_task = 0x2000AA00
    e.on_notify_take = None
    e.notify_take = e.stub("ulTaskGenericNotifyTake", _notify_take)
    e.notify_give_isr = e.stub("vTaskGenericNotifyGiveFromISR")
    e.notify = e.stub("xTaskGenericNotify", lambda m, *a: 1)
    e.stub("xTaskGetTickCount", lambda m, *a: m.tick)
    e.stub("xTaskGetCurrentTaskHandle", lambda m, *a: m.current_task)
    e.systick = e.stub("xPortSysTickHandler")
    return e


def _notify_take(m, index, clear, ticks, _r3):
    if m.on_notify_take:
        m.on_notify_take(m, ticks)
    elif ticks != 0xFFFFFFFF:
        m.tick += ticks  # nobody notified: the timeout elapsed
    return 0


def run_tbs_bootloader(m, gpio_idr=0xFFFF, max_insns=20_000_000):
    """Run the real TBS bootloader (first 48K of FIRMWARE.BIN) until it jumps
    into the app window. Returns the app entry address or None."""
    need(TBS_FIRMWARE, "stock FIRMWARE.BIN")
    from unicorn import UC_HOOK_CODE
    with open(TBS_FIRMWARE, "rb") as f:
        boot = f.read(0xC000)
    m.uc.mem_write(0x08000000, boot)
    m.uc.mem_map(0x00000000, 0x100000)   # boot alias of flash
    m.uc.mem_write(0x00000000, boot)
    for port in range(5):                # GPIOA..E IDR: keys released = high
        m.periph.w32(0x40020000 + port * 0x400 + 0x10, gpio_idr)
    entry = []

    def hook(uc, address, size, _ud):
        entry.append(address)
        uc.emu_stop()

    h = m.uc.hook_add(UC_HOOK_CODE, hook, begin=APP_BASE + 0x200, end=XF_BASE - 1)
    sp, reset = struct.unpack_from("<II", boot, 0)
    m.set_reg(emu.UC_ARM_REG_SP, sp)
    m.uc.emu_start(reset, 0xFFFFFFFF, count=max_insns)
    m.uc.hook_del(h)
    return entry[0] if entry else None


def run_xf_data_init(m):
    """XF entry up to main(): sets SP=0x20020000, copies .data, zeroes .bss."""
    m.run(xf_addr("entry"), xf_addr("data_init_done"))
