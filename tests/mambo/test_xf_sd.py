"""Remote SD service for XF (mambo/xf_sd.cpp + xfPumpTx in xf_shim.cpp).

Requests are built by XF's own CRSF packer (the image MAMBO_XF picks) and the
replies are decoded by XF's own unpacker, both run in the emulator, so the byte
layout is checked
against the real XF firmware, not against our reading of FreedomTX. FatFS is
replaced by an in-memory file system (FakeSd); everything else is the
compiled EdgeTX code.
"""

import os
import struct

import pytest

from conftest import run_xf_data_init, xf_addr
from test_shim_data import (SHARED, OFF_TX, OFF_RX, FIFO, crc8_d5, crsf_frame,
                            fifo_fill, fifo_contents, DRIVER_FIELDS, SCRATCH)

# XF's CRSF packer libCrsfWrite(type, &frame[1], dst, sub, data*) and unpacker
# unpack(type, frame, out*): xf_addr("crsf_pack"), xf_addr("crsf_unpack")
# (emu.XF_VERSIONS). Scratch below is above XF's .bss in 6.17 and 0x0630.
XF_DATA = 0x2001E800           # XF libCrsfRemoteDataU for the packer
XF_FRAME = 0x2001EA00
XF_OUT = 0x2001EC00
XF_SP = 0x2001EFF0             # 5th packer argument on the stack

XF_ADDR = 0xEE
OPEN, CLOSE, READ, WRITE, WRITE_ACK, ERASE, MOUNT, LIST = 1, 2, 3, 4, 5, 6, 7, 8
SD_FLAG_BIT = 1 << 1           # task flag 1 (CRSF_SD_TASK_FLAG)

FR_OK, FR_DISK_ERR, FR_NO_FILE, FR_NO_PATH, FR_EXIST = 0, 1, 4, 5, 8
EEPROM = "/CROSSFIRE/EEPROM.bin"


def cstr(e, addr, limit=256):
    raw = e.read(addr, limit)
    return raw[:raw.index(0)].decode("latin-1")


class FakeSd:
    """FatFS replaced by Python: f_open/f_close/f_read/f_write/f_lseek/f_sync/
    f_stat/f_mkdir/f_unlink, plus sdMounted() and usbPluggedInStorageMode()."""

    def __init__(self, e):
        self.files = {}         # upper-case path -> bytearray
        self.dirs = set()
        self.open_files = {}    # FIL* -> [key, position]
        self.open_dirs = {}     # DIR* -> [(name, size), ...] still to read
        self.mounted = 1
        self.usb_storage = 0
        self.calls = []
        for name in ("f_open", "f_close", "f_read", "f_write", "f_lseek", "f_sync",
                     "f_stat", "f_mkdir", "f_unlink", "f_opendir", "f_readdir", "f_closedir"):
            e.stub(name, getattr(self, name))
        e.stub("sdMounted", lambda m, *a: self.mounted)
        e.stub("usbPluggedInStorageMode", lambda m, *a: self.usb_storage)

    def put(self, path, data):
        self.files[path.upper()] = bytearray(data)

    def get(self, path):
        return bytes(self.files[path.upper()])

    def names(self, *wanted):
        return [c for c in self.calls if c[0] in wanted]

    def f_open(self, e, fp, path, mode, _):
        p = cstr(e, path)
        self.calls.append(("f_open", p))
        key = p.upper()
        if key not in self.files:
            self.files[key] = bytearray()          # FA_OPEN_ALWAYS
        self.open_files[fp] = [key, 0]
        return FR_OK

    def f_close(self, e, fp, *_):
        self.calls.append(("f_close",))
        self.open_files.pop(fp, None)
        return FR_OK

    def f_lseek(self, e, fp, ofs, *_):
        self.calls.append(("f_lseek", ofs))
        key, _pos = self.open_files[fp]
        data = self.files[key]
        if ofs > len(data):
            data.extend(bytes(ofs - len(data)))    # write mode: file grows
        self.open_files[fp][1] = ofs
        return FR_OK

    def f_read(self, e, fp, buf, n, br):
        key, pos = self.open_files[fp]
        chunk = bytes(self.files[key][pos:pos + n])
        e.write(buf, chunk)
        e.w32(br, len(chunk))
        self.open_files[fp][1] = pos + len(chunk)
        self.calls.append(("f_read", pos, n))
        return FR_OK

    def f_write(self, e, fp, buf, n, bw):
        key, pos = self.open_files[fp]
        data = self.files[key]
        new = e.read(buf, n)
        if pos > len(data):
            data.extend(bytes(pos - len(data)))
        data[pos:pos + n] = new
        e.w32(bw, n)
        self.open_files[fp][1] = pos + n
        self.calls.append(("f_write", pos, n))
        return FR_OK

    def f_sync(self, e, fp, *_):
        self.calls.append(("f_sync",))
        return FR_OK

    def f_stat(self, e, path, fno, *_):
        key = cstr(e, path).upper()
        if key not in self.files:
            return FR_NO_FILE
        e.w32(fno, len(self.files[key]))           # FILINFO.fsize (FSIZE_t = DWORD)
        return FR_OK

    def f_mkdir(self, e, path, *_):
        p = cstr(e, path)
        self.calls.append(("f_mkdir", p))
        if p.upper() in self.dirs:
            return FR_EXIST
        self.dirs.add(p.upper())
        return FR_OK

    # directories: the entries are the files put() below a path, in put() order
    FILINFO_FNAME = 22                             # fsize32 fdate16 ftime16 fattrib8 altname[13]

    def f_opendir(self, e, dp, path, *_):
        p = cstr(e, path).upper().rstrip("/")
        self.calls.append(("f_opendir", cstr(e, path)))
        entries = [k[len(p) + 1:] for k in self.files if k.startswith(p + "/") and "/" not in k[len(p) + 1:]]
        if not entries:
            return FR_NO_PATH
        self.open_dirs[dp] = [(n, len(self.files[p + "/" + n])) for n in entries]
        return FR_OK

    def f_readdir(self, e, dp, fno, *_):
        entries = self.open_dirs.get(dp)
        if entries is None:
            return FR_DISK_ERR
        name, size = entries.pop(0) if entries else ("", 0)
        e.w32(fno, size)
        e.write(fno + self.FILINFO_FNAME, name.encode() + b"\0")
        return FR_OK

    def f_closedir(self, e, dp, *_):
        self.calls.append(("f_closedir",))
        self.open_dirs.pop(dp, None)
        return FR_OK

    def f_unlink(self, e, path, *_):
        p = cstr(e, path)
        self.calls.append(("f_unlink", p))
        return FR_OK if self.files.pop(p.upper(), None) is not None else FR_NO_FILE


@pytest.fixture
def sd(shim):
    e = shim
    run_xf_data_init(e)        # XF's own CRSF packer/unpacker need its RAM
    e.fs = FakeSd(e)
    return e


# -- frames, built and read by XF's own code ------------------------------------------

def xf_request(e, sub, path=None, size=0, addr=0, chunk=0, payload=b"", is_reply=0):
    """The 0x3A frame XF 6.17 sends for `sub` (its libCrsfRemoteDataU layout:
    path[53] @0, size @56; addr @0, size @4, chunk @8, isReply @12, payload @13)."""
    data = bytearray(64)
    if path is not None:
        raw = path.encode() if isinstance(path, str) else path
        data[0:len(raw)] = raw
        struct.pack_into("<I", data, 56, size)
    else:
        struct.pack_into("<IIIB", data, 0, addr, size, chunk, is_reply)
        data[13:13 + len(payload)] = payload
    e.write(XF_DATA, bytes(data))
    e.write(XF_FRAME, bytes(70))
    e.w32(XF_SP, XF_DATA)
    e.call(xf_addr("crsf_pack"), 0x3A, XF_FRAME + 1, 0xEA, sub, sp=XF_SP)
    raw = bytearray(e.read(XF_FRAME, 66))
    frame = raw[:raw[1] + 2]
    frame[0] = 0xC8
    frame[4] = XF_ADDR                       # XF's CRSF address (not set before its init)
    frame[-1] = crc8_d5(frame[2:-1])
    return bytes(frame)


def xf_decode(e, frame):
    """XF's own unpacker applied to a reply frame -> its libCrsfRemoteDataU bytes."""
    e.write(XF_FRAME, frame)
    e.write(XF_OUT, b"\xEE" * 64)
    e.call(xf_addr("crsf_unpack"), 0x3A, XF_FRAME, XF_OUT, sp=XF_SP)
    return e.read(XF_OUT, 64)


def frames(data):
    out = []
    while len(data) >= 2:
        n = data[1] + 2
        out.append(data[:n])
        data = data[n:]
    return out


def serve(e, *requests):
    """XF queues requests, the SD task runs once, XF takes the replies (as it
    does: crsf_rx is emptied); returns the reply frames."""
    clear_rx(e)
    fifo_fill(e, OFF_TX, b"".join(requests))
    e.call("xfPumpTx")
    replies = fifo_contents(e, OFF_RX)
    clear_rx(e)
    for f in frames(replies):
        assert f[0] == 0xC8 and f[2] == 0x3A, "reply framing"
        assert f[3] == XF_ADDR and f[4] == 0xEA, "back to XF, from the radio"
        assert f[-1] == crc8_d5(f[2:-1]), "CRC"
    return frames(replies)


def clear_rx(e):
    base = SHARED + OFF_RX
    e.w32(base + FIFO + 4, e.r32(base + FIFO))   # ridx = widx


def flags(e):
    return e.r32(e.sym["xfFlags"])


def open_file(e, path):
    (reply,) = serve(e, xf_request(e, OPEN, path=path))
    out = xf_decode(e, reply)
    path = out[:53].split(bytes(1))[0]          # path[53], NUL-padded or full
    return path.decode(), struct.unpack_from("<I", out, 56)[0]


# -- recognising requests --------------------------------------------------------------

@pytest.mark.parametrize("sub,kw", [
    (OPEN, dict(path=EEPROM)), (CLOSE, {}), (READ, dict(size=604, chunk=44)),
    (WRITE, dict(size=604, payload=bytes(44))), (ERASE, dict(path=EEPROM)), (MOUNT, {}),
])
def test_every_xf_request_is_recognised(sd, sub, kw):
    frame = xf_request(sd, sub, **kw)
    sd.write(SCRATCH, frame)
    assert sd.call("xfSdIsRequest", SCRATCH) == 1


@pytest.mark.parametrize("frame", [
    crsf_frame(0xC8, 0x3A, [0xEA, 0xEE, 0x10, 0, 0, 0, 0]),   # timing correction
    crsf_frame(0xC8, 0x14, bytes(10)),                         # link statistics
    crsf_frame(0xC8, 0x3A, [0xEA, 0xEE, 0x09]),               # READ_FILE_CONTENT: not served
    crsf_frame(0xC8, 0x3A, [0x12, 0xEE, 0x07, 1]),            # XF's own reply to another device
    crsf_frame(0xC8, 0x3A, [0x12, 0xEE, 0x08, 0, 2, 0, 0, 0, 0, 0]),
])
def test_other_frames_are_not_sd_requests(sd, frame):
    sd.write(SCRATCH, frame)
    assert sd.call("xfSdIsRequest", SCRATCH) == 0


def test_request_with_bad_crc_is_not_served(sd):
    bad = bytearray(xf_request(sd, MOUNT))
    bad[-1] ^= 0xFF
    sd.write(SCRATCH, bytes(bad))
    assert sd.call("xfSdIsRequest", SCRATCH) == 0


# -- MOUNT ------------------------------------------------------------------------------

@pytest.mark.parametrize("mounted,usb,expected", [(1, 0, 1), (0, 0, 0), (1, 1, 0)])
def test_mount_status(sd, mounted, usb, expected):
    sd.fs.mounted, sd.fs.usb_storage = mounted, usb
    (reply,) = serve(sd, xf_request(sd, MOUNT))
    assert reply[5] == MOUNT
    assert xf_decode(sd, reply)[0] == expected
    assert flags(sd) & SD_FLAG_BIT


# -- OPEN -------------------------------------------------------------------------------

def test_open_existing_settings_file(sd):
    settings = os.urandom(604)
    sd.fs.put(EEPROM, settings)
    path, size = open_file(sd, EEPROM)
    assert (path, size) == (EEPROM, 604)
    assert ("f_mkdir", "/CROSSFIRE") in sd.fs.calls
    assert sd.fs.get(EEPROM) == settings, "opening does not change the file"
    assert flags(sd) & SD_FLAG_BIT


def test_open_creates_missing_file_and_folders(sd):
    ota = "/CROSSFIRE/OTA/B60_0611.bin"
    path, size = open_file(sd, ota)
    assert (path, size) == (ota, 0)
    assert sd.fs.names("f_mkdir") == [("f_mkdir", "/CROSSFIRE"), ("f_mkdir", "/CROSSFIRE/OTA")]
    assert sd.fs.get(ota) == b""


@pytest.mark.parametrize("path", [
    "/RADIO/radio.yml", "/MODELS/model1.yml", "/CROSSFIRE", "/CROSSFIRE/",
    "/CROSSFIRE/../RADIO/radio.yml", "0:/CROSSFIRE/EEPROM.bin", "/CROSSFIREX/a.bin",
    "/CROSSFIRE\\..\\x",
])
def test_open_outside_crossfire_folder_is_refused(sd, path):
    assert serve(sd, xf_request(sd, OPEN, path=path)) == []
    assert sd.fs.names("f_open", "f_mkdir") == []
    assert flags(sd) & SD_FLAG_BIT, "XF still told the request was handled"


def test_open_accepts_any_case(sd):
    sd.fs.put(EEPROM, bytes(604))
    assert open_file(sd, "/crossfire/eeprom.bin") == ("/crossfire/eeprom.bin", 604)


def test_path_without_terminator_is_cut_at_53_bytes(sd):
    long = "/CROSSFIRE/" + "A" * 42                 # exactly 53 bytes, no NUL
    assert len(long) == 53
    path, _ = open_file(sd, long)
    assert path.startswith(long)
    assert sd.fs.names("f_open") == [("f_open", long)]


# -- READ -------------------------------------------------------------------------------

def read_chunk(e, size, chunk, addr=0):
    replies = serve(e, xf_request(e, READ, addr=addr, size=size, chunk=chunk))
    if not replies:
        return None
    out = xf_decode(e, replies[0])
    a, s, c = struct.unpack_from("<III", out, 0)
    assert (a, s, c) == (addr, size, chunk) and out[12] == 1, "isReply"
    return out[13:13 + 44]


def test_read_settings_file_like_xf_does(sd):
    """XF reads EEPROM.bin (604 bytes) in 44-byte chunks after opening it."""
    settings = os.urandom(604)
    sd.fs.put(EEPROM, settings)
    open_file(sd, EEPROM)
    got = b""
    for chunk in range(0, 604, 44):
        got += read_chunk(sd, 604, chunk)[:min(44, 604 - chunk)]
    assert got == settings
    assert sd.fs.names("f_lseek") == [], "sequential reads need no seek"


def test_read_out_of_order_seeks(sd):
    data = bytes(range(256)) * 3
    sd.fs.put(EEPROM, data)
    open_file(sd, EEPROM)
    assert read_chunk(sd, len(data), 88) == data[88:132]
    assert read_chunk(sd, len(data), 0) == data[0:44]
    assert read_chunk(sd, len(data), 44) == data[44:88]


def test_read_after_close_reopens_the_file(sd):
    data = os.urandom(100)
    sd.fs.put(EEPROM, data)
    open_file(sd, EEPROM)
    serve(sd, xf_request(sd, CLOSE))
    assert ("f_close",) in sd.fs.calls
    assert read_chunk(sd, 100, 44) == data[44:88]
    assert sd.fs.names("f_open")[-1] == ("f_open", EEPROM)


def test_read_past_end_of_file_is_not_answered(sd):
    sd.fs.put(EEPROM, bytes(100))
    open_file(sd, EEPROM)
    sd.w32(sd.sym["xfFlags"], 0)
    assert read_chunk(sd, 604, 0) is None
    assert flags(sd) & SD_FLAG_BIT


def test_read_without_open_file_is_ignored(sd):
    assert read_chunk(sd, 10, 0) is None
    assert sd.fs.names("f_open", "f_read") == []


# -- WRITE ------------------------------------------------------------------------------

def test_write_settings_file_like_xf_does(sd):
    """XF's save: open, write 0x258 bytes of settings, then a 4-byte checksum."""
    sd.fs.put(EEPROM, os.urandom(604))         # old contents
    open_file(sd, EEPROM)
    settings, check = os.urandom(0x258), os.urandom(4)
    for addr, blob in ((0, settings), (0x258, check)):
        for chunk in range(addr, addr + len(blob), 44):
            part = blob[chunk - addr:chunk - addr + 44]
            (ack,) = serve(sd, xf_request(sd, WRITE, addr=addr, size=len(blob),
                                          chunk=chunk, payload=part))
            assert ack[5] == WRITE_ACK
            assert struct.unpack_from("<I", xf_decode(sd, ack), 0)[0] == chunk
    assert sd.fs.get(EEPROM) == settings + check
    writes = sd.fs.names("f_write")
    assert len(sd.fs.names("f_sync")) == len(writes), "every chunk reaches the card at once"


def test_write_beyond_transfer_is_ignored(sd):
    open_file(sd, EEPROM)
    assert serve(sd, xf_request(sd, WRITE, addr=0, size=10, chunk=10, payload=b"x" * 44)) == []
    assert serve(sd, xf_request(sd, WRITE, addr=0, size=0, chunk=0, payload=b"x" * 44)) == []
    assert sd.fs.names("f_write") == []


def test_short_write_frame_is_ignored(sd):
    open_file(sd, EEPROM)
    full = xf_request(sd, WRITE, size=44, payload=b"y" * 44)
    body = bytearray(full[2:20])                 # header + fields, payload cut off
    short = bytes([0xC8, len(body) + 1]) + bytes(body) + bytes([crc8_d5(body)])
    assert serve(sd, short) == []
    assert sd.fs.names("f_write") == []
    assert flags(sd) & SD_FLAG_BIT


# -- ERASE ------------------------------------------------------------------------------

def test_erase_ota_file(sd):
    ota = "/CROSSFIRE/OTA/B60_0611.bin"
    sd.fs.put(ota, bytes(10))
    assert serve(sd, xf_request(sd, ERASE, path=ota)) == []
    assert ota.upper() not in sd.fs.files


def test_erase_closes_the_file_first(sd):
    sd.fs.put(EEPROM, bytes(10))
    open_file(sd, EEPROM)
    serve(sd, xf_request(sd, ERASE, path=EEPROM))
    names = [c[0] for c in sd.fs.calls]
    assert names.index("f_close") < names.index("f_unlink")


def test_erase_outside_crossfire_folder_is_refused(sd):
    sd.fs.put("/MODELS/model1.yml", b"keep")
    serve(sd, xf_request(sd, ERASE, path="/MODELS/model1.yml"))
    assert sd.fs.names("f_unlink") == []
    assert sd.fs.get("/MODELS/model1.yml") == b"keep"


# -- card not available ----------------------------------------------------------------

@pytest.mark.parametrize("mounted,usb", [(0, 0), (1, 1)])
def test_nothing_served_without_the_card(sd, mounted, usb):
    sd.fs.put(EEPROM, bytes(604))
    sd.fs.mounted, sd.fs.usb_storage = mounted, usb
    assert serve(sd, xf_request(sd, OPEN, path=EEPROM)) == []
    assert serve(sd, xf_request(sd, ERASE, path=EEPROM)) == []
    assert sd.fs.calls == []
    assert flags(sd) & SD_FLAG_BIT


# -- the XF side: flag and wake-up ------------------------------------------------------

def test_sd_flag_wakes_xf_waiting_on_it(sd):
    e = sd
    e.w32(e.sym["xfWaiter"] + 4 * 1, e.current_task)   # XF waits on flag 1
    serve(e, xf_request(e, MOUNT))
    assert flags(e) & SD_FLAG_BIT
    assert any(n[0] == e.current_task for n in e.notify), "XF task notified"


def test_reply_not_queued_when_crsf_rx_is_full(sd):
    """A reply never goes in half: with no room it is dropped (XF polls again)."""
    e = sd
    sd.fs.put(EEPROM, bytes(604))
    open_file(e, EEPROM)
    fifo_fill(e, OFF_RX, bytes(FIFO - 1 - 30))          # 30 bytes free < 64
    before = fifo_contents(e, OFF_RX)
    fifo_fill(e, OFF_TX, xf_request(e, READ, size=604, chunk=0))
    e.call("xfPumpTx")
    assert fifo_contents(e, OFF_RX) == before


# -- the stream from XF: SD requests out, everything else through ------------------

def telemetry(e):
    base = e.sym["XFSharedSerialDriver"]
    copy = e.r32(base + 4 * DRIVER_FIELDS.index("copyRxBuffer"))
    n = e.call(copy, 1, SCRATCH, 255)
    return e.read(SCRATCH, n)


def test_stream_split_keeps_telemetry_unchanged_and_in_order(sd):
    e = sd
    link = crsf_frame(0xEA, 0x14, bytes(range(10)))
    timing = crsf_frame(0xEA, 0x3A, [0xEA, 0xEE, 0x10] + [0, 0, 0x9C, 0x40, 0, 0, 0, 0])
    garbage = b"\x00\x01\xFF"
    bad_crc = bytearray(xf_request(e, MOUNT))
    bad_crc[-1] ^= 0x55
    battery = crsf_frame(0xEA, 0x08, bytes(8))
    replies = serve(e, link, garbage, timing, xf_request(e, MOUNT), bytes(bad_crc), battery)
    assert len(replies) == 1 and replies[0][5] == MOUNT
    assert telemetry(e) == link + garbage + timing + bytes(bad_crc) + battery


def test_request_split_across_two_runs_is_served_once(sd):
    e = sd
    req = xf_request(e, MOUNT)
    fifo_fill(e, OFF_TX, req[:3])
    e.call("xfPumpTx")
    assert fifo_contents(e, OFF_RX) == b""
    base = SHARED + OFF_TX
    widx = e.r32(base + FIFO)
    for i, b in enumerate(req[3:]):
        e.w8(base + (widx + i) % FIFO, b)
    e.w32(base + FIFO, (widx + len(req) - 3) % FIFO)
    e.call("xfPumpTx")
    assert len(frames(fifo_contents(e, OFF_RX))) == 1
    assert telemetry(e) == b""


# -- LIST (0x08, XF 0x0630) ---------------------------------------------------------------
# req/reply: num16 size32 name[] '\0' (big-endian, FreedomTX 1.40 libCrsfPackRemote).
# XF 0x0630 lists /CROSSFIRE/OTA/ for the receiver image and repeats the request
# (0x080C6A10) until it is answered, so every request must get a reply.

OTA = "/CROSSFIRE/OTA/"


def list_request(num, path=OTA):
    return crsf_frame(0xC8, 0x3A, bytes([0xEA, XF_ADDR, LIST]) + struct.pack(">HI", num, 0)
                      + path.encode() + b"\0")


def list_reply(reply):
    assert reply[5] == LIST
    num, size = struct.unpack_from(">HI", reply, 6)
    return num, size, reply[12:-1].split(b"\0")[0].decode()


@pytest.fixture
def ota(sd):
    sd.fs.put(OTA + "B60_0611.bin", bytes(1000))
    sd.fs.put(OTA + "B60_0630.bin", bytes(2345))
    sd.fs.put("/CROSSFIRE/EEPROM.bin", bytes(604))
    return sd


def test_list_request_is_recognised(sd):
    sd.write(SCRATCH, list_request(0))
    assert sd.call("xfSdIsRequest", SCRATCH) == 1


def test_list_counts_the_entries(ota):
    (reply,) = serve(ota, list_request(0))
    assert list_reply(reply) == (2, 0, "")
    assert flags(ota) & SD_FLAG_BIT


@pytest.mark.parametrize("num,name,size", [(1, "B60_0611.bin", 1000), (2, "B60_0630.bin", 2345)])
def test_list_returns_the_nth_entry(ota, num, name, size):
    (reply,) = serve(ota, list_request(num))
    assert list_reply(reply) == (num, size, name.upper())
    assert ota.fs.names("f_closedir")


@pytest.mark.parametrize("path", ["/CROSSFIRE/OTA", "/crossfire/ota/"])
def test_list_accepts_any_case_and_no_trailing_slash(ota, path):
    (reply,) = serve(ota, list_request(0, path))
    assert list_reply(reply)[0] == 2


@pytest.mark.parametrize("num,path", [
    (3, OTA),                    # past the last entry
    (0, "/CROSSFIRE/NONE/"),     # no such folder
    (0, "/RADIO/"),              # outside /CROSSFIRE
    (0, "/CROSSFIREX/"),
    (0, "/CROSSFIRE/../RADIO"),
])
def test_list_is_answered_with_nothing(ota, num, path):
    (reply,) = serve(ota, list_request(num, path))
    assert list_reply(reply) == (0, 0, "")
    if not path.upper().startswith("/CROSSFIRE/") or ".." in path or path.upper().startswith("/CROSSFIREX"):
        assert not ota.fs.names("f_opendir")


@pytest.mark.parametrize("mounted,usb", [(0, 0), (1, 1)])
def test_list_without_the_card_is_still_answered(ota, mounted, usb):
    ota.fs.mounted, ota.fs.usb_storage = mounted, usb
    (reply,) = serve(ota, list_request(1))
    assert list_reply(reply) == (0, 0, "")
    assert not ota.fs.names("f_opendir")


def test_list_long_name_is_cut_to_fit_the_frame(sd):
    long = "R" * 70 + ".bin"
    sd.fs.put(OTA + long, bytes(7))
    (reply,) = serve(sd, list_request(1))
    assert len(reply) <= 64
    num, size, name = list_reply(reply)
    assert (num, size, name) == (1, 7, long.upper()[:50])


def xf_packs_list(e):
    """XF's own LIST request (0x0630 dir_info: num16 @0, size32 @4, name[51] @8),
    or None when this XF image has no LIST (6.17)."""
    data = bytearray(64)
    struct.pack_into("<HxxI", data, 0, 2, 0)
    data[8:8 + len(OTA)] = OTA.encode()
    e.write(XF_DATA, bytes(data))
    e.write(XF_FRAME, bytes(70))
    e.w32(XF_SP, XF_DATA)
    e.call(xf_addr("crsf_pack"), 0x3A, XF_FRAME + 1, 0xEA, LIST, sp=XF_SP)
    raw = bytearray(e.read(XF_FRAME, 66))
    frame = raw[:raw[1] + 2]
    if len(frame) <= 7:
        return None
    frame[0], frame[4] = 0xC8, XF_ADDR
    frame[-1] = crc8_d5(frame[2:-1])
    return bytes(frame)


def test_list_layout_matches_xf(ota):
    request = xf_packs_list(ota)
    if request is None:
        pytest.skip("this XF image has no LIST request (6.17)")
    assert request == list_request(2), "XF's own request = the layout served"
    (reply,) = serve(ota, request)
    out = xf_decode(ota, reply)
    num, size = struct.unpack_from("<HxxI", out, 0)
    assert (num, size) == (2, 2345)
    assert out[8:8 + 13] == b"B60_0630.BIN\0"
