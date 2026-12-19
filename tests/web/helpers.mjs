// Shared helpers for the web flasher tests (Node built-in test runner).

import { existsSync } from "node:fs";
import { spawn, spawnSync } from "node:child_process";
import { createInterface } from "node:readline";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

export const HERE = dirname(fileURLToPath(import.meta.url));
export const ROOT = resolve(HERE, "..", "..");

/** The project's Python venv (or $MAMBO_PYTHON), or null. */
export function findPython() {
  if (process.env.MAMBO_PYTHON) return process.env.MAMBO_PYTHON;
  for (const p of [join(ROOT, "tools", "venv", "Scripts", "python.exe"), join(ROOT, "tools", "venv", "bin", "python")]) {
    if (existsSync(p)) return p;
  }
  return null;
}

export const toHex = (b) => Buffer.from(b).toString("hex");
export const fromHex = (h) => new Uint8Array(Buffer.from(h, "hex"));

/** Run tests/web/py_reference.py on a list of cases (tools/mambo_fw.py results). */
export function pyReference(cases) {
  const py = findPython();
  if (!py) return null;
  const r = spawnSync(py, [join(HERE, "py_reference.py")], {
    input: JSON.stringify(cases),
    encoding: "utf8",
    maxBuffer: 256 * 1024 * 1024,
  });
  if (r.error) return null; // the interpreter could not be started
  if (r.status !== 0) throw new Error(`py_reference.py failed: ${r.stderr}`);
  return JSON.parse(r.stdout);
}

/** Small deterministic PRNG (xorshift32) for synthetic images. */
export function randomBytes(seed, n) {
  let x = seed >>> 0 || 1;
  const out = new Uint8Array(n);
  for (let i = 0; i < n; i++) {
    x ^= x << 13;
    x >>>= 0;
    x ^= x >>> 17;
    x ^= x << 5;
    x >>>= 0;
    out[i] = x & 0xff;
  }
  return out;
}

/** A raw radio image: vector table (SP 0x20020000, reset in the image) + random body. */
export function rawImage(seed, size, reset = 0x0800c000 + 0x101, sp = 0x20020000) {
  const b = randomBytes(seed, size);
  const dv = new DataView(b.buffer);
  dv.setUint32(0, sp, true);
  dv.setUint32(4, reset, true);
  return b;
}

/** The emulated bootloader process (tests/web/bootloader_bridge.py). */
export class Bridge {
  static async start() {
    const py = findPython();
    if (!py) return { skip: "Python venv not found (tools/venv); set MAMBO_PYTHON to override" };
    const b = new Bridge(py);
    let first;
    try {
      first = await b._next();
    } catch (e) {
      return { skip: `cannot start ${py}: ${e.message}` };
    }
    if (first.skip) {
      b.proc.kill();
      return { skip: first.skip };
    }
    if (!first.ready) throw new Error(`bridge did not start: ${JSON.stringify(first)} ${b.stderr}`);
    return { bridge: b };
  }

  constructor(py) {
    this.proc = spawn(py, ["-u", join(HERE, "bootloader_bridge.py")], { stdio: ["pipe", "pipe", "pipe"] });
    this.stderr = "";
    this.proc.stderr.on("data", (d) => {
      this.stderr = (this.stderr + d).slice(-4000);
    });
    this.lines = [];
    this.waiters = [];
    this.closed = false;
    createInterface({ input: this.proc.stdout }).on("line", (l) => {
      const w = this.waiters.shift();
      if (w) w.resolve(JSON.parse(l));
      else this.lines.push(JSON.parse(l));
    });
    const gone = (why) => {
      this.closed = true;
      for (const w of this.waiters.splice(0)) w.reject(new Error(why));
    };
    this.proc.on("exit", () => gone(`bridge exited: ${this.stderr}`));
    this.proc.on("error", (e) => gone(e.message));
  }

  _next() {
    if (this.lines.length) return Promise.resolve(this.lines.shift());
    if (this.closed) return Promise.reject(new Error(`bridge exited: ${this.stderr}`));
    return new Promise((resolve, reject) => this.waiters.push({ resolve, reject }));
  }

  async call(req) {
    this.proc.stdin.write(JSON.stringify(req) + "\n");
    const r = await this._next();
    if (r.error) throw new Error(`bridge: ${r.error}`);
    return r;
  }

  async quit() {
    if (this.closed) return;
    this.proc.stdin.write(JSON.stringify({ cmd: "quit" }) + "\n");
    this.proc.stdin.end();
    await new Promise((r) => (this.closed ? r() : this.proc.on("exit", r)));
  }
}

/**
 * Updater link on the emulated bootloader. Emulated time only moves while
 * the bootloader runs (send / recv), so clock() is the time of the last answer.
 */
export class BridgeLink {
  constructor(bridge) {
    this.bridge = bridge;
    this.t = 0;
    this.started = false;
    this.sent = [];
    this.clock = () => this.t;
  }

  async open(mode) {
    const r = await this.bridge.call({ cmd: "open", mode });
    this._seen(r);
    this.sent = [];
    return r.in_loop;
  }

  _seen(r) {
    if (r.t !== undefined) this.t = r.t;
    if (r.started !== undefined) this.started = r.started;
  }

  async send(f) {
    this.sent.push(Uint8Array.from(f));
    this._seen(await this.bridge.call({ cmd: "send", frame: toHex(f) }));
  }

  async recv(timeoutMs) {
    const r = await this.bridge.call({ cmd: "recv", timeout: timeoutMs });
    this._seen(r);
    return r.frame == null ? null : fromHex(r.frame);
  }

  async run(ms) {
    this._seen(await this.bridge.call({ cmd: "run", ms }));
  }

  async check(content) {
    return this.bridge.call({ cmd: "check", content: toHex(content) });
  }

  close() {}
}
