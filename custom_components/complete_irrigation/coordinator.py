"""Schedule coordinator — loads persisted schedules + fires due runs on a tick.

Per-entry orchestrator. Each tick:
  1. Compute planned runs (next_runs)
  2. Resolve conflicts (resolve_conflicts, default policy = DEFER_NEW)
  3. Check rain lockout (skip a zone type while its lockout is active)
  3b. Check freeze pause (skip every schedule except the birdbath at or
      below the freeze threshold; stop a non-birdbath scheduled run that
      is already open)
  4. For each due run:
       a. Read per-zone moisture sensors (if configured) → MoistureGate
       b. Read forecast → hot-weather boost multiplier
       c. Fire via complete_irrigation.run_zone with adjusted duration,
          or skip with logged reason
"""

from __future__ import annotations

import contextlib
import logging
import math
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, time, timedelta
from typing import TYPE_CHECKING, Any

from .care_tasks import CareTaskStore
from .chunked_run import DEFAULT_CONTROLLER_MAX_RUN_MIN
from .conflict_resolver import (
    DEFAULT_CASCADE_CAP_MINUTES,
    POLICY_DEFER_NEW,
    POLICY_SHIFT_EXISTING_EARLIER,
    POLICY_SPLIT_DIFFERENCE,
    REASON_COMMITTED,
    REASON_DEFERRED_LATE,
    committed_runs_from_sessions,
    resolve_conflicts,
    stale_session_zones,
)
from .const import (
    DEFAULT_BUFFER_MINUTES,
    DEFAULT_FREEZE_PAUSE_ENABLED,
    DEFAULT_FREEZE_THRESHOLD_F,
    DEFAULT_ZONE_MAX_PCT,
    DEFAULT_ZONE_MIN_PCT,
    DEFAULT_ZONE_TARGET_PCT,
    DOMAIN,
    FREEZE_THRESHOLD_MAX_F,
    FREEZE_THRESHOLD_MIN_F,
    MAX_SCHEDULE_DURATION_MIN,
)

# v1.16 — pure-logic helpers live in coordinator_logic.py now; re-exported
# here so every existing `from .coordinator import build_weekly_zone_summary`
# (and friends) keeps resolving.
from .coordinator_logic import (
    build_weekly_zone_summary,
    compute_expired_establishment_schedules,
    compute_low_moisture_offenders,
    detect_sensor_offline_transitions,
    plan_session_resume,
)
from .et_calc import SANE_ETO_MAX, select_eto, weekly_eto_inches_from_forecast
from .gap_insertion import REASON_GAP_INSERTED, insertion_key, plan_gap_insertions
from .hydraulics import DEFAULT_ETO_IN_WEEK
from .light_survey import (
    MAX_SURVEYS_KEPT as _MAX_SURVEYS_KEPT,
)
from .light_survey import (
    light_verdict,
    make_survey_entry,
    summarize_samples,
    verdict_text,
)
from .moisture_gate import COMBINE_AVERAGE, combine_moisture, evaluate_moisture
from .notifications import (
    CATEGORY_IMPORTANT,
    CATEGORY_INFORMATIONAL,
    NotificationDispatcher,
    _parse_hhmm,
)
from .plant import PlantStore
from .rain_lockout import (
    ALL_ZONE_TYPES,
    HOLDING_ZONE_TYPES,
    ZONE_BIRDBATH,
    ZONE_FLOWERS_GARDEN,
    ZONE_GERMINATION,
    StoredRainLockout,
    aggregate_tempest_72h,
    classify_zone,
    combine_rain_sources,
    decide_lockouts,
    detect_active_rain,
    moisture_releases_early,
    reference_daily_eto,
    zone_is_garden,
)
from .run_history import (
    DEFAULT_RETENTION_DAYS,
    RunHistoryStore,
)
from .run_planner import due_runs_since, longest_run_span_minutes, next_runs
from .schedule import ScheduleStore
from .weather_gate import (
    FREEZE_PAUSE_REASON,
    FREEZE_STOP_REASON,
    RAIN_LOCKOUT_MIN_INCHES,
    birdbath_freeze_exempt,
    evaluate_freeze_pause,
    evaluate_hot_weather,
    evaluate_rain_lockout,
    evaluate_wind_defer,
    rain_lockout_max_hours,
    rain_to_inches,
    temp_to_fahrenheit,
)
from .zone_region import ZoneRegionStore

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

_VALID_CONFLICT_POLICIES = {
    POLICY_DEFER_NEW,
    POLICY_SHIFT_EXISTING_EARLIER,
    POLICY_SPLIT_DIFFERENCE,
}

STORAGE_VERSION = 1
TICK_SECONDS = 60

# v1.17 — restart-missed lookback window. On startup, if the persisted
# last_tick is at most this many minutes old, the coordinator resumes
# from there so a fast HA restart spanning a fire-minute still catches
# the run. Longer gaps fall back to "now" — long outages would otherwise
# burst-fire every missed run, which floods the irrigation system.
_MISSED_LOOKBACK_MIN = 5
# v1.30 — restart fail-over: how long after startup to wait before resuming an
# interrupted run, so switch integrations (Rachio etc.) have time to come back
# online before we re-assert the valve. If a zone's switch still isn't available,
# retry up to _RESUME_MAX_ATTEMPTS times spaced _RESUME_RETRY_SECONDS apart rather
# than dropping the run (a slow cloud reconnect must not lose a giant's water).
_RESUME_DELAY_SECONDS = 30
_RESUME_RETRY_SECONDS = 60
_RESUME_MAX_ATTEMPTS = 5

# Open-Meteo rain history. One fetch per cache window, never once per tick.
# connect / sock_read / total are all set so a hung TLS handshake cannot sit
# on the tick. A cached or failed response must not extend a lockout.
_OM_CACHE = timedelta(minutes=30)
_OM_TIMEOUT_TOTAL_S = 15
_OM_TIMEOUT_CONNECT_S = 5
_OM_TIMEOUT_SOCK_READ_S = 10
_OM_MAX_BODY = 200_000


async def _read_body_capped(resp: Any, limit: int = _OM_MAX_BODY) -> bytes | None:
    """Read a response to EOF, refusing anything over ``limit``.

    ``resp.content.read(n)`` returns at most one buffered chunk, so a body
    that arrives in several chunks would be parsed truncated. Content-Length
    is checked first; a missing or lying length still stops at ``limit``.
    """
    length = getattr(resp, "content_length", None)
    if isinstance(length, int) and length > limit:
        return None
    content = getattr(resp, "content", None)
    if content is None or not hasattr(content, "iter_chunked"):
        return None
    chunks: list[bytes] = []
    total = 0
    async for chunk in content.iter_chunked(65536):
        total += len(chunk)
        if total > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


# v1.19 — auto-soak defaults + give-up cooldown. After soak_max_cycles
# fail to raise moisture above min_pct, the zone won't re-attempt for
# this long (and the user is notified) — the brake that stops a
# stuck-low sensor from watering all day.
_SOAK_DEFAULT_RUN_MIN = 10
_SOAK_DEFAULT_WAIT_MIN = 30
_SOAK_DEFAULT_MAX_CYCLES = 4
_SOAK_GIVE_UP_COOLDOWN_MIN = 360

# v1.17 — Companion-notification action prefix. Used for both sending
# the action and matching incoming mobile_app_notification_action events.
RUN_MISSED_ACTION = "COMPLETE_IRRIGATION_RUN_MISSED"
# v1.17.8 — fired when the user taps "Run remainder (N min)" on a
# cut-short notification (see services.py _maybe_notify_cut_short).
RUN_REMAINDER_ACTION = "COMPLETE_IRRIGATION_RUN_REMAINDER"


def _storage_key(entry_id: str, suffix: str = "schedules") -> str:
    return f"{DOMAIN}.{suffix}.{entry_id}"


async def _async_load_schedules(hass: HomeAssistant, entry_id: str) -> ScheduleStore:
    from homeassistant.helpers.storage import Store

    helper = Store(hass, STORAGE_VERSION, _storage_key(entry_id))
    data = await helper.async_load()
    if not data:
        return ScheduleStore()
    return ScheduleStore.from_serializable(data.get("schedules", []))


async def _async_save_schedules(hass: HomeAssistant, entry_id: str, store: ScheduleStore) -> None:
    from homeassistant.helpers.storage import Store

    helper = Store(hass, STORAGE_VERSION, _storage_key(entry_id))
    await helper.async_save({"schedules": store.to_serializable()})


async def _async_load_config(hass: HomeAssistant, entry_id: str) -> dict[str, Any]:
    """Load coordinator config (weather + zone moisture)."""
    from homeassistant.helpers.storage import Store

    helper = Store(hass, STORAGE_VERSION, _storage_key(entry_id, "config"))
    data = await helper.async_load()
    return data or {}


async def _async_save_config(hass: HomeAssistant, entry_id: str, config: dict[str, Any]) -> None:
    from homeassistant.helpers.storage import Store

    helper = Store(hass, STORAGE_VERSION, _storage_key(entry_id, "config"))
    await helper.async_save(config)


async def _async_load_run_history(hass: HomeAssistant, entry_id: str) -> RunHistoryStore:
    from homeassistant.helpers.storage import Store

    helper = Store(hass, STORAGE_VERSION, _storage_key(entry_id, "run_history"))
    data = await helper.async_load()
    if not data:
        return RunHistoryStore()
    return RunHistoryStore.from_serializable(data.get("records", []))


async def _async_save_run_history(
    hass: HomeAssistant, entry_id: str, store: RunHistoryStore
) -> None:
    from homeassistant.helpers.storage import Store

    helper = Store(hass, STORAGE_VERSION, _storage_key(entry_id, "run_history"))
    await helper.async_save({"records": store.to_serializable()})


async def _async_load_plants(hass: HomeAssistant, entry_id: str) -> PlantStore:
    """v2 — load the yard's plants (plant-aware irrigation)."""
    from homeassistant.helpers.storage import Store

    helper = Store(hass, STORAGE_VERSION, _storage_key(entry_id, "plants"))
    data = await helper.async_load()
    if not data:
        return PlantStore()
    return PlantStore.from_serializable(data.get("plants", []))


async def _async_load_care_tasks(hass: HomeAssistant, entry_id: str) -> CareTaskStore:
    """v1.35 — load the recurring care-task reminders."""
    from homeassistant.helpers.storage import Store

    helper = Store(hass, STORAGE_VERSION, _storage_key(entry_id, "care_tasks"))
    data = await helper.async_load()
    if not data:
        return CareTaskStore()
    return CareTaskStore.from_serializable(data.get("care_tasks", []))


async def _async_save_care_tasks(hass: HomeAssistant, entry_id: str, store: CareTaskStore) -> None:
    """v1.35 — persist the care-task reminders."""
    from homeassistant.helpers.storage import Store

    helper = Store(hass, STORAGE_VERSION, _storage_key(entry_id, "care_tasks"))
    await helper.async_save({"care_tasks": store.to_serializable()})


async def _async_load_zone_regions(hass: HomeAssistant, entry_id: str) -> ZoneRegionStore:
    """v1.60 — load the drawn zone/loop regions.

    Its OWN store file, deliberately not coord.config: the tick re-serializes
    config every 60 s, and config loads with no validation straight into the
    browser payload. Regions change twice a year and get per-record validation.
    """
    from homeassistant.helpers.storage import Store

    helper = Store(hass, STORAGE_VERSION, _storage_key(entry_id, "zone_regions"))
    data = await helper.async_load()
    if not data:
        return ZoneRegionStore()
    return ZoneRegionStore.from_serializable(data.get("zone_regions", []))


async def _async_save_zone_regions(
    hass: HomeAssistant, entry_id: str, store: ZoneRegionStore
) -> None:
    from homeassistant.helpers.storage import Store

    helper = Store(hass, STORAGE_VERSION, _storage_key(entry_id, "zone_regions"))
    await helper.async_save({"zone_regions": store.to_serializable()})


async def _async_save_plants(hass: HomeAssistant, entry_id: str, store: PlantStore) -> None:
    from homeassistant.helpers.storage import Store

    helper = Store(hass, STORAGE_VERSION, _storage_key(entry_id, "plants"))
    await helper.async_save({"plants": store.to_serializable()})


async def _async_load_rain_lockout(hass: HomeAssistant, entry_id: str) -> dict[str, Any]:
    """Load the rain-lockout document. Its own Store key - never the schedules file."""
    from homeassistant.helpers.storage import Store

    helper = Store(hass, STORAGE_VERSION, _storage_key(entry_id, "rain_lockout"))
    data = await helper.async_load()
    return data if isinstance(data, dict) else {}


async def _async_save_rain_lockout(
    hass: HomeAssistant, entry_id: str, payload: dict[str, Any]
) -> None:
    from homeassistant.helpers.storage import Store

    helper = Store(hass, STORAGE_VERSION, _storage_key(entry_id, "rain_lockout"))
    await helper.async_save(payload)


class ScheduleCoordinator:
    """Per-entry orchestrator for persisted schedules + per-tick firing."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._hass = hass
        self._entry_id = entry_id
        self._store: ScheduleStore = ScheduleStore()
        self._last_tick: datetime | None = None
        self._lockout_tick_id = 0
        self._birdbath_memo_tick: int | None = None
        self._birdbath_memo_value = False
        self._cancel_tick = None
        # Weather + zone config: {rain_sensor, weather_entity, hot_threshold_f,
        #   boost_percent, zones: {zone_id: {moisture_entities: [...],
        #                                    combine_mode, min, target, max, category}}}
        self._config: dict[str, Any] = {"zones": {}}
        # Lockout state. `lockout_until` is the latest active per-type end
        # (the banner / health feed). The per-type clocks live in
        # `_rain_lockout` and persist in their own Store key.
        self.lockout_until: datetime | None = None
        self._lockout_listeners: list[Callable[[], None]] = []
        self._rain_lockout: StoredRainLockout = StoredRainLockout()
        self._lockout_sensor_on: bool = False
        self._cancel_lockout_expiry = None
        # Freeze pause is evaluated from the temperature sensor each tick.
        # `_freeze_sensor_warned` keeps the fail-open warning to one line
        # until the sensor recovers.
        self._freeze_pause_on: bool = False
        self._freeze_sensor_warned: bool = False
        self._freeze_temp_f: float | None = None
        self._freeze_sensor_ok: bool = False
        self._open_meteo_rain: dict[str, Any] | None = None
        self._open_meteo_rain_at: datetime | None = None
        self._om_fetch_inflight = False
        self._om_unconsumed_fresh = False
        self._tempest_cache_at: datetime | None = None
        self._tempest_cache_value: float | None = None
        self._zone_class_token: tuple | None = None
        self._zone_class_report: dict[str, dict[str, str | None]] | None = None
        self._rain_issue_applied: bool | None = None
        # Notification dispatcher (initialized in async_setup)
        self.notifier: NotificationDispatcher | None = None
        self._cancel_summary = None
        self._cancel_weekly = None
        self._cancel_schedule_review = None  # v1.56 — nightly schedule sweep
        self._cancel_post_install = None
        # Sensor-availability tracking (PRD #57): remembers which bound
        # moisture sensors are currently offline so we only push a
        # notification once per crossing (not on every tick).
        self._offline_sensors: set[str] = set()
        # End-of-establishment tracking (PRD #76): schedule ids we've
        # already prompted about, so the prompt doesn't fire daily.
        self._establishment_prompted: set[str] = set()
        # Run history (v1.14): every completed / skipped / aborted run.
        # Loaded in async_setup; prune() runs at load (age-based retention), and
        # the hard record cap is enforced on every insert (v1.27) so the list
        # stays bounded between restarts.
        self._run_history: RunHistoryStore = RunHistoryStore()
        # v2 — the yard's plants (plant-aware irrigation). Loaded in
        # async_setup; mutated via the add/update/delete_plant services.
        self._plants: PlantStore = PlantStore()
        # v1.19 — auto-soak controller state (in-memory; abandoned on
        # restart, which is safe: the in-flight run's auto-stop handles
        # the valve and a fresh below-min reading restarts the loop).
        # _soak_state[zone_id] = {"phase": "running"|"soaking",
        #                          "cycle": int, "until": datetime}
        # _soak_cooldown[zone_id] = datetime — no re-attempts until then
        self._soak_state: dict[str, dict] = {}
        self._soak_cooldown: dict[str, Any] = {}
        # v1.28 — auto ETo from weather (FAO-56). Refreshed daily at 03:00 and
        # whenever eto_auto is toggled on; effective_eto() falls back to the
        # manual eto_in_week when auto is off, never computed, or stale, so the
        # design math always has a positive number. In-memory by design — a
        # fresh forecast is fetched at startup if auto is on.
        self._auto_eto_in_week: float | None = None
        self._auto_eto_at: datetime | None = None
        # Near-term forecast daily HIGH (F) + when it was cached — fed into the
        # rain-lockout ceiling so it reflects the heat the plants will face
        # DURING the lockout, not just the (often cool) temp when rain falls.
        # Cached alongside the auto-ETo forecast fetch; None when auto-ETo is off.
        self._forecast_high_f: float | None = None
        self._forecast_high_at: datetime | None = None
        self._cancel_eto = None
        # v1.30 — restart fail-over: a one-shot timer that resumes any run
        # interrupted by an HA restart (see _resume_interrupted_runs).
        self._cancel_resume = None
        self._resume_attempts = 0
        # v1.39.1 — when THIS process started (set in async_setup, before the
        # first tick). A persisted session whose started_at predates it was
        # dispatched by a PREVIOUS process: its block timers died with HA, so
        # its recorded block plan describes gaps nothing is enforcing. Gap
        # insertion must not trust such a plan until a successful resume
        # re-records the session with fresh, armed timers — see
        # _gap_trusted_sessions.
        self._uptime_started_at: datetime | None = None
        # v1.39 — occurrence keys (gap_insertion.insertion_key) the resolver
        # has placed in the FUTURE at least once this uptime, with their
        # scheduled starts. This is the stranded-run rescue's eligibility
        # gate: only an occurrence we were actively deferring may be pulled
        # forward to `now` if its placement ever snaps into the past (blocker
        # vanished). Occurrences never planned during uptime — missed during
        # rain lockout or while HA was off — stay ineligible, preserving the
        # deliberate skip-don't-backfire behavior. In-memory BY DESIGN:
        # persisting it would re-enable backfire floods after a restart.
        self._pending_seen: dict[str, datetime] = {}
        # v1.35 — care-task reminders (fertilize/prune/mulch/inspect). Loaded in
        # async_setup; mutated via the care-task services. Due-check runs on the
        # tick, throttled to ~hourly.
        self._care_tasks: CareTaskStore = CareTaskStore()
        self._zone_regions: ZoneRegionStore = ZoneRegionStore()
        self._last_care_check: datetime | None = None
        # v1.35 — active light-survey sessions, keyed by plant id. In-memory by
        # design (a restart abandons the survey; the sensor stake is unharmed and
        # the user simply re-starts). Each: {"sensor": entity_id, "until": datetime,
        # "started": datetime, "minutes": int, "samples": [float, ...]}.
        self._light_survey_sessions: dict[str, dict[str, Any]] = {}
        # v1.55 — area-wide light surveys: one sampling session per AREA whose
        # result fans out to every plant in that area. Keyed by area label; each:
        # {"sensor", "started", "until", "minutes", "samples", "plant_ids": [...]}.
        self._area_survey_sessions: dict[str, dict[str, Any]] = {}

    @property
    def schedule_store(self) -> ScheduleStore:
        return self._store

    @property
    def config(self) -> dict[str, Any]:
        return self._config

    @property
    def independent_zones(self) -> frozenset[str]:
        """Zones on their OWN water supply (e.g. a birdbath fill that does not share the
        drip manifold's pressure). They are exempt from one-zone-at-a-time serialization:
        they fire on schedule, concurrent with any other zone, and never block others.
        Public so the panel / calendar / iCal resolvers apply the same exemption the tick
        does — a partial application would let the zone leak back into serialization."""
        raw = self._config.get("independent_zones") or []
        return frozenset(str(z) for z in raw if z)

    @property
    def run_history(self) -> RunHistoryStore:
        return self._run_history

    @property
    def plants(self) -> PlantStore:
        return self._plants

    @property
    def care_tasks(self) -> CareTaskStore:
        return self._care_tasks

    @property
    def zone_regions(self) -> ZoneRegionStore:
        return self._zone_regions

    def sun_times(self, day):
        """v1.40 — (sunrise, sunset) local-aware datetimes for `day`, or None.
        Passed into next_runs so sun-anchored schedules resolve per-date;
        None (or a raise, which the planner catches) falls back to the
        schedule's fixed start_time."""
        try:
            from homeassistant.helpers.sun import get_astral_event_date
            from homeassistant.util import dt as dt_util

            sunrise = get_astral_event_date(self._hass, "sunrise", day)
            sunset = get_astral_event_date(self._hass, "sunset", day)
            if sunrise is None or sunset is None:
                return None
            return (dt_util.as_local(sunrise), dt_util.as_local(sunset))
        except Exception:
            return None

    def register_lockout_listener(self, callback: Callable[[], None]) -> None:
        self._lockout_listeners.append(callback)

    def _notify_lockout_change(self) -> None:
        for cb in self._lockout_listeners:
            try:
                cb()
            except Exception:
                _LOGGER.exception("Lockout listener errored")

    def is_locked_out_now(self) -> bool:
        """True when any zone type's lockout is still in the future."""
        from homeassistant.util import dt as dt_util

        return self._any_lockout_active(dt_util.now())

    def _has_birdbath_zone(self) -> bool:
        """True when some known zone resolves to birdbath.

        The answer is computed once per tick. Repeating it would rebuild the
        classification token on every sensor and banner check.
        """
        if self._birdbath_memo_tick == self._lockout_tick_id:
            return self._birdbath_memo_value
        try:
            report = self.zone_lockout_report()
        except Exception:
            # Do not store the failure. A previous successful answer still
            # stands; with no answer yet, do not treat the yard as having a
            # birdbath.
            if self._birdbath_memo_tick is not None:
                return self._birdbath_memo_value
            return False
        value = any(
            isinstance(info, dict) and info.get("type") == ZONE_BIRDBATH for info in report.values()
        )
        self._birdbath_memo_tick = self._lockout_tick_id
        self._birdbath_memo_value = value
        return value

    def invalidate_zone_classification(self) -> None:
        """Drop the per-tick birdbath memo and the classification cache.

        Called when zone config or a schedule changes, so the next read
        classifies again instead of keeping this tick's answer.
        """
        self._birdbath_memo_tick = None
        self._zone_class_token = None
        self._zone_class_report = None

    def _visible_lockout_untils(self, now: datetime | None) -> list[datetime]:
        """Ends that should light the sensor and the banner.

        A birdbath clock is real for a birdbath zone and invisible when the
        property has none. Otherwise a 20-minute active-rain hold turns the
        Rain lockout sensor on for a yard that does not have one.
        """
        skip_birdbath = not self._has_birdbath_zone()
        found: list[datetime] = []
        for zone_type, until in self._rain_lockout.until_by_type.items():
            if until is None:
                continue
            if skip_birdbath and zone_type == ZONE_BIRDBATH:
                continue
            if now is not None and not until > now:
                continue
            found.append(until)
        return found

    def _any_lockout_active(self, now: datetime) -> bool:
        return bool(self._visible_lockout_untils(now))

    def is_zone_locked_out(self, zone_entity_id: str, now: datetime | None = None) -> bool:
        """True when this zone's type is inside its lockout. Germination never is."""
        from homeassistant.util import dt as dt_util

        if zone_entity_id in self._rain_lockout.released_zones:
            return False
        zone_type = self.zone_lockout_type(zone_entity_id)
        if zone_type == ZONE_GERMINATION:
            return False
        moment = now if now is not None else dt_util.now()
        until = self._rain_lockout.until_by_type.get(zone_type)
        return until is not None and moment < until

    def _public_zone_report(self) -> dict[str, dict[str, str | None]]:
        """Classification for the sensor attribute. In memory only."""
        report = self._zone_class_report
        if report is not None:
            try:
                token = self._classification_token()
            except Exception:
                token = None
            if token is not None and token == self._zone_class_token:
                return report
        return self.zone_lockout_report()

    def lockout_public_state(self) -> dict[str, Any]:
        """Panel / sensor snapshot. `until` values are ISO strings or None."""
        skip_birdbath = not self._has_birdbath_zone()
        by_type: dict[str, str | None] = {}
        for zone_type, until in self._rain_lockout.until_by_type.items():
            visible = None if skip_birdbath and zone_type == ZONE_BIRDBATH else until
            by_type[zone_type] = visible.isoformat() if visible else None
        return {
            "by_type": by_type,
            "rain_source_disagree": self._rain_lockout.rain_source_disagree,
            "rain_source_flag": (
                "RAIN_SOURCE_DISAGREE" if self._rain_lockout.rain_source_disagree else None
            ),
            "event_rain_in": self._rain_lockout.last_event_rain_in,
            "sources": dict(self._rain_lockout.sources),
            # Resolved lockout type per zone. Reuse this tick's report only
            # while its token still matches; a plant or schedule edit changes
            # the token and the report is built again. Nothing is written.
            "zones": self._public_zone_report(),
        }

    async def async_setup(self) -> None:
        from homeassistant.helpers.event import (
            async_track_time_change,
            async_track_time_interval,
        )
        from homeassistant.util import dt as dt_util

        self._store = await _async_load_schedules(self._hass, self._entry_id)
        self._config = await _async_load_config(self._hass, self._entry_id)
        self._config.setdefault("zones", {})
        self._run_history = await _async_load_run_history(self._hass, self._entry_id)
        self._plants = await _async_load_plants(self._hass, self._entry_id)
        self._care_tasks = await _async_load_care_tasks(self._hass, self._entry_id)
        self._zone_regions = await _async_load_zone_regions(self._hass, self._entry_id)
        await self._load_rain_lockout()
        # v1.59 — one-time upgrade: give placements made before v1.59 a durable
        # GROUND anchor, computed against the frame they were placed in. Without
        # it they stay frame-relative, and the next aerial re-fetch at a
        # different centre/zoom would erase them (the bug this replaces).
        # Idempotent, so it is a no-op on every later start.
        try:
            from .yard_map import bbox_from_cfg

            upgraded = self._plants.backfill_anchors(bbox_from_cfg(self._config.get("yard_map")))
            if upgraded:
                await _async_save_plants(self._hass, self._entry_id, self._plants)
                _LOGGER.info(
                    "Anchored %d existing plant marker(s) to their ground position "
                    "— they now survive moving, zooming or rotating the aerial",
                    upgraded,
                )
        except Exception:  # never block startup on a migration
            _LOGGER.exception("plant anchor backfill failed (placements left as-is)")
        # Prune on load — drops anything past the 90-day window so the
        # store file shrinks over time even if the user rarely opens
        # the History tab.
        removed = self._run_history.prune(now=dt_util.now(), retention_days=DEFAULT_RETENTION_DAYS)
        if removed:
            await _async_save_run_history(self._hass, self._entry_id, self._run_history)

        # Notifications
        self.notifier = NotificationDispatcher(self._hass)
        notif_cfg = self._config.get("notifications", {})
        self.notifier.update_config(**notif_cfg)

        # v1.17 — restart-missed lookback. _last_tick is persisted into
        # the config blob on every tick; on startup, if it's within the
        # _MISSED_LOOKBACK_MIN window, resume from there so any runs in
        # the gap (e.g. HA restart spanning a fire-minute) are processed.
        # Long outages (>5 min) fall back to "now" so we don't burst-fire
        # hours of missed runs after, say, a half-day outage.
        saved_last_tick = self._config.get("_last_tick")
        now = dt_util.now()
        # v1.39.1 — mark this uptime's start BEFORE the tick timer arms, so the
        # very first tick can already tell a this-uptime session (armed block
        # timers) from a pre-restart ghost (dead timers, untrusted block plan).
        self._uptime_started_at = now
        if saved_last_tick:
            try:
                saved_dt = datetime.fromisoformat(saved_last_tick)
                # v1.17.1 — convert to local so downstream from_dt.tzinfo
                # matches user-configured start_time semantics. Without
                # this, a UTC-saved last_tick reintroduced the 7-hour
                # firing bug after a restart.
                saved_dt = dt_util.as_local(saved_dt)
                if (now - saved_dt).total_seconds() <= _MISSED_LOOKBACK_MIN * 60:
                    self._last_tick = saved_dt
                    _LOGGER.info(
                        "Resuming from saved last_tick %s (gap %.0fs)",
                        saved_dt.isoformat(),
                        (now - saved_dt).total_seconds(),
                    )
            except (TypeError, ValueError):
                pass
        if self._last_tick is None:
            self._last_tick = now
        self._cancel_tick = async_track_time_interval(
            self._hass, self._tick, timedelta(seconds=TICK_SECONDS)
        )

        # Morning summary — fires daily at the end of quiet hours. A malformed
        # persisted quiet_hours_end must not break setup -> fall back to 07:00.
        qh_end = _parse_hhmm(self.notifier.quiet_hours_end) or time(7, 0)
        self._cancel_summary = async_track_time_change(
            self._hass, self._fire_morning_summary, hour=qh_end.hour, minute=qh_end.minute, second=0
        )

        # Weekly verification reminder — Sunday 08:00 default
        self._cancel_weekly = async_track_time_change(
            self._hass, self._fire_weekly_reminder, hour=8, minute=0, second=0
        )

        # v1.56 — nightly schedule safety-sweep (21:00): proactively catch any
        # schedule conflict for the coming days and propose a fix (or notify).
        self._cancel_schedule_review = async_track_time_change(
            self._hass, self._fire_nightly_schedule_review, hour=21, minute=0, second=0
        )

        # v1.28 — auto ETo: refresh the FAO-56 figure daily at 03:00 (after
        # midnight, before the morning watering window). If auto is already
        # enabled, fetch one immediately so the design math isn't manual-only
        # until the first 03:00 after a restart.
        self._cancel_eto = async_track_time_change(
            self._hass, self._refresh_auto_eto, hour=3, minute=0, second=0
        )
        if self._config.get("eto_auto"):
            self._hass.async_create_task(self._refresh_auto_eto())

        # PRD #78 — one-shot 7-day post-install reminder. Tracked in
        # coordinator config so it only fires once per integration setup,
        # not on every HA restart.
        # NOTE (v1.38.1): the delayed actions below MUST be @callback — a plain
        # lambda/def is dispatched to an executor THREAD by async_call_later,
        # where hass.async_create_task raises RuntimeError (HA thread-safety
        # guard) and the action silently never runs.
        from homeassistant.core import callback
        from homeassistant.helpers.event import async_call_later

        first_run_at = self._config.get("first_run_at")
        post_install_fired = self._config.get("post_install_reminder_fired", False)
        if first_run_at is None:
            self._config["first_run_at"] = dt_util.now().isoformat()
            await self.async_save_config()
            first_run_at = self._config["first_run_at"]
        if not post_install_fired:
            try:
                first_dt = datetime.fromisoformat(first_run_at)
            except (TypeError, ValueError):
                first_dt = dt_util.now()
            seven_days_later = first_dt + timedelta(days=7)
            delay_seconds = (seven_days_later - dt_util.now()).total_seconds()
            if delay_seconds <= 0:
                # We're past the 7-day mark already — fire on next tick.
                self._hass.async_create_task(self._fire_post_install_reminder())
            else:

                @callback
                def _fire_reminder(_now):
                    self._hass.async_create_task(self._fire_post_install_reminder())

                self._cancel_post_install = async_call_later(
                    self._hass, delay_seconds, _fire_reminder
                )

        # v1.30 — restart fail-over. If HA restarted mid-run, the in-memory
        # auto-stop / chunked-block timers were lost but the run's session was
        # persisted. Resume (or close out) it after a short delay so switch
        # integrations are back online before we re-assert a valve.
        if self._config.get("active_run_sessions"):

            @callback
            def _fire_resume(_now):
                self._hass.async_create_task(self._resume_interrupted_runs())

            self._cancel_resume = async_call_later(self._hass, _RESUME_DELAY_SECONDS, _fire_resume)

        _LOGGER.info(
            "Schedule coordinator started for entry %s — %d schedule(s) loaded",
            self._entry_id,
            len(self._store.all()),
        )

    async def _fire_post_install_reminder(self) -> None:
        """PRD #78 — fires once, 7 days after first setup, prompting the
        user to verify schedules are firing as expected."""
        if not self.notifier:
            return
        if self._config.get("post_install_reminder_fired"):
            return
        zone_count = len(self._config.get("zones", {}))
        sched_count = len(self._store.all())
        await self.notifier.notify(
            f"Your irrigation has been running for a week. "
            f"Currently {sched_count} schedule(s) across {zone_count} zone(s). "
            f"Open the panel to verify recent runs look right and tune any zones.",
            title="Irrigation: 7-day check-in",
            category=CATEGORY_IMPORTANT,
            event_type="post_install_reminder",
        )
        self._config["post_install_reminder_fired"] = True
        await self.async_save_config()

    def async_unload(self) -> None:
        for cancel_attr in (
            "_cancel_tick",
            "_cancel_summary",
            "_cancel_weekly",
            "_cancel_schedule_review",
            "_cancel_post_install",
            "_cancel_eto",
            "_cancel_resume",
            "_cancel_lockout_expiry",
        ):
            cancel = getattr(self, cancel_attr, None)
            if cancel:
                cancel()
                setattr(self, cancel_attr, None)
        _LOGGER.info("Schedule coordinator stopped for entry %s", self._entry_id)

    async def _fire_morning_summary(self, now=None) -> None:
        if self.notifier:
            await self.notifier.flush_morning_summary()
        # Daily low-moisture summary — disabled in notifications config?
        notif_cfg = self._config.get("notifications", {})
        if notif_cfg.get("low_moisture_alerts", True):
            await self._fire_low_moisture_summary()
        # PRD #76: daily check for ended establishment ("New Grass") schedules
        await self._fire_establishment_end_prompts()

    async def _check_sensor_availability(self) -> None:
        """PRD #57 — push a notification when a bound moisture sensor goes
        offline (and a friendly 'back online' note when it recovers).
        Only fires on the transition, not on every tick the sensor is down.
        """
        if not self.notifier:
            return
        zones = self._config.get("zones", {})
        if not zones:
            return
        newly_off, newly_back = detect_sensor_offline_transitions(
            zones,
            lambda eid: self._hass.states.get(eid),
            self._offline_sensors,
        )
        for eid in newly_off:
            state = self._hass.states.get(eid)
            friendly = (state.attributes.get("friendly_name") if state else None) or eid
            await self.notifier.notify(
                (
                    f"Moisture sensor {friendly} is offline — "
                    "low-moisture alerts won't fire for any zone using it "
                    "until it comes back."
                ),
                title="Sensor offline",
                category=CATEGORY_IMPORTANT,
                event_type="sensor_offline",
            )
        for eid in newly_back:
            state = self._hass.states.get(eid)
            friendly = (state.attributes.get("friendly_name") if state else None) or eid
            await self.notifier.notify(
                f"Moisture sensor {friendly} is back online.",
                title="Sensor recovered",
                category=CATEGORY_IMPORTANT,
                event_type="sensor_back_online",
            )
        # Update tracked state
        self._offline_sensors = (self._offline_sensors | newly_off) - newly_back

    async def _fire_establishment_end_prompts(self) -> None:
        """PRD #76 — when a 'New Planting' schedule's end_date passes,
        prompt the user to continue / extend / switch to a normal
        schedule. Only fires once per schedule id.
        """
        if not self.notifier:
            return
        from homeassistant.util import dt as dt_util

        today = dt_util.now().date()
        expired = compute_expired_establishment_schedules(
            self._store.all(), today, self._establishment_prompted
        )
        for s in expired:
            await self.notifier.notify(
                f"Establishment schedule '{s.name}' for {s.zone_entity_id} "
                "has reached its end date. Continue, extend, or switch back "
                "to a normal schedule from the Irrigation panel.",
                title="New planting establishment finished",
                category=CATEGORY_IMPORTANT,
                event_type="establishment_finished",
            )
            self._establishment_prompted.add(s.id)

    async def _fire_low_moisture_summary(self) -> None:
        """Walk zones; notify if any bound moisture sensor is below min%."""
        if not self.notifier:
            return
        offenders = compute_low_moisture_offenders(
            self._config.get("zones", {}),
            lambda eid: self._hass.states.get(eid),
        )
        if not offenders:
            return
        msg = "Moisture below minimum:\n" + "\n".join(offenders)
        await self.notifier.notify(
            msg,
            title="Low moisture — zones need attention",
            category=CATEGORY_IMPORTANT,
            event_type="low_moisture_summary",
        )

    async def _fire_nightly_schedule_review(self, now=None) -> None:
        """v1.56 — nightly safety sweep: detect any schedule conflict and propose a
        fix (LLM configured) or notify for manual adjustment. Propose-only, never
        actuates; wrapped so a review error never disturbs the coordinator."""
        try:
            from .schedule_review import review_schedule

            await review_schedule(self._hass, self, new_schedule_id=None)
        except Exception:
            _LOGGER.exception("nightly schedule review failed (advisory)")

    async def _fire_weekly_reminder(self, now=None) -> None:
        from datetime import date as _date

        from homeassistant.util import dt as dt_util

        n = now or dt_util.now()
        if n.weekday() != 6:  # Sunday only
            return
        if not self.notifier:
            return

        # PRD #81 — snooze check.
        snooze_str = self._config.get("weekly_reminder_snoozed_until")
        if snooze_str:
            try:
                snoozed_until = _date.fromisoformat(snooze_str)
                if n.date() < snoozed_until:
                    _LOGGER.info("Weekly reminder snoozed until %s — skipping", snoozed_until)
                    return
            except (TypeError, ValueError):
                pass  # bad value → ignore, fire as normal

        # PRD #80 — per-zone summary instead of a single aggregate line.
        # Pulls zones from the integration entry (not coord.config) so
        # we list zones even before they've had a moisture binding.
        zone_ids: list[str] = []
        for data in self._hass.data.get(DOMAIN, {}).values():
            if isinstance(data, dict):
                zone_ids.extend(data.get("zones") or [])
        # De-duplicate but preserve order
        seen: set[str] = set()
        zone_ids = [z for z in zone_ids if not (z in seen or seen.add(z))]

        per_zone = build_weekly_zone_summary(
            zone_ids,
            self._store.enabled_schedules(),
            self._config.get("zones", {}),
            lambda eid: self._hass.states.get(eid),
        )
        header = (
            f"Weekly check ({len(self._store.all())} schedule(s) across {len(zone_ids)} zone(s)):"
        )
        body = "\n".join(per_zone) if per_zone else "No zones configured yet."
        msg = f"{header}\n{body}"

        await self.notifier.notify(
            msg,
            title="Weekly irrigation check",
            category=CATEGORY_IMPORTANT,
            event_type="weekly_reminder",
        )

    async def async_save(self) -> None:
        await _async_save_schedules(self._hass, self._entry_id, self._store)

    async def async_save_config(self) -> None:
        await _async_save_config(self._hass, self._entry_id, self._config)

    async def async_save_run_history(self) -> None:
        await _async_save_run_history(self._hass, self._entry_id, self._run_history)

    async def async_save_plants(self) -> None:
        await _async_save_plants(self._hass, self._entry_id, self._plants)

    async def async_save_care_tasks(self) -> None:
        await _async_save_care_tasks(self._hass, self._entry_id, self._care_tasks)

    async def async_save_zone_regions(self) -> None:
        await _async_save_zone_regions(self._hass, self._entry_id, self._zone_regions)

    # ── Light surveys (v1.35) ──────────────────────────────────────

    def start_light_survey(self, plant_id: str, sensor_entity_id: str, minutes: int) -> None:
        """Register a survey session; the tick samples it. Caller validated inputs."""
        from homeassistant.util import dt as dt_util

        now = dt_util.now()
        self._light_survey_sessions[plant_id] = {
            "sensor": sensor_entity_id,
            "started": now,
            "until": now + timedelta(minutes=minutes),
            "minutes": minutes,
            "samples": [],
        }

    def cancel_light_survey(self, plant_id: str) -> bool:
        return self._light_survey_sessions.pop(plant_id, None) is not None

    def light_survey_status(self) -> dict[str, dict[str, Any]]:
        """Active sessions for the WS layer/panel: plant_id -> progress info."""
        out: dict[str, dict[str, Any]] = {}
        for pid, s in self._light_survey_sessions.items():
            out[pid] = {
                "sensor": s["sensor"],
                "started": s["started"].isoformat(),
                "until": s["until"].isoformat(),
                "minutes": s["minutes"],
                "samples": len(s["samples"]),
            }
        return out

    def _sample_light_sensor(self, entity_id: str) -> float | None:
        state = self._hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            return None
        try:
            return float(state.state)
        except (TypeError, ValueError):
            return None

    async def _tick_light_surveys(self, now: datetime) -> None:
        """Sample each active survey once per tick; finish + store when due."""
        if not self._light_survey_sessions:
            return
        finished: list[str] = []
        for pid, sess in self._light_survey_sessions.items():
            val = self._sample_light_sensor(sess["sensor"])
            if val is not None:
                sess["samples"].append(val)
            if now >= sess["until"]:
                finished.append(pid)
        for pid in finished:
            # Race-tolerant pop: the await below yields, so a cancel_light_survey /
            # delete_plant landing mid-batch may have already removed a later pid —
            # skip it rather than KeyError-aborting the rest of the batch.
            sess = self._light_survey_sessions.pop(pid, None)
            if sess is None:
                continue
            await self._finish_light_survey(pid, sess, now)

    async def _finish_light_survey(
        self, plant_id: str, sess: dict[str, Any], now: datetime
    ) -> None:
        from dataclasses import replace as _dc_replace

        plant = self._plants.get(plant_id)
        summary = summarize_samples(sess["samples"])
        if plant is None or summary is None:
            # Plant deleted mid-survey, or the sensor never produced a usable
            # reading — report the failure instead of storing a lie.
            name = plant.name if plant is not None else plant_id
            _LOGGER.warning(
                "Light survey for %s produced no usable samples (sensor %s)", name, sess["sensor"]
            )
            if self.notifier is not None and plant is not None:
                await self.notifier.notify(
                    f"Light survey for {plant.name} collected no usable readings from "
                    f"{sess['sensor']} — check the sensor and try again.",
                    title="Light survey failed",
                    category=CATEGORY_INFORMATIONAL,
                    event_type="light_survey_failed",
                )
            return
        verdict = light_verdict(summary["lux_avg"], plant.lux_low, plant.lux_high)
        entry = make_survey_entry(
            ts=int(now.timestamp()),
            minutes=sess["minutes"],
            sensor_entity_id=sess["sensor"],
            summary=summary,
            verdict=verdict,
        )
        surveys = (entry, *plant.light_surveys)[:_MAX_SURVEYS_KEPT]
        self._plants.upsert(_dc_replace(plant, light_surveys=surveys))
        await self.async_save_plants()
        if self.notifier is not None:
            await self.notifier.notify(
                f"{verdict_text(verdict, plant.name)} "
                f"(avg {summary['lux_avg']:.0f} lux over {summary['samples']} readings"
                + (
                    f"; optimal {plant.lux_low}-{plant.lux_high} lux)"
                    if plant.lux_low is not None
                    else ")"
                ),
                title="Light survey complete",
                category=CATEGORY_INFORMATIONAL,
                event_type="light_survey_complete",
            )

    # ── Area-wide light surveys (v1.55) ────────────────────────────
    def start_area_light_survey(
        self, area: str, plant_ids: list[str], sensor_entity_id: str, minutes: int
    ) -> None:
        """Register ONE survey session for a light area; the tick samples it and,
        on completion, applies the reading to every listed plant. Caller validated."""
        from homeassistant.util import dt as dt_util

        now = dt_util.now()
        self._area_survey_sessions[area] = {
            "sensor": sensor_entity_id,
            "started": now,
            "until": now + timedelta(minutes=minutes),
            "minutes": minutes,
            "samples": [],
            "plant_ids": list(plant_ids),
        }

    def cancel_area_light_survey(self, area: str) -> bool:
        return self._area_survey_sessions.pop(area, None) is not None

    def area_survey_status(self) -> dict[str, dict[str, Any]]:
        """Active area sessions for the WS layer/panel: area -> progress info."""
        out: dict[str, dict[str, Any]] = {}
        for area, s in self._area_survey_sessions.items():
            out[area] = {
                "sensor": s["sensor"],
                "started": s["started"].isoformat(),
                "until": s["until"].isoformat(),
                "minutes": s["minutes"],
                "samples": len(s["samples"]),
                "plants": len(s["plant_ids"]),
            }
        return out

    async def _tick_area_surveys(self, now: datetime) -> None:
        """Sample each active area survey once per tick; finish + fan out when due."""
        if not self._area_survey_sessions:
            return
        finished: list[str] = []
        for area, sess in self._area_survey_sessions.items():
            val = self._sample_light_sensor(sess["sensor"])
            if val is not None:
                sess["samples"].append(val)
            if now >= sess["until"]:
                finished.append(area)
        for area in finished:
            sess = self._area_survey_sessions.pop(area, None)
            if sess is None:  # race: cancelled mid-batch
                continue
            await self._finish_area_light_survey(area, sess, now)

    async def _finish_area_light_survey(
        self, area: str, sess: dict[str, Any], now: datetime
    ) -> None:
        """Store the one reading on every plant still in the area, each with its own
        verdict vs its own optimal range. One summary notification for the area."""
        from dataclasses import replace as _dc_replace

        summary = summarize_samples(sess["samples"])
        if summary is None:
            _LOGGER.warning(
                "Area light survey %r produced no usable samples (sensor %s)",
                area,
                sess["sensor"],
            )
            if self.notifier is not None:
                await self.notifier.notify(
                    f"Light survey for area '{area}' collected no usable readings from "
                    f"{sess['sensor']} — check the sensor and try again.",
                    title="Area light survey failed",
                    category=CATEGORY_INFORMATIONAL,
                    event_type="area_light_survey_failed",
                )
            return
        ts = int(now.timestamp())
        applied = 0
        for pid in sess["plant_ids"]:
            plant = self._plants.get(pid)
            if plant is None:  # deleted mid-survey — skip, don't store a lie
                continue
            verdict = light_verdict(summary["lux_avg"], plant.lux_low, plant.lux_high)
            entry = make_survey_entry(
                ts=ts,
                minutes=sess["minutes"],
                sensor_entity_id=sess["sensor"],
                summary=summary,
                verdict=verdict,
            )
            surveys = (entry, *plant.light_surveys)[:_MAX_SURVEYS_KEPT]
            self._plants.upsert(_dc_replace(plant, light_surveys=surveys))
            applied += 1
        if applied:
            await self.async_save_plants()
        if self.notifier is not None:
            await self.notifier.notify(
                f"Light survey for area '{area}' complete — avg "
                f"{summary['lux_avg']:.0f} lux over {summary['samples']} readings, "
                f"applied to {applied} plant(s).",
                title="Area light survey complete",
                category=CATEGORY_INFORMATIONAL,
                event_type="area_light_survey_complete",
            )

    # ── Watering diagnosis (v1.35) ─────────────────────────────────

    def diagnose_zone_watering(self, zone_entity_id: str):
        """Assemble live inputs for the pure diagnosis rail. Advisory only."""
        from homeassistant.util import dt as dt_util

        from .watering_diagnosis import diagnose_zone

        zone_cfg = (self._config.get("zones") or {}).get(zone_entity_id) or {}
        current = None
        if zone_cfg.get("moisture_entities"):
            current, analysis_ids, _readings, _excl = self._zone_moisture_reading(zone_cfg)
            if not analysis_ids:
                current = None

        def _pct(key: str, default: float | None) -> float | None:
            v = zone_cfg.get(key, default)
            try:
                f = float(v)
            except (TypeError, ValueError):
                return None
            return f if math.isfinite(f) else None

        # Vision-health concerns from this zone's plants (bounded by the v1.33 rail).
        concerns: list[str] = []
        # v1.36 — the plants' latest light-survey verdicts (fresh within 120 days)
        # as corroborating stress signals for the rail.
        light_verdicts: list[dict] = []
        now_ts = dt_util.now().timestamp()
        fresh_cutoff = now_ts - 120 * 86400
        fresh_ceiling = now_ts + 86400  # a day of clock-skew slack; future-dated = stale
        for p in self._plants.by_zone(zone_entity_id):
            if isinstance(p.health, dict):
                concerns.extend(
                    str(c) for c in (p.health.get("concerns") or []) if isinstance(c, str)
                )
            if p.light_surveys:
                latest = p.light_surveys[0]  # newest-first, rail-cleaned on load
                if fresh_cutoff <= latest.get("ts", 0) <= fresh_ceiling:
                    light_verdicts.append({"plant": p.name, "verdict": latest.get("verdict")})

        # Thresholds default to the zone-config values only when sensors exist;
        # a sensorless zone keeps None thresholds -> STATUS_UNKNOWN from the rail.
        have_sensors = bool(zone_cfg.get("moisture_entities"))
        return diagnose_zone(
            zone_entity_id=zone_entity_id,
            now=dt_util.now(),
            current_pct=current,
            min_pct=_pct("min_pct", DEFAULT_ZONE_MIN_PCT) if have_sensors else None,
            target_pct=_pct("target_pct", DEFAULT_ZONE_TARGET_PCT) if have_sensors else None,
            max_pct=_pct("max_pct", DEFAULT_ZONE_MAX_PCT) if have_sensors else None,
            history=self._run_history.all(),
            plant_concerns=concerns,
            light_verdicts=light_verdicts,
        )

    # ── Care-task reminders (v1.35) ────────────────────────────────

    async def _tick_care_reminders(self, now: datetime) -> None:
        """Hourly: notify care tasks that are due (weekly re-nag, quiet-hours
        handled by the notifier's own delivery rules)."""
        if self._last_care_check is not None and now - self._last_care_check < timedelta(hours=1):
            return
        self._last_care_check = now
        now_ts = int(now.timestamp())
        due = self._care_tasks.needing_reminder(now_ts)
        if not due:
            return
        changed = False
        for task in due:
            subject = None
            if task.plant_id:
                plant = self._plants.get(task.plant_id)
                if plant is None:
                    continue  # dangling task; leave for the user to clean up
                subject = plant.name
            else:
                zone_state = self._hass.states.get(task.zone_entity_id)
                subject = (
                    zone_state.attributes.get("friendly_name") if zone_state else None
                ) or task.zone_entity_id
            if self.notifier is not None:
                await self.notifier.notify(
                    f"{task.display_name()} — {subject} is due (every {task.interval_days} "
                    "days). Mark it done in the panel's Yard tab when finished.",
                    title="Plant care due",
                    category=CATEGORY_INFORMATIONAL,
                    event_type="care_task_due",
                )
            self._care_tasks.upsert(task.notified(now_ts))
            changed = True
        if changed:
            await self.async_save_care_tasks()

    def clear_lockout(self) -> None:
        """End every zone-type lockout. The 72h rain baseline stays, so the same
        storm does not immediately re-arm - the next rainfall does."""
        had = any(until is not None for until in self._rain_lockout.until_by_type.values())
        if not had and self.lockout_until is None:
            return
        self._rain_lockout = self._rain_lockout.with_updates(
            until_by_type={},
            forecast_extended=set(),
            released_zones={},
        )
        self._recompute_lockout_until()
        self._touch_lockout_listeners()

    # ── Tick logic ─────────────────────────────────────────────────

    async def _tick(self, now: datetime) -> None:
        # v1.17.1 — `now` from async_track_time_interval is UTC. Convert
        # to local immediately so every downstream calc uses local-aware
        # datetimes. Critical for the planner: it uses from_dt.tzinfo to
        # localize each schedule's start_time, and a UTC tzinfo on a
        # user-entered "14:30" produced "14:30 UTC" = 07:30 local,
        # firing every schedule ~UTC-offset hours early.
        from homeassistant.util import dt as dt_util

        now = dt_util.as_local(now)
        # Freeze pause is checked even on the first tick so a scheduled
        # valve that is already open is closed as soon as the coordinator
        # is running. Birdbath runs are left alone.
        await self._refresh_freeze_pause(now)
        if self._freeze_pause_on:
            await self._stop_scheduled_runs_for_freeze()
        if self._last_tick is None:
            self._last_tick = now
            return

        # One classification pass for the birdbath-visibility checks below.
        self._lockout_tick_id += 1

        # Evaluate rain lockout on every tick, then flip the binary sensor
        # if a clock expired between notifications (should_poll is False).
        await self._evaluate_lockout(now)
        self._sync_lockout_sensor()

        # PRD #57: per-tick sensor-offline detection. Pushes one
        # notification per crossing; clears when sensor recovers.
        await self._check_sensor_availability()

        last = self._last_tick
        self._last_tick = now
        # v1.17 — persist last_tick so a restart within the lookback
        # window resumes from here instead of dropping the gap.
        self._config["_last_tick"] = now.isoformat()
        # Fire-and-forget the save (no await); Store serializes writes
        # internally and we'd rather not block the tick on disk I/O.
        self._hass.async_create_task(self.async_save_config())

        # v1.19 — drive the auto-soak state machines (guards rain
        # lockout internally; runs even when the schedule path below
        # early-returns during lockout).
        await self._tick_auto_soak(now)

        # v1.35 — sample active light surveys + hourly care-reminder check.
        # Both are advisory-only and must never break the watering tick.
        try:
            await self._tick_light_surveys(now)
            await self._tick_area_surveys(now)
            await self._tick_care_reminders(now)
        except Exception:
            _LOGGER.exception("Care/light tick failed (advisory features; watering unaffected)")

        # v1.64 - lockout is per zone type. A schedule fires unless every
        # zone it waters is locked. ignore_rain_lockout still opts a schedule
        # out entirely. Locked occurrences are recorded as skips here and kept
        # OUT of the resolver so they are not backfired when the lockout ends.
        # last_tick still advances either way.
        zone_buffer = self._config.get("zone_buffer_seconds")
        enabled_scheds = self._store.enabled_schedules()
        # Freeze skips are recorded and ledgered BEFORE rain-lockout skips
        # so a frozen occurrence is not also written as a rain-lockout skip,
        # and so it cannot be deferred and fired after the temperature rises.
        # Birdbath schedules stay in the firing set.
        if enabled_scheds and self._freeze_pause_on:
            await self._record_freeze_skips(enabled_scheds, last, now, zone_buffer)
        if enabled_scheds:
            await self._record_lockout_skips(enabled_scheds, last, now, zone_buffer)
        firing = [s for s in enabled_scheds if self._schedule_can_fire(s, now)]
        if not firing:
            return
        if len(firing) < len(enabled_scheds):
            _LOGGER.info(
                "Rain lockout active for some zone types; %d schedule(s) still firing",
                len(firing),
            )
        enabled_scheds = firing
        # v1.20 — size the window to the longest run so the resolver can see
        # a multi-hour run that started before the window and is still going
        # (the old fixed 2h blinded it to 4-5h Trees/Citrus cycles). Floor at
        # the cascade cap so within-cap deferrals are always visible too.
        horizon = timedelta(
            minutes=max(
                DEFAULT_CASCADE_CAP_MINUTES,
                longest_run_span_minutes(enabled_scheds, zone_buffer) + DEFAULT_BUFFER_MINUTES,
            )
        )
        upcoming = next_runs(
            enabled_scheds,
            from_dt=last - horizon,
            until_dt=now + horizon,
            zone_buffer_seconds=int(zone_buffer) if zone_buffer is not None else None,
            sun_times=self.sun_times,
        )
        # A multi-zone schedule can mix a locked type with an unlocked one.
        # Drop only the locked steps so they neither fire nor block the resolver.
        upcoming = [run for run in upcoming if not self._run_blocked_by_lockout(run, now)]
        if self._freeze_pause_on:
            upcoming = [run for run in upcoming if self._run_freeze_exempt(run)]
        # Honor a user-selected global conflict policy (Settings tab).
        # Unknown / missing → keep safe default of POLICY_DEFER_NEW.
        configured = self._config.get("conflict_policy", POLICY_DEFER_NEW)
        policy = configured if configured in _VALID_CONFLICT_POLICIES else POLICY_DEFER_NEW
        # v1.32 — one-zone-at-a-time across LIVE runs. Feed the resolver the runs
        # already in progress (manual, scheduled, or resumed after a restart) as
        # fixed COMMITTED blockers, so a due scheduled run is DEFERRED past them
        # instead of firing a second zone into a controller that runs one zone at a
        # time. The live registry is active_run_sessions (persisted by the run
        # services). A manual run is invisible to next_runs (it's not a schedule),
        # so this is the only thing that stops a schedule colliding with it.
        # Self-heal orphaned sessions first: a chunked run interrupted before its final
        # block (e.g. an HA restart mid-sequence) never clears its record, and the stale
        # session then phantom-reserves the one-zone controller for its whole original
        # window — silently blocking other zones. Prune the finished ones every tick.
        self._prune_stale_sessions(now)
        independent = self.independent_zones
        committed = committed_runs_from_sessions(
            self._config.get("active_run_sessions") or {}, now, independent_zones=independent
        )
        if committed:
            # Drop the already-fired scheduled occurrence a committed session stands
            # in for (its start is in the past) so the resolver models ONE busy
            # interval, not the committed run plus its adjustable twin. A FUTURE
            # occurrence of the same schedule stays — it must route around the run.
            fired = {(c.schedule_id, c.zone_entity_id) for c in committed if c.schedule_id}
            upcoming = [
                r
                for r in upcoming
                if (r.schedule_id, r.zone_entity_id) not in fired or r.start_at > now
            ]
        # v1.39 — gap-aware short-run insertion. A short scheduled run that fits
        # ENTIRELY inside a live chunked run's inter-block gap (with a safety
        # margin both sides — see gap_insertion.py) is pinned into that gap
        # instead of deferring hours behind the whole gap-inclusive span. The
        # pinned run is FIXED for the resolver (never moved; the long run's
        # block cadence is timer-driven and untouched) and fires through the
        # normal due path, so moisture/wind/hot-weather gates still evaluate at
        # fire time. Runs that fit no gap resolve exactly as before.
        #
        # v1.39 — fired-occurrence ledger: EVERY scheduled firing is recorded
        # (_record_run_fired) and its occurrence DROPPED from planning here.
        # A fired occurrence must never be re-planned: a gap-inserted one would
        # be re-inserted into the long run's NEXT gap (its scheduled start is
        # still blocked) and watered twice, and a finished chunked session's
        # occurrence used to re-enter planning as a past 'ghost' adjustable run
        # whose sweep cursor carried its WATER duration — gap-total SHORTER
        # than the real wall span — snapping runs chain-deferred behind it into
        # the past, out of the (last, now] due window, silently LOST (the
        # v1.38.x chain-deferral loss). With fired occurrences provably out of
        # planning, the resolver's stranded-run rescue below is safe: it can
        # only ever pull forward a run that truly never fired.
        fired_ledger = self._config.get("fired_occurrences") or {}
        if fired_ledger:
            upcoming = [r for r in upcoming if insertion_key(r) not in fired_ledger]
        insertions = plan_gap_insertions(
            upcoming,
            # v1.39.1 — only trust block plans whose timers are armed in THIS
            # uptime; a pre-restart ghost plan (or a resume-gated session)
            # stays a busy span but exposes no gaps (see _gap_trusted_sessions).
            self._gap_trusted_sessions(self._config.get("active_run_sessions") or {}),
            now,
            zone_buffer_seconds=int(zone_buffer) if zone_buffer is not None else None,
            tick_seconds=TICK_SECONDS,
            independent_zones=independent,
            fired_keys=frozenset(fired_ledger),
            # v1.39.1 — a run over the controller cap would be CHUNKED at
            # dispatch (blocks + inter-block gaps) and burst out of its host
            # gap; the planner must never pin one (see gap_insertion.py).
            controller_cap_minutes=int(
                self._config.get("controller_max_run_minutes", DEFAULT_CONTROLLER_MAX_RUN_MIN)
            ),
        )
        if insertions:
            upcoming = [
                (
                    replace(r, start_at=pin, reason=REASON_GAP_INSERTED)
                    if (pin := insertions.get(insertion_key(r))) is not None
                    else r
                )
                for r in upcoming
            ]
            _LOGGER.debug("Gap insertion plan this tick: %s", insertions)
        # v1.20 — NEVER-DROP. A run that can't be placed within the cascade cap is
        # deferred *late* and still fires, instead of being skipped. Compression
        # (shrinking adjustable runs) stays OFF (compress_floor_pct=100): we only
        # DEFER around committed runs, never compress one that has already started.
        resolved = resolve_conflicts(
            committed + upcoming,
            policy,
            compress_floor_pct=100,  # 100 = no compression (defer-late only)
            independent_zones=independent,
            # v1.39 — never-drop backstop: an unfired occurrence whose
            # placement snapped into the past (its blocker vanished, e.g. a
            # pruned chunked session) is re-placed at `now` so this tick's
            # due window catches it — but ONLY if we were actively deferring
            # it this uptime (_pending_seen), so runs deliberately skipped
            # during rain lockout or HA downtime are never backfired.
            rescue_stranded_before=last,
            rescue_stranded_at=now,
            rescue_eligible=lambda r: insertion_key(r) in self._pending_seen,
        )
        # Remember every occurrence currently planned in the future that was
        # genuinely DISPLACED past its scheduled start — deferred behind a
        # blocker, or pinned into a gap — the rescue-eligibility gate above.
        # v1.39.1: recording EVERY future-planned occurrence made slots that
        # later fell inside a rain lockout rescue-eligible (each pre-lockout
        # tick had already enumerated them), so the first post-lockout tick
        # backfired them all at once — the exact v1.17.3 flood the design
        # forbids. A never-displaced run needs no rescue eligibility: if its
        # slot arrives while HA is up and unlocked it fires via the
        # (last, now] due window; if the slot passes during lockout/downtime
        # it stays ineligible — skip, don't backfire. In-memory; pruned by
        # scheduled age once it grows (entries clear via _record_run_fired).
        for r in resolved:
            if (
                r.reason != REASON_COMMITTED
                and r.start_at > now
                and (
                    r.reason == REASON_GAP_INSERTED
                    or (r.scheduled_start_at is not None and r.start_at > r.scheduled_start_at)
                )
            ):
                self._pending_seen[insertion_key(r)] = r.scheduled_start_at
        if len(self._pending_seen) > 512:
            cutoff = now - timedelta(hours=48)
            self._pending_seen = {k: v for k, v in self._pending_seen.items() if v >= cutoff}
        due = due_runs_since(resolved, last, now)
        # Committed runs are blockers ONLY — never (re)fire one even if its actual
        # start_at falls inside this tick's (last, now] window (e.g. a manual run
        # that started seconds ago would otherwise be double-fired).
        due = [r for r in due if r.reason != REASON_COMMITTED]

        for run in due:
            # v1.20 — the resolver never drops a run anymore (compress →
            # defer-late instead). This branch now only catches a defensive
            # "skipped:" reason should one ever appear; the normal path fires
            # every due run. A run squeezed past the cap (deferred-late) still
            # fires, but we alert so the user knows the schedule is overpacked.
            if run.reason == REASON_DEFERRED_LATE:
                await self._notify_deferred_late(run)
            if run.reason.startswith("skipped:"):
                _LOGGER.info(
                    "Skipping run for %s (%s): %s",
                    run.zone_entity_id,
                    run.schedule_name,
                    run.reason,
                )
                # v1.16.2 — also write a SKIPPED record to History so the
                # user sees these in the panel (gate-skips from _fire_run,
                # plus any defensive resolver skip).
                zone_state = self._hass.states.get(run.zone_entity_id)
                zone_name = (
                    zone_state.attributes.get("friendly_name") if zone_state else None
                ) or run.zone_entity_id
                rec = self._run_history.record_skipped(
                    zone_entity_id=run.zone_entity_id,
                    zone_name=zone_name,
                    requested_minutes=run.duration_minutes,
                    schedule_id=run.schedule_id,
                    schedule_name=run.schedule_name,
                    fired_at=now,
                    reason=run.reason,
                    triggers={"conflict_resolver": {"verdict": run.reason}},
                )
                await self.async_save_run_history()
                # v1.17 — actionable "Run now" notification
                await self._notify_missed_run(rec, run)
                continue
            # Ledger BEFORE firing: whatever the gates decide (fire or skip),
            # this occurrence is DONE — dropped from every later tick's
            # planning (see the fired-occurrence ledger comment above).
            self._record_run_fired(run, now)
            await self._fire_run(run)

    def _record_run_fired(self, run, now: datetime) -> None:
        """v1.39 — the fired-occurrence ledger: remember that this scheduled
        occurrence has been consumed (fired, or gate-skipped at fire time),
        keyed by gap_insertion.insertion_key. The tick loop drops ledgered
        occurrences from planning entirely, replacing the old implicit
        protection (a fired run stranding behind the due window once its
        blockers cleared) — which broke down for chunked runs, whose 'ghost'
        occurrence carried water time instead of wall time and mis-placed the
        runs chained behind it (the v1.38.x chain-deferral loss). It also
        keeps a gap-inserted occurrence from being re-inserted into the long
        run's next gap and watered twice, and makes the resolver's stranded-
        run rescue safe (it can never pull forward an already-fired run).
        Entries prune after 24h — far beyond the longest possible blocking
        session (MAX_SCHEDULE_DURATION_MIN = 8h) — and the ledger persists in
        config so a restart can't forget a firing."""
        ledger = self._config.setdefault("fired_occurrences", {})
        ledger[insertion_key(run)] = now.isoformat()
        self._pending_seen.pop(insertion_key(run), None)
        cutoff = now - timedelta(hours=24)
        for key, fired_at in list(ledger.items()):
            try:
                if datetime.fromisoformat(fired_at) < cutoff:
                    del ledger[key]
            except (TypeError, ValueError):
                del ledger[key]  # malformed — drop rather than keep forever
        if run.reason == REASON_GAP_INSERTED:
            _LOGGER.info(
                "Firing %s (%s) inside a chunked run's inter-block gap at %s",
                run.zone_entity_id,
                run.schedule_name,
                run.start_at,
            )
        self._hass.async_create_task(self.async_save_config())

    async def _notify_missed_run(self, record, run) -> None:
        """v1.17 — actionable notification for a skipped/dropped run.

        Sends one notification per skip with a single "Run now (X min)"
        action button that, when tapped, triggers run_zone with the
        original planned duration. Honors the `notify_on_missed`
        setting (default true) and the notifier's enabled/quiet-hours
        rules just like any other notification.

        The action payload is packed directly into the button's `data`
        field (mobile_app spec) so the event listener doesn't need any
        side-table — entirely stateless.
        """
        if self.notifier is None:
            return
        notif_cfg = self._config.get("notifications", {})
        if not notif_cfg.get("notify_on_missed", True):
            return
        reason_short = run.reason.replace("skipped:", "").strip() or "system"
        message = (
            f"{record.schedule_name} ({record.zone_name}) was skipped — "
            f"{reason_short}. Tap to run now ({record.requested_minutes} min)."
        )
        await self.notifier.notify(
            message,
            title="Irrigation: Run missed",
            category=CATEGORY_IMPORTANT,
            event_type="run_missed",
            actions=[
                {
                    "action": RUN_MISSED_ACTION,
                    "title": f"Run now ({record.requested_minutes} min)",
                    "data": {
                        "zone_entity_id": record.zone_entity_id,
                        "minutes": record.requested_minutes,
                        "missed_record_id": record.id,
                        "schedule_id": record.schedule_id,
                        "schedule_name": record.schedule_name,
                    },
                },
                {"action": f"{RUN_MISSED_ACTION}_DISMISS", "title": "Dismiss"},
            ],
        )

    async def _notify_deferred_late(self, run) -> None:
        """v1.20 — alert when a run had to be deferred past the cascade cap.

        The run still fires (never dropped), but landing this far past its
        scheduled time means the schedules are oversubscribed — too many
        overlapping runs for one-zone-at-a-time to fit. Surfacing it lets
        the user space their start times before a hot afternoon backs up.
        Honors `notify_on_missed` (the same late/missed family opt-out).
        """
        if self.notifier is None:
            return
        notif_cfg = self._config.get("notifications", {})
        if not notif_cfg.get("notify_on_missed", True):
            return
        zone_state = self._hass.states.get(run.zone_entity_id)
        zone_name = (
            zone_state.attributes.get("friendly_name") if zone_state else None
        ) or run.zone_entity_id
        await self.notifier.notify(
            f"{run.schedule_name} ({zone_name}) is running late — the schedule is "
            f"oversubscribed (too many overlapping runs to fit one-zone-at-a-time). "
            f"It WILL still run; consider spacing your schedule start times.",
            title="Irrigation: running late",
            category=CATEGORY_IMPORTANT,
            event_type="run_deferred_late",
        )

    async def _fire_run(self, run) -> None:
        """Evaluate moisture + wind + hot-weather modifiers for `run`, then fire it.

        Builds a `triggers` snapshot dict along the way so the run history
        can show what gates were evaluated and how they decided. If any
        gate decides to skip, records a SKIPPED entry directly to history
        (the service path is not taken). Otherwise stashes the metadata
        in entry_data so the service handler can include it on the start
        record.
        """
        from homeassistant.util import dt as dt_util

        zone_id = run.zone_entity_id
        zone_cfg = self._config["zones"].get(zone_id, {})
        adjusted_minutes = run.duration_minutes
        skip_reasons: list[str] = []
        boost_reasons: list[str] = []
        triggers: dict[str, Any] = {}

        # v1.17.3 — look up the schedule for per-schedule gate opt-outs
        # (ignore_wind / ignore_hot_weather). Moisture gate still runs
        # because it's per-zone — there's no analogous "ignore" since
        # the user just wouldn't bind a moisture sensor to a bird-bath
        # zone.
        sched = self._store.get(run.schedule_id)
        ignore_wind = bool(sched and sched.ignore_wind)
        ignore_hot = bool(sched and sched.ignore_hot_weather)

        # Freeze pause has no per-schedule opt-out. ignore_wind,
        # ignore_hot_weather, and ignore_rain_lockout do not bypass it.
        # The birdbath is the only exemption.
        if self.freeze_pause_active() and not self._run_freeze_exempt(run):
            status = self.freeze_public_state()
            triggers["freeze_pause"] = status
            skip_reasons.append(FREEZE_PAUSE_REASON)

        adjusted_minutes, m_skip = self._evaluate_moisture_gate(
            zone_cfg, zone_id, adjusted_minutes, triggers
        )
        if m_skip:
            skip_reasons.append(m_skip)
        if not skip_reasons and not ignore_wind:
            w_skip = self._evaluate_wind_gate(triggers)
            if w_skip:
                skip_reasons.append(w_skip)
        elif ignore_wind:
            # Note in triggers so History shows the gate was deliberately skipped
            triggers["wind"] = {"ignored_by_schedule": True}
        if not skip_reasons and not ignore_hot:
            adjusted_minutes, boost_note = self._evaluate_hot_weather_gate(
                adjusted_minutes, triggers
            )
            if boost_note:
                boost_reasons.append(boost_note)
        elif ignore_hot:
            triggers["hot_weather"] = {"ignored_by_schedule": True}

        # v1.39 — a gap-inserted run was sized to fit its inter-block gap with
        # margin; a hot-weather boost could stretch it past the tail margin
        # INTO the long run's next block (two valves open — the inviolable
        # one-zone-at-a-time break). Clamp back to the planned duration:
        # extension is dangerous, shortening (moisture gate) is always fine.
        if run.reason == REASON_GAP_INSERTED:
            gap_note: dict[str, Any] = {"fired_in_gap": True}
            if adjusted_minutes > run.duration_minutes:
                gap_note["boost_clamped_to_fit_gap"] = True
                adjusted_minutes = run.duration_minutes
            # v1.39.1 belt — run_zone CHUNKS anything over the controller cap
            # into blocks separated by block_gap_seconds; the chunked wall time
            # bursts out of the host gap into the long run's next block (two
            # valves on the shared manifold). plan_gap_insertions never pins a
            # would-chunk run, so this only trips if the cap was lowered between
            # planning and firing — skip instead of dispatching. The skip path
            # records history + sends the actionable "Run now" notification,
            # and the ledger already consumed the occurrence, so it is never
            # re-inserted into a later gap.
            cap = int(
                self._config.get("controller_max_run_minutes", DEFAULT_CONTROLLER_MAX_RUN_MIN)
            )
            if adjusted_minutes > cap:
                gap_note["exceeds_controller_cap"] = cap
                skip_reasons.append(
                    f"gap-inserted run of {adjusted_minutes} min exceeds the {cap}-min "
                    "controller cap (chunked delivery would burst its host gap)"
                )
            triggers["gap_insertion"] = gap_note

        # Resolve a friendly zone name (state attribute → entity_id fallback).
        zone_state = self._hass.states.get(zone_id)
        zone_name = (zone_state.attributes.get("friendly_name") if zone_state else None) or zone_id

        if skip_reasons:
            _LOGGER.info(
                "Skipped scheduled run for %s: %s",
                zone_id,
                "; ".join(skip_reasons),
            )
            rec = self._run_history.record_skipped(
                zone_entity_id=zone_id,
                zone_name=zone_name,
                requested_minutes=run.duration_minutes,
                schedule_id=run.schedule_id,
                schedule_name=run.schedule_name,
                fired_at=dt_util.now(),
                reason="; ".join(skip_reasons),
                triggers=triggers,
            )
            await self.async_save_run_history()
            # v1.17 — also send the actionable "Run now?" notification
            # for gate skips (moisture / wind / hot-weather decisions).
            # The notifier honors `notify_on_missed` so users can opt
            # out without losing other notifications.
            await self._notify_missed_run(rec, run)
            return

        for r in boost_reasons:
            _LOGGER.info("Adjusted run for %s: %s", zone_id, r)

        # Stash metadata for the service handler to pick up — lets the
        # history record include schedule/trigger info even though the
        # service-call signature itself can't carry extras.
        entry_data = self._hass.data.get(DOMAIN, {}).get(self._entry_id)
        if entry_data is not None:
            entry_data.setdefault("pending_run_meta", {})[zone_id] = {
                "schedule_id": run.schedule_id,
                "schedule_name": run.schedule_name,
                "requested_minutes": run.duration_minutes,
                "triggers": triggers,
                "zone_name": zone_name,
            }

        _LOGGER.info(
            "Dispatching run: %s for %d min (schedule %s) — async; run_zone reports "
            "actual start/failure",
            zone_id,
            adjusted_minutes,
            run.schedule_name,
        )
        # Dispatch through run_zone. A run longer than the controller's
        # per-activation cap (Rachio ~60 min) is split into back-to-back blocks
        # inside handle_run_zone (v1.25) — the single funnel both scheduled and
        # manual runs share — so nothing controller-specific lives here.
        try:
            await self._hass.services.async_call(
                DOMAIN,
                "run_zone",
                {"entity_id": zone_id, "minutes": adjusted_minutes},
                blocking=False,
            )
        except Exception:
            _LOGGER.exception("Failed to fire scheduled run for %s", zone_id)
            # Clean up the stash so a later manual run doesn't accidentally
            # inherit the scheduled metadata.
            if entry_data is not None:
                entry_data.get("pending_run_meta", {}).pop(zone_id, None)

    # ── Per-gate evaluators (extracted from _fire_run in v1.16) ──

    def _zone_moisture_reading(self, zone_cfg: dict):
        """v1.19 — shared moisture read for the gate AND auto-soak.

        Applies the per-sensor analysis opt-out: entities listed in
        `moisture_excluded` stay bound for display but are filtered out
        before combining. Returns (combined_pct_or_None, analysis_ids,
        readings, excluded_ids)."""
        moisture_entities = zone_cfg.get("moisture_entities") or []
        excluded = set(zone_cfg.get("moisture_excluded") or [])
        analysis_ids = [e for e in moisture_entities if e not in excluded]
        readings: list[float] = []
        for ent in analysis_ids:
            state = self._hass.states.get(ent)
            if state is None or state.state in ("unknown", "unavailable"):
                continue
            try:
                readings.append(float(state.state))
            except (TypeError, ValueError):
                continue
        combine_mode = zone_cfg.get("combine_mode", COMBINE_AVERAGE)
        current = combine_moisture(readings, combine_mode)
        return current, analysis_ids, readings, sorted(excluded & set(moisture_entities))

    def _prune_stale_sessions(self, now: datetime) -> None:
        """Drop run sessions whose deadline (+ buffer + catch margin) has passed. An
        orphaned session — a chunked run interrupted before its final block never cleared
        its record — otherwise lingers and phantom-reserves the one-zone controller for
        its whole original window, silently blocking other zones (this is exactly how an
        app update that restarts HA mid-run could stop watering). Such a session is
        ALREADY ignored as a blocker (same threshold), so pruning changes no scheduling
        decision — it only stops orphans surviving across restarts, so the store self-heals.
        """
        sessions = self._config.get("active_run_sessions")
        if not sessions:
            return
        stale = stale_session_zones(sessions, now)
        if not stale:
            return
        for zone in stale:
            sessions.pop(zone, None)
        _LOGGER.info("Pruned %d finished run session(s) from the store: %s", len(stale), stale)
        self._hass.async_create_task(self.async_save_config())

    def _gap_trusted_sessions(self, sessions: dict) -> dict:
        """v1.39.1 — filter ``active_run_sessions`` for gap insertion: strip the
        recorded block plan (``blocks`` + ``block_gap_seconds``) from any session
        whose timers are NOT armed in this uptime — one whose ``started_at``
        predates ``_uptime_started_at`` (a pre-restart ghost: its block/auto-stop
        timers died with HA, so the plan's "gaps" may not be idle at all — the
        interrupted block's valve can still be physically open) or one marked
        ``resuming_gated`` (resume deferred; the valve is off waiting to retry,
        and the plan will be re-recorded fresh when the resume succeeds).

        The session itself is KEPT — it must still count as a busy span so a
        blocked short run stays deferred — only its gap windows become
        untrusted (no ``blocks`` -> ``session_gap_windows`` yields none: no
        insertion, fail safe). A successful resume re-enters run_zone, which
        re-records the session with a fresh ``started_at`` and re-armed
        timers, so insertion resumes automatically. Unparseable ``started_at``
        or tz mismatch -> untrusted (fail safe)."""
        if not isinstance(sessions, dict) or not sessions:
            return {}
        out: dict = {}
        for zone, s in sessions.items():
            if not isinstance(s, dict) or "blocks" not in s:
                out[zone] = s  # nothing to strip (plan-less sessions expose no gaps)
                continue
            trusted = not s.get("resuming_gated")
            if trusted:
                trusted = False  # prove this-uptime freshness or stay untrusted
                up = self._uptime_started_at
                try:
                    started = datetime.fromisoformat(str(s.get("started_at")))
                    if up is not None and (started.tzinfo is None) == (up.tzinfo is None):
                        trusted = started >= up
                except (TypeError, ValueError):
                    trusted = False
            if trusted:
                out[zone] = s
            else:
                out[zone] = {k: v for k, v in s.items() if k not in ("blocks", "block_gap_seconds")}
        return out

    # ── Auto-soak recovery (v1.19) ────────────────────────────────

    def _other_zone_busy(self, zone_id: str, now: datetime) -> bool:
        """True when a DIFFERENT zone has a live committed run (manual / scheduled /
        resumed) — i.e. the one-zone-at-a-time controller is busy elsewhere. The
        scheduled tick is already serialized by resolve_conflicts, but AUTO-SOAK fires
        outside that path, so it must consult this before opening a valve or it could
        drive a second zone into a running one (hydraulic collision on a single-zone
        controller). Reuses the same committed-blocker definition as the resolver —
        including the independent-supply exemption, so an independent zone's run neither
        counts as busy here nor is itself gated by one."""
        sessions = self._config.get("active_run_sessions") or {}
        blockers = committed_runs_from_sessions(
            sessions, now, independent_zones=self.independent_zones
        )
        return any(r.zone_entity_id != zone_id for r in blockers)

    async def _tick_auto_soak(self, now: datetime) -> None:
        """Closed-loop low-moisture recovery, driven once per tick.

        For each zone with auto_soak_enabled: when effective moisture
        (excluded sensors filtered out) drops below min_pct, run the
        zone for soak_run_minutes, wait soak_wait_minutes for the water
        to absorb, re-read, and repeat — until moisture >= min_pct or
        soak_max_cycles is exhausted (then notify + cooldown).
        """
        for zone_id, zone_cfg in (self._config.get("zones") or {}).items():
            if self.freeze_pause_active() and not self._zone_freeze_exempt(zone_id):
                # Automatic soak watering follows the same freeze pause as
                # schedules. A birdbath zone is exempt.
                if zone_id in self._soak_state:
                    _LOGGER.info("Auto-soak %s: freeze pause active, abandoning", zone_id)
                    self._soak_state.pop(zone_id, None)
                continue
            if self.is_zone_locked_out(zone_id, now):
                # This zone's type is locked. Other types keep soaking.
                if zone_id in self._soak_state:
                    _LOGGER.info(
                        "Auto-soak %s: rain lockout active for its zone type, abandoning",
                        zone_id,
                    )
                    self._soak_state.pop(zone_id, None)
                continue
            if not zone_cfg.get("auto_soak_enabled"):
                self._soak_state.pop(zone_id, None)
                continue
            if zone_cfg.get("moisture_disabled"):
                continue  # moisture is display-only for this zone

            state = self._soak_state.get(zone_id)
            if state is None:
                cooldown = self._soak_cooldown.get(zone_id)
                if cooldown and now < cooldown:
                    continue
                current, analysis_ids, _readings, _excl = self._zone_moisture_reading(zone_cfg)
                if current is None or not analysis_ids:
                    continue  # can't close the loop without a reading
                min_pct = float(zone_cfg.get("min_pct", DEFAULT_ZONE_MIN_PCT))
                if current >= min_pct:
                    continue
                zone_state = self._hass.states.get(zone_id)
                if zone_state is not None and zone_state.state == "on":
                    continue  # already watering (scheduled/manual) — let it finish
                if self._other_zone_busy(zone_id, now):
                    continue  # one-zone-at-a-time: another zone is watering
                await self._start_soak_run(zone_id, zone_cfg, now, cycle=1, current=current)
                continue

            if now < state["until"]:
                continue  # current phase still in progress

            if state["phase"] == "running":
                # Run finished (run_zone's auto-stop handles the valve);
                # let the water soak in before re-reading.
                wait_min = int(zone_cfg.get("soak_wait_minutes", _SOAK_DEFAULT_WAIT_MIN))
                state["phase"] = "soaking"
                state["until"] = now + timedelta(minutes=wait_min)
                continue

            # phase == "soaking" → soak finished, re-examine the sensors
            current, analysis_ids, _readings, _excl = self._zone_moisture_reading(zone_cfg)
            min_pct = float(zone_cfg.get("min_pct", DEFAULT_ZONE_MIN_PCT))
            if current is None or not analysis_ids:
                _LOGGER.info(
                    "Auto-soak %s: lost moisture reading mid-sequence, abandoning", zone_id
                )
                self._soak_state.pop(zone_id, None)
                continue
            if current >= min_pct:
                _LOGGER.info(
                    "Auto-soak %s: recovered to %.1f%% (min %.0f%%) after %d cycle(s)",
                    zone_id,
                    current,
                    min_pct,
                    state["cycle"],
                )
                self._soak_state.pop(zone_id, None)
                continue
            max_cycles = int(zone_cfg.get("soak_max_cycles", _SOAK_DEFAULT_MAX_CYCLES))
            if state["cycle"] >= max_cycles:
                self._soak_state.pop(zone_id, None)
                self._soak_cooldown[zone_id] = now + timedelta(minutes=_SOAK_GIVE_UP_COOLDOWN_MIN)
                zone_state = self._hass.states.get(zone_id)
                friendly = (
                    zone_state.attributes.get("friendly_name") if zone_state else None
                ) or zone_id
                _LOGGER.warning(
                    "Auto-soak %s: still %.1f%% (min %.0f%%) after %d cycles — cooldown %d min",
                    zone_id,
                    current,
                    min_pct,
                    max_cycles,
                    _SOAK_GIVE_UP_COOLDOWN_MIN,
                )
                if self.notifier is not None:
                    await self.notifier.notify(
                        f"Auto-soak couldn't raise {friendly} above its minimum "
                        f"({current:.0f}% after {max_cycles} run/soak cycles, min "
                        f"{min_pct:.0f}%). Check the moisture sensors and irrigation "
                        f"lines. Won't retry for {_SOAK_GIVE_UP_COOLDOWN_MIN // 60} hours.",
                        title="Irrigation: auto-soak gave up",
                        category=CATEGORY_IMPORTANT,
                        event_type="auto_soak_gave_up",
                    )
                continue
            zone_state = self._hass.states.get(zone_id)
            if zone_state is not None and zone_state.state == "on":
                continue  # a scheduled/manual run for this zone is live — let it finish
            if self._other_zone_busy(zone_id, now):
                continue  # one-zone-at-a-time: wait for the other zone to finish
            await self._start_soak_run(
                zone_id, zone_cfg, now, cycle=state["cycle"] + 1, current=current
            )

    async def _start_soak_run(
        self, zone_id: str, zone_cfg: dict, now: datetime, *, cycle: int, current: float
    ) -> None:
        """Fire one soak-cycle run via run_zone, labeled for History."""
        run_min = int(zone_cfg.get("soak_run_minutes", _SOAK_DEFAULT_RUN_MIN))
        max_cycles = int(zone_cfg.get("soak_max_cycles", _SOAK_DEFAULT_MAX_CYCLES))
        min_pct = float(zone_cfg.get("min_pct", DEFAULT_ZONE_MIN_PCT))
        entry_data = self._hass.data.get(DOMAIN, {}).get(self._entry_id)
        if entry_data is not None:
            # Label the run in History as an auto-soak cycle (the meta
            # stash is how scheduled runs carry context into run_zone).
            entry_data.setdefault("pending_run_meta", {})[zone_id] = {
                "schedule_id": None,
                "schedule_name": f"Auto-soak cycle {cycle}/{max_cycles}",
                "requested_minutes": run_min,
                "triggers": {
                    "auto_soak": {
                        "cycle": cycle,
                        "max_cycles": max_cycles,
                        "moisture_pct": current,
                        "min_pct": min_pct,
                    }
                },
                "zone_name": None,
            }
        self._soak_state[zone_id] = {
            "phase": "running",
            "cycle": cycle,
            "until": now + timedelta(minutes=run_min),
        }
        _LOGGER.info(
            "Auto-soak %s: cycle %d/%d — %.1f%% < min %.0f%%, running %d min",
            zone_id,
            cycle,
            max_cycles,
            current,
            min_pct,
            run_min,
        )
        try:
            await self._hass.services.async_call(
                DOMAIN,
                "run_zone",
                {"entity_id": zone_id, "minutes": run_min},
                blocking=False,
            )
        except Exception:
            _LOGGER.exception("Auto-soak %s: run_zone failed", zone_id)
            self._soak_state.pop(zone_id, None)

    def _evaluate_moisture_gate(
        self,
        zone_cfg: dict,
        zone_id: str,
        adjusted_minutes: int,
        triggers: dict,
    ) -> tuple[int, str | None]:
        """Read moisture sensors, populate triggers["moisture"], return
        (possibly-adjusted minutes, skip reason or None).

        No moisture binding → no-op. Multiple sensors → combined via
        the zone's `combine_mode`. The evaluate_moisture decision either
        adjusts the runtime (boost / cut) or returns a skip reason."""
        moisture_entities = zone_cfg.get("moisture_entities") or []
        if not moisture_entities:
            return adjusted_minutes, None

        # v1.18.4 — per-zone moisture opt-out. Sensors stay bound for
        # display, but the gate is a no-op: no saturated-skip, no
        # runtime adjustment, and require_moisture_reading is moot.
        # Recorded in triggers so History shows the gate was
        # deliberately bypassed rather than silently absent.
        if zone_cfg.get("moisture_disabled"):
            triggers["moisture"] = {"disabled_by_config": True}
            return adjusted_minutes, None

        current, analysis_ids, readings, excluded_ids = self._zone_moisture_reading(zone_cfg)
        # v1.19 — every bound sensor excluded from analysis ⇒ nothing to
        # decide with. Treat like "no moisture binding" (no-op, even if
        # require_moisture_reading is on — the user excluded them all on
        # purpose) but leave a breadcrumb in triggers.
        if not analysis_ids:
            triggers["moisture"] = {"all_sensors_excluded": True, "excluded": excluded_ids}
            return adjusted_minutes, None
        min_pct = float(zone_cfg.get("min_pct", DEFAULT_ZONE_MIN_PCT))
        target_pct = float(zone_cfg.get("target_pct", DEFAULT_ZONE_TARGET_PCT))
        max_pct = float(zone_cfg.get("max_pct", DEFAULT_ZONE_MAX_PCT))
        triggers["moisture"] = {
            "entities": list(analysis_ids),
            "excluded": excluded_ids,
            "readings": readings,
            "combined_pct": current,
            "combine_mode": zone_cfg.get("combine_mode", COMBINE_AVERAGE),
            "min_pct": min_pct,
            "target_pct": target_pct,
            "max_pct": max_pct,
            "decision": "no_reading" if current is None else "ok",
        }
        if current is None:
            # v1.18 — fail-closed option. When require_moisture_reading is
            # set on this zone and NO sensor produced a value (all offline
            # / unavailable / non-numeric), skip the run rather than
            # watering blind. Default off → legacy fail-open behavior
            # (water anyway when sensors are dark).
            if zone_cfg.get("require_moisture_reading"):
                triggers["moisture"]["decision"] = "skip_no_reading"
                return adjusted_minutes, (
                    "no moisture reading available and require_moisture_reading is on "
                    f"(sensors: {', '.join(analysis_ids)})"
                )
            return adjusted_minutes, None
        decision = evaluate_moisture(
            current=current,
            min_pct=min_pct,
            target=target_pct,
            max_pct=max_pct,
            base_minutes=adjusted_minutes,
        )
        _LOGGER.info("Moisture decision for %s: %s", zone_id, decision.reason)
        if decision.skip:
            triggers["moisture"]["decision"] = "skip"
            return adjusted_minutes, decision.reason
        triggers["moisture"]["decision"] = "ok"
        triggers["moisture"]["adjusted_minutes"] = decision.runtime_minutes
        return decision.runtime_minutes, None

    def _evaluate_wind_gate(self, triggers: dict) -> str | None:
        """PRD #52 — defer if current wind ≥ threshold. Threshold of 0
        or missing → off, returns None without touching triggers."""
        wind_threshold = self._config.get("wind_defer_mph", 0)
        if not wind_threshold or float(wind_threshold) <= 0:
            return None
        wind = self._read_current_wind_mph()
        deferred = evaluate_wind_defer(wind, float(wind_threshold))
        triggers["wind"] = {
            "mph": wind,
            "threshold_mph": float(wind_threshold),
            "deferred": deferred,
        }
        if deferred:
            return f"wind defer (current {wind} mph >= {wind_threshold} mph)"
        return None

    def _evaluate_hot_weather_gate(
        self, adjusted_minutes: int, triggers: dict
    ) -> tuple[int, str | None]:
        """Hot-weather runtime boost. Returns (new minutes, boost-note
        for logging or None). No threshold configured → no-op."""
        forecast_high = self._read_forecast_high()
        threshold = self._config.get("hot_threshold_f")
        boost_pct = self._config.get("boost_percent", 0)
        if forecast_high is None or threshold is None:
            return adjusted_minutes, None
        hw = evaluate_hot_weather(
            daily_high_f=forecast_high,
            threshold_f=float(threshold),
            boost_percent=int(boost_pct),
        )
        triggers["hot_weather"] = {
            "forecast_high_f": forecast_high,
            "threshold_f": float(threshold),
            "boost_percent": int(boost_pct),
            "applied_multiplier": hw.multiplier,
            "boost_applied": bool(hw.boost),
        }
        if not hw.boost:
            return adjusted_minutes, None
        # Clamp to the same absolute ceiling the service boundary enforces. Without this
        # a long base run x boost can exceed MAX_SCHEDULE_DURATION_MIN; because _fire_run
        # dispatches run_zone with blocking=False, the boundary's ValueError would be
        # raised inside a fire-and-forget task (not caught here) and the run would vanish
        # silently on the hottest days.
        new_minutes = min(
            MAX_SCHEDULE_DURATION_MIN, max(1, round(adjusted_minutes * hw.multiplier))
        )
        note = f"hot-weather boost (high {forecast_high}F >= {threshold}F) x{hw.multiplier:.2f}"
        return new_minutes, note

    # ── Rain lockout ──────────────────────────────────────────────

    def _recompute_lockout_until(self) -> None:
        """Banner clock = the latest still-active per-type end, or None."""
        try:
            from homeassistant.util import dt as dt_util

            now = dt_util.now()
        except Exception:
            now = None
        active = self._visible_lockout_untils(now)
        self.lockout_until = max(active) if active else None

    def _touch_lockout_listeners(self) -> None:
        try:
            from homeassistant.util import dt as dt_util

            self._lockout_sensor_on = self._any_lockout_active(dt_util.now())
        except Exception:
            self._lockout_sensor_on = self.lockout_until is not None
        self._notify_lockout_change()
        self._schedule_lockout_expiry()

    def _sync_lockout_sensor(self) -> bool:
        """Write the binary sensor when a lockout expires without an extend/clear.

        The entity uses ``should_poll = False`` and only publishes on the
        listener, so a clock that simply runs out used to leave it stuck ON.
        Returns True when this call already armed the next expiry timer.
        """
        try:
            from homeassistant.util import dt as dt_util

            now = dt_util.now()
        except Exception:
            return False
        active = self._any_lockout_active(now)
        if active == self._lockout_sensor_on:
            return False
        self._lockout_sensor_on = active
        self._notify_lockout_change()
        self._schedule_lockout_expiry()
        return True

    def _on_lockout_expiry(self, _now: datetime | None = None) -> None:
        """async_track_point_in_time callback - sensor OFF at lockout_until."""
        self._cancel_lockout_expiry = None
        self._recompute_lockout_until()
        if not self._sync_lockout_sensor():
            # Still holding another type: publish the new until and arm one timer.
            self._notify_lockout_change()
            self._schedule_lockout_expiry()

    def _schedule_lockout_expiry(self) -> None:
        cancel = self._cancel_lockout_expiry
        self._cancel_lockout_expiry = None
        if cancel is not None:
            try:
                cancel()
            except Exception:
                _LOGGER.debug("rain lockout expiry unschedule failed", exc_info=True)
        try:
            from homeassistant.util import dt as dt_util

            now = dt_util.now()
            upcoming = self._visible_lockout_untils(now)
            if not upcoming:
                return
            from homeassistant.core import callback
            from homeassistant.helpers.event import async_track_point_in_time

            @callback
            def _fire_on_loop(_now):
                # Must be a callback: async_track_point_in_time runs a plain
                # function in the executor, and async_write_ha_state from a
                # thread raises. The sensor would stay ON.
                self._on_lockout_expiry(_now)

            self._cancel_lockout_expiry = async_track_point_in_time(
                self._hass, _fire_on_loop, min(upcoming)
            )
        except Exception:
            _LOGGER.debug("rain lockout expiry timer not armed", exc_info=True)

    async def _load_rain_lockout(self) -> None:
        """Read the lockout document. Does not write any store, including schedules."""
        try:
            data = await _async_load_rain_lockout(self._hass, self._entry_id)
            self._rain_lockout = StoredRainLockout.from_dict(data)
        except Exception:
            _LOGGER.exception("rain lockout load failed; starting unlocked")
            self._rain_lockout = StoredRainLockout()
        self._recompute_lockout_until()
        try:
            from homeassistant.util import dt as dt_util

            self._lockout_sensor_on = self._any_lockout_active(dt_util.now())
        except Exception:
            self._lockout_sensor_on = False
        self._schedule_lockout_expiry()

    async def async_save_rain_lockout(self) -> None:
        try:
            await _async_save_rain_lockout(self._hass, self._entry_id, self._rain_lockout.to_dict())
        except Exception:
            _LOGGER.debug("rain lockout persist skipped", exc_info=True)

    def _rain_floor(self) -> float:
        try:
            return float(self._config.get("rain_lockout_min_inches", RAIN_LOCKOUT_MIN_INCHES))
        except (TypeError, ValueError):
            return RAIN_LOCKOUT_MIN_INCHES

    def _lockout_daily_eto(self, forecast_daily: Any) -> float | None:
        """Max of the live weekly ETo / 7 and the forecast daily ETo."""
        current = None
        try:
            week = float(self.eto_status().get("eto_in_week"))
            if math.isfinite(week) and week > 0:
                current = week / 7.0
        except (TypeError, ValueError, AttributeError):
            current = None
        return reference_daily_eto(current, forecast_daily)

    def _zone_friendly(self, zone_id: str) -> str:
        try:
            state = self._hass.states.get(zone_id)
        except Exception:
            return ""
        if state is None:
            return ""
        attrs = getattr(state, "attributes", None)
        if not isinstance(attrs, dict):
            return ""
        name = attrs.get("friendly_name")
        return name if isinstance(name, str) else ""

    def _establishment_window(self, sched, today) -> bool:
        if getattr(sched, "created_via", "") != "establishment":
            return False
        # A watering hold disables schedules. A paused establishment window
        # must not keep the zone exempt from the rain lockout.
        if not getattr(sched, "enabled", False):
            return False
        start = getattr(sched, "start_date", None)
        end = getattr(sched, "end_date", None)
        if start is not None and today < start:
            return False
        return not (end is not None and today > end)

    def _classify_zone_uncached(self, zone_entity_id: str) -> str:
        """Classify one zone. Does not touch the report cache."""
        zones = self._config.get("zones") if isinstance(self._config.get("zones"), dict) else {}
        cfg = zones.get(zone_entity_id)
        cfg = cfg if isinstance(cfg, dict) else {}
        override = cfg.get("lockout_zone_type")
        if isinstance(override, str) and override in ALL_ZONE_TYPES:
            return override
        category = cfg.get("category") if isinstance(cfg.get("category"), str) else None
        schedules = []
        try:
            schedules = [
                sched
                for sched in self._store.all()
                if any(step.zone_entity_id == zone_entity_id for step in sched.all_steps())
            ]
        except Exception:
            schedules = []
        establishment = False
        if any(getattr(sched, "created_via", "") == "establishment" for sched in schedules):
            try:
                from homeassistant.util import dt as dt_util

                today = dt_util.now().date()
            except Exception:
                today = None
            if today is not None:
                establishment = any(self._establishment_window(sched, today) for sched in schedules)
        presets: list[str] = []
        try:
            presets = [
                preset
                for plant in self._plants.by_zone(zone_entity_id)
                if (preset := getattr(plant, "care_plan_preset", None))
            ]
        except Exception:
            presets = []
        profiles = [getattr(sched, "split_profile", "") or "" for sched in schedules]
        return classify_zone(
            entity_id=zone_entity_id,
            friendly_name=self._zone_friendly(zone_entity_id),
            category=category,
            schedule_profiles=tuple(profiles),
            plant_presets=tuple(presets),
            establishment_active=establishment,
        )

    def _classification_token(self) -> tuple:
        zones = self._config.get("zones") if isinstance(self._config.get("zones"), dict) else {}
        zone_bits = []
        for zone_id in sorted(zones):
            cfg = zones.get(zone_id)
            cfg = cfg if isinstance(cfg, dict) else {}
            zone_bits.append((zone_id, cfg.get("category"), cfg.get("lockout_zone_type")))
        try:
            sched_bits = tuple(
                (
                    sched.id,
                    tuple(step.zone_entity_id for step in sched.all_steps()),
                    sched.created_via,
                    sched.split_profile,
                    sched.start_date,
                    sched.end_date,
                    sched.enabled,
                )
                for sched in self._store.all()
            )
        except Exception:
            sched_bits = ()
        try:
            plant_bits = tuple(
                (plant.id, plant.zone_entity_id, plant.care_plan_preset)
                for plant in self._plants.all()
            )
        except Exception:
            plant_bits = ()
        # The date drops germination when end_date passes without a schedule
        # edit. Friendly names and every step zone are part of classification.
        try:
            from homeassistant.util import dt as dt_util

            today = dt_util.now().date()
        except Exception:
            today = None
        names = tuple(
            (zone_id, self._zone_friendly(zone_id)) for zone_id in self._zone_ids_for_lockout()
        )
        return (tuple(zone_bits), sched_bits, plant_bits, names, today)

    def zone_lockout_type(self, zone_entity_id: str) -> str:
        """Resolved type. Cached until zone config, schedules, or plants change."""
        report = self.zone_lockout_report()
        found = report.get(zone_entity_id)
        if found is not None:
            return str(found["type"])
        return self._classify_zone_uncached(zone_entity_id)

    def _zone_ids_for_lockout(self) -> list[str]:
        zones = self._config.get("zones") if isinstance(self._config.get("zones"), dict) else {}
        ids: set[str] = set(zones)
        try:
            for sched in self._store.all():
                for step in sched.all_steps():
                    ids.add(step.zone_entity_id)
        except Exception:
            pass
        try:
            for plant in self._plants.all():
                ids.add(plant.zone_entity_id)
        except Exception:
            pass
        return sorted(zone_id for zone_id in ids if isinstance(zone_id, str))

    def zone_lockout_report(self) -> dict[str, dict[str, str | None]]:
        """Resolved lockout type for every known zone.

        Cached so a sensor attribute read does not re-classify. ``source`` is
        ``override`` when ``zones.<id>.lockout_zone_type`` is a known type,
        otherwise ``classified`` (unclassified zones are turf).
        """
        token = self._classification_token()
        if self._zone_class_report is not None and token == self._zone_class_token:
            return self._zone_class_report
        zones = self._config.get("zones") if isinstance(self._config.get("zones"), dict) else {}
        report: dict[str, dict[str, str | None]] = {}
        for zone_id in self._zone_ids_for_lockout():
            cfg = zones.get(zone_id)
            cfg = cfg if isinstance(cfg, dict) else {}
            raw = cfg.get("lockout_zone_type")
            override = raw if isinstance(raw, str) and raw in ALL_ZONE_TYPES else None
            report[zone_id] = {
                "type": self._classify_zone_uncached(zone_id),
                "override": override,
                "source": "override" if override else "classified",
            }
        self._zone_class_token = token
        self._zone_class_report = report
        return report

    def _garden_present(self) -> bool:
        """True when a flowers+garden zone is specifically a vegetable garden.

        That caps the shared flowers+garden clock at 2 days after more than 2 in.
        """
        zones = self._config.get("zones") if isinstance(self._config.get("zones"), dict) else {}
        ids = set(zones)
        try:
            for sched in self._store.all():
                for step in sched.all_steps():
                    ids.add(step.zone_entity_id)
        except Exception:
            pass
        try:
            for plant in self._plants.all():
                ids.add(plant.zone_entity_id)
        except Exception:
            pass
        for zone_id in ids:
            cfg = zones.get(zone_id)
            cfg = cfg if isinstance(cfg, dict) else {}
            category = cfg.get("category") if isinstance(cfg.get("category"), str) else None
            if self.zone_lockout_type(zone_id) != ZONE_FLOWERS_GARDEN:
                continue
            if zone_is_garden(
                category=category,
                entity_id=zone_id,
                friendly_name=self._zone_friendly(zone_id),
            ):
                return True
        return False

    def _dry_zone_releases(self) -> dict[str, str]:
        """Zones whose soil is below minimum. One zone does not speak for its type."""
        dry: dict[str, str] = {}
        zones = self._config.get("zones") if isinstance(self._config.get("zones"), dict) else {}
        for zone_id, cfg in zones.items():
            if not isinstance(cfg, dict) or cfg.get("moisture_disabled"):
                continue
            if not cfg.get("moisture_entities"):
                continue
            try:
                current, analysis_ids, _readings, _excluded = self._zone_moisture_reading(cfg)
            except Exception:
                continue
            if not analysis_ids or current is None:
                continue
            try:
                minimum = float(cfg.get("min_pct", DEFAULT_ZONE_MIN_PCT))
            except (TypeError, ValueError):
                minimum = float(DEFAULT_ZONE_MIN_PCT)
            if not moisture_releases_early(current, minimum):
                continue
            zone_type = self.zone_lockout_type(zone_id)
            if zone_type in HOLDING_ZONE_TYPES:
                dry[zone_id] = zone_type
        return dry

    def _read_today_rain_inches(self) -> float | None:
        entity = self._config.get("rain_sensor")
        if not isinstance(entity, str) or not entity:
            return None
        try:
            state = self._hass.states.get(entity)
        except Exception:
            return None
        if state is None:
            return None
        attrs = getattr(state, "attributes", None)
        unit = attrs.get("unit_of_measurement") if isinstance(attrs, dict) else None
        return rain_to_inches(
            getattr(state, "state", None), unit if isinstance(unit, str) else None
        )

    def _weather_states(self) -> list[str]:
        """Active-rain check uses the configured weather entity only."""
        entity = self._config.get("weather_entity")
        if not isinstance(entity, str) or not entity:
            return []
        try:
            state = self._hass.states.get(entity)
        except Exception:
            return []
        if state is None or not isinstance(state.state, str):
            return []
        return [state.state]

    def _rain_sensor_meta(self, entity: str) -> tuple[str | None, str | None]:
        try:
            state = self._hass.states.get(entity)
        except Exception:
            return None, None
        attrs = getattr(state, "attributes", None) if state is not None else None
        if not isinstance(attrs, dict):
            return None, None
        unit = attrs.get("unit_of_measurement")
        klass = attrs.get("state_class")
        return (unit if isinstance(unit, str) else None, klass if isinstance(klass, str) else None)

    async def _tempest_history_inches(self, entity: str, now: datetime) -> float | None:
        """72h Tempest total. Cached so the recorder is not queried every tick.

        Uses ``recorder.get_instance(hass).async_add_executor_job`` (the
        recorder DB must not be touched from the event loop). Long-term
        statistics lag about an hour, so today's bucket is
        ``max(statistic, live sensor)``. A ``total_increasing`` sensor has no
        ``max`` statistic.
        """
        cached_at = self._tempest_cache_at
        if cached_at is not None:
            try:
                if now - cached_at < _OM_CACHE:
                    return self._tempest_cache_value
            except TypeError:
                pass
        value = await self._query_tempest_history(entity, now)
        self._tempest_cache_at = now
        self._tempest_cache_value = value
        return value

    async def _query_tempest_history(self, entity: str, now: datetime) -> float | None:
        unit, state_class = self._rain_sensor_meta(entity)
        live = self._read_today_rain_inches()
        try:
            from homeassistant.components.recorder import get_instance
            from homeassistant.components.recorder.statistics import statistics_during_period
        except Exception:
            return None
        types = {"sum", "state"} if state_class == "total_increasing" else {"max", "state", "sum"}
        try:
            stats = await get_instance(self._hass).async_add_executor_job(
                statistics_during_period,
                self._hass,
                now - timedelta(hours=72),
                now,
                {entity},
                "hour",
                None,
                types,
            )
        except Exception:
            _LOGGER.debug("Tempest history statistics unavailable", exc_info=True)
            return None
        rows: list[Any] = []
        if isinstance(stats, dict):
            for value in stats.values():
                if isinstance(value, (list, tuple)):
                    rows.extend(value)
        return aggregate_tempest_72h(
            rows, now=now, state_class=state_class, live_today_in=live, unit=unit
        )

    async def _fetch_open_meteo_rain(self, now: datetime) -> dict[str, Any] | None:
        lat_raw = getattr(getattr(self._hass, "config", None), "latitude", None)
        lon_raw = getattr(getattr(self._hass, "config", None), "longitude", None)
        # Reject mocks and missing config before opening an HTTP session.
        if isinstance(lat_raw, bool) or not isinstance(lat_raw, (int, float)):
            return None
        if isinstance(lon_raw, bool) or not isinstance(lon_raw, (int, float)):
            return None
        lat = float(lat_raw)
        lon = float(lon_raw)
        tz = getattr(self._hass.config, "time_zone", None)
        tz = tz if isinstance(tz, str) and tz else None
        try:
            import json as _json

            import aiohttp
            from homeassistant.helpers.aiohttp_client import async_get_clientsession

            from .open_meteo import open_meteo_rain_url, parse_open_meteo_rain

            timeout = aiohttp.ClientTimeout(
                total=_OM_TIMEOUT_TOTAL_S,
                connect=_OM_TIMEOUT_CONNECT_S,
                sock_connect=_OM_TIMEOUT_CONNECT_S,
                sock_read=_OM_TIMEOUT_SOCK_READ_S,
            )
            session = async_get_clientsession(self._hass)
            async with session.get(open_meteo_rain_url(lat, lon, tz), timeout=timeout) as resp:
                if resp.status != 200:
                    _LOGGER.debug("Open-Meteo rain HTTP %s", resp.status)
                    return None
                raw = await _read_body_capped(resp)
                if raw is None:
                    _LOGGER.debug("Open-Meteo rain body missing or over the size cap")
                    return None
            return parse_open_meteo_rain(_json.loads(raw), now=now)
        except Exception as err:
            _LOGGER.debug("Open-Meteo rain fetch failed: %s", err)
            return None

    def _schedule_open_meteo_refresh(self, now: datetime) -> None:
        """Start a fetch if the cache is stale. Never awaited by the tick."""
        if self._om_fetch_inflight:
            return
        cached_at = self._open_meteo_rain_at
        if cached_at is not None:
            try:
                if now - cached_at < _OM_CACHE:
                    return
            except TypeError:
                pass
        self._om_fetch_inflight = True
        import asyncio

        refresh = self._refresh_open_meteo(now)
        try:
            task = self._hass.async_create_task(refresh)
        except Exception:
            refresh.close()
            self._om_fetch_inflight = False
            _LOGGER.debug("Open-Meteo refresh was not scheduled", exc_info=True)
            return
        # A mock hass accepts the call but does not run the coroutine.
        # Some tests close the coroutine inside async_create_task.
        if not isinstance(task, asyncio.Task):
            with contextlib.suppress(RuntimeError):
                refresh.close()
            self._om_fetch_inflight = False

    async def _refresh_open_meteo(self, now: datetime) -> None:
        try:
            parsed = await self._fetch_open_meteo_rain(now)
            self._open_meteo_rain_at = now
            if isinstance(parsed, dict):
                self._open_meteo_rain = parsed
                self._om_unconsumed_fresh = True
            else:
                # Failure drops the payload. The timestamp still blocks a
                # retry on every tick. The blend must not keep a dead source.
                self._open_meteo_rain = None
                self._om_unconsumed_fresh = False
        finally:
            self._om_fetch_inflight = False

    def _open_meteo_for_decision(self, now: datetime) -> tuple[dict[str, Any] | None, str]:
        """Schedule a refresh if needed and return the value the tick may use.

        ``fresh`` is a fetch that completed and has not been consumed yet.
        ``cached`` is the last good value inside the cache window: it stays in
        the rainfall blend and must not extend via the forecast. The tick does
        not wait for the network.
        """
        self._schedule_open_meteo_refresh(now)
        payload = self._open_meteo_rain if isinstance(self._open_meteo_rain, dict) else None
        if payload is not None and self._om_unconsumed_fresh:
            self._om_unconsumed_fresh = False
            return payload, "fresh"
        cached_at = self._open_meteo_rain_at
        if payload is not None and cached_at is not None:
            try:
                if now - cached_at < _OM_CACHE:
                    return payload, "cached"
            except TypeError:
                pass
        return None, "unavailable"

    def _holding_active(self, now: datetime) -> bool:
        return any(
            (until := self._rain_lockout.until_by_type.get(zone_type)) is not None and now < until
            for zone_type in HOLDING_ZONE_TYPES
        )

    async def _evaluate_lockout(self, now: datetime) -> None:
        """72h rainfall + temperature/ETo -> per-zone-type lockout clocks."""
        today = self._read_today_rain_inches()
        history = None
        entity = self._config.get("rain_sensor")
        if isinstance(entity, str) and entity:
            history = await self._tempest_history_inches(entity, now)
        om, freshness = self._open_meteo_for_decision(now)
        om = om if isinstance(om, dict) else None
        # Cached Open-Meteo stays in the rainfall blend so the baseline does
        # not drop between fetches. Only a fetch that just completed may
        # extend via the forecast. A failed fetch is not in the blend and
        # does not raise RAIN_SOURCE_DISAGREE.
        use_om = freshness in ("fresh", "cached") and om is not None
        om_hourly = om.get("past_72h_in") if use_om else None
        om_daily = om.get("past_daily_in") if use_om else None
        if isinstance(om_hourly, (int, float)):
            om_past: float | None = float(om_hourly)
            om_key = "open_meteo"
        elif isinstance(om_daily, (int, float)):
            om_past = float(om_daily)
            om_key = "open_meteo_daily"
        else:
            om_past = None
            om_key = "open_meteo"
        allow_forecast = freshness == "fresh"
        forecast_eto = om.get("forecast_daily_eto_in") if use_om else None
        current_mm = om.get("current_precip_mm") if freshness == "fresh" and om else None
        max_h = rain_lockout_max_hours(self._read_heat_signal_f())
        floor = self._rain_floor()
        daily_eto = self._lockout_daily_eto(forecast_eto)
        legacy_hours: float | None = None
        arm_from_table = True
        # Losing Open-Meteo must not lower the baseline (that made the next
        # successful fetch look like new rain and re-arm every 30 minutes).
        allow_retreat = use_om or history is None
        if history is not None:
            tempest: float | None = history
            mode = "tempest+open_meteo" if om_past is not None else "tempest_only"
        elif use_om and om_past is not None:
            tempest = None
            mode = "open_meteo_only"
        else:
            tempest = None
            arm_from_table = False
            allow_retreat = True
            mode = "legacy_today" if today is not None else "none"
            if today is not None:
                legacy_hours = evaluate_rain_lockout(
                    today, daily_eto, min_inches=floor, max_hours=max_h
                )
                legacy_hours = float(legacy_hours) if legacy_hours else None
        if mode != getattr(self, "_rain_input_mode", None):
            self._rain_input_mode = mode
            _LOGGER.info("Rain lockout rainfall source: %s (%s)", mode, freshness)
        blend = combine_rain_sources(tempest, om_past, open_meteo_key=om_key)
        rainfall_in = blend.inches if arm_from_table else today
        if not self._rain_lockout.baseline_seeded:
            # The first tick only starts the Open-Meteo fetch. Seeding from
            # Tempest alone would make the fresh Open-Meteo sample on the
            # next tick look like a full storm. Wait until that fetch has
            # stored a payload or failed.
            if self._open_meteo_rain_at is None:
                return
            observed = rainfall_in if rainfall_in is not None else today
            if observed is None:
                return
            update = decide_lockouts(
                self._rain_lockout,
                now=now,
                rainfall_in=observed,
                blend=blend,
                daily_eto_in=daily_eto,
                max_hours=max_h,
                garden_present=False,
                active_rain=False,
                forecast_in=None,
                forecast_probability_pct=None,
                seed_only=True,
                today_in=today,
            )
            self._rain_lockout = update.state
            self._recompute_lockout_until()
            if update.changed:
                await self.async_save_rain_lockout()
            _LOGGER.info(
                "Rain lockout baseline seeded at %s; not arming",
                update.state.last_event_rain_in,
            )
            return
        forecast_in = om.get("forecast_24h_in") if allow_forecast and om else None
        forecast_prob = om.get("forecast_24h_probability_pct") if allow_forecast and om else None
        was_holding = self._holding_active(now)
        update = decide_lockouts(
            self._rain_lockout,
            now=now,
            rainfall_in=rainfall_in,
            blend=blend,
            daily_eto_in=daily_eto,
            max_hours=max_h,
            garden_present=self._garden_present(),
            active_rain=detect_active_rain(
                weather_states=self._weather_states(),
                today_in=today,
                previous_today_in=self._rain_lockout.previous_today_in,
                current_precip_mm=current_mm if isinstance(current_mm, (int, float)) else None,
            ),
            forecast_in=forecast_in if isinstance(forecast_in, (int, float)) else None,
            forecast_probability_pct=(
                forecast_prob if isinstance(forecast_prob, (int, float)) else None
            ),
            min_inches=floor,
            today_in=today,
            legacy_hours=legacy_hours,
            arm_from_table=arm_from_table,
            allow_forecast_extend=allow_forecast,
            allow_baseline_retreat=allow_retreat,
            dry_zones=self._dry_zone_releases(),
        )
        self._rain_lockout = update.state
        self._recompute_lockout_until()
        for line in update.logs:
            _LOGGER.info("Rain lockout: %s", line)
        if update.changed:
            self._touch_lockout_listeners()
            await self.async_save_rain_lockout()
            armed = tuple(update.armed_types)
            amount = blend.inches if arm_from_table else today
            if armed and self.notifier is not None and amount is not None and not was_holding:
                names = ", ".join(armed)
                if arm_from_table:
                    message = (
                        f"Rain over the last 72h ({amount:.2f} in) paused watering for {names}."
                    )
                else:
                    message = f"Rain today ({amount:.2f} in) paused watering for {names}."
                await self.notifier.notify(
                    message,
                    title="Rain lockout active",
                    category=CATEGORY_IMPORTANT,
                    event_type="rain_lockout_started",
                    extra={
                        "until": self.lockout_until.isoformat() if self.lockout_until else None,
                        "zone_types": list(armed),
                    },
                )
        self._sync_rain_issue()

    def _sync_rain_issue(self) -> None:
        disagree = bool(self._rain_lockout.rain_source_disagree)
        if disagree == self._rain_issue_applied:
            return
        try:
            from homeassistant.helpers import issue_registry as ir

            if disagree:
                sources = self._rain_lockout.sources

                def _fmt(value: Any) -> str:
                    return f"{float(value):.2f}" if isinstance(value, (int, float)) else "n/a"

                ir.async_create_issue(
                    self._hass,
                    DOMAIN,
                    "rain_source_disagree",
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key="rain_source_disagree",
                    translation_placeholders={
                        "tempest": _fmt(sources.get("tempest_in")),
                        "open_meteo": _fmt(sources.get("open_meteo_in")),
                        "combined": _fmt(sources.get("combined_in")),
                    },
                )
            else:
                ir.async_delete_issue(self._hass, DOMAIN, "rain_source_disagree")
            self._rain_issue_applied = disagree
        except Exception:
            _LOGGER.debug("rain source repair issue not updated", exc_info=True)

    async def extend_lockout(self, zone_type: str = "all", days: float = 1) -> None:
        """Add ``days`` to one holding type, or to all three. Starts from now if idle.

        A manual extend is not clamped by the heat ceiling - the caller asked
        for it. Forecast-driven extension still is. Zones released early go
        back under the clock for every type this extend touches.
        """
        from homeassistant.util import dt as dt_util

        now = dt_util.now()
        chosen = HOLDING_ZONE_TYPES if zone_type in ("all", "", None) else (zone_type,)
        until = dict(self._rain_lockout.until_by_type)
        delta = timedelta(days=float(days))
        extended_types: set[str] = set()
        for zone in chosen:
            if zone not in HOLDING_ZONE_TYPES:
                continue
            current = until.get(zone)
            base = current if current is not None and current > now else now
            until[zone] = base + delta
            extended_types.add(zone)
        released = {
            zone_id: zone_lock_type
            for zone_id, zone_lock_type in self._rain_lockout.released_zones.items()
            if zone_lock_type not in extended_types
        }
        self._rain_lockout = self._rain_lockout.with_updates(
            until_by_type=until, released_zones=released
        )
        self._recompute_lockout_until()
        self._touch_lockout_listeners()
        _LOGGER.info("Rain lockout extended (%s, %.2f day(s))", zone_type, days)
        await self.async_save_rain_lockout()

    async def note_zone_run_completed(
        self, zone_entity_id: str, session: dict[str, Any] | None = None
    ) -> None:
        """Release one zone after a scheduled run that respected the lockout.

        Manual runs, ``ignore_rain_lockout`` schedules, restart recovery, and
        the Run missed / Run remainder actions do not release anything. The
        type clock stays. The exemption lasts until that type is armed again
        or extended by hand, including an arm whose end time does not move.
        """
        info = session or {}
        if info.get("resumed_after_restart"):
            return
        triggers = info.get("triggers") if isinstance(info.get("triggers"), dict) else {}
        if "recovered_from" in triggers or triggers.get("recovery_kind"):
            return
        if info.get("source") != "scheduled":
            return
        schedule_id = info.get("schedule_id")
        sched = self._store.get(schedule_id) if schedule_id else None
        if sched is None or sched.ignore_rain_lockout:
            return
        zone_type = self.zone_lockout_type(zone_entity_id)
        if zone_type not in HOLDING_ZONE_TYPES:
            return
        if self._rain_lockout.released_zones.get(zone_entity_id) == zone_type:
            return
        released = dict(self._rain_lockout.released_zones)
        released[zone_entity_id] = zone_type
        self._rain_lockout = self._rain_lockout.with_updates(released_zones=released)
        self._touch_lockout_listeners()
        _LOGGER.info(
            "Rain lockout released for %s only (%s finished a scheduled run)",
            zone_entity_id,
            zone_type,
        )
        await self.async_save_rain_lockout()

    def _schedule_can_fire(self, sched, now: datetime) -> bool:
        if sched.ignore_rain_lockout:
            return True
        return any(
            not self.is_zone_locked_out(step.zone_entity_id, now) for step in sched.all_steps()
        )

    def _run_blocked_by_lockout(self, run, now: datetime) -> bool:
        sched = self._store.get(run.schedule_id)
        if sched is not None and sched.ignore_rain_lockout:
            return False
        return self.is_zone_locked_out(run.zone_entity_id, now)

    async def _record_lockout_skips(
        self, schedules, last: datetime, now: datetime, zone_buffer
    ) -> None:
        """History row for each run the lockout gate skipped this tick."""
        candidates = [sched for sched in schedules if not sched.ignore_rain_lockout]
        if not candidates or last is None:
            return
        try:
            runs = next_runs(
                candidates,
                from_dt=last,
                until_dt=now + timedelta(seconds=1),
                zone_buffer_seconds=int(zone_buffer) if zone_buffer is not None else None,
                sun_times=self.sun_times,
            )
            due = due_runs_since(runs, last, now)
        except Exception:
            _LOGGER.exception("rain lockout skip scan failed")
            return
        wrote = False
        for run in due:
            if insertion_key(run) in (self._config.get("fired_occurrences") or {}):
                continue
            if not self.is_zone_locked_out(run.zone_entity_id, now):
                continue
            zone_type = self.zone_lockout_type(run.zone_entity_id)
            until = self._rain_lockout.until_by_type.get(zone_type)
            friendly = self._zone_friendly(run.zone_entity_id) or run.zone_entity_id
            try:
                self._run_history.record_skipped(
                    zone_entity_id=run.zone_entity_id,
                    zone_name=friendly,
                    requested_minutes=run.duration_minutes,
                    schedule_id=run.schedule_id,
                    schedule_name=run.schedule_name,
                    fired_at=now,
                    reason="rain lockout",
                    triggers={
                        "rain_lockout": {
                            "zone_type": zone_type,
                            "until": until.isoformat() if until else None,
                            "event_rain_in": self._rain_lockout.last_event_rain_in,
                        }
                    },
                )
            except Exception:
                _LOGGER.exception("rain lockout skip record failed for %s", run.zone_entity_id)
                continue
            wrote = True
            _LOGGER.info(
                "Skipped %s (%s) - rain lockout (%s)",
                run.zone_entity_id,
                run.schedule_name,
                zone_type,
            )
        if wrote:
            try:
                await self.async_save_run_history()
            except Exception:
                _LOGGER.debug("rain lockout skip history not persisted", exc_info=True)

    # ── Freeze pause ──────────────────────────────────────────────

    def freeze_pause_enabled(self) -> bool:
        """Global switch. Missing key means the default (on).

        Only an explicit false turns the pause off. A wrong type does not
        disable it: ``bool("false")`` is true in Python, and a corrupt value
        must not silently drop freeze protection.
        """
        raw = self._config.get("freeze_pause_enabled", DEFAULT_FREEZE_PAUSE_ENABLED)
        if raw is None:
            return DEFAULT_FREEZE_PAUSE_ENABLED
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, (int, float)) and raw in (0, 1) and not isinstance(raw, bool):
            return bool(raw)
        if isinstance(raw, str):
            token = raw.strip().lower()
            if token in ("false", "0", "off", "no"):
                return False
            if token in ("true", "1", "on", "yes"):
                return True
        _LOGGER.warning(
            "Freeze pause: ignoring invalid freeze_pause_enabled %r; leaving the pause enabled",
            raw,
        )
        return DEFAULT_FREEZE_PAUSE_ENABLED

    def freeze_threshold_f(self) -> float:
        """Pause threshold in Fahrenheit. Missing, invalid, or out of range uses 34."""
        raw = self._config.get("freeze_threshold_f", DEFAULT_FREEZE_THRESHOLD_F)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            _LOGGER.warning(
                "Freeze pause: ignoring invalid freeze_threshold_f %r; using %.0f F",
                raw,
                DEFAULT_FREEZE_THRESHOLD_F,
            )
            return float(DEFAULT_FREEZE_THRESHOLD_F)
        if (
            not math.isfinite(value)
            or value < FREEZE_THRESHOLD_MIN_F
            or value > FREEZE_THRESHOLD_MAX_F
        ):
            _LOGGER.warning(
                "Freeze pause: freeze_threshold_f %r is out of range; using %.0f F",
                raw,
                DEFAULT_FREEZE_THRESHOLD_F,
            )
            return float(DEFAULT_FREEZE_THRESHOLD_F)
        return value

    def _read_freeze_temperature_f(self) -> float | None:
        """Configured temperature sensor, converted to Fahrenheit.

        Uses only ``temperature_sensor``. A weather-entity fallback would
        hide a dead sensor and pause (or fail to pause) on the wrong
        reading. Unavailable, unknown, or non-numeric -> None.
        """
        ent = self._config.get("temperature_sensor")
        if not ent or not isinstance(ent, str):
            return None
        try:
            state = self._hass.states.get(ent)
        except Exception:
            _LOGGER.warning(
                "Freeze pause: could not read temperature sensor %s; not pausing",
                ent,
                exc_info=True,
            )
            return None
        if state is None or state.state in ("unknown", "unavailable", "", None):
            return None
        unit = None
        attrs = getattr(state, "attributes", None)
        if isinstance(attrs, dict):
            unit = attrs.get("unit_of_measurement")
            if unit is not None and not isinstance(unit, str):
                unit = str(unit)
        return temp_to_fahrenheit(state.state, unit)

    def freeze_pause_active(self) -> bool:
        """True when non-birdbath scheduled watering must not run."""
        return bool(self._freeze_pause_on)

    def freeze_public_state(self) -> dict[str, Any]:
        """Freeze-pause snapshot for the health feed, config payload, and sensor."""
        return {
            "enabled": self.freeze_pause_enabled(),
            "active": bool(self._freeze_pause_on),
            "threshold_f": self.freeze_threshold_f(),
            "temperature_f": self._freeze_temp_f,
            "sensor_ok": bool(self._freeze_sensor_ok),
            "temperature_sensor": self._config.get("temperature_sensor"),
            "birdbath_exempt": True,
            "birdbath_zone": "switch.bird_bath",
        }

    def _zone_freeze_exempt(self, zone_entity_id: str, schedule_name: str = "") -> bool:
        return birdbath_freeze_exempt(
            zone_entity_id=zone_entity_id,
            schedule_name=schedule_name,
            zone_name=self._zone_friendly(zone_entity_id),
        )

    def _run_freeze_exempt(self, run) -> bool:
        sched = self._store.get(getattr(run, "schedule_id", None))
        schedule_name = getattr(run, "schedule_name", "") or (sched.name if sched else "")
        return self._zone_freeze_exempt(run.zone_entity_id, schedule_name)

    def _session_is_scheduled(self, session: dict[str, Any] | None) -> bool:
        info = session or {}
        if info.get("source") == "scheduled":
            return True
        if info.get("schedule_id"):
            return True
        triggers = info.get("triggers") if isinstance(info.get("triggers"), dict) else {}
        return "auto_soak" in triggers

    def _session_freeze_exempt(self, zone_entity_id: str, session: dict[str, Any] | None) -> bool:
        info = session or {}
        return self._zone_freeze_exempt(zone_entity_id, str(info.get("schedule_name") or ""))

    async def _refresh_freeze_pause(self, _now: datetime | None = None) -> None:
        """Re-read the temperature sensor and update the freeze-pause flag."""
        enabled = self.freeze_pause_enabled()
        threshold = self.freeze_threshold_f()
        temp_f = self._read_freeze_temperature_f() if enabled else None
        sensor_ok = temp_f is not None
        if enabled and not sensor_ok:
            if not self._freeze_sensor_warned:
                _LOGGER.warning(
                    "Freeze pause: temperature sensor %s is unavailable or non-numeric; "
                    "not pausing (fail open so the yard still gets watered)",
                    self._config.get("temperature_sensor") or "(not configured)",
                )
                self._freeze_sensor_warned = True
        else:
            self._freeze_sensor_warned = False
        active = evaluate_freeze_pause(temp_f, threshold, enabled=enabled)
        changed = active != self._freeze_pause_on
        self._freeze_temp_f = temp_f
        self._freeze_sensor_ok = sensor_ok if enabled else False
        self._freeze_pause_on = active
        if changed:
            _LOGGER.info(
                "Freeze pause %s (temp %s F, threshold %s F)",
                "active" if active else "cleared",
                temp_f,
                threshold,
            )
            self._notify_lockout_change()

    async def _record_freeze_skips(
        self, schedules, last: datetime, now: datetime, zone_buffer
    ) -> None:
        """Skip and ledger every non-birdbath occurrence whose time has arrived.

        The lookback matches the tick horizon so a run deferred from earlier
        is consumed here instead of firing late after the freeze ends.
        """
        if last is None:
            return
        horizon = timedelta(
            minutes=max(
                DEFAULT_CASCADE_CAP_MINUTES,
                longest_run_span_minutes(schedules, zone_buffer) + DEFAULT_BUFFER_MINUTES,
            )
        )
        try:
            runs = next_runs(
                schedules,
                from_dt=last - horizon,
                until_dt=now + timedelta(seconds=1),
                zone_buffer_seconds=int(zone_buffer) if zone_buffer is not None else None,
                sun_times=self.sun_times,
            )
        except Exception:
            _LOGGER.exception("freeze pause skip scan failed")
            return
        ledger = self._config.get("fired_occurrences") or {}
        wrote = False
        status = self.freeze_public_state()
        for run in runs:
            if self._run_freeze_exempt(run):
                continue
            start = run.scheduled_start_at or run.start_at
            if start > now:
                continue
            if insertion_key(run) in ledger:
                continue
            friendly = self._zone_friendly(run.zone_entity_id) or run.zone_entity_id
            try:
                self._run_history.record_skipped(
                    zone_entity_id=run.zone_entity_id,
                    zone_name=friendly,
                    requested_minutes=run.duration_minutes,
                    schedule_id=run.schedule_id,
                    schedule_name=run.schedule_name,
                    fired_at=now,
                    reason=FREEZE_PAUSE_REASON,
                    triggers={"freeze_pause": status},
                )
            except Exception:
                _LOGGER.exception("freeze pause skip record failed for %s", run.zone_entity_id)
                continue
            self._record_run_fired(run, now)
            ledger = self._config.get("fired_occurrences") or {}
            wrote = True
            _LOGGER.info(
                "Skipped %s (%s) - %s",
                run.zone_entity_id,
                run.schedule_name,
                FREEZE_PAUSE_REASON,
            )
        if wrote:
            try:
                await self.async_save_run_history()
            except Exception:
                _LOGGER.debug("freeze pause skip history not persisted", exc_info=True)

    async def _stop_scheduled_runs_for_freeze(self) -> None:
        """Stop open scheduled runs that are not the birdbath.

        Manual runs stay up. A birdbath run already in progress is left
        running. Chunked block timers are cancelled so a later block cannot
        reopen the valve.
        """
        sessions = dict(self._config.get("active_run_sessions") or {})
        zones: list[str] = []
        for zone, session in sessions.items():
            if not isinstance(session, dict):
                continue
            if not self._session_is_scheduled(session):
                continue
            if self._session_freeze_exempt(zone, session):
                continue
            zones.append(zone)
        # A running history row covers a scheduled valve whose session was
        # already cleared but the switch is still commanded on.
        try:
            running = self._run_history.running_records()
        except Exception:
            running = []
        for rec in running:
            if getattr(rec, "source", "") != "scheduled":
                continue
            zone = rec.zone_entity_id
            if zone in zones:
                continue
            if self._zone_freeze_exempt(zone, getattr(rec, "schedule_name", "") or ""):
                continue
            zones.append(zone)
        if not zones:
            return
        from .services import async_stop_zone_with_reason

        for zone in zones:
            try:
                await async_stop_zone_with_reason(
                    self._hass,
                    zone,
                    reason=FREEZE_STOP_REASON,
                    entry_id=self._entry_id,
                )
            except Exception:
                _LOGGER.exception("freeze pause failed to stop %s", zone)
                continue
            _LOGGER.info("Stopped %s - %s", zone, FREEZE_STOP_REASON)

    # ── Weather helpers ───────────────────────────────────────────

    def _read_forecast_high(self) -> float | None:
        ent = self._config.get("temperature_sensor")
        if not ent:
            return None
        state = self._hass.states.get(ent)
        if state is None or state.state in ("unknown", "unavailable"):
            return None
        try:
            return float(state.state)
        except (TypeError, ValueError):
            return None

    def _read_heat_signal_f(self) -> float | None:
        """Hottest relevant temperature (F) for the rain-lockout ceiling.

        The ceiling reflects the heat the plants will face DURING the lockout, so
        take the MAX of three signals, each normalized to Fahrenheit:
          (a) the configured temperature sensor,
          (b) the current temperature from a weather.* entity,
          (c) the cached near-term forecast daily HIGH (today+tomorrow) — this is
              what makes the ceiling respond to a hot FORECAST even when the rain
              itself falls during a cool storm cell.
        The hottest wins (a shorter ceiling errs toward watering). Returns None
        when no signal is available (-> the fail-safe 24h cap)."""
        vals: list[float] = []
        # (a) configured temperature sensor, unit-converted
        ent = self._config.get("temperature_sensor")
        if ent:
            state = self._hass.states.get(ent)
            if state is not None and state.state not in ("unknown", "unavailable"):
                f = temp_to_fahrenheit(state.state, state.attributes.get("unit_of_measurement"))
                if f is not None:
                    vals.append(f)
        # (b) current temp from the first usable weather.* entity, unit-converted
        for eid in self._hass.states.async_entity_ids("weather"):
            state = self._hass.states.get(eid)
            if state is None or state.state in ("unknown", "unavailable"):
                continue
            f = temp_to_fahrenheit(
                state.attributes.get("temperature"),
                state.attributes.get("temperature_unit"),
            )
            if f is not None:
                vals.append(f)
            break  # first usable weather entity is enough
        # (c) cached forecast daily high, if fresh (<=36h, matching the ETo gate)
        if self._forecast_high_f is not None and self._forecast_high_at is not None:
            from homeassistant.util import dt as dt_util

            age_h = (dt_util.now() - self._forecast_high_at).total_seconds() / 3600
            if age_h <= 36:
                vals.append(self._forecast_high_f)
        return max(vals) if vals else None

    def _read_current_wind_mph(self) -> float | None:
        """PRD #52 — current wind speed (mph) from configured sensor.

        Prefers the explicit `wind_sensor` config key; falls back to any
        weather.* entity's `wind_speed` attribute. Returns None when no
        wind data is available."""
        ent = self._config.get("wind_sensor")
        if ent:
            state = self._hass.states.get(ent)
            if state is not None and state.state not in ("unknown", "unavailable"):
                try:
                    return float(state.state)
                except (TypeError, ValueError):
                    pass
        # Fallback: scan for a weather.* entity with a wind_speed attr
        for eid in self._hass.states.async_entity_ids("weather"):
            state = self._hass.states.get(eid)
            if not state:
                continue
            wind = state.attributes.get("wind_speed")
            if wind is None:
                continue
            try:
                return float(wind)
            except (TypeError, ValueError):
                continue
        return None

    # ── Auto ETo (FAO-56 from the weather forecast) ───────────────

    def _resolve_weather_entity(self) -> str | None:
        """The weather entity to pull a forecast from: the configured
        `weather_entity`, else the first available weather.* entity."""
        ent = self._config.get("weather_entity")
        if ent:
            return ent
        ids = self._hass.states.async_entity_ids("weather")
        return ids[0] if ids else None

    def _eto_decision(self) -> tuple[float, str]:
        """(value, source) for the reference ETo — auto when enabled+fresh,
        else the manual figure. Pure policy lives in et_calc.select_eto."""
        from homeassistant.util import dt as dt_util

        age_h = None
        if self._auto_eto_at is not None:
            age_h = (dt_util.now() - self._auto_eto_at).total_seconds() / 3600
        return select_eto(
            manual=self._config.get("eto_in_week"),
            auto_value=self._auto_eto_in_week,
            auto_enabled=bool(self._config.get("eto_auto")),
            auto_age_hours=age_h,
            default=DEFAULT_ETO_IN_WEEK,
        )

    def effective_eto(self) -> float:
        """Reference ETo (in/week) the design math should use right now. Always
        a positive number — auto (FAO-56 from weather) when enabled and fresh,
        otherwise the manual eto_in_week (or the default). Never raises."""
        return self._eto_decision()[0]

    def eto_status(self) -> dict[str, Any]:
        """Snapshot of the ETo source + values for the Yard UI / health feed."""
        value, source = self._eto_decision()
        manual = self._config.get("eto_in_week")
        try:
            manual = float(manual) if manual is not None else DEFAULT_ETO_IN_WEEK
        except (TypeError, ValueError):
            manual = DEFAULT_ETO_IN_WEEK
        return {
            "eto_in_week": value,  # what the math uses (back-compat key)
            "eto_source": source,
            "eto_auto": bool(self._config.get("eto_auto")),
            "eto_manual": manual,
            "eto_auto_value": self._auto_eto_in_week,
            "eto_auto_at": self._auto_eto_at.isoformat() if self._auto_eto_at else None,
            "weather_entity": self._resolve_weather_entity(),
            "eto_provider": str(self._config.get("eto_provider") or "ha"),  # v1.49
        }

    def _zone_moisture_band(self, zone_id: str) -> str:
        """Current moisture band for a zone (a moisture_gate BAND_* string), or ""
        when there's no usable reading. Read-only — reuses the same reading +
        evaluate_moisture machinery as the watering gate, for the advisory plan."""
        zone_cfg = (self._config.get("zones") or {}).get(zone_id) or {}
        if not zone_cfg.get("moisture_entities") or zone_cfg.get("moisture_disabled"):
            return ""
        current, analysis_ids, _readings, _excl = self._zone_moisture_reading(zone_cfg)
        if not analysis_ids or current is None:
            return ""
        return evaluate_moisture(
            current=current,
            min_pct=float(zone_cfg.get("min_pct", DEFAULT_ZONE_MIN_PCT)),
            target=float(zone_cfg.get("target_pct", DEFAULT_ZONE_TARGET_PCT)),
            max_pct=float(zone_cfg.get("max_pct", DEFAULT_ZONE_MAX_PCT)),
            base_minutes=10,
        ).band

    def build_today_plan(self, now=None):
        """v1.32 — the advisory daily plan: today's planned runs prioritized by
        urgency (weekly water deficit + ET demand + moisture band), with skip
        recommendations for saturated zones. ADVISORY ONLY — it never changes what
        fires; it's surfaced via health.json, the panel, and the LLM advisor. Never
        raises (returns an empty plan on any data gap)."""
        from homeassistant.util import dt as dt_util

        from .daily_planner import DailyPlan, ZoneSignal, build_daily_plan
        from .hydraulics import DEFAULT_EFFICIENCY
        from .plant_design import build_yard_report

        try:
            now = now or dt_util.now()
            start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
            end_of_day = start_of_day + timedelta(days=1)
            zb = self._config.get("zone_buffer_seconds")
            planned = next_runs(
                self._store.enabled_schedules(),
                from_dt=start_of_day,
                until_dt=end_of_day,
                zone_buffer_seconds=int(zb) if zb is not None else None,
                sun_times=self.sun_times,
            )
            eto = float(self.effective_eto())
            eto_factor = max(0.0, min(1.0, eto / SANE_ETO_MAX)) if SANE_ETO_MAX else 0.0
            efficiency = float(self._config.get("drip_efficiency", DEFAULT_EFFICIENCY))
            # Per-zone weekly water-deficit fraction, from the hydraulics yard report.
            deficit_frac: dict[str, float] = {}
            for rep in build_yard_report(self.plants.all(), self._store.all(), eto, efficiency):
                need = sum(p.need_gal_week for p in rep.plants)
                delivered = sum(p.delivered_gal_week for p in rep.plants)
                deficit_frac[rep.loop.id] = max(0.0, (need - delivered) / need) if need > 0 else 0.0
            signals: dict[str, ZoneSignal] = {}
            zone_names: dict[str, str] = {}
            for r in planned:
                z = r.zone_entity_id
                if z not in signals:
                    signals[z] = ZoneSignal(
                        deficit_frac=deficit_frac.get(z, 0.0),
                        band=self._zone_moisture_band(z),
                        eto_factor=eto_factor,
                    )
                    st = self._hass.states.get(z) if self._hass else None
                    zone_names[z] = (st.attributes.get("friendly_name") if st else None) or z
            return build_daily_plan(planned, signals=signals, zone_names=zone_names, now=now)
        except Exception:  # advisory only — must never break health.json / the panel
            _LOGGER.exception("build_today_plan failed; returning empty plan")
            return DailyPlan(items=(), summary="Daily plan unavailable.")

    async def _refresh_auto_eto(self, now=None) -> None:
        """Recompute the auto ETo from the weather entity's daily forecast.

        No-op unless eto_auto is enabled. Any failure (no entity, service error,
        empty/unusable forecast, computed 0) leaves the previous value untouched
        so effective_eto() falls back to the manual figure — we never water on a
        guess. Wired to a daily 03:00 timer + an immediate call when toggled on."""
        if not self._config.get("eto_auto"):
            return
        # v1.49 — Open-Meteo provider: keyless, uses the HA lat/lon, and returns
        # FAO ET0 directly — no Home Assistant weather entity required.
        if str(self._config.get("eto_provider") or "ha") == "open_meteo":
            await self._refresh_auto_eto_open_meteo()
            return
        entity = self._resolve_weather_entity()
        if not entity:
            _LOGGER.debug("auto-ETo: no weather entity available")
            return
        state = self._hass.states.get(entity)
        if state is None:
            _LOGGER.debug("auto-ETo: weather entity %s has no state", entity)
            return
        try:
            resp = await self._hass.services.async_call(
                "weather",
                "get_forecasts",
                {"entity_id": entity, "type": "daily"},
                blocking=True,
                return_response=True,
            )
        except Exception as err:
            _LOGGER.warning("auto-ETo: forecast fetch failed for %s: %s", entity, err)
            return
        forecast = (resp or {}).get(entity, {}).get("forecast") or []
        if not forecast:
            _LOGGER.debug("auto-ETo: %s returned no daily forecast", entity)
            return

        from homeassistant.util import dt as dt_util

        now_local = dt_util.now()
        # Cache the near-term forecast daily HIGH (today + tomorrow) in F for the
        # rain-lockout ceiling. Done before the ETo compute so a rejected/garbage
        # ETo value doesn't also drop the heat signal.
        highs: list[float] = []
        for entry in forecast[:2]:
            fh = temp_to_fahrenheit(
                entry.get("temperature"), state.attributes.get("temperature_unit")
            )
            if fh is not None:
                highs.append(fh)
        if highs:
            self._forecast_high_f = max(highs)
            self._forecast_high_at = now_local
        try:
            eto = weekly_eto_inches_from_forecast(
                forecast,
                latitude_deg=float(self._hass.config.latitude),
                altitude_m=float(self._hass.config.elevation or 0.0),
                temp_unit=state.attributes.get("temperature_unit"),
                wind_unit=state.attributes.get("wind_speed_unit"),
                start_day_of_year=now_local.timetuple().tm_yday,
            )
        except Exception as err:
            _LOGGER.warning("auto-ETo: computation failed for %s: %s", entity, err)
            return
        # Reject anything outside the sane envelope the manual field enforces —
        # a flaky forecast (provider field-swap, unit glitch) must never become
        # the design basis. Keep the previous value / manual fallback instead.
        if not (0 < eto <= SANE_ETO_MAX):
            _LOGGER.warning(
                "auto-ETo: %.2f in/week from %s is out of sane range (0, %.0f] — keeping fallback",
                eto,
                entity,
                SANE_ETO_MAX,
            )
            return
        self._auto_eto_in_week = round(eto, 3)
        self._auto_eto_at = now_local
        _LOGGER.info(
            "auto-ETo: %.2f in/week from %s (%d-day forecast)",
            self._auto_eto_in_week,
            entity,
            len(forecast),
        )

    async def _refresh_auto_eto_open_meteo(self) -> None:
        """v1.49 — auto-ETo from Open-Meteo (keyless). Uses the HA lat/lon, reads
        FAO ET0 directly, and applies the SAME sane-range guard as the weather-
        entity path — a bad value leaves the previous / manual figure untouched."""
        import json as _json

        import aiohttp
        from homeassistant.helpers.aiohttp_client import async_get_clientsession
        from homeassistant.util import dt as dt_util

        from .open_meteo import open_meteo_url, parse_open_meteo

        lat = self._hass.config.latitude
        lon = self._hass.config.longitude
        if lat is None or lon is None:
            _LOGGER.debug("auto-ETo (Open-Meteo): no Home Assistant location set")
            return
        session = async_get_clientsession(self._hass)
        try:
            async with session.get(
                open_meteo_url(float(lat), float(lon), self._hass.config.time_zone),
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                if resp.status != 200:
                    _LOGGER.warning("auto-ETo (Open-Meteo): HTTP %s", resp.status)
                    return
                raw = await _read_body_capped(resp)
                if raw is None:
                    _LOGGER.warning("auto-ETo (Open-Meteo): body missing or over the size cap")
                    return
        except Exception as err:
            _LOGGER.warning("auto-ETo (Open-Meteo): fetch failed: %s", err)
            return
        try:
            data = parse_open_meteo(_json.loads(raw))
        except ValueError:
            _LOGGER.warning("auto-ETo (Open-Meteo): response was not valid JSON")
            return
        now_local = dt_util.now()
        if data["forecast_high_f"] is not None:
            self._forecast_high_f = data["forecast_high_f"]
            self._forecast_high_at = now_local
        eto = data["eto_week_in"]
        if eto is None or not (0 < eto <= SANE_ETO_MAX):
            _LOGGER.warning(
                "auto-ETo (Open-Meteo): %s in/week out of sane range (0, %.0f] — keeping fallback",
                eto,
                SANE_ETO_MAX,
            )
            return
        self._auto_eto_in_week = round(eto, 3)
        self._auto_eto_at = now_local
        _LOGGER.info(
            "auto-ETo: %.2f in/week from Open-Meteo (%d-day forecast)",
            self._auto_eto_in_week,
            data["days"],
        )

    # ── Restart fail-over (v1.30) ─────────────────────────────────

    def _resume_blocked_by_live_zone(self, zone_id: str, ghost_zones: set[str]) -> bool:
        """v1.39.1 — resume-time busy check: True when a DIFFERENT zone has a
        genuinely LIVE session — one that is NOT among this pass's own
        pre-restart ghosts (``ghost_zones``, whose timers died with HA and are
        not actually watering). On the initial resume pass every overlapping
        session is a ghost -> not busy (the one-per-pass flag serializes them
        instead); on a RETRY pass the snapshot is scoped to the deferred zones
        only, so a zone resumed earlier carries a fresh session OUTSIDE the
        ghost set and gates the retried zone for real, until it finishes (or
        the bounded retries give up and close the deferred zone out cleanly).
        Same committed-blocker definition as the resolver, independent-supply
        exemption included."""
        from homeassistant.util import dt as dt_util

        sessions = {
            z: s
            for z, s in (self._config.get("active_run_sessions") or {}).items()
            if z not in ghost_zones
        }
        if not sessions:
            return False
        blockers = committed_runs_from_sessions(
            sessions, dt_util.now(), independent_zones=self.independent_zones
        )
        return any(r.zone_entity_id != zone_id for r in blockers)

    async def _resume_interrupted_runs(self, _now=None, zones=None) -> None:
        """Resume (or close out) runs interrupted by an HA restart. For each
        persisted session: still within its planned window -> re-fire run_zone
        for the remaining minutes (re-chunks a giant); past its end -> drop it,
        force the valve off, and complete any 'zombie' running record. Bad/garbage
        session data fails safe to close (never resumes on a guess).

        `zones` (set) scopes a RETRY to only the zones that were deferred last time
        (switch not yet available), so a retry never re-fires zones already resumed.

        v1.39.1 — one-zone-at-a-time applies to RESUMES too. Gap insertion makes
        two overlapping shared-line sessions a normal system-created state (the
        inserted run's session sits inside the chunked owner's span by design);
        a restart during a live inserted run must NOT resume both concurrently.
        Only ONE shared-line session is dispatched per pass; the rest are
        deferred through the existing retry mechanism, where the first one's
        fresh (genuinely live) session then gates them until it finishes or the
        bounded retries give up and close them out cleanly (valve off + abort
        record) — the inviolable invariant beats completeness.
        """
        from homeassistant.core import callback
        from homeassistant.helpers.event import async_call_later
        from homeassistant.util import dt as dt_util

        sessions = dict(self._config.get("active_run_sessions") or {})
        if zones is None:
            self._resume_attempts = 0  # fresh resume sequence (also reset per HA start)
        else:
            sessions = {z: s for z, s in sessions.items() if z in zones}
        if not sessions:
            return
        entry_data = self._hass.data.get(DOMAIN, {}).get(self._entry_id)
        deferred: list[str] = []  # resumable zones whose switch isn't ready yet
        independent = self.independent_zones
        plan = plan_session_resume(sessions, dt_util.now())
        # The sessions THIS pass plans to resume are pre-restart ghosts (their
        # timers died with HA — nothing is actually watering), so they must not
        # count as "busy" when gating each other; serialization below is what
        # keeps them one-at-a-time. Any live session OUTSIDE this set (a zone
        # already resumed on an earlier pass, or a fresh run that started since)
        # is genuinely running and must gate a resume for real.
        ghost_zones = {
            it["zone"] for it in plan if it["action"] == "resume" and it["zone"] not in independent
        }
        shared_line_resumed = False
        for item in plan:
            zone = item["zone"]
            live = self._config.get("active_run_sessions") or {}
            # Honor any intervening change: if the session was cleared while we
            # awaited an earlier zone (e.g. the user pressed Stop), do NOT resume
            # it from our stale snapshot — that would resurrect a stopped run.
            if zone not in live:
                continue
            if item["action"] == "resume":
                session_meta = item.get("session") or live.get(zone) or {}
                if (
                    self.freeze_pause_active()
                    and self._session_is_scheduled(session_meta)
                    and not self._session_freeze_exempt(zone, session_meta)
                ):
                    # A scheduled run interrupted by a restart must not resume
                    # into a freeze. Close it out; do not make up the water.
                    self._config.get("active_run_sessions", {}).pop(zone, None)
                    await self._hass.services.async_call(
                        "switch", "turn_off", {"entity_id": zone}, blocking=False
                    )
                    self._run_history.abort_run(
                        zone,
                        ended_at=dt_util.now(),
                        reason=FREEZE_STOP_REASON,
                    )
                    _LOGGER.info(
                        "Restart fail-over: %s not resumed — %s",
                        zone,
                        FREEZE_STOP_REASON,
                    )
                    continue
                # Gate on switch availability — a slow cloud reconnect (Rachio)
                # must NOT lose the run. If the switch isn't ready, keep the
                # session and retry rather than firing run_zone (which would
                # refuse) or dropping it.
                st = self._hass.states.get(zone)
                if st is None or st.state in ("unavailable", "unknown"):
                    # Mark the session gated so the UI doesn't show a false
                    # "Running" while the valve is actually off waiting to retry.
                    live[zone]["resuming_gated"] = True
                    deferred.append(zone)
                    continue
                # v1.39.1 — serialize shared-line resumes: one per pass, and
                # never into a controller genuinely busy elsewhere (see the
                # docstring + ghost_zones above). Deferral keeps the session
                # and retries — same treatment as an unavailable switch.
                if zone not in independent and (
                    shared_line_resumed or self._resume_blocked_by_live_zone(zone, ghost_zones)
                ):
                    live[zone]["resuming_gated"] = True
                    deferred.append(zone)
                    _LOGGER.info(
                        "Restart fail-over: deferring %s — the one-zone-at-a-time "
                        "controller is (or is about to be) busy on another zone",
                        zone,
                    )
                    continue
                remaining = item["remaining_minutes"]
                meta = item.get("session") or {}
                base_name = (meta.get("schedule_name") or "").strip()
                # Stash meta so the resumed run records under its schedule (marked
                # resumed), keeps its ORIGINAL source (manual stays manual), and
                # isn't mistaken for a fresh chunk block.
                if isinstance(entry_data, dict):
                    entry_data.setdefault("pending_run_meta", {})[zone] = {
                        "schedule_id": meta.get("schedule_id"),
                        "schedule_name": f"{base_name} (resumed)" if base_name else "Resumed",
                        "requested_minutes": remaining,
                        "source": meta.get("source"),
                        "resumed_after_restart": True,
                        "triggers": {
                            "resumed": {"after_restart": True, "remaining_minutes": remaining}
                        },
                    }
                before_started = (live.get(zone) or {}).get("started_at")
                # Await so the resumed run records its fresh session before we save
                # config below (no stale-session-on-disk window).
                await self._hass.services.async_call(
                    DOMAIN, "run_zone", {"entity_id": zone, "minutes": remaining}, blocking=True
                )
                # Confirm the run actually started: run_zone re-records the session
                # with a fresh started_at on success. If it's unchanged (run_zone
                # refused, e.g. the switch dropped between the gate and now), the run
                # did NOT start -> re-defer for retry rather than leave a stale
                # session showing a false "Running".
                after = (self._config.get("active_run_sessions") or {}).get(zone)
                if after is None:
                    # Cleared externally (e.g. the user pressed Stop) during the
                    # resume — respect it; don't claim it resumed.
                    continue
                if after.get("started_at") == before_started:
                    # run_zone refused (switch dropped after the gate) — the run did
                    # NOT start; mark gated + re-defer rather than show false "Running".
                    after["resuming_gated"] = True
                    deferred.append(zone)
                    continue
                if zone not in independent:
                    # v1.39.1 — a shared-line valve is now genuinely open; every
                    # later shared-line session this pass defers to the retry.
                    shared_line_resumed = True
                _LOGGER.info(
                    "Restart fail-over: resuming %s for %d more min (to its planned end)",
                    zone,
                    remaining,
                )
            else:
                # Freshness guard: if a NEWER run took over this zone since our
                # snapshot (started_at changed — a fresh scheduled/manual run landed
                # while we awaited an earlier zone's resume), do NOT force it off. That
                # would kill a live, tracked run and start an off->on fight with the
                # external-off monitor. Let the new run own the zone.
                snap_started = (item.get("session") or {}).get("started_at")
                if (live.get(zone) or {}).get("started_at") != snap_started:
                    continue
                self._config.get("active_run_sessions", {}).pop(zone, None)
                await self._hass.services.async_call(
                    "switch", "turn_off", {"entity_id": zone}, blocking=False
                )
                self._run_history.complete_run(zone, ended_at=dt_util.now())
                _LOGGER.info(
                    "Restart fail-over: %s was already past its planned end — "
                    "closed out + valve off",
                    zone,
                )
        await self.async_save_config()
        await self.async_save_run_history()

        # Switch not ready for some zones — keep their sessions and retry, up to
        # a bounded number of attempts, instead of losing the run. The retry is
        # SCOPED to just the deferred zones so it never re-fires zones already
        # resumed above (which would needlessly cancel + restart their timers).
        if deferred and self._resume_attempts < _RESUME_MAX_ATTEMPTS:
            self._resume_attempts += 1
            deferred_set = set(deferred)
            _LOGGER.info(
                "Restart fail-over: %s switch(es) not ready, retry %d/%d in %ds",
                len(deferred),
                self._resume_attempts,
                _RESUME_MAX_ATTEMPTS,
                _RESUME_RETRY_SECONDS,
            )

            # @callback so the retry runs on the event loop, not an executor
            # thread (where async_create_task raises and the retry is lost).
            @callback
            def _fire_retry(_now):
                self._hass.async_create_task(self._resume_interrupted_runs(zones=deferred_set))

            self._cancel_resume = async_call_later(self._hass, _RESUME_RETRY_SECONDS, _fire_retry)
        elif deferred:
            # Out of retries — DON'T leave a zombie session (it would show a false
            # "Running" on the card for hours). Drop it, force the valve off as a
            # safety, and record the run as aborted.
            _LOGGER.warning(
                "Restart fail-over: gave up resuming %s after %d attempts — switch "
                "still unavailable; closing out + valve off",
                deferred,
                _RESUME_MAX_ATTEMPTS,
            )
            for zone in deferred:
                self._config.get("active_run_sessions", {}).pop(zone, None)
                await self._hass.services.async_call(
                    "switch", "turn_off", {"entity_id": zone}, blocking=False
                )
                self._run_history.abort_run(
                    zone,
                    ended_at=dt_util.now(),
                    reason="restart resume gave up — switch unavailable",
                )
            await self.async_save_config()
            await self.async_save_run_history()
