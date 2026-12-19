// docs/js/mambo-fw.js Updater against the real TBS bootloader code, run in the
// unicorn emulator by tests/web/bootloader_bridge.py (the same setup as
// tests/mambo/test_flasher.py). Skips when FIRMWARE.BIN or the venv is missing.

import { test, before, after } from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";

import * as fw from "../../docs/js/mambo-fw.js";
import { Bridge, BridgeLink, ROOT, rawImage } from "./helpers.mjs";

let bridge = null;
let skip = null;

before(async () => {
  const r = await Bridge.start();
  if (r.skip) skip = r.skip;
  else bridge = r.bridge;
});

after(async () => {
  if (bridge) await bridge.quit();
});

const SECTORS_3_TO_9 = [3, 4, 5, 6, 7, 8, 9];

function testImage(seed = 1, size = 20000) {
  return fw.pack(rawImage(seed, size), 0x020c);
}

async function open(t, mode = "page") {
  if (skip) {
    t.skip(skip);
    return null;
  }
  const link = new BridgeLink(bridge);
  assert.ok(await link.open(mode), "bootloader did not reach its update loop");
  return link;
}

function updater(link, log = null) {
  return new fw.Updater(link, { log: log ? (s) => log.push(s) : () => {}, clock: link.clock });
}

async function checkFlashed(link, image) {
  const r = await link.check(image.content);
  assert.ok(r.content_ok, "image in the radio window");
  assert.ok(r.rest_erased, "rest of the window erased, no left-over bytes");
  assert.ok(r.boot_untouched, "bootloader must be untouched");
  assert.ok(r.xf_untouched, "XF must be untouched");
  return r;
}

/** The Mambo's WiFi module (CRSF 0x12) also answers the ping, before the bootloader. */
function wifiAnswersFirst(link) {
  const wifi = fw.frame(fw.T_DEVICE_INFO, fw.ADDR_HOST, 0x12, [
    ...new TextEncoder().encode("Mambo Wifi"), 0,
    0x00, 0x3a, 0x41, 0xd6, 0x00, 0x03, 0x80, 0x01, 0x00, 0x00, 0x01, 0x29, 0, 1,
  ]);
  const send = link.send.bind(link);
  const recv = link.recv.bind(link);
  const pending = [];
  link.send = async (f) => {
    if (f[2] === fw.T_PING) pending.push(wifi);
    await send(f);
  };
  link.recv = async (ms) => (pending.length ? pending.shift() : recv(ms));
}

/** What the real radio did: its last frames never reach the PC, and USB goes away when it starts the firmware. */
function usbDropsAtRestart(link) {
  const recv = link.recv.bind(link);
  link.recv = async (ms) => {
    for (;;) {
      const f = await recv(ms);
      if (link.started) throw new fw.LinkGone("USB read failed: the radio left USB");
      if (f == null) return null;
      const final =
        f[2] === fw.T_FW_UPDATE && (f[5] === fw.FW_FINISHED || (f[5] === fw.FW_ASK && f.subarray(6, 14).every((x) => x === 0)));
      if (!final) return f;
    }
  };
}

// -- device info -------------------------------------------------------------------

test("PAGE mode answers as the radio", async (t) => {
  const link = await open(t);
  if (!link) return;
  const info = await updater(link).deviceInfo();
  assert.ok(info);
  assert.deepEqual([info.origin, (info.hwid & fw.HWID_MASK) >>> 0, info.mode], [fw.ADDR_RADIO, fw.HWID_RADIO, "PAGE"]);
});

test("MENU mode answers as XF", async (t) => {
  const link = await open(t, "menu");
  if (!link) return;
  const info = await updater(link).deviceInfo();
  assert.ok(info);
  assert.deepEqual([info.origin, (info.hwid & fw.HWID_MASK) >>> 0, info.mode], [fw.ADDR_XF, fw.HWID_XF, "MENU"]);
});

test("other devices answering the ping are skipped", async (t) => {
  const link = await open(t);
  if (!link) return;
  wifiAnswersFirst(link);
  const up = updater(link);
  const info = await up.deviceInfo();
  assert.equal(info.mode, "PAGE");
  assert.equal(up.others.get(0x12).name, "Mambo Wifi");
  assert.equal(up.others.get(0x12).mode, "?");
});

// -- full update ---------------------------------------------------------------------

test("flash a small image", async (t) => {
  const link = await open(t);
  if (!link) return;
  const image = testImage();
  const log = [];
  const progress = [];
  const up = new fw.Updater(link, { log: (s) => log.push(s), clock: link.clock, progress: (w, p) => progress.push([w, p]) });
  const crc = await up.flash(image);
  assert.equal(crc, fw.contentCrc32(image.content));
  const r = await checkFlashed(link, image);
  assert.deepEqual(r.erased, SECTORS_3_TO_9, "PAGE erases sectors 3-9 only");
  assert.ok(r.finished_seen, "radio reported success");
  assert.match(log[0], /PAGE mode/);
  assert.ok(progress.some(([w]) => w === "erase"));
  assert.deepEqual(progress.at(-1), ["write", 100]);
  assert.ok(link.sent.every((f) => f[3] === 0 || f[3] === fw.ADDR_RADIO), "frames only to the PAGE bootloader");
});

for (const size of [0x1800, 0x1800 + 1, 0x1800 + 48, 0x1800 * 2 - 43, 0x1800 * 2]) {
  test(`range edges: ${size} bytes`, async (t) => {
    const link = await open(t);
    if (!link) return;
    const image = testImage(size, size);
    await updater(link).flash(image);
    await checkFlashed(link, image);
  });
}

test("flash the EdgeTX release image (build/mambo/edgetx_mambo.bin)", async (t) => {
  const path = join(ROOT, "build", "mambo", "edgetx_mambo.bin");
  if (!existsSync(path)) {
    t.skip("build/mambo/edgetx_mambo.bin not found");
    return;
  }
  const link = await open(t);
  if (!link) return;
  const image = fw.parseFirmware(readFileSync(path));
  fw.checkRadioFirmware(image);
  const crc = await updater(link).flash(image);
  assert.equal(crc, fw.contentCrc32(image.content));
  const r = await checkFlashed(link, image);
  assert.ok(r.finished_seen);
});

test("flash with the WiFi module on the bus", async (t) => {
  const link = await open(t);
  if (!link) return;
  wifiAnswersFirst(link);
  const log = [];
  const image = testImage();
  await updater(link, log).flash(image);
  await checkFlashed(link, image);
  assert.ok(log.some((s) => s.includes("Mambo Wifi")));
});

test("lost data frames are resent", async (t) => {
  const link = await open(t);
  if (!link) return;
  const image = testImage(1, 0x1800 * 2);
  const send = link.send.bind(link);
  const dropped = [];
  link.send = async (f) => {
    if (f[2] === fw.T_FW_UPDATE && f[5] === fw.FW_DATA && [0, 7, 127].includes(f[6]) && dropped.length < 6) {
      dropped.push(f[6]);
      return;
    }
    await send(f);
  };
  await updater(link).flash(image);
  assert.ok(dropped.length);
  await checkFlashed(link, image);
});

test("restart right after the last range is success", async (t) => {
  const link = await open(t);
  if (!link) return;
  usbDropsAtRestart(link);
  const image = testImage(1, 0x1800 * 3 + 100);
  const log = [];
  const up = updater(link, log);
  await up.flash(image);
  assert.ok(up.restarted);
  const r = await checkFlashed(link, image);
  assert.ok(r.leave_flag, "the bootloader chose to leave update mode");
  assert.ok(log.some((s) => s.includes("left USB right after the last range")));
});

// -- refusals ---------------------------------------------------------------------------

test("MENU mode is refused before anything but pings is sent", async (t) => {
  const link = await open(t, "menu");
  if (!link) return;
  await assert.rejects(updater(link).flash(testImage()), (e) => e instanceof fw.UpdateError && /MENU mode/.test(e.message));
  assert.ok(link.sent.length > 0 && link.sent.every((f) => f[2] === fw.T_PING), "only pings may be sent");
  const r = await link.check(new Uint8Array(0));
  assert.deepEqual(r.erased, []);
  assert.ok(r.xf_untouched && r.boot_untouched);
});

test("the bootloader itself rejects a radio header in MENU mode", async (t) => {
  const link = await open(t, "menu");
  if (!link) return;
  const up = updater(link);
  up.requirePageMode = async () => null; // bypass the first line of defence
  await assert.rejects(up.flash(testImage()), /did not accept/);
  await link.run(1000);
  const r = await link.check(new Uint8Array(0));
  assert.deepEqual(r.erased, []);
  assert.ok(r.xf_untouched);
});

test("only other devices answering is refused, nothing but pings sent", async (t) => {
  const link = await open(t);
  if (!link) return;
  wifiAnswersFirst(link);
  const recv = link.recv;
  link.recv = async (ms) => {
    // bootloader replies never reach USB
    let f = await recv(ms);
    while (f != null && (f[4] === fw.ADDR_RADIO || f[4] === fw.ADDR_XF)) f = await recv(ms);
    return f;
  };
  await assert.rejects(updater(link).flash(testImage()), /bootloader did not answer/);
  assert.ok(link.sent.every((f) => f[2] === fw.T_PING));
  assert.deepEqual((await link.check(new Uint8Array(0))).erased, []);
});

test("USB lost before the last range is an error", async (t) => {
  const link = await open(t);
  if (!link) return;
  const image = testImage(1, 0x1800 * 3 + 100);
  const recv = link.recv.bind(link);
  let unplugged = false;
  link.recv = async (ms) => {
    const f = await recv(ms);
    if (f != null && f[2] === fw.T_FW_UPDATE && f[5] === fw.FW_ASK && f[6] === 0 && f[7] === 0 && f[8] === 0x18 && f[9] === 0) {
      unplugged = true;
      throw new fw.LinkGone("USB read failed: the radio left USB");
    }
    return f;
  };
  await assert.rejects(updater(link).flash(image), (e) => !(e instanceof fw.LinkGone) && /middle of the update/.test(e.message));
  assert.ok(unplugged);
});

test("a wrong CRC-32 in the header is reported by the radio", async (t) => {
  const link = await open(t);
  if (!link) return;
  const send = link.send.bind(link);
  link.send = async (f) => {
    if (f[2] === fw.T_FW_UPDATE && f[5] === fw.FW_HEADER) {
      f = Uint8Array.from(f);
      f[20] ^= 1; // last byte of the CRC-32
      f[f.length - 1] = fw.crc8(f.subarray(2, f.length - 1));
    }
    await send(f);
  };
  await assert.rejects(updater(link).flash(testImage()), /CRC-32/);
});

for (const hwid of [fw.HWID_XF, 0x00012300]) {
  test(`wrong hardware ID 0x${hwid.toString(16)} refused before USB`, async (t) => {
    const link = await open(t);
    if (!link) return;
    const image = testImage();
    image.hwid = hwid;
    await assert.rejects(updater(link).flash(image), fw.FirmwareError);
    assert.equal(link.sent.length, 0);
  });
}
