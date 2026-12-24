"""flow_monitor (v1.64) — the leak-detection decision core.

The stakes are asymmetric in both directions: a missed leak wastes water for
weeks, and a false 3 am "EMERGENCY" alarm teaches the user to ignore the real
one. So these tests pin the quiet-failure paths (meter reset, unknown unit,
unlearned zone) as hard as the detection path.
"""

from __future__ import annotations

from custom_components.complete_irrigation.flow_monitor import (
    EXCESS,
    LEARNING,
    NORMAL,
    UNKNOWN,
    ZoneFlowBaseline,
    assess_run,
    combined_rate,
    deserialize_baselines,
    meter_delta,
    serialize_baselines,
    to_liters,
)

Z = "switch.back_yard_grass_blue"


# ── unit conversion ──────────────────────────────────────────────────


def test_liters_pass_through_and_gallons_convert():
    assert to_liters(10, "L") == 10.0
    assert abs(to_liters(10, "gal") - 37.854) < 0.01
    assert to_liters(1, "m³") == 1000.0


def test_unknown_unit_returns_none_rather_than_guessing():
    assert to_liters(10, "furlongs") is None
    assert to_liters(10, None) is None
    assert to_liters(10, "") is None


def test_garbage_values_return_none():
    for bad in ("unavailable", "unknown", None, "", float("nan"), float("inf")):
        assert to_liters(bad, "L") is None, bad


# ── meter delta ──────────────────────────────────────────────────────


def test_normal_delta():
    assert meter_delta(1000.0, 1042.5) == 42.5


def test_counter_reset_returns_none_not_a_negative_volume():
    """Meter rebooted mid-run: current < start. The true volume is gone —
    UNKNOWN, never a flag and never a learned sample."""
    assert meter_delta(1000.0, 3.2) is None


def test_unreadable_endpoints_return_none():
    assert meter_delta(None, 50.0) is None
    assert meter_delta(50.0, None) is None


# ── baseline learning ────────────────────────────────────────────────


def test_baseline_learns_and_reports_median_rate():
    b = ZoneFlowBaseline()
    for liters, minutes in ((100, 10), (110, 10), (90, 10)):
        b.learn(liters, minutes)
    assert b.rate(min_runs=3) == 10.0  # median of 10, 11, 9


def test_baseline_refuses_to_judge_before_min_runs():
    b = ZoneFlowBaseline()
    b.learn(100, 10)
    b.learn(100, 10)
    assert b.rate(min_runs=3) is None


def test_one_anomalous_run_cannot_drag_the_median():
    b = ZoneFlowBaseline()
    for _ in range(4):
        b.learn(100, 10)
    b.learn(500, 10)  # the leak run that slipped in before detection
    assert b.rate() == 10.0  # median still the honest rate


def test_rolling_window_is_capped():
    b = ZoneFlowBaseline()
    for i in range(50):
        b.learn(100 + i, 10)
    assert len(b.samples) == 20
    assert b.samples[-1] == (149.0, 10.0)  # newest kept, oldest dropped


def test_nonsense_samples_are_ignored():
    b = ZoneFlowBaseline()
    b.learn(-5, 10)
    b.learn(100, 0)
    b.learn(100, -1)
    assert b.samples == []


# ── serialization round-trip (this lives in the config blob) ─────────


def test_baselines_round_trip():
    b = ZoneFlowBaseline()
    b.learn(100, 10)
    b.learn(120, 12)
    raw = serialize_baselines({Z: b})
    back = deserialize_baselines(raw)
    assert back[Z].samples == b.samples


def test_corrupt_blob_is_dropped_not_fatal():
    raw = {
        Z: {"samples": [[100, 10], ["junk", 10], [50], None, [10, True]]},
        42: {"samples": [[1, 1]]},
        "switch.other": "not-a-dict",
    }
    out = deserialize_baselines(raw)
    assert out[Z].samples == [(100.0, 10.0)]
    assert 42 not in out and "switch.other" not in out
    assert deserialize_baselines(None) == {}
    assert deserialize_baselines([1, 2]) == {}


# ── the verdict ──────────────────────────────────────────────────────


def _rate10() -> float:
    return 10.0  # liters per minute


def test_normal_run_is_normal():
    # 10 min elapsed at rate 10 → expect 100 L; actual 105 L is fine
    a = assess_run(105.0, 600, _rate10())
    assert a.verdict == NORMAL
    assert a.expected_l == 100.0


def test_excess_needs_the_percentage_threshold():
    # 129 L on 100 expected = +29% < 30% threshold → normal
    assert assess_run(129.0, 600, _rate10()).verdict == NORMAL
    # 140 L = +40% and 40 L over the 8 L margin → excess
    a = assess_run(140.0, 600, _rate10())
    assert a.verdict == EXCESS
    assert a.excess_l == 40.0


def test_excess_also_needs_the_absolute_margin():
    """A micro-zone 50% over is liters, not a leak. rate 0.5 L/min, 10 min:
    expected 5 L, actual 7.5 L = +50% but only 2.5 L over → NORMAL."""
    assert assess_run(7.5, 600, 0.5).verdict == NORMAL
    # same percentage on a real zone clears the margin → EXCESS
    assert assess_run(150.0, 600, _rate10()).verdict == EXCESS


def test_grace_window_never_flags():
    """Pipes pressurizing at cycle start look like a burst; the first two
    minutes are judgment-free."""
    a = assess_run(60.0, 60, _rate10())  # 6x expected, but 60s elapsed
    assert a.verdict == NORMAL


def test_unlearned_zone_reports_learning_not_excess():
    a = assess_run(500.0, 600, None)
    assert a.verdict == LEARNING
    assert a.volume_l == 500.0


def test_unknown_volume_reports_unknown():
    assert assess_run(None, 600, _rate10()).verdict == UNKNOWN


def test_threshold_and_margin_are_tunable():
    # 115 L on 100 expected: default 30% → normal; 10% threshold → excess
    assert assess_run(115.0, 600, _rate10()).verdict == NORMAL
    a = assess_run(115.0, 600, _rate10(), threshold_pct=10.0, min_margin_l=5.0)
    assert a.verdict == EXCESS


# ── concurrent zones ─────────────────────────────────────────────────


def _learned(rate: float) -> ZoneFlowBaseline:
    b = ZoneFlowBaseline()
    for _ in range(3):
        b.learn(rate * 10, 10)
    return b


def test_combined_rate_sums_learned_zones():
    baselines = {Z: _learned(10.0), "switch.front": _learned(4.0)}
    assert combined_rate([Z, "switch.front"], baselines) == 14.0


def test_combined_rate_is_none_when_any_zone_is_unlearned():
    """Judging the meter total against a partial sum would flag the
    unlearned zone's whole legitimate flow as a leak."""
    baselines = {Z: _learned(10.0)}
    assert combined_rate([Z, "switch.front"], baselines) is None
    assert combined_rate([], baselines) is None


# ── v1.65: flow-RATE monitoring ──────────────────────────────────────


def test_rate_units_convert_to_l_min():
    from custom_components.complete_irrigation.flow_monitor import rate_to_l_min

    assert rate_to_l_min(10, "L/min") == 10.0
    assert rate_to_l_min(60, "L/h") == 1.0
    assert abs(rate_to_l_min(1, "gal/min") - 3.785) < 0.001
    assert abs(rate_to_l_min(0.6, "m³/h") - 10.0) < 0.001
    assert rate_to_l_min(10, "bogons/s") is None
    assert rate_to_l_min(-1, "L/min") is None  # a meter cannot flow backward
    assert rate_to_l_min("unavailable", "L/min") is None


def test_trapezoid_integration_handles_irregular_spacing():
    from custom_components.complete_irrigation.flow_monitor import integrate_volume_l

    # 10 L/min steady for 60s, reported irregularly → 10 L
    samples = [(0, 10.0), (13, 10.0), (30, 10.0), (60, 10.0)]
    assert abs(integrate_volume_l(samples) - 10.0) < 0.001
    # ramp 0→10 over 60s → 5 L
    assert abs(integrate_volume_l([(0, 0.0), (60, 10.0)]) - 5.0) < 0.001
    # out-of-order/duplicate stamps contribute nothing, never negative volume
    assert integrate_volume_l([(60, 10.0), (0, 10.0)]) == 0.0
    assert integrate_volume_l([(0, 10.0)]) == 0.0
    assert integrate_volume_l([]) == 0.0


def test_steady_rate_drops_the_grace_window():
    from custom_components.complete_irrigation.flow_monitor import steady_rate_l_min

    # huge fill spike inside grace, then steady 10 — the spike must not count
    samples = [(0, 40.0), (30, 25.0)] + [(120 + i * 30, 10.0) for i in range(8)]
    assert abs(steady_rate_l_min(samples) - 10.0) < 0.001


def test_steady_rate_refuses_thin_evidence():
    from custom_components.complete_irrigation.flow_monitor import steady_rate_l_min

    samples = [(0, 10.0), (130, 10.0), (140, 10.0)]  # only 2 post-grace
    assert steady_rate_l_min(samples) is None
    assert steady_rate_l_min([]) is None


def test_steady_rate_is_time_weighted_not_sample_weighted():
    from custom_components.complete_irrigation.flow_monitor import steady_rate_l_min

    # 5 chatty seconds at 20 then a long quiet hold at 10: a naive mean of
    # samples would land near 15; time-weighting must land near 10.
    chatty = [(120 + i, 20.0) for i in range(5)]
    hold = [(125, 10.0), (725, 10.0)]
    r = steady_rate_l_min([(0, 0.0), *chatty, *hold])
    assert r is not None and r < 11.0


def test_rate_deviation_verdicts():
    from custom_components.complete_irrigation.flow_monitor import (
        RATE_HIGH,
        RATE_LOW,
        assess_rate,
    )

    assert assess_rate(10.0, 10.0).verdict == NORMAL
    assert assess_rate(10.3, 10.0).verdict == NORMAL  # +3% inside default 5
    a = assess_rate(10.6, 10.0)
    assert a.verdict == RATE_HIGH and a.deviation_pct == 6.0
    a = assess_rate(9.4, 10.0)
    assert a.verdict == RATE_LOW and a.deviation_pct == -6.0
    # user's 3% ask: tighten and the same readings flag
    assert assess_rate(10.4, 10.0, high_pct=3.0).verdict == RATE_HIGH
    assert assess_rate(9.6, 10.0, low_pct=3.0).verdict == RATE_LOW


def test_rate_deviation_learning_and_unknown():
    from custom_components.complete_irrigation.flow_monitor import assess_rate

    assert assess_rate(None, 10.0).verdict == UNKNOWN
    assert assess_rate(10.0, None).verdict == LEARNING
    assert assess_rate(10.0, 0.0).verdict == LEARNING


def test_asymmetric_thresholds_are_independent():
    from custom_components.complete_irrigation.flow_monitor import (
        RATE_HIGH,
        assess_rate,
    )

    # drip zone: tolerate 10% low, flag 3% high
    assert assess_rate(9.2, 10.0, low_pct=10.0, high_pct=3.0).verdict == NORMAL
    assert assess_rate(10.35, 10.0, low_pct=10.0, high_pct=3.0).verdict == RATE_HIGH


def test_monthly_accumulation_and_retention():
    from custom_components.complete_irrigation.flow_monitor import add_monthly_volume

    m = add_monthly_volume({}, "2026-08", 100.0)
    m = add_monthly_volume(m, "2026-08", 50.5)
    assert m["2026-08"] == 150.5
    # corrupt input starts fresh instead of crashing tracking forever
    assert add_monthly_volume("garbage", "2026-08", 10.0) == {"2026-08": 10.0}
    assert add_monthly_volume({"2026-07": "junk"}, "2026-08", 10.0) == {"2026-08": 10.0}
    # retention: 24 months kept, oldest pruned
    m = {}
    for y in (2024, 2025):
        for mo in range(1, 13):
            m = add_monthly_volume(m, f"{y}-{mo:02d}", 10.0)
    m = add_monthly_volume(m, "2026-01", 10.0)
    assert len(m) == 24
    assert "2024-01" not in m and "2026-01" in m


def test_display_unit_conversion():
    from custom_components.complete_irrigation.flow_monitor import display_volume

    assert display_volume(100.0, "L") == (100.0, "L")
    v, unit = display_volume(378.541, "gal")
    assert unit == "gal" and abs(v - 100.0) < 0.01
    assert display_volume(None, "gal") == (None, "gal")
    # unknown unit falls back to liters, correctly labeled
    assert display_volume(50.0, "hogsheads") == (50.0, "L")
