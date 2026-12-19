"""A new model on the Mambo has a channel for every control, as with the TBS
firmware: CH1-4 sticks, CH5-10 switches SA-SF, CH11-12 pots S1-S2
(model_init.cpp setDefaultMixes). XF sends channels 1-12 to the receiver."""

import struct

import pytest

def mix(e, i):
    """destCh, srcRaw, weight, flightModes of mix line i."""
    a = e.call("mixAddress", i)
    w0, w1, w2 = struct.unpack("<HHI", e.read(a, 8))
    dest = w0 & 0x1F
    src = (w0 >> 5) & 0x3FF
    if src & 0x200:
        src -= 0x400
    weight = w2 & 0x7FF
    flight_modes = (w1 >> 6) & 0x1FF
    return dest, src, weight, flight_modes


@pytest.fixture
def new_model(e):
    g = e.sym["g_model"]
    e.write(g, bytes(e.sym.size("g_model")))
    # set by adcInit() at boot, before any model is loaded (board.cpp)
    e.w32(e.sym["_hal_adc_inputs"], e.sym["_hal_inputs"])
    e.call("setDefaultMixes()")
    return e


def name_of(e, src):
    p = e.call("getSourceString(long, bool)", src, 1)
    raw = e.read(p, 16)
    # switch names start with a 2-byte switch symbol from the LCD font
    return bytes(b for b in raw.split(b"\0")[0] if 0x20 <= b < 0x7F).decode()


def test_every_one_of_12_channels_has_a_mix(new_model):
    e = new_model
    lines = [mix(e, i) for i in range(12)]
    assert [d for d, *_ in lines] == list(range(12))
    assert all(w == 100 for _, _, w, _ in lines)
    assert all(fm == 0 for *_, fm in lines), "active in every flight mode"
    assert mix(e, 12)[1] == 0, "nothing after CH12"


def test_sticks_then_switches_then_pots(new_model):
    e = new_model
    srcs = [mix(e, i)[1] for i in range(12)]
    assert srcs[:4] == [1, 2, 3, 4]              # inputs I1-I4 (the sticks)
    names = [name_of(e, s) for s in srcs[4:]]
    assert names[:6] == ["SA", "SB", "SC", "SD", "SE", "SF"]
    assert names[6:] == ["S1", "S2"]                # the pots
    assert srcs[4] + 5 == srcs[9]                 # SA .. SF in order
