#!/usr/bin/env python3
"""
HDHomeRun signal monitor.

Talks to the HDHomeRun directly using its native control protocol
(UDP discovery + TCP get/set on port 65001), the same protocol used by
SiliconDust's `hdhomerun_config` tool. No dependencies beyond the stdlib.

Examples:
    hdhr_signal.py                         # discover and monitor all tuners
    hdhr_signal.py --ip 192.168.1.50       # skip discovery
    hdhr_signal.py --tuner 1 --channel 33  # tune tuner 1 to RF 33 and monitor
    hdhr_signal.py --scan 14-36            # quick signal survey of RF channels
"""

import argparse
import json
import socket
import struct
import sys
import time
import urllib.parse
import urllib.request
import zlib

PORT = 65001

# Packet types
DISCOVER_REQ = 0x0002
DISCOVER_RPY = 0x0003
GETSET_REQ = 0x0004
GETSET_RPY = 0x0005

# TLV tags
TAG_DEVICE_TYPE = 0x01
TAG_DEVICE_ID = 0x02
TAG_GETSET_NAME = 0x03
TAG_GETSET_VALUE = 0x04
TAG_ERROR_MESSAGE = 0x05
TAG_TUNER_COUNT = 0x10
TAG_BASE_URL = 0x2A

DEVICE_TYPE_TUNER = 0x00000001
WILDCARD = 0xFFFFFFFF


# --------------------------------------------------------------------------
# Protocol helpers
# --------------------------------------------------------------------------

def _varlen(n):
    if n <= 0x7F:
        return bytes([n])
    return bytes([(n & 0x7F) | 0x80, n >> 7])


def _tlv(tag, value):
    return bytes([tag]) + _varlen(len(value)) + value


def _packet(ptype, payload):
    body = struct.pack(">HH", ptype, len(payload)) + payload
    return body + struct.pack("<I", zlib.crc32(body) & 0xFFFFFFFF)


def _parse(data):
    """Return (type, {tag: value}) from a raw packet, verifying the CRC."""
    if len(data) < 8:
        raise ValueError("short packet")
    ptype, plen = struct.unpack(">HH", data[:4])
    body, crc = data[: 4 + plen], data[4 + plen: 8 + plen]
    if struct.unpack("<I", crc)[0] != (zlib.crc32(body) & 0xFFFFFFFF):
        raise ValueError("bad CRC")
    tags, i, payload = {}, 0, body[4:]
    while i < len(payload):
        tag = payload[i]
        ln = payload[i + 1]
        i += 2
        if ln & 0x80:
            ln = (ln & 0x7F) | (payload[i] << 7)
            i += 1
        tags[tag] = payload[i: i + ln]
        i += ln
    return ptype, tags


def _cstr(b):
    return b.rstrip(b"\x00").decode("utf-8", "replace")


# --------------------------------------------------------------------------
# Discovery
# --------------------------------------------------------------------------

def discover(timeout=1.5):
    req = _packet(
        DISCOVER_REQ,
        _tlv(TAG_DEVICE_TYPE, struct.pack(">I", DEVICE_TYPE_TUNER))
        + _tlv(TAG_DEVICE_ID, struct.pack(">I", WILDCARD)),
    )
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.settimeout(0.25)
    sock.sendto(req, ("255.255.255.255", PORT))

    devices, end = {}, time.time() + timeout
    while time.time() < end:
        try:
            data, (ip, _) = sock.recvfrom(4096)
        except socket.timeout:
            continue
        try:
            ptype, tags = _parse(data)
        except ValueError:
            continue
        if ptype != DISCOVER_RPY or TAG_DEVICE_ID not in tags:
            continue
        dev_id = "%08X" % struct.unpack(">I", tags[TAG_DEVICE_ID])[0]
        devices[dev_id] = {
            "id": dev_id,
            "ip": ip,
            "tuners": tags.get(TAG_TUNER_COUNT, b"\x00")[0] or None,
            "base_url": _cstr(tags.get(TAG_BASE_URL, b"")),
        }
    sock.close()
    return list(devices.values())


# --------------------------------------------------------------------------
# Control connection
# --------------------------------------------------------------------------

class HDHomeRun:
    def __init__(self, ip, timeout=3.0):
        self.ip = ip
        self.sock = socket.create_connection((ip, PORT), timeout=timeout)

    def close(self):
        self.sock.close()

    def _recv_exact(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("device closed connection")
            buf += chunk
        return buf

    def _getset(self, name, value=None):
        payload = _tlv(TAG_GETSET_NAME, name.encode() + b"\x00")
        if value is not None:
            payload += _tlv(TAG_GETSET_VALUE, value.encode() + b"\x00")
        self.sock.sendall(_packet(GETSET_REQ, payload))
        hdr = self._recv_exact(4)
        _, plen = struct.unpack(">HH", hdr)
        _, tags = _parse(hdr + self._recv_exact(plen + 4))
        if TAG_ERROR_MESSAGE in tags:
            raise RuntimeError("%s: %s" % (name, _cstr(tags[TAG_ERROR_MESSAGE])))
        return _cstr(tags.get(TAG_GETSET_VALUE, b""))

    def get(self, name):
        return self._getset(name)

    def set(self, name, value):
        return self._getset(name, value)

    def try_get(self, name):
        try:
            return self.get(name)
        except RuntimeError:
            return None

    def tuner_count(self):
        n = 0
        while n < 16 and self.try_get("/tuner%d/status" % n) is not None:
            n += 1
        return n

    def tuner_owner(self, n):
        """Return who holds tuner n ('none' if free)."""
        lock = self.try_get("/tuner%d/lockkey" % n) or "none"
        if lock != "none":
            return lock
        if parse_kv(self.try_get("/tuner%d/status" % n)).get("ch", "none") != "none":
            return "unknown (tuned, not locked)"
        return "none"

    def free_tuner(self):
        for n in range(self.tuner_count()):
            if self.tuner_owner(n) == "none":
                return n
        return None


def parse_kv(s):
    """'ch=auto:33 lock=8vsb ss=83' -> dict"""
    out = {}
    for tok in (s or "").split():
        if "=" in tok:
            k, v = tok.split("=", 1)
            out[k] = v
    return out


# --------------------------------------------------------------------------
# Display
# --------------------------------------------------------------------------

USE_COLOR = sys.stdout.isatty()


def _color(pct, text):
    if not USE_COLOR:
        return text
    code = "32" if pct >= 80 else "33" if pct >= 60 else "31"
    return "\033[%sm%s\033[0m" % (code, text)


def bar(pct, width=30):
    pct = max(0, min(100, pct))
    filled = int(round(width * pct / 100))
    return _color(pct, "█" * filled) + "░" * (width - filled)


def tuner_report(dev, n):
    st = parse_kv(dev.try_get("/tuner%d/status" % n))
    lines = []
    ch = st.get("ch", "none")
    lock = st.get("lock", "none")
    header = "Tuner %d  ch=%s  lock=%s" % (n, ch, lock)

    vch = dev.try_get("/tuner%d/vchannel" % n)
    if vch and vch != "none":
        header += "  vch=%s" % vch
    owner = dev.try_get("/tuner%d/lockkey" % n)
    if owner and owner != "none":
        header += "  (in use by %s)" % owner
    lines.append(header)

    if ch == "none":
        lines.append("    (idle)")
        return lines

    for key, label in (("ss", "Signal Strength"),
                       ("snq", "Signal Quality "),
                       ("seq", "Symbol Quality ")):
        try:
            v = int(st.get(key, 0))
        except ValueError:
            v = 0
        lines.append("    %s %s %3d%%" % (label, bar(v), v))

    bps = st.get("bps")
    pps = st.get("pps")
    if bps:
        lines.append("    Bitrate: %.2f Mbps   Packets/s: %s"
                     % (int(bps) / 1e6, pps or "?"))

    # Raw debug line: on many models includes RF power (dBmV) and SNR (dB).
    dbg = dev.try_get("/tuner%d/debug" % n)
    if dbg:
        for dl in dbg.splitlines():
            dl = dl.strip()
            if dl.startswith("tun:") and "dbg=" in dl:
                lines.append("    debug: " + dl.split("dbg=", 1)[1])

    si = dev.try_get("/tuner%d/streaminfo" % n)
    if si:
        progs = [p.strip() for p in si.splitlines()
                 if p.strip() and not p.startswith("tsid")]
        if progs:
            lines.append("    Programs:")
            for p in progs:
                lines.append("      " + p)
        tsid = [p for p in si.splitlines() if p.startswith("tsid")]
        if tsid:
            lines.append("    " + tsid[0])
    return lines


def device_header(dev, info):
    model = dev.try_get("/sys/model") or "?"
    hw = dev.try_get("/sys/hwmodel") or ""
    fw = dev.try_get("/sys/version") or "?"
    return "HDHomeRun %s  %s %s  fw %s  @ %s" % (
        info.get("id", "?"), hw, model, fw, dev.ip)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def pick_device(args):
    if args.ip:
        return {"ip": args.ip, "id": "?"}
    devs = discover()
    if not devs:
        sys.exit("No HDHomeRun found. Try --ip <address>.")
    if args.id:
        devs = [d for d in devs if d["id"].upper() == args.id.upper()]
        if not devs:
            sys.exit("Device %s not found." % args.id)
    if len(devs) > 1:
        print("Multiple devices found, using first (use --id to choose):")
        for d in devs:
            print("  %s  %s" % (d["id"], d["ip"]))
    return devs[0]


def http_json(ip, path, post=False):
    req = urllib.request.Request("http://%s/%s" % (ip, path),
                                 data=b"" if post else None)
    with urllib.request.urlopen(req, timeout=10) as r:
        body = r.read()
    return json.loads(body) if body.strip() else None


def _gn_key(c):
    return tuple(int(x) for x in c["GuideNumber"].split(".") if x.isdigit())


def show_lineup(ip):
    lineup = sorted(http_json(ip, "lineup.json"), key=_gn_key)
    print("%d channels in the HDHomeRun lineup\n" % len(lineup))
    print("  Guide    Name              SS  SNQ  Flags")
    for c in lineup:
        flags = " ".join(f for f, k in (("HD", "HD"), ("DRM", "DRM"),
                                        ("fav", "Favorite"))
                         if c.get(k))
        print("  %-7s  %-16s %3s  %3s  %s"
              % (c["GuideNumber"], c.get("GuideName", "")[:16],
                 c.get("SignalStrength", ""), c.get("SignalQuality", ""),
                 flags))


def rescan_lineup(ip, source):
    status = http_json(ip, "lineup_status.json")
    before = None
    if status.get("ScanInProgress"):
        print("A scan is already in progress; watching it.")
    else:
        if not status.get("ScanPossible"):
            raise RuntimeError("device says a scan is not possible right now "
                               "(no free tuner?)")
        if source is None:
            source = status.get("Source") or "Antenna"
        before = {c["GuideNumber"]: c.get("GuideName", "")
                  for c in http_json(ip, "lineup.json")}
        print("Starting %s channel scan on the HDHomeRun..." % source)
        http_json(ip, "lineup.post?scan=start&source=%s"
                  % urllib.parse.quote(source), post=True)

    try:
        time.sleep(1)
        while True:
            st = http_json(ip, "lineup_status.json")
            if not st.get("ScanInProgress"):
                break
            sys.stdout.write("\r  Progress: %3d%%   Found: %d   "
                             % (st.get("Progress", 0), st.get("Found", 0)))
            sys.stdout.flush()
            time.sleep(1)
    except KeyboardInterrupt:
        http_json(ip, "lineup.post?scan=abort", post=True)
        print("\nScan aborted.")
        return
    print("\nScan complete.\n")

    after = {c["GuideNumber"]: c.get("GuideName", "")
             for c in http_json(ip, "lineup.json")}
    if before is not None:
        def order(g):
            return _gn_key({"GuideNumber": g})
        added = sorted(set(after) - set(before), key=order)
        removed = sorted(set(before) - set(after), key=order)
        print("%d channels (was %d)" % (len(after), len(before)))
        for g in added:
            print("  + %-7s %s" % (g, after[g]))
        for g in removed:
            print("  - %-7s %s" % (g, before[g]))
        if not added and not removed:
            print("  No channels added or removed.")
    else:
        print("%d channels" % len(after))


def do_scan(dev, tuner, spec, chmap, settle):
    lo, hi = (int(x) for x in spec.split("-"))
    print("Scanning RF %d-%d on tuner %d (map=%s)\n" % (lo, hi, tuner, chmap))
    print("  RF  lock      SS  SNQ  SEQ")
    dev.set("/tuner%d/channel" % tuner, "%s:%d" % (chmap, lo))
    try:
        for ch in range(lo, hi + 1):
            dev.set("/tuner%d/channel" % tuner, "%s:%d" % (chmap, ch))
            time.sleep(settle)
            st = parse_kv(dev.get("/tuner%d/status" % tuner))
            ss, snq, seq = (int(st.get(k, 0)) for k in ("ss", "snq", "seq"))
            print("  %2d  %-8s %3s  %3s  %3s  %s"
                  % (ch, st.get("lock", "none"),
                     ss, _color(snq, "%3d" % snq), seq, bar(snq, 20)))
    finally:
        dev.set("/tuner%d/channel" % tuner, "none")


def main():
    ap = argparse.ArgumentParser(description="HDHomeRun signal monitor")
    ap.add_argument("--ip", help="device IP (skip discovery)")
    ap.add_argument("--id", help="device ID to use if several are found")
    ap.add_argument("--tuner", type=int, help="only show this tuner")
    ap.add_argument("--channel",
                    help="tune --tuner to this RF channel (e.g. 33, or "
                         "'auto:33'); released on exit")
    ap.add_argument("--vchannel",
                    help="tune --tuner to this virtual channel (e.g. 5.1)")
    ap.add_argument("--scan", metavar="LO-HI",
                    help="survey signal across an RF channel range")
    ap.add_argument("--map", default="auto",
                    help="channel map for --channel/--scan (default: auto)")
    ap.add_argument("--settle", type=float, default=1.5,
                    help="seconds to wait for lock during --scan")
    ap.add_argument("--interval", type=float, default=1.0,
                    help="refresh interval in seconds")
    ap.add_argument("--once", action="store_true",
                    help="print one reading and exit")
    ap.add_argument("--list", action="store_true",
                    help="list discovered devices and exit")
    ap.add_argument("--lineup", action="store_true",
                    help="show the device's saved channel lineup")
    ap.add_argument("--rescan", action="store_true",
                    help="run the device's channel scan and update its lineup")
    ap.add_argument("--source", choices=["Antenna", "Cable"],
                    help="signal source for --rescan (default: current)")
    args = ap.parse_args()

    if args.list:
        for d in discover():
            print("%s  %s  tuners=%s  %s"
                  % (d["id"], d["ip"], d["tuners"], d["base_url"]))
        return

    info = pick_device(args)

    if args.lineup or args.rescan:
        try:
            (rescan_lineup(info["ip"], args.source) if args.rescan
             else show_lineup(info["ip"]))
        except (RuntimeError, OSError) as e:
            sys.exit("Error: %s" % e)
        return

    dev = HDHomeRun(info["ip"])

    try:
        run(dev, info, args)
    except RuntimeError as e:
        sys.exit("Error: %s" % e)
    finally:
        dev.close()


def run(dev, info, args):
    if args.channel or args.vchannel or args.scan:
        if args.tuner is None:
            args.tuner = dev.free_tuner()
            if args.tuner is None:
                raise RuntimeError("all tuners are in use")
            print("Using free tuner %d" % args.tuner)
        else:
            owner = dev.tuner_owner(args.tuner)
            if owner != "none":
                raise RuntimeError("tuner %d is in use by %s; pick another "
                                   "with --tuner or omit it to auto-select"
                                   % (args.tuner, owner))

    if args.scan:
        do_scan(dev, args.tuner, args.scan, args.map, args.settle)
        return

    tuned = False
    if args.channel:
        ch = args.channel if ":" in args.channel else "%s:%s" % (args.map, args.channel)
        dev.set("/tuner%d/channel" % args.tuner, ch)
        tuned = True
    elif args.vchannel:
        dev.set("/tuner%d/vchannel" % args.tuner, args.vchannel)
        tuned = True

    tuners = [args.tuner] if args.tuner is not None else range(dev.tuner_count())
    header = device_header(dev, info)

    try:
        while True:
            out = [header, time.strftime("%Y-%m-%d %H:%M:%S"), ""]
            for n in tuners:
                out += tuner_report(dev, n)
                out.append("")
            if args.once:
                print("\n".join(out))
                break
            if USE_COLOR:
                sys.stdout.write("\033[H\033[J")
            print("\n".join(out) + "Ctrl-C to quit", flush=True)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        pass
    finally:
        if tuned:
            try:
                dev.set("/tuner%d/channel" % args.tuner, "none")
            except Exception:
                pass


if __name__ == "__main__":
    main()
