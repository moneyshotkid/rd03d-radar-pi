"""Tests for the phantom-target filter. Run with the other tests: python3 -m unittest discover -s tests"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import phantom                         # noqa: E402
import radar_server as S               # noqa: E402


def frame(t, targets, radar="r1"):
    return {"t": t, "radar": radar, "sim": False,
            "targets": [{"id": i, "x": x, "y": y, "v": v, "held": h} for i, x, y, v, h in targets]}


def run(flt, cfg, start, seconds, target, step=0.1, radar="r1"):
    last = None
    n = int(round(seconds / step))
    for k in range(n):
        last = flt.update(frame(start + k * step, [target], radar), cfg)
    return last


class Phantom(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(phantom.DEFAULTS)
        self.flt = phantom.PhantomFilter()

    def test_still_zero_speed_becomes_phantom_after_still_s(self):
        fr = run(self.flt, self.cfg, 1000.0, 119.0, (1, 2900, 4000, 0, False))
        self.assertFalse(fr["targets"][0]["phantom"])
        fr = run(self.flt, self.cfg, 1119.0, 3.0, (1, 2900, 4000, 0, False))
        self.assertTrue(fr["targets"][0]["phantom"])

    def test_moving_target_never_phantom(self):
        t = 1000.0
        for k in range(3000):
            fr = self.flt.update(frame(t + k * 0.1, [(1, 500 + k * 5, 2000, 30, False)]), self.cfg)
            self.assertFalse(fr["targets"][0]["phantom"])

    def test_still_but_nonzero_speed_is_not_phantom(self):
        fr = run(self.flt, self.cfg, 1000.0, 300.0, (1, 100, 1000, 17, False))
        self.assertFalse(fr["targets"][0]["phantom"])

    def test_small_jitter_inside_radius_counts_as_still(self):
        t = 1000.0
        for k in range(1500):
            x = 1000 + (20 if k % 2 else -20)
            fr = self.flt.update(frame(t + k * 0.1, [(1, x, 3000, 0, False)]), self.cfg)
        self.assertTrue(fr["targets"][0]["phantom"])

    def test_unflags_when_it_moves(self):
        run(self.flt, self.cfg, 1000.0, 130.0, (1, 2900, 4000, 0, False))
        fr = self.flt.update(frame(1130.0, [(1, 3100, 3800, 0, False)]), self.cfg)
        self.assertFalse(fr["targets"][0]["phantom"])
        fr = run(self.flt, self.cfg, 1130.1, 130.0, (1, 2900, 4000, 0, False))
        fr = self.flt.update(frame(1260.2, [(1, 2900, 4000, -34, False)]), self.cfg)
        self.assertFalse(fr["targets"][0]["phantom"])

    def test_gap_starts_a_new_track(self):
        run(self.flt, self.cfg, 1000.0, 130.0, (1, 2900, 4000, 0, False))
        fr = self.flt.update(frame(1135.0, [(1, 2900, 4000, 0, False)]), self.cfg)   # 5 s empty
        self.assertFalse(fr["targets"][0]["phantom"])

    def test_known_spot_is_flagged_sooner(self):
        run(self.flt, self.cfg, 1000.0, 130.0, (1, 2900, 4000, 0, False))
        self.flt.update(frame(1130.0, [], ), self.cfg)
        # comes back at the same spot 10 s later
        fr = run(self.flt, self.cfg, 1140.0, 80.0, (1, 2950, 3980, 0, False))
        self.assertFalse(fr["targets"][0]["phantom"])
        fr = run(self.flt, self.cfg, 1220.0, 12.0, (1, 2950, 3980, 0, False))
        self.assertTrue(fr["targets"][0]["phantom"])

    def test_disabled_filter_never_flags(self):
        cfg = dict(self.cfg, phantom_filter=False)
        fr = run(self.flt, cfg, 1000.0, 300.0, (1, 2900, 4000, 0, False))
        self.assertFalse(fr["targets"][0]["phantom"])

    def test_radars_are_independent(self):
        run(self.flt, self.cfg, 1000.0, 130.0, (1, 2900, 4000, 0, False), radar="r1")
        fr = self.flt.update(frame(1130.0, [(1, 2900, 4000, 0, False)], "r2"), self.cfg)
        self.assertFalse(fr["targets"][0]["phantom"])

    def test_recording_copy_drops_phantom_but_live_frame_keeps_it_tagged(self):
        live = None
        for k in range(1300):
            live = frame(1000.0 + k * 0.1, [(1, 2900, 4000, 0, False), (2, 100 + k * 3, 1500, 20, False)])
            rec = S.mark_phantoms(live)
        self.assertTrue(live["targets"][0]["phantom"])
        self.assertFalse(live["targets"][1]["phantom"])
        self.assertEqual([t["id"] for t in rec["targets"]], [2])
        self.assertEqual(len(live["targets"]), 2)


if __name__ == "__main__":
    unittest.main()

