"""Tests for the three-radar server pieces. Run: python3 -m unittest discover -s tests -v  (from the project folder)."""
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))
TMP = tempfile.mkdtemp(prefix="radar3test-")
os.environ["RADAR_SETTINGS"] = os.path.join(TMP, "settings.json")
os.environ["RADAR_DB"] = os.path.join(TMP, "rec.db")
os.environ["RADARS_FILE"] = os.path.join(TMP, "none.json")
os.environ["RADAR1_SOURCE"] = "off"
os.environ["RADAR_NO_CAMERA"] = "1"
os.environ["RADAR_NO_PRESENCE"] = "1"

import recorder                         # noqa: E402
import udp_feed                         # noqa: E402
import radar_server as S                # noqa: E402
from sim_radars import encode_frame, packet   # noqa: E402

# The worked example from the Ai-Thinker manual (page 19): target 1 = x -782, y 1713, speed -16, res 360.
MANUAL = bytes.fromhex("AAFF03000E03B186100068010000000000000000000000000000000055CC")


class Decode(unittest.TestCase):
    def test_manual_example(self):
        self.assertEqual(len(MANUAL), 30)
        self.assertEqual(S.decode(MANUAL)[0], (-782, 1713, -16, 360))
        self.assertEqual(S.decode(MANUAL)[1], (0, 0, 0, 0))

    def test_signs_roundtrip(self):
        for t in [(500, 2000, 12), (-500, 2000, -12), (-8000, 100, 0)]:
            x, y, v, res = S.decode(encode_frame([t]))[0]
            self.assertEqual((x, y, v), (t[0], t[1], t[2]) if t[2] else (t[0], t[1], 0))

    def test_extract_frames_split_and_noise(self):
        f = encode_frame([(100, 1000, 5)])
        frames, rest, skipped = S.extract_frames(b"\x01\x02" + f[:10])
        self.assertEqual(frames, [])
        frames, rest2, _ = S.extract_frames(rest + f[10:] + f)
        self.assertEqual(len(frames), 2)


class Packets(unittest.TestCase):
    def test_parse(self):
        f = encode_frame([(1, 2, 3)])
        p = udp_feed.parse_packet(packet(2, 7, 1234, f))
        self.assertEqual(p[:4], ("frame", 2, 7, 1234))
        self.assertEqual(p[4], f)
        self.assertIsNone(udp_feed.parse_packet(b"R3" + b"\x02\x02" + bytes(36)))      # wrong version
        self.assertIsNone(udp_feed.parse_packet(packet(2, 1, 1, f)[:-1]))               # truncated
        bad = bytearray(packet(2, 1, 1, f)); bad[10] = 0                                 # bad header
        self.assertIsNone(udp_feed.parse_packet(bytes(bad)))
        self.assertIsNone(udp_feed.parse_packet(b"garbage"))
        self.assertEqual(udp_feed.parse_packet(b'{"k":"hb","idx":3}')[0], "msg")
        self.assertIsNone(udp_feed.parse_packet(b'{"k":"hb","idx":"3"}'))
        self.assertIsNone(udp_feed.parse_packet(b'{"k":"nope","idx":3}'))


class Radars(unittest.TestCase):
    def setUp(self):
        S.Demo.on = False
        for r in S.RADARS.values():
            r.held.clear(); r.pkts = r.lost = r.dupes = 0; r.last_seq = None; r.frames = 0
            r.last_frame_t = r.last_hb_t = 0.0

    def feed(self):
        return udp_feed.UdpFeed(0, {2: S.RADARS["r2"], 3: S.RADARS["r3"]}, [], threading.Event())

    def test_frame_goes_to_the_right_radar_only(self):
        fd, now = self.feed(), time.time()
        fd.handle(packet(2, 1, 0, encode_frame([(500, 2000, 10)])), "10.0.0.2", now)
        self.assertEqual(S.RADARS["r2"].frame["targets"][0]["x"], 500)
        self.assertEqual(S.RADARS["r2"].frame["radar"], "r2")
        self.assertIsNone(S.RADARS["r3"].frame if S.RADARS["r3"].frames == 0 else None)
        self.assertEqual(S.RADARS["r3"].frames, 0)

    def test_per_radar_settings_do_not_leak(self):
        S.SETTINGS.update({"flip_x": True}, "r3")
        try:
            fd, now = self.feed(), time.time()
            fd.handle(packet(2, 1, 0, encode_frame([(500, 2000, 10)])), "10.0.0.2", now)
            fd.handle(packet(3, 1, 0, encode_frame([(500, 2000, 10)])), "10.0.0.3", now)
            self.assertEqual(S.RADARS["r2"].frame["targets"][0]["x"], 500)
            self.assertEqual(S.RADARS["r3"].frame["targets"][0]["x"], -500)
        finally:
            S.SETTINGS.update({"flip_x": False}, "r3")

    def test_loss_duplicate_and_wrap(self):
        fd, now = self.feed(), time.time()
        f = encode_frame([(1, 1000, 1)])
        for seq in (65534, 65535, 0, 1, 4, 4, 3):    # wraps; 2 and 3 lost; 4 duplicated; 3 late
            fd.handle(packet(2, seq, 0, f), "10.0.0.2", now)
        r = S.RADARS["r2"]
        self.assertEqual((r.pkts, r.lost, r.dupes), (5, 2, 2))

    def test_node_restart_resynchronises(self):
        fd, now = self.feed(), time.time()
        f = encode_frame([(1, 1000, 1)])
        for seq in (5000, 5001, 3, 4, 5):             # the node rebooted and counts from 0 again
            fd.handle(packet(2, seq, 0, f), "10.0.0.2", now)
        r = S.RADARS["r2"]
        self.assertEqual((r.pkts, r.lost, r.dupes), (5, 0, 0))

    def test_link_states(self):
        r, fd = S.RADARS["r3"], self.feed()
        now = time.time()
        self.assertEqual(r.link(now), "offline")
        fd.handle(b'{"k":"hb","idx":3,"rssi":-60,"heap":31000,"fw":"1.0","up":5,"rst":"Power on"}', "10.0.0.3", now)
        self.assertEqual(r.link(now), "silent")
        self.assertEqual(r.status(now)["node"]["rssi"], -60)
        fd.handle(packet(3, 1, 0, encode_frame([])), "10.0.0.3", now)
        self.assertEqual(r.link(now), "ok")
        self.assertEqual(r.link(now + 4), "silent")   # frames stale, heartbeat < 5 s old
        self.assertEqual(r.link(now + 10), "offline")

    def test_allow_list(self):
        fd = udp_feed.UdpFeed(0, {2: S.RADARS["r2"]}, ["10.0.0.9"], threading.Event())
        fd.handle(packet(2, 1, 0, encode_frame([])), "10.0.0.2", time.time())
        self.assertEqual(fd.stats["rejected"], 1)
        self.assertEqual(S.RADARS["r2"].frames, 0)

    def test_hold_time_is_per_radar(self):
        fd, now = self.feed(), time.time()
        S.SETTINGS.update({"hold_s": 5.0}, "r2"); S.SETTINGS.update({"hold_s": 0.0}, "r3")
        try:
            for idx in (2, 3):
                fd.handle(packet(idx, 1, 0, encode_frame([(500, 2000, 10)])), "ip", now)
                fd.handle(packet(idx, 2, 0, encode_frame([])), "ip", now + 0.1)
            self.assertEqual(len(S.RADARS["r2"].frame["targets"]), 1)
            self.assertTrue(S.RADARS["r2"].frame["targets"][0]["held"])
            self.assertEqual(S.RADARS["r3"].frame["targets"], [])
        finally:
            S.SETTINGS.update({"hold_s": 2.0}, "r2"); S.SETTINGS.update({"hold_s": 2.0}, "r3")


class SettingsMigration(unittest.TestCase):
    def test_legacy_flat_file_becomes_radar_1(self):
        p = os.path.join(TMP, "legacy.json")
        legacy = {"multi_target": True, "flip_x": True, "rotate_deg": 30, "zone_mode": "rect", "zone_left_mm": 1500,
                  "zone_right_mm": 2000, "zone_y_mm": 5000, "zone_radius_mm": 5000, "zone_half_angle_deg": 45,
                  "hold_s": 1.0, "trail_s": 15.0, "max_range_m": 7}
        with open(p, "w") as f:
            json.dump(legacy, f)
        s = S.Settings(p, ["r1", "r2", "r3"])
        self.assertEqual(s.cfg("r1")["rotate_deg"], 30)
        self.assertTrue(s.cfg("r1")["flip_x"])
        self.assertEqual(s.cfg("r2")["rotate_deg"], 0)          # others start at defaults
        self.assertEqual(s.cfg("r1")["trail_s"], 15.0)
        self.assertEqual(s.cfg("r2")["trail_s"], 15.0)          # display settings are global
        self.assertEqual(s.cfg("r2")["name"], "Radar 2")
        legacy_view = s.legacy()
        for k, v in legacy.items():
            self.assertEqual(legacy_view[k], v, k)               # old API shape unchanged
        s.update({"name": "Front door", "rotate_deg": 10}, "r2")
        s2 = S.Settings(p, ["r1", "r2", "r3"])                   # saved in the new format, reloads
        self.assertEqual(s2.cfg("r2")["name"], "Front door")
        self.assertEqual(s2.cfg("r1")["rotate_deg"], 30)

    def test_validation(self):
        s = S.Settings(os.path.join(TMP, "v.json"), ["r1", "r2"])
        for bad in ({"name": ""}, {"name": "x" * 41}, {"rotate_deg": 500}, {"nope": 1}, {"flip_x": "yes"}):
            with self.assertRaises(ValueError):
                s.update(bad, "r2")
        with self.assertRaises(ValueError):
            s.update({"rotate_deg": 5}, "r9")
        before = s.cfg("r2")["rotate_deg"]
        with self.assertRaises(ValueError):
            s.update({"rotate_deg": 5, "name": ""}, "r2")        # all or nothing
        self.assertEqual(s.cfg("r2")["rotate_deg"], before)
        s.update({"name": "  Hall  "}, "r2")
        self.assertEqual(s.cfg("r2")["name"], "Hall")
        s.reset("r2")
        self.assertEqual(s.cfg("r2")["name"], "Hall")            # names survive a reset


class RecorderTests(unittest.TestCase):
    def test_migrates_old_table_and_keys_by_radar(self):
        p = os.path.join(TMP, "old.db")
        db = sqlite3.connect(p)
        db.execute("CREATE TABLE frames (t REAL PRIMARY KEY, d TEXT NOT NULL)")
        rows = [(1000.0 + i * 0.1, "[[1,10,20,1,1]]") for i in range(500)]
        db.executemany("INSERT INTO frames VALUES (?, ?)", rows)
        db.commit(); db.close()
        rec = recorder.Recorder(p, threading.Event())
        self.assertTrue(rec.ok)
        with sqlite3.connect(p) as db:
            self.assertEqual(db.execute("SELECT COUNT(*), MIN(r), MAX(r) FROM frames").fetchone(), (500, 1, 1))
            self.assertEqual([r[1] for r in db.execute("PRAGMA table_info(frames)")], ["t", "r", "d"])
        self.assertEqual(len(rec.frames_json(1000, 1100, 1)), len(rec.frames_json(1000, 1100, "r1")))
        self.assertEqual(rec.frames_json(1000, 1100, 2), "[]")
        recorder.Recorder(p, threading.Event())                   # second start: no-op

    def test_two_radars_same_timestamp(self):
        rec = recorder.Recorder(os.path.join(TMP, "two.db"), threading.Event())
        now = time.time()
        tgt = [{"id": 1, "x": 1, "y": 2, "v": 3, "zone": True, "held": False}]
        for rid in ("r1", "r2", "r3"):
            rec.add({"t": now, "radar": rid, "targets": tgt, "sim": False})
        rec.flush()
        with sqlite3.connect(rec.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM frames").fetchone()[0], 3)
        for rid in ("r1", "r2", "r3"):
            ev = rec.events(now + 1, radar=rid)
            self.assertEqual(len(ev), 1)
        self.assertEqual(rec.events(now + 1, radar="r2")[0][3], 1)

    def test_simulated_and_held_frames_not_recorded(self):
        rec = recorder.Recorder(os.path.join(TMP, "sim.db"), threading.Event())
        rec.add({"t": time.time(), "radar": "r2", "targets": [{"id": 1, "x": 1, "y": 2, "v": 3, "zone": True, "held": False}], "sim": True})
        rec.add({"t": time.time(), "radar": "r2", "targets": [{"id": 1, "x": 1, "y": 2, "v": 3, "zone": True, "held": True}], "sim": False})
        self.assertEqual(rec.pending, [])


if __name__ == "__main__":
    unittest.main()
