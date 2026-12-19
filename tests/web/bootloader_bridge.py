"""The real TBS bootloader in the emulator, for the JavaScript Updater's tests.

Uses BootloaderLink from tests/mambo/test_flasher.py (the bootloader comes
from FIRMWARE.BIN at run time; nothing of it is stored here). Speaks one JSON
object per line on stdin/stdout:

    {"cmd": "open", "mode": "page"|"menu"}  -> {"in_loop": bool}
    {"cmd": "send", "frame": hex}           -> {}
    {"cmd": "recv", "timeout": ms}          -> {"frame": hex or null}
    {"cmd": "run", "ms": ms}                -> {}
    {"cmd": "check", "content": hex}        -> flash contents after an update
    {"cmd": "quit"}

Every answer also has "t" (emulated time in ms) and "started" (the bootloader
jumped to the new firmware). The first line is {"ready": true} or
{"skip": reason}. Errors come back as {"error": text}.

Never touches real hardware: no HID device or COM port is opened.
"""

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
MAMBO_TESTS = os.path.join(HERE, "..", "mambo")


def main():
    out = sys.stdout
    sys.stdout = sys.stderr            # keep library prints off the protocol stream

    def reply(obj):
        out.write(json.dumps(obj) + "\n")
        out.flush()

    try:
        sys.path.insert(0, MAMBO_TESTS)
        import test_flasher as tf      # noqa: E402  (emu, conftest, mambo_fw)
    except Exception as e:             # unicorn / pyelftools / pytest missing
        reply({"skip": f"emulator not available: {e}"})
        return
    if not os.path.exists(tf.TBS_FIRMWARE):
        reply({"skip": "stock FIRMWARE.BIN not found in the project root (the bootloader under test)"})
        return
    fw = tf.fw
    reply({"ready": True})

    link = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            cmd = req["cmd"]
            res = {}
            if cmd == "quit":
                break
            if cmd == "open":
                idr = tf.IDR_PAGE_HELD if req["mode"] == "page" else tf.IDR_MENU_HELD
                link = tf.BootloaderLink(idr)
                res["in_loop"] = link.in_loop
            elif cmd == "send":
                link.send(bytes.fromhex(req["frame"]))
            elif cmd == "recv":
                f = link.recv(req["timeout"] / 1000.0)
                res["frame"] = None if f is None else f.hex()
            elif cmd == "run":
                link.run(int(req["ms"] * 1000 / tf.TICK_US))
            elif cmd == "check":
                content = bytes.fromhex(req["content"])
                n = len(content)
                res.update({
                    "content_ok": link.flash(fw.APP_BASE, n) == content,
                    "rest_erased": link.flash(fw.APP_BASE + n, fw.APP_MAX - n) == bytes([0xFF]) * (fw.APP_MAX - n),
                    "boot_untouched": link.flash(0x08000000, 0xC000) == link.boot_before,
                    "xf_untouched": link.flash(fw.APP_END, 0x40000) == tf.XF_PATTERN * (0x40000 // 256),
                    "erased": sorted(set(link.erased)),
                    "finished_seen": any(f[2] == fw.T_FW_UPDATE and f[5] == fw.FW_FINISHED for f in link.got),
                    "leave_flag": link.m.r8(tf.BL_FLAGS) == 4,
                    "state": link.m.r8(tf.BL_STATE),
                })
            else:
                raise ValueError(f"unknown command {cmd}")
            if link is not None:
                res["t"] = link.clock() * 1000.0
                res["started"] = link.started_app
            reply(res)
        except Exception as e:         # report, keep serving
            reply({"error": f"{type(e).__name__}: {e}"})


if __name__ == "__main__":
    main()
