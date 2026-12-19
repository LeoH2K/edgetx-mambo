"""Compiled xf_shim / mambo_inputs code, run in the emulator: shared-block
setup, CRSF serial driver over the shared FIFOs, sticks and trims."""

import struct

import pytest

from conftest import run_xf_data_init, xf_addr
from emu import xf_version
import conftest

SHARED = 0x10000000
OFF_API, OFF_TRAMP, OFF_TASKFLAG, OFF_CRSFFLAG = 0x00, 0x04, 0x08, 0x14
OFF_TX, OFF_RX = 0x58, 0x160          # XfFifo: fifo[256], widx, ridx
OFF_STICKS, OFF_BITS, OFF_CHANNELS = 0x368, 0x370, 0x374
FIFO = 256
RF_OFF_BIT = 4

DRIVER_FIELDS = ["init", "deinit", "sendByte", "sendBuffer", "txCompleted",
                 "waitForTxCompleted", "enableRx", "getByte", "getLastByte",
                 "getBufferedBytes", "copyRxBuffer", "clearRxBuffer", "getBaudrate",
                 "setBaudrate", "setPolarity", "setHWOption", "setReceiveCb",
                 "setIdleCb", "setBaudrateCb"]

SCRATCH = 0x2001E000        # emulator scratch RAM for call arguments
FAKE_CB = 0x080FF000        # unused flash, used as fake callback addresses


def crc8_d5(data):
    crc = 0
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ 0xD5) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


def crsf_frame(addr, ftype, payload):
    body = bytes([ftype]) + bytes(payload)
    return bytes([addr, len(body) + 1]) + body + bytes([crc8_d5(body)])


def fifo(e, off):
    base = SHARED + off
    widx, ridx = e.r32(base + FIFO), e.r32(base + FIFO + 4)
    return base, widx, ridx


def fifo_contents(e, off):
    base, widx, ridx = fifo(e, off)
    out = bytearray()
    while ridx != widx:
        out.append(e.r8(base + ridx))
        ridx = (ridx + 1) % FIFO
    return bytes(out)


def fifo_fill(e, off, data, start=0):
    base = SHARED + off
    e.w32(base + FIFO + 4, start)           # ridx
    i = start
    for b in data:
        e.w8(base + i, b)
        i = (i + 1) % FIFO
    e.w32(base + FIFO, i)                   # widx


@pytest.fixture
def drv(shim):
    base = shim.sym["XFSharedSerialDriver"]
    return {n: shim.r32(base + 4 * i) for i, n in enumerate(DRIVER_FIELDS)}


# -- xfInit ------------------------------------------------------------------

def test_xfinit_publishes_abi(shim):
    e = shim
    assert e.r32(SHARED + OFF_API) == 0x103
    table = e.r32(SHARED + OFF_TRAMP)
    assert table == e.sym["xfTrampoline"]
    entries = [e.r32(table + 4 * i) for i in range(6)]
    assert entries[3] == e.sym["xfCoWaitForSingleFlag"] | 1
    assert entries[4] == e.sym["xfCoClearFlag"] | 1
    assert entries[0] == entries[1] == entries[2] == entries[5] == 0
    assert list(e.read(SHARED + OFF_TASKFLAG, 10)) == [0, 1, 2, 0, 0, 0, 0, 0, 0, 0]
    assert e.r32(SHARED + OFF_CRSFFLAG) == 0


STICK_UNSET = struct.pack("<h", -32768) * 4


def test_xfinit_clears_stale_shared_block(e):
    e.write(SHARED, b"\xA5" * 0x400)
    e.call("xfInit")
    size = OFF_CHANNELS + 16 * 4            # sizeof(XfSharedData) = 0x3B4
    block = bytearray(e.read(SHARED + 0x58, size - 0x58))
    sticks = OFF_STICKS - 0x58
    assert bytes(block[sticks:sticks + 8]) == STICK_UNSET, "sticks marked 'not yet published'"
    block[sticks:sticks + 8] = bytes(8)
    assert bytes(block) == bytes(size - 0x58)
    assert e.r32(SHARED) == 0x103


def test_sticks_not_copied_until_xf_publishes_them(shim):
    """xfInit marks sticks[] unset; EdgeTX keeps its own values for any stick XF
    has not written yet (start-up checks wait for XF, see xfTaskStart)."""
    e = shim
    adc = e.sym["adcValues"]
    for i in range(4):
        e.w16(adc + 2 * i, 1111)
    e.write(SHARED + OFF_STICKS + 2, struct.pack("<h", 2304))   # XF wrote LV only
    e.call("xfSticksToAdc")
    assert [e.r16(adc + 2 * i) for i in range(4)] == [1111, 3072, 1111, 1111]


def test_shared_block_stays_inside_1k(e):
    e.write(SHARED + 0x400, b"\x77" * 64)  # first EdgeTX word in CCM
    e.call("xfInit")
    assert e.read(SHARED + 0x400, 64) == b"\x77" * 64


# -- RF flag -------------------------------------------------------------------

def test_rf_enable_only_touches_rf_off_bit(shim):
    e = shim
    e.w32(SHARED + OFF_CRSFFLAG, 0b101001)
    e.call("xfSetRfEnabled", 0)
    assert e.r32(SHARED + OFF_CRSFFLAG) == 0b101001 | (1 << RF_OFF_BIT)
    assert e.call("xfIsRfOn") == 0
    e.call("xfSetRfEnabled", 1)
    assert e.r32(SHARED + OFF_CRSFFLAG) == 0b101001
    assert e.call("xfIsRfOn") == 1


# -- sticks / trims ------------------------------------------------------------

# XF publishes sticks signed, centred on 0, about +-4500 at full travel (the
# spans of a Mambo's FreedomTX calibration); +-4608 is EdgeTX's full ADC range.
@pytest.mark.parametrize("raw,expected", [
    ([0, 2304, -2304, 9], [2048, 3072, 1024, 2052]),          # centre, half travel
    ([4524, -4524, 3323, -9], [4058, 38, 3524, 2044]),        # full travel, both sides
    ([4608, -4608, 6000, -6000], [4095, 0, 4095, 0]),         # past the end: clamped
])
def test_sticks_from_xf_to_adc(shim, raw, expected):
    e = shim
    for i, v in enumerate(raw):
        e.write(SHARED + OFF_STICKS + 2 * i, struct.pack("<h", v))
    e.call("xfSticksToAdc")
    adc = e.sym["adcValues"]
    assert [e.r16(adc + 2 * i) for i in range(4)] == expected


TRIM_LADDER = [4095 // d for d in range(2, 10)]   # one button pressed
# ladder position -> EdgeTX trim bit (FreedomTX: positions 4 and 5 swapped)
TRIM_BITS = [0, 1, 2, 3, 5, 4, 6, 7]


@pytest.mark.parametrize("pos", range(8))
def test_trim_ladder_decoding(shim, pos):
    e = shim
    e.w16(e.sym["adcValues"] + 2 * 6, TRIM_LADDER[pos])
    assert e.call("readTrims") == 1 << TRIM_BITS[pos]


@pytest.mark.parametrize("value", [4095, 4000, 0, 100])
def test_no_trim_pressed(shim, value):
    e = shim
    e.w16(e.sym["adcValues"] + 2 * 6, value)
    assert e.call("readTrims") == 0


def test_trim_ladder_tolerates_adc_noise(shim):
    e = shim
    for pos, v in enumerate(TRIM_LADDER):
        for noise in (-15, 15):
            e.w16(e.sym["adcValues"] + 2 * 6, v + noise)
            assert e.call("readTrims") == 1 << TRIM_BITS[pos], (pos, noise)


def test_sticks_feed_mixer_inputs_in_order(shim):
    """Stick order in EdgeTX's ADC table must match XF's sticks[] (LH LV RV RH)."""
    e = shim
    for i in range(4):
        e.write(SHARED + OFF_STICKS + 2 * i, struct.pack("<h", -576 * (i + 1)))
    e.call("xfSticksToAdc")
    assert [e.call("getAnalogValue", i) for i in range(4)] == [1792, 1536, 1280, 1024]


# -- CRSF serial driver ---------------------------------------------------------

def test_driver_table(drv, shim):
    s = shim.sym
    for name in ("init", "deinit", "sendBuffer", "getByte", "getBufferedBytes",
                 "copyRxBuffer", "clearRxBuffer", "setIdleCb", "txCompleted"):
        assert drv[name], f"{name} missing"
    assert drv["init"] & ~1 == s["xfSerialInit"]


def test_init_returns_context(drv, shim):
    assert shim.call(drv["init"], 0, 0) != 0


def send(e, drv, data):
    e.write(SCRATCH, data)
    e.call(drv["sendBuffer"], 1, SCRATCH, len(data))


def test_channels_frame_goes_to_shared_channels_not_fifo(drv, shim):
    e = shim
    co = e.sym["channelOutputs"]
    values = [(-1024 + 137 * i) for i in range(16)]
    for i, v in enumerate(values):
        e.write(co + 2 * i, struct.pack("<h", v))
    send(e, drv, crsf_frame(0xEE, 0x16, bytes(23)))
    assert [e.s32(SHARED + OFF_CHANNELS + 4 * i) for i in range(16)] == values
    assert fifo_contents(e, OFF_RX) == b""


def test_other_frames_reach_xf_with_sync_address(drv, shim):
    e = shim
    model_id = crsf_frame(0xEE, 0x32, [0xEE, 0xEA, 0x10, 0x05, 3])
    ping = crsf_frame(0xEE, 0x28, [0x00, 0xEA])
    send(e, drv, model_id + crsf_frame(0xEE, 0x16, bytes(23)) + ping)
    expected = b"\xC8" + model_id[1:] + b"\xC8" + ping[1:]
    assert fifo_contents(e, OFF_RX) == expected


def test_truncated_or_garbage_frames_are_dropped(drv, shim):
    e = shim
    ok = crsf_frame(0xEE, 0x28, [0x00, 0xEA])
    send(e, drv, ok + ok[:4])              # second frame cut short
    send(e, drv, bytes([0xEE, 0x01, 0x28, 0x00]))  # length < 2
    send(e, drv, bytes([0xEE]))
    assert fifo_contents(e, OFF_RX) == b"\xC8" + ok[1:]


def test_rx_fifo_full_drops_whole_frames(drv, shim):
    """crsf_rx is shared with the SD service: a frame goes in whole or not at
    all, and the ring never wraps onto the reader."""
    e = shim
    frame = crsf_frame(0xEE, 0x28, bytes(20))   # 24 bytes
    for _ in range(20):                         # 480 bytes > 255
        send(e, drv, frame)
    _, widx, ridx = fifo(e, OFF_RX)
    assert ridx == 0 and widx == 10 * len(frame), "10 whole frames, no partial 11th"
    assert fifo_contents(e, OFF_RX) == (b"\xC8" + frame[1:]) * 10


def pump(e):
    """What the XF SD task does: move crsf_tx into EdgeTX's telemetry buffer,
    serving SD requests on the way."""
    e.call("xfPumpTx")


def test_telemetry_from_xf(drv, shim):
    e = shim
    data = bytes(range(10, 40))
    fifo_fill(e, OFF_TX, data, start=250)       # wraps around the end
    assert e.call(drv["getBufferedBytes"], 1) == 0, "nothing until the SD task ran"
    pump(e)
    assert fifo_contents(e, OFF_TX) == b""
    assert e.call(drv["getBufferedBytes"], 1) == len(data)
    n = e.call(drv["copyRxBuffer"], 1, SCRATCH, 64)
    assert n == len(data)
    assert e.read(SCRATCH, n) == data
    assert e.call(drv["getBufferedBytes"], 1) == 0
    assert e.call(drv["copyRxBuffer"], 1, SCRATCH, 64) == 0


def test_copy_rx_buffer_respects_length(drv, shim):
    e = shim
    fifo_fill(e, OFF_TX, bytes(range(50)))
    pump(e)
    assert e.call(drv["copyRxBuffer"], 1, SCRATCH, 8) == 8
    assert e.read(SCRATCH, 8) == bytes(range(8))
    assert e.call(drv["getBufferedBytes"], 1) == 42


def test_get_byte_and_clear(drv, shim):
    e = shim
    fifo_fill(e, OFF_TX, b"\xAB\xCD\xEF")
    pump(e)
    assert e.call(drv["getByte"], 1, SCRATCH) == 1 and e.r8(SCRATCH) == 0xAB
    e.call(drv["clearRxBuffer"], 1)
    assert e.call(drv["getByte"], 1, SCRATCH) == 0


def device_info(origin, name):
    return crsf_frame(0xC8, 0x29, [0xEA, origin] + list(name.encode()) + [0] * 15)


def test_edgetx_gets_whole_frames_only(drv, shim):
    """EdgeTX's CRSF parser drops a chunk that does not start with a frame
    header: never hand out part of a frame (seen on the radio: 430 device
    info frames from XF, 16 parsed)."""
    e = shim
    info = device_info(0xEE, "Mambo Tracer")             # 33 bytes
    for _ in range(4):
        fifo_fill(e, OFF_TX, info)
        pump(e)
    assert e.call(drv["copyRxBuffer"], 1, SCRATCH, 128) == 3 * len(info)
    assert e.read(SCRATCH, 3 * len(info)) == info * 3
    assert e.call(drv["copyRxBuffer"], 1, SCRATCH, 128) == len(info)
    assert e.read(SCRATCH, len(info)) == info


def test_full_telemetry_buffer_drops_whole_frames(drv, shim):
    e = shim
    info = device_info(0xEE, "Mambo Tracer")
    for _ in range(9):                                   # 297 bytes > 255
        fifo_fill(e, OFF_TX, info)
        pump(e)
    assert e.call(drv["getBufferedBytes"], 1) == 7 * len(info)
    got = bytearray()
    while (n := e.call(drv["copyRxBuffer"], 1, SCRATCH, 128)):
        got += e.read(SCRATCH, n)
    assert bytes(got) == info * 7, "7 whole frames, no torn 8th"


STRAY = bytes([0x01, 0x02])      # not a frame start
TORN = bytes([0xC8, 0x01])       # frame start, impossible length


def test_stray_bytes_still_reach_edgetx(drv, shim):
    e = shim
    info = device_info(0xEE, "Mambo Tracer")
    fifo_fill(e, OFF_TX, STRAY + info + TORN + info)
    pump(e)
    n = e.call(drv["copyRxBuffer"], 1, SCRATCH, 128)
    assert e.read(SCRATCH, n) == STRAY + info + TORN + info


def test_idle_callback_repeats_while_frames_wait(drv, shim):
    e = shim
    cb = e.stub(FAKE_CB)
    e.call(drv["setIdleCb"], 1, FAKE_CB | 1, 0)
    info = device_info(0xEE, "Mambo Tracer")
    for _ in range(4):
        fifo_fill(e, OFF_TX, info)
        pump(e)
    e.call(drv["copyRxBuffer"], 1, SCRATCH, 128)          # 3 of 4 frames
    calls = len(cb)
    pump(e)                                               # nothing new from XF
    assert len(cb) == calls + 1, "EdgeTX asked again for the 4th frame"
    e.call(drv["copyRxBuffer"], 1, SCRATCH, 128)
    pump(e)
    assert len(cb) == calls + 1, "and not once it is all read"


SD_TASK = 0x2000CC00


def test_xf_wait_wakes_the_sd_task_when_it_queued_bytes(shim):
    """XF waits on a flag after queueing frames: the wait trampoline wakes the
    task that drains crsf_tx (xfPumpTx)."""
    e = shim
    e.w32(e.sym["xfSdTaskId"], SD_TASK)        # task_handle_t._rtos_handle
    e.w32(e.sym["xfFlags"], 1)                 # flag set: wait returns at once
    e.call("xfCoWaitForSingleFlag", 0, 0)
    assert e.notify == [], "nothing queued, nobody woken"
    fifo_fill(e, OFF_TX, b"\xC8\x04\x28\x00\xEA\x00")
    e.call("xfCoWaitForSingleFlag", 0, 0)
    assert len(e.notify) == 1 and e.notify[0][0] == SD_TASK


def test_idle_callback_fires_when_telemetry_is_forwarded(drv, shim):
    """The SD task tells EdgeTX's CRSF driver (idle callback) when it passed
    frames on, as a UART idle interrupt would."""
    e = shim
    cb = e.stub(FAKE_CB)
    e.call(drv["setIdleCb"], 1, FAKE_CB | 1, 0x1234)
    pump(e)
    assert cb == [], "no callback while crsf_tx is empty"
    fifo_fill(e, OFF_TX, b"\xC8\x04\x28\x00\xEA\x00")
    pump(e)
    assert len(cb) == 1 and cb[0][0] == 0x1234
    e.call(drv["deinit"], 1)
    fifo_fill(e, OFF_TX, b"\xC8\x04\x28\x00\xEA\x00")
    pump(e)
    assert len(cb) == 1, "no callback after deinit"


def test_housekeeping_timer_clears_mixer_schedule_only(shim):
    e = shim
    e.w8(SHARED + OFF_BITS, 0x80 | 0x1F)        # mixer_schedule + stick_state
    e.call("xfTimerCb", 0)
    assert e.r8(SHARED + OFF_BITS) == 0x1F


def test_idle_callback_runs_with_interrupts_masked(drv, shim):
    """EdgeTX's handler is written for an interrupt: the shim calls it inside
    a critical section, not with interrupts on."""
    e = shim
    nesting = []
    e.stub(FAKE_CB, lambda m, *a: nesting.append(m.r32(m.sym["uxCriticalNesting"])))
    e.call(drv["setIdleCb"], 1, FAKE_CB | 1, 0)
    fifo_fill(e, OFF_TX, device_info(0xEE, "Mambo Tracer"))
    pump(e)
    assert nesting == [1]
    assert e.r32(e.sym["uxCriticalNesting"]) == 0, "and leaves it again"


def test_edgetx_keeps_reading_when_the_timer_task_is_quick(drv, shim):
    """EdgeTX's real handler (async_call_isr) queues the read on the timer
    task, then sets a 'queued' mark that the read clears. If the timer task
    ran between the two, the mark stayed set and EdgeTX never read again
    (the radio, 2026-12-05). Here the timer task runs as soon as interrupts
    are on."""
    e = shim
    queued = e.sym["_poll_frame_queued"]            # [INTERNAL_MODULE]
    pending = []

    def timer_task_runs(m):                         # _poll_frame()
        m.w8(queued, 0)
        pending.clear()

    def pend(m, *a):
        pending.append(a)
        if m.r32(m.sym["uxCriticalNesting"]) == 0:  # interrupts on: preempted
            timer_task_runs(m)
        return 1

    pended = e.stub("xTimerPendFunctionCallFromISR", pend)
    e.stub("scheduler_is_running", lambda m, *a: 1)
    e.call(drv["setIdleCb"], 1, e.sym["_crsf_intmodule_frame_received"] | 1, 0)

    for n in range(1, 4):
        fifo_fill(e, OFF_TX, device_info(0xEE, "Mambo Tracer"))
        pump(e)
        assert len(pended) == n, f"read {n} queued"
        if pending:
            timer_task_runs(e)                      # after the critical section
        e.call(drv["copyRxBuffer"], 1, SCRATCH, 128)


GPIOB = 0x40020400
GPIO_MODER, GPIO_BSRR = 0x00, 0x18
SPORT_TX_INV, SPORT_RX_INV = 2, 11      # PB.02, PB.11


def test_sport_polarity_pins_driven_high_like_freedomtx(e):
    """The module bay's S.Port pin has a polarity control line for each
    direction. FreedomTX drives both high (inverted on the wire, what a
    CRSF or S.Port module expects); left floating, an ELRS module never
    answered (the radio, 2026-12-05)."""
    e.call("boardInitModulePorts")
    moder = e.periph.r32(GPIOB + GPIO_MODER)
    level = {}
    for value in e.periph.writes_to(GPIOB + GPIO_BSRR):
        for pin in (SPORT_TX_INV, SPORT_RX_INV):
            if value & (1 << pin):
                level[pin] = 1
            if value & (1 << (pin + 16)):
                level[pin] = 0
    for pin in (SPORT_TX_INV, SPORT_RX_INV):
        assert (moder >> (2 * pin)) & 3 == 1, f"PB{pin} is an output"
        assert level.get(pin) == 1, f"PB{pin} is high"


# -- XF's own view of the channels -----------------------------------------
# emu.XF_VERSIONS: read_channels scales the shared channels for the radio
# link (6.17: 12 channels, v*5/4 + 3750; 0x0630: 16 channels, v<<5 saturated
# to int16); channels_live returns XF's 'live' flag; shared_ptr is XF's
# pointer to the shared block; direct_sticks 0: channels 1-4 come from
# channels[].


def xf_scaled(values):
    """What XF's read_channels gives for the shared channel values."""
    xf = conftest.XF
    return [xf.scale(v) for v in (list(values) + [0] * xf.n_channels)[:xf.n_channels]]


def xf_start(e):
    run_xf_data_init(e)
    e.w32(xf_addr("shared_ptr"), SHARED)
    assert e.r8(xf_addr("direct_sticks")) == 0
    assert e.call(xf_addr("channels_live")) == 0


def xf_read_channels(e):
    """Run XF's routine; returns its scaled channels and its 'live' flag."""
    out = e.call(xf_addr("read_channels"))
    n = conftest.XF.n_channels
    return [e.r16(out + 2 * i) for i in range(n)], e.call(xf_addr("channels_live"))


def set_outputs(e, values):
    co = e.sym["channelOutputs"]
    for i in range(16):
        v = values[i] if i < len(values) else 0
        e.write(co + 2 * i, struct.pack("<h", v))


def shared_channels(e):
    return [e.s32(SHARED + OFF_CHANNELS + 4 * i) for i in range(16)]


def test_xf_holds_channels_back_until_5_to_8_move(shim):
    """What XF does with a model that only mixes the sticks, when the shared
    block gets the outputs as they are (the radio, 2026-12-05: link at 100%,
    receiver sends no channels)."""
    e = shim
    xf_start(e)
    for i, v in enumerate([100, -200, 300, -400]):
        e.w32(SHARED + OFF_CHANNELS + 4 * i, v)
    scaled, live = xf_read_channels(e)
    assert scaled[:4] == xf_scaled([100, -200, 300, -400])[:4]
    if xf_version().channels_live_from == 0:
        # 0x0630: channels 1-8 all count (loop from 0, 0x080C5A1E-0x080C5A46),
        # so a sticks-only model is live without the shim's channel-5 nudge
        assert live == 1, "XF 0x0630 counts channels 1-4 as live"
        return
    assert live == 0, "XF counts channels 1-4 as live"
    e.w32(SHARED + OFF_CHANNELS + 4 * 6, 1)      # channel 7, one step
    assert xf_read_channels(e)[1] == 1
    e.w32(SHARED + OFF_CHANNELS + 4 * 6, 0)
    assert xf_read_channels(e)[1] == 1, "never cleared"


def test_sticks_only_model_is_live_for_xf(drv, shim):
    e = shim
    xf_start(e)
    set_outputs(e, [100, -200, 300, -400])
    send(e, drv, crsf_frame(0xEE, 0x16, bytes(23)))
    assert shared_channels(e) == [100, -200, 300, -400, 1] + [0] * 11
    scaled, live = xf_read_channels(e)
    assert live == 1
    assert scaled == xf_scaled([100, -200, 300, -400, 1])


@pytest.mark.parametrize("ch", [4, 5, 6, 7])
@pytest.mark.parametrize("value", [-1024, -1, 1, 1024])
def test_channels_5_to_8_go_out_unchanged_when_one_is_set(drv, shim, ch, value):
    e = shim
    values = [0] * 16
    values[ch] = value
    set_outputs(e, values)
    send(e, drv, crsf_frame(0xEE, 0x16, bytes(23)))
    assert shared_channels(e) == values


def test_channel_5_returns_to_zero(drv, shim):
    """No value left behind from an earlier cycle."""
    e = shim
    set_outputs(e, [0, 0, 0, 0, 500])
    send(e, drv, crsf_frame(0xEE, 0x16, bytes(23)))
    set_outputs(e, [0, 0, 0, 0, 0, 300])
    send(e, drv, crsf_frame(0xEE, 0x16, bytes(23)))
    assert shared_channels(e)[4:8] == [0, 300, 0, 0]
    set_outputs(e, [])
    send(e, drv, crsf_frame(0xEE, 0x16, bytes(23)))
    assert shared_channels(e)[4:8] == [1, 0, 0, 0]


def test_other_channels_do_not_count_as_live(drv, shim):
    """Channels 1-4 and 9-16 do not set XF's flag: channel 5 still goes out as 1."""
    e = shim
    set_outputs(e, [1024, -1024, 512, -512, 0, 0, 0, 0, 700, 700, 700, 700, 9, 9, 9, 9])
    send(e, drv, crsf_frame(0xEE, 0x16, bytes(23)))
    assert shared_channels(e)[4:8] == [1, 0, 0, 0]
