"""Boot diagnostics (MAMBO_BOOT_DIAG build): RAM log lines, LCD lines, the
SysTick task sampler and the XF wait counters, as compiled.

Runs against a diagnostic build only:
    $env:MAMBO_BUILD = 'build/mambo_diag'; python -m pytest tests/mambo
"""

import pytest
from unicorn.arm_const import UC_ARM_REG_PSP

from test_shim_rtos import systick_ok
from test_shim_data import (FAKE_CB, OFF_TX, SCRATCH, crsf_frame, drv,  # noqa: F401
                            fifo_fill)

LINE_LEN, LINE_COUNT, LCD_LINES, LCD_COLS = 48, 128, 7, 21
STR_AREA = 0x20014000        # free EdgeTX RAM in the emulator
FRAME = 0x20013F00           # a fake exception frame on a task stack


@pytest.fixture(autouse=True)
def diag_build(sym):
    if "bootDiag" not in sym:
        pytest.skip("not a MAMBO_BOOT_DIAG build (set MAMBO_BUILD=build/mambo_diag)")


@pytest.fixture
def d(e):
    e.ms = 12345
    e.stub("timersGetMsTick", lambda m, *a: m.ms)
    e.next_str = STR_AREA
    return e


def cstr(e, text):
    addr = e.next_str
    data = text.encode() + b"\0"
    e.write(addr, data)
    e.next_str += (len(data) + 3) & ~3
    return addr


def text_at(e, addr, size):
    return e.read(addr, size).split(b"\0")[0].decode()


def log_line(e, i):
    return text_at(e, e.sym["logLines"] + LINE_LEN * (i % LINE_COUNT), LINE_LEN)


def lcd_line(e, i):
    return text_at(e, e.sym["lcdLines"] + (LCD_COLS + 1) * (i % LCD_LINES), LCD_COLS + 1)


def test_line_is_time_stamped_for_file_and_lcd(d):
    d.call("bootDiag", cstr(d, "sd %s"), cstr(d, "mounted"))
    assert d.r32(d.sym["logCount"]) == 1
    assert log_line(d, 0) == "    12.345 sd mounted"
    assert d.r32(d.sym["lcdCount"]) == 1
    assert lcd_line(d, 0) == "12.3 sd mounted"


def test_long_lines_are_cut_not_overflowed(d):
    d.call("bootDiag", cstr(d, "x" * 100))
    assert len(log_line(d, 0)) == LINE_LEN - 1
    assert len(lcd_line(d, 0)) == LCD_COLS
    assert d.r8(d.sym["logLines"] + LINE_LEN) == 0, "next line untouched"


def test_full_ring_drops_oldest_unsaved_lines(d):
    fmt = cstr(d, "line %d")
    for i in range(LINE_COUNT + 4):
        d.call("bootDiag", fmt, i)
    assert d.r32(d.sym["logCount"]) == LINE_COUNT + 4
    assert d.r32(d.sym["logSaved"]) == 4, "oldest 4 lines given up"
    assert d.r32(d.sym["logDropped"]) == 4, "and counted, for the file"
    assert log_line(d, 4).endswith("line 4")
    assert log_line(d, LINE_COUNT + 3).endswith(f"line {LINE_COUNT + 3}")


def push_frame(e, pc):
    e.write(FRAME, bytes(4 * 6) + pc.to_bytes(4, "little") + (0x01000000).to_bytes(4, "little"))
    e.uc.reg_write(UC_ARM_REG_PSP, FRAME)


def slot(e, i):
    base = e.sym["tickSlots"] + 12 * i
    return e.r32(base), e.r32(base + 4), e.r32(base + 8)


def test_tick_sampler_counts_per_task_with_last_pc(d):
    d.current = 0x2000AA00
    d.stub("xTaskGetCurrentTaskHandle", lambda m, *a: m.current)

    push_frame(d, 0x080C1001)
    d.call("bootDiagTick")
    assert slot(d, 0) == (0, 0, 0), "off until the monitor task starts"

    d.w8(d.sym["ticksOn"], 1)
    d.call("bootDiagTick")
    push_frame(d, 0x080C2002)
    d.call("bootDiagTick")
    d.current = 0x2000BB00
    push_frame(d, 0x0800D003)
    d.call("bootDiagTick")

    assert slot(d, 0) == (0x2000AA00, 2, 0x080C2002)
    assert slot(d, 1) == (0x2000BB00, 1, 0x0800D003)
    assert slot(d, 2) == (0, 0, 0)


def test_systick_samples_only_its_own_ticks(shim):
    e = shim
    e.w8(e.sym["ticksOn"], 1)
    push_frame(e, 0x080C3004)

    e.w8(0xE000ED23, 0x00)       # XF's HAL_InitTick(): SysTick at priority 0
    e.call("SysTick_Handler")
    assert slot(e, 0)[1] == 0

    systick_ok(e)
    e.call("SysTick_Handler")
    assert slot(e, 0) == (e.current_task, 1, 0x080C3004)
    assert len(e.systick) == 1


def test_xf_waits_are_counted(shim):
    e = shim
    systick_ok(e)
    e.w32(e.sym["xfFlags"], 0b100)
    e.call("xfCoWaitForSingleFlag", 2, 250)
    e.call("xfCoWaitForSingleFlag", 2, 300)
    assert e.r32(e.sym["bootDiagXfWaits"]) == 2
    assert e.r32(e.sym["bootDiagXfWaitFlag"]) == 2
    assert e.r32(e.sym["bootDiagXfWaitTimeout"]) == 300


# -- CRSF frames between EdgeTX and XF ------------------------------------------

def logged(e):
    return [log_line(e, i).split(None, 1)[1] for i in range(e.r32(e.sym["logCount"]))]


def test_lua_ping_to_xf_and_device_info_back_are_logged(shim, drv):
    e = shim
    cb = e.stub(FAKE_CB)
    e.call(drv["setIdleCb"], 1, FAKE_CB | 1, 0)
    ping = crsf_frame(0xEE, 0x28, [0x00, 0xEA])
    out = crsf_frame(0xEE, 0x16, bytes(23)) + ping             # channels + Lua ping
    e.write(SCRATCH, out)
    e.call(drv["sendBuffer"], 1, SCRATCH, len(out))
    info = crsf_frame(0xC8, 0x29, [0xEA, 0xEE] + list(b"Tracer TX" + bytes(1)) + [0] * 14)
    fifo_fill(e, OFF_TX, info + crsf_frame(0xC8, 0x14, bytes(10)))   # + link stats
    e.call("xfPumpTx")

    lines = [l for l in logged(e) if l[0] in "<>"]
    assert lines[0] == ">C8" + ping[1:].hex().upper(), "ping, with XF's sync address"
    assert lines[1].startswith("<C8" + info[1:6].hex().upper())
    assert len(lines) == 2, "channels and link stats only counted"
    counts = [e.r32(e.sym[n]) for n in ("crsfIn", "crsfInExt", "crsfInDrop", "crsfOut", "crsfOutExt")]
    assert counts == [1, 1, 0, 2, 1]
    assert len(cb) == 1 and e.r32(e.sym["bootDiagCrsfIdle"]) == 1, "EdgeTX told once"
    assert "xf idle cb set" in logged(e)


def test_ping_dropped_when_crsf_rx_is_full(shim, drv):
    e = shim
    e.w32(0x10000000 + 0x160 + 256, 10)        # crsf_rx widx: one byte short of full
    e.w32(0x10000000 + 0x160 + 256 + 4, 11)
    ping = crsf_frame(0xEE, 0x28, [0x00, 0xEA])
    e.write(SCRATCH, ping)
    e.call(drv["sendBuffer"], 1, SCRATCH, len(ping))
    assert [l for l in logged(e) if l[0] == ">"] == [">!C8" + ping[1:].hex().upper()]


# -- lockup catcher -------------------------------------------------------------

RCC_CSR = 0x40023874
WWDGRSTF, SFTRSTF, IWDGRSTF = 1 << 30, 1 << 28, 1 << 29
WWDG_CR, WWDG_CFR = 0x40002C00, 0x40002C04
PM_MAGIC = 0xB007D1A6
SAMPLE = 20                       # PmSample: ms, pc, lr, xpsr, task[4]
PM_FINE_OFF = 4 * 14              # magic kind ms lastTickMs fault[8] fine coarse
MSP_FRAME = 0x2001F000            # where e.call() puts SP


def pm(e, field):
    off = {"magic": 0, "kind": 4, "ms": 8, "lastTickMs": 12, "fine": 48, "coarse": 52}[field]
    return e.r32(e.sym["pm"] + off)


def fault(e, i):
    return e.r32(e.sym["pm"] + 16 + 4 * i)


def fine_sample(e, i, base="pm"):
    a = e.sym[base] + PM_FINE_OFF + SAMPLE * i
    return e.r32(a), e.r32(a + 4), e.r32(a + 8), e.r32(a + 12), e.read(a + 16, 4).split(b"\0")[0].decode()


def stack_frame(e, pc, lr=0x0800D001, xpsr=0x01000000):
    e.write(MSP_FRAME, bytes(4 * 5) + lr.to_bytes(4, "little") + pc.to_bytes(4, "little")
            + xpsr.to_bytes(4, "little"))


@pytest.fixture
def lk(e):
    e.pwr_on = e.stub("pwrOn")
    e.current = 0
    e.stub("xTaskGetCurrentTaskHandle", lambda m, *a: m.current)
    e.ms_body = e.stub("msTimerIrqBody")
    return e


def early(e, csr):
    e.periph.w32(RCC_CSR, csr)
    e.call("bootDiagEarly")


def test_power_on_boot_starts_a_clean_record(lk):
    e = lk
    e.write(e.sym["pm"], b"\x55" * 64)
    early(e, 0x0E000000)
    assert pm(e, "magic") == PM_MAGIC and pm(e, "fine") == 0 and pm(e, "ms") == 0
    assert e.r8(e.sym["lockupBoot"]) == 0 and e.r8(e.sym["prevValid"]) == 0
    assert e.pwr_on == [], "power-on: EdgeTX's startup animation decides"
    assert e.call("bootDiagSkipXf") == 0


def test_timer_irq_samples_the_interrupted_code_then_runs_the_timer(lk):
    e = lk
    early(e, 0)
    e.current = 0x2000AA00
    e.stub("pcTaskGetName", lambda m, *a: STR_AREA)
    e.write(STR_AREA, b"XF\0\0")
    stack_frame(e, 0x080C46D4, lr=0x080C46D9, xpsr=0x2100002D)
    e.call("TIM8_TRG_COM_TIM14_IRQHandler", sp=MSP_FRAME)
    assert len(e.ms_body) == 1, "the 1 ms timer still runs"
    assert pm(e, "ms") == 1 and pm(e, "fine") == 1
    assert fine_sample(e, 0) == (1, 0x080C46D4, 0x080C46D9, 0x2100002D, "XF")


def test_wwdg_fed_only_while_the_rtos_tick_is_alive(lk):
    e = lk
    early(e, 0)
    e.w8(e.sym["wwdgArmed"], 1)
    e.w8(e.sym["wwdgOn"], 1)
    stack_frame(e, 0x0800C001)
    for _ in range(5):
        e.call("bootDiagTick")                 # SysTick runs
        e.call("bootDiagMsSample", MSP_FRAME, 0xFFFFFFF9)
    assert e.periph.writes_to(WWDG_CR) == [0x7F] * 5
    for _ in range(250):                       # SysTick stopped
        e.call("bootDiagMsSample", MSP_FRAME, 0xFFFFFFF9)
    feeds = len(e.periph.writes_to(WWDG_CR))
    assert 5 + 190 <= feeds <= 5 + 200, "feeding stops 200 ms after the last tick"
    assert pm(e, "lastTickMs") == 5


def test_watchdog_kick_from_edgetx_feeds_wwdg_once_enabled(lk):
    e = lk
    e.call("bootDiagKick")
    assert e.periph.writes_to(WWDG_CR) == []
    e.w8(e.sym["wwdgOn"], 1)
    e.call("bootDiagKick")
    assert e.periph.writes_to(WWDG_CR) == [0x7F]


def test_fault_records_registers_and_waits_for_wwdg(lk):
    e = lk
    early(e, 0)
    e.w32(0xE000ED28, 0x00008200)    # CFSR: precise bus fault, BFAR valid
    e.w32(0xE000ED38, 0x20030000)    # BFAR
    stack_frame(e, 0x080C1234, lr=0x080C5679, xpsr=0x61000000)
    with pytest.raises(TimeoutError):
        e.call("bootDiagFault", MSP_FRAME, 1, max_insns=20_000)
    assert pm(e, "kind") == 1
    assert fault(e, 1) == 0x00008200 and fault(e, 3) == 0x20030000
    assert (fault(e, 5), fault(e, 6), fault(e, 7)) == (0x080C1234, 0x080C5679, 0x61000000)
    assert e.periph.r32(WWDG_CFR) == 0x1FF, "50 ms, no window"
    assert e.periph.r32(WWDG_CR) == 0xFF, "WWDG on: the reset follows"
    assert e.r8(e.sym["wwdgArmed"]) == 0


def test_lockup_reset_keeps_power_skips_xf_and_keeps_the_record(lk):
    e = lk
    early(e, 0)
    for i in range(40):                       # 40 ms of samples before the lockup
        stack_frame(e, 0x080C3000 + 2 * i)
        e.call("bootDiagMsSample", MSP_FRAME, 0xFFFFFFFD)
    e.periph.w32(RCC_CSR, WWDGRSTF | 0x06000000)
    e.call("bootDiagEarly")
    assert e.r8(e.sym["lockupBoot"]) == 1 and e.r8(e.sym["prevValid"]) == 1
    assert len(e.pwr_on) == 1, "power latch held at once"
    assert e.call("bootDiagSkipXf") == 1
    assert e.r32(e.sym["prevPm"] + 48) == 40, "previous record copied"
    assert fine_sample(e, 39 % 32, "prevPm")[1] == 0x080C3000 + 2 * 39
    assert pm(e, "fine") == 0, "fresh record for this boot"


def test_lockup_reset_counts_as_software_reset(e):
    e.periph.w32(RCC_CSR, WWDGRSTF)
    assert e.call("abnormalRebootGetCause") == 2   # ARC_Software: pwrOn, normal SD boot


def test_xf_not_started_after_a_lockup_reset(shim):
    e = shim
    e.w8(e.sym["lockupBoot"], 1)
    created = e.stub("task_create")
    e.stub("bootDiag")
    e.call("xfTaskStart")
    assert created == []


def test_xf_mixer_requests_are_counted_and_cleared(shim):
    """XF sets mixer_schedule when it wants a mixer run. The diag build counts
    the requests where XF waits and clears the bit, leaving the other fields
    of that byte alone."""
    e = shim
    systick_ok(e)
    stats = e.sym["mixStats"]                    # runs, sum, max, sched, min, max
    us = [1000]
    e.stub("timersGetUsTick", lambda m, *a: us[0])
    e.w32(e.sym["xfFlags"], 0b1)
    for gap in (0, 4000, 2000):
        us[0] += gap
        e.w8(0x10000370, 0x80 | 0x1F)            # mixer_schedule + stick_state
        e.call("xfCoWaitForSingleFlag", 0, 1)
        assert e.r8(0x10000370) == 0x1F
    e.call("xfCoWaitForSingleFlag", 0, 1)        # bit clear: not a request
    assert e.r32(stats + 12) == 3
    assert (e.r32(stats + 16), e.r32(stats + 20)) == (2000, 4000)


def test_mixer_runs_are_timed(shim):
    e = shim
    stats = e.sym["mixStats"]
    for us in (300, 500, 250):
        e.call("bootDiagMixerRun", us)
    assert [e.r32(stats + 4 * i) for i in range(3)] == [3, 1050, 500]
