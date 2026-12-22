import json
import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "pi"))
import recorder  # noqa: E402

NOW = 1_700_000_000.0


def target(held=False, zone=True):
    return {"id": 1, "x": 100, "y": 2000, "v": 5, "zone": zone, "held": held}


def frame(t, targets, sim=False):
    return {"t": t, "targets": targets, "sim": sim}


@pytest.fixture
def rec(tmp_path):
    return recorder.Recorder(str(tmp_path / "r.db"), threading.Event())


def test_records_only_frames_with_a_live_target(rec):
    rec.add(frame(NOW, []))
    rec.add(frame(NOW + 1, [target(held=True)]))
    rec.add(frame(NOW + 2, [target()]))
    rec.flush()
    assert json.loads(rec.frames_json(NOW - 1, NOW + 10)) == [[NOW + 2, [[1, 100, 2000, 5, 1]]]]


def test_simulated_frames_are_never_recorded(rec):
    rec.add(frame(NOW, [target()], sim=True))
    rec.flush()
    assert rec.frames_json(NOW - 1, NOW + 1) == "[]"


def test_frame_rate_is_limited(rec):
    for i in range(20):                              # 20 frames in 1 s -> about 10 kept
        rec.add(frame(NOW + i * 0.05, [target()]))
    rec.flush()
    kept = len(json.loads(rec.frames_json(NOW - 1, NOW + 2)))
    assert 9 <= kept <= 11


def test_events_split_on_a_long_pause(rec, monkeypatch):
    for t in (NOW, NOW + 1, NOW + 2, NOW + 60, NOW + 61):
        rec.add(frame(t, [target()]))
    rec.flush()
    monkeypatch.setattr(rec, "_events", (-1e9, []))
    assert rec.events(now=NOW + 100) == [[NOW, NOW + 2, 3, 1], [NOW + 60, NOW + 61, 2, 1]]


def test_event_reports_the_most_targets_seen_at_once(rec, monkeypatch):
    two = [target(), dict(target(), id=2)]
    for t, ts in ((NOW, [target()]), (NOW + 1, two), (NOW + 2, [target()])):
        rec.add(frame(t, ts))
    rec.flush()
    monkeypatch.setattr(rec, "_events", (-1e9, []))
    assert rec.events(now=NOW + 10) == [[NOW, NOW + 2, 3, 2]]


def test_prune_drops_only_rows_older_than_24h(rec):
    rec.add(frame(NOW, [target()]))
    rec.add(frame(NOW + recorder.KEEP_S - 10, [target()]))
    rec.flush()
    rec.prune(now=NOW + recorder.KEEP_S + 5)
    assert [f[0] for f in json.loads(rec.frames_json(NOW - 1, NOW + recorder.KEEP_S))] == [NOW + recorder.KEEP_S - 10]


def test_window_is_half_open_and_ordered(rec):
    for t in (NOW + 3, NOW, NOW + 1):
        rec.add(frame(t, [target()]))
    rec.flush()
    assert [f[0] for f in json.loads(rec.frames_json(NOW, NOW + 3))] == [NOW, NOW + 1]


def test_unwritable_database_turns_recording_off(tmp_path):
    rec = recorder.Recorder(str(tmp_path / "no" / "such" / "dir" / "r.db"), threading.Event())
    assert not rec.ok
    rec.add(frame(NOW, [target()]))                  # must not raise
    assert rec.pending == []
