"""Freeze pause: skip non-birdbath schedules at or below the threshold.

Needs Home Assistant importable (coordinator uses homeassistant.util.dt).
Skips on a bare box, same as the other coordinator tests.
"""

from __future__ import annotations

from datetime import time, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("homeassistant.util.dt")

from homeassistant.util import dt as dt_util

from custom_components.complete_irrigation.binary_sensor import FreezePauseBinarySensor
from custom_components.complete_irrigation.const import (
    DEFAULT_FREEZE_PAUSE_ENABLED,
    DEFAULT_FREEZE_THRESHOLD_F,
    DOMAIN,
    FREEZE_EXEMPT_BIRDBATH_ZONE,
)
from custom_components.complete_irrigation.coordinator import ScheduleCoordinator
from custom_components.complete_irrigation.run_history import (
    SOURCE_MANUAL,
    SOURCE_SCHEDULED,
    STATUS_ABORTED,
    STATUS_SKIPPED,
)
from custom_components.complete_irrigation.schedule import Schedule
from custom_components.complete_irrigation.services import (
    _SET_WEATHER_CONFIG_SCHEMA,
    handle_set_weather_config,
)
from custom_components.complete_irrigation.weather_gate import (
    FREEZE_PAUSE_REASON,
    FREEZE_STOP_REASON,
)


def _coord(**config) -> ScheduleCoordinator:
    coord = ScheduleCoordinator(MagicMock(), "test-entry")
    coord._config.update(config)
    coord._hass.async_create_task = lambda coro: coro.close()
    coord.async_save_config = AsyncMock()
    coord.async_save_run_history = AsyncMock()
    coord.notifier = None
    return coord


def _state(value, **attrs) -> MagicMock:
    state = MagicMock()
    state.state = value
    state.attributes = dict(attrs)
    return state


def _daily(name: str, zone: str, *, hour: int, minute: int, **overrides) -> Schedule:
    fields = {
        "id": name,
        "name": name,
        "zone_entity_id": zone,
        "start_time": time(hour, minute),
        "duration_minutes": 10,
        "weekdays": (0, 1, 2, 3, 4, 5, 6),
    }
    fields.update(overrides)
    return Schedule(**fields)


def _aware(year, month, day, hour, minute):
    return dt_util.now().replace(
        year=year, month=month, day=day, hour=hour, minute=minute, second=0, microsecond=0
    )


def _bind_temp(coord, value, unit="°F", entity="sensor.outdoor_air_temperature"):
    coord._config["temperature_sensor"] = entity
    coord._hass.states.get.side_effect = lambda eid: (
        _state(value, unit_of_measurement=unit, friendly_name=eid) if eid == entity else None
    )


async def test_defaults_are_enabled_at_34f_without_stored_keys():
    coord = _coord()
    assert "freeze_pause_enabled" not in coord.config
    assert "freeze_threshold_f" not in coord.config
    assert coord.freeze_pause_enabled() is DEFAULT_FREEZE_PAUSE_ENABLED is True
    assert coord.freeze_threshold_f() == DEFAULT_FREEZE_THRESHOLD_F == 34.0


async def test_celsius_reading_at_or_below_34f_pauses():
    coord = _coord()
    # 1.0 C = 33.8 F
    _bind_temp(coord, "1.0", "°C")
    await coord._refresh_freeze_pause()
    assert coord.freeze_pause_active() is True
    assert coord.freeze_public_state()["temperature_f"] == pytest.approx(33.8)


async def test_celsius_reading_above_34f_does_not_pause():
    coord = _coord()
    # 2.0 C = 35.6 F
    _bind_temp(coord, "2.0", "°C")
    await coord._refresh_freeze_pause()
    assert coord.freeze_pause_active() is False


async def test_unavailable_sensor_fails_open_and_warns(caplog):
    coord = _coord(temperature_sensor="sensor.outdoor_air_temperature")
    coord._hass.states.get.return_value = _state("unavailable")
    with caplog.at_level("WARNING"):
        await coord._refresh_freeze_pause()
        await coord._refresh_freeze_pause()
    assert coord.freeze_pause_active() is False
    warnings = [rec for rec in caplog.records if "Freeze pause" in rec.message]
    assert len(warnings) == 1
    assert "fail open" in warnings[0].message


async def test_non_numeric_sensor_fails_open(caplog):
    coord = _coord()
    _bind_temp(coord, "cold")
    with caplog.at_level("WARNING"):
        await coord._refresh_freeze_pause()
    assert coord.freeze_pause_active() is False
    assert any("fail open" in rec.message for rec in caplog.records)


async def test_freeze_skips_every_schedule_except_birdbath():
    coord = _coord()
    _bind_temp(coord, "34")
    await coord._refresh_freeze_pause()
    now = _aware(2026, 5, 18, 6, 1)
    last = now - timedelta(minutes=2)
    lawn = _daily(
        "lawn",
        "switch.front_lawn",
        hour=6,
        minute=0,
        ignore_rain_lockout=True,
        ignore_wind=True,
        ignore_hot_weather=True,
    )
    bath = _daily("Bird Bath", FREEZE_EXEMPT_BIRDBATH_ZONE, hour=6, minute=0)
    named = _daily("birdbath refill", "switch.fountain", hour=6, minute=0)
    coord.schedule_store.add(lawn)
    coord.schedule_store.add(bath)
    coord.schedule_store.add(named)
    before = [sched.to_dict() for sched in coord.schedule_store.all()]

    await coord._record_freeze_skips(coord.schedule_store.enabled_schedules(), last, now, None)

    skipped = [rec for rec in coord.run_history.all() if rec.status == STATUS_SKIPPED]
    assert [rec.zone_entity_id for rec in skipped] == ["switch.front_lawn"]
    assert skipped[0].reason == FREEZE_PAUSE_REASON
    assert skipped[0].triggers["freeze_pause"]["threshold_f"] == 34.0
    # Birdbath schedules, including one identified by name, are not skipped.
    assert coord._run_freeze_exempt(
        SimpleNamespace(
            schedule_id="Bird Bath",
            schedule_name="Bird Bath",
            zone_entity_id=FREEZE_EXEMPT_BIRDBATH_ZONE,
        )
    )
    assert coord._zone_freeze_exempt("switch.fountain", "birdbath refill")
    # Schedule storage is unchanged.
    assert [sched.to_dict() for sched in coord.schedule_store.all()] == before
    listed = sorted(sched.name for sched in coord.schedule_store.all())
    assert listed == ["Bird Bath", "birdbath refill", "lawn"]


async def test_skipped_freeze_run_is_ledgered_and_not_made_up():
    coord = _coord()
    _bind_temp(coord, "30")
    await coord._refresh_freeze_pause()
    now = _aware(2026, 5, 18, 6, 1)
    last = now - timedelta(minutes=2)
    coord.schedule_store.add(_daily("lawn", "switch.front_lawn", hour=6, minute=0))
    await coord._record_freeze_skips(coord.schedule_store.enabled_schedules(), last, now, None)
    ledger = coord.config.get("fired_occurrences") or {}
    assert ledger
    # A later tick after the thaw must not treat the ledgered occurrence as new.
    await coord._record_freeze_skips(
        coord.schedule_store.enabled_schedules(), now, now + timedelta(minutes=1), None
    )
    skipped = [rec for rec in coord.run_history.all() if rec.status == STATUS_SKIPPED]
    assert len(skipped) == 1


async def test_fire_run_skips_opt_out_schedule_but_not_birdbath():
    coord = _coord()
    coord._freeze_pause_on = True
    coord._config["zones"] = {}
    lawn = _daily(
        "lawn",
        "switch.front_lawn",
        hour=6,
        minute=0,
        ignore_wind=True,
        ignore_hot_weather=True,
        ignore_rain_lockout=True,
    )
    bath = _daily("Bird Bath", "switch.bird_bath", hour=6, minute=0)
    coord.schedule_store.add(lawn)
    coord.schedule_store.add(bath)
    coord._hass.states.get.return_value = _state("off", friendly_name="zone")
    coord._hass.services.async_call = AsyncMock()

    lawn_run = SimpleNamespace(
        zone_entity_id="switch.front_lawn",
        duration_minutes=10,
        schedule_id="lawn",
        schedule_name="lawn",
        reason="scheduled",
    )
    await coord._fire_run(lawn_run)
    skipped = [rec for rec in coord.run_history.all() if rec.status == STATUS_SKIPPED]
    assert len(skipped) == 1
    assert skipped[0].reason == FREEZE_PAUSE_REASON
    coord._hass.services.async_call.assert_not_called()

    bath_run = SimpleNamespace(
        zone_entity_id="switch.bird_bath",
        duration_minutes=10,
        schedule_id="Bird Bath",
        schedule_name="Bird Bath",
        reason="scheduled",
    )
    await coord._fire_run(bath_run)
    coord._hass.services.async_call.assert_awaited()
    dispatched = coord._hass.services.async_call.await_args
    assert dispatched.args[1] == "run_zone"
    assert dispatched.args[2]["entity_id"] == "switch.bird_bath"


async def test_in_progress_scheduled_run_stops_birdbath_and_manual_do_not(monkeypatch):
    coord = _coord()
    coord._freeze_pause_on = True
    stopped: list[tuple[str, str]] = []

    async def _stop(hass, entity_id, *, reason, entry_id=None):
        stopped.append((entity_id, reason))
        coord.run_history.abort_run(entity_id, ended_at=dt_util.utcnow(), reason=reason)

    monkeypatch.setattr(
        "custom_components.complete_irrigation.services.async_stop_zone_with_reason",
        _stop,
    )
    now = dt_util.utcnow()
    coord.run_history.start_run(
        zone_entity_id="switch.front_lawn",
        zone_name="Lawn",
        requested_minutes=20,
        source=SOURCE_SCHEDULED,
        schedule_id="lawn",
        schedule_name="lawn",
        started_at=now,
    )
    coord.run_history.start_run(
        zone_entity_id="switch.bird_bath",
        zone_name="Bird Bath",
        requested_minutes=10,
        source=SOURCE_SCHEDULED,
        schedule_id="bath",
        schedule_name="Bird Bath",
        started_at=now,
    )
    coord.run_history.start_run(
        zone_entity_id="switch.patio",
        zone_name="Patio",
        requested_minutes=10,
        source=SOURCE_MANUAL,
        started_at=now,
    )
    coord._config["active_run_sessions"] = {
        "switch.front_lawn": {
            "source": SOURCE_SCHEDULED,
            "schedule_id": "lawn",
            "schedule_name": "lawn",
        },
        "switch.bird_bath": {
            "source": SOURCE_SCHEDULED,
            "schedule_id": "bath",
            "schedule_name": "Bird Bath",
        },
        "switch.patio": {"source": SOURCE_MANUAL, "schedule_name": ""},
    }

    await coord._stop_scheduled_runs_for_freeze()

    assert stopped == [("switch.front_lawn", FREEZE_STOP_REASON)]
    aborted = [rec for rec in coord.run_history.all() if rec.status == STATUS_ABORTED]
    assert [rec.zone_entity_id for rec in aborted] == ["switch.front_lawn"]
    assert aborted[0].reason == FREEZE_STOP_REASON
    still_running = {rec.zone_entity_id for rec in coord.run_history.running_records()}
    assert still_running == {"switch.bird_bath", "switch.patio"}


async def test_disabled_freeze_pause_does_not_activate():
    coord = _coord(freeze_pause_enabled=False)
    _bind_temp(coord, "20")
    await coord._refresh_freeze_pause()
    assert coord.freeze_pause_active() is False


async def test_custom_threshold_from_config():
    coord = _coord(freeze_threshold_f=36)
    _bind_temp(coord, "35")
    await coord._refresh_freeze_pause()
    assert coord.freeze_pause_active() is True


def test_set_weather_config_accepts_freeze_keys():
    result = _SET_WEATHER_CONFIG_SCHEMA({"freeze_pause_enabled": False, "freeze_threshold_f": 32})
    assert result["freeze_pause_enabled"] is False
    assert result["freeze_threshold_f"] == 32.0


def test_freeze_sensor_reports_public_state():
    coord = _coord()
    coord._freeze_pause_on = True
    coord._freeze_temp_f = 33.0
    coord._freeze_sensor_ok = True
    sensor = FreezePauseBinarySensor(coord, "test-entry")
    assert sensor.is_on is True
    attrs = sensor.extra_state_attributes
    assert attrs["birdbath_exempt"] is True
    assert attrs["birdbath_zone"] == "switch.bird_bath"
    assert attrs["threshold_f"] == 34.0


@pytest.mark.parametrize(
    "value,unit,should_pause",
    [
        ("34", "°F", True),
        ("34", "F", True),
        ("1.0", "°C", True),  # 33.8 F
        ("1.2", "C", False),  # 34.16 F
        ("34", "°C", False),  # 93.2 F — reading C as F would wrongly pause
        ("274.15", "K", True),  # 33.8 F
        ("275.15", "K", False),  # 35.6 F
        ("unknown", "°F", False),
        ("unavailable", "°C", False),
        ("NaN", "°F", False),
        ("inf", "°F", False),
        ("", "°F", False),
        ("cold", "°F", False),
        ("34 F", "°F", False),
    ],
)
async def test_hostile_and_unit_sensor_states(value, unit, should_pause):
    coord = _coord()
    _bind_temp(coord, value, unit)
    await coord._refresh_freeze_pause()
    assert coord.freeze_pause_active() is should_pause


async def test_missing_sensor_state_fails_open():
    coord = _coord(temperature_sensor="sensor.outdoor_air_temperature")
    coord._hass.states.get.return_value = None
    await coord._refresh_freeze_pause()
    assert coord.freeze_pause_active() is False


async def test_sensor_read_exception_fails_open():
    coord = _coord(temperature_sensor="sensor.outdoor_air_temperature")
    coord._hass.states.get.side_effect = RuntimeError("state machine down")
    await coord._refresh_freeze_pause()
    assert coord.freeze_pause_active() is False


async def test_wrong_type_and_out_of_range_config_falls_back_safely():
    coord = _coord(freeze_pause_enabled="maybe", freeze_threshold_f="hot")
    assert coord.freeze_pause_enabled() is True
    assert coord.freeze_threshold_f() == 34.0
    coord._config["freeze_pause_enabled"] = "false"
    assert coord.freeze_pause_enabled() is False
    coord._config["freeze_pause_enabled"] = True
    coord._config["freeze_threshold_f"] = 999
    assert coord.freeze_threshold_f() == 34.0
    coord._config["freeze_threshold_f"] = -100
    assert coord.freeze_threshold_f() == 34.0
    coord._config["freeze_threshold_f"] = float("nan")
    assert coord.freeze_threshold_f() == 34.0
    # A stored out-of-range threshold must not pause a mild day.
    _bind_temp(coord, "70")
    coord._config["freeze_threshold_f"] = 200
    await coord._refresh_freeze_pause()
    assert coord.freeze_pause_active() is False


@pytest.mark.parametrize(
    "payload",
    [
        {"freeze_threshold_f": 51},
        {"freeze_threshold_f": -21},
        {"freeze_threshold_f": "hot"},
        {"freeze_threshold_f": None},
        {"freeze_pause_enabled": "maybe"},
        {"freeze_pause_enabled": None},
        {"temperature_sensor": "not an entity"},
    ],
)
def test_set_weather_config_rejects_invalid_freeze_inputs(payload):
    vol = pytest.importorskip("voluptuous")
    with pytest.raises(vol.Invalid):
        _SET_WEATHER_CONFIG_SCHEMA(payload)


async def test_non_admin_cannot_change_freeze_config():
    coord = _coord()
    hass = MagicMock()
    hass.data = {DOMAIN: {"entry": {"coordinator": coord}}}
    hass.auth.async_get_user = AsyncMock(return_value=SimpleNamespace(is_admin=False))
    call = SimpleNamespace(
        data={"freeze_pause_enabled": False, "freeze_threshold_f": 20},
        context=SimpleNamespace(user_id="user-1"),
        domain=DOMAIN,
        service="set_weather_config",
    )
    await handle_set_weather_config(hass, call)
    assert "freeze_pause_enabled" not in coord.config
    assert "freeze_threshold_f" not in coord.config
    coord.async_save_config.assert_not_called()


async def test_existing_wind_and_hot_weather_gates_still_evaluate():
    coord = _coord(wind_defer_mph=15, hot_threshold_f=100, boost_percent=25)
    coord._read_current_wind_mph = lambda: 20.0
    coord._read_forecast_high = lambda: 110.0
    wind_reason = coord._evaluate_wind_gate({})
    assert wind_reason is not None and "wind defer" in wind_reason
    minutes, note = coord._evaluate_hot_weather_gate(20, {})
    assert minutes == 25
    assert note is not None
