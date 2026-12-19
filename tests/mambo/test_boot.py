"""TBS bootloader -> EdgeTX handoff, emulated with the real bootloader code
(first 48K of the stock FIRMWARE.BIN) and the real EdgeTX image."""

import pytest
from unicorn.arm_const import UC_ARM_REG_SP, UC_ARM_REG_PRIMASK

from conftest import run_tbs_bootloader, APP_BASE
from emu import RCC_CR, RCC_PLLCFGR, RCC_CFGR

# GPIOD IDR with PAGE (PD12) / MENU (PD13) held (keys are active low)
IDR_PAGE_HELD = 0xFFFF & ~(1 << 12)
IDR_MENU_HELD = 0xFFFF & ~(1 << 13)


def pll(m):
    v = m.periph.r32(RCC_PLLCFGR)
    return dict(M=v & 0x3F, N=(v >> 6) & 0x1FF, P=2 * (((v >> 16) & 3) + 1),
                Q=(v >> 24) & 0xF, src_hse=bool(v & (1 << 22)))


def test_bootloader_starts_edgetx(e):
    entry = run_tbs_bootloader(e)
    assert entry == e.sym["Reset_Handler"], "bootloader did not jump to EdgeTX Reset_Handler"
    assert e.reg(UC_ARM_REG_SP) == e.sym["_estack"], "SP not taken from EdgeTX vector table"


def test_handoff_clock_is_what_xf_requires(e):
    """EdgeTX's app does not set up clocks (only EdgeTX's own bootloader
    does), so the TBS bootloader's setup is what XF finds."""
    run_tbs_bootloader(e)
    assert pll(e) == dict(M=4, N=168, P=2, Q=7, src_hse=True)
    cr = e.periph.r32(RCC_CR)
    assert cr & (1 << 17) and cr & (1 << 25), "HSE and PLL ready"
    cfgr = e.periph.r32(RCC_CFGR)
    assert (cfgr >> 2) & 3 == 2, "SYSCLK = PLL"
    assert (cfgr >> 4) & 0xF == 0, "AHB /1"
    assert (cfgr >> 10) & 7 == 5, "APB1 /4"
    assert (cfgr >> 13) & 7 == 4, "APB2 /2"


def test_handoff_cpu_state_is_clean(e):
    run_tbs_bootloader(e)
    assert e.r32(0xE000ED88) & (0xF << 20) == (0xF << 20), "FPU (CP10/CP11) enabled"
    assert e.r32(0xE000E010) & 1 == 0, "SysTick stopped"
    assert [e.r32(0xE000E100 + 4 * i) for i in range(3)] == [0, 0, 0], "no IRQ enabled"
    assert e.reg(UC_ARM_REG_PRIMASK) == 0


@pytest.mark.parametrize("idr", [IDR_PAGE_HELD, IDR_MENU_HELD], ids=["PAGE", "MENU"])
def test_update_keys_stay_in_bootloader(e, idr):
    assert run_tbs_bootloader(e, gpio_idr=idr, max_insns=3_000_000) is None


def test_edgetx_startup_reaches_main(e):
    """Run EdgeTX's Reset_Handler from the bootloader handoff up to main()."""
    run_tbs_bootloader(e)
    pattern = bytes(range(256)) * 4
    e.write(0x10000000, pattern)                 # shared block (XF ABI)
    e.write(0x20015000, b"\x5A" * 0x1000)        # XF RAM
    e.run(e.sym["Reset_Handler"], e.sym["main"], max_insns=5_000_000)  # stops at main()
    assert e.r32(e.sym["SystemCoreClock"]) == 168_000_000
    assert e.r32(0xE000ED08) == APP_BASE, "VTOR"
    assert e.read(0x10000000, 0x400) == pattern, "startup must not touch the shared block"
    assert e.read(0x20015000, 0x1000) == b"\x5A" * 0x1000, "startup must not touch XF RAM"
