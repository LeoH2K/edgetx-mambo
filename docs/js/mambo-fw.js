// TBS Mambo firmware files and USB flasher (PAGE mode only), for the browser.
//
// A port of tools/mambo_fw.py from the edgetx-mambo repository: same checks,
// same protocol, same timeouts and retries. No DOM here: the link that moves
// CRSF frames is passed in (WebHID in the browser, a test link in Node).
//
// The TBS bootloader (0x08000000-0x0800BFFF, never written) updates one of two
// flash windows, chosen by the key held while the radio is switched on:
//
//     PAGE -> radio firmware window 0x0800C000-0x080BFFFF (FreedomTX, or EdgeTX)
//             CRSF address 0xEA, hardware ID 0x41001
//     MENU -> XF window 0x080C0000-0x080FFFFF (TBS Tracer TX firmware)
//             CRSF address 0xEE, hardware ID 0xB1001
//
// This code only ever talks to PAGE mode, and only sends images that start at
// 0x0800C000 and fit below 0x080C0000.
//
// File format (TBS firmware file, all fields big-endian):
//     u8 type | u32 hardware id | u16 firmware id | u32 length N | N bytes | u8 crc8
// crc8 = poly 0xD5, init 0, over every byte before it.
//
// Link interface: { send(frame: Uint8Array): Promise, recv(timeoutMs): Promise<Uint8Array|null>,
// close() }. recv returns one complete CRSF frame (see parseFrame) or null on timeout,
// and throws LinkGone when the radio left USB.
//
// SPDX-License-Identifier: GPL-2.0-only

export const APP_BASE = 0x0800c000;
export const APP_END = 0x080c0000; // XF window starts here: never written
export const APP_MAX = APP_END - APP_BASE; // 720 KB

export const HWID_MASK = 0xffffff00;
export const HWID_RADIO = 0x00041000; // Mambo radio firmware (PAGE mode)
export const HWID_XF = 0x000b1000; // Tracer TX on the Mambo (MENU mode)
export const ADDR_RADIO = 0xea; // bootloader address in PAGE mode
export const ADDR_XF = 0xee; // bootloader address in MENU mode
export const ADDR_HOST = 0x10; // CRSF "USB" address

export const CRSF_SYNC = 0xc8;
export const T_PING = 0x28;
export const T_DEVICE_INFO = 0x29;
export const T_FW_UPDATE = 0x38;
export const FW_HEADER = 0x01;
export const FW_ASK = 0x02;
export const FW_DATA = 0x03;
export const FW_RANGE_DONE = 0x04;
export const FW_RANGE_REPORT = 0x05;
export const FW_FINISHED = 0x06;
export const FW_ERASE_PROGRESS = 0x07;
export const CHUNK = 48; // bytes per data frame
export const MAX_CHUNKS_PER_RANGE = 128; // 0x1800-byte ranges
export const MIN_IMAGE = 0x1800; // first range is always 0x1800 bytes
export const PROGRAM_BLOCK = 512; // bootloader programs flash in 512-byte blocks

export const USB_VID = 0x04d8;
export const USB_PID = 0xf94c;

export const OTA_HWIDS = [0x00011000, 0x000b6000]; // receiver hardware IDs XF accepts for OTA files
export const OTA_DIR = "CROSSFIRE/OTA";

export class FirmwareError extends Error {
  constructor(message) {
    super(message);
    this.name = "FirmwareError";
  }
}

export class UpdateError extends Error {
  constructor(message) {
    super(message);
    this.name = "UpdateError";
  }
}

/** The radio left USB (unplugged, or the bootloader started the firmware). */
export class LinkGone extends UpdateError {
  constructor(message) {
    super(message);
    this.name = "LinkGone";
  }
}

// --------------------------------------------------------------------------
// helpers

export function hex(value, digits) {
  return (value >>> 0).toString(16).toUpperCase().padStart(digits, "0");
}

function u32be(b, o) {
  return ((b[o] << 24) | (b[o + 1] << 16) | (b[o + 2] << 8) | b[o + 3]) >>> 0;
}

function u16be(b, o) {
  return (b[o] << 8) | b[o + 1];
}

function u32le(b, o) {
  return (b[o] | (b[o + 1] << 8) | (b[o + 2] << 16) | (b[o + 3] << 24)) >>> 0;
}

function putU32be(b, o, v) {
  b[o] = v >>> 24;
  b[o + 1] = (v >>> 16) & 0xff;
  b[o + 2] = (v >>> 8) & 0xff;
  b[o + 3] = v & 0xff;
}

function putU16be(b, o, v) {
  b[o] = (v >>> 8) & 0xff;
  b[o + 1] = v & 0xff;
}

function toBytes(data) {
  if (data instanceof Uint8Array) return data;
  if (data instanceof ArrayBuffer) return new Uint8Array(data);
  if (ArrayBuffer.isView(data)) return new Uint8Array(data.buffer, data.byteOffset, data.byteLength);
  return Uint8Array.from(data);
}

function concat(...parts) {
  const n = parts.reduce((s, p) => s + p.length, 0);
  const out = new Uint8Array(n);
  let o = 0;
  for (const p of parts) {
    out.set(p, o);
    o += p.length;
  }
  return out;
}

// --------------------------------------------------------------------------
// checksums

const CRC8_D5 = (() => {
  const t = new Uint8Array(256);
  for (let i = 0; i < 256; i++) {
    let crc = i;
    for (let k = 0; k < 8; k++) crc = crc & 0x80 ? ((crc << 1) ^ 0xd5) & 0xff : (crc << 1) & 0xff;
    t[i] = crc;
  }
  return t;
})();

/** CRC-8, poly 0xD5, init 0 (CRSF frames and TBS firmware files). */
export function crc8(data, crc = 0) {
  const b = toBytes(data);
  for (let i = 0; i < b.length; i++) crc = CRC8_D5[crc ^ b[i]];
  return crc;
}

const REV8 = (() => {
  const t = new Uint8Array(256);
  for (let i = 0; i < 256; i++) {
    let r = 0;
    for (let k = 0; k < 8; k++) if (i & (1 << k)) r |= 0x80 >> k;
    t[i] = r;
  }
  return t;
})();

function rev32(x) {
  return ((REV8[x & 0xff] << 24) | (REV8[(x >>> 8) & 0xff] << 16) | (REV8[(x >>> 16) & 0xff] << 8) | REV8[x >>> 24]) >>> 0;
}

/**
 * CRC the TBS bootloader checks over the whole content: init ~0, poly
 * 0x04C11DB7, bit-reversed input bytes fed MSB first, result bit-reversed and
 * inverted.
 *
 * The feedback is taken when the CRC's top bit OR the data bit is set (not XOR
 * as in the usual CRC-32). The usual CRC-32 (zlib) is rejected by the radio.
 */
export function contentCrc32(content) {
  const c = toBytes(content);
  let crc = 0xffffffff | 0;
  for (let i = 0; i < c.length; i++) {
    let b = REV8[c[i]];
    for (let k = 0; k < 8; k++) {
      if (crc < 0 || b & 0x80) crc = (crc << 1) ^ 0x04c11db7;
      else crc <<= 1;
      b = (b << 1) & 0xff;
    }
  }
  return (rev32(crc >>> 0) ^ 0xffffffff) >>> 0;
}

// --------------------------------------------------------------------------
// firmware files

export class Firmware {
  constructor(type, hwid, fwid, content) {
    this.type = type;
    this.hwid = hwid >>> 0;
    this.fwid = fwid;
    this.content = Uint8Array.from(toBytes(content));
  }

  get version() {
    return `${this.fwid >> 8}.${this.fwid & 0xff}`;
  }

  header() {
    const h = new Uint8Array(11);
    h[0] = this.type;
    putU32be(h, 1, this.hwid);
    putU16be(h, 5, this.fwid);
    putU32be(h, 7, this.content.length);
    return h;
  }

  toBytes() {
    const body = concat(this.header(), this.content);
    return concat(body, [crc8(body)]);
  }
}

/** Parse a TBS firmware file (Uint8Array / ArrayBuffer). Throws FirmwareError. */
export function parseFirmware(data) {
  const b = toBytes(data);
  if (b.length < 12) throw new FirmwareError("file too short for a TBS firmware header");
  const type = b[0];
  const hwid = u32be(b, 1);
  const fwid = u16be(b, 5);
  const length = u32be(b, 7);
  if (b.length !== 11 + length + 1) {
    throw new FirmwareError(`length field says ${length} bytes of content, file has ${b.length - 12}`);
  }
  if (crc8(b.subarray(0, b.length - 1)) !== b[b.length - 1]) {
    throw new FirmwareError("file checksum (crc8) is wrong");
  }
  return new Firmware(type, hwid, fwid, b.subarray(11, 11 + length));
}

/** Refuse anything that is not a radio-window image starting at 0x0800C000. */
export function checkRadioImage(content) {
  const c = toBytes(content);
  const n = c.length;
  if (n < MIN_IMAGE) {
    // the bootloader always asks for (and CRCs) a whole first range of 0x1800 bytes
    throw new FirmwareError(`image is ${n} bytes; the bootloader needs at least ${MIN_IMAGE}`);
  }
  if (n > APP_MAX) {
    throw new FirmwareError(
      `image is ${n} bytes; the radio window holds ${APP_MAX} ` +
        "(it must end below the XF firmware at 0x080C0000)"
    );
  }
  const sp = u32le(c, 0);
  const reset = u32le(c, 4);
  if (!((0x10000000 < sp && sp <= 0x10010000) || (0x20000000 < sp && sp <= 0x20020000))) {
    throw new FirmwareError(`initial stack pointer 0x${hex(sp, 8)} is not in RAM: not a firmware image`);
  }
  const entry = (reset & ~1) >>> 0;
  if (!(reset & 1) || !(APP_BASE + 4 <= entry && entry < APP_BASE + n)) {
    throw new FirmwareError(
      `reset vector 0x${hex(reset, 8)} is not inside this image at 0x${hex(APP_BASE, 8)}: ` +
        "the image was not linked for the radio window"
    );
  }
}

/** Throws FirmwareError unless `fw` is a Mambo radio firmware for the PAGE window. */
export function checkRadioFirmware(fw) {
  if (((fw.hwid & HWID_MASK) >>> 0) === HWID_XF) {
    throw new FirmwareError(
      "this is a Tracer (XF) firmware file: it is flashed in MENU mode, which this tool never uses"
    );
  }
  if (((fw.hwid & HWID_MASK) >>> 0) !== HWID_RADIO) {
    throw new FirmwareError(`hardware ID 0x${hex(fw.hwid, 8)} is not the Mambo radio (0x${hex(HWID_RADIO, 8)})`);
  }
  checkRadioImage(fw.content);
}

/**
 * Pad to the bootloader's 512-byte program block with 0x00 (not 0xFF: with the
 * bootloader's CRC, 32 one-bits in a row make it forget everything before them).
 */
export function padToBlock(image) {
  const b = toBytes(image);
  const pad = (PROGRAM_BLOCK - (b.length % PROGRAM_BLOCK)) % PROGRAM_BLOCK;
  return concat(b, new Uint8Array(pad));
}

/** Wrap a raw radio image (firmware.bin) as a TBS firmware file object. */
export function pack(image, fwid) {
  const padded = padToBlock(image);
  checkRadioImage(padded);
  const fw = new Firmware(0, HWID_RADIO, fwid, padded);
  checkRadioFirmware(fw);
  return fw;
}

/**
 * {name, data} of the SD card copy of a TBS receiver firmware file, for the
 * Tracer TX firmware's over-the-air receiver update (/CROSSFIRE/OTA/<name>):
 *     type | hardware id | version | length N   (the download's 11 bytes)
 *     crc8(those 11 bytes) | N bytes content | crc8(content)
 */
export function otaFile(fw) {
  if (fw.type !== 0 || !OTA_HWIDS.includes((fw.hwid & HWID_MASK) >>> 0)) {
    throw new FirmwareError(
      `hardware ID 0x${hex(fw.hwid, 8)} is not a receiver firmware XF updates over the air ` +
        "(0x000B60xx Tracer receivers, 0x000110xx Crossfire receivers)"
    );
  }
  const head = fw.header();
  const data = concat(head, [crc8(head)], fw.content, [crc8(fw.content)]);
  return { name: `${hex(fw.hwid >>> 8, 3)}_${hex(fw.fwid, 4)}.bin`, data };
}

export function describe(fw) {
  if (fw.content.length < 8) throw new FirmwareError("content too short for a vector table");
  const sp = u32le(fw.content, 0);
  const reset = u32le(fw.content, 4);
  const n = fw.content.length;
  return (
    `type ${fw.type}, hardware ID 0x${hex(fw.hwid, 8)}, version ${fw.version} (0x${hex(fw.fwid, 4)}), ` +
    `${n} bytes -> 0x${hex(APP_BASE, 8)}-0x${hex(APP_BASE + n - 1, 8)}, ` +
    `SP 0x${hex(sp, 8)}, reset 0x${hex(reset, 8)}, crc32 0x${hex(contentCrc32(fw.content), 8)}`
  );
}

// --------------------------------------------------------------------------
// CRSF frames

export function frame(ftype, dst, org, payload = []) {
  const body = concat([ftype, dst, org], toBytes(payload));
  return concat([CRSF_SYNC, body.length + 1], body, [crc8(body)]);
}

/**
 * A frame at the start of `data` (any first byte: the bootloader puts the
 * destination address there), or null.
 */
export function parseFrame(data) {
  const b = toBytes(data);
  if (b.length < 4) return null;
  const n = b[1];
  if (n < 2 || n > 62 || b.length < n + 2) return null;
  const f = Uint8Array.from(b.subarray(0, n + 2));
  return crc8(f.subarray(2, f.length - 1)) === f[f.length - 1] ? f : null;
}

export class DeviceInfo {
  constructor(f) {
    this.origin = f[4];
    const p = f.subarray(5, f.length - 1);
    let end = p.indexOf(0);
    if (end < 0) end = p.length;
    this.name = String.fromCharCode(...p.subarray(0, end)); // latin-1
    const rest = p.subarray(end + 1);
    if (rest.length >= 12) {
      this.serial = u32be(rest, 0);
      this.hwid = u32be(rest, 4);
      this.fwid = u32be(rest, 8);
    } else {
      this.serial = this.hwid = this.fwid = 0;
    }
  }

  get mode() {
    const fam = (this.hwid & HWID_MASK) >>> 0;
    if (this.origin === ADDR_RADIO && fam === HWID_RADIO) return "PAGE";
    if (this.origin === ADDR_XF || fam === HWID_XF) return "MENU";
    return "?";
  }

  toString() {
    return (
      `'${this.name}' at 0x${hex(this.origin, 2)}, hardware ID 0x${hex(this.hwid, 8)}, ` +
      `firmware ID 0x${hex(this.fwid, 8)}, serial 0x${hex(this.serial, 8)} -> ${this.mode} mode`
    );
  }
}

// --------------------------------------------------------------------------
// update protocol

const defaultClock = () =>
  typeof performance !== "undefined" && performance.now ? performance.now() : Date.now();

export class Updater {
  /**
   * @param link  {send(frame), recv(timeoutMs) -> frame|null, close()}
   * @param opts  {log(text), progress(what: "erase"|"write", pct), clock() -> ms}
   */
  constructor(link, { log = () => {}, progress = () => {}, clock = defaultClock } = {}) {
    this.link = link;
    this.log = log;
    this.progress = progress;
    this.clock = clock;
    this.others = new Map();
    this.finalRangeSent = false;
    this.restarted = false;
  }

  /** Next 0x38 frame from the radio address, or null on timeout. */
  async _recvFw(timeoutMs) {
    const deadline = this.clock() + timeoutMs;
    for (;;) {
      const left = deadline - this.clock();
      if (left <= 0) return null;
      const f = await this.link.recv(left);
      if (f == null) return null;
      if (f[2] === T_FW_UPDATE && f[4] === ADDR_RADIO && f.length >= 7) return f;
    }
  }

  /**
   * Device info of the bootloader itself (from 0xEA or 0xEE).
   *
   * The ping is a broadcast: the bootloader also passes it to the radio's other
   * CRSF devices (the Mambo's WiFi module answers from 0x12), in no fixed
   * order. Their answers are kept in this.others and skipped.
   */
  async deviceInfo(timeoutMs = 1000, tries = 3) {
    this.others = new Map();
    for (let t = 0; t < tries; t++) {
      await this.link.send(frame(T_PING, 0x00, ADDR_HOST));
      const deadline = this.clock() + timeoutMs;
      let left;
      while ((left = deadline - this.clock()) > 0) {
        const f = await this.link.recv(left);
        if (f == null) break;
        if (f[2] !== T_DEVICE_INFO || f.length < 7) continue;
        const info = new DeviceInfo(f);
        if (info.origin === ADDR_RADIO || info.origin === ADDR_XF) return info;
        this.others.set(info.origin, info);
      }
    }
    return null;
  }

  async requirePageMode() {
    const info = await this.deviceInfo();
    for (const other of this.others.values()) this.log(`also on the bus: ${other}`);
    if (info == null) {
      throw new UpdateError(
        "the bootloader did not answer. Switch the radio off, hold PAGE, switch it on, " +
          "keep PAGE held for 2 s, then plug in USB"
      );
    }
    this.log(`radio: ${info}`);
    if (info.mode === "MENU") {
      throw new UpdateError(
        "the radio is in MENU mode (Tracer/XF update). Nothing was sent. Unplug USB, " +
          "switch off, and start again holding PAGE instead"
      );
    }
    if (info.mode !== "PAGE") throw new UpdateError("not a Mambo bootloader in PAGE mode. Nothing was sent");
    return info;
  }

  /** Flash `fw` (a checked radio Firmware) into the radio window. Returns the content CRC-32. */
  async flash(fw, { eraseTimeoutMs = 30000, replyTimeoutMs = 2000, retries = 10 } = {}) {
    checkRadioFirmware(fw);
    const content = fw.content;
    const total = content.length;
    await this.requirePageMode();

    const crc = contentCrc32(content);
    const head = new Uint8Array(16);
    head[0] = FW_HEADER;
    head[1] = fw.type;
    putU32be(head, 2, fw.hwid);
    putU16be(head, 6, fw.fwid);
    putU32be(head, 8, total);
    putU32be(head, 12, crc);
    await this.link.send(frame(T_FW_UPDATE, ADDR_RADIO, ADDR_HOST, head));
    // the radio erases the window, then asks for the first range
    let f = await this._recvFw(3000);
    if (f == null) throw new UpdateError("the radio did not accept the update header. Nothing was erased");
    const deadline = this.clock() + eraseTimeoutMs;
    while (f == null || f[5] !== FW_ASK) {
      if (f != null && f[5] === FW_ERASE_PROGRESS) this.progress("erase", f[6]);
      if (this.clock() >= deadline) throw new UpdateError("timed out while the radio erased its flash");
      f = await this._recvFw(deadline - this.clock());
    }

    this.finalRangeSent = false;
    this.restarted = false;
    try {
      for (;;) {
        const start = u32be(f, 6);
        const end = u32be(f, 10);
        if (start === 0 && end === 0) break; // all ranges in, CRC good
        if (
          start % CHUNK ||
          !(start < end && end <= total) ||
          Math.ceil((end - start) / CHUNK) > MAX_CHUNKS_PER_RANGE
        ) {
          throw new UpdateError(`the radio asked for an unexpected range 0x${hex(start, 1)}-0x${hex(end, 1)}`);
        }
        this.progress("write", Math.floor((100 * start) / total));
        f = await this._sendRange(content, start, end, total, replyTimeoutMs, retries);
      }

      // the radio repeats "finished" for a while, then starts the new firmware
      const endBy = this.clock() + 3000;
      while (this.clock() < endBy) {
        const g = await this._recvFw(endBy - this.clock());
        if (g == null || g[5] === FW_FINISHED) break;
      }
    } catch (e) {
      if (!(e instanceof LinkGone)) throw e;
      // In update mode the bootloader only drops USB on its success path: CRC
      // good, then USB off and a jump to the new firmware. Its "finished"
      // frames may not make it out before that.
      if (!this.finalRangeSent) {
        throw new UpdateError(
          "the radio left USB in the middle of the update. Its radio window is partly " +
            "written: put it back in PAGE mode and run flash again"
        );
      }
      this.restarted = true;
      this.log(
        "the radio left USB right after the last range: the bootloader only does that once " +
          "its CRC check has passed, to start the new firmware"
      );
    }
    this.progress("write", 100);
    return crc;
  }

  async _sendRange(content, start, end, total, replyTimeoutMs, retries) {
    const count = Math.ceil((end - start) / CHUNK);
    let missing = Array.from({ length: count }, (_, i) => i);
    for (let r = 0; r < retries; r++) {
      for (const i of missing) {
        const a = start + i * CHUNK;
        await this.link.send(
          frame(T_FW_UPDATE, ADDR_RADIO, ADDR_HOST, concat([FW_DATA, i, count], content.subarray(a, Math.min(a + CHUNK, end))))
        );
      }
      await this.link.send(frame(T_FW_UPDATE, ADDR_RADIO, ADDR_HOST, [FW_RANGE_DONE]));
      if (end === total) this.finalRangeSent = true;
      // complete: the radio programs the range and asks for the next one
      // incomplete: it reports which chunks it still lacks
      const deadline = this.clock() + replyTimeoutMs;
      let left;
      while ((left = deadline - this.clock()) > 0) {
        const f = await this._recvFw(left);
        if (f == null) break;
        if (f[5] === FW_ASK) {
          const s = u32be(f, 6);
          const e = u32be(f, 10);
          if (s !== start || e !== end) return f;
          if (end === total) {
            // after the last range the radio checks the CRC-32; on a mismatch
            // it asks for that range again and stops listening
            throw new UpdateError(
              "the radio rejected the image (CRC-32 check failed after the last range). " +
                "Its radio window is erased now: run flash again, or restore FreedomTX the same way"
            );
          }
          missing = Array.from({ length: count }, (_, i) => i); // it wants the whole range again
          break;
        } else if (f[5] === FW_RANGE_REPORT && f.length >= 15) {
          const s = u32be(f, f.length - 9);
          const e = u32be(f, f.length - 5);
          if (s === start && e === end) {
            const bitmap = f.subarray(6, 6 + Math.ceil(count / 8));
            missing = [];
            for (let i = 0; i < count; i++) if (!((bitmap[i >> 3] >> (i & 7)) & 1)) missing.push(i);
            if (missing.length) break;
          }
        } else if (f[5] === FW_FINISHED) {
          return frame(T_FW_UPDATE, ADDR_HOST, ADDR_RADIO, concat([FW_ASK], new Uint8Array(8)));
        }
      }
    }
    throw new UpdateError(
      `range 0x${hex(start, 1)}-0x${hex(end, 1)} did not go through after ${retries} tries. ` +
        "The radio window is partly written: run flash again"
    );
  }
}
