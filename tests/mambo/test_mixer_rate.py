"""The mixer never runs faster than 500 Hz on the Mambo: XF takes about half
of the CPU (mixer_scheduler.h)."""

import pytest

INTERNAL, EXTERNAL = 0, 1
USB_JOYSTICK_MODE = 1


def period(e):
    return e.call("getMixerSchedulerPeriod") & 0xFFFF


@pytest.mark.parametrize("module", [INTERNAL, EXTERNAL])
@pytest.mark.parametrize("asked, used", [
    (850, 2000),     # EdgeTX's usual lower limit
    (1000, 2000),    # ELRS at 1000 Hz
    (2000, 2000),    # 500 Hz
    (4000, 4000),    # 250 Hz
    (60000, 50000),  # the upper limit is unchanged
])
def test_module_cannot_ask_for_more_than_500hz(e, module, asked, used):
    e.call("mixerSchedulerInit")
    e.call("mixerSchedulerSetPeriod", module, asked)
    assert period(e) == used


def test_usb_joystick_mode_runs_at_500hz(e):
    e.call("mixerSchedulerInit")
    e.stub("getSelectedUsbMode", lambda m, *a: USB_JOYSTICK_MODE)
    assert period(e) == 2000


def test_default_period_without_a_module(e):
    e.call("mixerSchedulerInit")
    e.stub("getSelectedUsbMode", lambda m, *a: 0)
    assert period(e) == 4000


# -- module timing frames (ModuleSyncStatus, telemetry.cpp) ------------------

@pytest.mark.parametrize("rate, lag, nominal", [
    (1000, 37, 2000),     # ELRS F1000: every other frame
    (1000, -120, 2000),
    (500, 50, 2000),      # a 2 kHz module: every 4th frame
    (2000, 300, 2000),    # ELRS 500 Hz
    (4000, -900, 4000),   # 250 Hz
])
def test_sync_never_stalls_the_mixer(e, rate, lag, nominal):
    """A module asking for less than 2000 us got 1000 us stored; each run was
    clamped to 2000 and 1000 taken off an int16 lag, which wrapped after ~33
    runs into one ~33 ms period (ELRS at 1000 Hz)."""
    status = e.call("getModuleSyncStatus", EXTERNAL)
    e.call("ModuleSyncStatus::update(unsigned short, short)", status, rate, lag & 0xFFFF)
    assert e.r16(status) == nominal
    periods = [e.call("ModuleSyncStatus::getAdjustedRefreshRate()", status) & 0xFFFF
               for _ in range(200)]
    assert min(periods) >= 2000
    assert max(periods) <= nominal + max(lag, 0)
    assert periods[-1] == nominal
