"""
Records radar frames that contain a live target, for playback on the web page.

Three-radar version: every row is keyed by (t, r) where r is the radar number (1, 2, 3), so two radars
reporting at the same instant no longer collide. An old single-radar database (table frames(t, d)) is
migrated in place on first start: its rows become radar 1. Take a backup of the .db file first.

Only frames with at least one target the sensor is really reporting (not one held over by the
hold-time setting) are stored, so quiet hours cost nothing. The last 24 hours are kept in a small SQLite
file. Frames are batched and written every few seconds to spare the SD card. Standard library only.

Table frames: t = unix seconds, r = radar number, d = JSON [[id, x_mm, y_mm, speed_cm_s, in_zone], ...]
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
MIN_DT = 0.095              # keep about 10 frames/s per radar even if the sensor sends more
FLUSH_S = 5.0               # write to disk this often
PRUNE_S = 600.0             # drop expired rows this often
EVENT_GAP_S = 10.0          # a pause longer than this ends one stretch of movement
EVENT_CACHE_S = 10.0
MAX_SPAN_S = 300.0          # longest window one frames request may ask for
MAX_PENDING = 5000          # rows kept in memory if the disk is not accepting writes

# One row per stretch of movement: start, end, frame count, most targets seen in one frame (one radar).
EVENTS_SQL = """
SELECT MIN(t), MAX(t), COUNT(*), MAX(n) FROM (
  SELECT t, n, SUM(brk) OVER (ORDER BY t) AS grp FROM (
    SELECT t, json_array_length(d) AS n, COALESCE(t - LAG(t) OVER (ORDER BY t) > ?, 0) AS brk
    FROM frames WHERE t >= ? AND r = ?
  )
) GROUP BY grp ORDER BY 1
"""

SCHEMA = ("CREATE TABLE IF NOT EXISTS frames (t REAL NOT NULL, r INTEGER NOT NULL DEFAULT 1, "
          "d TEXT NOT NULL, PRIMARY KEY (t, r))")


def radar_number(rid) -> int:
    """'r2' -> 2 (an int passes through)."""
    if isinstance(rid, int):
        return rid
    return int(str(rid).lstrip("rR"))


def migrate(db: sqlite3.Connection) -> str:
    """Create the table, or upgrade the old (t, d) one. Returns 'new', 'ok' or 'migrated:<rows>'."""
    cols = [row[1] for row in db.execute("PRAGMA table_info(frames)")]
    if not cols:
        db.execute(SCHEMA)
        return "new"
    if "r" in cols:
        return "ok"
    db.isolation_level = None                        # manage the transaction by hand
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute("ALTER TABLE frames RENAME TO frames_old")
        db.execute(SCHEMA)
        db.execute("INSERT INTO frames (t, r, d) SELECT t, 1, d FROM frames_old")
        n = db.execute("SELECT COUNT(*) FROM frames").fetchone()[0]
        old = db.execute("SELECT COUNT(*) FROM frames_old").fetchone()[0]
        if n != old:
            raise sqlite3.DatabaseError("row count mismatch %d != %d" % (n, old))
        db.execute("DROP TABLE frames_old")
        db.execute("COMMIT")
        return "migrated:%d" % n
    except Exception:
        try:
            db.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


class Recorder:
    def __init__(self, path: str, stop: threading.Event) -> None:
        self.path, self.stop = path, stop
        self.ok = False
        self.lock = threading.Lock()
        self.pending: list = []
        self.last_t: dict = {}                       # radar number -> time of the last stored frame
        self._events: dict = {}                      # radar number -> (monotonic time computed, events)
        try:
            with closing(self._connect()) as db:
                result = migrate(db)
            log.info("recording database %s: %s", path, result)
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
        """Called for every frame from a sensor. Keeps it only if it has a live target."""
        if not self.ok or frame.get("sim"):
            return
        live = [t for t in frame["targets"] if not t["held"]]
        r = radar_number(frame.get("radar", "r1"))
        # abs: a clock step backwards must not stall recording
        if not live or abs(frame["t"] - self.last_t.get(r, 0.0)) < MIN_DT:
            return
        self.last_t[r] = frame["t"]
        data = json.dumps([[t["id"], t["x"], t["y"], t["v"], int(t["zone"])] for t in live],
                          separators=(",", ":"))
        with self.lock:
            self.pending.append((round(frame["t"], 2), r, data))

    def flush(self) -> None:
        with self.lock:
            rows, self.pending = self.pending, []
        if not rows:
            return
        try:
            with closing(self._connect()) as db, db:
                db.executemany("INSERT OR IGNORE INTO frames (t, r, d) VALUES (?, ?, ?)", rows)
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

    def events(self, now: Optional[float] = None, radar=1) -> list:
        """[[start, end, frames, peak_targets], ...] for the last 24 h of one radar, oldest first. Cached for a few seconds."""
        r = radar_number(radar)
        cached = self._events.get(r)
        if cached and time.monotonic() - cached[0] < EVENT_CACHE_S:
            return cached[1]
        now = time.time() if now is None else now
        with closing(self._connect()) as db:
            rows = db.execute(EVENTS_SQL, (EVENT_GAP_S, now - KEEP_S, r)).fetchall()
        events = [[s, e, n, peak] for s, e, n, peak in rows]
        self._events[r] = (time.monotonic(), events)
        return events

    def frames_json(self, t0: float, t1: float, radar=1) -> str:
        """JSON array [[t, [[id, x, y, v, zone], ...]], ...] for one radar, t0 <= t < t1, built without re-parsing."""
        with closing(self._connect()) as db:
            rows = db.execute("SELECT t, d FROM frames WHERE t >= ? AND t < ? AND r = ? ORDER BY t",
                              (t0, t1, radar_number(radar))).fetchall()
        return "[" + ",".join("[%s,%s]" % (t, d) for t, d in rows) + "]"

    def stamp(self, radar=1):
        """(rows, newest t) of one radar: a cheap way to see whether its recording changed."""
        with closing(self._connect()) as db:
            n, mx = db.execute("SELECT COUNT(*), MAX(t) FROM frames WHERE r = ?", (radar_number(radar),)).fetchone()
        return n, mx

    def rows(self, t0: float, t1: float, radar=1) -> list:
        """[(t, [[id, x, y, v, zone], ...]), ...] for one radar, t0 <= t < t1, parsed."""
        with closing(self._connect()) as db:
            rows = db.execute("SELECT t, d FROM frames WHERE t >= ? AND t < ? AND r = ? ORDER BY t",
                              (t0, t1, radar_number(radar))).fetchall()
        return [(t, json.loads(d)) for t, d in rows]

    def close(self) -> None:
        self.flush()
