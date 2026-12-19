// Unit tests for docs/js/mambo-fw.js: file format, checks and checksums,
// against fixed values and against tools/mambo_fw.py (when the venv is there).
// Synthetic inputs only.

import { test } from "node:test";
import assert from "node:assert/strict";

import * as fw from "../../docs/js/mambo-fw.js";
import { pyReference, rawImage, randomBytes, toHex, fromHex } from "./helpers.mjs";

const enc = (s) => new TextEncoder().encode(s);

function radioFile(seed = 1, size = 20000, fwid = 0x020c) {
  return fw.pack(rawImage(seed, size), fwid);
}

// -- fixed values (computed once with tools/mambo_fw.py) -------------------------------

test("crc8 poly 0xD5 check value", () => {
  assert.equal(fw.crc8(enc("123456789")), 0xbc);
  assert.equal(fw.crc8([]), 0);
});

test("content CRC-32 (bootloader variant) fixed values", () => {
  assert.equal(fw.contentCrc32(enc("123456789")), 0xa47aa28f);
  const c = new Uint8Array(768).map((_, i) => i & 0xff);
  assert.equal(fw.contentCrc32(c), 0x492f023d);
  assert.equal(fw.contentCrc32(new Uint8Array(0)), 0);
});

test("CRC OR quirk: 32 one-bits make the CRC forget, zero padding keeps it meaningful", () => {
  const a = new Uint8Array(256 * 30).map((_, i) => i & 0xff);
  const b = new Uint8Array(256 * 30).map((_, i) => 255 - (i & 0xff));
  const ff = [0xff, 0xff, 0xff, 0xff];
  assert.equal(fw.contentCrc32([...a, ...ff]), fw.contentCrc32([...b, ...ff]));
  assert.notEqual(fw.contentCrc32(fw.padToBlock([...a, 1])), fw.contentCrc32(fw.padToBlock([...b, 1])));
});

test("padding to 512-byte program blocks with zeros", () => {
  const f = radioFile(1, 0x1800 + 1);
  assert.equal(f.content.length, 0x1a00);
  assert.ok(f.content.subarray(0x1801).every((x) => x === 0));
});

test("file round trip and header layout", () => {
  const f = radioFile();
  const data = f.toBytes();
  assert.equal(toHex(data.subarray(0, 11)), "00" + "00041000" + "020c" + f.content.length.toString(16).padStart(8, "0"));
  const back = fw.parseFirmware(data);
  assert.equal(back.hwid, 0x41000);
  assert.equal(back.fwid, 0x020c);
  assert.equal(back.version, "2.12");
  assert.deepEqual(back.content, f.content);
  fw.checkRadioFirmware(back);
});

test("parseFirmware refusals", () => {
  const data = radioFile().toBytes();
  assert.throws(() => fw.parseFirmware(data.subarray(0, 11)), /too short/);
  assert.throws(() => fw.parseFirmware(data.subarray(0, data.length - 2)), /length field says \d+ bytes of content, file has \d+/);
  const bad = Uint8Array.from(data);
  bad[bad.length - 1] ^= 1;
  assert.throws(() => fw.parseFirmware(bad), /crc8/);
  assert.throws(() => fw.parseFirmware(bad), fw.FirmwareError);
});

test("checkRadioFirmware refusals", () => {
  const ok = radioFile();
  const withHwid = (hwid) => new fw.Firmware(0, hwid, 0, ok.content);
  assert.throws(() => fw.checkRadioFirmware(withHwid(0x000b1001)), /Tracer \(XF\).*MENU mode/);
  assert.throws(() => fw.checkRadioFirmware(withHwid(0x00012300)), /0x00012300 is not the Mambo radio \(0x00041000\)/);
  fw.checkRadioFirmware(withHwid(0x00041001)); // same family

  const radio = (content) => new fw.Firmware(0, 0x41000, 0, content);
  assert.throws(() => fw.checkRadioFirmware(radio(rawImage(1, 0x1000))), /image is 4096 bytes; the bootloader needs at least 6144/);
  assert.throws(() => fw.checkRadioFirmware(radio(rawImage(1, fw.APP_MAX + 4))), /737284 bytes; the radio window holds 737280/);
  assert.throws(() => fw.checkRadioFirmware(radio(rawImage(1, 0x2000, 0x08000201))), /reset vector 0x08000201 is not inside/);
  assert.throws(() => fw.checkRadioFirmware(radio(rawImage(1, 0x2000, 0x0800c100))), /reset vector/); // not Thumb
  assert.throws(() => fw.checkRadioFirmware(radio(rawImage(1, 0x2000, 0x0800e001))), /reset vector/); // past the end
  assert.throws(() => fw.checkRadioFirmware(radio(rawImage(1, 0x2000, 0x0800c101, 0x08000000))), /stack pointer 0x08000000 is not in RAM/);
  fw.checkRadioFirmware(radio(rawImage(1, 0x2000, 0x0800c101, 0x10010000))); // CCM stack is fine
  assert.throws(() => fw.pack(rawImage(1, 0x1000), 0), /at least/);
});

test("otaFile layout and name", () => {
  const content = new Uint8Array(768).map((_, i) => i & 0xff);
  const { name, data } = fw.otaFile(new fw.Firmware(0, 0x000b6001, 0x0630, content));
  assert.equal(name, "B60_0630.bin");
  assert.equal(toHex(data.subarray(0, 12)), "00000b60010630000003006c");
  assert.deepEqual(data.subarray(12, data.length - 1), content);
  assert.equal(data[data.length - 1], fw.crc8(content));
  assert.equal(fw.otaFile(new fw.Firmware(0, 0x00011003, 0x0102, content)).name, "110_0102.bin");
});

test("otaFile refuses radio and Tracer TX files", () => {
  for (const hwid of [0x00041001, 0x000b1001]) {
    assert.throws(() => fw.otaFile(new fw.Firmware(0, hwid, 0x0630, new Uint8Array(16))), /not a receiver firmware/);
  }
  assert.throws(() => fw.otaFile(new fw.Firmware(1, 0x000b6001, 0x0630, new Uint8Array(16))), fw.FirmwareError);
});

test("CRSF frames", () => {
  const f = fw.frame(fw.T_PING, 0, fw.ADDR_HOST);
  assert.equal(toHex(f), "c804280010" + fw.crc8([0x28, 0, 0x10]).toString(16).padStart(2, "0"));
  assert.deepEqual(fw.parseFrame([...f, 0, 0, 0]), f);
  const bad = Uint8Array.from(f);
  bad[3] ^= 1;
  assert.equal(fw.parseFrame(bad), null);
  assert.equal(fw.parseFrame([0xc8, 1, 0, 0]), null);
});

// -- against tools/mambo_fw.py ----------------------------------------------------------------

test("same results as tools/mambo_fw.py", (t) => {
  const cases = [];
  const expect = []; // [description, js function]
  const add = (c, js) => {
    cases.push(c);
    expect.push(js);
  };
  const call = (f) => {
    try {
      return { ok: f() };
    } catch (e) {
      if (!(e instanceof fw.FirmwareError)) throw e;
      return { error: e.message };
    }
  };
  const asFw = (c) => new fw.Firmware(c.type, c.hwid, c.fwid, fromHex(c.data));

  for (const n of [0, 1, 7, 48, 255, 4096]) {
    const d = randomBytes(n + 3, n);
    add({ op: "crc8", data: toHex(d) }, () => fw.crc8(d));
    add({ op: "crc32", data: toHex(d) }, () => fw.contentCrc32(d));
    add({ op: "pad", data: toHex(d) }, () => toHex(fw.padToBlock(d)));
  }

  const images = [
    rawImage(1, 20000),
    rawImage(2, 0x1800),
    rawImage(3, 0x1000),
    rawImage(4, fw.APP_MAX),
    rawImage(5, fw.APP_MAX + 4),
    rawImage(6, 0x2000, 0x08000201),
    rawImage(7, 0x2000, 0x0800c100),
    rawImage(8, 0x2000, 0x0800c101, 0x20020004),
    rawImage(9, 0x2000, 0x0800c101, 0x10008000),
  ];
  const hwids = [0x00041000, 0x00041001, 0x000b1001, 0x00012300, 0x000b6001, 0x00011003];
  for (const [i, img] of images.entries()) {
    for (const hwid of i === 0 ? hwids : [0x00041000]) {
      const c = { type: 0, hwid, fwid: 0x020c, data: toHex(img) };
      add({ op: "check", ...c }, () => (fw.checkRadioFirmware(asFw(c)), true));
    }
  }
  const small = { type: 0, hwid: 0x00041000, fwid: 0x0203, data: toHex(rawImage(10, 0x2000)) };
  add({ op: "describe", ...small }, () => fw.describe(asFw(small)));
  add({ op: "to_bytes", ...small }, () => toHex(asFw(small).toBytes()));

  const file = asFw(small).toBytes();
  const corrupt = Uint8Array.from(file);
  corrupt[100] ^= 0x40;
  for (const d of [file, file.subarray(0, 11), file.subarray(0, 500), corrupt, new Uint8Array(12)]) {
    add({ op: "parse", data: toHex(d) }, () => {
      const p = fw.parseFirmware(d);
      return { type: p.type, hwid: p.hwid, fwid: p.fwid, content: toHex(p.content), version: p.version };
    });
  }

  for (const [type, hwid, fwid] of [[0, 0x000b6001, 0x0611], [0, 0x000110a2, 0x0301], [0, 0x00041001, 0x0630], [0, 0x000b1001, 0x0630], [2, 0x000b6001, 0x0630]]) {
    const c = { type, hwid, fwid, data: toHex(randomBytes(hwid, 1000)) };
    add({ op: "ota", ...c }, () => {
      const r = fw.otaFile(asFw(c));
      return { name: r.name, data: toHex(r.data) };
    });
  }

  const payload = randomBytes(11, 51);
  add({ op: "frame", ftype: 0x38, dst: 0xea, org: 0x10, data: toHex(payload) }, () => toHex(fw.frame(0x38, 0xea, 0x10, payload)));
  const info = fw.frame(fw.T_DEVICE_INFO, 0x10, 0xea, [...enc("TEST NAME"), 0, 0, 0, 0x12, 0x34, 0, 4, 0x10, 1, 0, 0, 1, 2, 0, 1]);
  add({ op: "parse_frame", data: toHex([...info, 0, 0]) }, () => toHex(fw.parseFrame([...info, 0, 0])));
  for (const [org, hw] of [[0xea, [0, 4, 0x10, 1]], [0xee, [0, 0x0b, 0x10, 1]], [0x12, [0, 3, 0x80, 1]]]) {
    const f = fw.frame(fw.T_DEVICE_INFO, 0x10, org, [...enc("X"), 0, 0, 0, 0, 7, ...hw, 0, 0, 1, 2]);
    add({ op: "device_info", data: toHex(f) }, () => {
      const d = new fw.DeviceInfo(f);
      return { str: String(d), mode: d.mode, name: d.name };
    });
  }

  const want = pyReference(cases);
  if (want == null) {
    t.skip("Python venv not found (tools/venv): cross-check against tools/mambo_fw.py skipped");
    return;
  }
  assert.equal(want.length, cases.length);
  for (const [i, c] of cases.entries()) {
    assert.deepEqual(call(expect[i]), want[i], `case ${i}: ${c.op}`);
  }
});
