"""UDP intake for the extra radars (ESP8266 D1 mini nodes).

Datagram layout, little-endian, 40 bytes:
    'R' '3'  version(=1)  radar_idx  seq(u16)  node_ms(u32)  <the 30 raw bytes of the RD-03D frame>
A text datagram starting with '{' is a node message: {"k":"hb", "idx":2, "fw":..., "up":s, "rssi":dBm,
"heap":bytes, "rst":"reset reason", "frames":n, "bad":n, "mode":"multi"} once a second, or
{"k":"log", "idx":2, "m":"text"} for Wi-Fi debugging.

The feed validates packets and hands them to the Radar objects (frame(), heartbeat(), log()); it knows
nothing about the web server. Standard library only.
"""
import json
import logging
import socket
import struct
import threading
import time

log = logging.getLogger("radar.udp")

MAGIC = b"R3"
VERSION = 1
PACKET_LEN = 40
HEAD = b"\xaa\xff\x03\x00"
TAIL = b"\x55\xcc"
MAX_TEXT = 512


def parse_packet(data: bytes):
    """Return ('frame', idx, seq, node_ms, frame30), ('msg', dict) or None for anything invalid."""
    if data[:2] == MAGIC:
        if len(data) != PACKET_LEN or data[2] != VERSION:
            return None
        idx, seq, node_ms = data[3], struct.unpack_from("<H", data, 4)[0], struct.unpack_from("<I", data, 6)[0]
        frame = bytes(data[10:40])
        if frame[:4] != HEAD or frame[28:30] != TAIL:
            return None
        return ("frame", idx, seq, node_ms, frame)
    if data[:1] == b"{" and len(data) <= MAX_TEXT:
        try:
            d = json.loads(data.decode("utf-8", "replace"))
        except ValueError:
            return None
        if isinstance(d, dict) and d.get("k") in ("hb", "log") and isinstance(d.get("idx"), int):
            return ("msg", d)
    return None


class UdpFeed:
    def __init__(self, port, radars_by_idx, allow_ips, stop, bind="0.0.0.0"):
        self.port, self.radars, self.stop, self.bind = port, radars_by_idx, stop, bind
        self.allow_ips = set(allow_ips or [])
        self.stats = {"packets": 0, "bad": 0, "rejected": 0, "unknown_idx": 0}
        self.error = None
        self.sock = None

    def start(self):
        if not self.radars:
            return
        try:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            # no SO_REUSEADDR on purpose: a second server on the same port must fail loudly, not split the packets
            self.sock.bind((self.bind, self.port))
            self.sock.settimeout(0.5)
        except OSError as e:
            self.error = "Cannot listen on UDP %d: %s" % (self.port, e)
            log.error(self.error)
            for r in self.radars.values():
                r.error = self.error
            return
        threading.Thread(target=self._run, name="radar-udp", daemon=True).start()
        log.info("listening for radar nodes on UDP %s:%d (radar numbers %s)", self.bind, self.port, sorted(self.radars))

    def _run(self):
        while not self.stop.is_set():
            try:
                data, (ip, _port) = self.sock.recvfrom(1024)
            except socket.timeout:
                continue
            except OSError:
                break
            self.handle(data, ip, time.time())

    def handle(self, data, ip, now):
        """One datagram. Separate from the socket loop so tests can call it directly."""
        if self.allow_ips and ip not in self.allow_ips:
            self.stats["rejected"] += 1
            return
        p = parse_packet(data)
        if p is None:
            self.stats["bad"] += 1
            return
        self.stats["packets"] += 1
        if p[0] == "frame":
            _, idx, seq, node_ms, frame = p
            radar = self.radars.get(idx)
            if radar is None:
                self.stats["unknown_idx"] += 1
                return
            radar.udp_frame(frame, seq, node_ms, ip, now)
        else:
            d = p[1]
            radar = self.radars.get(d["idx"])
            if radar is None:
                self.stats["unknown_idx"] += 1
                return
            if d["k"] == "hb":
                radar.udp_heartbeat(d, ip, now)
            else:
                radar.udp_log(d, ip, now)
