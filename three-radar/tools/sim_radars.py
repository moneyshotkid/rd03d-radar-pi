#!/usr/bin/env python3
"""Stand-in for the ESP8266 radar nodes: sends synthetic RD-03D frames + heartbeats over UDP.

  python3 sim_radars.py --host 192.168.0.101 --port 9750 --seconds 20 [--radars 2 3] [--silent 3] [--drop 2:8]

--silent N   radar N sends heartbeats only (node alive, sensor "dead")  -> the page shows "Silent"
--drop N:S   radar N stops sending anything after S seconds             -> the page shows "Offline"
--lose P     drop P percent of frame packets (seq numbers keep counting) -> loss counter
Standard library only. Nothing here talks to a real sensor or to the live service.
"""
import argparse
import json
import math
import random
import socket
import struct
import time


def encode_target(x, y, v, res=360):
    """x, y mm, v cm/s -> 8 bytes. Bit 15 set = positive (RD-03D convention). (0,0,0,0) = no target."""
    def s16(n):
        mag = min(abs(int(n)), 0x7FFF)
        return (0x8000 | mag) if n > 0 else mag
    if x == 0 and y == 0 and v == 0:
        return bytes(8)
    return struct.pack("<HHHH", s16(x), s16(y), s16(v), res)


def encode_frame(targets):
    """Up to three (x, y, v) -> the 30-byte frame AA FF 03 00 .. 55 CC."""
    t = list(targets)[:3] + [(0, 0, 0)] * (3 - len(targets))
    return b"\xaa\xff\x03\x00" + b"".join(encode_target(*a) for a in t) + b"\x55\xcc"


def packet(idx, seq, node_ms, frame):
    return b"R3" + bytes([1, idx]) + struct.pack("<HI", seq & 0xFFFF, node_ms & 0xFFFFFFFF) + frame


def walkers(t, idx):
    ph = idx * 1.7
    a = (int(1800 * math.sin(0.5 * t + ph)), int(3200 + 600 * math.cos(0.3 * t + ph)), int(-18 * math.sin(0.3 * t + ph)) or 1)
    b = (int(-1200 + 500 * math.sin(0.9 * t + ph)), int(1800 + 700 * math.sin(0.4 * t + ph)), int(28 * math.cos(0.4 * t + ph)) or 1)
    out = [a, b] if (t + idx * 5) % 12 < 8 else [a]
    if int(t) % 20 >= 15:
        out = []                                      # quiet stretch
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=9750)
    ap.add_argument("--seconds", type=float, default=15)
    ap.add_argument("--radars", type=int, nargs="+", default=[2, 3])
    ap.add_argument("--rate", type=float, default=10.0)
    ap.add_argument("--silent", type=int, nargs="*", default=[])
    ap.add_argument("--drop", nargs="*", default=[], help="N:SECONDS")
    ap.add_argument("--lose", type=float, default=0.0)
    a = ap.parse_args()
    drops = {int(x.split(":")[0]): float(x.split(":")[1]) for x in a.drop}
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    dest = (a.host, a.port)
    t0 = time.time()
    seq = {i: 0 for i in a.radars}
    sent = {i: 0 for i in a.radars}
    next_hb = 0.0
    while time.time() - t0 < a.seconds:
        now = time.time() - t0
        for i in a.radars:
            if i in drops and now >= drops[i]:
                continue
            if i not in a.silent:
                seq[i] += 1
                if random.random() * 100 >= a.lose:
                    sock.sendto(packet(i, seq[i], int(now * 1000), encode_frame(walkers(now, i))), dest)
                    sent[i] += 1
        if now >= next_hb:
            next_hb = now + 1.0
            for i in a.radars:
                if i in drops and now >= drops[i]:
                    continue
                hb = {"k": "hb", "idx": i, "fw": "sim-1.0", "up": int(now), "rssi": -55 - i, "heap": 30000 + i,
                      "rst": "Simulator", "frames": seq[i], "bad": 0, "mode": "multi"}
                sock.sendto(json.dumps(hb).encode(), dest)
            if int(now) == 2:
                sock.sendto(json.dumps({"k": "log", "idx": a.radars[0], "m": "simulator: hello from node"}).encode(), dest)
        time.sleep(1.0 / a.rate)
    print("sent frame packets:", sent, "(sequence numbers used:", seq, ")")


if __name__ == "__main__":
    main()
