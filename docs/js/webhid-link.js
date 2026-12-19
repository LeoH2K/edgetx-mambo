// WebHID link for the TBS Mambo bootloader (Chrome / Edge on a desktop).
//
// CRSF frames travel in HID reports: one frame at the start of each report,
// zero padded to the report length (64 bytes on the Mambo). This mirrors
// WinHidLink in tools/mambo_fw.py, where the extra first byte of each Windows
// report buffer is the report ID; WebHID passes the report ID separately.
//
// SPDX-License-Identifier: GPL-2.0-only

import { USB_VID, USB_PID, UpdateError, LinkGone, parseFrame } from "./mambo-fw.js";

export const HID_FILTERS = [{ vendorId: USB_VID, productId: USB_PID }];

export function webHidSupported() {
  return typeof navigator !== "undefined" && "hid" in navigator && globalThis.isSecureContext !== false;
}

function reportInfo(device, kind) {
  // [reportId, payload bytes] of the first input/output report the device describes
  for (const c of device.collections || []) {
    for (const r of c[kind] || []) {
      let bits = 0;
      for (const item of r.items || []) bits += (item.reportSize || 0) * (item.reportCount || 0);
      if (bits) return [r.reportId || 0, Math.ceil(bits / 8)];
    }
  }
  return [0, 64];
}

const SEND_TIMEOUT_MS = 2000;

export class WebHidLink {
  /** Ask the user to pick the radio (needs a user gesture), then open it. */
  static async request() {
    if (!webHidSupported()) throw new UpdateError("this browser has no WebHID: use Chrome or Edge on a computer");
    const devices = await navigator.hid.requestDevice({ filters: HID_FILTERS });
    if (!devices || devices.length === 0) throw new UpdateError("no radio was chosen");
    const link = new WebHidLink(devices[0]);
    await link.open();
    return link;
  }

  constructor(device) {
    this.device = device;
    [this.outId, this.outLen] = reportInfo(device, "outputReports");
    [this.inId] = reportInfo(device, "inputReports");
    this.queue = [];
    this.waiter = null;
    this.gone = false;
    this.onDisconnect = null; // optional callback for the page
    this._onReport = (e) => {
      const bytes = new Uint8Array(e.data.buffer, e.data.byteOffset, e.data.byteLength);
      const f = parseFrame(bytes);
      if (f == null) return;
      this.queue.push(f);
      this._wake();
    };
    this._onHidDisconnect = (e) => {
      if (e.device !== this.device) return;
      this.gone = true;
      this._wake();
      if (this.onDisconnect) this.onDisconnect();
    };
  }

  get productName() {
    return this.device.productName || "";
  }

  async open() {
    if (!this.device.opened) await this.device.open();
    this.device.addEventListener("inputreport", this._onReport);
    navigator.hid.addEventListener("disconnect", this._onHidDisconnect);
  }

  _wake() {
    if (this.waiter) {
      const w = this.waiter;
      this.waiter = null;
      w();
    }
  }

  _goneError(what) {
    return new LinkGone(`USB ${what} failed: the radio left USB`);
  }

  async send(f) {
    if (this.gone) throw this._goneError("write");
    if (f.length > this.outLen) throw new UpdateError("frame longer than a HID report");
    const report = new Uint8Array(this.outLen);
    report.set(f);
    let timer;
    try {
      await Promise.race([
        this.device.sendReport(this.outId, report),
        new Promise((_, reject) => {
          timer = setTimeout(() => reject(new UpdateError("USB write timed out")), SEND_TIMEOUT_MS);
        }),
      ]);
    } catch (e) {
      if (e instanceof UpdateError && !this.gone) throw e;
      // a failed write right as the radio drops off USB: give the disconnect
      // event a moment to arrive before deciding which error it is
      if (!this.gone) await new Promise((r) => setTimeout(r, 300));
      if (this.gone || !this.device.opened) throw this._goneError("write");
      throw new UpdateError(`USB write failed (${e && e.message ? e.message : e})`);
    } finally {
      clearTimeout(timer);
    }
  }

  async recv(timeoutMs) {
    const deadline = Date.now() + Math.max(0, timeoutMs);
    for (;;) {
      if (this.queue.length) return this.queue.shift();
      if (this.gone) throw this._goneError("read");
      const left = deadline - Date.now();
      if (left <= 0) return null;
      await new Promise((resolve) => {
        const timer = setTimeout(() => {
          if (this.waiter === done) this.waiter = null;
          resolve();
        }, left);
        const done = () => {
          clearTimeout(timer);
          resolve();
        };
        this.waiter = done;
      });
    }
  }

  async close() {
    this.device.removeEventListener("inputreport", this._onReport);
    navigator.hid.removeEventListener("disconnect", this._onHidDisconnect);
    this._wake();
    try {
      if (this.device.opened) await this.device.close();
    } catch {
      // already gone
    }
  }
}
