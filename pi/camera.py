"""RTSP camera -> MJPEG proxy for the radar web interface (stdlib + ffmpeg).

Browsers cannot play RTSP, so ffmpeg turns the stream into small JPEG frames that
the page shows in an <img>. ffmpeg runs only while someone is watching, to save the
Pi's CPU, and the camera password never reaches the browser.
"""
import logging
import os
import subprocess
import threading
import time

log = logging.getLogger("camera")

SOI, EOI = b"\xff\xd8", b"\xff\xd9"
MAX_BUF = 4 * 1024 * 1024


def _redact(text, secret):
    return text.replace(secret, "rtsp://***") if secret else text


class Camera:
    def __init__(self, url, width=640, fps=5, quality=7, idle_stop=5.0):
        self.url = (url or "").strip()
        self.width, self.fps, self.quality = width, fps, quality
        self.idle_stop = idle_stop
        self.cond = threading.Condition()
        self.seq, self.frame, self.frame_t = 0, None, 0.0
        self.viewers = 0
        self.state, self.error = "off", ""
        self._proc = None
        self._thread = None
        self._stop = threading.Event()

    @property
    def configured(self):
        return self.url.startswith("rtsp://")

    def status(self):
        with self.cond:
            live = self.frame is not None and time.time() - self.frame_t < 3.0
            state = self.state
            if state == "live" and not live:
                state = "connecting"
            return {"configured": self.configured, "state": state,
                    "power_available": bool(os.environ.get("CAMERA_POWER_URL")),
                    "error": self.error, "viewers": self.viewers}

    # -- viewer bookkeeping ------------------------------------------------
    def acquire(self):
        with self.cond:
            self.viewers += 1
            if self._thread is None or not self._thread.is_alive():
                self._stop.clear()
                self.state, self.error = "connecting", ""
                self._thread = threading.Thread(target=self._run, name="camera", daemon=True)
                self._thread.start()

    def release(self):
        with self.cond:
            self.viewers = max(0, self.viewers - 1)

    def wait_frame(self, seq, timeout=1.0):
        with self.cond:
            if self.seq == seq:
                self.cond.wait(timeout)
            return self.seq, self.frame

    def shutdown(self):
        self._stop.set()
        self._kill()

    # -- ffmpeg ------------------------------------------------------------
    def _cmd(self):
        return ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
                "-rtsp_transport", "tcp", "-timeout", "8000000",
                "-fflags", "+nobuffer+discardcorrupt", "-flags", "low_delay",
                "-i", self.url, "-an", "-sn",
                "-vf", "fps=%d,scale=%d:-2" % (self.fps, self.width),
                "-q:v", str(self.quality), "-f", "mjpeg", "pipe:1"]

    def _kill(self):
        p = self._proc
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(3)
            except subprocess.TimeoutExpired:
                p.kill()

    def _set(self, state, error=""):
        with self.cond:
            self.state, self.error = state, error

    def _run(self):
        backoff = 2.0
        idle_since = None
        while not self._stop.is_set():
            with self.cond:
                if self.viewers == 0:
                    idle_since = idle_since or time.monotonic()
                    if time.monotonic() - idle_since >= self.idle_stop:
                        self.state = "off"
                        return
                else:
                    idle_since = None
            if idle_since:                       # nobody watching: wait, do not start ffmpeg
                time.sleep(0.5)
                continue
            ok = self._stream_once()
            if self._stop.is_set():
                break
            backoff = 2.0 if ok else min(backoff * 2, 20.0)
            for _ in range(int(backoff * 2)):
                if self._stop.is_set() or self.viewers == 0:
                    break
                time.sleep(0.5)

    def _stream_once(self):
        """Run one ffmpeg session. Returns True if it delivered at least one frame."""
        self._set("connecting")
        try:
            self._proc = subprocess.Popen(self._cmd(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                          bufsize=0)
        except OSError as e:
            self._set("error", "cannot start ffmpeg: %s" % e)
            return False
        proc = self._proc
        errs = []
        threading.Thread(target=self._drain_err, args=(proc, errs), daemon=True).start()
        got, buf = False, b""
        try:
            while not self._stop.is_set():
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                buf += chunk
                while True:
                    a = buf.find(SOI)
                    if a < 0:
                        buf = b""
                        break
                    b = buf.find(EOI, a + 2)
                    if b < 0:
                        buf = buf[a:]
                        break
                    jpg, buf = buf[a:b + 2], buf[b + 2:]
                    got = True
                    with self.cond:
                        self.seq += 1
                        self.frame, self.frame_t = jpg, time.time()
                        self.state, self.error = "live", ""
                        self.cond.notify_all()
                if len(buf) > MAX_BUF:
                    buf = b""
                if self._no_viewers_for(self.idle_stop):
                    break
        finally:
            self._kill()
        if not self._stop.is_set() and self.viewers:
            msg = _redact((errs[-1] if errs else "stream ended"), self.url)[:200]
            self._set("error", msg)
            log.warning("camera: %s", msg)
        return got

    _idle_mark = None

    def _no_viewers_for(self, secs):
        if self.viewers:
            self._idle_mark = None
            return False
        self._idle_mark = self._idle_mark or time.monotonic()
        return time.monotonic() - self._idle_mark >= secs

    @staticmethod
    def _drain_err(proc, errs):
        try:
            for line in iter(proc.stderr.readline, b""):
                errs.append(line.decode("utf-8", "replace").strip())
                del errs[:-5]
        except (OSError, ValueError):
            pass


def load_env_file(path):
    """Read KEY=VALUE lines into os.environ (existing variables win)."""
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())
    except OSError:
        pass


def from_env():
    return Camera(os.environ.get("CAMERA_RTSP_URL", ""),
                  width=int(os.environ.get("CAMERA_WIDTH", "640")),
                  fps=int(os.environ.get("CAMERA_FPS", "5")))
