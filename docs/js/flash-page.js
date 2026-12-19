// flash.html: choose a firmware file, connect the radio in PAGE mode, flash.
// SPDX-License-Identifier: GPL-2.0-only

import { parseFirmware, checkRadioFirmware, describe, Updater, FirmwareError, UpdateError } from "./mambo-fw.js";
import { WebHidLink, webHidSupported } from "./webhid-link.js";

const BUNDLED = "firmware/edgetx_mambo.bin";
const $ = (id) => document.getElementById(id);

const state = {
  fw: null, // checked Firmware
  link: null,
  updater: null,
  pageMode: false,
  flashing: false,
};

const supported = webHidSupported();
if (!supported) $("support").hidden = false;

function message(el, cls, html) {
  el.innerHTML = "";
  if (!html) return;
  const div = document.createElement("div");
  div.className = cls;
  div.innerHTML = html;
  el.appendChild(div);
}

function esc(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}

function log(text) {
  const el = $("log");
  el.textContent += text + "\n";
  el.scrollTop = el.scrollHeight;
}

function updateButtons() {
  const busy = state.flashing;
  $("connect").disabled = !supported || busy;
  $("disconnect").disabled = !state.link || busy;
  const ready = !!state.fw && !!state.link && state.pageMode;
  $("confirm").disabled = !ready || busy;
  if (!ready) $("confirm").checked = false;
  $("flash").disabled = !ready || busy || !$("confirm").checked;
  for (const el of document.querySelectorAll('input[name="source"], #fw-file')) el.disabled = busy;
}

// -- step 1: firmware ------------------------------------------------------------

function useFirmware(bytes, label) {
  state.fw = null;
  try {
    const fw = parseFirmware(bytes);
    checkRadioFirmware(fw);
    state.fw = fw;
    message(
      $("fw-status"),
      "ok",
      `<p><strong>${esc(label)}</strong>: a Mambo radio firmware for the PAGE window.</p>` +
        `<p class="file-desc">${esc(describe(fw))}</p>`
    );
    log(`file ${label}: ${describe(fw)}`);
  } catch (e) {
    const why = e instanceof FirmwareError ? e.message : `cannot read the file (${e.message})`;
    message($("fw-status"), "danger", `<p><strong>${esc(label)} cannot be flashed:</strong> ${esc(why)}.</p>`);
  }
  updateButtons();
}

async function loadBundled() {
  state.fw = null;
  updateButtons();
  message($("fw-status"), "note", "<p>Loading the release file...</p>");
  try {
    const r = await fetch(BUNDLED, { cache: "no-cache" });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    useFirmware(new Uint8Array(await r.arrayBuffer()), BUNDLED);
  } catch (e) {
    message(
      $("fw-status"),
      "warn",
      `<p>The release file could not be loaded (${esc(e.message)}). Choose a file on this computer instead.</p>`
    );
    updateButtons();
  }
}

async function loadLocal() {
  const file = $("fw-file").files[0];
  state.fw = null;
  if (!file) {
    message($("fw-status"), "", "");
    updateButtons();
    return;
  }
  useFirmware(new Uint8Array(await file.arrayBuffer()), file.name);
}

function sourceChanged() {
  const local = document.querySelector('input[name="source"]:checked').value === "local";
  $("local-pick").hidden = !local;
  if (local) loadLocal();
  else loadBundled();
}

for (const el of document.querySelectorAll('input[name="source"]')) el.addEventListener("change", sourceChanged);
$("fw-file").addEventListener("change", loadLocal);

// -- step 2: radio ---------------------------------------------------------------------

async function dropLink() {
  const link = state.link;
  state.link = null;
  state.updater = null;
  state.pageMode = false;
  if (link) await link.close();
  updateButtons();
}

function progress(what, pct) {
  $("progress").value = pct;
  const text = what === "erase" ? `Erasing: ${pct}%` : `Writing: ${pct}%`;
  $("progress-text").textContent = text;
  // screen readers hear stage changes and every 25%, not every step
  const step = `${what}${Math.floor(pct / 25)}`;
  if (step !== progress.last) {
    progress.last = step;
    $("progress-announce").textContent = text;
  }
}

function status(text) {
  $("progress-text").textContent = text;
  $("progress-announce").textContent = text;
}

$("connect").addEventListener("click", async () => {
  message($("result"), "", "");
  await dropLink();
  message($("radio-status"), "note", "<p>Waiting for you to pick the radio...</p>");
  let link;
  try {
    link = await WebHidLink.request();
  } catch (e) {
    message($("radio-status"), "warn", `<p>Not connected: ${esc(e.message)}.</p>`);
    return;
  }
  state.link = link;
  link.onDisconnect = () => {
    if (!state.flashing) {
      log("the radio left USB");
      message($("radio-status"), "warn", "<p>The radio was disconnected.</p>");
      dropLink();
    }
  };
  const up = new Updater(link, { log, progress });
  try {
    const info = await up.requirePageMode();
    state.updater = up;
    state.pageMode = true;
    message(
      $("radio-status"),
      "ok",
      `<p><strong>Connected: TBS bootloader in PAGE mode.</strong></p><p class="file-desc">${esc(String(info))}</p>`
    );
  } catch (e) {
    message(
      $("radio-status"),
      "danger",
      `<p><strong>Cannot flash this radio:</strong> ${esc(e.message)}.</p>`
    );
    log(`error: ${e.message}`);
    await dropLink();
  }
  updateButtons();
});

$("disconnect").addEventListener("click", async () => {
  await dropLink();
  message($("radio-status"), "note", "<p>Disconnected.</p>");
});

// -- step 3: flash ------------------------------------------------------------------------

function beforeUnload(e) {
  e.preventDefault();
  e.returnValue = "";
}

$("confirm").addEventListener("change", updateButtons);

$("flash").addEventListener("click", async () => {
  if (!state.fw || !state.updater || !state.pageMode || !$("confirm").checked) return;
  state.flashing = true;
  updateButtons();
  window.addEventListener("beforeunload", beforeUnload);
  message($("result"), "", "");
  progress.last = null;
  $("progress").value = 0;
  status("Starting...");
  log("flashing: do not unplug the radio or close this page");
  try {
    const crc = await state.updater.flash(state.fw);
    const how = state.updater.restarted ? "has restarted into it" : "restarts into it";
    status("Done.");
    message(
      $("result"),
      "ok",
      `<p><strong>Done.</strong> The radio accepted the image (crc32 0x${crc.toString(16).toUpperCase().padStart(8, "0")}) and ${how}. You can unplug it now.</p>`
    );
    log("done");
  } catch (e) {
    const what = e instanceof FirmwareError || e instanceof UpdateError ? e.message : `unexpected error (${e.message})`;
    status("Stopped.");
    message($("result"), "danger", `<p><strong>Flashing failed:</strong> ${esc(what)}.</p>`);
    log(`error: ${what}`);
  } finally {
    state.flashing = false;
    window.removeEventListener("beforeunload", beforeUnload);
    await dropLink();
    $("confirm").checked = false;
    message($("radio-status"), "note", "<p>Disconnected. To flash again, put the radio back in PAGE mode and connect it.</p>");
    updateButtons();
  }
});

updateButtons();
sourceChanged();
