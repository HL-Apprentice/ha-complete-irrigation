"""Sensor platform (v1.65) — water-use sensors fed by the flow monitor.

Two entities:

  * ``Monthly irrigation water`` — this calendar month's metered irrigation
    use, with the trailing months as attributes. Resets naturally when the
    month rolls over (state_class TOTAL + last_reset, so long-term statistics
    treat the monthly restart as a reset, not a massive negative spike).
  * ``Last run water use`` — the most recent completed run's volume, with the
    zone, steady rate, and deviation verdict as attributes.

Both display in the user's chosen unit (``flow_display_unit``: L or gal, set
via set_leak_config) — values are kept in liters internally and converted at
the edge, so switching the unit rewrites every surface at once.

Polling (30 s default) is deliberate: both values change only when a run ends,
so a listener plumb-through buys nothing but coupling.
"""

from __future__ import annotations

from datetime import datetime

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import DOMAIN, NAME
from .flow_monitor import display_volume, month_key


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    entry_data = hass.data[DOMAIN][entry.entry_id]
    coordinator = entry_data["coordinator"]
    async_add_entities(
        [
            MonthlyWaterSensor(coordinator, entry.entry_id),
            LastRunWaterSensor(coordinator, entry.entry_id),
        ]
    )


class _FlowSensorBase(SensorEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator, entry_id: str) -> None:
        self._coordinator = coordinator
        self._entry_id = entry_id

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._entry_id)},
            name=NAME,
            manufacturer="HL-Apprentice",
            entry_type=None,
        )

    @property
    def _unit(self) -> str:
        return (self._coordinator.config or {}).get("flow_display_unit") or "L"

    @property
    def native_unit_of_measurement(self) -> str:
        return display_volume(None, self._unit)[1]


class MonthlyWaterSensor(_FlowSensorBase):
    """This month's metered irrigation water use."""

    _attr_name = "Monthly irrigation water"
    _attr_icon = "mdi:water"
    _attr_state_class = SensorStateClass.TOTAL

    def __init__(self, coordinator, entry_id: str) -> None:
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{DOMAIN}_{entry_id}_monthly_water"

    @property
    def _monthly(self) -> dict:
        raw = (self._coordinator.config or {}).get("flow_monthly")
        return raw if isinstance(raw, dict) else {}

    @property
    def native_value(self) -> float | None:
        liters = self._monthly.get(month_key(dt_util.now()))
        value, _ = display_volume(liters if isinstance(liters, (int, float)) else 0.0, self._unit)
        return value

    @property
    def last_reset(self) -> datetime:
        # The bucket starts at the local month boundary.
        now = dt_util.now()
        return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    @property
    def extra_state_attributes(self) -> dict:
        unit = self._unit
        history = {
            month: display_volume(liters, unit)[0]
            for month, liters in sorted(self._monthly.items(), reverse=True)
            if isinstance(liters, (int, float))
        }
        return {"months": history, "display_unit": display_volume(None, unit)[1]}


class LastRunWaterSensor(_FlowSensorBase):
    """The most recent completed run's water use."""

    _attr_name = "Last run water use"
    _attr_icon = "mdi:sprinkler-variant"

    def __init__(self, coordinator, entry_id: str) -> None:
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{DOMAIN}_{entry_id}_last_run_water"

    @property
    def _last(self) -> dict:
        log = (self._coordinator.config or {}).get("flow_log")
        if isinstance(log, list) and log and isinstance(log[-1], dict):
            return log[-1]
        return {}

    @property
    def native_value(self) -> float | None:
        volume = self._last.get("volume_l")
        if not isinstance(volume, (int, float)):
            return None
        return display_volume(float(volume), self._unit)[0]

    @property
    def extra_state_attributes(self) -> dict:
        e = self._last
        rate = e.get("steady_l_min")
        baseline = e.get("baseline_l_min")
        return {
            "zone": e.get("zone"),
            "started_at": e.get("started_at"),
            "minutes": e.get("minutes"),
            "steady_l_min": rate,
            "baseline_l_min": baseline,
            "deviation_pct": e.get("deviation_pct"),
            "verdict": e.get("verdict"),
            "volume_source": e.get("source"),
            "display_unit": display_volume(None, self._unit)[1],
        }
