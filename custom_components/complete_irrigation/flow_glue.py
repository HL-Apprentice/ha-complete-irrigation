"""HA glue for leak detection (v1.64) — wires flow_monitor to real entities.

The decision logic lives in flow_monitor.py (pure, unit-tested). This module
does only the HA-touching work, from four hooks:

  * ``async_arm_flow_monitor``  — subscribe to the meter entity's updates
    (armed at entry setup and re-armed when the config changes);
  * ``capture_run_start``       — stamp the meter reading into the run's
    persisted session when a logical run starts;
  * ``learn_run_end``           — on run end, turn (delta, elapsed) into a
    baseline sample, if the run was clean, solo, and unflagged;
  * ``_check_active_runs``      — on every meter update, judge the running
    zone(s); on EXCESS notify at critical priority, fire a bus event, and
    (if the user enabled it) shut the zone off and lock it out.

Config keys (coordinator config blob, set via the set_leak_config service):
  flow_sensor            entity_id of the CUMULATIVE meter (total_increasing)
  leak_detection_enabled bool, default False until a sensor is configured
  leak_threshold_pct     % over expected that counts as a leak (default 30)
  leak_min_margin_l      absolute liters over expected also required (default 8)
  leak_grace_seconds     judgment-free window at cycle start (default 120)
  leak_min_runs          baseline samples required before judging (default 3)
  leak_auto_shutoff      stop + lock out the zone on detection (default False)
  flow_baselines         learned per-zone samples (managed here)
  leak_lockouts          {zone: {flagged_at, volume_l, expected_l}} (managed here)
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .flow_monitor import (
    DEFAULT_DEVIATION_PCT,
    DEFAULT_GRACE_SECONDS,
    DEFAULT_MIN_MARGIN_L,
    DEFAULT_MIN_RUNS,
    DEFAULT_THRESHOLD_PCT,
    EXCESS,
    RATE_HIGH,
    RATE_LOW,
    ZoneFlowBaseline,
    add_monthly_volume,
    assess_rate,
    assess_run,
    combined_rate,
    deserialize_baselines,
    integrate_volume_l,
    meter_delta,
    month_key,
    rate_to_l_min,
    serialize_baselines,
    steady_rate_l_min,
    to_liters,
)
from .notifications import CATEGORY_CRITICAL

_LOGGER = logging.getLogger(__name__)

EVENT_LEAK_DETECTED = f"{DOMAIN}_leak_detected"
EVENT_FLOW_DEVIATION = f"{DOMAIN}_flow_deviation"

# Per-run flow log retention (entries, newest last).
_FLOW_LOG_CAP = 200
# In-RAM rate-sample buffer cap — at a chatty 1 sample/s this is ~2 h of run.
_RATE_BUFFER_CAP = 8000

# Runs shorter than this never learn — the rate estimate is too noisy and a
# fill-the-pipes spike would dominate the sample.
_MIN_LEARN_SECONDS = 180.0


def _cfg(coord) -> dict[str, Any]:
    return getattr(coord, "config", None) or {}


def leak_detection_ready(coord) -> bool:
    """v1.65 — armed by EITHER meter shape: a cumulative total sensor, an
    instantaneous flow-rate sensor, or both (volume then prefers the counter,
    rate powers the deviation checks)."""
    cfg = _cfg(coord)
    return bool(cfg.get("leak_detection_enabled")) and bool(
        cfg.get("flow_sensor") or cfg.get("flow_rate_sensor")
    )


def _read_meter_l(hass: HomeAssistant, coord) -> float | None:
    """Current cumulative meter reading in liters, or None when unreadable."""
    sensor = _cfg(coord).get("flow_sensor")
    if not sensor:
        return None
    state = hass.states.get(sensor)
    if state is None:
        return None
    unit = state.attributes.get("unit_of_measurement")
    return to_liters(state.state, unit)


def _read_rate_l_min(hass: HomeAssistant, coord) -> float | None:
    """Current instantaneous flow in L/min, or None when unreadable."""
    sensor = _cfg(coord).get("flow_rate_sensor")
    if not sensor:
        return None
    state = hass.states.get(sensor)
    if state is None:
        return None
    return rate_to_l_min(state.state, state.attributes.get("unit_of_measurement"))


def _rate_buffer(coord) -> list[tuple[float, float]]:
    buf = getattr(coord, "_flow_rate_buffer", None)
    if buf is None:
        buf = []
        coord._flow_rate_buffer = buf
    return buf


def _buffer_rate_sample(hass: HomeAssistant, coord) -> None:
    """Append the current (timestamp, L/min) to the in-RAM buffer while any
    run is active. RAM on purpose: samples arrive every few seconds and would
    thrash the config store; losing a partial buffer to a restart just means
    that one run logs as unknown."""
    if not (_cfg(coord).get("active_run_sessions") or {}):
        if getattr(coord, "_flow_rate_buffer", None):
            coord._flow_rate_buffer = []
        return
    rate = _read_rate_l_min(hass, coord)
    if rate is None:
        return
    buf = _rate_buffer(coord)
    buf.append((dt_util.utcnow().timestamp(), rate))
    if len(buf) > _RATE_BUFFER_CAP:
        del buf[: len(buf) - _RATE_BUFFER_CAP]


def _run_window_samples(coord, session: dict[str, Any]) -> list[tuple[float, float]]:
    """The buffered samples inside one run's window."""
    started = dt_util.parse_datetime(str(session.get("started_at") or ""))
    if started is None:
        return []
    t0 = started.timestamp()
    return [(t, r) for t, r in getattr(coord, "_flow_rate_buffer", []) or [] if t >= t0]


def _baselines(coord) -> dict[str, ZoneFlowBaseline]:
    return deserialize_baselines(_cfg(coord).get("flow_baselines"))


def _save_baselines(hass: HomeAssistant, coord, baselines: dict[str, ZoneFlowBaseline]) -> None:
    coord.config["flow_baselines"] = serialize_baselines(baselines)
    hass.async_create_task(coord.async_save_config())


def _num(cfg: dict[str, Any], key: str, default: float) -> float:
    try:
        value = float(cfg.get(key, default))
    except (TypeError, ValueError):
        return default
    if value != value or value in (float("inf"), float("-inf")):
        return default
    return value


def _min_runs(cfg: dict[str, Any]) -> int:
    try:
        value = int(cfg.get("leak_min_runs", DEFAULT_MIN_RUNS) or DEFAULT_MIN_RUNS)
    except (TypeError, ValueError):
        return DEFAULT_MIN_RUNS
    return value if value >= 1 else DEFAULT_MIN_RUNS


def _assessment_params(cfg: dict[str, Any]) -> dict[str, float]:
    return {
        "threshold_pct": _num(cfg, "leak_threshold_pct", DEFAULT_THRESHOLD_PCT),
        "min_margin_l": _num(cfg, "leak_min_margin_l", DEFAULT_MIN_MARGIN_L),
        "grace_seconds": _num(cfg, "leak_grace_seconds", DEFAULT_GRACE_SECONDS),
    }


# ── run lifecycle hooks (called from services.py) ────────────────────


def capture_run_start(hass: HomeAssistant, coord, session: dict[str, Any]) -> None:
    """Stamp the meter's current reading into a freshly recorded session.

    Also marks concurrency: if other sessions are active when this one starts,
    every involved session is poisoned for LEARNING (the meter shows their sum)
    while remaining monitorable against the combined expected rate.
    """
    if coord is None or not leak_detection_ready(coord):
        return
    if _cfg(coord).get("flow_sensor"):
        reading = _read_meter_l(hass, coord)
        # Unreadable counter recorded explicitly as None so the end-of-run
        # hook doesn't misread absence; the rate path may still cover the run.
        session["flow_start_l"] = round(reading, 3) if reading is not None else None
    others = _cfg(coord).get("active_run_sessions") or {}
    if others:
        session["flow_concurrent"] = True
        for other in others.values():
            if isinstance(other, dict):
                other["flow_concurrent"] = True
    elif _cfg(coord).get("flow_rate_sensor"):
        # First (solo) run starting: fresh rate window, seeded with the
        # current reading so integration has a starting point.
        coord._flow_rate_buffer = []
        rate = _read_rate_l_min(hass, coord)
        if rate is not None:
            _rate_buffer(coord).append((dt_util.utcnow().timestamp(), rate))


def _run_volume_l(hass: HomeAssistant, coord, session: dict[str, Any]) -> tuple[float | None, str]:
    """(volume, source) for a finished run — counter delta when a cumulative
    sensor covered it, else trapezoidal integration of the rate samples."""
    start_l = session.get("flow_start_l")
    if isinstance(start_l, (int, float)):
        v = meter_delta(float(start_l), _read_meter_l(hass, coord))
        if v is not None:
            return v, "counter"
    samples = _run_window_samples(coord, session)
    if len(samples) >= 2:
        return round(integrate_volume_l(samples), 3), "integrated"
    return None, "none"


def learn_run_end(hass: HomeAssistant, coord, zone: str, session: dict[str, Any]) -> None:
    """End-of-run pipeline: log the run's water use, fold it into the monthly
    total, judge the steady rate at the few-percent thresholds, and (when the
    run is trustworthy) teach the zone's baseline.

    Learning still refuses: concurrent runs (meter shows a sum), flagged runs
    (would teach the leak as normal), unknown volume, and very short runs. The
    LOG keeps every run regardless — an unknown is a fact worth recording."""
    if coord is None or not isinstance(session, dict) or not leak_detection_ready(coord):
        return
    started = dt_util.parse_datetime(str(session.get("started_at") or ""))
    if started is None:
        return
    now = dt_util.utcnow()
    elapsed_s = (now - started).total_seconds()
    solo = not (session.get("flow_concurrent") or session.get("leak_flagged"))
    volume, source = _run_volume_l(hass, coord, session)

    cfg = _cfg(coord)
    baselines = _baselines(coord)
    baseline_rate = None
    b = baselines.get(zone)
    if b is not None:
        baseline_rate = b.rate(_min_runs(cfg))

    # Steady-rate deviation (rate sensor only, solo runs only — a shared
    # window's rate belongs to nobody).
    deviation = None
    if solo and cfg.get("flow_rate_sensor"):
        steady = steady_rate_l_min(
            _run_window_samples(coord, session),
            grace_seconds=_assessment_params(cfg)["grace_seconds"],
        )
        deviation = assess_rate(
            steady,
            baseline_rate,
            low_pct=_num(cfg, "flow_deviation_low_pct", DEFAULT_DEVIATION_PCT),
            high_pct=_num(cfg, "flow_deviation_high_pct", DEFAULT_DEVIATION_PCT),
        )

    # Per-run flow log (capped, newest last) + monthly bucket.
    entry = {
        "zone": zone,
        "started_at": session.get("started_at"),
        "ended_at": now.isoformat(),
        "minutes": round(elapsed_s / 60.0, 2),
        "volume_l": volume,
        "source": source,
        "solo": solo,
        "steady_l_min": deviation.rate_l_min if deviation else None,
        "baseline_l_min": deviation.baseline_l_min if deviation else None,
        "deviation_pct": deviation.deviation_pct if deviation else None,
        "verdict": (deviation.verdict if deviation else None)
        or ("leak" if session.get("leak_flagged") else None),
    }
    log = coord.config.get("flow_log")
    log = list(log) if isinstance(log, list) else []
    log.append(entry)
    coord.config["flow_log"] = log[-_FLOW_LOG_CAP:]
    if volume is not None and volume > 0:
        coord.config["flow_monthly"] = add_monthly_volume(
            cfg.get("flow_monthly"), month_key(dt_util.as_local(now)), volume
        )

    # Baseline learning, unchanged rules.
    if solo and volume is not None and elapsed_s >= _MIN_LEARN_SECONDS:
        baselines.setdefault(zone, ZoneFlowBaseline()).learn(volume, elapsed_s / 60.0)
        coord.config["flow_baselines"] = serialize_baselines(baselines)
        _LOGGER.debug(
            "flow baseline learned for %s: %.1f L over %.1f min", zone, volume, elapsed_s / 60.0
        )
    hass.async_create_task(coord.async_save_config())

    if deviation is not None and deviation.verdict in (RATE_LOW, RATE_HIGH):
        hass.async_create_task(_report_rate_deviation(hass, coord, zone, deviation))


async def _report_rate_deviation(hass: HomeAssistant, coord, zone: str, deviation) -> None:
    """A few-percent flow deviation is maintenance, not an emergency: important
    category (queued through quiet hours), plus a bus event for automations."""
    from .notifications import CATEGORY_IMPORTANT

    direction = "LOW" if deviation.verdict == RATE_LOW else "HIGH"
    detail = {
        "zone": zone,
        "direction": direction.lower(),
        "steady_l_min": deviation.rate_l_min,
        "baseline_l_min": deviation.baseline_l_min,
        "deviation_pct": deviation.deviation_pct,
    }
    _LOGGER.warning("Flow deviation on %s: %s", zone, detail)
    hass.bus.async_fire(EVENT_FLOW_DEVIATION, detail)
    if hasattr(coord, "notifier") and coord.notifier is not None:
        cause = (
            "clogged emitters, a blocked line, or a valve not opening fully"
            if direction == "LOW"
            else "a popped emitter, a broken head, or a line leak"
        )
        await coord.notifier.notify(
            f"Flow on {zone} ran {direction} by {abs(deviation.deviation_pct):.1f}% "
            f"({deviation.rate_l_min:.2f} L/min vs the normal "
            f"{deviation.baseline_l_min:.2f}). Worth checking for {cause}.",
            title="Irrigation flow deviation",
            category=CATEGORY_IMPORTANT,
            event_type="flow_deviation",
            extra=detail,
        )


# ── the mid-run monitor ──────────────────────────────────────────────


def async_arm_flow_monitor(hass: HomeAssistant, coord) -> None:
    """(Re)subscribe to the configured meter entity. Idempotent; safe to call
    whenever the config changes. Stores its unsubscribe on the coordinator."""
    unsub = getattr(coord, "_flow_monitor_unsub", None)
    if unsub is not None:
        unsub()
        coord._flow_monitor_unsub = None
    cfg = _cfg(coord)
    sensors = [e for e in (cfg.get("flow_sensor"), cfg.get("flow_rate_sensor")) if e]
    if not sensors or not cfg.get("leak_detection_enabled"):
        return

    @callback
    def _meter_updated(_event) -> None:
        # Rate readings feed the integration buffer BEFORE judgment, so the
        # judged volume always includes the sample that triggered the check.
        _buffer_rate_sample(hass, coord)
        hass.async_create_task(_check_active_runs(hass, coord))

    coord._flow_monitor_unsub = async_track_state_change_event(hass, sensors, _meter_updated)
    _LOGGER.info("Leak detection armed on %s", ", ".join(sensors))


async def _check_active_runs(hass: HomeAssistant, coord) -> None:
    """Judge the currently running zone(s) against expected volume."""
    cfg = _cfg(coord)
    sessions: dict[str, Any] = cfg.get("active_run_sessions") or {}
    live = {z: s for z, s in sessions.items() if isinstance(s, dict) and not s.get("leak_flagged")}
    if not live:
        return

    zones = sorted(live)
    baselines = _baselines(coord)
    min_runs = _min_runs(cfg)
    if combined_rate(zones, baselines, min_runs) is None:
        return  # some running zone still learning — no judgment

    # Expected volume = sum of (zone rate x that zone's OWN elapsed time): a zone
    # that joined mid-window must not have the full window's worth of its flow
    # expected of it. Volume measured from the earliest start's meter stamp.
    now = dt_util.utcnow()
    expected_total = 0.0
    starts = []
    for z in zones:
        st = dt_util.parse_datetime(str(live[z].get("started_at") or ""))
        if st is None:
            return
        starts.append(st)
        rate_z = baselines[z].rate(min_runs)
        if rate_z is None:
            return
        expected_total += rate_z * max(0.0, (now - st).total_seconds() / 60.0)
    elapsed_s = (now - min(starts)).total_seconds()
    if elapsed_s <= 0:
        return
    stamps = [s.get("flow_start_l") for s in live.values()]
    if all(isinstance(x, (int, float)) for x in stamps):
        volume = meter_delta(min(float(x) for x in stamps), _read_meter_l(hass, coord))
    else:
        # v1.65 — no cumulative counter: integrate the rate samples covering
        # the window since the earliest start.
        t0 = min(starts).timestamp()
        window = [(t, r) for t, r in getattr(coord, "_flow_rate_buffer", []) or [] if t >= t0]
        volume = round(integrate_volume_l(window), 3) if len(window) >= 2 else None

    # assess_run computes expected = rate x elapsed; feed it the effective
    # rate whose product IS the per-zone-elapsed expected total, so the pure
    # threshold/margin/grace logic applies unchanged. Solo runs reduce to the
    # plain baseline rate exactly.
    effective_rate = expected_total / (elapsed_s / 60.0)
    a = assess_run(volume, elapsed_s, effective_rate, **_assessment_params(cfg))
    if a.verdict != EXCESS:
        return

    for z in zones:
        sessions[z]["leak_flagged"] = True
    auto = bool(cfg.get("leak_auto_shutoff"))
    detail = {
        "zones": zones,
        "volume_l": a.volume_l,
        "expected_l": a.expected_l,
        "excess_l": a.excess_l,
        "auto_shutoff": auto,
        "flagged_at": now.isoformat(),
    }
    _LOGGER.warning("LEAK detected: %s", detail)
    hass.bus.async_fire(EVENT_LEAK_DETECTED, detail)

    if auto:
        lockouts = coord.config.setdefault("leak_lockouts", {})
        for z in zones:
            lockouts[z] = {
                "flagged_at": now.isoformat(),
                "volume_l": a.volume_l,
                "expected_l": a.expected_l,
            }
            # The integration's own stop service performs the full teardown
            # (timers, history, session) — never turn the switch off directly.
            await hass.services.async_call(DOMAIN, "stop_zone", {"entity_id": z}, blocking=False)
    await coord.async_save_config()

    names = ", ".join(zones)
    used = f"{a.volume_l:.0f} L" if a.volume_l is not None else "?"
    exp = f"{a.expected_l:.0f} L" if a.expected_l is not None else "?"
    action = (
        "Water was SHUT OFF and the zone is locked out until you clear it."
        if auto
        else "Water is still running — check the yard now."
    )
    if hasattr(coord, "notifier") and coord.notifier is not None:
        await coord.notifier.notify(
            f"Possible irrigation LEAK on {names}: {used} used where about "
            f"{exp} was expected. {action}",
            title="🚨 Irrigation leak suspected",
            category=CATEGORY_CRITICAL,
            event_type="leak_detected",
            extra=detail,
        )
