"""TBS Mambo firmware files and USB flasher (PAGE mode only).

The TBS bootloader (0x08000000-0x0800BFFF, never written) updates one of two
flash windows, chosen by the key held while the radio is switched on:

    PAGE  -> radio firmware window 0x0800C000-0x080BFFFF (FreedomTX, or EdgeTX)
             CRSF address 0xEA, hardware ID 0x41001 (FREEDOMTX_MAMBO)
    MENU  -> XF window 0x080C0000-0x080FFFFF (TBS Tracer TX firmware)
             CRSF address 0xEE, hardware ID 0xB1001 (TRACER_MAMBO_TX)

This tool only ever talks to PAGE mode, and only sends images that start at
0x0800C000 and fit below 0x080C0000.

File format (TBS Agent "firmware file", all fields big-endian):
    u8 type | u32 hardware id | u16 firmware id | u32 length N | N bytes | u8 crc8
crc8 = poly 0xD5, init 0, over every byte before it.

USB protocol (CRSF frames in 64-byte HID reports, VID 04D8 PID F94C), as
TBS Agent 4.5.4 and the bootloader (FUN_08000828 / FUN_08000abc) implement it:
    host -> 0x28 ping                    radio -> 0x29 device info
    host -> 0x38/0x01 header (type, hwid, fwid, length, crc32)
                                         radio -> 0x38/0x07 erase progress ...
                                         radio -> 0x38/0x02 ask for bytes [start, end)
    host -> 0x38/0x03 data (chunk id, chunk count, 48 bytes) per chunk
    host -> 0x38/0x04 range done
                                         radio -> 0x38/0x05 range report (missing chunks)
                                                  or 0x38/0x02 next range
    ... until                            radio -> 0x38/0x02 [0, 0] and 0x38/0x06 finished
The radio checks a CRC-32 of the whole content before it accepts the update.

Usage (from the project root):
    tools\\venv\\Scripts\\python.exe tools\\mambo_fw.py pack            # build\\mambo\\edgetx_mambo.bin
    tools\\venv\\Scripts\\python.exe tools\\mambo_fw.py restore         # build\\mambo\\freedomtx_restore.bin
    tools\\venv\\Scripts\\python.exe tools\\mambo_fw.py ota FILE --sd E:\\  # receiver FW for XF's OTA update
    tools\\venv\\Scripts\\python.exe tools\\mambo_fw.py check FILE
    tools\\venv\\Scripts\\python.exe tools\\mambo_fw.py info            # radio in PAGE mode, read only
    tools\\venv\\Scripts\\python.exe tools\\mambo_fw.py flash FILE
"""

import argparse
import os
import re
import struct
import sys
import time


ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

APP_BASE = 0x0800C000
APP_END = 0x080C0000              # XF window starts here: never written
APP_MAX = APP_END - APP_BASE      # 720 KB

HWID_MASK = 0xFFFFFF00
HWID_RADIO = 0x00041000           # FREEDOMTX_MAMBO (PAGE mode)
HWID_XF = 0x000B1000              # TRACER_MAMBO_TX (MENU mode)
ADDR_RADIO = 0xEA                 # bootloader address in PAGE mode
ADDR_XF = 0xEE                    # bootloader address in MENU mode
ADDR_HOST = 0x10                  # CRSF "USB" address, as TBS Agent uses

CRSF_SYNC = 0xC8
T_PING, T_DEVICE_INFO, T_FW_UPDATE = 0x28, 0x29, 0x38
FW_HEADER, FW_ASK, FW_DATA, FW_RANGE_DONE = 0x01, 0x02, 0x03, 0x04
FW_RANGE_REPORT, FW_FINISHED, FW_ERASE_PROGRESS = 0x05, 0x06, 0x07
CHUNK = 48                        # bytes per data frame
MAX_CHUNKS_PER_RANGE = 128        # 0x1800-byte ranges
MIN_IMAGE = 0x1800                # first range is always 0x1800 bytes
PROGRAM_BLOCK = 512               # bootloader programs flash in 512-byte blocks

USB_VID, USB_PID = 0x04D8, 0xF94C


class FirmwareError(Exception):
    pass


class UpdateError(Exception):
    pass


class LinkGone(UpdateError):
    """The radio left USB (unplugged, or the bootloader started the firmware)."""


ERROR_GEN_FAILURE, ERROR_DEVICE_NOT_CONNECTED = 31, 1167


def _usb_error(what, err):
    if err in (ERROR_GEN_FAILURE, ERROR_DEVICE_NOT_CONNECTED):
        return LinkGone(f"USB {what} failed (error {err}): the radio left USB")
    return UpdateError(f"USB {what} failed (error {err})")


# --------------------------------------------------------------------------
# checksums

def crc8_d5(data, crc=0):
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ 0xD5) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


def content_crc32(content):
    """CRC the TBS bootloader checks over the whole content (FUN_08000eb2 /
    FUN_08000ebc / FUN_08000efc): init ~0, poly 0x04C11DB7, bit-reversed
    input bytes fed MSB first, result bit-reversed and inverted.

    The feedback is taken when the CRC's top bit OR the data bit is set (not
    XOR as in the usual CRC-32): the bootloader compares (byte & 0x80) with
    (crc >> 8 & 0x800000), which are only equal when both are 0. TBS Agent's
    CRC32_FW_UPDATE_LEGACY has the same quirk and uses it for the Mambo.
    Verified against the real bootloader code in tests/mambo/test_flasher.py;
    the usual CRC-32 (zlib) is rejected by the radio."""
    crc = 0xFFFFFFFF
    for b in content:
        b = _REV8[b]
        for _ in range(8):
            if crc & 0x80000000 or b & 0x80:
                crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF
            else:
                crc = (crc << 1) & 0xFFFFFFFF
            b = (b << 1) & 0xFF
    return (_rev32(crc) ^ 0xFFFFFFFF) & 0xFFFFFFFF


_REV8 = [int(f"{i:08b}"[::-1], 2) for i in range(256)]


def _rev32(x):
    return (_REV8[x & 0xFF] << 24) | (_REV8[x >> 8 & 0xFF] << 16) | (_REV8[x >> 16 & 0xFF] << 8) | _REV8[x >> 24]


# --------------------------------------------------------------------------
# firmware files

class Firmware:
    def __init__(self, ftype, hwid, fwid, content):
        self.type, self.hwid, self.fwid, self.content = ftype, hwid, fwid, bytes(content)

    def to_bytes(self):
        head = struct.pack(">BIHI", self.type, self.hwid, self.fwid, len(self.content))
        body = head + self.content
        return body + bytes([crc8_d5(body)])

    @classmethod
    def from_bytes(cls, data):
        if len(data) < 12:
            raise FirmwareError("file too short for a TBS firmware header")
        ftype, hwid, fwid, length = struct.unpack_from(">BIHI", data, 0)
        if len(data) != 11 + length + 1:
            raise FirmwareError(f"length field says {length} bytes of content, file has {len(data) - 12}")
        if crc8_d5(data[:-1]) != data[-1]:
            raise FirmwareError("file checksum (crc8) is wrong")
        return cls(ftype, hwid, fwid, data[11:11 + length])

    @property
    def version(self):
        return f"{self.fwid >> 8}.{self.fwid & 0xFF}"


def check_radio_image(content):
    """Refuse anything that is not a radio-window image starting at 0x0800C000."""
    n = len(content)
    if n < MIN_IMAGE:
        # the bootloader always asks for (and CRCs) a whole first range of 0x1800 bytes
        raise FirmwareError(f"image is {n} bytes; the bootloader needs at least {MIN_IMAGE}")
    if n > APP_MAX:
        raise FirmwareError(f"image is {n} bytes; the radio window holds {APP_MAX} "
                            "(it must end below the XF firmware at 0x080C0000)")
    sp, reset = struct.unpack_from("<II", content, 0)
    if not (0x10000000 < sp <= 0x10010000 or 0x20000000 < sp <= 0x20020000):
        raise FirmwareError(f"initial stack pointer 0x{sp:08X} is not in RAM: not a firmware image")
    if not reset & 1 or not (APP_BASE + 4 <= (reset & ~1) < APP_BASE + n):
        raise FirmwareError(f"reset vector 0x{reset:08X} is not inside this image at 0x{APP_BASE:08X}: "
                            "the image was not linked for the radio window")


def check_radio_firmware(fw):
    if fw.hwid & HWID_MASK == HWID_XF:
        raise FirmwareError("this is a Tracer (XF) firmware file: it is flashed in MENU mode, "
                            "which this tool never uses")
    if fw.hwid & HWID_MASK != HWID_RADIO:
        raise FirmwareError(f"hardware ID 0x{fw.hwid:08X} is not the Mambo radio (0x{HWID_RADIO:08X})")
    check_radio_image(fw.content)


def edgetx_version():
    try:
        with open(os.path.join(ROOT, "edgetx", "CMakeLists.txt"), encoding="utf-8") as f:
            text = f.read()
        major = int(re.search(r'set\(VERSION_MAJOR "(\d+)"\)', text).group(1))
        minor = int(re.search(r'set\(VERSION_MINOR "(\d+)"\)', text).group(1))
        return (major << 8) | minor
    except (OSError, AttributeError):
        return 0


def pad_to_block(image):
    """Pad to the bootloader's 512-byte program block: it programs whole
    blocks, and the bytes after the end of a short last block would be left
    over from the block before.

    The padding is 0x00, not 0xFF: with the bootloader's CRC (see
    content_crc32) every 1 data bit forces the feedback step, so 32 one-bits
    in a row make the CRC forget everything before them, and the radio's
    end-of-transfer check would then pass for any content."""
    return image + bytes(-len(image) % PROGRAM_BLOCK)


def pack(image, fwid):
    image = pad_to_block(image)
    check_radio_image(image)
    fw = Firmware(0, HWID_RADIO, fwid, image)
    check_radio_firmware(fw)
    return fw


def freedomtx_restore_image(stock):
    """App part of the stock FIRMWARE.BIN (0x0800C000-0x080BFFFF), with the
    erased tail cut off. Flashing it gives back the stock code; at most 511
    unused bytes after it read 0x00 instead of 0xFF (padding)."""
    if len(stock) < APP_END - 0x08000000:
        raise FirmwareError("FIRMWARE.BIN is shorter than the radio window")
    app = pad_to_block(stock[APP_BASE - 0x08000000:APP_END - 0x08000000].rstrip(b"\xFF"))
    check_radio_image(app)
    return app


# Receiver firmware for over-the-air updates. XF (the Tracer TX firmware)
# looks for it on the SD card as /CROSSFIRE/OTA/<hw>_<ver>.bin
# ("%s%03X_%04X.bin", hw = hardware ID >> 8: FUN_080c4998 in XF 0x0630) and
# says "Missing file. Reload TX FW" when bind finds the receiver on another
# version and the file is not there. FreedomTX + Agent write it; EdgeTX does
# not, so this command makes it from the TBS download.
OTA_HWIDS = (0x00011000, 0x000B6000)   # the hardware IDs XF accepts for OTA files
OTA_DIR = "CROSSFIRE/OTA"


def ota_file(fw):
    """(name, bytes) of the SD card copy of a receiver firmware file.

    Layout, as XF reads it (FUN_080c49d4: 12-byte header, CRC8 of the first
    11) and as FreedomTX + Agent left B60_0611.bin on the card (byte for byte
    against the TBS download 0x000B60xx_0x0611.bin):
        type | hardware id | version | length N   (the download's 11 bytes)
        crc8(those 11 bytes) | N bytes content | crc8(content)
    The download instead ends with one crc8 over header + content."""
    if fw.type != 0 or fw.hwid & HWID_MASK not in OTA_HWIDS:
        raise FirmwareError(f"hardware ID 0x{fw.hwid:08X} is not a receiver firmware XF updates over the air "
                            "(0x000B60xx Tracer receivers, 0x000110xx Crossfire receivers)")
    head = struct.pack(">BIHI", fw.type, fw.hwid, fw.fwid, len(fw.content))
    data = head + bytes([crc8_d5(head)]) + fw.content + bytes([crc8_d5(fw.content)])
    return f"{fw.hwid >> 8:03X}_{fw.fwid:04X}.bin", data


def describe(fw):
    sp, reset = struct.unpack_from("<II", fw.content, 0)
    return (f"type {fw.type}, hardware ID 0x{fw.hwid:08X}, version {fw.version} (0x{fw.fwid:04X}), "
            f"{len(fw.content)} bytes -> 0x{APP_BASE:08X}-0x{APP_BASE + len(fw.content) - 1:08X}, "
            f"SP 0x{sp:08X}, reset 0x{reset:08X}, crc32 0x{content_crc32(fw.content):08X}")


# --------------------------------------------------------------------------
# CRSF frames

def frame(ftype, dst, org, payload=b""):
    body = bytes([ftype, dst, org]) + bytes(payload)
    return bytes([CRSF_SYNC, len(body) + 1]) + body + bytes([crc8_d5(body)])


def parse_frame(data):
    """A frame at the start of `data` (any first byte: the bootloader puts
    the destination address there), or None."""
    if len(data) < 4:
        return None
    n = data[1]
    if n < 2 or n > 62 or len(data) < n + 2:
        return None
    f = bytes(data[:n + 2])
    return f if crc8_d5(f[2:-1]) == f[-1] else None


class DeviceInfo:
    def __init__(self, f):
        self.origin = f[4]
        p = f[5:-1]
        end = p.index(0) if 0 in p else len(p)
        self.name = p[:end].decode("latin-1")
        rest = p[end + 1:]
        self.serial, self.hwid, self.fwid = struct.unpack_from(">III", rest, 0) if len(rest) >= 12 else (0, 0, 0)

    @property
    def mode(self):
        if self.origin == ADDR_RADIO and self.hwid & HWID_MASK == HWID_RADIO:
            return "PAGE"
        if self.origin == ADDR_XF or self.hwid & HWID_MASK == HWID_XF:
            return "MENU"
        return "?"

    def __str__(self):
        return (f"'{self.name}' at 0x{self.origin:02X}, hardware ID 0x{self.hwid:08X}, "
                f"firmware ID 0x{self.fwid:08X}, serial 0x{self.serial:08X} -> {self.mode} mode")


# --------------------------------------------------------------------------
# update protocol (link: send(frame) / recv(timeout) -> frame or None)

class Updater:
    def __init__(self, link, log=print, progress=None, clock=time.monotonic):
        self.link, self.log, self.clock = link, log, clock
        self.progress = progress or (lambda what, pct: None)

    def _recv_fw(self, timeout):
        """Next 0x38 frame from the radio address, or None on timeout."""
        deadline = self.clock() + timeout
        while True:
            left = deadline - self.clock()
            if left <= 0:
                return None
            f = self.link.recv(left)
            if f is None:
                return None
            if f[2] == T_FW_UPDATE and f[4] == ADDR_RADIO and len(f) >= 7:
                return f

    def device_info(self, timeout=1.0, tries=3):
        """Device info of the bootloader itself (from 0xEA or 0xEE).

        The ping is a broadcast: the bootloader also passes it to the radio's
        other CRSF devices (the Mambo's WiFi module answers from 0x12), in no
        fixed order. Their answers are kept in self.others and skipped."""
        self.others = {}
        for _ in range(tries):
            self.link.send(frame(T_PING, 0x00, ADDR_HOST))
            deadline = self.clock() + timeout
            while (left := deadline - self.clock()) > 0:
                f = self.link.recv(left)
                if f is None:
                    break
                if f[2] != T_DEVICE_INFO or len(f) < 7:
                    continue
                info = DeviceInfo(f)
                if info.origin in (ADDR_RADIO, ADDR_XF):
                    return info
                self.others[info.origin] = info
        return None

    def require_page_mode(self):
        info = self.device_info()
        for other in self.others.values():
            self.log(f"also on the bus: {other}")
        if info is None:
            raise UpdateError("the bootloader did not answer. Switch the radio off, hold PAGE, switch it on, "
                              "keep PAGE held for 2 s, then plug in USB")
        self.log(f"radio: {info}")
        if info.mode == "MENU":
            raise UpdateError("the radio is in MENU mode (Tracer/XF update). Nothing was sent. Unplug USB, "
                              "switch off, and start again holding PAGE instead")
        if info.mode != "PAGE":
            raise UpdateError("not a Mambo bootloader in PAGE mode. Nothing was sent")
        return info

    def flash(self, fw, erase_timeout=30.0, reply_timeout=2.0, retries=10):
        check_radio_firmware(fw)
        content = fw.content
        total = len(content)
        self.require_page_mode()

        crc = content_crc32(content)
        self.link.send(frame(T_FW_UPDATE, ADDR_RADIO, ADDR_HOST,
                             struct.pack(">BBIHII", FW_HEADER, fw.type, fw.hwid, fw.fwid, total, crc)))
        # the radio erases the window, then asks for the first range
        f = self._recv_fw(3.0)
        if f is None:
            raise UpdateError("the radio did not accept the update header. Nothing was erased")
        deadline = self.clock() + erase_timeout
        while f is None or f[5] != FW_ASK:
            if f is not None and f[5] == FW_ERASE_PROGRESS:
                self.progress("erase", f[6])
            if self.clock() > deadline:
                raise UpdateError("timed out while the radio erased its flash")
            f = self._recv_fw(deadline - self.clock())

        self.final_range_sent = False
        self.restarted = False
        try:
            while True:
                start, end = struct.unpack_from(">II", f, 6)
                if (start, end) == (0, 0):
                    break                                   # all ranges in, CRC good
                if start % CHUNK or not (start < end <= total) or \
                        (end - start + CHUNK - 1) // CHUNK > MAX_CHUNKS_PER_RANGE:
                    raise UpdateError(f"the radio asked for an unexpected range 0x{start:X}-0x{end:X}")
                self.progress("write", 100 * start // total)
                f = self._send_range(content, start, end, total, reply_timeout, retries)

            # the radio repeats "finished" for a while, then starts the new firmware
            end_by = self.clock() + 3.0
            while self.clock() < end_by:
                g = self._recv_fw(end_by - self.clock())
                if g is None or g[5] == FW_FINISHED:
                    break
        except LinkGone:
            # In update mode the bootloader only drops USB on its success path:
            # CRC good (state 7), then USB off and a jump to the new firmware.
            # Its "finished" frames may not make it out before that.
            if not self.final_range_sent:
                raise UpdateError("the radio left USB in the middle of the update. Its radio window is partly "
                                  "written: put it back in PAGE mode and run flash again")
            self.restarted = True
            self.log("\nthe radio left USB right after the last range: the bootloader only does that once "
                     "its CRC check has passed, to start the new firmware")
        self.progress("write", 100)
        return crc

    def _send_range(self, content, start, end, total, reply_timeout, retries):
        count = (end - start + CHUNK - 1) // CHUNK
        missing = list(range(count))
        for _ in range(retries):
            for i in missing:
                a = start + i * CHUNK
                self.link.send(frame(T_FW_UPDATE, ADDR_RADIO, ADDR_HOST,
                                     bytes([FW_DATA, i, count]) + content[a:min(a + CHUNK, end)]))
            self.link.send(frame(T_FW_UPDATE, ADDR_RADIO, ADDR_HOST, bytes([FW_RANGE_DONE])))
            if end == total:
                self.final_range_sent = True
            # complete: the radio programs the range and asks for the next one
            # incomplete: it reports which chunks it still lacks
            deadline = self.clock() + reply_timeout
            while (left := deadline - self.clock()) > 0:
                f = self._recv_fw(left)
                if f is None:
                    break
                if f[5] == FW_ASK:
                    s, e = struct.unpack_from(">II", f, 6)
                    if (s, e) != (start, end):
                        return f
                    if end == total:
                        # after the last range the radio checks the CRC-32; on a
                        # mismatch it asks for that range again and stops listening
                        raise UpdateError("the radio rejected the image (CRC-32 check failed after the last "
                                          "range). Its radio window is erased now: run flash again, or "
                                          "restore FreedomTX the same way")
                    missing = list(range(count))        # it wants the whole range again
                    break
                elif f[5] == FW_RANGE_REPORT and len(f) >= 15:
                    s, e = struct.unpack_from(">II", f, len(f) - 9)
                    if (s, e) == (start, end):
                        bitmap = f[6:6 + (count + 7) // 8]
                        missing = [i for i in range(count) if not bitmap[i >> 3] >> (i & 7) & 1]
                        if missing:
                            break
                elif f[5] == FW_FINISHED:
                    return frame(T_FW_UPDATE, ADDR_HOST, ADDR_RADIO, bytes([FW_ASK]) + bytes(8))
        raise UpdateError(f"range 0x{start:X}-0x{end:X} did not go through after {retries} tries. "
                          "The radio window is partly written: run flash again")


# --------------------------------------------------------------------------
# Windows HID link (no extra packages: hid.dll / setupapi.dll via ctypes)

class WinHidLink:
    def __init__(self, path):
        import ctypes
        from ctypes import wintypes as W
        self.ct, self.W = ctypes, W
        k = self.k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateFileW.restype = W.HANDLE
        k.CreateFileW.argtypes = [W.LPCWSTR, W.DWORD, W.DWORD, W.LPVOID, W.DWORD, W.DWORD, W.HANDLE]
        k.CreateEventW.restype = W.HANDLE
        k.CreateEventW.argtypes = [W.LPVOID, W.BOOL, W.BOOL, W.LPCWSTR]
        for fn in ("ReadFile", "WriteFile"):
            getattr(k, fn).argtypes = [W.HANDLE, W.LPVOID, W.DWORD, W.LPVOID, W.LPVOID]
        k.GetOverlappedResult.argtypes = [W.HANDLE, W.LPVOID, ctypes.POINTER(W.DWORD), W.BOOL]
        k.WaitForSingleObject.argtypes = [W.HANDLE, W.DWORD]
        k.WaitForSingleObject.restype = W.DWORD
        k.CancelIoEx.argtypes = [W.HANDLE, W.LPVOID]
        k.CloseHandle.argtypes = [W.HANDLE]

        class OVERLAPPED(ctypes.Structure):
            _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                        ("Offset", W.DWORD), ("OffsetHigh", W.DWORD), ("hEvent", W.HANDLE)]
        self.OVERLAPPED = OVERLAPPED

        h = k.CreateFileW(path, 0xC0000000, 3, None, 3, 0x40000000, None)  # R/W, share R/W, OPEN_EXISTING, OVERLAPPED
        if h is None or h == W.HANDLE(-1).value:
            raise UpdateError(f"cannot open the radio's USB device (error {ctypes.get_last_error()})")
        self.h = h
        self.in_len, self.out_len = _hid_report_lengths(h)
        self.rbuf = (ctypes.c_ubyte * self.in_len)()
        self.rov = OVERLAPPED()
        self.rov.hEvent = k.CreateEventW(None, True, False, None)
        self.reading = False

    def send(self, f):
        ct, k = self.ct, self.k32
        if len(f) > self.out_len - 1:
            raise UpdateError("frame longer than a HID report")
        buf = (ct.c_ubyte * self.out_len)(*([0] + list(f) + [0] * (self.out_len - 1 - len(f))))
        ov = self.OVERLAPPED()
        ov.hEvent = k.CreateEventW(None, True, False, None)
        try:
            if not k.WriteFile(self.h, buf, self.out_len, None, ct.byref(ov)):
                err = ct.get_last_error()
                if err != 997:  # ERROR_IO_PENDING
                    raise _usb_error("write", err)
            if k.WaitForSingleObject(ov.hEvent, 2000) != 0:
                k.CancelIoEx(self.h, ct.byref(ov))
                n = self.W.DWORD()
                k.GetOverlappedResult(self.h, ct.byref(ov), ct.byref(n), True)
                raise UpdateError("USB write timed out")
            n = self.W.DWORD()
            if not k.GetOverlappedResult(self.h, ct.byref(ov), ct.byref(n), False):
                raise _usb_error("write", ct.get_last_error())
        finally:
            k.CloseHandle(ov.hEvent)

    def recv(self, timeout):
        ct, k = self.ct, self.k32
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            if not self.reading:
                if not k.ReadFile(self.h, self.rbuf, self.in_len, None, ct.byref(self.rov)):
                    err = ct.get_last_error()
                    if err != 997:
                        raise _usb_error("read", err)
                self.reading = True
            ms = int(max(0.0, deadline - time.monotonic()) * 1000)
            if k.WaitForSingleObject(self.rov.hEvent, ms) != 0:
                return None                      # still pending: picked up next call
            n = self.W.DWORD()
            ok = k.GetOverlappedResult(self.h, ct.byref(self.rov), ct.byref(n), False)
            self.reading = False
            if not ok:
                raise _usb_error("read", ct.get_last_error())
            f = parse_frame(bytes(self.rbuf[1:n.value]))   # [0] is the report ID
            if f is not None:
                return f

    def close(self):
        k, ct = self.k32, self.ct
        if self.reading:
            k.CancelIoEx(self.h, ct.byref(self.rov))
            n = self.W.DWORD()
            k.GetOverlappedResult(self.h, ct.byref(self.rov), ct.byref(n), True)
            self.reading = False
        k.CloseHandle(self.rov.hEvent)
        k.CloseHandle(self.h)


def _hid_report_lengths(h):
    import ctypes
    from ctypes import wintypes as W
    hid = ctypes.WinDLL("hid")

    class CAPS(ctypes.Structure):
        _fields_ = [("Usage", ctypes.c_ushort), ("UsagePage", ctypes.c_ushort),
                    ("InputReportByteLength", ctypes.c_ushort), ("OutputReportByteLength", ctypes.c_ushort),
                    ("FeatureReportByteLength", ctypes.c_ushort), ("Reserved", ctypes.c_ushort * 17),
                    ("rest", ctypes.c_ushort * 10)]
    pp = ctypes.c_void_p()
    hid.HidD_GetPreparsedData.argtypes = [W.HANDLE, ctypes.POINTER(ctypes.c_void_p)]
    hid.HidP_GetCaps.argtypes = [ctypes.c_void_p, ctypes.POINTER(CAPS)]
    hid.HidP_GetCaps.restype = ctypes.c_long
    hid.HidD_FreePreparsedData.argtypes = [ctypes.c_void_p]
    if not hid.HidD_GetPreparsedData(h, ctypes.byref(pp)):
        return 65, 65
    caps = CAPS()
    try:
        if hid.HidP_GetCaps(pp, ctypes.byref(caps)) != 0x00110000:
            return 65, 65
        return caps.InputReportByteLength or 65, caps.OutputReportByteLength or 65
    finally:
        hid.HidD_FreePreparsedData(pp)


def find_radios():
    """Device paths of HID devices with the Mambo bootloader's VID/PID."""
    if sys.platform != "win32":
        raise UpdateError("the USB flasher is written for Windows")
    import ctypes
    from ctypes import wintypes as W

    class GUID(ctypes.Structure):
        _fields_ = [("a", W.DWORD), ("b", W.WORD), ("c", W.WORD), ("d", ctypes.c_ubyte * 8)]

    class IFDATA(ctypes.Structure):
        _fields_ = [("cbSize", W.DWORD), ("guid", GUID), ("flags", W.DWORD), ("reserved", ctypes.c_size_t)]

    class ATTR(ctypes.Structure):
        _fields_ = [("Size", W.ULONG), ("VendorID", ctypes.c_ushort), ("ProductID", ctypes.c_ushort),
                    ("VersionNumber", ctypes.c_ushort)]

    hid = ctypes.WinDLL("hid")
    sa = ctypes.WinDLL("setupapi", use_last_error=True)
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    sa.SetupDiGetClassDevsW.restype = W.HANDLE
    sa.SetupDiGetClassDevsW.argtypes = [ctypes.POINTER(GUID), W.LPCWSTR, W.HWND, W.DWORD]
    sa.SetupDiEnumDeviceInterfaces.argtypes = [W.HANDLE, W.LPVOID, ctypes.POINTER(GUID), W.DWORD,
                                               ctypes.POINTER(IFDATA)]
    sa.SetupDiGetDeviceInterfaceDetailW.argtypes = [W.HANDLE, ctypes.POINTER(IFDATA), W.LPVOID, W.DWORD,
                                                    ctypes.POINTER(W.DWORD), W.LPVOID]
    sa.SetupDiDestroyDeviceInfoList.argtypes = [W.HANDLE]
    k.CreateFileW.restype = W.HANDLE
    k.CreateFileW.argtypes = [W.LPCWSTR, W.DWORD, W.DWORD, W.LPVOID, W.DWORD, W.DWORD, W.HANDLE]
    k.CloseHandle.argtypes = [W.HANDLE]
    hid.HidD_GetAttributes.argtypes = [W.HANDLE, ctypes.POINTER(ATTR)]

    guid = GUID()
    hid.HidD_GetHidGuid(ctypes.byref(guid))
    devs = sa.SetupDiGetClassDevsW(ctypes.byref(guid), None, None, 0x12)  # PRESENT | DEVICEINTERFACE
    found = []
    try:
        i = 0
        while True:
            ifd = IFDATA()
            ifd.cbSize = ctypes.sizeof(IFDATA)
            if not sa.SetupDiEnumDeviceInterfaces(devs, None, ctypes.byref(guid), i, ctypes.byref(ifd)):
                break
            i += 1
            need = W.DWORD()
            sa.SetupDiGetDeviceInterfaceDetailW(devs, ctypes.byref(ifd), None, 0, ctypes.byref(need), None)
            buf = ctypes.create_string_buffer(need.value)
            struct.pack_into("<I", buf, 0, 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6)
            if not sa.SetupDiGetDeviceInterfaceDetailW(devs, ctypes.byref(ifd), buf, need, None, None):
                continue
            path = ctypes.wstring_at(ctypes.addressof(buf) + 4)
            h = k.CreateFileW(path, 0, 3, None, 3, 0, None)   # no access: attributes only
            if h is None or h == W.HANDLE(-1).value:
                continue
            try:
                a = ATTR()
                a.Size = ctypes.sizeof(ATTR)
                if hid.HidD_GetAttributes(h, ctypes.byref(a)) and \
                        (a.VendorID, a.ProductID) == (USB_VID, USB_PID):
                    found.append(path)
            finally:
                k.CloseHandle(h)
    finally:
        sa.SetupDiDestroyDeviceInfoList(devs)
    return found


def open_radio():
    paths = find_radios()
    if not paths:
        raise UpdateError("no TBS Mambo bootloader on USB (VID 04D8, PID F94C). Switch the radio off, hold "
                          "PAGE, switch it on, keep PAGE held for 2 s, then plug in USB")
    if len(paths) > 1:
        raise UpdateError("more than one TBS bootloader is plugged in: unplug the others")
    return WinHidLink(paths[0])


# --------------------------------------------------------------------------
# command line

def _read(path):
    with open(path, "rb") as f:
        return f.read()


def _write(path, data):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


def _bar(what, pct):
    print(f"\r  {what:6s} {pct:3d}%", end="", flush=True)


def main(argv=None):
    ap = argparse.ArgumentParser(description="TBS Mambo firmware files and PAGE-mode USB flasher")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pack", help="wrap an EdgeTX firmware.bin as a TBS firmware file")
    p.add_argument("image", nargs="?", default=os.path.join(ROOT, "build", "mambo", "firmware.bin"))
    p.add_argument("-o", "--out", default=os.path.join(ROOT, "build", "mambo", "edgetx_mambo.bin"))
    p.add_argument("--fwid", type=lambda s: int(s, 0), default=None, help="version field (default: EdgeTX major.minor)")
    p = sub.add_parser("restore", help="make a FreedomTX restore file from the stock FIRMWARE.BIN")
    p.add_argument("stock", nargs="?", default=os.path.join(ROOT, "FIRMWARE.BIN"))
    p.add_argument("-o", "--out", default=os.path.join(ROOT, "build", "mambo", "freedomtx_restore.bin"))
    p = sub.add_parser("ota", help="put a TBS receiver firmware file on the SD card for XF's receiver update")
    p.add_argument("file", help="TBS download, e.g. 0x000B60xx_0x0630.bin")
    p.add_argument("--sd", help="SD card root (e.g. E:\\); without it the file is written to build\\mambo\\ota")
    p = sub.add_parser("check", help="check a TBS firmware file for the radio window")
    p.add_argument("file")
    sub.add_parser("info", help="ask the radio (PAGE mode) who it is; writes nothing")
    p = sub.add_parser("flash", help="flash a TBS firmware file into the radio window (PAGE mode)")
    p.add_argument("file")
    p.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    a = ap.parse_args(argv)

    try:
        if a.cmd == "pack":
            fwid = edgetx_version() if a.fwid is None else a.fwid
            fw = pack(_read(a.image), fwid)
            _write(a.out, fw.to_bytes())
            print(f"{a.out}: {describe(fw)}")
        elif a.cmd == "restore":
            fw = pack(freedomtx_restore_image(_read(a.stock)), 0)
            _write(a.out, fw.to_bytes())
            print(f"{a.out}: {describe(fw)}")
        elif a.cmd == "ota":
            fw = Firmware.from_bytes(_read(a.file))
            name, data = ota_file(fw)
            if a.sd:
                if not os.path.isdir(os.path.join(a.sd, "CROSSFIRE")):
                    raise FirmwareError(f"{a.sd} has no CROSSFIRE folder: not the radio's SD card?")
                out = os.path.join(a.sd, OTA_DIR, name)
            else:
                out = os.path.join(ROOT, "build", "mambo", "ota", name)
            _write(out, data)
            if _read(out) != data:
                raise FirmwareError(f"{out} reads back different from what was written")
            print(f"{out}: receiver firmware 0x{fw.hwid:08X} version {fw.version} (0x{fw.fwid:04X}), "
                  f"{len(fw.content)} bytes content, {len(data)} bytes file")
        elif a.cmd == "check":
            fw = Firmware.from_bytes(_read(a.file))
            check_radio_firmware(fw)
            print(f"OK: {describe(fw)}")
        elif a.cmd == "info":
            link = open_radio()
            try:
                up = Updater(link)
                info = up.device_info()
                for other in up.others.values():
                    print(f"also on the bus: {other}")
                if info is None:
                    raise UpdateError("the bootloader is on USB but did not answer the ping")
                print(info)
            finally:
                link.close()
        elif a.cmd == "flash":
            fw = Firmware.from_bytes(_read(a.file))
            check_radio_firmware(fw)
            print(f"file: {describe(fw)}")
            link = open_radio()
            try:
                up = Updater(link, progress=_bar)
                up.require_page_mode()
                if not a.yes:
                    ans = input("Erase 0x0800C000-0x080BFFFF and write this file? Type YES (capitals): ")
                    if ans.strip() != "YES":
                        print("cancelled, nothing written (only YES in capitals confirms)")
                        return 1
                crc = up.flash(fw)
                print(f"\ndone: the radio accepted the image (crc32 0x{crc:08X}) and "
                      + ("has restarted into it" if up.restarted else "restarts"))
            finally:
                link.close()
        return 0
    except (FirmwareError, UpdateError, OSError) as e:
        print(f"\nerror: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
