"""
Phantom-target filter for the RD-03D radar web interface.

A "phantom" is a target the sensor keeps reporting at one fixed spot with zero speed although nothing
is moving there (a reflection, furniture, a stale track). Nick noticed one on the bedroom radar (r1)
that was logged for about 4.5 hours without moving.

Rule (per radar, per target slot):
  * A slot is "still" while its speed is 0 (|v| <= phantom_speed_cms) AND it stays within
    phantom_radius_mm of the spot where it became still.
  * Once a slot has been still for phantom_still_s seconds it is flagged as a phantom.
  * It stops being a phantom as soon as it moves outside the radius or reports a non-zero speed.
  * If the slot is not reported for more than phantom_gap_s (live frames with no target in the slot),
    or the slot jumps to a far-away position after a dropout, the slot starts over.
  * Static clutter map: when a slot becomes a phantom its spot is remembered (per radar). A target that
    later goes still within phantom_clutter_radius_mm of a remembered spot is flagged after the shorter
    phantom_known_s instead. Remembered spots expire after phantom_clutter_ttl_h hours.

Flagged targets get "phantom": true in the live frame. They are left out of the recording, so playback
and the event list do not count them. Standard library only.
"""
import math
import threading

DEFAULTS = {
    "phantom_filter": True,
    "phantom_still_s": 120.0,
    "phantom_radius_mm": 50,
    "phantom_speed_cms": 0,
    "phantom_gap_s": 3.0,
    "phantom_clutter": True,
    "phantom_known_s": 90.0,
    "phantom_clutter_radius_mm": 300,
    "phantom_clutter_ttl_h": 24.0,
}
JUMP_MM = 1000.0          # a jump this far after a dropout (> 1 s) is treated as a new track in the slot
MAX_SPOTS = 32            # remembered phantom spots per radar


class _Slot:
    __slots__ = ("ax", "ay", "still_since", "last_t", "phantom", "live_t", "lx", "ly")

    def __init__(self, t, x, y):
        self.ax, self.ay = x, y
        self.still_since = t
        self.last_t = t
        self.phantom = False
        self.live_t = t
        self.lx, self.ly = x, y


class PhantomFilter:
    """Online classifier. One instance per process; call update() with every live frame of every radar."""

    def __init__(self):
        self.lock = threading.Lock()
        self.slots = {}        # radar id -> {slot id: _Slot}
        self.spots = {}        # radar id -> [[x, y, last_confirmed_t], ...]
        self.flagged = 0       # how many times a slot became a phantom (for status)

    # -- clutter map ---------------------------------------------------------
    def _known_spot(self, rid, x, y, t, cfg):
        if not cfg.get("phantom_clutter", True):
            return False
        ttl = float(cfg.get("phantom_clutter_ttl_h", 24.0)) * 3600.0
        rad = float(cfg.get("phantom_clutter_radius_mm", 300))
        spots = self.spots.get(rid, [])
        if ttl > 0:
            spots = [s for s in spots if t - s[2] <= ttl]
            self.spots[rid] = spots
        return any(math.hypot(s[0] - x, s[1] - y) <= rad for s in spots)

    def _remember(self, rid, x, y, t):
        spots = self.spots.setdefault(rid, [])
        for s in spots:
            if math.hypot(s[0] - x, s[1] - y) <= 300:
                s[0], s[1], s[2] = x, y, t
                return
        spots.append([x, y, t])
        del spots[:-MAX_SPOTS]

    def known_spots(self):
        with self.lock:
            return {rid: [[round(s[0]), round(s[1]), round(s[2], 1)] for s in spots]
                    for rid, spots in self.spots.items()}

    # -- classification ------------------------------------------------------
    def update(self, frame, cfg):
        """Tag every target of one live frame with "phantom" (in place) and return the frame."""
        targets = frame.get("targets") or []
        if not cfg.get("phantom_filter", True):
            for tg in targets:
                tg["phantom"] = False
            return frame
        rid = frame.get("radar", "r1")
        t = float(frame["t"])
        radius = float(cfg.get("phantom_radius_mm", 50))
        veps = float(cfg.get("phantom_speed_cms", 0))
        still_s = float(cfg.get("phantom_still_s", 120.0))
        known_s = float(cfg.get("phantom_known_s", 60.0))
        gap_s = float(cfg.get("phantom_gap_s", 3.0))
        with self.lock:
            slots = self.slots.setdefault(rid, {})
            present = set()
            for tg in targets:
                sid = tg.get("id")
                present.add(sid)
                x, y, v = float(tg["x"]), float(tg["y"]), float(tg.get("v", 0))
                held = bool(tg.get("held"))
                s = slots.get(sid)
                if s is not None and t - s.last_t > gap_s:
                    s = None                                   # slot was empty for a while: new track
                if s is not None and t - s.last_t > 1.0 and \
                        math.hypot(x - s.lx, y - s.ly) > JUMP_MM:
                    s = None                                   # dropout, then a target far away: new track
                if s is None:
                    s = slots[sid] = _Slot(t, x, y)
                s.last_t = t
                if not held:
                    s.live_t, s.lx, s.ly = t, x, y
                moved = abs(v) > veps or math.hypot(x - s.ax, y - s.ay) > radius
                if moved:
                    s.ax, s.ay = x, y
                    s.still_since = t
                    s.phantom = False
                else:
                    need = still_s
                    if cfg.get("phantom_clutter", True) and self._known_spot(rid, s.ax, s.ay, t, cfg):
                        need = min(still_s, known_s)
                    if not s.phantom and t - s.still_since >= need:
                        s.phantom = True
                        self.flagged += 1
                        self._remember(rid, s.ax, s.ay, t)
                    elif s.phantom:
                        self._remember(rid, s.ax, s.ay, t)
                tg["phantom"] = s.phantom
            # forget slots that have been empty for longer than the gap
            for sid in [k for k, s in slots.items() if k not in present and t - s.last_t > gap_s]:
                del slots[sid]
        return frame


def replay(frames, rid, cfg):
    """Offline: run the classifier over recorded frames [(t, [[id, x, y, v, zone], ...]), ...].

    Returns a list parallel to frames of lists of booleans (phantom or not) per recorded target.
    Recorded frames hold only live (not held) targets and exist only while something was detected, so a
    slot missing from the recorded frames for longer than phantom_gap_s counts as empty, and the time in
    between is replayed as empty frames so the gap rule behaves as it does live.
    """
    flt = PhantomFilter()
    out = []
    gap_s = float(cfg.get("phantom_gap_s", 3.0))
    prev_t = None
    for t, targets in frames:
        if prev_t is not None and t - prev_t > gap_s:
            # nothing was recorded in between: every slot was empty
            flt.update({"t": prev_t + gap_s + 0.001, "radar": rid, "targets": []}, cfg)
        prev_t = t
        fr = {"t": t, "radar": rid,
              "targets": [{"id": g[0], "x": g[1], "y": g[2], "v": g[3], "held": False} for g in targets]}
        flt.update(fr, cfg)
        out.append([bool(x.get("phantom")) for x in fr["targets"]])
    return out

