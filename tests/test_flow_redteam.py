"""Red-team checks for leak detection and flow-rate monitoring.

Invalid meter readings, corrupt config, out-of-range service payloads, and
non-admin callers must not crash the monitor, teach a false baseline, or
change leak state.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

vol = pytest.importorskip("voluptuous")
pytest.importorskip("homeassistant.const")

from custom_components.complete_irrigation.const import DOMAIN  # noqa: E402
from custom_components.complete_irrigation.flow_monitor import (  # noqa: E402
    UNKNOWN,
    assess_rate,
    assess_run,
    deserialize_baselines,
    integrate_volume_l,
    meter_delta,
    rate_to_l_min,
    to_liters,
)
from custom_components.complete_irrigation.services import (  # noqa: E402
    _CLEAR_LEAK_LOCKOUT_SCHEMA,
    _RESET_FLOW_BASELINES_SCHEMA,
    _RUN_ZONE_SCHEMA,
    _SET_LEAK_CONFIG_SCHEMA,
    handle_clear_leak_lockout,
    handle_reset_flow_baselines,
    handle_run_zone,
    handle_set_leak_config,
)

Z = "switch.zone_a"


# ── invalid meter / math inputs ──────────────────────────────────────


@pytest.mark.parametrize(
    "value,unit",
    [
        ("nan", "L"),
        ("inf", "L"),
        ("-inf", "L"),
        (float("nan"), "L"),
        (float("inf"), "gal"),
        (-1, "L"),
        ("not-a-number", "L"),
        (None, "L"),
        (10, "furlongs"),
        (10, None),
        ("", "L"),
        ({"v": 1}, "L"),
    ],
)
def test_unusable_cumulative_readings_are_unknown(value, unit):
    assert to_liters(value, unit) is None


@pytest.mark.parametrize(
    "value,unit",
    [
        ("nan", "L/min"),
        (float("inf"), "L/min"),
        (-0.1, "L/min"),
        ("nope", "gpm"),
        (3, "mph"),
        (3, None),
        (None, "L/min"),
    ],
)
def test_unusable_rate_readings_are_unknown(value, unit):
    assert rate_to_l_min(value, unit) is None


def test_meter_reset_and_missing_endpoints_are_unknown():
    assert meter_delta(100.0, 90.0) is None
    assert meter_delta(None, 10.0) is None
    assert meter_delta(10.0, None) is None


def test_assess_run_unknown_volume_never_flags():
    assert assess_run(None, 600, 10.0).verdict == UNKNOWN


def test_assess_rate_rejects_non_positive_baseline():
    assert assess_rate(10.0, 0.0).verdict != "high"
    assert assess_rate(10.0, -5.0).verdict != "low"


def test_corrupt_baselines_are_dropped_not_fatal():
    assert deserialize_baselines(None) == {}
    assert deserialize_baselines("nope") == {}
    assert deserialize_baselines({1: {"samples": [[1, 1]]}}) == {}
    assert deserialize_baselines({Z: "bad"}) == {}
    assert deserialize_baselines({Z: {"samples": [["x", 1], [1], None, [True, 2]]}}) == {}


def test_integration_ignores_out_of_order_and_duplicate_stamps():
    # Duplicate and reversed timestamps contribute nothing rather than
    # inventing negative volume.
    assert integrate_volume_l([(10, 6.0), (10, 6.0), (5, 6.0)]) == 0.0


# ── service schemas reject invalid payloads ──────────────────────────


@pytest.mark.parametrize(
    "payload",
    [
        {"flow_sensor": "not an entity"},
        {"flow_rate_sensor": "also not an entity"},
        {"leak_threshold_pct": 4},
        {"leak_threshold_pct": 501},
        {"leak_threshold_pct": "high"},
        {"leak_min_margin_l": -1},
        {"leak_min_margin_l": 1001},
        {"leak_grace_seconds": -1},
        {"leak_grace_seconds": 1801},
        {"leak_min_runs": 0},
        {"leak_min_runs": 21},
        {"flow_deviation_low_pct": 0},
        {"flow_deviation_high_pct": 51},
        {"flow_display_unit": "m3"},
        {"leak_detection_enabled": "maybe"},
        {"unexpected": True},
    ],
)
def test_set_leak_config_schema_rejects_invalid_payloads(payload):
    with pytest.raises(vol.Invalid):
        _SET_LEAK_CONFIG_SCHEMA(payload)


def test_set_leak_config_schema_accepts_empty_sensor_to_clear():
    assert _SET_LEAK_CONFIG_SCHEMA({"flow_sensor": ""})["flow_sensor"] == ""
    assert _SET_LEAK_CONFIG_SCHEMA({"flow_rate_sensor": ""})["flow_rate_sensor"] == ""


@pytest.mark.parametrize(
    "schema,payload",
    [
        (_CLEAR_LEAK_LOCKOUT_SCHEMA, {"entity_id": "not-an-entity"}),
        (_CLEAR_LEAK_LOCKOUT_SCHEMA, {"entity_id": ""}),
        (_RESET_FLOW_BASELINES_SCHEMA, {"entity_id": "not-an-entity"}),
        (_RUN_ZONE_SCHEMA, {"entity_id": Z, "minutes": 0}),
        (_RUN_ZONE_SCHEMA, {"entity_id": Z, "minutes": 481}),
        (_RUN_ZONE_SCHEMA, {"entity_id": "bad", "minutes": 10}),
        (_RUN_ZONE_SCHEMA, {"minutes": 10}),
    ],
)
def test_leak_related_schemas_reject_invalid_payloads(schema, payload):
    with pytest.raises(vol.Invalid):
        schema(payload)


# ── non-admin callers ────────────────────────────────────────────────


class _User:
    def __init__(self, is_admin: bool) -> None:
        self.is_admin = is_admin


class _Auth:
    def __init__(self) -> None:
        self.users = {
            "admin": _User(True),
            "guest": _User(False),
        }

    async def async_get_user(self, user_id):
        return self.users.get(user_id)


class _Coord:
    def __init__(self) -> None:
        self.config = {
            "leak_lockouts": {Z: {"flagged_at": "now"}},
            "flow_baselines": {Z: {"samples": [[10.0, 1.0]]}},
            "flow_sensor": "sensor.meter",
            "leak_detection_enabled": True,
        }
        self.saves = 0

    async def async_save_config(self) -> None:
        self.saves += 1


def _hass(coord: _Coord):
    hass = MagicMock()
    hass.auth = _Auth()
    hass.data = {DOMAIN: {"entry": {"coordinator": coord, "zones": [Z]}}}
    hass.services.async_call = AsyncMock()
    return hass


def _call(data, user_id):
    return SimpleNamespace(
        data=data,
        domain=DOMAIN,
        service="set_leak_config",
        context=SimpleNamespace(user_id=user_id),
    )


@pytest.mark.asyncio
async def test_non_admin_cannot_change_leak_config(monkeypatch):
    coord = _Coord()
    hass = _hass(coord)
    monkeypatch.setattr(
        "custom_components.complete_irrigation.flow_glue.async_arm_flow_monitor",
        lambda *_a, **_k: None,
    )
    await handle_set_leak_config(
        hass, _call({"leak_detection_enabled": False, "leak_auto_shutoff": False}, "guest")
    )
    assert coord.config["leak_detection_enabled"] is True
    assert coord.saves == 0


@pytest.mark.asyncio
async def test_non_admin_cannot_clear_leak_lockout():
    coord = _Coord()
    hass = _hass(coord)
    await handle_clear_leak_lockout(hass, _call({"entity_id": Z}, "guest"))
    assert Z in coord.config["leak_lockouts"]
    assert coord.saves == 0


@pytest.mark.asyncio
async def test_non_admin_cannot_reset_flow_baselines():
    coord = _Coord()
    hass = _hass(coord)
    await handle_reset_flow_baselines(hass, _call({"entity_id": Z}, "guest"))
    assert Z in coord.config["flow_baselines"]
    assert coord.saves == 0


@pytest.mark.asyncio
async def test_admin_can_clear_leak_lockout_and_reset_baselines():
    coord = _Coord()
    hass = _hass(coord)
    await handle_clear_leak_lockout(hass, _call({"entity_id": Z}, "admin"))
    assert Z not in coord.config["leak_lockouts"]
    await handle_reset_flow_baselines(hass, _call({"entity_id": Z}, "admin"))
    assert Z not in coord.config["flow_baselines"]
    assert coord.saves == 2


@pytest.mark.asyncio
async def test_system_context_can_still_clear_lockout():
    # No user_id: HA automation / the integration itself. Same rule as
    # the other unconditional admin gates.
    coord = _Coord()
    hass = _hass(coord)
    await handle_clear_leak_lockout(hass, _call({}, None))
    assert coord.config["leak_lockouts"] == {}


@pytest.mark.asyncio
async def test_non_admin_cannot_bypass_leak_lockout_with_ignore_flag():
    coord = _Coord()
    hass = _hass(coord)
    await handle_run_zone(
        hass,
        _call({"entity_id": Z, "minutes": 5, "ignore_leak_lockout": True}, "guest"),
    )
    hass.services.async_call.assert_not_called()
    assert Z in coord.config["leak_lockouts"]


@pytest.mark.asyncio
async def test_unknown_user_is_treated_as_non_admin():
    coord = _Coord()
    hass = _hass(coord)
    await handle_set_leak_config(hass, _call({"leak_auto_shutoff": True}, "nobody"))
    assert "leak_auto_shutoff" not in coord.config
    assert coord.saves == 0
