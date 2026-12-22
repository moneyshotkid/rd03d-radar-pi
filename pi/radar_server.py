#!/usr/bin/env python3
"""
Web interface for the RD-03D mmWave radar: a live top-down view and settings,
for a browser on the LAN. Standard library only (plus pyserial, already used by
rd03d.py), so it stays light on a Pi 3.

  http://<pi>:8080/            the page
  GET  /events                 server-sent events: frame, status, settings
  GET  /api/status             link health, frame rate, who else has the port open
  GET  /api/recording/events   stretches of movement recorded in the last 24 h
  GET  /api/recording/frames   recorded frames for ?from=&to= (unix seconds, max 5 min)
  GET  /api/settings           current settings
  POST /api/settings          change settings (JSON); {"reset": true} restores defaults

What can really be changed ON THE SENSOR is only single/multi-target mode (a UART
command). Its report rate (10 Hz), 8 m range and 37 s hold time are in its firmware.
Everything else here (detection zone, hold time, orientation) is applied on the Pi
to what the sensor reports.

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
sys.path.insert(0, BASE)                              # rd03d.py ships next to this file
sys.path.insert(1, os.path.dirname(BASE))             # ...or in the parent folder (older installs)
import serial                                        # noqa: E402
from rd03d import RD03D, default_uart                # noqa: E402
sys.path.insert(0, BASE)
import camera                                        # noqa: E402
import recorder                                      # noqa: E402

camera.load_env_file(os.environ.get("RADAR_ENV_FILE", os.path.join(BASE, "camera.env")))
CAMERA = camera.from_env()
STOP = threading.Event()
RECORDER = recorder.Recorder(os.environ.get("RADAR_DB", os.path.join(BASE, "recordings.db")), STOP)
_power_lock, _power_last = threading.Lock(), -1e9

HTTP_HOST = os.environ.get("RADAR_WEB_HOST", "0.0.0.0")
HTTP_PORT = int(os.environ.get("RADAR_WEB_PORT", "8080"))
SETTINGS_FILE = os.environ.get("RADAR_SETTINGS", os.path.join(BASE, "settings.json"))
INDEX_FILE = os.path.join(BASE, "index.html")
SILENT_AFTER = 3.0          # seconds without a frame before the link counts as silent
MAX_BODY = 4096

log = logging.getLogger("radar")

# --------------------------------------------------------------------------
# Settings: (kind, default, min / max or choices)
# --------------------------------------------------------------------------
SPEC = {
    "multi_target":        ("bool", True),                      # sent to the sensor
    "flip_x":              ("bool", False),
    "rotate_deg":          ("int", 0, -180, 180),
    "zone_mode":           ("choice", "off", ("off", "rect", "sector")),
    "zone_left_mm":        ("int", 2000, 0, 8000),
    "zone_right_mm":       ("int", 2000, 0, 8000),
    "zone_y_mm":           ("int", 5000, 0, 8000),
    "zone_radius_mm":      ("int", 5000, 0, 8000),
    "zone_half_angle_deg": ("int", 45, 5, 90),
    "hold_s":              ("float", 2.0, 0.0, 60.0),
    "trail_s":             ("float", 5.0, 0.0, 30.0),
    "max_range_m":         ("int", 6, 2, 8),
}
DEFAULTS = {k: v[1] for k, v in SPEC.items()}


def coerce(key, value):
    """Validate one setting and return it with the right type, or raise ValueError."""
    if key not in SPEC:
        raise ValueError(f"unknown setting {key!r}")
    spec = SPEC[key]
    kind = spec[0]
    if kind == "bool":
        if not isinstance(value, bool):
            raise ValueError(f"{key} must be true or false")
        return value
    if kind == "choice":
        if value not in spec[2]:
            raise ValueError(f"{key} must be one of {list(spec[2])}")
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{key} must be a number")
    if not spec[2] <= value <= spec[3]:
        raise ValueError(f"{key} must be between {spec[2]} and {spec[3]}")
    return int(round(value)) if kind == "int" else float(value)


class Settings:
    """Thread-safe settings, saved to disk. Readers get an immutable snapshot."""
    def __init__(self, path):
        self.path, self.lock, self.rev = path, threading.Lock(), 0
        self.values = dict(DEFAULTS)
        try:
            with open(path) as f:
                for k, v in json.load(f).items():
                    try:
                        self.values[k] = coerce(k, v)
                    except ValueError:
                        pass                    # ignore bad / old entries
        except (OSError, ValueError):
            pass

    def snapshot(self):
        return self.values

    def update(self, changes):
        """Apply a dict of changes atomically (all or nothing). Returns (new, changed keys)."""
        new = dict(self.values)
        for k, v in changes.items():
            new[k] = coerce(k, v)
        with self.lock:
            changed = [k for k in new if new[k] != self.values.get(k)]
            self.values = new
            if changed:
                self.rev += 1
                self._save()
        return new, changed

    def reset(self):
        return self.update(dict(DEFAULTS))

    def _save(self):
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(self.values, f, indent=1)
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("could not save settings: %s", e)


SETTINGS = Settings(SETTINGS_FILE)

# --------------------------------------------------------------------------
# Geometry applied to what the sensor reports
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
# Radar reader
# --------------------------------------------------------------------------
class Hub:
    """Latest frame plus a sequence number so any number of browsers can wait on it."""
    def __init__(self):
        self.cond = threading.Condition()
        self.seq, self.frame = 0, None

    def publish(self, frame):
        with self.cond:
            self.seq += 1
            self.frame = frame
            self.cond.notify_all()

    def wait(self, last_seq, timeout):
        with self.cond:
            self.cond.wait_for(lambda: self.seq != last_seq, timeout)
            return self.seq, self.frame


class RadarState:
    def __init__(self):
        self.started = time.time()
        self.port, self.baud = os.environ.get("RADAR_PORT"), int(os.environ.get("RADAR_BAUD", "0"))
        if not self.port:
            self.port, self.baud = default_uart()
        self.error = None
        self.frames = 0
        self.bad_bytes = 0
        self.last_frame_t = 0.0
        self.stamps = collections.deque(maxlen=64)
        self.mode_pending = None                    # set by the web side, applied by the reader
        self.demo = False                           # simulated targets instead of the sensor (never saved)
        self.held = {}                              # slot -> last seen values for hold-time
        self.lock = threading.Lock()


STATE = RadarState()
HUB = Hub()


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
    ps = RD03D.parse_signed16
    out = []
    for n in range(3):
        b = 4 + n * 8
        out.append((ps(frame[b + 1], frame[b]), ps(frame[b + 3], frame[b + 2]),
                    ps(frame[b + 5], frame[b + 4]), frame[b + 6] + (frame[b + 7] << 8)))
    return out


def build_frame(raw_targets, now, sim=False):
    """Apply orientation, zone and hold-time to one decoded frame and return the JSON-ready dict."""
    s = SETTINGS.snapshot()
    targets = []
    for slot, (x, y, speed, res) in enumerate(raw_targets, 1):
        if x or y:
            STATE.held[slot] = (x, y, speed, res, now)
            held, age = False, 0.0
        else:
            last = STATE.held.get(slot)
            if not last or now - last[4] > s["hold_s"]:
                STATE.held.pop(slot, None)
                continue
            x, y, speed, res, seen = last
            held, age = True, now - seen
        tx, ty = transform(x, y, s)
        targets.append({"id": slot, "x": round(tx), "y": round(ty), "v": speed, "res": res,
                        "d": round(math.hypot(tx, ty)), "a": round(math.degrees(math.atan2(tx, ty)), 1),
                        "zone": in_zone(tx, ty, s), "held": held, "age": round(age, 1)})
    return {"t": now, "targets": targets, "sim": sim}


def reader_loop():
    radar, buf = None, b""
    while not STOP.is_set():
        if radar is None:
            try:
                s = SETTINGS.snapshot()
                radar = RD03D(STATE.port, STATE.baud, multi_mode=s["multi_target"])
                STATE.error, buf = None, b""
                log.info("radar open on %s at %d baud", STATE.port, STATE.baud)
            except (serial.SerialException, OSError) as e:
                STATE.error = f"Cannot open {STATE.port}: {e}"
                STOP.wait(3.0)
                continue
        try:
            if STATE.mode_pending is not None:
                radar.set_multi_mode(STATE.mode_pending)
                STATE.mode_pending, buf = None, b""
            waiting = radar.uart.in_waiting
            data = radar.uart.read(waiting if waiting else 1)
            if not data:
                continue
            frames, buf, skipped = extract_frames(buf + data)
            STATE.bad_bytes += skipped
            now = time.time()
            for f in frames:
                STATE.frames += 1
                STATE.last_frame_t = now
                STATE.stamps.append(now)
                if not STATE.demo:
                    out = build_frame(decode(f), now)
                    HUB.publish(out)
                    RECORDER.add(out)                # keeps it only if a live target is in it
        except (serial.SerialException, OSError) as e:
            STATE.error = f"Serial port error: {e}"
            try:
                radar.close()
            except Exception:
                pass
            radar = None
            STOP.wait(1.0)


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
        if STATE.demo:
            if not was_on:
                STATE.held.clear()
            now = time.time()
            HUB.publish(build_frame(demo_targets(now - t0), now, sim=True))
        elif was_on:
            STATE.held.clear()                       # do not leave simulated targets "held" after switching off
        was_on = STATE.demo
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
    """Other processes (that we may look at) with the serial port open."""
    global _holders
    if time.monotonic() - _holders[0] > 3:
        found, me = [], os.getpid()
        try:
            target = os.path.realpath(STATE.port)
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


def status():
    now = time.time()
    stamps = [t for t in list(STATE.stamps) if now - t <= 2.0]
    age = now - STATE.last_frame_t if STATE.last_frame_t else None
    if STATE.error:
        link = "error"
    elif age is None or age > SILENT_AFTER:
        link = "silent"
    else:
        link = "ok"
    flags = throttled_flags()
    return {"link": link, "error": STATE.error, "demo": STATE.demo, "port": STATE.port, "baud": STATE.baud,
            "fps": round(len(stamps) / 2.0, 1), "frames": STATE.frames, "bad_bytes": STATE.bad_bytes,
            "last_frame_age": None if age is None else round(age, 1),
            "holders": other_holders(), "undervoltage_now": bool(flags & 0x1),
            "undervoltage_seen": bool(flags & 0x10000), "uptime_s": round(now - STATE.started),
            "camera": CAMERA.status()}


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
        if path == "/api/settings":
            return self._send(200, {"settings": SETTINGS.snapshot(), "rev": SETTINGS.rev})
        if path == "/api/recording/events":
            return self._send(200, {"now": time.time(), "keep_s": recorder.KEEP_S, "recording": RECORDER.ok,
                                    "events": RECORDER.events() if RECORDER.ok else []})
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
            STATE.demo = body["on"]
            return self._send(200, {"demo": STATE.demo})
        if path != "/api/settings":
            return self._send(404, {"error": "not found"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_BODY:
                raise ValueError("body must be 1 to %d bytes" % MAX_BODY)
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError("body must be a JSON object")
            if body.get("reset") is True:
                new, changed = SETTINGS.reset()
            else:
                new, changed = SETTINGS.update(body)
        except (ValueError, json.JSONDecodeError) as e:
            return self._send(400, {"error": str(e)})
        if "multi_target" in changed:
            STATE.mode_pending = new["multi_target"]
        self._send(200, {"settings": new, "rev": SETTINGS.rev, "changed": changed})

    def _recorded_frames(self):
        """GET /api/recording/frames?from=<unix s>&to=<unix s>: recorded frames in that window (max 5 min)."""
        if not RECORDER.ok:
            return self._send(503, {"error": "recording is off"})
        try:
            q = parse_qs(urlsplit(self.path).query)
            t0, t1 = float(q["from"][0]), float(q["to"][0])
            if not (math.isfinite(t0) and math.isfinite(t1)) or not 0 < t1 - t0 <= recorder.MAX_SPAN_S:
                raise ValueError("window must be 0 to %d seconds" % recorder.MAX_SPAN_S)
        except (KeyError, IndexError, ValueError) as e:
            return self._send(400, {"error": "need from and to (unix seconds): %s" % e})
        self._send(200, '{"from":%s,"to":%s,"frames":%s}' % (t0, t1, RECORDER.frames_json(t0, t1)))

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
        try:
            while not STOP.is_set():
                seq, frame = HUB.wait(seq, 0.25)
                if SETTINGS.rev != rev:
                    rev = SETTINGS.rev
                    send("settings", {"settings": SETTINGS.snapshot(), "rev": rev})
                if time.monotonic() - last_status >= 1.0:
                    last_status = time.monotonic()
                    send("status", status())
                if frame is not None and time.time() - frame["t"] < 2.0:
                    send("frame", frame)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    threading.Thread(target=reader_loop, name="radar-reader", daemon=True).start()
    threading.Thread(target=demo_loop, name="radar-demo", daemon=True).start()
    RECORDER.start()
    httpd = ThreadingHTTPServer((HTTP_HOST, HTTP_PORT), Handler)
    httpd.daemon_threads = True
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=httpd.shutdown).start())
    log.info("radar web interface on http://%s:%d", HTTP_HOST, HTTP_PORT)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        STOP.set()
        RECORDER.close()
        CAMERA.shutdown()
        httpd.server_close()


if __name__ == "__main__":
    main()
