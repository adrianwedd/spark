"""Unit tests for pxh.wander (extracted from bin/px-wander heredoc)."""
import datetime as dt
import inspect
import json
import re
import time
from pathlib import Path
from pxh import wander

# NOTE: wander.PROJECT_ROOT is computed at import time from a fallback
# (Path(__file__).resolve().parent.parent) that resolves to src/, not the
# repo root, whenever the PROJECT_ROOT env var isn't already set in the
# process — which is exactly the case for a bare `python -m pytest` (only
# subprocess envs get PROJECT_ROOT via the isolated_project fixture). That's
# a pre-existing bug unrelated to this task (bin/px-env always sets the env
# var in real usage, so it's never hit outside tests) — use our own
# known-good repo root for subprocess cwd instead of relying on the module
# attribute.
PROJECT_ROOT = Path(__file__).resolve().parent.parent


class FakePx:
    """Minimal picarx stand-in. Scripted grayscale; records calls."""
    def __init__(self, grayscale=None):
        self._gs = list(grayscale or [])
        self.cliff_reference = [500.0, 500.0, 500.0]
        self.calls = []
    def get_grayscale_data(self):
        if not self._gs:
            raise OSError("I2C read failed")
        v = self._gs.pop(0)
        if v is None:
            raise OSError("I2C read failed")
        return list(v)
    def set_cliff_reference(self, value):
        self.cliff_reference = list(value)
    def get_cliff_status(self, gm):  # mirrors picarx.py:240 semantics
        return any(gm[i] <= self.cliff_reference[i] for i in range(3))
    def stop(self): self.calls.append("stop")
    def forward(self, s): self.calls.append(("forward", s))
    def backward(self, s): self.calls.append(("backward", s))
    def set_dir_servo_angle(self, a): self.calls.append(("dir", a))
    def set_cam_pan_angle(self, a): self.calls.append(("pan", a))
    def get_distance(self): return 100.0


def test_wander_module_importable_without_picarx():
    assert callable(wander.main)


# The robot_hat ADC returns a fixed power-on latch for ~0.75s after Picarx() is
# constructed. Observed on this hardware as [2571, 3085, 3599] — an exact
# arithmetic progression (gaps of 514, 514), which three independent physical
# sensors never produce. Tests use the real observed values deliberately.
ADC_LATCH = [2571.0, 3085.0, 3599.0]
REAL_FLOOR = [245.0, 493.0, 473.0]


def test_wait_for_grayscale_returns_first_live_reading():
    """The power-on latch is discarded; the first CHANGED reading is returned."""
    px = FakePx(grayscale=[ADC_LATCH] * 4 + [REAL_FLOOR] * 5)
    assert wander.wait_for_grayscale(px, settle_s=1.0, poll_s=0.0) == REAL_FLOOR


def test_wait_for_grayscale_stuck_adc_fails_closed():
    """An ADC that never updates yields None — callers must refuse to move."""
    px = FakePx(grayscale=[ADC_LATCH] * 500)
    assert wander.wait_for_grayscale(px, settle_s=0.2, poll_s=0.0) is None


def test_wait_for_grayscale_unreadable_sensor_fails_closed():
    px = FakePx(grayscale=[None] * 500)
    assert wander.wait_for_grayscale(px, settle_s=0.2, poll_s=0.0) is None


def test_wait_for_grayscale_failed_baseline_does_not_accept_the_latch():
    """Regression: if the BASELINE read fails, the next successful read is the
    latch — and with nothing to compare it against it was returned as live.
    An I2C error is most likely right after Picarx(), i.e. precisely when the
    latch is up, so this is the reachable path to a fabricated 'live' reading.

    Two Nones, not one: safe_grayscale(retries=1) absorbs a single OSError and
    returns the following reading, so only a both-attempts failure yields the
    None baseline this regression needs."""
    px = FakePx(grayscale=[None, None] + [ADC_LATCH] * 500)
    assert wander.wait_for_grayscale(px, settle_s=0.2, poll_s=0.0) is None


def test_wait_for_grayscale_rejects_a_partially_latched_reading():
    """Regression (measured 2026-08-06): the latch clears PER CHANNEL, not all
    at once. px-guard-probe caught a live idle read of [2571, 544, 385] — ch0
    still sitting on its exact latch value while ch1/ch2 had gone live, and a
    motionless re-read seconds later put ch0 at 320.

    'Differs from the baseline' was satisfied by that mixed reading, so
    calibration persisted a floor_ref with a latched channel in it — inflated
    ~6x on that channel, and the cliff threshold inflated with it. That is the
    guard tripping on legal floor: every calibration this session landed on a
    different ch0 (411/436/485/664) on one unchanged kitchen floor, according
    to how many channels were still latched when it sampled.

    Every channel must be observed to change before a reading is trusted."""
    partial = [ADC_LATCH[0], 544.0, 385.0]
    px = FakePx(grayscale=[ADC_LATCH] * 2 + [partial] * 3 + [REAL_FLOOR] * 5)
    assert wander.wait_for_grayscale(px, settle_s=1.0, poll_s=0.0) == REAL_FLOOR


def test_wait_for_grayscale_accepts_a_fully_live_reading_that_drifts():
    """The all-channels rule must not deadlock on a baseline that is already
    partially live. A channel that has gone live still moves with sensor noise
    read to read (measured: 411 -> 436 motionless), so it registers its change
    and the reading is returned rather than timing out into fail-closed."""
    px = FakePx(grayscale=[[2571.0, 544.0, 385.0], [2571.0, 531.0, 402.0],
                           [318.0, 529.0, 371.0]] + [REAL_FLOOR] * 5)
    assert wander.wait_for_grayscale(px, settle_s=1.0, poll_s=0.0) == [318.0, 529.0, 371.0]


def test_wait_for_grayscale_failed_baseline_still_returns_a_real_change():
    """The rebaselining must not cost us a genuine reading: once a real floor
    value appears after the latch, it is still returned."""
    px = FakePx(grayscale=[None, None] + [ADC_LATCH] * 3 + [REAL_FLOOR] * 5)
    assert wander.wait_for_grayscale(px, settle_s=1.0, poll_s=0.0) == REAL_FLOOR


def test_calibrate_cliff_writes_reference(tmp_path):
    # Must survive the latch: calibration reference comes from the live reading,
    # never from the power-on latch that precedes it.
    px = FakePx(grayscale=[ADC_LATCH] * 2 + [[1000.0, 1100.0, 900.0]] * 3)
    cal = wander.calibrate_cliff(px, tmp_path, settle_s=1.0, poll_s=0.0)
    assert cal["floor_ref"] == [1000.0, 1100.0, 900.0]
    assert cal["cliff_ref"] == [650.0, 715.0, 585.0]
    on_disk = json.loads((tmp_path / "wander_calibration.json").read_text())
    assert on_disk == cal


def test_calibrate_cliff_accumulate_keeps_per_channel_minimum(tmp_path):
    """Calibrating a second, darker spot must lower the threshold, not replace it.

    A floorboard gap reads ~100 on a floor whose boards read ~950 (measured
    2026-08-06). Whichever spot was calibrated last would otherwise decide, and
    a board-derived threshold rejects a gap as a drop.
    """
    bright = FakePx(grayscale=[ADC_LATCH] * 2 + [[1000.0, 1100.0, 900.0]] * 3)
    wander.calibrate_cliff(bright, tmp_path, settle_s=1.0, poll_s=0.0)

    dark = FakePx(grayscale=[ADC_LATCH] * 2 + [[200.0, 1500.0, 400.0]] * 3)
    cal = wander.calibrate_cliff(dark, tmp_path, settle_s=1.0, poll_s=0.0,
                                 accumulate=True)
    # per channel: min(1000,200)=200, min(1100,1500)=1100, min(900,400)=400
    assert cal["floor_ref"] == [200.0, 1100.0, 400.0]
    assert cal["cliff_ref"] == [130.0, 715.0, 260.0]
    assert len(cal["spots"]) == 2


def test_calibrate_cliff_without_accumulate_replaces(tmp_path):
    """The default stays destructive — accumulating by accident would silently
    lower the guard on a floor the operator meant to re-reference."""
    first = FakePx(grayscale=[ADC_LATCH] * 2 + [[200.0, 300.0, 400.0]] * 3)
    wander.calibrate_cliff(first, tmp_path, settle_s=1.0, poll_s=0.0)
    second = FakePx(grayscale=[ADC_LATCH] * 2 + [[1000.0, 1100.0, 900.0]] * 3)
    cal = wander.calibrate_cliff(second, tmp_path, settle_s=1.0, poll_s=0.0)
    assert cal["floor_ref"] == [1000.0, 1100.0, 900.0]


def test_calibrate_cliff_accumulate_without_prior_starts_fresh(tmp_path):
    """No stored calibration (or a corrupt one) must not block the first spot."""
    (tmp_path / "wander_calibration.json").write_text("{ not json")
    px = FakePx(grayscale=[ADC_LATCH] * 2 + [[500.0, 600.0, 700.0]] * 3)
    cal = wander.calibrate_cliff(px, tmp_path, settle_s=1.0, poll_s=0.0,
                                 accumulate=True)
    assert cal["floor_ref"] == [500.0, 600.0, 700.0]


def test_calibrate_cliff_refuses_to_persist_the_adc_latch(tmp_path):
    """Regression: calibrating on the latch stores a reference ~5x too high,
    which grounds the robot — or, with a plausible floor, silently defeats the
    guard. Refuse to write anything rather than persist fabricated data."""
    import pytest
    px = FakePx(grayscale=[ADC_LATCH] * 500)
    with pytest.raises(RuntimeError):
        wander.calibrate_cliff(px, tmp_path, settle_s=0.2, poll_s=0.0)
    assert not (tmp_path / "wander_calibration.json").exists()
    assert list(tmp_path.glob("*.tmp")) == []


def test_calibrate_cliff_read_failure_raises(tmp_path):
    import pytest
    with pytest.raises(RuntimeError):
        wander.calibrate_cliff(FakePx(grayscale=[None, None]), tmp_path,
                               settle_s=0.2, poll_s=0.0)


def test_calibrate_cliff_write_failure_cleans_up_tmp(tmp_path, monkeypatch):
    import pytest

    def _raise_replace(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(wander.os, "replace", _raise_replace)
    px = FakePx(grayscale=[ADC_LATCH] * 2 + [[1000.0, 1100.0, 900.0]] * 3)
    with pytest.raises(OSError):
        wander.calibrate_cliff(px, tmp_path, settle_s=1.0, poll_s=0.0)
    assert list(tmp_path.glob("*.tmp")) == []
    assert not (tmp_path / "wander_calibration.json").exists()


def test_load_calibration_missing_or_corrupt_is_none(tmp_path):
    assert wander.load_cliff_calibration(tmp_path) is None
    (tmp_path / "wander_calibration.json").write_text("{nope")
    assert wander.load_cliff_calibration(tmp_path) is None


def test_load_calibration_rejects_nan_and_nonpositive(tmp_path):
    """Python's json parser accepts NaN, and every `reading <= nan` is False —
    a NaN cliff_ref would load fine and silently disarm CliffGuard (fail-open).
    Same for a non-numeric or non-positive reference."""
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    p = tmp_path / "wander_calibration.json"
    for bad_ref in ('[NaN, NaN, NaN]', '[Infinity, 650, 650]',
                    '["650", "650", "650"]', '[0, 650, 650]', '[-1, 650, 650]',
                    '[true, true, true]'):
        p.write_text('{"floor_ref": [1000, 1000, 1000], "cliff_ref": %s, "ts": "%s"}'
                     % (bad_ref, now))
        assert wander.load_cliff_calibration(tmp_path) is None, bad_ref


def test_load_calibration_stale_warns_but_loads(tmp_path, monkeypatch):
    old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=45)).isoformat()
    (tmp_path / "wander_calibration.json").write_text(json.dumps(
        {"floor_ref": [1000, 1000, 1000], "cliff_ref": [650, 650, 650], "ts": old}))
    warnings = []
    monkeypatch.setattr(wander, "log", lambda m: warnings.append(m))
    cal = wander.load_cliff_calibration(tmp_path)
    assert cal is not None
    assert any("stale" in w.lower() for w in warnings)


def _guard():
    return wander.CliffGuard([650.0, 650.0, 650.0])


def test_cliff_guard_detects_drop():
    px = FakePx(grayscale=[[1000, 640, 1000]])   # center ≤ ref → cliff
    assert _guard().check(px) == "cliff"


def test_cliff_guard_clear():
    px = FakePx(grayscale=[[1000, 1000, 1000]])
    assert _guard().check(px) == "clear"


def test_cliff_guard_read_failure_is_fail_closed():
    px = FakePx(grayscale=[None] * 6)            # every sample's retries exhausted
    assert _guard().check(px) == "fail"


def test_cliff_guard_median_ignores_transient_motor_spike():
    """Motor load couples transient spikes into the grayscale ADC (measured
    2026-08-06: idle 346–364 per channel, but single in-motion samples as low
    as 135/222/186 vs floor_ref 340/632/440). A single-sample guard tripped on
    the first drive slice of every live wander — steps_driven was always 0.
    The median over GUARD_SAMPLES reads must ride out a one-sample spike."""
    px = FakePx(grayscale=[[1000]*3, [135, 222, 186], [1000]*3])
    assert _guard().check(px) == "clear"


def test_cliff_guard_median_trips_on_persistent_drop():
    """A genuine cliff holds the sensor low across every sample — the median
    must still trip. This is the counterweight to the spike-rejection test."""
    px = FakePx(grayscale=[[600]*3] * wander.GUARD_SAMPLES)
    assert _guard().check(px) == "cliff"


def test_cliff_guard_partial_samples_still_sense():
    """If only one of the GUARD_SAMPLES reads succeeds, that read decides —
    intermittent I2C failures must not blind the guard into 'fail' spam, nor
    may they mask a real low reading."""
    px = FakePx(grayscale=[[600]*3])             # samples 2 and 3 fail
    assert _guard().check(px) == "cliff"


def test_guarded_forward_stops_and_reverses_on_cliff(monkeypatch):
    monkeypatch.setattr(wander.time, "sleep", lambda s: None)
    # Cliff persists through the confirm reads AND the whole creep budget —
    # scripted explicitly rather than by running the reads out, so the test
    # exercises a held-low sensor and not an exhausted one.
    px = FakePx(grayscale=[[1000]*3]*3
                + [[600]*3] * (wander.GUARD_SAMPLES
                               * (wander.GUARD_CONFIRM_READS
                                  + wander.CREEP_MAX_PULSES + 1)))
    px._dist = iter([50.0, 60.0])                # before/after reverse: moved
    px.get_distance = lambda: next(px._dist, 60.0)
    guard = _guard()
    r = wander.guarded_forward(px, guard, speed=30, duration_s=0.5)
    assert r == "edge"
    assert guard.edge_events == 1
    assert "stop" in px.calls
    assert ("backward", wander.REVERSE_SPEED) in px.calls


def test_read_sonar_retries_echo_timeout(monkeypatch):
    """A negative distance is an echo timeout, routine on angled/soft surfaces.

    Run 9 (2026-08-06) aborted a healthy wander because three of them landed
    back-to-back inside one second and hit SENSOR_FAIL_ABORT_COUNT.
    """
    monkeypatch.setattr(wander.time, "sleep", lambda s: None)
    px = FakePx()
    seq = iter([-1.0, -1.0, 42.0])
    px.get_distance = lambda: next(seq)
    assert wander._read_sonar(px) == 42.0


def test_read_sonar_gives_up_on_a_dead_sensor(monkeypatch):
    """Retrying must not paper over a sensor that is genuinely gone — a streak
    of these is what SENSOR_FAIL_ABORT_COUNT exists to catch."""
    monkeypatch.setattr(wander.time, "sleep", lambda s: None)
    px = FakePx()
    px.get_distance = lambda: -1.0
    assert wander._read_sonar(px) is None

    def _boom():
        raise OSError("I2C read failed")
    px.get_distance = _boom
    assert wander._read_sonar(px) is None


def test_guarded_forward_single_low_confirm_is_not_enough(monkeypatch):
    """One low stationary read does not confirm a cliff — it must persist.

    Live run 8 (2026-08-06) aborted on a stationary confirm of 257/79/79 taken
    on floor that read 718/540 in motion moments earlier and measured 400-900
    on the probe minutes later. A settle-ladder sweep (px-guard-probe, 36
    post-stop reads from 0s to 1.6s) found the dips scattered across every
    rung, ~3% of reads, rather than concentrated at short delays: waiting
    longer does not make a single read trustworthy, so the guard requires the
    low reading to repeat instead.
    """
    monkeypatch.setattr(wander.time, "sleep", lambda s: None)
    # in-motion trip, one low confirm, then clear for the rest
    px = FakePx(grayscale=[[1000]*3]*3 + [[600]*3]*3 + [[1000]*3]*100)
    guard = _guard()
    assert wander.guarded_forward(px, guard, speed=30, duration_s=0.5) == "ok"
    assert guard.edge_events == 0
    assert ("backward", wander.REVERSE_SPEED) not in px.calls


def test_guarded_forward_persistent_low_still_trips(monkeypatch):
    """A real cliff holds the sensor low across every confirm read — the
    persistence requirement must not disarm the guard it protects."""
    monkeypatch.setattr(wander.time, "sleep", lambda s: None)
    px = FakePx(grayscale=[[600]*3] * (wander.GUARD_SAMPLES
                                       * (1 + wander.GUARD_CONFIRM_READS
                                          + wander.CREEP_MAX_PULSES) + 20))
    px._dist = iter([50.0, 60.0])
    px.get_distance = lambda: next(px._dist, 60.0)
    guard = _guard()
    assert wander.guarded_forward(px, guard, speed=30, duration_s=0.5) == "edge"
    assert guard.edge_events >= 1


def test_bounded_reverse_stall_detection(monkeypatch):
    monkeypatch.setattr(wander.time, "sleep", lambda s: None)
    px = FakePx(grayscale=[[1000]*3]*5)
    px._dist = iter([50.0, 50.5])                # clearance didn't grow → stall
    px.get_distance = lambda: next(px._dist, 50.5)
    assert wander.bounded_reverse(px) is True


def test_guarded_forward_cliff_plus_stall_counts_two_events(monkeypatch):
    """Cornered case: cliff trip AND stalled escape → 2 edge events, which at
    EDGE_ABORT_COUNT=2 aborts the wander on the spot. That instant abort is
    INTENTIONAL — this test pins it so a refactor can't silently change it."""
    monkeypatch.setattr(wander.time, "sleep", lambda s: None)
    # first check + every confirm read + every creep pulse trips: GUARD_SAMPLES
    # per check, and the trip only stands when the low reading persists across
    # all of them. The creep pulses are what make this a cliff rather than a
    # board gap — a void with a far side would be crossed, not reversed from.
    px = FakePx(grayscale=[[600]*3] * (wander.GUARD_SAMPLES
                                       * (1 + wander.GUARD_CONFIRM_READS
                                          + wander.CREEP_MAX_PULSES))
                + [[1000]*3]*20)
    px._dist = iter([50.0, 50.5])                # clearance didn't grow → stall
    px.get_distance = lambda: next(px._dist, 50.5)
    guard = _guard()
    assert wander.guarded_forward(px, guard, speed=30, duration_s=0.5) == "edge"
    assert guard.edge_events == 2
    assert guard.edge_events >= wander.EDGE_ABORT_COUNT
    # The guard is checked BEFORE the first slice, so a wander that starts
    # already at the desk edge never takes a drive slice. It does now take up
    # to CREEP_MAX_PULSES creep pulses deciding whether the void has a far
    # side — a deliberate weakening of the old "never moves at all" invariant,
    # bounded so the tyre still cannot reach the edge (see
    # test_creep_budget_cannot_reach_the_tyre_contact_patch). Nothing may move
    # it at drive speed, and nothing may creep it past the budget.
    forwards = [c for c in px.calls if isinstance(c, tuple) and c[0] == "forward"]
    assert all(c[1] == wander.CREEP_SPEED for c in forwards), (
        "a wander starting at a cliff must never take a full drive slice")
    assert len(forwards) <= wander.CREEP_MAX_PULSES


def test_guarded_forward_noise_trip_confirms_stationary_and_continues(monkeypatch):
    """An in-motion trip whose stationary re-read is clear is motor noise, not
    a cliff (measured 2026-08-06 at FORWARD_SPEED=30: 16 of 56 in-motion
    median-of-3 checks tripped, while every read after px.stop() sat at floor
    level). The guard must stop, confirm stationary, and resume — not charge
    an edge event or abort the wander."""
    monkeypatch.setattr(wander.time, "sleep", lambda s: None)
    px = FakePx(grayscale=[[1000]*3]*3 + [[600]*3]*3 + [[1000]*3]*100)
    guard = _guard()
    assert wander.guarded_forward(px, guard, speed=30, duration_s=0.5) == "ok"
    assert guard.edge_events == 0
    assert ("backward", wander.REVERSE_SPEED) not in px.calls
    # it stopped for the confirm, then resumed driving
    first_stop = px.calls.index("stop")
    assert any(isinstance(c, tuple) and c[0] == "forward"
               for c in px.calls[first_stop:])


def test_probe_turn_picks_clearer_side(monkeypatch):
    monkeypatch.setattr(wander.time, "sleep", lambda s: None)
    px = FakePx(grayscale=[[1000]*3]*200)
    # left probe reads 20cm (blocked), arc-back ok, right probe reads 90cm → commit right
    px._dist = iter([20.0, 40.0, 55.0, 90.0])
    px.get_distance = lambda: next(px._dist, 90.0)
    side, clearance = wander.probe_turn(px, _guard(), prefer="left")
    assert side == "right" and clearance == 90.0
    assert ("dir", 30) in px.calls and ("dir", -30) in px.calls


def test_probe_turn_edge_aborts_probe(monkeypatch):
    monkeypatch.setattr(wander.time, "sleep", lambda s: None)
    px = FakePx(grayscale=[[600]*3] * 9)     # cliff on first probe creep
    px._dist = iter([50.0, 55.0])
    px.get_distance = lambda: next(px._dist, 55.0)
    guard = _guard()
    side, _ = wander.probe_turn(px, guard, prefer="left")
    assert side == "edge"
    assert guard.edge_events >= 1


def test_probe_turn_first_side_commit_rearcs(monkeypatch):
    """Both probes < CLEAR_CM, first side best: the chassis must END on the
    first side's arc, not stranded at the end of the second probe arc."""
    monkeypatch.setattr(wander.time, "sleep", lambda s: None)
    px = FakePx(grayscale=[[1000]*3]*200)
    # left probe 40cm (best), arc-back 50→55, right probe 20cm,
    # arc-back 50→55, then re-commit left (guarded creep, no sonar read)
    px._dist = iter([40.0, 50.0, 55.0, 20.0, 50.0, 55.0])
    px.get_distance = lambda: next(px._dist, 55.0)
    side, clearance = wander.probe_turn(px, _guard(), prefer="left")
    assert side == "left" and clearance == 40.0
    # last non-zero steer is the LEFT re-commit, not the right probe
    steers = [c for c in px.calls if c[0] == "dir" and c[1] != 0]
    assert steers[-1] == ("dir", -30)


def test_probe_turn_arc_back_reverses_with_same_steer(monkeypatch):
    """Retracing an arc in reverse requires the SAME steer angle (bicycle
    model: heading rate = v/L*tan(steer); negating v alone undoes the
    rotation). The old mirrored-steer recovery doubled the heading change,
    leaving probe labels pointing at the wrong real-world direction."""
    monkeypatch.setattr(wander.time, "sleep", lambda s: None)
    px = FakePx(grayscale=[[1000]*3]*200)
    # left probe 20cm, arc-back 40->55 (moved), right probe 90cm -> commit right
    px._dist = iter([20.0, 40.0, 55.0, 90.0])
    px.get_distance = lambda: next(px._dist, 90.0)
    wander.probe_turn(px, _guard(), prefer="left")
    bk = px.calls.index(("backward", wander.REVERSE_SPEED))
    steers_before_reverse = [c for c in px.calls[:bk]
                             if isinstance(c, tuple) and c[0] == "dir" and c[1] != 0]
    # the left probe steered -30; the arc-back must ALSO be -30, not +30
    assert steers_before_reverse[-1] == ("dir", -30)


def test_sweep_helpers_are_gone():
    for name in ("sweep_distances", "_sweep_sonar", "read_dist", "_heading_label", "best_direction"):
        assert not hasattr(wander, name)


def test_explore_step_forward_when_clear(monkeypatch):
    monkeypatch.setattr(wander.time, "sleep", lambda s: None)
    px = FakePx(grayscale=[[1000]*3]*100)
    px.get_distance = lambda: 120.0
    state = {"forced_turn": None, "stuck_count": 0, "sensor_fail_streak": 0,
             "steps_completed": 1, "explore_id": "e-test"}
    entry = wander.run_explore_step(px, _guard(), state)
    assert entry["action"] == "forward"
    assert entry["sonar_cm"] == 120.0
    assert "heading_estimate" not in entry


def test_explore_step_probes_when_blocked(monkeypatch):
    monkeypatch.setattr(wander.time, "sleep", lambda s: None)
    px = FakePx(grayscale=[[1000]*3]*200)
    px._dist = iter([15.0, 80.0])            # blocked ahead; left probe clear
    px.get_distance = lambda: next(px._dist, 80.0)
    state = {"forced_turn": None, "stuck_count": 0, "sensor_fail_streak": 0,
             "steps_completed": 1, "explore_id": "e-test"}
    entry = wander.run_explore_step(px, _guard(), state)
    assert entry["action"] == "turned_left"
    assert state["stuck_count"] == 0


def test_append_jsonl_capped_trims(tmp_path):
    p = tmp_path / "observations.jsonl"
    for batch in range(3):
        wander.append_jsonl_capped(p, [{"n": batch * 10 + i} for i in range(10)], cap=15)
    lines = [json.loads(l) for l in p.read_text().strip().splitlines()]
    assert len(lines) == 15
    assert lines[-1] == {"n": 29}


def test_observation_goes_to_observations_file(tmp_path, monkeypatch):
    monkeypatch.setattr(wander, "STATE_DIR", tmp_path)
    wander._write_observation({"type": "observation", "landmark": "a red chair"})
    assert (tmp_path / "observations.jsonl").exists()
    assert not (tmp_path / "exploration.jsonl").exists()


def test_explore_live_requires_calibration(isolated_project):
    """Live explore (bypass-sudo, no calibration file) is blocked, rc 2."""
    from pxh.state import default_state
    state = default_state()
    state["confirm_motion_allowed"] = True
    state["roaming_allowed"] = True
    isolated_project["session_path"].write_text(json.dumps(state))
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "0"
    import subprocess
    r = subprocess.run(["bin/px-wander", "--mode", "explore", "--duration", "30"],
                       capture_output=True, text=True, env=env, cwd=str(PROJECT_ROOT))
    payload = json.loads(r.stdout.strip().splitlines()[-1])
    assert payload["status"] == "blocked"
    assert "calibrat" in payload["reason"]


# Surplus the outer wander timeout keeps over describe-scene's worst case, so a
# slow-but-succeeding vision call is never killed mid-run (which would waste the
# Claude spend and leave wander with no observation).
MIN_DESCRIBE_SCENE_SLACK_S = 25


def test_describe_scene_timeout_has_margin_over_describe_scene():
    """The outer wander timeout must outlive tool-describe-scene's whole run:
    Claude call + photo capture (incl. an 8s stream pause) + bounded speech.
    Pin the RELATIONSHIP against the tool's actual constant, not a literal —
    a literal check stays green when someone raises DESCRIBE_TIMEOUT_S.

    A bare floor is not enough either. Raising DESCRIBE_TIMEOUT_S eats the margin
    without ever tripping the assertion, so the test stays green right up to
    the moment there is nothing left — which is the failure it exists to catch.
    Pin the surplus, so spending it has to be a deliberate edit here."""
    from pxh import vision

    src = (PROJECT_ROOT / "bin" / "tool-describe-scene").read_text(encoding="utf-8")
    describe_timeout = vision.DESCRIBE_TIMEOUT_S
    # 60s voice bound + ~20s photo/stream headroom
    inner_worst_case = describe_timeout + 80
    assert wander.DESCRIBE_SCENE_TIMEOUT >= inner_worst_case
    assert wander.DESCRIBE_SCENE_TIMEOUT - inner_worst_case >= MIN_DESCRIBE_SCENE_SLACK_S, (
        f"only {wander.DESCRIBE_SCENE_TIMEOUT - inner_worst_case}s of slack left over "
        f"tool-describe-scene's worst case ({inner_worst_case}s); raise "
        f"wander.DESCRIBE_SCENE_TIMEOUT alongside vision.DESCRIBE_TIMEOUT_S"
    )
    # and the tool's voice call must itself be bounded, at the 60s counted above
    # for wander, which keeps out of the longer Nest allowance by opting out.
    assert re.search(r"speech_timeout = \d+ if routed_to_nest else 60\b", src)
    assert re.search(r"env=env, timeout=speech_timeout\)", src), (
        "tool-voice call in describe-scene is unbounded")
    assert 'env["PX_VOICE_NO_ROUTE"] = "1"' in inspect.getsource(wander._call_describe_scene)


def test_px_dry_env_forces_dry(monkeypatch, capsys, tmp_path):
    """PX_DRY=1 alone (no --dry-run flag) must produce a dry run."""
    monkeypatch.setenv("PX_DRY", "1")
    monkeypatch.setattr(wander, "STATE_DIR", tmp_path)
    rc = wander.main(["--steps", "1", "--quiet"])
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc == 0
    assert out["dry"] is True


def test_live_avoid_requires_motion_confirmed(monkeypatch, capsys, tmp_path):
    """A live avoid run must respect confirm_motion_allowed even when invoked
    directly (tool-wander gates it, px-wander itself previously did not)."""
    monkeypatch.delenv("PX_DRY", raising=False)
    monkeypatch.setattr(wander, "STATE_DIR", tmp_path)
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    (tmp_path / "wander_calibration.json").write_text(json.dumps(
        {"floor_ref": [1000, 1000, 1000], "cliff_ref": [650, 650, 650], "ts": now}))
    monkeypatch.setenv("PX_SESSION_PATH", str(tmp_path / "session.json"))
    (tmp_path / "session.json").write_text(json.dumps({"confirm_motion_allowed": False}))
    rc = wander.main(["--steps", "1"])
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc == 2
    assert out["status"] == "blocked"
    assert "motion" in out["reason"]


def test_dry_explore_is_silent_and_stateless(monkeypatch, capsys, tmp_path):
    """PX_DRY / --dry-run must skip ALL audio and must not consume the live
    explore cooldown, lifetime counters, or the px-alive guard file."""
    spoken = []
    monkeypatch.setattr(wander, "speak", lambda t: spoken.append(t))
    monkeypatch.setattr(wander.time, "sleep", lambda s: None)
    monkeypatch.setattr(wander, "STATE_DIR", tmp_path)
    monkeypatch.setenv("PX_SESSION_PATH", str(tmp_path / "session.json"))
    rc = wander.main(["--mode", "explore", "--duration", "30", "--dry-run"])
    assert rc == 0
    assert spoken == []
    assert not (tmp_path / "exploring.json").exists()
    assert not (tmp_path / "exploration_meta.json").exists()


def test_exploring_refresher_rewrites_guard_file(monkeypatch, tmp_path):
    """px-alive ignores exploring.json once its mtime is >60s old; the
    refresher must keep rewriting it (fresh mtime, same pid) while live."""
    monkeypatch.setattr(wander, "STATE_DIR", tmp_path)
    monkeypatch.setattr(wander, "EXPLORING_REFRESH_S", 0.05)
    r = wander._ExploringRefresher(pid=1234, started="2026-01-01T00:00:00+00:00")
    r.start()
    try:
        deadline = time.monotonic() + 2.0
        path = tmp_path / "exploring.json"
        while time.monotonic() < deadline and not path.exists():
            time.sleep(0.02)
        data = json.loads(path.read_text())
        assert data == {"active": True, "pid": 1234,
                        "started": "2026-01-01T00:00:00+00:00"}
    finally:
        r.stop()
        r.join(timeout=2)
        assert not r.is_alive()


# ---------------------------------------------------------------------------
# Task 8: Frigate freshness + non-blocking speech
# ---------------------------------------------------------------------------


class _FakeFrigateResp:
    def __init__(self, payload=b"[]"):
        self._payload = payload
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def read(self): return self._payload


def _capture_frigate_url(monkeypatch, **kwargs):
    seen = {}
    def fake_urlopen(req, timeout=0):
        seen["url"] = req.full_url
        return _FakeFrigateResp()
    monkeypatch.setattr(wander.urllib.request, "urlopen", fake_urlopen)
    wander._query_frigate(**kwargs)
    return seen["url"]


def test_query_frigate_passes_after(monkeypatch):
    """A run-start epoch is forwarded so only events from *this* run come back."""
    url = _capture_frigate_url(monkeypatch, after_epoch=1753747200.9)
    assert "after=1753747200" in url


def test_query_frigate_after_url_is_well_formed(monkeypatch):
    """The substring check above would pass on a malformed URL — pin the structure."""
    import urllib.parse as _up
    url = _capture_frigate_url(monkeypatch, after_epoch=1753747200.9)
    assert url.count("?") == 1, f"malformed query string: {url}"
    parsed = _up.urlparse(url)
    assert parsed.scheme in ("http", "https")
    assert parsed.netloc
    assert parsed.path == "/api/events"
    q = _up.parse_qs(parsed.query, strict_parsing=True)
    # truncation, not rounding: 1753747200.9 -> ...200 (never ...201)
    assert q["after"] == ["1753747200"]
    # pre-existing params survive
    assert "cameras" in q and "limit" in q and "min_score" in q


def test_query_frigate_omits_after_when_not_given(monkeypatch):
    """Default stays backwards-compatible: no after= bound at all."""
    url = _capture_frigate_url(monkeypatch)
    assert "after" not in url


def test_explore_loop_bounds_frigate_by_run_start():
    """Every _query_frigate call in the explore loop must carry the run start."""
    import inspect as _inspect
    import re as _re
    src = _inspect.getsource(wander.main)
    calls = _re.findall(r"_query_frigate\(([^)]*)\)", src)
    assert calls, "no _query_frigate calls found in wander.main"
    for args in calls:
        assert "after_epoch=start_time" in args, f"unbounded frigate query: _query_frigate({args})"


def test_speak_never_blocks_on_audio(monkeypatch):
    """speak() is fire-and-forget: the drive loop must not wait on aplay/espeak."""
    waits = []

    class _FakeStdout:
        def close(self): pass

    class _FakeProc:
        def __init__(self, *a, **k):
            self.stdout = _FakeStdout()
        def wait(self, *a, **k):
            waits.append(1)
            return 0

    monkeypatch.setattr(wander.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(wander.subprocess, "run", lambda *a, **k: None)
    monkeypatch.setattr(wander.subprocess, "Popen", _FakeProc)
    wander.speak("hello")
    assert waits == [], "speak() waited on a child process — it must not block the drive loop"


def test_speak_spawns_nothing_without_aplay(monkeypatch):
    """No aplay means no reader for espeak's pipe.

    speak() never waits on its children, so an undrained pipe fills at ~64KB
    and blocks espeak forever — one stuck process per call. With no sink,
    nothing may be spawned at all.
    """
    spawned = []
    monkeypatch.setattr(wander.shutil, "which",
                        lambda name: None if name == "aplay" else f"/usr/bin/{name}")
    monkeypatch.setattr(wander.subprocess, "run", lambda *a, **k: None)
    monkeypatch.setattr(wander.subprocess, "Popen",
                        lambda *a, **k: spawned.append(a) or (_ for _ in ()).throw(
                            AssertionError("speak() spawned espeak with no aplay to drain it")))
    wander.speak("hello")
    assert spawned == []


def test_creep_budget_cannot_reach_the_tyre_contact_patch():
    """The safety property the creep test rests on.

    Creeping forward over a *possible* cliff is only defensible because the
    grayscale bar leads the front tyres, and the total creep is capped below
    that lead. If a future tweak raises CREEP_MAX_PULSES or the pulse size
    past the lead, the robot could drive a wheel over a real edge while
    "confirming" it. Measured 2026-08-06: lead 37mm, 3.7mm per pulse.
    """
    budget = wander.CREEP_MAX_PULSES * wander.CREEP_MM_PER_PULSE
    assert budget <= 0.6 * wander.SENSOR_LEAD_MM, (
        f"creep budget {budget:.1f}mm is too close to the {wander.SENSOR_LEAD_MM}mm "
        "sensor lead — the tyre could reach the edge mid-probe")


def test_creep_confirm_clears_a_board_gap(monkeypatch):
    """A ~10mm gap: void for the first two pulses, floor on the third."""
    monkeypatch.setattr(wander.time, "sleep", lambda s: None)
    px = FakePx(grayscale=[[600]*3]*3 + [[600]*3]*3 + [[1000]*3]*3)
    assert wander.creep_confirm(px, _guard()) == "clear"


def test_creep_confirm_reports_a_persistent_void_as_cliff(monkeypatch):
    """A drop has no far side — the void outlasts the whole budget."""
    monkeypatch.setattr(wander.time, "sleep", lambda s: None)
    px = FakePx(grayscale=[[600]*3] * (3 * wander.CREEP_MAX_PULSES + 3))
    assert wander.creep_confirm(px, _guard()) == "cliff"


def test_creep_confirm_stops_pulsing_once_floor_returns(monkeypatch):
    """It must not burn the rest of the budget after the gap has been crossed
    — every extra pulse is distance spent toward a possible edge."""
    monkeypatch.setattr(wander.time, "sleep", lambda s: None)
    px = FakePx(grayscale=[[1000]*3]*3 + [[1000]*3]*30)
    wander.creep_confirm(px, _guard())
    assert len([c for c in px.calls if c == ("forward", wander.CREEP_SPEED)]) == 1


def test_guarded_forward_crosses_a_gap_instead_of_spending_an_edge_event(monkeypatch):
    """The whole point: on a gappy board floor the wander keeps going.

    Before this, every board gap cost an edge event and two of them aborted
    the run — which is why live runs ended with steps_driven=0.
    """
    monkeypatch.setattr(wander.time, "sleep", lambda s: None)
    px = FakePx(grayscale=[[1000]*3]*3      # first slice clear
                          + [[600]*3]*3     # in-motion trip
                          + [[600]*3]*9     # stationary confirms hold it
                          + [[1000]*3]*60)  # creep finds the far side
    guard = _guard()
    assert wander.guarded_forward(px, guard, speed=30, duration_s=0.3) == "ok"
    assert guard.edge_events == 0
    assert ("backward", wander.REVERSE_SPEED) not in px.calls


def test_guarded_forward_still_reverses_when_the_void_has_no_far_side(monkeypatch):
    """The counterweight: creep must not become a way to ignore real cliffs."""
    monkeypatch.setattr(wander.time, "sleep", lambda s: None)
    px = FakePx(grayscale=[[1000]*3]*3 + [[600]*3]*200)
    px._dist = iter([50.0, 60.0])
    px.get_distance = lambda: next(px._dist, 60.0)
    guard = _guard()
    assert wander.guarded_forward(px, guard, speed=30, duration_s=0.5) == "edge"
    assert guard.edge_events == 1
    assert ("backward", wander.REVERSE_SPEED) in px.calls


def test_guarded_forward_never_creeps_on_an_unreadable_sensor(monkeypatch):
    """"fail" means the guard cannot see. Answering that by driving forward
    would invert the fail-closed contract."""
    monkeypatch.setattr(wander.time, "sleep", lambda s: None)
    px = FakePx(grayscale=[[1000]*3]*3 + [None]*200)
    px.get_distance = lambda: 60.0
    guard = _guard()
    assert wander.guarded_forward(px, guard, speed=30, duration_s=0.5) == "edge"
    assert ("forward", wander.CREEP_SPEED) not in px.calls
