"""flow_glue (v1.64) — the leak monitor's HA wiring, driven with fakes.

The pure decision logic is pinned in test_flow_monitor.py. These tests cover
what the glue promises on top: meter stamping at run start, concurrency
poisoning, learning only from trustworthy runs, and the detection path's
actions (flag once, lock out, stop, notify critical, fire the bus event).
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import timedelta
from types import SimpleNamespace

import pytest

pytest.importorskip("homeassistant.helpers.event")

from homeassistant.util import dt as dt_util

from custom_components.complete_irrigation import flow_glue
from custom_components.complete_irrigation.const import DOMAIN

Z = "switch.back_yard_grass_blue"
METER = "sensor.irrigation_water_total"


class FakeStates:
    def __init__(self):
        self.readings: dict[str, SimpleNamespace] = {}

    def set_meter(self, value, unit="L"):
        self.readings[METER] = SimpleNamespace(
            state=value, attributes={"unit_of_measurement": unit}
        )

    def get(self, entity_id):
        return self.readings.get(entity_id)


class FakeBus:
    def __init__(self):
        self.fired: list[tuple[str, dict]] = []

    def async_fire(self, event_type, data=None):
        self.fired.append((event_type, data or {}))


class FakeServices:
    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []

    async def async_call(self, domain, service, data, blocking=False):
        self.calls.append((domain, service, data))


class FakeNotifier:
    def __init__(self):
        self.sent: list[dict] = []

    async def notify(self, message, **kwargs):
        self.sent.append({"message": message, **kwargs})


class FakeHass:
    def __init__(self):
        self.states = FakeStates()
        self.bus = FakeBus()
        self.services = FakeServices()
        self.tasks: list = []

    def async_create_task(self, coro):
        # The glue only ever schedules coord.async_save_config() this way;
        # run it inline so saves are countable without an event loop.
        self.tasks.append(coro)
        with contextlib.suppress(StopIteration):
            coro.send(None)


class FakeCoord:
    def __init__(self, config=None):
        self.config = config if config is not None else {}
        self.notifier = FakeNotifier()
        self.saves = 0

    async def async_save_config(self):
        self.saves += 1


def _enabled_cfg(**extra):
    cfg = {"flow_sensor": METER, "leak_detection_enabled": True}
    cfg.update(extra)
    return cfg


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _learned_baseline(rate_l_min=10.0, runs=3):
    # serialized shape, as it lives in the config blob
    return {Z: {"samples": [[rate_l_min * 10, 10.0]] * runs}}


def _session(minutes_ago=10.0, start_l=1000.0, **extra):
    s = {
        "started_at": (dt_util.utcnow() - timedelta(minutes=minutes_ago)).isoformat(),
        "flow_start_l": start_l,
    }
    s.update(extra)
    return s


# ── run-start stamping ───────────────────────────────────────────────


def test_capture_stamps_the_meter_in_liters():
    hass = FakeHass()
    hass.states.set_meter("264.172", unit="gal")
    coord = FakeCoord(_enabled_cfg())
    session = {}
    flow_glue.capture_run_start(hass, coord, session)
    assert abs(session["flow_start_l"] - 1000.0) < 0.1  # gallons converted


def test_capture_records_unreadable_meter_as_none():
    hass = FakeHass()
    hass.states.set_meter("unavailable")
    coord = FakeCoord(_enabled_cfg())
    session = {}
    flow_glue.capture_run_start(hass, coord, session)
    assert session["flow_start_l"] is None


def test_capture_is_a_noop_when_detection_is_off():
    hass = FakeHass()
    hass.states.set_meter("1000")
    session = {}
    flow_glue.capture_run_start(hass, FakeCoord({"flow_sensor": METER}), session)
    assert "flow_start_l" not in session


def test_overlapping_runs_poison_each_other_for_learning():
    hass = FakeHass()
    hass.states.set_meter("1000")
    older = _session()
    coord = FakeCoord(_enabled_cfg(active_run_sessions={"switch.front": older}))
    newer = {}
    flow_glue.capture_run_start(hass, coord, newer)
    assert newer["flow_concurrent"] is True
    assert older["flow_concurrent"] is True


# ── learning at run end ──────────────────────────────────────────────


def test_a_clean_solo_run_learns():
    hass = FakeHass()
    hass.states.set_meter("1100")  # 100 L since start
    coord = FakeCoord(_enabled_cfg())
    flow_glue.learn_run_end(hass, coord, Z, _session(minutes_ago=10.0, start_l=1000.0))
    samples = coord.config["flow_baselines"][Z]["samples"]
    assert len(samples) == 1
    assert abs(samples[0][0] - 100.0) < 0.01


def test_flagged_and_concurrent_runs_never_learn():
    hass = FakeHass()
    hass.states.set_meter("1100")
    coord = FakeCoord(_enabled_cfg())
    flow_glue.learn_run_end(hass, coord, Z, _session(leak_flagged=True))
    flow_glue.learn_run_end(hass, coord, Z, _session(flow_concurrent=True))
    assert "flow_baselines" not in coord.config


def test_meter_reset_and_short_runs_never_learn():
    hass = FakeHass()
    hass.states.set_meter("3")  # reset: current < start
    coord = FakeCoord(_enabled_cfg())
    flow_glue.learn_run_end(hass, coord, Z, _session(start_l=1000.0))
    hass.states.set_meter("1100")
    flow_glue.learn_run_end(hass, coord, Z, _session(minutes_ago=1.0))  # < 3 min
    assert "flow_baselines" not in coord.config


# ── detection ────────────────────────────────────────────────────────


def _leaking_setup(auto_shutoff: bool):
    """10 min elapsed, baseline 10 L/min → expect ~100 L; meter shows 200 L."""
    hass = FakeHass()
    hass.states.set_meter("1200")
    coord = FakeCoord(
        _enabled_cfg(
            flow_baselines=_learned_baseline(10.0),
            active_run_sessions={Z: _session(minutes_ago=10.0, start_l=1000.0)},
            leak_auto_shutoff=auto_shutoff,
        )
    )
    return hass, coord


def test_excess_notifies_critical_and_fires_the_event():
    hass, coord = _leaking_setup(auto_shutoff=False)
    run(flow_glue._check_active_runs(hass, coord))
    assert coord.config["active_run_sessions"][Z]["leak_flagged"] is True
    ((event, detail),) = hass.bus.fired
    assert event == f"{DOMAIN}_leak_detected"
    assert detail["zones"] == [Z]
    assert detail["excess_l"] == 100.0
    (note,) = coord.notifier.sent
    assert note["category"] == "critical"
    assert "LEAK" in note["message"]
    # notify-only mode: no stop, no lockout, water keeps running
    assert hass.services.calls == []
    assert not coord.config.get("leak_lockouts")
    assert "still running" in note["message"]


def test_excess_with_auto_shutoff_stops_and_locks_out():
    hass, coord = _leaking_setup(auto_shutoff=True)
    run(flow_glue._check_active_runs(hass, coord))
    assert (DOMAIN, "stop_zone", {"entity_id": Z}) in hass.services.calls
    assert Z in coord.config["leak_lockouts"]
    (note,) = coord.notifier.sent
    assert "SHUT OFF" in note["message"]


def test_a_flagged_run_is_not_flagged_twice():
    hass, coord = _leaking_setup(auto_shutoff=False)
    run(flow_glue._check_active_runs(hass, coord))
    run(flow_glue._check_active_runs(hass, coord))
    assert len(hass.bus.fired) == 1
    assert len(coord.notifier.sent) == 1


def test_normal_flow_stays_quiet():
    hass, coord = _leaking_setup(auto_shutoff=True)
    hass.states.set_meter("1105")  # 105 L on ~100 expected
    run(flow_glue._check_active_runs(hass, coord))
    assert hass.bus.fired == []
    assert coord.notifier.sent == []
    assert hass.services.calls == []


def test_unlearned_zone_is_monitor_silent():
    hass, coord = _leaking_setup(auto_shutoff=True)
    coord.config["flow_baselines"] = {}  # nothing learned yet
    run(flow_glue._check_active_runs(hass, coord))
    assert hass.bus.fired == []


def test_meter_reset_mid_run_stays_quiet():
    hass, coord = _leaking_setup(auto_shutoff=True)
    hass.states.set_meter("2")  # counter rebooted
    run(flow_glue._check_active_runs(hass, coord))
    assert hass.bus.fired == []


def test_grace_window_stays_quiet_even_on_huge_flow():
    hass, coord = _leaking_setup(auto_shutoff=True)
    coord.config["active_run_sessions"][Z] = _session(minutes_ago=1.0, start_l=1000.0)
    run(flow_glue._check_active_runs(hass, coord))  # 200 L in 1 min, but grace
    assert hass.bus.fired == []


def test_two_overlapping_zones_use_their_own_elapsed_times():
    """Zone A 10 min at 10 L/min + zone B 5 min at 4 L/min → expect ~120 L.
    140 L is only +17% → quiet; 200 L is +67% and 80 L over → flagged, and the
    event names BOTH zones."""
    hass = FakeHass()
    coord = FakeCoord(
        _enabled_cfg(
            flow_baselines={
                Z: {"samples": [[100.0, 10.0]] * 3},
                "switch.front": {"samples": [[40.0, 10.0]] * 3},
            },
            active_run_sessions={
                Z: _session(minutes_ago=10.0, start_l=1000.0),
                "switch.front": _session(minutes_ago=5.0, start_l=1050.0),
            },
            leak_auto_shutoff=True,
        )
    )
    hass.states.set_meter("1140")
    run(flow_glue._check_active_runs(hass, coord))
    assert hass.bus.fired == []
    hass.states.set_meter("1200")
    run(flow_glue._check_active_runs(hass, coord))
    ((_event, detail),) = hass.bus.fired
    assert sorted(detail["zones"]) == sorted([Z, "switch.front"])
    assert len(hass.services.calls) == 2  # both zones stopped


# ── v1.65: rate-sensor pipeline (log, monthly, deviation, rate-only) ─


RATE = "sensor.irrigation_water_meter_flow_rate"


def _rate_cfg(**extra):
    cfg = {"flow_rate_sensor": RATE, "leak_detection_enabled": True}
    cfg.update(extra)
    return cfg


def _set_rate(hass, value, unit="L/min"):
    hass.states.readings[RATE] = SimpleNamespace(
        state=value, attributes={"unit_of_measurement": unit}
    )


def _fill_buffer(coord, minutes=10.0, rate=10.0, step_s=30.0):
    """A steady run's worth of samples ending now."""
    now = dt_util.utcnow().timestamp()
    n = int(minutes * 60 / step_s)
    coord._flow_rate_buffer = [(now - minutes * 60 + i * step_s, rate) for i in range(n + 1)]


def test_rate_only_setup_is_armed_without_a_cumulative_sensor():
    coord = FakeCoord(_rate_cfg())
    assert flow_glue.leak_detection_ready(coord) is True


def test_run_end_logs_volume_from_integration():
    hass = FakeHass()
    _set_rate(hass, "10.0")
    coord = FakeCoord(_rate_cfg())
    _fill_buffer(coord, minutes=10.0, rate=10.0)
    flow_glue.learn_run_end(hass, coord, Z, _session(minutes_ago=10.0, start_l=None))
    (entry,) = coord.config["flow_log"]
    assert entry["zone"] == Z
    assert entry["source"] == "integrated"
    # one 30 s boundary interval (5 L) is legitimately dropped: the session
    # stamp lands just after the first sample, and integration is exact from
    # there. 90-100 L on a true 100 is the honest expectation.
    assert 90.0 <= entry["volume_l"] <= 100.5
    # and the month picked it up
    month = flow_glue.month_key(dt_util.as_local(dt_util.utcnow()))
    assert abs(coord.config["flow_monthly"][month] - entry["volume_l"]) < 0.001


def test_every_run_is_logged_even_unknown_ones():
    hass = FakeHass()
    coord = FakeCoord(_rate_cfg())
    coord._flow_rate_buffer = []  # no samples at all
    flow_glue.learn_run_end(hass, coord, Z, _session(minutes_ago=10.0, start_l=None))
    (entry,) = coord.config["flow_log"]
    assert entry["volume_l"] is None
    assert entry["source"] == "none"
    assert "flow_monthly" not in coord.config  # unknown adds nothing


def test_flow_log_is_capped():
    hass = FakeHass()
    _set_rate(hass, "10.0")
    coord = FakeCoord(_rate_cfg(flow_log=[{"zone": "old"}] * 205))
    _fill_buffer(coord)
    flow_glue.learn_run_end(hass, coord, Z, _session(minutes_ago=10.0, start_l=None))
    assert len(coord.config["flow_log"]) == 200
    assert coord.config["flow_log"][-1]["zone"] == Z


def test_low_flow_run_flags_at_five_percent():
    """Baseline 10 L/min, run steady at 9.3 (-7%) → RATE_LOW, important (not
    critical) notification, bus event with the direction."""
    hass = FakeHass()
    _set_rate(hass, "9.3")
    coord = FakeCoord(_rate_cfg(flow_baselines={Z: {"samples": [[100.0, 10.0]] * 3}}))
    _fill_buffer(coord, rate=9.3)
    run(_drain(hass, coord, Z, _session(minutes_ago=10.0, start_l=None)))
    (entry,) = coord.config["flow_log"]
    assert entry["verdict"] == "low"
    ((event, detail),) = hass.bus.fired
    assert event == f"{DOMAIN}_flow_deviation"
    assert detail["direction"] == "low"
    (note,) = coord.notifier.sent
    assert note["category"] == "important"
    assert "LOW" in note["message"]


def test_high_flow_run_flags_and_small_drift_does_not():
    hass = FakeHass()
    coord = FakeCoord(_rate_cfg(flow_baselines={Z: {"samples": [[100.0, 10.0]] * 3}}))
    # +3% on the default 5% threshold: quiet
    _set_rate(hass, "10.3")
    _fill_buffer(coord, rate=10.3)
    run(_drain(hass, coord, Z, _session(minutes_ago=10.0, start_l=None)))
    assert hass.bus.fired == []
    # +7%: flagged high
    _set_rate(hass, "10.7")
    _fill_buffer(coord, rate=10.7)
    run(_drain(hass, coord, Z, _session(minutes_ago=10.0, start_l=None)))
    ((_e, detail),) = hass.bus.fired
    assert detail["direction"] == "high"


def test_tightened_three_percent_threshold_flags_smaller_drift():
    hass = FakeHass()
    coord = FakeCoord(
        _rate_cfg(
            flow_baselines={Z: {"samples": [[100.0, 10.0]] * 3}},
            flow_deviation_low_pct=3.0,
            flow_deviation_high_pct=3.0,
        )
    )
    _set_rate(hass, "10.4")
    _fill_buffer(coord, rate=10.4)
    run(_drain(hass, coord, Z, _session(minutes_ago=10.0, start_l=None)))
    ((_e, detail),) = hass.bus.fired
    assert detail["direction"] == "high"


def test_concurrent_runs_log_but_never_judge_deviation():
    hass = FakeHass()
    _set_rate(hass, "10.0")
    coord = FakeCoord(_rate_cfg(flow_baselines={Z: {"samples": [[100.0, 10.0]] * 3}}))
    _fill_buffer(coord, rate=20.0)  # two zones' worth of flow
    run(_drain(hass, coord, Z, _session(minutes_ago=10.0, start_l=None, flow_concurrent=True)))
    (entry,) = coord.config["flow_log"]
    assert entry["solo"] is False
    assert entry["verdict"] is None
    assert hass.bus.fired == []  # 2x the baseline, but shared — no deviation


def test_rate_only_runs_learn_the_baseline_from_integration():
    hass = FakeHass()
    _set_rate(hass, "10.0")
    coord = FakeCoord(_rate_cfg())
    _fill_buffer(coord, minutes=10.0, rate=10.0)
    flow_glue.learn_run_end(hass, coord, Z, _session(minutes_ago=10.0, start_l=None))
    (sample,) = coord.config["flow_baselines"][Z]["samples"]
    assert 90.0 <= sample[0] <= 100.5  # ~100 L over ~10 min (one boundary interval lost)


def test_mid_run_excess_works_with_only_the_rate_sensor():
    """The v1.64 EMERGENCY path must not require a cumulative counter: a
    massive integrated volume mid-run trips it from rate samples alone."""
    hass = FakeHass()
    _set_rate(hass, "30.0")
    coord = FakeCoord(
        _rate_cfg(
            flow_baselines={Z: {"samples": [[100.0, 10.0]] * 3}},
            active_run_sessions={Z: _session(minutes_ago=10.0, start_l=None)},
            leak_auto_shutoff=True,
        )
    )
    _fill_buffer(coord, minutes=10.0, rate=30.0)  # 300 L where ~100 expected
    run(flow_glue._check_active_runs(hass, coord))
    ((event, _detail),) = hass.bus.fired
    assert event == f"{DOMAIN}_leak_detected"
    assert Z in coord.config["leak_lockouts"]


async def _drain(hass, coord, zone, session):
    """FakeHass.async_create_task drives every scheduled coroutine to
    completion synchronously (including the deviation report), so this only
    needs to make the call from inside a loop context."""
    flow_glue.learn_run_end(hass, coord, zone, session)
