"""CoOS flag emulation, interrupt forwarding, SysTick guard and the power-off
handshake: compiled shim code with the FreeRTOS calls it makes recorded."""

import pytest

from emu import (EXTI_PR, TIM8, TIM13, TIM_DIER, TIM_SR, DMA1_LISR, DMA1_LIFCR,
                 DMA1_S2CR, SYST_LOAD, SCB_ICSR, SHPR3_SYSTICK)

SHARED = 0x10000000
CRSF_FLAG = SHARED + 0x14
E_OK, E_INVALID_ID, E_CALL, E_TIMEOUT = 0, 1, 3, 5
PORT_MAX_DELAY = 0xFFFFFFFF
XF_TRAMPOLINE_FAKE = [0x080FF100 + 0x10 * i for i in range(6)]  # unused flash
EEPROM_SAVE, POWER_OFF, RF_OFF = 1, 3, 4


def flags(e):
    return e.r32(e.sym["xfFlags"])


def waiter(e, i):
    return e.r32(e.sym["xfWaiter"] + 4 * i)


def install_xf_irq(e, index):
    """Pretend XF registered an IRQ handler in trampoline[index]."""
    calls = e.stub(XF_TRAMPOLINE_FAKE[index])
    e.w32(e.sym["xfTrampoline"] + 4 * index, XF_TRAMPOLINE_FAKE[index] | 1)
    return calls


def systick_ok(e):
    e.w8(SHPR3_SYSTICK, 0xF0)
    e.w32(SYST_LOAD, 168_000 - 1)


# -- CoWaitForSingleFlag / CoClearFlag ------------------------------------------

def test_wait_returns_at_once_and_keeps_flag_set(shim):
    e = shim
    systick_ok(e)
    e.w32(e.sym["xfFlags"], 0b010)
    assert e.call("xfCoWaitForSingleFlag", 1, 100) == E_OK
    assert flags(e) == 0b010, "manual reset: waiting does not clear the flag"
    assert e.notify_take == []


def test_wait_times_out(shim):
    e = shim
    systick_ok(e)
    e.tick = 1000
    assert e.call("xfCoWaitForSingleFlag", 0, 5) == E_TIMEOUT
    assert [c[2] for c in e.notify_take] == [5], "blocks once for the whole timeout"
    assert e.tick == 1005
    assert waiter(e, 0) == 0, "waiter cleared on timeout"


def test_wait_timeout_counts_from_start_across_spurious_wakeups(shim):
    e = shim
    systick_ok(e)
    seen = []

    def wake_early(m, ticks):
        seen.append(ticks)
        m.tick += 2                      # woken after 2 ticks, flag not set

    e.on_notify_take = wake_early
    assert e.call("xfCoWaitForSingleFlag", 2, 7) == E_TIMEOUT
    assert seen == [7, 5, 3, 1]


def test_wait_forever_until_flag_set(shim):
    e = shim
    systick_ok(e)
    seen = []

    def isr_sets_flag(m, ticks):
        seen.append((ticks, waiter(m, 0)))
        if len(seen) == 3:
            m.w32(m.sym["xfFlags"], flags(m) | 1)   # as the EXTI/TIM13 ISR would

    e.on_notify_take = isr_sets_flag
    assert e.call("xfCoWaitForSingleFlag", 0, 0) == E_OK
    assert seen == [(PORT_MAX_DELAY, e.current_task)] * 3
    assert waiter(e, 0) == 0
    assert flags(e) == 1


def test_clear_flag(shim):
    e = shim
    e.w32(e.sym["xfFlags"], 0b111)
    assert e.call("xfCoClearFlag", 1) == E_OK
    assert flags(e) == 0b101
    assert e.call("xfCoClearFlag", 3) == E_INVALID_ID
    assert e.call("xfCoClearFlag", 255) == E_INVALID_ID
    assert flags(e) == 0b101


def test_clear_flag_from_xf_interrupt_handler(shim):
    """XF's SX1280 DIO handler (EXTI15_10) clears flags. With
    taskENTER_CRITICAL() there, FreeRTOS's configASSERT in vPortEnterCritical
    spun forever with BASEPRI raised: the lockup seen on the radio
    (BOOTLOG-2.TXT, 2026-12-04). Runs the real FreeRTOS port code."""
    from unicorn.arm_const import UC_ARM_REG_BASEPRI
    e = shim
    e.w32(e.sym["uxCriticalNesting"], 0)
    e.w32(e.sym["xfFlags"], 0b011)
    e.set_ipsr(16 + 40)
    e.w32(SCB_ICSR, 16 + 40)            # VECTACTIVE, which FreeRTOS checks
    try:
        assert e.call("xfCoClearFlag", 0, max_insns=10_000) == E_OK
    finally:
        e.set_ipsr(0)
        e.w32(SCB_ICSR, 0)
    assert flags(e) == 0b010
    assert e.uc.reg_read(UC_ARM_REG_BASEPRI) == 0, "interrupt mask restored"
    assert e.r32(e.sym["uxCriticalNesting"]) == 0


@pytest.mark.parametrize("fid", [3, 9, 255])
def test_wait_invalid_id(shim, fid):
    systick_ok(shim)
    assert shim.call("xfCoWaitForSingleFlag", fid, 1) == E_INVALID_ID


def test_wait_from_interrupt_is_refused(shim):
    e = shim
    systick_ok(e)
    e.set_ipsr(16 + 40)
    try:
        assert e.call("xfCoWaitForSingleFlag", 0, 1) == E_CALL
    finally:
        e.set_ipsr(0)
    assert e.notify_take == []


def test_wait_repairs_systick_left_by_xf_hal(shim):
    e = shim
    e.w8(SHPR3_SYSTICK, 0x00)           # XF HAL_InitTick: priority 0
    e.w32(SYST_LOAD, 16_000 - 1)        # and XF's own clock idea
    e.w32(e.sym["xfFlags"], 1)
    e.call("xfCoWaitForSingleFlag", 0, 1)
    assert e.r8(SHPR3_SYSTICK) == 0xF0
    assert e.r32(SYST_LOAD) == 168_000 - 1


# -- SysTick_Handler ---------------------------------------------------------------

def test_systick_runs_freertos_tick_when_config_is_ours(shim):
    e = shim
    systick_ok(e)
    e.call("SysTick_Handler")
    assert len(e.systick) == 1


def test_systick_with_xf_priority_is_repaired_not_ticked(shim):
    e = shim
    e.w8(SHPR3_SYSTICK, 0x00)
    e.w32(SYST_LOAD, 168_000 - 1)
    e.w32(SCB_ICSR, 0)
    e.call("SysTick_Handler")
    assert e.systick == [], "FreeRTOS must not run at priority 0"
    assert e.r8(SHPR3_SYSTICK) == 0xF0
    assert e.r32(SCB_ICSR) & (1 << 26), "tick re-pended (PENDSTSET)"
    e.call("SysTick_Handler")
    assert len(e.systick) == 1


def test_systick_with_wrong_reload_is_repaired(shim):
    e = shim
    e.w8(SHPR3_SYSTICK, 0xF0)
    e.w32(SYST_LOAD, 16_000 - 1)
    e.call("SysTick_Handler")
    assert e.systick == []
    assert e.r32(SYST_LOAD) == 168_000 - 1


# -- interrupt forwarding ------------------------------------------------------------

def test_exti_calls_xf_dio_handler_and_wakes_xf(shim):
    e = shim
    dio = install_xf_irq(e, 0)
    e.w32(e.sym["xfWaiter"], e.current_task)
    e.call("EXTI15_10_IRQHandler")
    assert len(dio) == 1
    assert flags(e) & 1
    assert [c[0] for c in e.notify_give_isr] == [e.current_task]


def test_exti_without_xf_handler_clears_lines_10_to_15(shim):
    e = shim
    e.call("EXTI15_10_IRQHandler")
    assert e.periph.writes_to(EXTI_PR) == [0xFC00]
    assert flags(e) == 0


@pytest.mark.parametrize("sr,dier,called", [(1, 1, True), (1, 0, False), (0, 1, False)])
def test_tim13_notification_timer(shim, sr, dier, called):
    e = shim
    tim = install_xf_irq(e, 1)
    e.periph.w32(TIM13 + TIM_SR, sr)
    e.periph.w32(TIM13 + TIM_DIER, dier)
    e.call("TIM8_UP_TIM13_IRQHandler")
    assert bool(tim) == called
    if called:
        assert e.periph.r32(TIM13 + TIM_SR) & 1 == 0, "UIF cleared"
        assert flags(e) & 1


@pytest.mark.parametrize("sr,dier,called", [(1, 1, True), (1, 0, False), (0, 1, False)])
def test_tim8_update_reaches_edgetx_pulses(shim, sr, dier, called):
    e = shim
    xf_tim = install_xf_irq(e, 1)
    ext = e.stub("mamboExtmoduleTimerIRQHandler")
    e.periph.w32(TIM8 + TIM_SR, sr)
    e.periph.w32(TIM8 + TIM_DIER, dier)
    e.call("TIM8_UP_TIM13_IRQHandler")
    assert bool(ext) == called
    assert xf_tim == [], "TIM8 must not reach XF"


def test_shared_vector_serves_both_timers(shim):
    e = shim
    xf_tim = install_xf_irq(e, 1)
    ext = e.stub("mamboExtmoduleTimerIRQHandler")
    for t in (TIM8, TIM13):
        e.periph.w32(t + TIM_SR, 1)
        e.periph.w32(t + TIM_DIER, 1)
    e.call("TIM8_UP_TIM13_IRQHandler")
    assert len(xf_tim) == 1 and len(ext) == 1


@pytest.mark.parametrize("tc,tcie,called", [(1, 1, True), (1, 0, False), (0, 1, False)])
def test_esp_dma_complete(shim, tc, tcie, called):
    e = shim
    esp = install_xf_irq(e, 5)
    e.periph.w32(DMA1_LISR, tc << 21)
    e.periph.w32(DMA1_S2CR, tcie << 4)
    e.call("DMA1_Stream2_IRQHandler")
    assert bool(esp) == called
    if called:
        assert e.periph.writes_to(DMA1_LIFCR) == [1 << 21]
    assert e.notify_give_isr == [], "no RTOS call from the DMA ISR"


# -- power off ----------------------------------------------------------------------

@pytest.fixture
def power(shim):
    e = shim
    e.w32(e.sym["xfTaskId"], 0x2000BB00)      # XF task exists
    e.ms = 0

    def ms_tick(m, *a):
        m.ms += 1
        return m.ms

    e.stub("timersGetMsTick", ms_tick)
    e.stub("scheduler_is_running", lambda m, *a: 1)
    e.xf_replies = True
    e.log = []

    def sleep(m, *a):
        # XF acknowledges each request a few ms later by clearing its bit
        f = m.r32(CRSF_FLAG)
        m.log.append(f)
        if m.xf_replies and len(m.log) % 3 == 0:
            for bit in (EEPROM_SAVE, POWER_OFF):
                if f & (1 << bit):
                    m.w32(CRSF_FLAG, f & ~(1 << bit))
                    break

    e.sleeps = e.stub("sleep_ms", sleep)
    e.stub("sdMounted", lambda m, *a: 1)
    e.stub("usbPluggedInStorageMode", lambda m, *a: 0)
    return e


def seen_bits(e):
    seen = set()
    for f in e.log:
        seen |= {b for b in (EEPROM_SAVE, POWER_OFF) if f & (1 << b)}
    return seen


def test_save_settings_handshake(power):
    """Shutdown, before the SD card is unmounted: XF writes EEPROM.bin."""
    e = power
    e.w32(e.sym["xfWaiter"], e.current_task)
    e.call("xfSaveSettings")
    assert seen_bits(e) == {EEPROM_SAVE}
    assert e.r32(CRSF_FLAG) & (1 << EEPROM_SAVE) == 0
    assert len(e.notify) == 1, "XF task woken"
    assert e.ms < 100


@pytest.mark.parametrize("mounted,usb_storage", [(0, 0), (1, 1)])
def test_save_settings_needs_the_sd_card(power, mounted, usb_storage):
    """As in FreedomTX: no save request without a mounted card, or while the
    card is exported over USB."""
    e = power
    e.stub("sdMounted", lambda m, *a: mounted)
    e.stub("usbPluggedInStorageMode", lambda m, *a: usb_storage)
    e.call("xfSaveSettings")
    assert e.r32(CRSF_FLAG) == 0 and e.sleeps == []


def test_save_settings_gives_up_after_1s(power):
    e = power
    e.xf_replies = False
    e.call("xfSaveSettings", max_insns=20_000_000)
    assert 1000 <= e.ms <= 1050


def test_power_off_handshake(power):
    e = power
    e.w32(e.sym["xfWaiter"], e.current_task)
    e.call("xfPowerOff")
    assert seen_bits(e) == {POWER_OFF}, "settings are saved earlier (xfSaveSettings)"
    assert e.r32(CRSF_FLAG) & (1 << POWER_OFF) == 0
    assert len(e.notify) == 1, "XF task woken"
    assert e.ms < 100


def test_power_off_skips_rf_step_when_rf_is_off(power):
    e = power
    e.w32(CRSF_FLAG, 1 << RF_OFF)
    e.call("xfPowerOff")
    assert e.log == []


def test_power_off_gives_up_if_xf_does_not_answer(power):
    e = power
    e.xf_replies = False
    e.call("xfPowerOff", max_insns=20_000_000)
    assert 2000 <= e.ms <= 2050, "2 s for RF off"


@pytest.mark.parametrize("fn", ["xfPowerOff", "xfSaveSettings"])
def test_shutdown_without_xf_task_does_nothing(power, fn):
    e = power
    e.w32(e.sym["xfTaskId"], 0)
    e.call(fn)
    assert e.r32(CRSF_FLAG) == 0 and e.sleeps == []
