"""
Records radar frames that contain a live target, for playback on the web page.

Only frames with at least one target the sensor is really reporting (not one held over
from earlier by the hold-time setting) are stored, so quiet hours cost nothing. The last
24 hours are kept in a small SQLite file. Frames are batched and written every few seconds
to spare the SD card. Standard library only.

Table frames: t = unix seconds (primary key), d = JSON [[id, x_mm, y_mm, speed_cm_s, in_zone], ...]
"""
import json
import logging
import sqlite3
import threading
import time
from contextlib import closing
from typing import Optional

log = logging.getLogger("radar.recorder")

KEEP_S = 24 * 3600          # how long recordings are kept
MIN_DT = 0.095              # keep about 10 frames/s even if the sensor sends more
FLUSH_S = 5.0               # write to disk this often
PRUNE_S = 600.0             # drop expired rows this often
EVENT_GAP_S = 10.0          # a pause longer than this ends one stretch of movement
EVENT_CACHE_S = 10.0
MAX_SPAN_S = 300.0          # longest window one frames request may ask for
MAX_PENDING = 5000          # rows kept in memory if the disk is not accepting writes

# One row per stretch of movement: start, end, frame count, most targets seen in one frame.
EVENTS_SQL = """
SELECT MIN(t), MAX(t), COUNT(*), MAX(n) FROM (
  SELECT t, n, SUM(brk) OVER (ORDER BY t) AS grp FROM (
    SELECT t, json_array_length(d) AS n, COALESCE(t - LAG(t) OVER (ORDER BY t) > ?, 0) AS brk
    FROM frames WHERE t >= ?
  )
) GROUP BY grp ORDER BY 1
"""


class Recorder:
    def __init__(self, path: str, stop: threading.Event) -> None:
        self.path, self.stop = path, stop
        self.ok = False
        self.lock = threading.Lock()
        self.pending: list = []
        self.last_t = 0.0
        self._events = (-1e9, [])                    # (monotonic time computed, events)
        try:
            with closing(self._connect()) as db, db:
                db.execute("CREATE TABLE IF NOT EXISTS frames (t REAL PRIMARY KEY, d TEXT NOT NULL)")
            self.ok = True
        except sqlite3.Error as e:
            log.warning("recording is off, cannot open %s: %s", path, e)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        return db

    def start(self) -> None:
        if self.ok:
            threading.Thread(target=self._run, name="radar-recorder", daemon=True).start()

    def _run(self) -> None:
        next_prune = 0.0
        while not self.stop.wait(FLUSH_S):
            self.flush()
            if time.monotonic() >= next_prune:
                next_prune = time.monotonic() + PRUNE_S
                self.prune()
        self.flush()

    def add(self, frame: dict) -> None:
        """Called for every frame from the sensor. Keeps it only if it has a live target."""
        if not self.ok or frame.get("sim"):
            return
        live = [t for t in frame["targets"] if not t["held"]]
        if not live or abs(frame["t"] - self.last_t) < MIN_DT:   # abs: a clock step backwards must not stall recording
            return
        self.last_t = frame["t"]
        data = json.dumps([[t["id"], t["x"], t["y"], t["v"], int(t["zone"])] for t in live],
                          separators=(",", ":"))
        with self.lock:
            self.pending.append((round(frame["t"], 2), data))

    def flush(self) -> None:
        with self.lock:
            rows, self.pending = self.pending, []
        if not rows:
            return
        try:
            with closing(self._connect()) as db, db:
                db.executemany("INSERT OR IGNORE INTO frames VALUES (?, ?)", rows)
        except sqlite3.Error as e:
            log.warning("could not save %d recorded frames: %s", len(rows), e)
            with self.lock:
                self.pending = (rows + self.pending)[-MAX_PENDING:]

    def prune(self, now: Optional[float] = None) -> None:
        cutoff = (time.time() if now is None else now) - KEEP_S
        try:
            with closing(self._connect()) as db, db:
                db.execute("DELETE FROM frames WHERE t < ?", (cutoff,))
        except sqlite3.Error as e:
            log.warning("could not prune old recordings: %s", e)

    def events(self, now: Optional[float] = None) -> list:
        """[[start, end, frames, peak_targets], ...] for the last 24 h, oldest first. Cached for a few seconds."""
        if time.monotonic() - self._events[0] < EVENT_CACHE_S:
            return self._events[1]
        now = time.time() if now is None else now
        with closing(self._connect()) as db:
            rows = db.execute(EVENTS_SQL, (EVENT_GAP_S, now - KEEP_S)).fetchall()
        events = [[s, e, n, peak] for s, e, n, peak in rows]
        self._events = (time.monotonic(), events)
        return events

    def frames_json(self, t0: float, t1: float) -> str:
        """JSON array [[t, [[id, x, y, v, zone], ...]], ...] for t0 <= t < t1, built without re-parsing."""
        with closing(self._connect()) as db:
            rows = db.execute("SELECT t, d FROM frames WHERE t >= ? AND t < ? ORDER BY t", (t0, t1)).fetchall()
        return "[" + ",".join("[%s,%s]" % (t, d) for t, d in rows) + "]"

    def close(self) -> None:
        self.flush()
