"""Leak detection from a water flow meter (v1.64) — pure logic, no HA.

The user installs a flow meter on the irrigation supply and points the
integration at its CUMULATIVE total sensor (total liters/gallons delivered,
`state_class: total_increasing` — the shape every common meter integration
exposes). From there:

  * every completed solo run teaches a per-zone baseline (liters per minute,
    median of recent runs — median so one anomalous run cannot drag the
    baseline toward itself);
  * during a run, the meter's readings are compared against the baseline's
    expected volume for the elapsed time. Exceeding it by the configured
    percentage (plus an absolute floor, so a 2 L drift on a 5 L cycle does
    not page anyone) flags a LEAK;
  * the glue layer then notifies at critical priority and, if the user opted
    in, shuts the zone off and locks it out until explicitly cleared.

This module is the decision core: unit conversion, meter-delta handling
(counters reset), baseline learning/serialization, and the excess verdict.
It never touches hass — services.py wires it to real sensors and switches,
mirroring the moisture_gate / run_guard split used everywhere else here.

Design notes that matter:

  * A cumulative counter can RESET (meter reboot, battery swap) or the entity
    can go unavailable mid-run. A negative delta is therefore treated as
    "volume unknown" — the run neither learns nor flags. Fail quiet, not
    fail wrong: a false leak alarm at 3 am erodes exactly the trust that
    makes a real one actionable.
  * Only SOLO runs learn. When two zones overlap, the meter shows their sum
    and attributing it would poison both baselines. Overlapping runs are
    still MONITORED — against the sum of the involved baselines.
  * The verdict during the grace window is NORMAL: pipes pressurize and any
    air purges in the first moments of a cycle, and short elapsed times make
    the rate estimate noisy.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import pairwise
from statistics import median
from typing import Any

# Verdicts
LEARNING = "learning"  # not enough history to judge this zone
NORMAL = "normal"
EXCESS = "excess"
UNKNOWN = "unknown"  # meter reset / unreadable — no judgment possible

# Baseline shape
MAX_SAMPLES = 20  # rolling window per zone
DEFAULT_MIN_RUNS = 3  # runs required before the baseline may judge

# Assessment defaults (config-overridable in the glue layer)
DEFAULT_THRESHOLD_PCT = 30.0
DEFAULT_MIN_MARGIN_L = 8.0
DEFAULT_GRACE_SECONDS = 120

_L_PER: dict[str, float] = {
    "l": 1.0,
    "liter": 1.0,
    "liters": 1.0,
    "litre": 1.0,
    "litres": 1.0,
    "gal": 3.785411784,
    "gallon": 3.785411784,
    "gallons": 3.785411784,
    "m³": 1000.0,
    "m3": 1000.0,
    "ft³": 28.316846592,
    "ft3": 28.316846592,
}


def to_liters(value: Any, unit: str | None) -> float | None:
    """A meter reading in liters, or None when the value/unit is unusable.

    Unknown units return None rather than assuming liters: silently guessing
    a unit would make every later comparison confidently wrong.
    """
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v != v or v in (float("inf"), float("-inf")):  # NaN / inf
        return None
    if v < 0:
        return None
    factor = _L_PER.get((unit or "").strip().lower())
    if factor is None:
        return None
    return v * factor


def meter_delta(start_l: float | None, current_l: float | None) -> float | None:
    """Volume delivered since the run started, or None when unknowable.

    A negative delta means the counter reset mid-run — the true volume is
    unrecoverable, so the caller must treat the run as UNKNOWN rather than
    learn from it or alarm on it.
    """
    if start_l is None or current_l is None:
        return None
    delta = current_l - start_l
    if delta < 0:
        return None
    return delta


@dataclass
class ZoneFlowBaseline:
    """Rolling (liters, minutes) history for one zone."""

    samples: list[tuple[float, float]] = field(default_factory=list)

    def learn(self, liters: float, minutes: float) -> None:
        if liters < 0 or minutes <= 0:
            return
        self.samples.append((round(float(liters), 3), round(float(minutes), 3)))
        if len(self.samples) > MAX_SAMPLES:
            del self.samples[: len(self.samples) - MAX_SAMPLES]

    def rate(self, min_runs: int = DEFAULT_MIN_RUNS) -> float | None:
        """Median liters-per-minute, or None while still learning.

        Median of per-run rates (not total/total): each run votes once, so a
        single long anomalous run cannot outweigh several normal short ones.
        """
        if len(self.samples) < max(1, int(min_runs)):
            return None
        rates = [liters / minutes for liters, minutes in self.samples if minutes > 0]
        if not rates:
            return None
        return median(rates)


def serialize_baselines(baselines: dict[str, ZoneFlowBaseline]) -> dict[str, Any]:
    return {zone: {"samples": [list(s) for s in b.samples]} for zone, b in baselines.items()}


def deserialize_baselines(raw: Any) -> dict[str, ZoneFlowBaseline]:
    """Rebuild baselines from the config blob; malformed entries are dropped
    (a corrupt sample must not take leak detection down with it)."""
    out: dict[str, ZoneFlowBaseline] = {}
    if not isinstance(raw, dict):
        return out
    for zone, blob in raw.items():
        if not isinstance(zone, str) or not isinstance(blob, dict):
            continue
        b = ZoneFlowBaseline()
        samples = blob.get("samples")
        if isinstance(samples, list):
            for s in samples:
                if (
                    isinstance(s, (list, tuple))
                    and len(s) == 2
                    and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in s)
                ):
                    b.learn(float(s[0]), float(s[1]))
        if b.samples:
            out[zone] = b
    return out


@dataclass(frozen=True)
class FlowAssessment:
    verdict: str  # LEARNING / NORMAL / EXCESS / UNKNOWN
    volume_l: float | None = None
    expected_l: float | None = None
    excess_l: float | None = None


def assess_run(
    volume_l: float | None,
    elapsed_seconds: float,
    expected_rate_l_min: float | None,
    *,
    threshold_pct: float = DEFAULT_THRESHOLD_PCT,
    min_margin_l: float = DEFAULT_MIN_MARGIN_L,
    grace_seconds: float = DEFAULT_GRACE_SECONDS,
) -> FlowAssessment:
    """Judge a run in progress (or just ended) against its expected volume.

    EXCESS requires BOTH the percentage threshold and the absolute margin:
    the percentage scales with the zone, the margin keeps micro-zones (a 5 L
    drip cycle 40% over is 2 L — noise, not a leak) from paging anyone.
    """
    if volume_l is None:
        return FlowAssessment(UNKNOWN)
    if expected_rate_l_min is None:
        return FlowAssessment(LEARNING, volume_l=volume_l)
    if elapsed_seconds < max(0.0, grace_seconds):
        return FlowAssessment(NORMAL, volume_l=volume_l)
    expected = expected_rate_l_min * (elapsed_seconds / 60.0)
    limit = expected * (1.0 + max(0.0, threshold_pct) / 100.0)
    if volume_l > limit and (volume_l - expected) >= max(0.0, min_margin_l):
        return FlowAssessment(
            EXCESS,
            volume_l=volume_l,
            expected_l=round(expected, 2),
            excess_l=round(volume_l - expected, 2),
        )
    return FlowAssessment(NORMAL, volume_l=volume_l, expected_l=round(expected, 2))


def combined_rate(
    zones: list[str],
    baselines: dict[str, ZoneFlowBaseline],
    min_runs: int = DEFAULT_MIN_RUNS,
) -> float | None:
    """Summed expected rate for concurrently running zones.

    If ANY running zone lacks a baseline the combination is None (LEARNING):
    judging the total against a partial sum would flag the unlearned zone's
    entire legitimate flow as excess.
    """
    total = 0.0
    for zone in zones:
        b = baselines.get(zone)
        rate = b.rate(min_runs) if b is not None else None
        if rate is None:
            return None
        total += rate
    return total if zones else None


# ── v1.65: flow-RATE monitoring (instantaneous L/min sensor) ─────────
#
# A rate sensor changes what is knowable. Volume comes from integrating the
# rate over the run (no cumulative counter needed), and the steady-state rate
# itself becomes the health signal: a burst emitter pushes it HIGH, a clogged
# line or half-open valve pulls it LOW. Both are worth a flag at a few percent
# — long before the 30% leak threshold would notice anything.

RATE_LOW = "low"
RATE_HIGH = "high"

DEFAULT_DEVIATION_PCT = 5.0  # user asked for 3-5; default to the forgiving end
# A deviation verdict needs a real sample base: fewer than this many readings
# in the steady window and the average is noise, not signal.
MIN_STEADY_SAMPLES = 5

_L_MIN_PER: dict[str, float] = {
    "l/min": 1.0,
    "lpm": 1.0,
    "l/m": 1.0,
    "l/h": 1.0 / 60.0,
    "l/hr": 1.0 / 60.0,
    "m³/h": 1000.0 / 60.0,
    "m3/h": 1000.0 / 60.0,
    "m³/hr": 1000.0 / 60.0,
    "gal/min": 3.785411784,
    "gpm": 3.785411784,
    "gal/h": 3.785411784 / 60.0,
    "gal/hr": 3.785411784 / 60.0,
}


def rate_to_l_min(value: Any, unit: str | None) -> float | None:
    """A flow-rate reading in liters/minute, or None when unusable.

    Same unknown-unit stance as to_liters: refuse rather than guess."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v != v or v in (float("inf"), float("-inf")) or v < 0:
        return None
    factor = _L_MIN_PER.get((unit or "").strip().lower())
    if factor is None:
        return None
    return v * factor


def integrate_volume_l(samples: list[tuple[float, float]]) -> float:
    """Trapezoidal volume (liters) from (epoch_seconds, rate_l_min) samples.

    Zigbee meters report on change, so spacing is irregular — the trapezoid
    handles that. Out-of-order or duplicate timestamps contribute nothing
    rather than negative volume."""
    total = 0.0
    for (t0, r0), (t1, r1) in pairwise(samples):
        dt_min = (t1 - t0) / 60.0
        if dt_min > 0:
            total += (r0 + r1) / 2.0 * dt_min
    return total


def steady_rate_l_min(
    samples: list[tuple[float, float]],
    *,
    grace_seconds: float = DEFAULT_GRACE_SECONDS,
    min_samples: int = MIN_STEADY_SAMPLES,
) -> float | None:
    """Time-weighted mean rate over the run's STEADY window, or None.

    The steady window drops everything inside the grace period (pipes filling,
    pressure ramping) so a 3-5% judgment isn't polluted by the one part of the
    cycle that is legitimately abnormal. Time-weighted, because a meter that
    reports on change would otherwise over-count chatty moments."""
    if not samples:
        return None
    start = samples[0][0]
    steady = [(t, r) for t, r in samples if t - start >= grace_seconds]
    if len(steady) < max(2, min_samples):
        return None
    weighted = 0.0
    span = 0.0
    for (t0, r0), (t1, r1) in pairwise(steady):
        dt = t1 - t0
        if dt > 0:
            weighted += (r0 + r1) / 2.0 * dt
            span += dt
    if span <= 0:
        return None
    return weighted / span


@dataclass(frozen=True)
class RateDeviation:
    verdict: str  # NORMAL / RATE_LOW / RATE_HIGH / LEARNING / UNKNOWN
    rate_l_min: float | None = None
    baseline_l_min: float | None = None
    deviation_pct: float | None = None


def assess_rate(
    steady_l_min: float | None,
    baseline_l_min: float | None,
    *,
    low_pct: float = DEFAULT_DEVIATION_PCT,
    high_pct: float = DEFAULT_DEVIATION_PCT,
) -> RateDeviation:
    """Judge a run's steady rate against the zone's learned normal.

    LOW and HIGH thresholds are independent: a drip zone might tolerate 10%
    low (emitters age) while 3% high already means a popped emitter."""
    if steady_l_min is None:
        return RateDeviation(UNKNOWN)
    if baseline_l_min is None or baseline_l_min <= 0:
        return RateDeviation(LEARNING, rate_l_min=round(steady_l_min, 3))
    dev = (steady_l_min - baseline_l_min) / baseline_l_min * 100.0
    verdict = NORMAL
    if dev <= -abs(low_pct):
        verdict = RATE_LOW
    elif dev >= abs(high_pct):
        verdict = RATE_HIGH
    return RateDeviation(
        verdict,
        rate_l_min=round(steady_l_min, 3),
        baseline_l_min=round(baseline_l_min, 3),
        deviation_pct=round(dev, 2),
    )


# ── monthly consumption ──────────────────────────────────────────────

_KEEP_MONTHS = 24


def month_key(dt) -> str:
    """A datetime → 'YYYY-MM' bucket key."""
    return f"{dt.year:04d}-{dt.month:02d}"


def add_monthly_volume(monthly: Any, key: str, liters: float) -> dict[str, float]:
    """Fold a run's liters into its month, pruning beyond the retention window.

    Returns a NEW dict (the caller owns persistence). Malformed input starts
    fresh rather than crashing consumption tracking forever."""
    out: dict[str, float] = {}
    if isinstance(monthly, dict):
        for k, v in monthly.items():
            if isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool):
                out[k] = float(v)
    if liters > 0:
        out[key] = round(out.get(key, 0.0) + liters, 3)
    for stale in sorted(out)[:-_KEEP_MONTHS] if len(out) > _KEEP_MONTHS else []:
        del out[stale]
    return out


# Display conversion — the user picks liters or gallons once; every surface
# converts from the internal liters automatically.
_DISPLAY = {
    "L": ("L", 1.0),
    "gal": ("gal", 1.0 / 3.785411784),
}


def display_volume(liters: float | None, unit: str) -> tuple[float | None, str]:
    """(value, unit-label) in the user's chosen display unit. Unknown unit
    falls back to liters — data shown in the wrong-but-labeled unit beats no
    data."""
    label, factor = _DISPLAY.get(unit, _DISPLAY["L"])
    if liters is None:
        return None, label
    return round(liters * factor, 2), label
