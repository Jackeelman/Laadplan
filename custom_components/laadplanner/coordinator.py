"""Coordinator: reads HA states, plans, simulates and (optionally) steers."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, time, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_ENTITY_ID,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from . import planner as pl
from .const import (
    CAR_FINAL_RESTART_S,
    CAR_PAUSE_AFTER_S,
    CAR_PAUSE_MAX_PRESSES,
    CAR_PAUSE_REPEAT_S,
    CAR_START_RETRY_S,
    CAR_START_SLOW_RETRY_S,
    CAR_START_WARN_AFTER,
    CAR_CHARGING_STATES,
    START_CONFIRM_S,
    STOP_MAX_RESENDS,
    STOP_ROUND_RETRY_S,
    LEARN_MIN_RATIO,
    ENERGY_MAX_GAP_S,
    ENERGY_WEIGHT,
    ENERGY_WINDOW_S,
    SOC_ESTIMATE_MARGIN,
    SOC_HISTORY_S,
    EXTERNAL_MAX_AGE_S,
    EXTERNAL_ON_ABOVE,
    KEEP_RUNNING_GAP_S,
    LIVE_POWER_MAX_AGE_S,
    START_STUCK_RETRY_S,
    START_STUCK_S,
    START_STUCK_TRIES,
    MODE_HOLD_S,
    CONF_NOTIFY,
    STOP_RESEND_S,
    CURRENT_SETTLE_S,
    DEFAULT_CHARGE_FACTOR,
    LEARN_SETTLE_S,
    VIN_PLACEHOLDER,
    VOLTAGE,
    CAR_DONE_STATES,
    CONF_BATTERY_POWER,
    CONF_CAPACITY,
    CONF_CAR_PAUSE,
    CONF_CAR_REFRESH,
    CONF_CAR_START,
    CONF_CAR_STATUS,
    CONF_CHARGER_CURRENT,
    CONF_CHARGER_MODE,
    CONF_CHARGER_PHASES,
    CONF_CHARGER_SAFE,
    CONF_CHARGER_ENERGY,
    CONF_CHARGER_POWER,
    CONF_CHARGER_SWITCH,
    CONF_EXPORT,
    CONF_EXTERNAL,
    CONF_GREEN_OPTION,
    CONF_IMPORT,
    CONF_MANUAL_OPTION,
    CONF_PLUG,
    CONF_PRICE,
    CONF_SOC,
    CONF_SOLAR_TODAY,
    CONF_SOLAR_TOMORROW,
    DEFAULTS,
    DOMAIN,
    MIN_SWITCH_INTERVAL_S,
    SET_ACTIVE,
    SET_CONTRACT,
    SET_DEADLINE,
    SET_DYN_EXPORT,
    SET_DYN_IMPORT,
    SET_EFFICIENCY,
    SET_FALLBACK,
    SET_FIXED_EXPORT,
    SET_FIXED_IMPORT,
    SET_NIGHT_START,
    SET_POWER,
    SET_STRATEGY,
    SET_SURPLUS,
    SET_TARGET,
    SETTING_DEFAULTS,
    STORAGE_VERSION,
    UPDATE_SECONDS,
)

_LOGGER = logging.getLogger(__name__)

FACTOR_REV = 1  # bump to throw away learned charge factors

STOP_REASON_STILL = "laadt nog steeds"

_BAD = (None, "", STATE_UNKNOWN, STATE_UNAVAILABLE)
_PLUGGED_WORDS = {"on", "true", "connected", "plugged", "plugged_in",
                  "aangesloten", "ingeplugd", "charging", "laden"}


def _float(state: State | None) -> float | None:
    if state is None or state.state in _BAD:
        return None
    try:
        return float(state.state)
    except (TypeError, ValueError):
        return None


def _power_kw(state: State | None) -> float | None:
    """A power sensor's value in kW (W unless the unit says kW)."""
    value = _float(state)
    if value is None or state is None:
        return None
    unit = str(state.attributes.get("unit_of_measurement", "W")).lower()
    return value if unit == "kw" else value / 1000


def _shows_charging(state: State | None) -> bool:
    kw = _power_kw(state)
    return kw is not None and kw >= 1.0


def parse_prices(state: State | None) -> list[pl.PriceSlot]:
    """Read a price series from common price integrations.

    Supports the Nord Pool custom integration (raw_today / raw_tomorrow)
    and Zonneplan ONE (forecast list with electricity_price x 10^7).
    """
    if state is None:
        return []
    attrs = state.attributes
    slots: list[pl.PriceSlot] = []

    for key in ("raw_today", "raw_tomorrow"):
        for item in attrs.get(key) or []:
            try:
                start = _as_dt(item["start"])
                end = _as_dt(item["end"])
                value = float(item["value"])
            except (KeyError, TypeError, ValueError):
                continue
            if start and end:
                slots.append(pl.PriceSlot(start, end, value))
    if slots:
        return slots

    forecast = attrs.get("forecast") or []
    points: list[tuple[datetime, float]] = []
    for item in forecast:
        try:
            start = _as_dt(item["datetime"])
            raw = float(item["electricity_price"])
        except (KeyError, TypeError, ValueError):
            continue
        if start:
            points.append((start, raw / 10_000_000))
    points.sort()
    for i, (start, price) in enumerate(points):
        end = points[i + 1][0] if i + 1 < len(points) else start + timedelta(hours=1)
        if end - start > timedelta(hours=1):
            end = start + timedelta(hours=1)
        slots.append(pl.PriceSlot(start, end, price))
    return slots


def parse_external(state: State | None, now: datetime) -> list[datetime] | None:
    """Read the quarters an outside planner (EMS) wants the car to charge in.

    Accepts an on/off entity (input_boolean, binary_sensor, switch) or a
    power sensor (W or kW, above ~0 means charge). A schedule in the
    attribute ``deferrables_schedule`` (EMHASS: a list of
    ``{"date": ..., "<name>": power}``) gives the coming quarters as well.
    The state itself always decides the current quarter. Returns None when
    there is no usable plan: missing, unavailable, or a schedule that was
    not refreshed for an hour (the EMS stopped running).
    """
    if state is None or state.state in _BAD:
        return None
    schedule = state.attributes.get("deferrables_schedule")
    # last_reported, not last_updated: EMHASS republishes the same plan every
    # run, and HA only moves last_updated when the state or attributes change.
    if schedule and (now - state.last_reported).total_seconds() > EXTERNAL_MAX_AGE_S:
        return None
    on_now = _external_on(state.state)
    if on_now is None:
        return None

    points: list[tuple[datetime, bool]] = []
    for item in schedule or []:
        if not isinstance(item, dict):
            continue
        start = _as_dt(item.get("date"))
        # The value sits under the entity's own object id (p_deferrable0,
        # dyn_p_deferrable0, ...); otherwise take the first non-date value.
        if state.object_id in item:
            value = item[state.object_id]
        else:
            values = [v for k, v in item.items() if k != "date"]
            value = values[0] if values else None
        on = _external_on(value) if value is not None else None
        if start is not None and on is not None:
            points.append((start, on))
    points.sort()
    slots: set[datetime] = set()
    for i, (start, on) in enumerate(points):
        if not on:
            continue
        # EMHASS may plan per 30 or 60 minutes: cover every quarter up to the
        # next point (at most an hour).
        end = points[i + 1][0] if i + 1 < len(points) else start + pl.QUARTER
        end = min(end, start + timedelta(hours=1))
        moment = pl.floor_quarter(start)
        while moment < end:
            slots.add(moment)
            moment += pl.QUARTER
    current = pl.floor_quarter(now)
    if on_now:
        slots.add(current)
    else:
        slots.discard(current)
    return sorted(slots)


def _external_on(value: Any) -> bool | None:
    text = str(value).strip().lower()
    if text in ("on", "true"):
        return True
    if text in ("off", "false"):
        return False
    try:
        return float(text) > EXTERNAL_ON_ABOVE
    except ValueError:
        return None


def _as_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return dt_util.as_local(value)
    if isinstance(value, str):
        parsed = dt_util.parse_datetime(value)
        return dt_util.as_local(parsed) if parsed else None
    return None


def price_at(slots: list[pl.PriceSlot], moment: datetime) -> float | None:
    for slot in slots:
        if slot.start <= moment < slot.end:
            return slot.price
    return None


class LaadplannerCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Plans EV charging and simulates fixed vs dynamic costs."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=UPDATE_SECONDS),
            config_entry=entry,
        )
        self.entry = entry
        self._store: Store = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self.settings: dict[str, Any] = dict(SETTING_DEFAULTS)
        self.sim: dict[str, Any] = {}
        self.measured_power_kw: float | None = None
        # Set charging current (A), phases and the learned share of that
        # power the car really takes (0..1).
        self.charger_amps: float | None = None
        self.charger_phases: int | None = None
        self.charge_factor: float | None = None
        self._last_switch: datetime | None = None
        # What the planner itself last told the charger, and when. The
        # Enphase cloud reports the switch minutes late, so this is trusted
        # over the reported state.
        self._commanded: bool | None = None
        self._commanded_at: datetime | None = None
        self._off_sends = 0
        # Whether the cloud already reported the charger on when we last sent
        # "off". The Enphase cloud ignores a stop for a session it does not
        # know about yet, so a stop sent too early has to be sent again as
        # soon as the cloud catches up.
        self._off_sent_seen_on = True
        self._stop_warned = False
        self._stop_started_at: datetime | None = None
        # Stuck start: the switch says 'on' but nothing flows (23-11: car
        # FAULT at plug-in, charger FINISHING, switch 'on' all night).
        self._want_on_since: datetime | None = None
        self._stuck_tries = 0
        self._last_stuck_try: datetime | None = None
        self._stuck_alerted = False
        self._last_mode_change: datetime | None = None
        # Current setting candidate, so short jumps can be ignored.
        self._amps_candidate: float | None = None
        self._amps_candidate_since: datetime | None = None
        # Start of the current kWh window on the charger's own energy meter:
        # (sample time, kWh).
        self._energy_start: tuple[datetime, float] | None = None
        # The charger's kWh readings of this session, to add what went in
        # since the car's last (cloud) SoC reading.
        self._energy_history: list[tuple[datetime, float]] = []
        self.soc_car: float | None = None
        self.soc_estimate: float | None = None
        self._car_read_max: datetime | None = None
        # Grid import power from the P1 meter (kW), and its value at the
        # moment of the last stop: the one signal that does not depend on
        # the Enphase or Ford cloud.
        self.import_kw: float | None = None
        self.load_kw: float | None = None
        self._import_sample: tuple[datetime, float, float | None] | None = None
        self._import_kw_at_stop: float | None = None
        self._load_kw_at_stop: float | None = None
        # FordPass fallback: the car paused by us must always be restarted.
        self.car_paused_by_us = False
        self._car_paused_at: datetime | None = None
        self._pause_presses = 0
        self._last_pause_press: datetime | None = None
        self._last_start_press: datetime | None = None
        self._start_presses = 0
        self._start_warned = False
        self._last_power_update: datetime | None = None
        self._save_scheduled = False
        self._sim_shown: dict[str, Any] = {}
        self._sim_shown_quarter: datetime | None = None
        self._steer_failing = False
        # A person switched the charger on by hand (dashboard, app): leave it
        # on until the car is unplugged, the target is reached or the person
        # switches it off again (9-12: switched on at 22:28 and 00:09, both
        # times switched off again by us within two minutes because the EMS
        # plan had nothing until 00:30).
        self.manual_on_at: datetime | None = None
        self.plan: pl.Plan | None = None
        self.data_deadline: datetime | None = None

    # -- config helpers -----------------------------------------------------

    def conf(self, key: str) -> Any:
        merged = {**DEFAULTS, **self.entry.data, **self.entry.options}
        value = merged.get(key)
        if isinstance(value, str) and VIN_PLACEHOLDER in value:
            # A FordPass default that was never filled in (fields added in a
            # later version): take the car id from the configured SoC sensor,
            # e.g. sensor.fordpass_<id>_soc.
            soc = str(merged.get(CONF_SOC) or "")
            if (soc.startswith("sensor.fordpass_") and soc.endswith("_soc")
                    and VIN_PLACEHOLDER not in soc):
                car = soc[len("sensor.fordpass_"):-len("_soc")]
                value = value.replace(VIN_PLACEHOLDER, car)
        return value

    def _state(self, key: str) -> State | None:
        entity_id = self.conf(key)
        return self.hass.states.get(entity_id) if entity_id else None

    # -- manual override ------------------------------------------------------

    @callback
    def async_on_service_call(self, event: Event) -> None:
        """Notice a person switching the charger by hand.

        Only calls with a user in their context count: the planner's own
        commands and automations carry none.
        """
        data = event.data
        service = data.get("service")
        if (data.get("domain") not in ("switch", "homeassistant")
                or service not in ("turn_on", "turn_off", "toggle")
                or event.context.user_id is None):
            return
        entity_id = self.conf(CONF_CHARGER_SWITCH)
        targets = (data.get("service_data") or {}).get(ATTR_ENTITY_ID)
        if isinstance(targets, str):
            targets = [targets]
        if not entity_id or entity_id not in (targets or []):
            return
        if service == "toggle":
            state = self.hass.states.get(entity_id)
            on = not (state is not None and state.state == STATE_ON)
        else:
            on = service == "turn_on"
        if on:
            if self.manual_on_at is None:
                _LOGGER.info("Laadplanner: laadpaal met de hand aangezet; "
                             "ik laat hem aan tot de auto vol of losgekoppeld is")
            self.manual_on_at = dt_util.now()
            # Our own earlier stop no longer applies to this charge.
            self._commanded = None
            self._off_sends = 0
            self._want_on_since = None
        elif self.manual_on_at is not None:
            self._end_manual("met de hand uitgezet")

    def _end_manual(self, reason: str) -> None:
        if self.manual_on_at is not None:
            _LOGGER.info("Laadplanner: handmatig laden voorbij (%s)", reason)
        self.manual_on_at = None

    # -- persistence ----------------------------------------------------------

    async def async_load(self) -> None:
        stored = await self._store.async_load() or {}
        self.settings.update(stored.get("settings", {}))
        self.sim = stored.get("sim", {})
        self.measured_power_kw = stored.get("measured_power_kw")
        self.charge_factor = stored.get("charge_factor")
        if stored.get("factor_rev") != FACTOR_REV:
            # Learned before one-phase sessions were filtered out (0.7.1):
            # possibly dragged down (23-11). Start over from the default.
            self.measured_power_kw = None
            self.charge_factor = None
        elif self.charge_factor is not None and self.charge_factor < LEARN_MIN_RATIO:
            self.charge_factor = None
        self.charger_phases = stored.get("charger_phases")
        self.car_paused_by_us = bool(stored.get("car_paused_by_us", False))

    async def async_save(self) -> None:
        # A direct save also cancels a pending delayed save.
        self._save_scheduled = False
        await self._store.async_save(self._stored_data())

    def _schedule_save(self) -> None:
        """Write to the own .storage file at most once every 5 minutes.

        Store.async_delay_save postpones a pending write on every call, so
        calling it each minute would only ever write on shutdown (and lose
        the simulation after a crash). Only schedule when nothing is pending.
        """
        if self._save_scheduled:
            return
        self._save_scheduled = True
        self._store.async_delay_save(self._delayed_save_data, 300)

    def _delayed_save_data(self) -> dict[str, Any]:
        self._save_scheduled = False
        return self._stored_data()

    async def async_set(self, key: str, value: Any) -> None:
        """Change a setting from one of the integration's entities."""
        self.settings[key] = value
        self._sim_shown_quarter = None  # show new tariffs' effect right away
        if key == SET_ACTIVE and not value and self.car_paused_by_us:
            # Steering off: never leave the car paused by us behind.
            await self._press_car_start(dt_util.now(), force=True)
            self._clear_car_pause("sturing uitgezet")
        await self.async_save()
        await self.async_request_refresh()

    # -- main loop ------------------------------------------------------------

    async def _async_update_data(self) -> dict[str, Any]:
        now = dt_util.now()
        prices = parse_prices(self._state(CONF_PRICE))
        self._read_charger_setting(now)
        self._learn_power(now)
        plan_input = self._build_input(now, prices)
        plan = self._keep_running(pl.make_plan(plan_input), now)
        self.plan = plan
        self.data_deadline = plan_input.deadline
        sim = self._simulate(now, prices)
        # The cost sensors change almost every minute by a cent. Show them
        # once per quarter (the price interval) to keep the recorder small;
        # the counting itself still happens every minute.
        quarter = pl.floor_quarter(now)
        if quarter != self._sim_shown_quarter:
            self._sim_shown = sim
            self._sim_shown_quarter = quarter

        if self.settings.get(SET_ACTIVE):
            try:
                await self._steer(plan, now)
            except HomeAssistantError as err:
                # Keep the plan visible and try again next minute, but warn
                # only once per outage so the log does not fill up.
                if not self._steer_failing:
                    _LOGGER.warning("Laadplanner: sturen mislukt: %s", err)
                else:
                    _LOGGER.debug("Laadplanner: sturen nog steeds mislukt: %s", err)
                self._steer_failing = True
            else:
                if self._steer_failing:
                    _LOGGER.info("Laadplanner: sturen werkt weer")
                self._steer_failing = False

        nxt = plan.next_start(now)
        return {
            "plan": plan,
            "deadline": plan_input.deadline,
            "next_start": nxt,
            "charge_now": plan.charge_now(now),
            "power_kw": plan_input.charge_power_kw,
            "charger_amps": self.charger_amps,
            "charger_phases": self.charger_phases,
            "car_paused": self.car_paused_by_us,
            "manual_on": self.manual_on_at is not None,
            "soc_car": self.soc_car,
            "soc_estimate": self.soc_estimate,
            "solar_before_deadline": plan_input.solar_before_deadline_kwh,
            "prices_known": len(prices),
            "sim": self._sim_shown,
            "power_live": self._power_is_live(now),
        }

    def _keep_running(self, plan: pl.Plan, now: datetime) -> pl.Plan:
        """Don't stop a charge that runs on into the planned quarters.

        While charging, the learned power and the need move, and an evening
        quarter in front of the night can drop out of the plan, only to come
        back a few minutes later (28-11: on 23:31, off 23:34, on 23:45, off
        23:47). If the previous plan charged now and the next planned quarter
        is close, fill the gap: the car is just done a little earlier. Only on
        the fixed tariff, where the time of day costs nothing.
        """
        prev = self.plan
        if (prev is None or self._commanded is not True or not plan.slots
                or self.settings.get(SET_CONTRACT) != pl.CONTRACT_FIXED
                or plan.mode not in (pl.MODE_QUARTERS, pl.MODE_SOLAR_TOPUP)
                or plan.charge_now(now) or not prev.charge_now(now)):
            return plan
        current = pl.floor_quarter(now)
        first = plan.next_start(now)
        if first is None or (first - current).total_seconds() > KEEP_RUNNING_GAP_S:
            return plan
        gap = []
        moment = current
        while moment < first:
            gap.append(moment)
            moment += pl.QUARTER
        return replace(plan, slots=sorted(set(plan.slots) | set(gap)))

    def _setting_time(self, key: str, default: time) -> time:
        raw = str(self.settings.get(key, default.strftime("%H:%M")))
        try:
            hour, minute = raw.split(":")[:2]
            return time(int(hour), int(minute))
        except ValueError:
            return default

    def _deadline_time(self) -> time:
        return self._setting_time(SET_DEADLINE, time(7, 0))

    def _night_start_time(self) -> time:
        return self._setting_time(SET_NIGHT_START, time(0, 0))

    def _plugged(self) -> bool:
        state = self._state(CONF_PLUG)
        if state is None or state.state in _BAD:
            return False
        return state.state == STATE_ON or state.state.lower() in _PLUGGED_WORDS

    def _car_done(self) -> bool:
        """True if the car reports that it finished charging (own limit).

        Only trusted while the charger sees the car plugged in; the car's
        own plug status flickers and is not used.

        The car's data comes from the cloud and can lag hours behind. A
        "completed" left over from the previous session must not count, or
        the car would not charge tonight. So it only counts if the car's
        data was refreshed after the moment it was plugged in. When in
        doubt (unknown refresh time, just restarted) it does not count:
        planning a charge for a full car costs nothing, the car just
        doesn't take it.
        """
        state = self._state(CONF_CAR_STATUS)
        if state is None or state.state in _BAD:
            return False
        if str(state.state).lower() not in CAR_DONE_STATES:
            return False
        plug = self._state(CONF_PLUG)
        if plug is None or not self._plugged():
            return False
        return self._car_data_newer_than(plug.last_changed, state)

    def _car_data_newer_than(self, moment: datetime, status: State) -> bool:
        """True if the car's cloud data was refreshed after ``moment``.

        FordPass can lag hours behind, so its status only says something
        about the present when it was refreshed after the event that
        matters (plugging in, our last command). When in doubt: False.
        """
        if self.conf(CONF_CAR_REFRESH):
            refresh = self._state(CONF_CAR_REFRESH)
            if refresh is None or refresh.state in _BAD:
                return False
            refreshed = dt_util.parse_datetime(str(refresh.state))
            return refreshed is not None and refreshed > moment
        # No refresh sensor: the status itself must have changed after it.
        return status.last_changed > moment

    def _read_charger_setting(self, now: datetime) -> None:
        """Read the charging current set on the charger, and its phases.

        Short changes (a few seconds at 6 A, as seen in practice) are
        ignored: a new current only counts once it has held for 2 minutes.
        """
        current = self._state(CONF_CHARGER_CURRENT)
        amps = _float(current)
        changed = current.last_changed if current is not None else now
        safe = self._state(CONF_CHARGER_SAFE)
        if safe is not None and safe.attributes.get("safe_limit_active"):
            # The charger fell back to its safety limit (seen at night on
            # wifi: mostly 6 A). Plan with what it really allows.
            safe_amps = _float(safe)
            if safe_amps and safe_amps > 0:
                amps = min(amps, safe_amps) if amps else safe_amps
                changed = max(changed, safe.last_changed)
        if amps is not None and amps > 0:
            if amps != self._amps_candidate:
                # settle from when the value really changed, not when seen
                self._amps_candidate = amps
                self._amps_candidate_since = changed
            steady = ((now - self._amps_candidate_since).total_seconds()
                      >= CURRENT_SETTLE_S) if self._amps_candidate_since else True
            if steady or self.charger_amps is None:
                self.charger_amps = amps
        phases = self._phases()
        if phases:
            self.charger_phases = phases

    def _phases(self) -> int | None:
        state = self._state(CONF_CHARGER_PHASES)
        if state is None:
            return None
        raw = state.attributes.get("phase_mode_raw")
        if raw in (1, 3):
            return int(raw)
        text = str(state.state).lower()
        if any(w in text for w in ("three", "drie", "3")):
            return 3
        if any(w in text for w in ("single", "één", "een", "one", "1")):
            return 1
        return None  # unknown (e.g. right after a restart): keep the last one

    def _set_power_kw(self) -> float | None:
        """Power the set current allows: amps x 230 V x phases."""
        if not self.charger_amps:
            return None
        return self.charger_amps * VOLTAGE * (self.charger_phases or 3) / 1000

    def _charge_power_kw(self) -> float:
        """Power to plan with.

        With the charger's current known: the power that current allows,
        times the share the car has been seen to take. Otherwise the
        learned average, or the configured starting value.
        """
        set_kw = self._set_power_kw()
        if set_kw:
            factor = self.charge_factor
            if (factor is None and self.measured_power_kw
                    and self.measured_power_kw / set_kw >= LEARN_MIN_RATIO):
                # first run after updating: start from what was learned
                factor = min(1.0, self.measured_power_kw / set_kw)
            return set_kw * (factor if factor is not None else DEFAULT_CHARGE_FACTOR)
        return self.measured_power_kw or float(self.settings[SET_POWER])

    def _learn_power(self, now: datetime) -> None:
        """Remember what the charger really delivers.

        The Enphase charger power comes from the cloud and updates slowly, so
        only learn from a value that actually changed; it is a session
        average, not a control signal. With the set current known, learn the
        share of that power the car takes, only at a steady current.
        """
        if self._learn_from_energy():
            return
        if self._power_contradicted():
            return  # stale charger reading (see _power_contradicted)
        state = self._state(CONF_CHARGER_POWER)
        kw = _power_kw(state)
        if kw is None or state is None:
            return
        if state.last_updated == self._last_power_update:
            return
        self._last_power_update = state.last_updated
        if kw < 1.0:  # not charging
            return
        set_kw = self._set_power_kw()
        if set_kw and kw / set_kw < LEARN_MIN_RATIO:
            # Far below what the set current gives on all phases: the charger
            # fell back to one phase or its safety limit (23-11: 3.7 kW on
            # one phase for hours dragged the factor down, so the plan of
            # 28-11 counted on 5.9 kW instead of 9.9). Not the car: skip.
            return
        if self.measured_power_kw is None:
            self.measured_power_kw = kw
        else:
            self.measured_power_kw = 0.9 * self.measured_power_kw + 0.1 * kw

        if not set_kw or self._amps_candidate_since is None:
            return
        if self._amps_candidate != self.charger_amps:
            return  # a change is still settling
        if (now - self._amps_candidate_since).total_seconds() < LEARN_SETTLE_S:
            return  # the measurement window may still hold the old current
        if not self._mode_is(self.conf(CONF_MANUAL_OPTION)):
            return  # green mode may charge on one phase or at a lower current
        ratio = min(1.0, kw / set_kw)
        if self.charge_factor is None:
            self.charge_factor = ratio
        else:
            self.charge_factor = 0.9 * self.charge_factor + 0.1 * ratio

    def _energy_sample(self) -> tuple[datetime, float] | None:
        """The charger's kWh meter reading and when it was really taken."""
        state = self._state(CONF_CHARGER_ENERGY)
        value = _float(state)
        if state is None or value is None:
            return None
        if str(state.attributes.get("unit_of_measurement", "kWh")).lower() == "wh":
            value /= 1000
        when = dt_util.parse_datetime(str(state.attributes.get("sampled_at_utc") or ""))
        if when is not None and when.tzinfo is None:
            when = when.replace(tzinfo=dt_util.UTC)  # the name says UTC
        return (when or state.last_updated), value

    def _steady_for_learning(self, since: datetime) -> bool:
        """Manual mode, charging, and nothing changed since ``since``.

        Both the set current and the charger switch must be unchanged since
        the window started: a pause of a few minutes inside a 10-minute
        window would otherwise be learned as a car taking less.
        """
        switch = self._state(CONF_CHARGER_SWITCH)
        if switch is not None and switch.last_changed > since:
            return False
        return bool(
            self.charger_amps
            and self._amps_candidate == self.charger_amps
            and self._amps_candidate_since is not None
            and self._amps_candidate_since <= since
            and self._mode_is(self.conf(CONF_MANUAL_OPTION))
            and self._power_shows_charging()
        )

    def _learn_from_energy(self) -> bool:
        """Learn the car's share from the charger's own kWh meter.

        The charger power sensor is a short window estimate and jumps
        between 2.8 and 13.8 kW (28-11); the kWh meter over 10 minutes or
        more gives the real average (28-11: 11.21 kWh in 63 min = 10.7 kW).
        Returns False when there is no usable meter, so the caller falls
        back to the power sensor.
        """
        sample = self._energy_sample()
        if sample is None:
            return False
        when, kwh = sample
        start = self._energy_start
        if (start is None or kwh < start[1]
                or (when - start[0]).total_seconds() > ENERGY_MAX_GAP_S
                or not self._steady_for_learning(start[0])):
            # (Re)start the window, only from a steady charging moment.
            self._energy_start = (when, kwh) if self._steady_for_learning(when) else None
            return True
        seconds = (when - start[0]).total_seconds()
        if seconds < ENERGY_WINDOW_S:
            return True
        self._energy_start = (when, kwh)
        kw = (kwh - start[1]) / (seconds / 3600)
        set_kw = self._set_power_kw()
        if kw < 1.0 or not set_kw or kw / set_kw < LEARN_MIN_RATIO:
            return True  # paused, one phase or safety limit: not the car
        if self.measured_power_kw is None:
            self.measured_power_kw = kw
        else:
            self.measured_power_kw = (1 - ENERGY_WEIGHT) * self.measured_power_kw + ENERGY_WEIGHT * kw
        ratio = min(1.0, kw / set_kw)
        if self.charge_factor is None:
            self.charge_factor = ratio
        else:
            self.charge_factor = (1 - ENERGY_WEIGHT) * self.charge_factor + ENERGY_WEIGHT * ratio
        return True

    def _estimate_soc(self, now: datetime) -> float | None:
        """The car's SoC now: its last cloud reading plus what went in since.

        FordPass lags up to half an hour behind. While charging at 11 kW
        that is about 5 kWh, so the remaining demand (and the EMS plan built
        on it) stays too high and the car charges past its target. The
        charger's own kWh meter is fresher: add what it counted since the
        moment the car's reading was taken. Counted a little low (margin),
        so the estimate never stops a charge before the car really is there.
        A new reading from the car replaces the estimate.
        """
        state = self._state(CONF_SOC)
        car = _float(state)
        self.soc_car = car
        self.soc_estimate = None
        plug = self._state(CONF_PLUG)
        if plug is not None and plug.state not in _BAD and not self._plugged():
            # Unplugged: the next session starts from scratch.
            self._energy_history.clear()
            self._car_read_max = None
            return car
        if car is None or state is None or not self._plugged():
            # A sensor briefly unavailable: no estimate now, but keep the
            # meter readings so counting picks up again when it is back.
            return car
        sample = self._energy_sample()
        if sample is not None:
            history = self._energy_history
            if history and sample[1] < history[-1][1]:
                history.clear()  # meter reset or replaced: start over
            if not history or sample[0] > history[-1][0]:
                history.append(sample)
            cutoff = now - timedelta(seconds=SOC_HISTORY_S)
            while len(history) > 1 and history[1][0] <= cutoff:
                history.pop(0)
        if not self._energy_history:
            return car
        read_at = self._car_reading_time(state)
        # Count from the first meter reading at or after the car's reading:
        # what went in before that is already in the car's SoC. Counting
        # from the reading before it would add that part twice (the meter
        # can be 15 minutes apart). This one errs low, the safe side; also
        # after a restart, when all readings are newer than the car's.
        after = [kwh for when, kwh in self._energy_history if when >= read_at]
        start = after[0] if after else self._energy_history[-1][1]
        charged = max(0.0, self._energy_history[-1][1] - start)
        if charged <= 0:
            return car
        capacity = float(self.conf(CONF_CAPACITY))
        eff = float(self.settings[SET_EFFICIENCY])
        if capacity <= 0:
            return car
        added = charged * eff * SOC_ESTIMATE_MARGIN / capacity * 100
        self.soc_estimate = round(min(100.0, car + added), 1)
        return self.soc_estimate

    def _car_reading_time(self, soc: State) -> datetime:
        """When the car's SoC reading was taken (its cloud refresh time)."""
        if self.conf(CONF_CAR_REFRESH):
            refresh = self._state(CONF_CAR_REFRESH)
            if refresh is not None and refresh.state not in _BAD:
                when = dt_util.parse_datetime(str(refresh.state))
                if when is not None:
                    if when.tzinfo is None:
                        when = when.replace(tzinfo=dt_util.UTC)
                    # FordPass sometimes jumps back to an old refresh time
                    # for a while (seen 13-12, up to 2 hours). The car's
                    # data is never older than what we already saw.
                    if self._car_read_max is not None and when < self._car_read_max:
                        when = self._car_read_max
                    self._car_read_max = when
                    # The refresh time is when the car sent its data, often
                    # well before HA saw the new SoC: that lag is what we
                    # fill. A refresh much older than the SoC's own change
                    # is a stale sensor; then the change time is the safe
                    # side (it counts less).
                    if when >= soc.last_changed - timedelta(hours=1):
                        return when
        return soc.last_changed

    def _build_input(self, now: datetime, prices: list[pl.PriceSlot]) -> pl.PlanInput:
        deadline = pl.next_deadline(now, self._deadline_time())
        solar = pl.solar_share_before(
            deadline,
            now,
            _float(self._state(CONF_SOLAR_TODAY)) or 0.0,
            _float(self._state(CONF_SOLAR_TOMORROW)) or 0.0,
        )
        power = self._charge_power_kw()
        return pl.PlanInput(
            now=now,
            soc_pct=self._estimate_soc(now),
            target_pct=float(self.settings[SET_TARGET]),
            capacity_kwh=float(self.conf(CONF_CAPACITY)),
            efficiency=float(self.settings[SET_EFFICIENCY]),
            charge_power_kw=power,
            deadline=deadline,
            plugged_in=self._plugged(),
            car_done=self._car_done(),
            strategy=str(self.settings[SET_STRATEGY]),
            contract=str(self.settings[SET_CONTRACT]),
            prices=prices,
            solar_before_deadline_kwh=solar,
            solar_surplus_factor=float(self.settings[SET_SURPLUS]),
            fallback_kwh=float(self.settings[SET_FALLBACK]),
            night_start=self._night_start_time(),
            night_end=self._deadline_time(),
            prev_mode=self.plan.mode if self.plan is not None else None,
            external_slots=parse_external(self._state(CONF_EXTERNAL), now),
        )

    # -- simulation -----------------------------------------------------------

    def _simulate(self, now: datetime, prices: list[pl.PriceSlot]) -> dict[str, Any]:
        sim = self.sim
        day, month = now.date().isoformat(), now.strftime("%Y-%m")
        if sim.get("day") != day:
            sim.update(day=day, fixed_day=0.0, dyn_day=0.0, dyn_missing_day=0.0)
        if sim.get("month") != month:
            sim.update(month=month, fixed_month=0.0, dyn_month=0.0)

        imp = _float(self._state(CONF_IMPORT))
        exp = _float(self._state(CONF_EXPORT))
        last_imp, last_exp = sim.get("last_import"), sim.get("last_export")
        if imp is not None and exp is not None:
            if last_imp is not None and last_exp is not None:
                d_imp, d_exp = imp - last_imp, exp - last_exp
                # ignore meter resets and gaps (> 5 kWh per minute is not real)
                if 0 <= d_imp < 5 and 0 <= d_exp < 5:
                    tariffs = pl.Tariffs(
                        float(self.settings[SET_FIXED_IMPORT]),
                        float(self.settings[SET_FIXED_EXPORT]),
                        float(self.settings[SET_DYN_IMPORT]),
                        float(self.settings[SET_DYN_EXPORT]),
                    )
                    fixed, dyn = pl.quarter_costs(
                        d_imp, d_exp, price_at(prices, now), tariffs
                    )
                    sim["fixed_day"] += fixed
                    sim["fixed_month"] += fixed
                    if dyn is None:
                        sim["dyn_missing_day"] += d_imp + d_exp
                    else:
                        sim["dyn_day"] += dyn
                        sim["dyn_month"] += dyn
            sim["last_import"], sim["last_export"] = imp, exp
        if imp is not None:
            self._sample_import(now, imp)
            # Batch writes to the own .storage file (not the recorder DB):
            # at most once every 5 minutes, and always on shutdown.
            self._schedule_save()
        return dict(sim)

    def _battery_kw(self) -> float | None:
        """Home battery power in kW: + discharging, - charging (None if unknown)."""
        state = self._state(CONF_BATTERY_POWER)
        value = _float(state)
        if value is None or state is None:
            return None
        unit = str(state.attributes.get("unit_of_measurement", "W")).lower()
        return value if unit == "kw" else value / 1000

    def _sample_import(self, now: datetime, imp: float) -> None:
        """Grid import over the last ~minute, from the P1 total.

        ``load_kw`` is that import without the home battery: a battery that
        charges from the grid (seen: 7.5 kW at night) is taken out, one that
        discharges is added back. That leaves house + car.
        """
        battery = self._battery_kw()
        if self._import_sample is not None:
            then, value, battery_then = self._import_sample
            seconds = (now - then).total_seconds()
            if seconds < 20:
                return  # too short to say anything; keep the older sample
            if seconds <= 300 and imp >= value:
                self.import_kw = (imp - value) / (seconds / 3600)
                known = [b for b in (battery, battery_then) if b is not None]
                self.load_kw = (self.import_kw + sum(known) / len(known)
                                if known else None)
            else:
                self.import_kw = None  # gap or meter reset
                self.load_kw = None
        self._import_sample = (now, imp, battery)

    def _stored_data(self) -> dict[str, Any]:
        return {
            "settings": self.settings,
            "sim": self.sim,
            "measured_power_kw": self.measured_power_kw,
            "charge_factor": self.charge_factor,
            "factor_rev": FACTOR_REV,
            "charger_phases": self.charger_phases,
            "car_paused_by_us": self.car_paused_by_us,
        }

    # -- steering (only when the active switch is on) -------------------------

    async def _steer(self, plan: pl.Plan, now: datetime) -> None:
        """Set the charger's mode and on/off. Never touches the current."""
        green = self.conf(CONF_GREEN_OPTION)
        manual = self.conf(CONF_MANUAL_OPTION)

        if self.car_paused_by_us and not self._plugged():
            # Unplugged: a pause belongs to the charging session that ended.
            self._clear_car_pause("auto losgekoppeld")
        if self.manual_on_at is not None and not self._plugged():
            self._end_manual("auto losgekoppeld")
        if (self.car_paused_by_us and plan.needed_kwh > 0
                and self.data_deadline is not None
                and (self.data_deadline - now).total_seconds() <= CAR_FINAL_RESTART_S):
            # Energy still needed: whatever the plan says, never leave the
            # car paused this close to the deadline. (Paused at the target
            # it may stay paused until unplugged: un-pausing would let it
            # charge past the target while the charger ignores "off".)
            await self._press_car_start(now)
        if plan.mode in (pl.MODE_PREVIEW, pl.MODE_IDLE, pl.MODE_SOLAR):
            # Not asking for a start here: a later start must not inherit
            # an old "wanted on since" and count as stuck right away.
            self._want_on_since = None
        if plan.mode == pl.MODE_PREVIEW:
            return
        if self.manual_on_at is not None:
            if plan.mode == pl.MODE_IDLE:
                self._end_manual("doel bereikt")  # and stop below
            else:
                # Switched on by hand: the person wants to charge now, not
                # at the planned quarters. Don't stop it and don't change
                # the mode (that would stop it as well).
                self._want_on_since = None
                if self.car_paused_by_us:
                    await self._press_car_start(now)
                return
        if plan.mode == pl.MODE_IDLE:
            # Target reached while plugged in: stop a manual charge that the
            # planner started, otherwise it would charge past the target.
            # Green mode is left alone (free solar is fine).
            if self._plugged() and self._mode_is(manual):
                await self._set_charging(False, now)
            return
        if plan.mode == pl.MODE_SOLAR:
            await self._set_mode(green, now)
            return
        if plan.mode == pl.MODE_SOLAR_TOPUP and not plan.charge_now(now):
            # Green before the first and after the last top-up quarter; in
            # between stay manual so the mode does not flip between quarters.
            if (not plan.slots or now < min(plan.slots)
                    or plan.next_start(now) is None):
                self._want_on_since = None
                await self._set_mode(green, now)
                return
        charge_now = plan.charge_now(now)
        await self._set_mode(manual, now, force=charge_now)
        await self._set_charging(charge_now, now)

    def _mode_is(self, option: str) -> bool:
        entity_id = self.conf(CONF_CHARGER_MODE)
        state = self.hass.states.get(entity_id) if entity_id else None
        return state is not None and state.state == option

    async def _set_mode(self, option: str, now: datetime | None = None,
                        force: bool = False) -> None:
        """Set the charger mode, but not more often than every MODE_HOLD_S.

        Every mode change starts or stops the charger, so a plan that
        wavers between sun and quarters must not drag the mode along.
        ``force`` is used when charging has to start now.
        """
        entity_id = self.conf(CONF_CHARGER_MODE)
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None or state.state == option:
            return
        if (not force and now is not None and self._last_mode_change is not None
                and (now - self._last_mode_change).total_seconds() < MODE_HOLD_S):
            return
        if now is not None:
            self._last_mode_change = now
        _LOGGER.info("Laadplanner: laadmodus %s -> %s", state.state, option)
        await self.hass.services.async_call(
            "select", "select_option", {"entity_id": entity_id, "option": option},
            blocking=True,
        )

    def _power_shows_charging(self) -> bool:
        if not _shows_charging(self._state(CONF_CHARGER_POWER)):
            return False
        return not self._power_contradicted()

    def _power_contradicted(self) -> bool:
        """The car and the P1 meter together say the charger power is stale.

        19-12: the car stopped at its 80 % target at 08:39, but Enphase kept
        reporting "charging" for over an hour, live (MQTT, fresh timestamps)
        10.6 kW alternating with a 1.6 kW cloud estimate. The planner kept
        sending stops. Only when both independent sources agree is the
        charger outvoted: the car reports a non-charging state with fresh
        data, and the load (P1 import without the home battery) is far
        below the charging power. With solar charging the car itself says
        "charging", so this never blocks that.
        """
        if self.load_kw is None or self.load_kw >= 0.6 * self._charge_power_kw():
            return False
        car = self._state(CONF_CAR_STATUS)
        if car is None or car.state in _BAD:
            return False
        if str(car.state).lower() in CAR_CHARGING_STATES:
            return False
        return self._car_data_newer_than(dt_util.utcnow() - timedelta(minutes=15), car)

    def _power_is_live(self, now: datetime) -> bool:
        """The charger power comes from the charger itself, not the cloud.

        With "MQTT readings" on (enphase_ev 5.8), the same power sensor
        carries the charger's own reading every ~30 s while charging
        (method ``charger_mqtt``). Without fresh MQTT data it falls back to
        the slow cloud estimate (~5 min), and then all cloud workarounds
        stay as they were.
        """
        state = self._state(CONF_CHARGER_POWER)
        if state is None or state.state in _BAD:
            return False
        if self._power_contradicted():
            return False
        if state.attributes.get("method") != "charger_mqtt":
            return False
        when = dt_util.parse_datetime(str(state.attributes.get("sampled_at_utc") or ""))
        if when is None:
            when = state.last_updated
        elif when.tzinfo is None:
            when = when.replace(tzinfo=dt_util.UTC)
        return (now - when).total_seconds() <= LIVE_POWER_MAX_AGE_S

    @callback
    def async_track_charger(self) -> CALLBACK_TYPE:
        """Recalculate as soon as the charger starts, stops or switches.

        The minute timer stays; this only reacts sooner when the charger's
        power crosses 1 kW or its switch changes. With live (MQTT) readings
        a start or stop is then confirmed within seconds. The coordinator's
        debouncer keeps it to one run per 10 seconds at most.
        """
        entities = [e for e in (self.conf(CONF_CHARGER_POWER), self.conf(CONF_CHARGER_SWITCH)) if e]
        if not entities:
            return lambda: None

        @callback
        def _changed(event: Event) -> None:
            old = event.data.get("old_state")
            new = event.data.get("new_state")
            if new is None:
                return
            if event.data.get("entity_id") == self.conf(CONF_CHARGER_POWER):
                if _shows_charging(old) == _shows_charging(new):
                    return
            elif old is not None and old.state == new.state:
                return
            self.hass.async_create_task(self.async_request_refresh())

        return async_track_state_change_event(self.hass, entities, _changed)

    def _car_says_charging(self) -> bool:
        """True if the car reports charging, with data newer than the start
        of the current stop (or our last command, or the plug-in): an old
        "in progress" from before the stop must not trigger more stops."""
        state = self._state(CONF_CAR_STATUS)
        if state is None or state.state in _BAD:
            return False
        if str(state.state).lower() not in CAR_CHARGING_STATES:
            return False
        moment = (self._stop_started_at if self._commanded is False
                  else self._commanded_at)
        if moment is None:
            plug = self._state(CONF_PLUG)
            if plug is None:
                return False
            moment = plug.last_changed
        return self._car_data_newer_than(moment, state)

    async def _set_charging(self, on: bool, now: datetime) -> None:
        """Switch the charger, robust against the slow Enphase cloud.

        The reported switch state can lag minutes behind. A start is not
        repeated while it may still be on its way; a stop is sent whenever
        anything suggests the car is charging (reported switch, charger
        power, car status or our own last command), and repeated a few
        times until that stops.
        """
        entity_id = self.conf(CONF_CHARGER_SWITCH)
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None or state.state in _BAD:
            return
        reported_on = state.state == STATE_ON
        since = ((now - self._commanded_at).total_seconds()
                 if self._commanded_at else None)

        if on:
            if self.car_paused_by_us:
                if self._charging_seen_since(self._last_start_press):
                    self._clear_car_pause("laadt weer")
                elif await self._press_car_start(now):
                    return  # car first; the charger follows next minute
            if self._want_on_since is None:
                self._want_on_since = now
            flowing = self._power_shows_charging() or self._car_says_charging_now(now)
            if reported_on or flowing:
                self._commanded = True
                self._off_sends = 0
                # P1 only quiets the stuck check; it must never stand in for
                # a start (a busy house would then keep the car off).
                if flowing or self._p1_shows_car(now):
                    self._clear_stuck("laadt")
                else:
                    await self._check_stuck_start(entity_id, now)
                return
            if self._commanded is True and since is not None and since < START_CONFIRM_S:
                return  # started recently; the cloud just hasn't caught up
            if self._last_switch and (now - self._last_switch).total_seconds() < MIN_SWITCH_INTERVAL_S:
                return
            await self._send(entity_id, True, now, reported_on)
            return

        self._want_on_since = None
        self._clear_stuck(None)
        await self._maybe_pause_car(now)
        busy = (reported_on or self._power_shows_charging()
                or self._car_says_charging() or self._commanded is True)
        if not busy:
            return
        if self._commanded is False:
            reason = self._new_stop_round_reason(state, reported_on, now)
            if reason:
                _LOGGER.info("Laadplanner: nieuwe stopronde (%s)", reason)
                warned = self._stop_warned
                self._commanded = None
                self._off_sends = 0
                self._off_sent_seen_on = True
                await self._send(entity_id, False, now, reported_on)
                if reason == STOP_REASON_STILL:
                    self._stop_warned = warned  # same session: warn only once
                return
            if reported_on and not self._off_sent_seen_on:
                # Our stop went out before the cloud knew about the session
                # and was ignored; now it does know: stop again right away.
                _LOGGER.info("Laadplanner: cloud meldt de paal nu pas aan; 'uit' opnieuw")
                self._off_sends = 0
                await self._send(entity_id, False, now, reported_on)
                return
            if self._off_sends >= STOP_MAX_RESENDS:
                if not self._stop_warned:
                    self._stop_warned = True
                    _LOGGER.warning(
                        "Laadplanner: laadpaal lijkt na %s keer 'uit' nog te laden; "
                        "ik stuur niet meer. Controleer de laadpaal.",
                        STOP_MAX_RESENDS,
                    )
                return
            if since is not None and since < STOP_RESEND_S:
                return
        await self._send(entity_id, False, now, reported_on)

    def _new_stop_round_reason(self, state: State, reported_on: bool,
                               now: datetime) -> str | None:
        """Why an earlier stop round no longer counts (None: it still does).

        23-11: after 5 ignored stops at 07:00 the planner went quiet for
        good, and let a new session (plugged in again at 07:39) charge past
        the target until 13:26. A new session gets a new round.
        """
        started = self._stop_started_at
        if started is None:
            return None
        plug = self._state(CONF_PLUG)
        if plug is not None and plug.state not in _BAD and plug.last_changed > started:
            return "auto opnieuw aangesloten"
        if self._off_sends < STOP_MAX_RESENDS:
            return None
        if reported_on and state.last_changed > started:
            return "laadpaal opnieuw gestart"
        if ((now - started).total_seconds() >= STOP_ROUND_RETRY_S
                and (self._power_shows_charging() or self._car_says_charging_now(now))):
            return STOP_REASON_STILL
        return None

    def _car_says_charging_now(self, now: datetime) -> bool:
        """The car reports charging, with data from the last 15 minutes."""
        state = self._state(CONF_CAR_STATUS)
        if state is None or state.state in _BAD:
            return False
        if str(state.state).lower() not in CAR_CHARGING_STATES:
            return False
        return self._car_data_newer_than(now - timedelta(minutes=15), state)

    def _p1_shows_car(self, now: datetime) -> bool:
        """House + car load (P1 without the home battery) looks like the car.

        Only used to keep quiet about a stuck start: the Enphase cloud can
        report 0 W while the car takes 12 kW (15-11). Never used to decide
        that a paused car charges again (a battery could fake that).
        """
        if self.load_kw is None:
            return False
        return self.load_kw >= 0.6 * self._charge_power_kw()

    def _clear_stuck(self, reason: str | None) -> None:
        if self._stuck_tries and reason:
            _LOGGER.info("Laadplanner: laden komt op gang (%s)", reason)
        if self._stuck_alerted and reason:
            self.hass.async_create_task(self.hass.services.async_call(
                "persistent_notification", "dismiss",
                {"notification_id": "laadplanner_alert"}, blocking=False))
        self._stuck_tries = 0
        self._last_stuck_try = None
        self._stuck_alerted = False

    async def _check_stuck_start(self, entity_id: str, now: datetime) -> None:
        """The switch reports 'on' but nothing flows: try again, then alert."""
        if self._want_on_since is None:
            return
        if (now - self._want_on_since).total_seconds() < START_STUCK_S:
            return
        if (self._last_stuck_try is not None
                and (now - self._last_stuck_try).total_seconds() < START_STUCK_RETRY_S):
            return
        car = self._state(CONF_CAR_STATUS)
        car_text = car.state if car is not None else "onbekend"
        if self._stuck_tries >= START_STUCK_TRIES:
            if not self._stuck_alerted:
                self._stuck_alerted = True
                _LOGGER.warning(
                    "Laadplanner: laadpaal staat aan maar de auto laadt niet (auto: %s). "
                    "Steek de stekker opnieuw in.", car_text)
                await self._alert(
                    "Auto laadt niet",
                    f"De laadpaal staat aan, maar er gaat geen stroom naar de auto "
                    f"(auto meldt: {car_text}). Steek de stekker opnieuw in.",
                )
            return
        self._stuck_tries += 1
        self._last_stuck_try = now
        _LOGGER.info("Laadplanner: paal 'aan' maar geen stroom (auto: %s); start opnieuw (poging %s)",
                     car_text, self._stuck_tries)
        entry = er.async_get(self.hass).async_get(entity_id)
        platform = entry.platform if entry else None
        if platform and self.hass.services.has_service(platform, "start_charging"):
            await self.hass.services.async_call(
                platform, "start_charging", {"entity_id": entity_id}, blocking=False)
        button = self._button_ready(CONF_CAR_START)
        if button is not None:
            await self.hass.services.async_call(
                "button", "press", {"entity_id": button}, blocking=False)
        await self._ask_fast_updates(entity_id)

    async def _alert(self, title: str, message: str) -> None:
        """Tell the user: a notification in HA, and on the phone if set."""
        await self.hass.services.async_call(
            "persistent_notification", "create",
            {"title": f"Laadplanner: {title}", "message": message,
             "notification_id": "laadplanner_alert"},
            blocking=False,
        )
        service = str(self.conf(CONF_NOTIFY) or "").strip()
        if service.startswith("notify."):
            service = service[len("notify."):]
        if service and self.hass.services.has_service("notify", service):
            await self.hass.services.async_call(
                "notify", service, {"title": f"Laadplanner: {title}", "message": message},
                blocking=False,
            )

    async def _send(self, entity_id: str, on: bool, now: datetime,
                    reported_on: bool = True) -> None:
        attempt = 0 if on else (self._off_sends + 1 if self._commanded is False else 1)
        self._last_switch = now
        _LOGGER.info("Laadplanner: laadpaal %s%s", "aan" if on else "uit",
                     f" (poging {attempt})" if attempt > 1 else "")
        await self.hass.services.async_call(
            "switch", "turn_on" if on else "turn_off", {"entity_id": entity_id},
            blocking=True,
        )
        # Only remember the command once it was accepted.
        self._commanded = on
        self._commanded_at = now
        if on:
            self._want_on_since = now
        self._off_sends = attempt
        if on or attempt == 1:
            self._stop_warned = False
        if attempt == 1:
            self._stop_started_at = now
            self._import_kw_at_stop = self.import_kw
            self._load_kw_at_stop = self.load_kw
            self._pause_presses = 0
        if not on:
            self._off_sent_seen_on = reported_on
        await self._ask_fast_updates(entity_id)

    async def _ask_fast_updates(self, entity_id: str) -> None:
        """Ask the Enphase integration for faster cloud updates for a while,
        so the charger's real state shows up sooner after a command."""
        entry = er.async_get(self.hass).async_get(entity_id)
        platform = entry.platform if entry else None
        if not platform or not self.hass.services.has_service(platform, "start_live_stream"):
            return
        try:
            await self.hass.services.async_call(
                platform, "start_live_stream", {"entity_id": entity_id}, blocking=False,
            )
        except Exception as err:  # noqa: BLE001 - best effort only
            _LOGGER.debug("Laadplanner: live stream aanvragen mislukt: %s", err)

    # -- FordPass fallback ------------------------------------------------------

    def _p1_shows_charging_continues(self) -> bool:
        """The P1 meter says the car kept charging after our stop.

        Before the stop the load (import without the home battery) included
        the car; if it has not dropped by at least half the charging power
        since, the car still charges. Independent of both clouds. Not
        usable when the car ran on solar.
        """
        before, now_kw = self._load_kw_at_stop, self.load_kw
        if before is None or now_kw is None:
            return False
        car_kw = self._charge_power_kw()
        if before < 0.6 * car_kw:
            return False  # the car was not visibly on the grid before
        return before - now_kw < 0.5 * car_kw

    def _p1_import_shows_charging_continues(self) -> bool:
        """Same, on raw import (battery unknown): only used with a second signal."""
        before, now_kw = self._import_kw_at_stop, self.import_kw
        if before is None or now_kw is None:
            return False
        car_kw = self._charge_power_kw()
        if before < 0.6 * car_kw:
            return False
        return before - now_kw < 0.5 * car_kw

    def _charging_seen_since(self, moment: datetime | None) -> bool:
        """Proof that the car charges again, newer than ``moment``.

        Only the charger's own power or a fresh FordPass "in progress":
        never the P1 meter, because a home battery charging from the grid
        could look like the car and the pause would wrongly be cleared.
        """
        if self._power_shows_charging():
            return True
        car = self._state(CONF_CAR_STATUS)
        return (moment is not None and car is not None and car.state not in _BAD
                and str(car.state).lower() in CAR_CHARGING_STATES
                and self._car_data_newer_than(moment, car))

    def _button_ready(self, key: str) -> str | None:
        entity_id = self.conf(key)
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None or state.state == STATE_UNAVAILABLE:
            return None
        return entity_id

    async def _maybe_pause_car(self, now: datetime) -> None:
        """Pause the car via FordPass when the charger ignores our stop."""
        if self._commanded is not False or self._stop_started_at is None:
            return
        if (now - self._stop_started_at).total_seconds() < CAR_PAUSE_AFTER_S:
            return
        if self._pause_presses >= CAR_PAUSE_MAX_PRESSES:
            return
        if (self._last_pause_press is not None
                and (now - self._last_pause_press).total_seconds() < CAR_PAUSE_REPEAT_S):
            return
        if self._power_is_live(now) and self._power_shows_charging():
            # the charger's own live reading (MQTT), not the lagging cloud
            proof = True
        elif self._battery_kw() is not None:
            # battery known: corrected P1 is a signal of its own
            proof = self._car_says_charging() or self._p1_shows_charging_continues()
        else:
            # battery unknown: a battery charging from the grid could look
            # like the car, so raw P1 only counts together with FordPass
            proof = (self._car_says_charging()
                     and self._p1_import_shows_charging_continues())
        if not proof:
            return
        entity_id = self._button_ready(CONF_CAR_PAUSE)
        if entity_id is None:
            return  # no FordPass buttons: rely on the charger only
        _LOGGER.info("Laadplanner: paal negeert 'uit'; auto via FordPass gepauzeerd")
        # Remember first, so the restart is guaranteed even if HA restarts.
        self.car_paused_by_us = True
        self._car_paused_at = now
        self._pause_presses += 1
        self._last_pause_press = now
        self._start_presses = 0
        self._start_warned = False
        self._last_start_press = None
        await self.async_save()
        await self.hass.services.async_call(
            "button", "press", {"entity_id": entity_id}, blocking=False,
        )

    async def _press_car_start(self, now: datetime, force: bool = False) -> bool:
        """Press the car's start button, at most every few minutes.

        Returns True if it was pressed now.
        """
        if not self.car_paused_by_us:
            return False
        retry = (CAR_START_SLOW_RETRY_S if self._start_presses >= CAR_START_WARN_AFTER
                 else CAR_START_RETRY_S)
        if (not force and self._last_start_press is not None
                and (now - self._last_start_press).total_seconds() < retry):
            return False
        entity_id = self._button_ready(CONF_CAR_START)
        if entity_id is None:
            if not self._start_warned:
                self._start_warned = True
                _LOGGER.warning(
                    "Laadplanner: auto staat door mij op pauze, maar de startknop van "
                    "FordPass is niet beschikbaar. Start het laden via de auto of de app."
                )
            return False
        self._last_start_press = now
        self._start_presses += 1
        _LOGGER.info("Laadplanner: auto via FordPass weer gestart (poging %s)",
                     self._start_presses)
        if self._start_presses >= CAR_START_WARN_AFTER and not self._start_warned:
            self._start_warned = True
            _LOGGER.warning(
                "Laadplanner: auto na %s keer starten via FordPass nog niet aan het "
                "laden. Controleer de auto.", self._start_presses,
            )
        await self.hass.services.async_call(
            "button", "press", {"entity_id": entity_id}, blocking=False,
        )
        return True

    def _clear_car_pause(self, reason: str) -> None:
        if not self.car_paused_by_us:
            return
        _LOGGER.info("Laadplanner: pauze van de auto opgeheven (%s)", reason)
        self.car_paused_by_us = False
        self._car_paused_at = None
        self._start_presses = 0
        self._start_warned = False
        self._schedule_save()
