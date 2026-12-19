#!/usr/bin/env python3
"""Passive CRSF sniffer for a receiver's CRSF output (e.g. TBS Tracer RX -> FC).

Wiring: adapter GND -> RX GND, adapter RX -> receiver CRSF TX pad. Leave adapter TX open.

  python crsf_sniff.py COM5               live channel / link-stats view ('r' resets min/max)
  python crsf_sniff.py COM5 --raw         print every valid frame as hex
  python crsf_sniff.py COM5 -d 60 --expect-hz 250 --csv run.csv
                                          60 s capture, summary with PASS/FAIL, CSV log
  python crsf_sniff.py --list             list serial ports

Timing is taken on the PC: set the FTDI latency timer to 1 ms (Device Manager > COM port >
Advanced) or intervals are smeared by up to 16 ms. Rates and frame counts are exact either way.
"""
import argparse
import csv
import os
import statistics
import sys
import time

import serial
import serial.tools.list_ports

try:
    import msvcrt  # Windows: 'r' key resets min/max
except ImportError:
    msvcrt = None

SYNC_BYTES = {0xC8, 0xEA, 0xEC, 0xEE}  # FC, radio, CRSF receiver, CRSF transmitter

FRAME_NAMES = {
    0x02: "GPS", 0x07: "VARIO", 0x08: "BATTERY", 0x09: "BARO_ALT", 0x0B: "HEARTBEAT",
    0x14: "LINK_STATS", 0x16: "RC_CHANNELS", 0x17: "SUBSET_RC", 0x1C: "LINK_RX_ID",
    0x1D: "LINK_TX_ID", 0x1E: "ATTITUDE", 0x21: "FLIGHT_MODE", 0x28: "PING",
    0x29: "DEVICE_INFO", 0x2B: "PARAM_ENTRY", 0x2C: "PARAM_READ", 0x2D: "PARAM_WRITE",
    0x2E: "ELRS_STATUS", 0x32: "COMMAND", 0x3A: "RADIO_ID", 0x7F: "MSP_RESP", 0x7A: "MSP_REQ", 0x7B: "MSP_RESP",
}

# Crossfire meaning of the link-stats RF mode byte; other links (Tracer, ELRS) number it differently
RF_MODES = {0: "4Hz", 1: "50Hz", 2: "150Hz"}
LINK_FIELDS = ["up_rssi1", "up_rssi2", "up_lq", "up_snr", "ant", "rf_mode", "tx_pwr", "dn_rssi", "dn_lq", "dn_snr"]


def crc8_d5(data):
    crc = 0
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ 0xD5) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


def unpack_channels(payload):
    """22 bytes -> 16 x 11-bit little-endian channel values."""
    bits = int.from_bytes(payload[:22], "little")
    return [(bits >> (11 * i)) & 0x7FF for i in range(16)]


def to_us(v):
    return round((v - 992) * 5 / 8 + 1500)


def parse_link_stats(p):
    if len(p) < 10:
        return None
    s8 = lambda b: b - 256 if b > 127 else b
    return {
        "up_rssi1": -p[0], "up_rssi2": -p[1], "up_lq": p[2], "up_snr": s8(p[3]),
        "ant": p[4], "rf_mode": f"{p[5]}" + (f" (XF {RF_MODES[p[5]]})" if p[5] in RF_MODES else ""), "tx_pwr": p[6],
        "dn_rssi": -p[7], "dn_lq": p[8], "dn_snr": s8(p[9]),
    }


class FrameParser:
    def __init__(self):
        self.buf = bytearray()
        self.crc_errors = 0
        self.junk_bytes = 0

    def feed(self, data):
        self.buf += data
        frames = []
        while len(self.buf) >= 2:
            if self.buf[0] not in SYNC_BYTES or not 2 <= self.buf[1] <= 62:
                del self.buf[0]
                self.junk_bytes += 1
                continue
            total = self.buf[1] + 2
            if len(self.buf) < total:
                break
            frame = bytes(self.buf[:total])
            if crc8_d5(frame[2:-1]) == frame[-1]:
                frames.append(frame)
                del self.buf[:total]
            else:
                # bad CRC: maybe a false sync, resync one byte later
                self.crc_errors += 1
                del self.buf[0]
        return frames


class RcStats:
    """RC_CHANNELS timing, channel count and per-channel range."""

    def __init__(self, gap_ms):
        self.gap_ms = gap_ms
        self.reset()

    def reset(self):
        self.n = 0
        self.t_first = self.t_last = None
        self.iv = []           # intervals between RC frames, ms
        self.packed = {}       # channel count packed in the frame -> frames
        self.lo = [None] * 16
        self.hi = [None] * 16
        self.outages = []      # (time since start of the gap, gap ms)

    def reset_range(self):
        self.lo, self.hi = [None] * 16, [None] * 16

    def add(self, t, payload, chans):
        if self.t_last is not None:
            dt = (t - self.t_last) * 1000
            self.iv.append(dt)
            if dt >= self.gap_ms:
                self.outages.append((self.t_last, dt))
        else:
            self.t_first = t
        self.t_last = t
        self.n += 1
        nch = len(payload) * 8 // 11
        self.packed[nch] = self.packed.get(nch, 0) + 1
        for i, v in enumerate(chans):
            self.lo[i] = v if self.lo[i] is None else min(self.lo[i], v)
            self.hi[i] = v if self.hi[i] is None else max(self.hi[i], v)

    def timing(self, last=None):
        iv = self.iv[-last:] if last else self.iv
        if len(iv) < 2:
            return None
        s = sorted(iv)
        span_ms = sum(iv)
        return {"hz": len(iv) / span_ms * 1000 if span_ms else 0.0, "mean": statistics.fmean(iv),
                "min": s[0], "max": s[-1], "sd": statistics.pstdev(iv), "p99": s[int(len(s) * 0.99)]}


def summary(args, parser, counts, rc, lq_seen, elapsed):
    print(f"\n=== {elapsed:.1f} s on {args.port} @ {args.baud} ===")
    print(f"CRC errors {parser.crc_errors}   junk bytes {parser.junk_bytes}")
    print("frames: " + "  ".join(f"{a:02X}:{FRAME_NAMES.get(t, f'0x{t:02X}')}={n} ({n / elapsed:.1f}/s)"
                                 for (a, t), n in sorted(counts.items())))
    if lq_seen:
        print(f"uplink LQ min {min(lq_seen)} %  mean {statistics.fmean(lq_seen):.1f} %  ({len(lq_seen)} LINK_STATS)")
    tm = rc.timing()
    ok = True
    if not tm:
        print("RC_CHANNELS: fewer than 3 frames")
        ok = False
    else:
        print(f"RC_CHANNELS {rc.n} frames  {tm['hz']:.2f} Hz   interval ms mean {tm['mean']:.3f}  min {tm['min']:.3f}  "
              f"max {tm['max']:.3f}  sd {tm['sd']:.3f}  p99 {tm['p99']:.3f}")
        print("channels packed per frame: " + ", ".join(f"{k} ch x{v}" for k, v in sorted(rc.packed.items())))
        print(f"gaps >= {args.gap_ms:g} ms: {len(rc.outages)}" + "".join(
            f"\n  at +{t - rc.t_first:7.3f} s: {d:8.1f} ms" for t, d in rc.outages[:20]))
        for row in range(2):
            print("  ".join(f"CH{i + 1:<2}{to_us(rc.lo[i] or 992):5}-{to_us(rc.hi[i] or 992):<5}"
                            for i in range(row * 8, row * 8 + 8)))
        if args.expect_hz:
            period = 1000 / args.expect_hz
            expected = (rc.t_last - rc.t_first) * args.expect_hz + 1
            missing = max(0, round(expected - rc.n))
            rate_ok = abs(tm["hz"] - args.expect_hz) <= 0.01 * args.expect_hz
            gap_ok = tm["max"] < 3 * period + args.res_ms
            print(f"expect {args.expect_hz:g} Hz: rate {'PASS' if rate_ok else 'FAIL'} ({tm['hz']:.2f} Hz, "
                  f"~{missing} frames missing of {expected:.0f})   longest gap {'PASS' if gap_ok else 'FAIL'} "
                  f"({tm['max']:.1f} ms, limit {3 * period + args.res_ms:.1f})")
            ok = rate_ok and gap_ok
    if parser.crc_errors:
        ok = False
    return ok


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("port", nargs="?", help="serial port, e.g. COM5")
    ap.add_argument("-b", "--baud", type=int, default=420000, help="default 420000")
    ap.add_argument("--raw", action="store_true", help="print every valid frame as hex")
    ap.add_argument("--list", action="store_true", help="list serial ports and exit")
    ap.add_argument("-d", "--duration", type=float, help="capture N seconds, then print a summary and exit")
    ap.add_argument("--csv", help="log every valid frame with a timestamp to this CSV file")
    ap.add_argument("--expect-hz", type=float, help="RC frame rate to check against (PASS/FAIL in the summary)")
    ap.add_argument("--gap-ms", type=float, default=100.0, help="RC gap reported as an outage (default 100 ms)")
    ap.add_argument("--res-ms", type=float, default=2.0, help="PC timestamp slack added to gap limits (default 2 ms)")
    args = ap.parse_args()

    if args.list or not args.port:
        for p in serial.tools.list_ports.comports():
            print(f"{p.device:8} {p.description}")
        if not args.port:
            print("\nusage: python crsf_sniff.py COMx [--raw]")
        return

    os.system("")  # enable ANSI escapes in the Windows console
    ser = serial.Serial(args.port, args.baud, timeout=0.02)
    parser = FrameParser()
    rc = RcStats(args.gap_ms)
    counts, lq_seen = {}, []
    rate_count, rate, rate_t0 = 0, 0.0, time.perf_counter()
    rc_count, rc_rate = 0, 0.0
    channels, link = None, None
    last_draw, drawn_lines = 0.0, 0
    t_start = last_rx = time.perf_counter()
    live = not args.raw and not args.duration
    log = None
    if args.csv:
        log_file = open(args.csv, "w", newline="")
        log = csv.writer(log_file)
        log.writerow(["t_s", "addr", "type", "len"] + [f"ch{i + 1}_us" for i in range(16)] + LINK_FIELDS + ["hex"])

    print(f"Listening on {args.port} @ {args.baud} 8N1  (Ctrl+C to stop)\n")
    try:
        while True:
            # read(1) returns at the first byte, so frames are stamped close to arrival
            data = ser.read(max(1, ser.in_waiting))
            now = time.perf_counter()
            if data:
                last_rx = now
            for f in parser.feed(data):
                addr, ftype, payload = f[0], f[2], f[3:-1]
                counts[(addr, ftype)] = counts.get((addr, ftype), 0) + 1
                rate_count += 1
                row_ch, row_link = [""] * 16, [""] * len(LINK_FIELDS)
                if ftype == 0x16 and len(payload) >= 22:
                    channels = unpack_channels(payload)
                    rc.add(now, payload, channels)
                    rc_count += 1
                    row_ch = [to_us(v) for v in channels]
                elif ftype == 0x14:
                    link = parse_link_stats(payload) or link
                    if link:
                        lq_seen.append(link["up_lq"])
                        row_link = [link[k] for k in LINK_FIELDS]
                if log:
                    log.writerow([f"{now - t_start:.6f}", f"{addr:02X}", FRAME_NAMES.get(ftype, f"0x{ftype:02X}"),
                                  len(f)] + row_ch + row_link + ["" if ftype in (0x14, 0x16) else f.hex()])
                if args.raw:
                    name = FRAME_NAMES.get(ftype, f"0x{ftype:02X}")
                    print(f"{now - t_start:10.4f} {f[0]:02X} {name:12} {f.hex(' ')}")

            if args.duration and now - t_start >= args.duration:
                break
            if now - rate_t0 >= 1.0:
                dt = now - rate_t0
                rate, rc_rate = rate_count / dt, rc_count / dt
                rate_count, rc_count, rate_t0 = 0, 0, now
            if msvcrt and msvcrt.kbhit() and msvcrt.getwch().lower() == "r":
                rc.reset_range()

            if not live or now - last_draw < 0.1:
                continue
            last_draw = now
            lines = [f"frames/s {rate:6.1f}   RC frames/s {rc_rate:6.1f}   CRC errors {parser.crc_errors}   junk bytes {parser.junk_bytes}"
                     + ("   ** NO DATA **" if now - last_rx > 1 else "")]
            tm = rc.timing(last=500)
            lines.append(f"RC interval ms (last 500) mean {tm['mean']:6.2f} min {tm['min']:6.2f} max {tm['max']:6.2f} "
                         f"sd {tm['sd']:5.2f}   packed {'/'.join(str(k) for k in rc.packed)} ch   "
                         f"gaps>={args.gap_ms:g}ms {len(rc.outages)}   last RC {(now - rc.t_last) * 1000:7.0f} ms ago"
                         if tm else "RC interval: no RC frames yet")
            if link:
                lines.append(
                    f"uplink   RSSI {link['up_rssi1']}/{link['up_rssi2']} dBm  LQ {link['up_lq']:3}%  "
                    f"SNR {link['up_snr']} dB  ant {link['ant']}  mode {link['rf_mode']}  pwr idx {link['tx_pwr']}")
                lines.append(f"downlink RSSI {link['dn_rssi']} dBm  LQ {link['dn_lq']:3}%  SNR {link['dn_snr']} dB")
            else:
                lines += ["link stats: none yet", ""]
            if channels:
                for row in range(2):
                    lines.append("  ".join(f"CH{i + 1:<2}{to_us(channels[i]):5}"
                                           for i in range(row * 8, row * 8 + 8)))
                for row in range(2):
                    lines.append("  ".join(f"{to_us(rc.lo[i]) if rc.lo[i] is not None else 0:4}-"
                                           f"{to_us(rc.hi[i]) if rc.hi[i] is not None else 0:<4}"
                                           for i in range(row * 8, row * 8 + 8)) + "  (min-max, 'r' resets)")
            else:
                lines += ["RC channels: none yet", "", "", ""]
            lines.append("types: " + "  ".join(f"{a:02X}:{FRAME_NAMES.get(t, f'0x{t:02X}')}={n}"
                                               for (a, t), n in sorted(counts.items())))
            if drawn_lines:
                sys.stdout.write(f"\x1b[{drawn_lines}F")
            sys.stdout.write("".join(l + "\x1b[K\n" for l in lines))
            sys.stdout.flush()
            drawn_lines = len(lines)
    except KeyboardInterrupt:
        pass
    finally:
        ser.close()
        if log:
            log_file.close()
    ok = summary(args, parser, counts, rc, lq_seen, time.perf_counter() - t_start)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
