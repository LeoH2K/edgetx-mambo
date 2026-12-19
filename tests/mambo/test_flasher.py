"""tools/mambo_fw.py against the real TBS bootloader.

The bootloader (first 48K of the stock FIRMWARE.BIN) runs in the emulator in
update mode. Frames from tools/mambo_fw.py's Updater are pushed, as 64-byte
HID reports, into the ring its USB driver fills, and its own parser, router,
update state machine, CRC-32 check, sector erase and flash programming
handle them. Its replies are taken where the router hands them to the USB
driver. Only the USB stack init (needs the OTG core) and HAL_Delay (needs
SysTick interrupts) are stubbed.
"""

import os
import struct
import sys

import pytest
from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_SP, UC_ARM_REG_PC

import emu
from conftest import TBS_FIRMWARE, need

sys.path.insert(0, os.path.join(emu.ROOT, "tools"))
import mambo_fw as fw  # noqa: E402

IDR_PAGE_HELD = 0xFFFF & ~(1 << 12)
IDR_MENU_HELD = 0xFFFF & ~(1 << 13)

BL_USB_INIT = 0x08001E58       # USB device stack init
BL_DELAY = 0x080026F8          # HAL_Delay
BL_UPDATE_TICK = 0x08000ABC    # update state machine, called every main-loop pass
BL_USB_SEND = 0x08000728       # router -> USB port (frame, port)
BL_USB_RX_RING = 0x20002A64    # ring the USB OUT callback fills (size, head, tail, buffer)
BL_STATE = 0x2000027C
BL_FLAGS = 0x20000258          # main-loop mode: 2 = update, 4 = leave (USB off, start the firmware)
BL_JUMP_TO_APP = 0x080004FC

FLASH_CR = 0x40023C10
XF_PATTERN = bytes(range(256))
SECTOR_BASE = [0x08000000, 0x08004000, 0x08008000, 0x0800C000, 0x08010000] + \
              [0x08020000 + 0x20000 * i for i in range(7)]
SECTOR_SIZE = [0x4000] * 4 + [0x10000] + [0x20000] * 7

TICK_US = 10                   # emulated time per main-loop pass


class BootloaderLink:
    """mambo_fw link (send / recv) wired to the emulated bootloader."""

    def __init__(self, idr):
        need(TBS_FIRMWARE, "stock FIRMWARE.BIN")
        m = self.m = emu.Emulator(load_app=False, load_xf=False)
        with open(TBS_FIRMWARE, "rb") as f:
            self.stock = f.read()
        boot = self.stock[:0xC000]
        m.uc.mem_write(0x08000000, self.stock[:0xC0000])   # bootloader + FreedomTX
        m.uc.mem_write(fw.APP_END, XF_PATTERN * (0x40000 // 256))  # stands for XF
        m.uc.mem_map(0x00000000, 0x100000)
        m.uc.mem_write(0x00000000, boot)
        for port in range(5):
            m.periph.w32(0x40020000 + port * 0x400 + 0x10, idr)
        m.stub(BL_USB_INIT)
        m.stub(BL_DELAY)

        self.erased = []

        def on_write(uc, addr, value):
            if addr == FLASH_CR and value & (1 << 16) and value & 2:  # STRT with SER: sector erase
                s = (value >> 3) & 0xF
                self.erased.append(s)
                m.periph.w32(FLASH_CR, value & ~(1 << 16))   # STRT clears when the erase is done
                uc.mem_write(SECTOR_BASE[s], bytes([0xFF]) * SECTOR_SIZE[s])
        m.periph.on_write = on_write

        self.out = []        # replies not yet read
        self.got = []        # every reply
        self.sent = []

        def usb_send(_m, f, port, *_):
            n = _m.r8(f + 1)
            self.out.append(bytes(_m.read(f, n + 2)))
            self.got.append(self.out[-1])
        m.stub(BL_USB_SEND, usb_send)

        self.ticks = 0
        self.stop_after = 0
        self.skip = False

        def tick(uc, a, s, _):
            if self.skip:
                self.skip = False
                return
            self.ticks += 1
            if (self.out and self.stop_on_reply) or self.ticks >= self.stop_after:
                uc.emu_stop()
        m.uc.hook_add(UC_HOOK_CODE, tick, begin=BL_UPDATE_TICK, end=BL_UPDATE_TICK)

        self.started_app = False

        def jump(uc, a, s, _):
            self.started_app = True
            uc.emu_stop()
        m.uc.hook_add(UC_HOOK_CODE, jump, begin=BL_JUMP_TO_APP, end=BL_JUMP_TO_APP)

        # flash as it is before the update (bootloader code with the stubs above)
        self.boot_before = self.flash(0x08000000, 0xC000)

        # boot up to the first pass of the update loop
        sp, reset = struct.unpack_from("<II", boot, 0)
        m.set_reg(UC_ARM_REG_SP, sp)
        self.stop_after = 1
        self.stop_on_reply = True
        m.uc.emu_start(reset, 0xFFFFFFFF, count=10_000_000)
        self.in_loop = m.reg(UC_ARM_REG_PC) == BL_UPDATE_TICK

    # emulated clock for the Updater
    def clock(self):
        return self.ticks * TICK_US / 1e6

    def send(self, f, report=64):
        self.sent.append(f)
        data = f + bytes(report - len(f))          # one HID OUT report, zero padded
        m = self.m
        size, head = struct.unpack("<HH", m.read(BL_USB_RX_RING, 4))
        buf = m.r32(BL_USB_RX_RING + 8)
        for b in data:
            m.w8(buf + (head & (size - 1)), b)
            head = (head + 1) & 0xFFFF
        m.w16(BL_USB_RX_RING + 2, head)
        # USB delivers one report per 1 ms frame; the main loop drains the ring meanwhile
        self.run(1000 // TICK_US, stop_on_reply=False)

    def run(self, ticks, stop_on_reply=True):
        if self.started_app:
            return
        self.stop_after = self.ticks + max(1, ticks)
        self.stop_on_reply = stop_on_reply
        self.skip = True
        self.m.uc.emu_start(BL_UPDATE_TICK | 1, 0xFFFFFFFF, count=200_000_000)

    def recv(self, timeout):
        if not self.out:
            self.run(int(timeout * 1e6 / TICK_US))
        return self.out.pop(0) if self.out else None

    def flash(self, a, n):
        return bytes(self.m.uc.mem_read(a, n))


@pytest.fixture
def page():
    link = BootloaderLink(IDR_PAGE_HELD)
    assert link.in_loop, "bootloader did not reach its update loop"
    return link


@pytest.fixture
def menu():
    link = BootloaderLink(IDR_MENU_HELD)
    assert link.in_loop, "bootloader did not reach its update loop"
    return link


def updater(link, log=None):
    return fw.Updater(link, log=(log.append if log is not None else (lambda s: None)), clock=link.clock)


def test_image(seed=1, size=20_000):
    """A small valid radio image: vector table + pseudo-random body."""
    import random
    r = random.Random(seed)
    body = bytearray(r.randbytes(size))
    struct.pack_into("<II", body, 0, 0x20020000, fw.APP_BASE + 0x101)
    return fw.pack(bytes(body), 0x020C)


test_image.__test__ = False


# -- device info -------------------------------------------------------------

def test_page_mode_answers_as_radio(page):
    info = updater(page).device_info()
    assert info is not None
    assert (info.origin, info.hwid & fw.HWID_MASK, info.mode) == (fw.ADDR_RADIO, fw.HWID_RADIO, "PAGE")


def test_menu_mode_answers_as_xf(menu):
    info = updater(menu).device_info()
    assert info is not None
    assert (info.origin, info.hwid & fw.HWID_MASK, info.mode) == (fw.ADDR_XF, fw.HWID_XF, "MENU")


def wifi_answers_first(link):
    """The Mambo's WiFi module (CRSF 0x12, HW ID 0x38001) also answers the
    broadcast ping, sometimes before the bootloader (seen on the radio)."""
    send = link.send
    wifi = fw.frame(fw.T_DEVICE_INFO, fw.ADDR_HOST, 0x12,
                    b"Mambo Wifi\0" + struct.pack(">III", 0x003A41D6, 0x00038001, 0x129) + bytes([0, 1]))

    def send_and_wifi(f, report=64):
        if f[2] == fw.T_PING:
            link.out.append(wifi)
            link.got.append(wifi)
        send(f, report)
    link.send = send_and_wifi


def test_other_devices_answering_the_ping_are_skipped(page):
    wifi_answers_first(page)
    up = updater(page)
    info = up.device_info()
    assert info.mode == "PAGE" and info.origin == fw.ADDR_RADIO
    assert up.others[0x12].name == "Mambo Wifi" and up.others[0x12].mode == "?"


def test_flash_with_wifi_on_the_bus(page):
    wifi_answers_first(page)
    log = []
    image = test_image()
    updater(page, log).flash(image)
    check_flashed(page, image)
    assert any("Mambo Wifi" in s for s in log)


def test_only_other_devices_answering_is_refused(page):
    """If the bootloader itself never answers, nothing but pings is sent."""
    wifi_answers_first(page)
    up = updater(page)
    recv = page.recv

    def recv_without_bootloader(timeout):   # bootloader replies never reach USB
        f = recv(timeout)
        while f is not None and f[4] in (fw.ADDR_RADIO, fw.ADDR_XF):
            f = recv(timeout)
        return f
    page.recv = recv_without_bootloader
    with pytest.raises(fw.UpdateError, match="bootloader did not answer"):
        up.flash(test_image())
    assert all(f[2] == fw.T_PING for f in page.sent) and page.erased == []


def test_ping_changes_nothing(page):
    before = page.flash(0x08000000, 0x100000)
    updater(page).device_info()
    page.run(50_000)
    assert page.erased == [] and page.m.r8(BL_STATE) == 0
    assert page.flash(0x08000000, 0x100000) == before


# -- full update ----------------------------------------------------------------

def check_flashed(link, image):
    n = len(image.content)
    assert link.flash(fw.APP_BASE, n) == image.content
    assert link.flash(fw.APP_BASE + n, fw.APP_MAX - n) == bytes([0xFF]) * (fw.APP_MAX - n), (
        "rest of the window erased, no left-over bytes")
    assert link.flash(0x08000000, 0xC000) == link.boot_before, "bootloader must be untouched"
    assert link.flash(fw.APP_END, 0x40000) == XF_PATTERN * (0x40000 // 256), "XF must be untouched"


def test_flash_small_image(page):
    image = test_image()
    log = []
    crc = updater(page, log).flash(image)
    assert crc == fw.content_crc32(image.content)
    assert sorted(set(page.erased)) == [3, 4, 5, 6, 7, 8, 9], "PAGE erases sectors 3-9 only"
    check_flashed(page, image)
    assert any(f[2] == fw.T_FW_UPDATE and f[5] == fw.FW_FINISHED for f in page.got), "radio reported success"
    assert "PAGE mode" in log[0]


@pytest.mark.parametrize("size", [0x1800, 0x1800 + 1, 0x1800 + 48, 0x1800 * 2 - 43, 0x1800 * 2])
def test_flash_range_edges(page, size):
    """Last range short or full, last chunk short or full."""
    image = test_image(seed=size, size=size)
    updater(page).flash(image)
    check_flashed(page, image)


def test_flash_edgetx_image(page):
    need(emu.BIN_PATH, "build/mambo/firmware.bin")
    with open(emu.BIN_PATH, "rb") as f:
        image = fw.pack(f.read(), fw.edgetx_version())
    updater(page).flash(image)
    check_flashed(page, image)


def test_flash_freedomtx_restore(page):
    image = fw.pack(fw.freedomtx_restore_image(page.stock), 0)
    page.m.uc.mem_write(fw.APP_BASE, b"\x00" * 0x1000)   # pretend EdgeTX was there
    updater(page).flash(image)
    check_flashed(page, image)
    stock = page.stock[fw.APP_BASE - 0x08000000:fw.APP_END - 0x08000000]
    code = len(stock.rstrip(bytes([0xFF])))
    assert page.flash(fw.APP_BASE, code) == stock[:code], "FreedomTX code back byte for byte"


def test_lost_data_frames_are_resent(page):
    """Drop some data frames: the radio reports them missing, they are resent."""
    image = test_image(size=0x1800 * 2)
    send = page.send
    dropped = []

    def lossy(f, report=64):
        if f[2] == fw.T_FW_UPDATE and f[5] == fw.FW_DATA and f[6] in (0, 7, 127) and len(dropped) < 6:
            dropped.append(f[6])
            return
        send(f, report)
    page.send = lossy
    updater(page).flash(image)
    assert dropped
    check_flashed(page, image)


# -- refusals ---------------------------------------------------------------------

def test_menu_mode_is_refused_before_anything_is_sent(menu):
    with pytest.raises(fw.UpdateError, match="MENU mode"):
        updater(menu).flash(test_image())
    assert all(f[2] == fw.T_PING for f in menu.sent), "only pings may be sent"
    assert menu.erased == []


def test_bootloader_itself_rejects_radio_header_in_menu_mode(menu):
    """Second line of defence: even if the mode check were bypassed, the
    bootloader in MENU mode refuses a radio (0x41000) header and erases nothing."""
    image = test_image()
    up = updater(menu)
    up.require_page_mode = lambda: None
    with pytest.raises(fw.UpdateError, match="did not accept"):
        up.flash(image)
    menu.run(100_000)
    assert menu.erased == []
    assert menu.flash(fw.APP_END, 0x40000) == XF_PATTERN * (0x40000 // 256)


def usb_drops_at_restart(link):
    """What the real radio did (2026-12-04): its last frames (ask [0,0] and
    "finished") never reach the PC, and USB goes away when the bootloader
    starts the firmware."""
    recv = link.recv

    def recv_like_radio(timeout):
        while True:
            f = recv(timeout)
            if link.started_app:
                raise fw.LinkGone("USB read failed (error 1167): the radio left USB")
            if f is None:
                return None
            final = f[2] == fw.T_FW_UPDATE and (f[5] == fw.FW_FINISHED or
                                                 (f[5] == fw.FW_ASK and f[6:14] == bytes(8)))
            if not final:
                return f
    link.recv = recv_like_radio


def test_restart_after_last_range_is_success(page):
    usb_drops_at_restart(page)
    image = test_image(size=0x1800 * 3 + 100)
    up = updater(page)
    up.flash(image)
    assert up.restarted
    assert page.m.r8(BL_FLAGS) == 4, "the bootloader chose to leave update mode"
    check_flashed(page, image)


def test_usb_lost_before_last_range_is_an_error(page):
    image = test_image(size=0x1800 * 3 + 100)
    recv = page.recv
    calls = []

    def unplugged_mid_way(timeout):
        f = recv(timeout)
        if f is not None and f[2] == fw.T_FW_UPDATE and f[5] == fw.FW_ASK and f[6:10] == struct.pack(">I", 0x1800):
            calls.append(f)
            raise fw.LinkGone("USB read failed (error 1167): the radio left USB")
        return f
    page.recv = unplugged_mid_way
    with pytest.raises(fw.UpdateError, match="middle of the update"):
        updater(page).flash(image)
    assert calls


def test_bad_crc_is_reported(page):
    """A wrong CRC-32 in the header: the radio refuses the image at the end."""
    image = test_image()
    real = fw.content_crc32
    fw.content_crc32 = lambda c: real(c) ^ 1
    try:
        with pytest.raises(fw.UpdateError, match="CRC-32"):
            updater(page).flash(image)
    finally:
        fw.content_crc32 = real


@pytest.mark.parametrize("hwid", [fw.HWID_XF, 0x00012300])
def test_wrong_hardware_id_refused(page, hwid):
    image = test_image()
    image.hwid = hwid
    with pytest.raises(fw.FirmwareError):
        updater(page).flash(image)
    assert page.sent == []


def test_image_smaller_than_first_range_refused():
    body = bytearray(0x1000)
    struct.pack_into("<II", body, 0, 0x20020000, fw.APP_BASE + 0x101)
    with pytest.raises(fw.FirmwareError, match="at least"):
        fw.pack(bytes(body), 0)


def test_images_are_padded_to_program_blocks():
    image = test_image(size=0x1800 + 1)
    assert len(image.content) == 0x1A00 and image.content[0x1801:] == bytes(0x1FF)


def test_crc_or_quirk_and_why_padding_is_zero():
    """The bootloader's CRC forgets everything before 32 one-bits: two
    different images ending in 4 x 0xFF get the same CRC. Zero padding keeps
    the end-of-transfer check meaningful."""
    a, b = bytes(range(256)) * 30, bytes(reversed(range(256))) * 30
    ff = bytes([0xFF]) * 4
    assert fw.content_crc32(a + ff) == fw.content_crc32(b + ff)
    one = bytes([1])
    assert fw.content_crc32(fw.pad_to_block(a + one)) != fw.content_crc32(fw.pad_to_block(b + one))


def test_xf_window_overrun_refused():
    body = bytearray(fw.APP_MAX + 4)
    struct.pack_into("<II", body, 0, 0x20020000, fw.APP_BASE + 0x201)
    with pytest.raises(fw.FirmwareError, match="737280"):
        fw.pack(bytes(body), 0)


def test_image_linked_elsewhere_refused():
    body = bytearray(0x2000)
    struct.pack_into("<II", body, 0, 0x20020000, 0x08000201)   # linked at 0x08000000
    with pytest.raises(fw.FirmwareError, match="reset vector"):
        fw.pack(bytes(body), 0)


# -- file format --------------------------------------------------------------------

def test_file_round_trip():
    image = test_image()
    data = image.to_bytes()
    assert data[:11] == struct.pack(">BIHI", 0, 0x00041000, 0x020C, len(image.content))
    back = fw.Firmware.from_bytes(data)
    assert (back.hwid, back.fwid, back.content) == (image.hwid, image.fwid, image.content)
    with pytest.raises(fw.FirmwareError, match="crc8"):
        fw.Firmware.from_bytes(data[:-1] + bytes([data[-1] ^ 1]))


def test_agent_xf_file_parses_and_is_refused():
    """The cached Agent file uses the same format (validates our parser) and
    is refused as an XF image."""
    path = os.path.join(emu.ROOT, "re", "agent_fw", "f_000001")
    need(path, "Agent cached XF file")
    with open(path, "rb") as f:
        xf = fw.Firmware.from_bytes(f.read())
    assert xf.hwid & fw.HWID_MASK == fw.HWID_XF
    with pytest.raises(fw.FirmwareError, match="MENU"):
        fw.check_radio_firmware(xf)


# -- receiver firmware for XF's over-the-air update (mambo_fw.py ota) ---------------------

OTA_DOWNLOAD = os.path.join(emu.ROOT, "re", "agent_fw", "f_000002")          # TBS 0x000B60xx_0x0611.bin
OTA_ON_CARD = os.path.join(emu.ROOT, "re", "sd_card_2026-12-18", "B60_0611.bin")  # written by FreedomTX + Agent


def test_ota_file_is_what_freedomtx_and_agent_put_on_the_card():
    if not (os.path.exists(OTA_DOWNLOAD) and os.path.exists(OTA_ON_CARD)):
        pytest.skip("needs the TBS download and the SD card copy")
    with open(OTA_DOWNLOAD, "rb") as f:
        name, data = fw.ota_file(fw.Firmware.from_bytes(f.read()))
    with open(OTA_ON_CARD, "rb") as f:
        assert data == f.read()
    assert name == "B60_0611.bin"


def test_ota_file_layout():
    content = bytes(range(256)) * 3
    name, data = fw.ota_file(fw.Firmware(0, 0x000B6001, 0x0630, content))
    assert name == "B60_0630.bin"
    assert data[:11] == struct.pack(">BIHI", 0, 0x000B6001, 0x0630, len(content))
    assert data[11] == fw.crc8_d5(data[:11])
    assert data[12:-1] == content and data[-1] == fw.crc8_d5(content)


@pytest.mark.parametrize("hwid", [0x00041001, 0x000B1001])
def test_ota_refuses_radio_and_tracer_tx_files(hwid):
    with pytest.raises(fw.FirmwareError):
        fw.ota_file(fw.Firmware(0, hwid, 0x0630, bytes(16)))
