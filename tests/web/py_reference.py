"""Reference values from tools/mambo_fw.py for the JavaScript port's unit tests.

Reads a JSON list of cases on stdin, writes a JSON list of results on stdout.
Each case is {"op": ..., "data": hex, ...}; each result is {"ok": value} or
{"error": message}. Only synthetic inputs are used; no TBS files.
"""

import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "tools"))
import mambo_fw as fw  # noqa: E402


def fields(f):
    return {"type": f.type, "hwid": f.hwid, "fwid": f.fwid, "content": f.content.hex(), "version": f.version}


def run(case):
    op = case["op"]
    data = bytes.fromhex(case.get("data", ""))
    if op == "crc8":
        return fw.crc8_d5(data)
    if op == "crc32":
        return fw.content_crc32(data)
    if op == "pad":
        return fw.pad_to_block(data).hex()
    if op == "parse":
        return fields(fw.Firmware.from_bytes(data))
    if op == "to_bytes":
        return fw.Firmware(case["type"], case["hwid"], case["fwid"], data).to_bytes().hex()
    if op == "check":
        fw.check_radio_firmware(fw.Firmware(case["type"], case["hwid"], case["fwid"], data))
        return True
    if op == "describe":
        return fw.describe(fw.Firmware(case["type"], case["hwid"], case["fwid"], data))
    if op == "ota":
        name, out = fw.ota_file(fw.Firmware(case["type"], case["hwid"], case["fwid"], data))
        return {"name": name, "data": out.hex()}
    if op == "frame":
        return fw.frame(case["ftype"], case["dst"], case["org"], data).hex()
    if op == "parse_frame":
        f = fw.parse_frame(data)
        return None if f is None else f.hex()
    if op == "device_info":
        info = fw.DeviceInfo(data)
        return {"str": str(info), "mode": info.mode, "name": info.name}
    raise ValueError(f"unknown op {op}")


def main():
    results = []
    for case in json.load(sys.stdin):
        try:
            results.append({"ok": run(case)})
        except fw.FirmwareError as e:
            results.append({"error": str(e)})
    json.dump(results, sys.stdout)


if __name__ == "__main__":
    main()
