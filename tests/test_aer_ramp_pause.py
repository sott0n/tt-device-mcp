# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
#
# SPDX-License-Identifier: Apache-2.0
"""The fabric check's traffic ramp pauses on a corrected-AER root-port rise (03 I118).

A corrected-only rise on a chip's root port below the stop count, while the broker's own check
runs, does not stop the run: the watch latches a pause, and the check's abort closure SIGSTOPs
the traffic child until the port is quiet, resumes it, and aborts the run on a repeat or a budget
overrun. Any uncorrectable record keeps I92's stop. No device is touched and no process is
spawned: the watch is driven by folded reads, the check body by a stubbed fabric runner that
invokes the abort closure it was handed.
"""

import signal  # the pause/resume signal assertions

import pytest

from tests.conftest import patch_health_event
from tests.test_aer_check_stop import _sig, rig  # the same watch rig
from tt_device_mcp import server as srv
from tt_device_mcp.health import monitor as mon
from tt_device_mcp.health.monitor import HealthMonitor
from tt_device_mcp.telemetry import (
    AER_RAMP_PAUSE_MAX_SEC,
    AER_STOP_COUNT,
    AER_STOP_WINDOW_SEC,
)

ROOT1 = "0000:00:01.1"  # chip 13's root port (the PATHS fixture of the stop tests)


def _ksig(port1: int, adv1: int, nf1: int = 0, port2: int = 0) -> dict:
    """A `_sig` read with per-class counters on chip 13's root port: ``adv1`` corrected
    (advisory non-fatal) and ``nf1`` uncorrectable non-fatal records, totalling port1."""
    sig = _sig(port1, port2)
    sig["aer_kind"] = {
        ROOT1: {"advisory_nonfatal": adv1, "nonfatal": nf1, "fatal": 0},
        "0000:00:01.2": {"advisory_nonfatal": port2, "nonfatal": 0, "fatal": 0},
    }
    return sig


# --- the watch side: what latches, what stops, what clears -------------------------


def test_a_corrected_root_port_rise_latches_a_pause_not_a_stop(rig):
    """2-3 corrected records on a root port during the check latch ramp_pause, stop nobody."""
    w, clock, log, feed = rig
    feed(_ksig(0, 0), _ksig(3, 3))
    assert w.poll_once() is None, "the baseline read"
    clock.t += 1
    assert w.poll_once() is None, "a corrected rise below the stop count is not a stop"
    assert w.ramp_pause and "corrected-AER rise" in w.ramp_pause["why"], w.ramp_pause
    assert "13" in w.ramp_pause["why"] and ROOT1 in w.ramp_pause["why"]
    assert not log, log


def test_the_latch_keeps_its_first_at_through_the_burst(rig):
    """One burst spanning several polls latches once: a moved "at" would read as a new burst."""
    w, clock, log, feed = rig
    feed(_ksig(0, 0), _ksig(2, 2))
    assert w.poll_once() is None, "the baseline read"
    clock.t += 0.5
    assert w.poll_once() is None and w.ramp_pause, "the rise latches the pause"
    first_at = w.ramp_pause["at"]
    clock.t += 0.5
    feed(_ksig(3, 3))
    assert w.poll_once() is None and w.ramp_pause["at"] == first_at, "the same burst keeps its at"
    # Quiet: the rise must leave the sliding window before the latch clears.
    clock.t += AER_STOP_WINDOW_SEC + 1.0
    feed(_ksig(3, 3))
    assert w.poll_once() is None and w.ramp_pause is None, "quiet clears the latch"


def test_an_uncorrectable_root_port_record_still_stops(rig):
    """I92 unchanged: one uncorrectable record on a root port during the check is a stop."""
    w, clock, log, feed = rig
    feed(_ksig(0, 0), _ksig(1, adv1=0, nf1=1))
    w.poll_once()  # the baseline read
    clock.t += 1
    reason = w.poll_once()
    assert reason and "AER rise on the root port" in reason, "I92's single-record stop kept"


def test_a_corrected_burst_at_the_stop_count_still_stops(rig):
    """A corrected rise at or above AER_STOP_COUNT is I92's burst, never a pause."""
    w, clock, log, feed = rig
    feed(_ksig(0, 0), _ksig(AER_STOP_COUNT, AER_STOP_COUNT))
    w.poll_once()  # the baseline read
    clock.t += 1
    reason = w.poll_once()
    assert reason and "AER burst" in reason


def test_a_rise_without_class_data_stops(rig):
    """A rise with no per-class counters keeps the pre-I118 behaviour: a stop, not a pause."""
    w, clock, log, feed = rig
    feed(_sig(0), _sig(2))
    w.poll_once()  # the baseline read
    clock.t += 1
    reason = w.poll_once()
    assert reason and "AER rise on the root port" in reason


def test_the_latch_clears_when_the_check_ends(rig):
    w, clock, log, feed = rig
    feed(_ksig(0, 0), _ksig(3, 3))
    assert w.poll_once() is None, "the baseline read"
    clock.t += 1
    assert w.poll_once() is None and w.ramp_pause
    # The check ends: broker_check_readers goes empty; the next poll must clear the latch.
    srv.health_monitor.fabric_check_proc = None
    feed(_ksig(3, 3), _ksig(3, 3))
    assert w.poll_once() is None
    assert w.ramp_pause is None, "a latch from a finished check must not leak into the next one"


# --- the check side: the ramp state machine in the abort closure -------------------


class _Proc:
    def __init__(self):
        self.pid = 4242
        self.returncode = None


class _Clock:
    """The fake the abort closure's quiet/budget arithmetic runs on: the check stub advances
    it ABORT_POLL_SEC per poll, the way run_probe's poll loop would on a real run."""

    def __init__(self):
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def check_env(monkeypatch, health_deps):
    """A HealthMonitor whose fabric check stub invokes the abort closure on a schedule.

    The stub stands where run_probe's poll loop stands: it calls ``abort()`` every
    ABORT_POLL_SEC of *fake* clock, which the abort closure reads through
    ``time.monotonic`` in ``monitor``. ``os.killpg`` is recorded, never sent: the stubbed
    runner's pid is not a real process group."""
    import tt_device_mcp.health.monitors.fabric as fabric_mod
    from tt_device_mcp.health.monitors.subproc import ABORT_POLL_SEC

    clock = _Clock()
    monkeypatch.setattr(mon.time, "monotonic", clock)
    m = HealthMonitor(health_deps)
    latch = {"value": {}}
    hit_at = [0.0]
    signals: list = []
    health_deps.fabric_ramp_latch = lambda: latch["value"]
    health_deps.quiesce_readers = lambda what, log: _nullcontext()

    def killpg(pgid, sig):
        signals.append((pgid, int(sig)))

    monkeypatch.setattr(mon.os, "killpg", killpg)


    def build(abort_calls, plan, proc_returncode=None):
        """A fabric.check stub that calls abort() per the plan: (kind, seconds) tuples where
        kind is 'hit' (the latch holds a burst) or 'quiet' (latch empty); each plan second is
        two abort polls on the fake clock, as run_probe would poll them. ``proc_returncode``
        makes the tracked process one that already exited."""

        async def check(argv, env, *, timeout_sec, track, terminate, cwd, abort):
            proc = _Proc()
            if proc_returncode is not None:
                proc.returncode = proc_returncode
            track(proc)
            for kind, secs in plan:
                if kind == "hit":
                    hit_at[0] += 1.0  # a fresh burst latches a fresh "at": the watch clears
                    # the latch when the rise leaves its window, so a re-latch always moves it.
                    latch["value"] = {
                        "why": "corrected-AER rise on the root port of chip(s) 13 (0000:00:01.1 +2 in 2s)",
                        "at": 100.0 + hit_at[0],
                    }
                else:
                    latch["value"] = {}
                for _ in range(int(secs / ABORT_POLL_SEC)):
                    clock.t += ABORT_POLL_SEC
                    abort_calls.append(abort())
                    if abort_calls[-1]:
                        return 0, "all links ok"  # run_probe stops polling once abort says why
            return 0, "all links ok"

        return check

    return m, latch, build, monkeypatch, clock, signals


def _nullcontext():
    import contextlib

    return contextlib.nullcontext(enter_result=None)


def _wire(monkeypatch, m, check, ramp_events):
    monkeypatch.setattr(m, "_fabric_check_cmd", lambda: "")
    monkeypatch.setattr(m, "_begin_action_row", lambda *a, **k: None)
    monkeypatch.setattr(m, "_write_action_log", lambda *a, **k: None)
    monkeypatch.delenv("TTDEV_FABRIC_DESCRIPTOR", raising=False)
    import tt_device_mcp.health.monitors.fabric as fabric_mod

    monkeypatch.setattr(fabric_mod, "build_command", lambda descriptor=True: (["rcv"], {}))
    monkeypatch.setattr(fabric_mod, "check", check)
    patch_health_event(monkeypatch, lambda kind, **f: ramp_events.append((kind, f)))
    # monitor.py's own health_event binding (spec 03 I118 events fire from the abort closure)
    monkeypatch.setattr(mon, "health_event", lambda kind, **f: ramp_events.append((kind, f)))


def _ramp_events_wire(monkeypatch, m, check, ramp_events):
    """_wire plus the AER/temps stubs the record tests need: a snapshot that advances a
    per-call counter chip "13" by a fixed delta, and a stable start/end temp pair."""
    _wire(monkeypatch, m, check, ramp_events)
    from tt_device_mcp.health.monitors import pcie_aer

    calls = {"n": 0}

    def snapshot(suspect=()):
        calls["n"] += 1
        return {"13": {"chip": 13, "aer": {"cor": calls["n"]}, "rp_aer": {"cor": calls["n"] * 2}}}

    def delta(before, after):
        return [{"chip": 13, "rp_aer": {"cor": 1}}] if before is not None else []

    monkeypatch.setattr(pcie_aer, "snapshot", snapshot)
    monkeypatch.setattr(pcie_aer, "delta", delta)
    monkeypatch.setattr(pcie_aer, "totals", lambda rows: {"chips": len(rows)})
    monkeypatch.setattr(m, "_asic_temps", lambda: {"13": 41.0})
    return calls


@pytest.mark.asyncio
async def test_a_pause_resumes_after_quiet(check_env):
    """First hit SIGSTOPs the child, quiet resumes it, the run passes normally."""
    m, latch, build, monkeypatch, clock, signals = check_env
    abort_calls, ramp_events = [], []
    check = build(abort_calls, [("hit", 1.0), ("quiet", 4.0)])
    _wire(monkeypatch, m, check, ramp_events)
    ok, detail = await m.verify_fabric_health(60)
    assert ok is True, detail
    kinds = [k for k, _ in ramp_events]
    assert "fabric_ramp_paused" in kinds and "fabric_ramp_resumed" in kinds, ramp_events
    assert abort_calls[-1] == "", "the run went on to its verdict"
    assert (4242, signal.SIGSTOP) in signals and (4242, signal.SIGCONT) in signals, signals


@pytest.mark.asyncio
async def test_a_new_burst_while_paused_aborts_the_check(check_env):
    m, latch, build, monkeypatch, clock, signals = check_env
    abort_calls, ramp_events = [], []
    check = build(abort_calls, [("hit", 1.0), ("quiet", 0.5), ("hit", 1.0)])
    _wire(monkeypatch, m, check, ramp_events)
    ok, detail = await m.verify_fabric_health(60)
    assert "did not settle" in detail, detail


@pytest.mark.asyncio
async def test_a_pause_past_the_budget_aborts(check_env):
    m, latch, build, monkeypatch, clock, signals = check_env
    abort_calls, ramp_events = [], []
    check = build(abort_calls, [("hit", AER_RAMP_PAUSE_MAX_SEC + 3)])
    _wire(monkeypatch, m, check, ramp_events)
    ok, detail = await m.verify_fabric_health(60)
    assert "stayed paused" in detail or "did not settle" in detail, detail


@pytest.mark.asyncio
async def test_an_abort_never_lifts_a_hold(check_env):
    """The task spec's explicit test: an aborted check is a FAIL that keeps the device held."""
    m, latch, build, monkeypatch, clock, signals = check_env
    abort_calls, ramp_events = [], []
    check = build(abort_calls, [("hit", AER_RAMP_PAUSE_MAX_SEC + 3)])
    _wire(monkeypatch, m, check, ramp_events)
    ok, detail = await m.verify_fabric_health(60)
    assert ok is None, "an aborted run is no verdict, never a pass"
    assert m.last_fabric_ok is None, "no pass is recorded"
    rows = [(k, f) for k, f in ramp_events if k == "fabric_ramp_paused"]
    assert rows, "the pause itself is journalled"


@pytest.mark.asyncio
async def test_a_dead_traffic_child_latches_no_pause(check_env):
    """A first hit on an already-finished child sends no SIGSTOP and latches no pause state."""
    m, latch, build, monkeypatch, clock, signals = check_env
    abort_calls, ramp_events = [], []
    check = build(abort_calls, [("hit", 1.0), ("quiet", 1.0)], proc_returncode=0)
    _wire(monkeypatch, m, check, ramp_events)
    ok, detail = await m.verify_fabric_health(60)
    assert ok is True, detail
    assert not [s for s in signals if s[1] == signal.SIGSTOP], signals
    assert "fabric_ramp_paused" not in [k for k, _ in ramp_events], ramp_events


@pytest.mark.asyncio
async def test_the_aer_record_marks_the_checks_own_window(check_env):
    """Two checks back to back: each record carries that run's snapshot, not the previous
    run's — the stale-baseline defect this test pins (I118)."""
    m, latch, build, monkeypatch, clock, signals = check_env
    abort_calls, ramp_events = [], []
    check = build(abort_calls, [("quiet", 0.5)])
    calls = _ramp_events_wire(monkeypatch, m, check, ramp_events)
    ok, _ = await m.verify_fabric_health(60)
    assert ok is True
    recs = [f for k, f in ramp_events if k == "fabric_check_aer"]
    assert len(recs) == 1, "one record per check"
    assert recs[0]["chips"], "the delta row is present"
    assert recs[0]["no_baseline"] is False and "13" in str(recs[0]["chips"])
    first_calls = calls["n"]
    ok, _ = await m.verify_fabric_health(60)  # a second check with a fresh baseline
    recs = [f for k, f in ramp_events if k == "fabric_check_aer"]
    assert len(recs) == 2 and calls["n"] > first_calls, "the second check snapshotted again"
    assert recs[1]["temps_start"] == {"13": 41.0} and recs[1]["temps_end"] == {"13": 41.0}


@pytest.mark.asyncio
async def test_a_record_with_no_baseline_says_so(check_env):
    """A check that exits before its run starts still records, flagged no-baseline."""
    m, latch, build, monkeypatch, clock, signals = check_env
    abort_calls, ramp_events = [], []
    check = build(abort_calls, [("quiet", 0.5)])
    _ramp_events_wire(monkeypatch, m, check, ramp_events)
    import tt_device_mcp.health.monitors.pcie_aer as pa

    monkeypatch.setattr(pa, "snapshot", lambda suspect=(): None)  # the body gets no baseline
    await m._verify_fabric_health_timed(60)
    recs = [f for k, f in ramp_events if k == "fabric_check_aer"]
    assert len(recs) == 1 and recs[0]["no_baseline"] is True and recs[0]["chips"] == []
