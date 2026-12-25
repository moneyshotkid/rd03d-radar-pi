#!/usr/bin/env python3
"""
Web interface for up to three RD-03D mmWave radars: a live top-down view per radar, status, and settings,
for a browser on the LAN. Standard library only (plus pyserial for a wired radar), so it stays light on a Pi 3.

  http://<pi>:8080/            the page
  GET  /events                 server-sent events: frame (tagged "radar"), status, settings, presence
  GET  /api/status             link health per radar (legacy top-level fields describe radar 1)
  GET  /api/radars             the radars with their names, sources and link state
  GET  /api/recording/events   stretches of movement recorded in the last 24 h   (?radar=r1|r2|r3)
  GET  /api/recording/frames   recorded frames for ?from=&to= (unix s, max 5 min) (&radar=r1|r2|r3)
  GET  /api/settings           global + per-radar settings
  POST /api/settings          change settings (JSON). Per-radar keys apply to "radar": "r2" (default r1);
                               {"reset": true} restores defaults for that radar and the display settings

Sources (radars.json, or defaults): radar 1 = "uart" (the wired sensor, default), "mirror" (read-only: relays
the frames of another radar-web server over its /events stream, never opens the serial port) or "off";
radars 2 and 3 = "udp" (ESP8266 nodes sending to UDP port 9750, see udp_feed.py).

What can really be changed ON THE SENSOR is only single/multi-target mode of the wired radar (a UART command).
Everything else (detection zone, hold time, orientation) is applied here to what a sensor reports.

There is no login: keep it on your LAN, do not port-forward it.
"""
import collections
import json
import logging
import math
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(BASE))           # rd03d.py lives in the parent folder
sys.path.insert(0, BASE)
import recorder                                      # noqa: E402
import phantom                                       # noqa: E402
import udp_feed                                      # noqa: E402

log = logging.getLogger("radar")
STOP = threading.Event()

HTTP_PORT = int(os.environ.get("RADAR_WEB_PORT", "8080"))
SETTINGS_FILE = os.environ.get("RADAR_SETTINGS", os.path.join(BASE, "settings.json"))
RADARS_FILE = os.environ.get("RADARS_FILE", os.path.join(BASE, "radars.json"))
INDEX_FILE = os.path.join(BASE, "index.html")
SILENT_AFTER = 3.0          # seconds without a frame before the link counts as silent
NODE_ALIVE = 5.0            # seconds without any node message before a UDP radar counts as offline
MAX_BODY = 4096

# --------------------------------------------------------------------------
# Optional pieces: camera and presence board (only if their module / env file exist)
# --------------------------------------------------------------------------
class NullCamera:
    configured = False

    def status(self):
        return {"configured": False, "state": "off", "power_available": False, "error": "", "viewers": 0}

    def shutdown(self):
        pass


class NullPresence:
    configured = False
    seq = 0

    def start(self):
        pass

    def stop(self):
        pass

    def snapshot(self):
        return {"configured": False, "url": "", "online": False, "present": False, "distance_cm": 0,
                "energies": None, "mode": "", "age_s": None, "board": {}}


CAMERA, PRESENCE = NullCamera(), NullPresence()
_env = os.path.join(BASE, "camera.env")
if os.path.exists(_env) and not os.environ.get("RADAR_NO_CAMERA"):
    try:
        import camera                                # noqa: E402
        camera.load_env_file(_env)
        CAMERA = camera.from_env()
    except ImportError as e:
        log.warning("camera module missing: %s", e)
try:
    import presence                                  # noqa: E402
    if not os.environ.get("RADAR_NO_PRESENCE"):
        PRESENCE = presence.from_env()
except ImportError:
    pass

RECORDER = recorder.Recorder(os.environ.get("RADAR_DB", os.path.join(BASE, "recordings.db")), STOP)
_power_lock, _power_last = threading.Lock(), -1e9

# --------------------------------------------------------------------------
# Topology: which radars exist and where their data comes from
# --------------------------------------------------------------------------
DEFAULT_TOPOLOGY = {"udp_port": 9750, "allow_ips": [],
                    "radars": [{"id": "r1", "source": "uart"},
                               {"id": "r2", "source": "udp", "idx": 2},
                               {"id": "r3", "source": "udp", "idx": 3}]}


def load_topology():
    topo = json.loads(json.dumps(DEFAULT_TOPOLOGY))
    try:
        with open(RADARS_FILE) as f:
            user = json.load(f)
        for k in ("udp_port", "allow_ips", "radars"):
            if k in user:
                topo[k] = user[k]
    except (OSError, ValueError):
        pass
    if os.environ.get("UDP_PORT"):
        topo["udp_port"] = int(os.environ["UDP_PORT"])
    r1 = os.environ.get("RADAR1_SOURCE")
    if r1:
        for r in topo["radars"]:
            if r["id"] == "r1":
                r["source"] = r1
    for r in topo["radars"]:
        if r["source"] not in ("uart", "mirror", "udp", "off"):
            raise SystemExit("bad radar source %r in %s" % (r["source"], RADARS_FILE))
    return topo


TOPOLOGY = load_topology()
ORDER = [r["id"] for r in TOPOLOGY["radars"]]

# --------------------------------------------------------------------------
# Settings: (kind, default, min / max or choices / max length)
# --------------------------------------------------------------------------
GLOBAL_SPEC = {
    "multi_target":        ("bool", True),                      # sent to the wired sensor
    "trail_s":             ("float", 5.0, 0.0, 30.0),
    "max_range_m":         ("int", 6, 2, 8),
    # phantom filter (see phantom.py): a target at speed 0 that stays within the radius for still_s is a phantom
    "phantom_filter":      ("bool", True),
    "phantom_still_s":     ("float", 120.0, 10.0, 3600.0),
    "phantom_radius_mm":   ("int", 50, 0, 1000),
    "phantom_speed_cms":   ("int", 0, 0, 100),
    "phantom_clutter":     ("bool", True),
    "phantom_known_s":     ("float", 90.0, 5.0, 3600.0),
}
RADAR_SPEC = {
    "name":                ("str", "", 40),
    "location":            ("str", "", 60),
    "flip_x":              ("bool", False),
    "rotate_deg":          ("int", 0, -180, 180),
    "zone_mode":           ("choice", "off", ("off", "rect", "sector")),
    "zone_left_mm":        ("int", 2000, 0, 8000),
    "zone_right_mm":       ("int", 2000, 0, 8000),
    "zone_y_mm":           ("int", 5000, 0, 8000),
    "zone_radius_mm":      ("int", 5000, 0, 8000),
    "zone_half_angle_deg": ("int", 45, 5, 90),
    "hold_s":              ("float", 2.0, 0.0, 60.0),
}
KEEP_ON_RESET = ("name", "location")


def radar_defaults(rid):
    d = {k: v[1] for k, v in RADAR_SPEC.items()}
    d["name"] = "Radar " + rid.lstrip("r")
    return d


def coerce(spec_table, key, value):
    """Validate one setting and return it with the right type, or raise ValueError."""
    if key not in spec_table:
        raise ValueError(f"unknown setting {key!r}")
    spec = spec_table[key]
    kind = spec[0]
    if kind == "bool":
        if not isinstance(value, bool):
            raise ValueError(f"{key} must be true or false")
        return value
    if kind == "choice":
        if value not in spec[2]:
            raise ValueError(f"{key} must be one of {list(spec[2])}")
        return value
    if kind == "str":
        if not isinstance(value, str):
            raise ValueError(f"{key} must be text")
        value = "".join(ch for ch in value if ch.isprintable()).strip()
        if len(value) > spec[2]:
            raise ValueError(f"{key} must be at most {spec[2]} characters")
        if key == "name" and not value:
            raise ValueError("name cannot be empty")
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{key} must be a number")
    if not spec[2] <= value <= spec[3]:
        raise ValueError(f"{key} must be between {spec[2]} and {spec[3]}")
    return int(round(value)) if kind == "int" else float(value)


class Settings:
    """Thread-safe settings, saved to disk. Readers get an immutable snapshot.

    File format: {"multi_target":..,"trail_s":..,"max_range_m":..,"radars":{"r1":{..},"r2":{..}}}.
    An old single-radar file (flat keys, no "radars") is read as radar 1's settings.
    """
    def __init__(self, path, rids):
        self.path, self.lock, self.rev, self.rids = path, threading.Lock(), 0, list(rids)
        g = {k: v[1] for k, v in GLOBAL_SPEC.items()}
        r = {rid: radar_defaults(rid) for rid in self.rids}
        try:
            with open(path) as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError
            for k, v in data.items():
                if k in GLOBAL_SPEC:
                    try:
                        g[k] = coerce(GLOBAL_SPEC, k, v)
                    except ValueError:
                        pass
            if "radars" in data and isinstance(data["radars"], dict):
                for rid, d in data["radars"].items():
                    if rid in r and isinstance(d, dict):
                        for k, v in d.items():
                            try:
                                r[rid][k] = coerce(RADAR_SPEC, k, v)
                            except ValueError:
                                pass
            else:                                       # legacy flat file: these were radar 1's settings
                first = self.rids[0]
                for k, v in data.items():
                    if k in RADAR_SPEC and k not in KEEP_ON_RESET:
                        try:
                            r[first][k] = coerce(RADAR_SPEC, k, v)
                        except ValueError:
                            pass
        except (OSError, ValueError):
            pass
        self.state = self._build(g, r)

    @staticmethod
    def _build(g, r):
        return {"g": g, "r": r, "m": {rid: {**g, **d} for rid, d in r.items()}}

    def snapshot(self):
        return self.state

    def cfg(self, rid):
        """Merged global + per-radar settings of one radar."""
        return self.state["m"][rid]

    def legacy(self):
        """What the old single-radar API returned: display settings + radar 1."""
        s = self.state
        d = {**s["g"], **{k: v for k, v in s["r"][self.rids[0]].items() if k not in KEEP_ON_RESET}}
        return d

    def update(self, changes, rid=None):
        """Apply a dict of changes atomically (all or nothing). Returns (state, changed keys)."""
        rid = rid or self.rids[0]
        if rid not in self.state["r"]:
            raise ValueError(f"unknown radar {rid!r}")
        with self.lock:
            g, r = dict(self.state["g"]), {k: dict(v) for k, v in self.state["r"].items()}
            for k, v in changes.items():
                if k in GLOBAL_SPEC:
                    g[k] = coerce(GLOBAL_SPEC, k, v)
                else:
                    r[rid][k] = coerce(RADAR_SPEC, k, v)
            changed = [k for k in changes if (g.get(k) if k in GLOBAL_SPEC else r[rid].get(k))
                       != (self.state["g"].get(k) if k in GLOBAL_SPEC else self.state["r"][rid].get(k))]
            self.state = self._build(g, r)
            if changed:
                self.rev += 1
                self._save()
        return self.state, changed

    def reset(self, rid=None):
        rid = rid or self.rids[0]
        base = radar_defaults(rid)
        changes = {k: v[1] for k, v in GLOBAL_SPEC.items()}
        changes.update({k: v for k, v in base.items() if k not in KEEP_ON_RESET})
        return self.update(changes, rid)

    def _save(self):
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump({**self.state["g"], "radars": self.state["r"]}, f, indent=1)
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("could not save settings: %s", e)


SETTINGS = Settings(SETTINGS_FILE, ORDER)


def settings_payload():
    s = SETTINGS.snapshot()
    return {"globals": s["g"], "radars": s["r"], "order": ORDER, "settings": SETTINGS.legacy(), "rev": SETTINGS.rev}


# --------------------------------------------------------------------------
# Geometry applied to what a sensor reports
# --------------------------------------------------------------------------
def transform(x, y, s):
    """Mirror and rotate sensor coordinates (mm). rotate_deg is clockwise."""
    if s["flip_x"]:
        x = -x
    th = math.radians(-s["rotate_deg"])
    c, sn = math.cos(th), math.sin(th)
    return x * c - y * sn, x * sn + y * c


def in_zone(x, y, s):
    mode = s["zone_mode"]
    if mode == "rect":
        return -s["zone_left_mm"] <= x <= s["zone_right_mm"] and 0 <= y <= s["zone_y_mm"]
    if mode == "sector":
        return (math.hypot(x, y) <= s["zone_radius_mm"]
                and abs(math.degrees(math.atan2(x, y))) <= s["zone_half_angle_deg"])
    return True


# --------------------------------------------------------------------------
# Frames from a sensor
# --------------------------------------------------------------------------
def parse_signed16(hi, lo):
    """RD-03D numbers: bit 15 set = positive, clear = negative; the other 15 bits are the magnitude."""
    raw = (hi << 8) | lo
    return (1 if raw & 0x8000 else -1) * (raw & 0x7FFF)


def extract_frames(buf):
    """Pull complete 30-byte frames (AA FF 03 00 ... 55 CC) out of buf. Returns (frames, rest, skipped)."""
    frames, i = [], 0
    while True:
        j = buf.find(b"\xaa\xff\x03\x00", i)
        if j < 0:
            rest = buf[i:][-3:]                      # a header may be split across reads
            break
        if j + 30 > len(buf):
            rest = buf[j:]                           # incomplete frame: wait for more bytes
            break
        if buf[j + 28:j + 30] == b"\x55\xcc":
            frames.append(buf[j:j + 30])
            i = j + 30
        else:
            i = j + 1                                # false header: resynchronise
    skipped = len(buf) - len(rest) - 30 * len(frames)    # bytes thrown away as noise
    return frames, rest, skipped


def decode(frame):
    """Three (x_mm, y_mm, speed_cm_s, resolution_mm) tuples; zeros mean no target."""
    out = []
    for n in range(3):
        b = 4 + n * 8
        out.append((parse_signed16(frame[b + 1], frame[b]), parse_signed16(frame[b + 3], frame[b + 2]),
                    parse_signed16(frame[b + 5], frame[b + 4]), frame[b + 6] + (frame[b + 7] << 8)))
    return out


class Bus:
    """One wake-up for any radar's new frame, so a browser stream waits in one place."""
    def __init__(self):
        self.cond = threading.Condition()
        self.seq = 0

    def wait(self, last_seq, timeout):
        with self.cond:
            self.cond.wait_for(lambda: self.seq != last_seq, timeout)
            return self.seq


BUS = Bus()


class Demo:
    on = False


class Radar:
    def __init__(self, rid, source, idx=None):
        self.id, self.source, self.idx = rid, source, idx
        self.n = int(rid.lstrip("r"))
        self.started = time.time()
        self.error = None
        self.port = self.baud = None                 # wired radar only
        self.frames = self.bad_bytes = 0
        self.last_frame_t = 0.0
        self.stamps = collections.deque(maxlen=64)
        self.held = {}                               # slot -> last seen values for hold-time
        self.seq, self.frame = 0, None               # latest published frame
        # UDP node bookkeeping
        self.node, self.logs = {}, collections.deque(maxlen=8)
        self.last_hb_t = 0.0
        self.last_seq = None
        self.pkts = self.lost = self.dupes = 0

    # -- publishing ---------------------------------------------------------
    def publish(self, frame):
        with BUS.cond:
            self.seq += 1
            self.frame = frame
            BUS.seq += 1
            BUS.cond.notify_all()

    def count(self, now):
        self.frames += 1
        self.last_frame_t = now
        self.stamps.append(now)

    def on_raw(self, frame30, now):
        """A decoded-able 30-byte frame from the wired sensor or a node."""
        self.count(now)
        if not Demo.on:
            out = build_frame(decode(frame30), now, self)
            rec = mark_phantoms(out)
            self.publish(out)
            RECORDER.add(rec)                        # keeps it only if a live, non-phantom target is in it

    def on_mirror(self, fr, now):
        """A finished frame relayed from another server: already transformed there, shown as it is."""
        self.count(now)
        if not Demo.on:
            fr["radar"] = self.id
            rec = mark_phantoms(fr)
            self.publish(fr)
            RECORDER.add(rec)

    # -- UDP node input ------------------------------------------------------
    def udp_frame(self, frame30, seq, node_ms, ip, now):
        self.node["ip"] = ip
        if self.last_seq is not None:
            gap = (seq - self.last_seq) & 0xFFFF
            behind = (self.last_seq - seq) & 0xFFFF
            if gap == 0 or behind < 32:              # duplicate or slightly late: ignore
                self.dupes += 1
                return
            if 1 < gap <= 1000:                      # a few missing packets: count them as lost
                self.lost += gap - 1
            # anything else (node restarted and counts from 0 again, or a long outage): just resynchronise
        self.last_seq = seq
        self.pkts += 1
        self.on_raw(frame30, now)

    def udp_heartbeat(self, d, ip, now):
        self.last_hb_t = now
        node = {"ip": ip}
        for k, kind in (("fw", str), ("rst", str), ("mode", str), ("up", int), ("rssi", int), ("heap", int),
                        ("frames", int), ("bad", int)):
            v = d.get(k)
            if isinstance(v, kind) and not isinstance(v, bool):
                node[k] = v[:40] if kind is str else v
        self.node = node

    def udp_log(self, d, ip, now):
        self.last_hb_t = max(self.last_hb_t, now)
        m = d.get("m")
        if isinstance(m, str):
            self.logs.append("%s %s" % (time.strftime("%H:%M:%S", time.localtime(now)), m[:120]))

    # -- status ---------------------------------------------------------------
    def link(self, now):
        age = now - self.last_frame_t if self.last_frame_t else None
        fresh = age is not None and age <= SILENT_AFTER
        if self.source == "off":
            return "disabled"
        if self.source in ("uart", "mirror"):
            if self.error:
                return "error"
            return "ok" if fresh else "silent"
        if fresh:
            return "ok"
        if self.last_hb_t and now - self.last_hb_t <= NODE_ALIVE:
            return "silent"                          # the node is alive but the sensor sends nothing
        return "offline"

    def status(self, now):
        stamps = [t for t in list(self.stamps) if now - t <= 2.0]
        age = now - self.last_frame_t if self.last_frame_t else None
        total = self.pkts + self.lost
        d = {"id": self.id, "source": self.source, "link": self.link(now), "error": self.error,
             "fps": round(len(stamps) / 2.0, 1), "frames": self.frames, "bad_bytes": self.bad_bytes,
             "last_frame_age": None if age is None else round(age, 1)}
        if self.source == "udp":
            d["node"] = dict(self.node)
            d["node_age_s"] = None if not self.last_hb_t else round(now - self.last_hb_t, 1)
            d["packets"] = self.pkts
            d["lost"] = self.lost
            d["loss_pct"] = round(100.0 * self.lost / total, 1) if total else 0.0
            d["log"] = list(self.logs)
        elif self.source == "uart":
            d["port"], d["baud"] = self.port, self.baud
        elif self.source == "mirror":
            d["node"] = dict(self.node)
        return d


PHANTOMS = phantom.PhantomFilter()


def phantom_cfg():
    return SETTINGS.snapshot()["g"]


def mark_phantoms(frame):
    """Tag phantom targets in a live frame. Returns the frame to record (phantom targets left out)."""
    try:
        PHANTOMS.update(frame, phantom_cfg())
    except Exception as e:                            # never let the filter break the live view
        log.warning("phantom filter failed: %s", e)
        return frame
    if not any(t.get("phantom") for t in frame["targets"]):
        return frame
    kept = dict(frame)
    kept["targets"] = [t for t in frame["targets"] if not t.get("phantom")]
    return kept


RADARS = {}
for _r in TOPOLOGY["radars"]:
    RADARS[_r["id"]] = Radar(_r["id"], _r["source"], _r.get("idx"))
R1 = RADARS[ORDER[0]]
MODE = {"pending": None}                             # set by the web side, applied by the wired reader
UDP = udp_feed.UdpFeed(TOPOLOGY["udp_port"], {r.idx: r for r in RADARS.values() if r.source == "udp"},
                       TOPOLOGY.get("allow_ips"), STOP)


def build_frame(raw_targets, now, radar, sim=False):
    """Apply orientation, zone and hold-time to one decoded frame and return the JSON-ready dict."""
    s = SETTINGS.cfg(radar.id)
    targets = []
    for slot, (x, y, speed, res) in enumerate(raw_targets, 1):
        if x or y:
            radar.held[slot] = (x, y, speed, res, now)
            held, age = False, 0.0
        else:
            last = radar.held.get(slot)
            if not last or now - last[4] > s["hold_s"]:
                radar.held.pop(slot, None)
                continue
            x, y, speed, res, seen = last
            held, age = True, now - seen
        tx, ty = transform(x, y, s)
        targets.append({"id": slot, "x": round(tx), "y": round(ty), "v": speed, "res": res,
                        "d": round(math.hypot(tx, ty)), "a": round(math.degrees(math.atan2(tx, ty)), 1),
                        "zone": in_zone(tx, ty, s), "held": held, "age": round(age, 1)})
    return {"t": now, "radar": radar.id, "targets": targets, "sim": sim}


# --------------------------------------------------------------------------
# Sources
# --------------------------------------------------------------------------
def uart_loop(radar):
    """The wired radar (the same reader the single-radar server had)."""
    import serial                                    # noqa: E402  (only needed when a wired radar is used)
    from rd03d import RD03D, default_uart            # noqa: E402
    radar.port, radar.baud = os.environ.get("RADAR_PORT"), int(os.environ.get("RADAR_BAUD", "0"))
    if not radar.port:
        radar.port, radar.baud = default_uart()
    dev, buf = None, b""
    while not STOP.is_set():
        if dev is None:
            try:
                dev = RD03D(radar.port, radar.baud, multi_mode=SETTINGS.snapshot()["g"]["multi_target"])
                radar.error, buf = None, b""
                log.info("radar open on %s at %d baud", radar.port, radar.baud)
            except (serial.SerialException, OSError) as e:
                radar.error = f"Cannot open {radar.port}: {e}"
                STOP.wait(3.0)
                continue
        try:
            if MODE["pending"] is not None:
                dev.set_multi_mode(MODE["pending"])
                MODE["pending"], buf = None, b""
            waiting = dev.uart.in_waiting
            data = dev.uart.read(waiting if waiting else 1)
            if not data:
                continue
            frames, buf, skipped = extract_frames(buf + data)
            radar.bad_bytes += skipped
            now = time.time()
            for f in frames:
                radar.on_raw(f, now)
        except (serial.SerialException, OSError) as e:
            radar.error = f"Serial port error: {e}"
            try:
                dev.close()
            except Exception:
                pass
            dev = None
            STOP.wait(1.0)


def mirror_loop(radar, base_url):
    """Radar 1 in read-only mode: relay another radar-web server's frames; never touches the serial port."""
    backoff = 2.0
    base = base_url.rstrip("/")
    while not STOP.is_set():
        try:
            req = urllib.request.Request(base + "/events", headers={"Accept": "text/event-stream"})
            with urllib.request.urlopen(req, timeout=10) as r:
                backoff, ev = 2.0, None
                radar.error = None
                while not STOP.is_set():
                    line = r.readline()
                    if not line:
                        break
                    line = line.decode("utf-8", "replace").strip()
                    if line.startswith("event:"):
                        ev = line[6:].strip()
                    elif line.startswith("data:") and ev in ("frame", "status"):
                        try:
                            d = json.loads(line[5:])
                        except ValueError:
                            continue
                        if ev == "frame":
                            radar.on_mirror(d, time.time())
                        else:
                            radar.node = {k: d.get(k) for k in ("link", "fps", "uptime_s") if k in d}
                            radar.node["relay"] = base
                radar.error = "Lost the relay stream from %s" % base
        except Exception as e:                        # live server restarting, network hiccup: retry
            radar.error = "Cannot reach %s: %s" % (base, e)
        STOP.wait(backoff)
        backoff = min(backoff * 2, 15.0)


def demo_targets(t):
    """Fake but plausible sensor readings (x_mm, y_mm, speed_cm_s, res) at time t: three people walking."""
    def speed(dy_dt):
        return int(dy_dt / 10)                       # mm/s -> cm/s
    out = [(int(1800 * math.sin(0.5 * t)), int(3200 + 600 * math.cos(0.3 * t)), speed(-180 * math.sin(0.3 * t))),
           (int(-1200 + 500 * math.sin(0.9 * t)), int(1800 + 700 * math.sin(0.4 * t)), speed(280 * math.cos(0.4 * t)))]
    if t % 14 < 7:                                   # a third person walks in and out, to show hold time
        out.append((int(2200 * math.cos(0.35 * t)), int(4500 - 1200 * math.sin(0.35 * t)), speed(-420 * math.cos(0.35 * t))))
    else:
        out.append((0, 0, 0))
    return [(x, y, v, 360) for x, y, v in out]


def demo_loop():
    t0 = time.time()
    was_on = False
    while not STOP.is_set():
        if Demo.on:
            if not was_on:
                for r in RADARS.values():
                    r.held.clear()
            now = time.time()
            for i, r in enumerate(RADARS.values()):
                if r.source != "off":
                    r.publish(build_frame(demo_targets(now - t0 + 5.0 * i), now, r, sim=True))
        elif was_on:
            for r in RADARS.values():
                r.held.clear()                       # do not leave simulated targets "held" after switching off
        was_on = Demo.on
        STOP.wait(0.1)


# --------------------------------------------------------------------------
# Status
# --------------------------------------------------------------------------
_throttle = (0.0, 0)
_holders = (0.0, [])


def throttled_flags():
    global _throttle
    if time.monotonic() - _throttle[0] > 10:
        value = 0
        try:
            out = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=2).stdout
            value = int(out.strip().split("=")[1], 16)
        except (OSError, ValueError, IndexError, subprocess.SubprocessError):
            pass
        _throttle = (time.monotonic(), value)
    return _throttle[1]


def other_holders():
    """Other processes (that we may look at) with the wired radar's serial port open."""
    global _holders
    if R1.source != "uart" or not R1.port:
        return []
    if time.monotonic() - _holders[0] > 3:
        found, me = [], os.getpid()
        try:
            target = os.path.realpath(R1.port)
            for pid in filter(str.isdigit, os.listdir("/proc")):
                if int(pid) == me:
                    continue
                try:
                    for fd in os.listdir(f"/proc/{pid}/fd"):
                        if os.path.realpath(f"/proc/{pid}/fd/{fd}") == target:
                            with open(f"/proc/{pid}/cmdline", "rb") as f:
                                cmd = f.read().replace(b"\0", b" ").decode(errors="replace").strip()
                            found.append({"pid": int(pid), "cmd": cmd[:80]})
                            break
                except OSError:
                    continue
        except OSError:
            pass
        _holders = (time.monotonic(), found)
    return _holders[1]


STARTED = time.time()


def status():
    now = time.time()
    rs = {rid: r.status(now) for rid, r in RADARS.items()}
    s = SETTINGS.snapshot()
    for rid, d in rs.items():
        d["name"] = s["r"][rid]["name"]
        d["location"] = s["r"][rid]["location"]
    flags = throttled_flags()
    one = rs[R1.id]
    live = sum(1 for d in rs.values() if d["link"] == "ok")
    enabled = sum(1 for d in rs.values() if d["link"] != "disabled")
    return {"link": one["link"] if one["link"] != "disabled" else "silent", "error": R1.error, "demo": Demo.on,
            "port": R1.port, "baud": R1.baud, "fps": one["fps"], "frames": one["frames"],
            "bad_bytes": one["bad_bytes"], "last_frame_age": one["last_frame_age"],
            "holders": other_holders(), "undervoltage_now": bool(flags & 0x1),
            "undervoltage_seen": bool(flags & 0x10000), "uptime_s": round(now - STARTED),
            "camera": CAMERA.status(), "presence": PRESENCE.snapshot(),
            "radars": rs, "order": ORDER, "summary": {"live": live, "total": enabled},
            "udp": {"port": TOPOLOGY["udp_port"], **UDP.stats, "error": UDP.error}}


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "radar-web"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _radar_param(self):
        q = parse_qs(urlsplit(self.path).query)
        rid = q.get("radar", [ORDER[0]])[0]
        if rid not in RADARS:
            raise ValueError("unknown radar %r" % rid)
        return rid

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            try:
                with open(INDEX_FILE, "rb") as f:
                    page = f.read()
            except OSError:
                return self._send(500, {"error": "index.html missing"})
            return self._send(200, page, "text/html; charset=utf-8", {
                "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                           "script-src 'self' 'unsafe-inline'; connect-src 'self'"})
        if path == "/api/status":
            return self._send(200, status())
        if path == "/api/radars":
            st = status()
            return self._send(200, {"radars": [st["radars"][rid] for rid in ORDER], "summary": st["summary"]})
        if path == "/api/settings":
            return self._send(200, settings_payload())
        if path == "/api/recording/events":
            try:
                rid = self._radar_param()
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            events = RECORDER.events(radar=rid) if RECORDER.ok else []
            extra = {}
            if RECORDER.ok and phantom_cfg().get("phantom_filter", True) and not self._show_phantoms():
                events, extra = self._filtered_events(rid)
            return self._send(200, {"now": time.time(), "keep_s": recorder.KEEP_S, "recording": RECORDER.ok,
                                    "radar": rid, "events": events, "phantom_filter": bool(phantom_cfg().get("phantom_filter", True)),
                                    **extra})
        if path == "/api/recording/frames":
            return self._recorded_frames()
        if path == "/events":
            return self._events()
        if path == "/camera.mjpg":
            return self._camera()
        self._send(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?")[0]
        if path == "/api/camera/power":
            return self._camera_power()
        if path == "/api/demo":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= MAX_BODY:
                    raise ValueError("body must be 1 to %d bytes" % MAX_BODY)
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict) or not isinstance(body.get("on"), bool):
                    raise ValueError('body must be {"on": true|false}')
            except (ValueError, json.JSONDecodeError) as e:
                return self._send(400, {"error": str(e)})
            Demo.on = body["on"]
            return self._send(200, {"demo": Demo.on})
        if path != "/api/settings":
            return self._send(404, {"error": "not found"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_BODY:
                raise ValueError("body must be 1 to %d bytes" % MAX_BODY)
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError("body must be a JSON object")
            rid = body.pop("radar", None)
            if rid is not None and rid not in RADARS:
                raise ValueError("unknown radar %r" % rid)
            if body.get("reset") is True:
                new, changed = SETTINGS.reset(rid)
            else:
                new, changed = SETTINGS.update(body, rid)
        except (ValueError, json.JSONDecodeError) as e:
            return self._send(400, {"error": str(e)})
        if "multi_target" in changed and R1.source == "uart":
            MODE["pending"] = new["g"]["multi_target"]
        self._send(200, {**settings_payload(), "changed": changed})

    def _filtered_events(self, rid):
        """Events of one radar with phantom targets left out: [[start, end, frames, peak], ...]."""
        rows = self._playback_rows(rid)
        events, cur = [], None
        dropped = 0
        for t, tg, fl in rows:
            kept = [g for g, p in zip(tg, fl) if not p]
            if len(kept) < len(tg):
                dropped += 1
            if not kept:
                continue
            if cur is None or t - cur[1] > recorder.EVENT_GAP_S:
                cur = [t, t, 0, 0]
                events.append(cur)
            cur[1] = t
            cur[2] += 1
            cur[3] = max(cur[3], len(kept))
        return events, {"phantom_frames_hidden": dropped}

    # -- phantom filter on playback ------------------------------------------------
    _pb_cache: dict = {}                              # radar -> (key, [(t, targets, [phantom flags])])
    _pb_lock = threading.Lock()

    def _playback_rows(self, rid):
        """All recorded frames of the last 24 h for one radar, each target tagged phantom or not.
        Recordings made before the filter existed still contain phantoms, so they are classified here.
        Cached until a new frame is stored or the phantom settings change."""
        cfg = phantom_cfg()
        key = RECORDER.stamp(rid) + (SETTINGS.rev,)
        with Handler._pb_lock:
            hit = Handler._pb_cache.get(rid)
            if hit and hit[0] == key:
                return hit[1]
            raw = RECORDER.rows(0, time.time() + 60, rid)
            flags = phantom.replay(raw, rid, cfg)
            rows = [(t, tg, fl) for (t, tg), fl in zip(raw, flags)]
            Handler._pb_cache[rid] = (key, rows)
            return rows

    def _show_phantoms(self):
        q = parse_qs(urlsplit(self.path).query)
        return q.get("phantoms", ["0"])[0] in ("1", "true", "yes")

    def _recorded_frames(self):
        """GET /api/recording/frames?from=<unix s>&to=<unix s>[&radar=r2]: recorded frames in that window (max 5 min)."""
        if not RECORDER.ok:
            return self._send(503, {"error": "recording is off"})
        try:
            q = parse_qs(urlsplit(self.path).query)
            t0, t1 = float(q["from"][0]), float(q["to"][0])
            if not (math.isfinite(t0) and math.isfinite(t1)) or not 0 < t1 - t0 <= recorder.MAX_SPAN_S:
                raise ValueError("window must be 0 to %d seconds" % recorder.MAX_SPAN_S)
            rid = self._radar_param()
        except (KeyError, IndexError, ValueError) as e:
            return self._send(400, {"error": "need from and to (unix seconds): %s" % e})
        if not phantom_cfg().get("phantom_filter", True):
            return self._send(200, '{"from":%s,"to":%s,"radar":"%s","frames":%s}' % (t0, t1, rid, RECORDER.frames_json(t0, t1, rid)))
        show = self._show_phantoms()
        out = []
        for t, tg, fl in self._playback_rows(rid):
            if not (t0 <= t < t1):
                continue
            if show:
                out.append([t, [list(g) + [int(p)] for g, p in zip(tg, fl)]])
            else:
                kept = [g for g, p in zip(tg, fl) if not p]
                if kept:
                    out.append([t, kept])
        self._send(200, json.dumps({"from": t0, "to": t1, "radar": rid, "frames": out,
                                    "phantom_filter": True, "phantoms_shown": show}, separators=(",", ":")))

    def _camera_power(self):
        """Send the configured 'turn the camera on' request (plain GET) from the Pi."""
        url = os.environ.get("CAMERA_POWER_URL", "")
        if not url.startswith(("https://", "http://")):
            return self._send(404, {"error": "no CAMERA_POWER_URL set in camera.env"})
        global _power_last
        with _power_lock:
            if time.monotonic() - _power_last < 10:
                return self._send(429, {"error": "Wait a few seconds before sending that again."})
            _power_last = time.monotonic()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "radar-web"})
            with urllib.request.urlopen(req, timeout=10) as r:
                code = r.status
        except urllib.error.HTTPError as e:
            code = e.code
        except (urllib.error.URLError, OSError) as e:
            log.warning("camera power request failed: %s", e)
            return self._send(502, {"error": "Request failed: %s" % getattr(e, "reason", e)})
        log.info("camera power request sent, HTTP %s", code)
        self._send(200 if code < 400 else 502, {"http": code, "ok": code < 400})

    def _camera(self):
        if not CAMERA.configured:
            return self._send(404, {"error": "camera not configured (set CAMERA_RTSP_URL in camera.env)"})
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        CAMERA.acquire()
        seq = -1
        try:
            while not STOP.is_set():
                new, jpg = CAMERA.wait_frame(seq, 1.0)
                if new == seq or jpg is None:
                    continue
                seq = new
                self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(jpg))
                self.wfile.write(jpg)
                self.wfile.write(b"\r\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            CAMERA.release()

    def _events(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        def send(event, data):
            self.wfile.write(f"event: {event}\ndata: {json.dumps(data)}\n\n".encode())
            self.wfile.flush()

        seq, rev, last_status = -1, -1, 0.0
        pseq, last_pres = -1, 0.0
        seen = {rid: -1 for rid in RADARS}
        try:
            while not STOP.is_set():
                seq = BUS.wait(seq, 0.25)
                if PRESENCE.configured and (PRESENCE.seq != pseq) and time.monotonic() - last_pres >= 0.2:
                    pseq, last_pres = PRESENCE.seq, time.monotonic()
                    send("presence", PRESENCE.snapshot())
                if SETTINGS.rev != rev:
                    rev = SETTINGS.rev
                    send("settings", settings_payload())
                if time.monotonic() - last_status >= 1.0:
                    last_status = time.monotonic()
                    send("status", status())
                for rid, radar in RADARS.items():
                    if radar.seq != seen[rid]:
                        seen[rid] = radar.seq
                        fr = radar.frame
                        if fr is not None and time.time() - fr["t"] < 2.0:
                            send("frame", fr)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for r in RADARS.values():
        if r.source == "uart":
            threading.Thread(target=uart_loop, args=(r,), name="radar-uart-" + r.id, daemon=True).start()
        elif r.source == "mirror":
            url = os.environ.get("MIRROR_URL", "http://127.0.0.1:8080")
            threading.Thread(target=mirror_loop, args=(r, url), name="radar-mirror-" + r.id, daemon=True).start()
            log.info("%s mirrors %s (read-only; the serial port is not opened)", r.id, url)
        log.info("radar %s source=%s", r.id, r.source)
    threading.Thread(target=demo_loop, name="radar-demo", daemon=True).start()
    UDP.start()
    PRESENCE.start()
    RECORDER.start()
    httpd = ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), Handler)
    httpd.daemon_threads = True
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=httpd.shutdown).start())
    log.info("radar web interface on http://0.0.0.0:%d", HTTP_PORT)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        STOP.set()
        PRESENCE.stop()
        RECORDER.close()
        CAMERA.shutdown()
        httpd.server_close()


if __name__ == "__main__":
    main()
