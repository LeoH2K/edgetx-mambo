"""Run XF's own HAL_Init / SystemClock_Config (XF 6.17) against the clock the
radio side leaves, and check what XF does to SysTick and the NVIC.

XF 0x0630 has neither (it keeps the clock it is started with and sets no
SysTick), so these tests skip there."""

import pytest
from unicorn.arm_const import UC_ARM_REG_SP

from conftest import run_tbs_bootloader, run_xf_data_init, xf_addr
from emu import RCC_CR, RCC_PLLCFGR, RCC_CFGR, SYST_LOAD, SHPR3_SYSTICK


@pytest.fixture(autouse=True)
def xf_clock():
    """XF's clock set-up code; skips when this XF version has none."""
    return {name: xf_addr(name) for name in (
        "hal_init", "systemclock_config", "osc_config_ret", "clock_config_ret",
        "error_cpsid")}


def pllcfgr(m, n, p_div, q, hse=True):
    return m | (n << 6) | (((p_div // 2) - 1) << 16) | (q << 24) | (int(hse) << 22)


def set_running_clock(e, pll_value):
    """RCC as left by a radio firmware running from the PLL at 168 MHz."""
    e.periph.w32(RCC_PLLCFGR, pll_value)
    e.periph.w32(RCC_CR, 0x03030083)        # HSI, HSE, PLL on + ready
    e.periph.w32(RCC_CFGR, 0x0000940A)      # SW=SWS=PLL, AHB/1, APB1/4, APB2/2
    e.periph.w32(0x40023C00, 0x00000705)    # FLASH ACR: 5 WS, caches


def run_xf_clock_setup(e):
    run_xf_data_init(e)
    osc = e.watch(xf_addr("osc_config_ret"))
    clk = e.watch(xf_addr("clock_config_ret"))
    errs = [e.watch(a) for a in xf_addr("error_cpsid")]
    sp = e.reg(UC_ARM_REG_SP)
    e.call(xf_addr("hal_init"), sp=sp)
    e.call(xf_addr("systemclock_config"), sp=sp)
    return osc, clk, errs


def test_xf_accepts_clock_from_tbs_bootloader(e):
    run_tbs_bootloader(e)
    osc, clk, errs = run_xf_clock_setup(e)
    assert osc and osc[0][0] == 0, "HAL_RCC_OscConfig failed"
    assert clk and clk[0][0] == 0, "HAL_RCC_ClockConfig failed"
    assert not any(errs), "XF hit its error path (cpsid i)"


def test_xf_accepts_edgetx_clock_settings(e):
    # f4/system_clock.c for HSE 8 MHz: M=4, N=168, P=/2, Q=7
    set_running_clock(e, pllcfgr(4, 168, 2, 7))
    osc, clk, errs = run_xf_clock_setup(e)
    assert osc[0][0] == 0 and clk[0][0] == 0 and not any(errs)


@pytest.mark.parametrize("m,n", [(8, 336), (2, 84)])
def test_xf_rejects_other_pll_split_of_168mhz(e, m, n):
    """Same 168 MHz, different dividers: XF refuses (why the PLL must match)."""
    set_running_clock(e, pllcfgr(m, n, 2, 7))
    osc, clk, errs = run_xf_clock_setup(e)
    assert osc[0][0] != 0
    assert errs[0], "XF disables interrupts after the failure"


def test_xf_takes_over_systick_and_priority_grouping(e):
    """XF's HAL_InitTick leaves SysTick at priority 0 with a 1 ms reload.
    The shim's SysTick_Handler must undo the priority before FreeRTOS runs."""
    run_tbs_bootloader(e)
    run_xf_clock_setup(e)
    assert e.r8(SHPR3_SYSTICK) == 0x00, "XF sets SysTick priority 0"
    assert e.r32(SYST_LOAD) == 168_000 - 1
    assert (e.r32(0xE000ED0C) >> 8) & 7 == 3, "PRIGROUP 3 (all preemption bits), as FreeRTOS needs"
