// ota.html: TBS receiver firmware download -> /CROSSFIRE/OTA/<hw>_<ver>.bin, all local.
// SPDX-License-Identifier: GPL-2.0-only

import { parseFirmware, otaFile, hex, FirmwareError, OTA_DIR } from "./mambo-fw.js";

const $ = (id) => document.getElementById(id);
let url = null;

function esc(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}

function show(cls, html) {
  const el = $("rx-status");
  el.innerHTML = "";
  if (!html) return;
  const div = document.createElement("div");
  div.className = cls;
  div.innerHTML = html;
  el.appendChild(div);
}

$("rx-file").addEventListener("change", async () => {
  if (url) URL.revokeObjectURL(url);
  url = null;
  $("download-wrap").hidden = true;
  const file = $("rx-file").files[0];
  if (!file) {
    show("", "");
    return;
  }
  try {
    const fw = parseFirmware(new Uint8Array(await file.arrayBuffer()));
    const { name, data } = otaFile(fw);
    url = URL.createObjectURL(new Blob([data], { type: "application/octet-stream" }));
    const a = $("download");
    a.href = url;
    a.download = name;
    a.textContent = `Download ${name}`;
    $("download-wrap").hidden = false;
    show(
      "ok",
      `<p><strong>OK:</strong> receiver firmware 0x${hex(fw.hwid, 8)} version ${esc(fw.version)} (0x${hex(fw.fwid, 4)}), ` +
        `${fw.content.length} bytes content, ${data.length} bytes file.</p>` +
        `<p>On the SD card it must be <code>/${OTA_DIR}/${esc(name)}</code>.</p>`
    );
  } catch (e) {
    const why = e instanceof FirmwareError ? e.message : `cannot read the file (${e.message})`;
    show("danger", `<p><strong>${esc(file.name)} is not usable:</strong> ${esc(why)}.</p>`);
  }
});
