"""Integration test in a real HA core (pytest-homeassistant-custom-component)."""

from datetime import timedelta

import pytest

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.laadplanner.const import DEFAULTS


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture(autouse=True)
def evening(freezer):
    """Run every test at the same evening hour (test tz: US/Pacific).

    Several tests assume "now" is before the night window; at the real
    clock they failed during the Pacific night (09:00-16:00 in NL).
    """
    freezer.move_to("2026-11-20T04:00:00+00:00")  # 19-11 20:00 Pacific
    yield


def _states(hass: HomeAssistant, soc: str = "40") -> None:
    now = dt_util.now().replace(minute=0, second=0, microsecond=0)
    raw = [{"start": (now + timedelta(minutes=15 * i)).isoformat(),
            "end": (now + timedelta(minutes=15 * (i + 1))).isoformat(),
            "value": 0.12 if i % 7 == 0 else 0.30} for i in range(96)]
    hass.states.async_set("sensor.fordpass_jouw_vin_soc", soc)
    hass.states.async_set("binary_sensor.iq_ev_charger_1219_ingeplugd", "on")
    hass.states.async_set("sensor.nordpool_kwh_nl_eur_3_10_021", "0.3",
                          {"raw_today": raw, "raw_tomorrow": []})
    hass.states.async_set("sensor.energy_production_today_remaining_2", "2")
    hass.states.async_set("sensor.energy_production_tomorrow_2", "8")
    hass.states.async_set("sensor.meterkast_p1_meter_hw_energie_import", "1000.0")
    hass.states.async_set("sensor.meterkast_p1_meter_hw_energie_export", "500.0")
    hass.states.async_set("select.iq_ev_charger_1219_laadmodus", "Handmatig",
                          {"options": ["Handmatig", "Gepland", "Groen"]})
    hass.states.async_set("switch.iq_ev_charger_1219", "off")
    hass.states.async_set("sensor.iq_ev_charger_1219_vermogen", "0",
                          {"unit_of_measurement": "W"})


async def _setup(hass: HomeAssistant):
    _states(hass)
    result = await hass.config_entries.flow.async_init(
        "laadplanner", context={"source": config_entries.SOURCE_USER})
    assert result["type"] == "form"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], dict(DEFAULTS))
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    return hass.config_entries.async_entries("laadplanner")[0]


async def test_setup_creates_entities_in_shadow_mode(hass: HomeAssistant) -> None:
    await _setup(hass)
    ids = {s.entity_id for s in hass.states.async_all() if "laadplanner" in s.entity_id}
    for expected in ("sensor.laadplanner_plan", "sensor.laadplanner_resterende_vraag",
                     "select.laadplanner_strategie", "switch.laadplanner_sturing_actief",
                     "time.laadplanner_deadline", "time.laadplanner_laden_vanaf", "number.laadplanner_doel_soc"):
        assert expected in ids, ids
    plan = hass.states.get("sensor.laadplanner_plan")
    assert plan.state in ("kwartieren", "zon_aanvullen")
    assert plan.attributes["kwartieren"]
    assert float(hass.states.get("sensor.laadplanner_resterende_vraag").state) > 30
    assert hass.states.get("switch.laadplanner_sturing_actief").state == "off"


async def test_shadow_mode_never_touches_charger(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    calls = async_mock_service(hass, "switch", "turn_on")
    calls += async_mock_service(hass, "switch", "turn_off")
    await coordinator_set(entry, "strategy", "direct")
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert calls == []


async def test_active_direct_switches_charger_on(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    calls = async_mock_service(hass, "switch", "turn_on")
    coordinator = entry.runtime_data
    await coordinator.async_set("strategy", "direct")
    await coordinator.async_set("active", True)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert [c.data["entity_id"] for c in calls] == ["switch.iq_ev_charger_1219"]


async def test_simulation_counts_costs(hass: HomeAssistant, freezer) -> None:
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    await coordinator.async_set("fixed_import", 0.30)
    hass.states.async_set("sensor.meterkast_p1_meter_hw_energie_import", "1001.0")
    freezer.tick(timedelta(minutes=15))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    fixed = float(hass.states.get("sensor.laadplanner_kosten_vast_vandaag").state)
    dyn = hass.states.get("sensor.laadplanner_kosten_dynamisch_vandaag").state
    assert abs(fixed - 0.30) < 1e-6
    assert float(dyn) in (0.12, 0.30)


async def coordinator_set(entry, key, value):
    await entry.runtime_data.async_set(key, value)


async def test_current_is_never_changed(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    calls = async_mock_service(hass, "number", "set_value")
    async_mock_service(hass, "switch", "turn_on")
    await entry.runtime_data.async_set("strategy", "direct")
    await entry.runtime_data.async_set("active", True)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert calls == []


async def test_unplugged_active_shows_preview_and_never_steers(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    hass.states.async_set("binary_sensor.iq_ev_charger_1219_ingeplugd", "off")
    on = async_mock_service(hass, "switch", "turn_on")
    off = async_mock_service(hass, "switch", "turn_off")
    sel = async_mock_service(hass, "select", "select_option")
    await entry.runtime_data.async_set("active", True)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    plan = hass.states.get("sensor.laadplanner_plan")
    assert plan.state == "voorlopig"
    assert plan.attributes["kwartieren"]
    assert on == [] and off == [] and sel == []


async def test_target_reached_stops_manual_charge(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    off = async_mock_service(hass, "switch", "turn_off")
    hass.states.async_set("switch.iq_ev_charger_1219", "on")
    hass.states.async_set("sensor.fordpass_jouw_vin_soc", "85")
    await entry.runtime_data.async_set("active", True)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.laadplanner_plan").state == "geen"
    assert [c.data["entity_id"] for c in off] == ["switch.iq_ev_charger_1219"]


async def test_target_reached_leaves_green_mode_alone(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    off = async_mock_service(hass, "switch", "turn_off")
    hass.states.async_set("select.iq_ev_charger_1219_laadmodus", "Groen",
                          {"options": ["Handmatig", "Gepland", "Groen"]})
    hass.states.async_set("switch.iq_ev_charger_1219", "on")
    hass.states.async_set("sensor.fordpass_jouw_vin_soc", "85")
    await entry.runtime_data.async_set("active", True)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert off == []


async def test_failing_charger_keeps_plan_available(hass: HomeAssistant) -> None:
    entry = await _setup(hass)

    async def broken(call):
        raise HomeAssistantError("laadpaal offline")

    hass.services.async_register("switch", "turn_on", broken)
    await entry.runtime_data.async_set("strategy", "direct")
    await entry.runtime_data.async_set("active", True)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert entry.runtime_data.last_update_success
    assert hass.states.get("sensor.laadplanner_plan").state == "direct"


async def test_simulation_is_saved_while_running(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    store = coordinator._store  # noqa: SLF001
    calls = []
    original = store.async_delay_save
    store.async_delay_save = lambda func, delay=0: calls.append(delay) or original(func, delay)
    for value in ("1001.0", "1002.0", "1003.0"):
        hass.states.async_set("sensor.meterkast_p1_meter_hw_energie_import", value)
        await coordinator.async_refresh()
    # scheduled once, not pushed back on every update
    assert len(calls) <= 1


async def test_optional_power_entity_can_be_cleared(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    data = {k: v for k, v in DEFAULTS.items() if k != "charger_power_entity"}
    result = await hass.config_entries.options.async_configure(result["flow_id"], data)
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    entry = hass.config_entries.async_entries("laadplanner")[0]
    assert not entry.runtime_data.conf("charger_power_entity")


async def test_car_own_limit_stops_planning(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    off = async_mock_service(hass, "switch", "turn_off")
    hass.states.async_set("switch.iq_ev_charger_1219", "on")
    hass.states.async_set("sensor.fordpass_jouw_vin_soc", "70")
    hass.states.async_set("sensor.fordpass_jouw_vin_elvehcharging", "COMPLETED")
    # FordPass refreshed after the car was plugged in
    hass.states.async_set("sensor.fordpass_jouw_vin_lastrefresh",
                          (dt_util.utcnow() + timedelta(seconds=1)).isoformat())
    await entry.runtime_data.async_set("active", True)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.laadplanner_plan").state == "geen"
    assert float(hass.states.get("sensor.laadplanner_resterende_vraag").state) == 0
    assert [c.data["entity_id"] for c in off] == ["switch.iq_ev_charger_1219"]


async def test_car_charging_status_keeps_planning(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    hass.states.async_set("sensor.fordpass_jouw_vin_elvehcharging", "IN_PROGRESS")
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.laadplanner_plan").state in ("kwartieren", "zon_aanvullen")


async def test_cost_sensors_update_once_per_quarter(hass: HomeAssistant, freezer) -> None:
    freezer.move_to("2026-11-12 18:01:00+01:00")
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    await coordinator.async_set("fixed_import", 0.30)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    before = hass.states.get("sensor.laadplanner_kosten_vast_vandaag").state
    hass.states.async_set("sensor.meterkast_p1_meter_hw_energie_import", "1001.0")
    freezer.tick(timedelta(minutes=1))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    # counted, but not shown yet: no extra database row this minute
    assert abs(coordinator.sim["fixed_day"] - 0.30) < 1e-6
    assert hass.states.get("sensor.laadplanner_kosten_vast_vandaag").state == before
    freezer.move_to("2026-11-12 18:15:00+01:00")
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert float(hass.states.get("sensor.laadplanner_kosten_vast_vandaag").state) == 0.30


async def test_steering_failure_warns_once(hass: HomeAssistant, caplog) -> None:
    entry = await _setup(hass)

    async def broken(call):
        raise HomeAssistantError("laadpaal offline")

    hass.services.async_register("switch", "turn_on", broken)
    coordinator = entry.runtime_data
    await coordinator.async_set("strategy", "direct")
    await coordinator.async_set("active", True)
    caplog.clear()
    for _ in range(3):
        coordinator._last_switch = None  # noqa: SLF001
        await coordinator.async_refresh()
    warnings = [r for r in caplog.records
                if r.levelname == "WARNING" and "sturen mislukt" in r.getMessage()]
    assert len(warnings) == 1


async def test_stale_completed_from_last_session_is_ignored(hass: HomeAssistant) -> None:
    # Yesterday's "COMPLETED", FordPass not refreshed since plugging in at 50%
    entry = await _setup(hass)
    hass.states.async_set("sensor.fordpass_jouw_vin_elvehcharging", "COMPLETED")
    hass.states.async_set("sensor.fordpass_jouw_vin_lastrefresh",
                          (dt_util.utcnow() - timedelta(hours=5)).isoformat())
    hass.states.async_set("binary_sensor.iq_ev_charger_1219_ingeplugd", "off")
    hass.states.async_set("binary_sensor.iq_ev_charger_1219_ingeplugd", "on")
    hass.states.async_set("sensor.fordpass_jouw_vin_soc", "50")
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.laadplanner_plan").state in ("kwartieren", "zon_aanvullen")
    assert float(hass.states.get("sensor.laadplanner_resterende_vraag").state) > 0


async def test_completed_without_refresh_time_is_ignored(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    hass.states.async_set("sensor.fordpass_jouw_vin_elvehcharging", "COMPLETED")
    hass.states.async_set("sensor.fordpass_jouw_vin_lastrefresh", "unavailable")
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.laadplanner_plan").state != "geen"


def _current(hass: HomeAssistant, amps: str, phases: str = "Three Phase") -> None:
    hass.states.async_set("number.auto_iq_ev_charger_1219_standaard_laadniveau", amps,
                          {"unit_of_measurement": "A"})
    hass.states.async_set("sensor.iq_ev_charger_1219_elektrische_fase", phases)


async def test_plan_uses_set_current(hass: HomeAssistant, freezer) -> None:
    _current(hass, "16.0")
    freezer.tick(timedelta(minutes=5))
    entry = await _setup(hass)
    plan = hass.states.get("sensor.laadplanner_plan")
    # 16 A x 230 V x 3 = 11.04 kW, of which the car takes 90% until learned
    assert plan.attributes["laadvermogen_kw"] == 9.9
    assert plan.attributes["laadstroom_a"] == 16.0
    assert plan.attributes["fasen"] == 3

    _current(hass, "6.0")
    freezer.tick(timedelta(minutes=3))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    plan6 = hass.states.get("sensor.laadplanner_plan")
    assert plan6.attributes["laadvermogen_kw"] == 3.7  # 6 x 230 x 3 x 0.9
    assert plan6.attributes["kwartieren_nodig"] > plan.attributes["kwartieren_nodig"]


async def test_brief_current_change_is_ignored(hass: HomeAssistant, freezer) -> None:
    _current(hass, "16.0")
    freezer.tick(timedelta(minutes=5))
    entry = await _setup(hass)
    _current(hass, "6.0")  # a few seconds at 6 A, as seen in practice
    freezer.tick(timedelta(seconds=10))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.laadplanner_plan").attributes["laadstroom_a"] == 16.0


async def test_single_phase(hass: HomeAssistant, freezer) -> None:
    _current(hass, "16.0", "Single Phase")
    freezer.tick(timedelta(minutes=5))
    await _setup(hass)
    plan = hass.states.get("sensor.laadplanner_plan")
    assert plan.attributes["fasen"] == 1
    assert plan.attributes["laadvermogen_kw"] == 3.3  # 16 x 230 x 0.9


async def test_learns_share_the_car_takes(hass: HomeAssistant, freezer) -> None:
    _current(hass, "16.0")
    freezer.tick(timedelta(minutes=10))
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    freezer.tick(timedelta(minutes=1))
    hass.states.async_set("sensor.iq_ev_charger_1219_vermogen", "9936",
                          {"unit_of_measurement": "W"})
    await coordinator.async_refresh()
    assert abs(coordinator.charge_factor - 9.936 / 11.04) < 1e-6
    # at another current the same share is used
    _current(hass, "10.0")
    freezer.tick(timedelta(minutes=3))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    expected = round(10 * 230 * 3 / 1000 * 9.936 / 11.04, 1)
    assert hass.states.get("sensor.laadplanner_plan").attributes["laadvermogen_kw"] == expected


async def test_fordpass_defaults_follow_configured_soc(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "soc_entity": "sensor.fordpass_abc123_soc"})
    await hass.async_block_till_done()
    entry = hass.config_entries.async_entries("laadplanner")[0]
    data = {k: v for k, v in entry.data.items()
            if k not in ("car_charge_status_entity", "car_last_refresh_entity")}
    hass.config_entries.async_update_entry(entry, data=data)
    coordinator = entry.runtime_data
    assert coordinator.conf("car_charge_status_entity") == "sensor.fordpass_abc123_elvehcharging"
    assert coordinator.conf("car_last_refresh_entity") == "sensor.fordpass_abc123_lastrefresh"


async def _active(hass, entry, strategy="direct"):
    coordinator = entry.runtime_data
    await coordinator.async_set("strategy", strategy)
    await coordinator.async_set("active", True)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    return coordinator


async def test_start_not_repeated_while_cloud_lags(hass: HomeAssistant, freezer) -> None:
    """The Enphase switch stays 'off' for minutes after a start (seen 15-11)."""
    entry = await _setup(hass)
    on = async_mock_service(hass, "switch", "turn_on")
    coordinator = await _active(hass, entry)
    assert len(on) == 1
    for _ in range(3):  # 3 x 1 min: switch still reported off
        freezer.tick(timedelta(minutes=1))
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert len(on) == 1
    freezer.tick(timedelta(minutes=3))  # > 5 min and still nothing: try again
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(on) == 2


async def test_stop_sent_although_switch_still_reports_off(hass: HomeAssistant, freezer) -> None:
    """Right after a start the reported switch is still 'off': stop anyway."""
    entry = await _setup(hass)
    async_mock_service(hass, "switch", "turn_on")
    off = async_mock_service(hass, "switch", "turn_off")
    coordinator = await _active(hass, entry)
    freezer.tick(timedelta(seconds=30))  # well within the 120 s flap guard
    await coordinator.async_set("strategy", "kwartieren")
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.laadplanner_plan").attributes["nu_laden"] is False
    assert len(off) == 1


async def test_stop_repeated_while_car_still_charges(hass: HomeAssistant, freezer) -> None:
    entry = await _setup(hass)
    off = async_mock_service(hass, "switch", "turn_off")
    hass.states.async_set("switch.iq_ev_charger_1219", "on")
    coordinator = await _active(hass, entry, "kwartieren")
    assert hass.states.get("sensor.laadplanner_plan").attributes["nu_laden"] is False
    assert len(off) == 1
    hass.states.async_set("switch.iq_ev_charger_1219", "off")  # cloud says off ...
    freezer.tick(timedelta(minutes=1))
    hass.states.async_set("sensor.fordpass_jouw_vin_elvehcharging", "IN_PROGRESS")  # ... car disagrees
    hass.states.async_set("sensor.fordpass_jouw_vin_lastrefresh",  # with data from after the stop
                          dt_util.utcnow().isoformat())
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(off) == 1  # not every minute
    for _ in range(20):
        freezer.tick(timedelta(minutes=2, seconds=1))
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert len(off) == 5  # capped
    # once nothing shows charging any more, nothing is sent
    hass.states.async_set("sensor.fordpass_jouw_vin_elvehcharging", "NOT_READY")
    freezer.tick(timedelta(minutes=10))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(off) == 5


async def test_quiet_charger_gets_no_stop(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    off = async_mock_service(hass, "switch", "turn_off")
    await _active(hass, entry, "kwartieren")
    assert off == []


async def test_no_learning_in_green_mode(hass: HomeAssistant, freezer) -> None:
    _current(hass, "16.0")
    freezer.tick(timedelta(minutes=10))
    entry = await _setup(hass)
    hass.states.async_set("select.iq_ev_charger_1219_laadmodus", "Groen",
                          {"options": ["Handmatig", "Gepland", "Groen"]})
    freezer.tick(timedelta(minutes=1))
    hass.states.async_set("sensor.iq_ev_charger_1219_vermogen", "3600",
                          {"unit_of_measurement": "W"})
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.charge_factor is None


async def test_stale_car_charging_status_sends_no_extra_stops(hass: HomeAssistant, freezer) -> None:
    """An old 'in progress' from before the stop must not use up the retries."""
    entry = await _setup(hass)
    hass.states.async_set("sensor.fordpass_jouw_vin_elvehcharging", "IN_PROGRESS")
    hass.states.async_set("sensor.fordpass_jouw_vin_lastrefresh",
                          (dt_util.utcnow() - timedelta(hours=3)).isoformat())
    off = async_mock_service(hass, "switch", "turn_off")
    hass.states.async_set("switch.iq_ev_charger_1219", "on")
    coordinator = await _active(hass, entry, "kwartieren")
    assert len(off) == 1
    hass.states.async_set("switch.iq_ev_charger_1219", "off")
    for _ in range(10):
        freezer.tick(timedelta(minutes=2, seconds=1))
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert len(off) == 1


async def test_warns_once_when_charger_keeps_charging(hass: HomeAssistant, freezer, caplog) -> None:
    entry = await _setup(hass)
    off = async_mock_service(hass, "switch", "turn_off")
    hass.states.async_set("switch.iq_ev_charger_1219", "on")  # stays on: charger ignores us
    coordinator = await _active(hass, entry, "kwartieren")
    caplog.clear()
    for _ in range(12):
        freezer.tick(timedelta(minutes=2, seconds=1))
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert len(off) == 5
    warnings = [r for r in caplog.records
                if r.levelname == "WARNING" and "nog te laden" in r.getMessage()]
    assert len(warnings) == 1


async def test_stop_resent_when_cloud_catches_up(hass: HomeAssistant, freezer) -> None:
    """15-11 19:56: 'off' sent while the cloud still said 'off' was ignored.
    As soon as the cloud reports the charger on, stop again at once."""
    entry = await _setup(hass)
    async_mock_service(hass, "switch", "turn_on")
    off = async_mock_service(hass, "switch", "turn_off")
    coordinator = await _active(hass, entry)          # start, cloud says off
    freezer.tick(timedelta(minutes=2))
    await coordinator.async_set("strategy", "kwartieren")
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(off) == 1                               # sent too early
    freezer.tick(timedelta(seconds=30))                # within the resend wait
    hass.states.async_set("switch.iq_ev_charger_1219", "on")  # cloud catches up
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(off) == 2                               # immediately again


async def test_live_stream_requested_after_command(hass: HomeAssistant) -> None:
    from homeassistant.helpers import entity_registry as er
    reg = er.async_get(hass)
    made = reg.async_get_or_create("switch", "enphase_ev", "iq1219",
                                   suggested_object_id="iq_ev_charger_1219")
    assert made.entity_id == "switch.iq_ev_charger_1219"
    entry = await _setup(hass)
    async_mock_service(hass, "switch", "turn_on")
    live = async_mock_service(hass, "enphase_ev", "start_live_stream")
    await _active(hass, entry)
    await hass.async_block_till_done()
    assert [c.data["entity_id"] for c in live] == ["switch.iq_ev_charger_1219"]


# --- FordPass fallback (scenario of 15-11: the charger ignores "off") -------

PAUSE = "button.fordpass_jouw_vin_evpause"
START = "button.fordpass_jouw_vin_evstart"
IMPORT = "sensor.meterkast_p1_meter_hw_energie_import"
BATTERY = "sensor.energy_battery_batterij_ontladen_batterij_laden_net_power"


async def _charging_ignored_stop(hass, freezer, entry, import_kwh_per_min=0.18):
    """Car charges ~10.8 kW, planner stops, charger keeps going."""
    hass.states.async_set(PAUSE, "unknown")
    hass.states.async_set(START, "unknown")
    hass.states.async_set(BATTERY, "0", {"unit_of_measurement": "W"})  # battery idle
    hass.states.async_set("switch.iq_ev_charger_1219", "on")
    async_mock_service(hass, "switch", "turn_off")
    async_mock_service(hass, "switch", "turn_on")
    press = async_mock_service(hass, "button", "press")
    level = 1000.0
    freezer.tick(timedelta(minutes=1))
    level += import_kwh_per_min
    hass.states.async_set(IMPORT, f"{level:.3f}")
    coordinator = await _active(hass, entry, "kwartieren")  # stop goes out now
    hass.states.async_set("switch.iq_ev_charger_1219", "off")  # cloud lies
    return coordinator, press, level


async def test_car_paused_when_p1_shows_charger_ignores_stop(hass: HomeAssistant, freezer) -> None:
    entry = await _setup(hass)
    coordinator, press, level = await _charging_ignored_stop(hass, freezer, entry)
    for minute in range(4):
        freezer.tick(timedelta(minutes=1))
        level += 0.18  # still ~10.8 kW from the grid
        hass.states.async_set(IMPORT, f"{level:.3f}")
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert [c.data["entity_id"] for c in press] == [PAUSE]
    assert coordinator.car_paused_by_us


async def test_no_pause_when_p1_shows_charging_stopped(hass: HomeAssistant, freezer) -> None:
    entry = await _setup(hass)
    coordinator, press, level = await _charging_ignored_stop(hass, freezer, entry)
    for _ in range(6):
        freezer.tick(timedelta(minutes=1))
        level += 0.008  # back to ~0.5 kW house load
        hass.states.async_set(IMPORT, f"{level:.3f}")
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert press == []
    assert not coordinator.car_paused_by_us


async def test_no_pause_without_fordpass_buttons(hass: HomeAssistant, freezer) -> None:
    entry = await _setup(hass)
    coordinator, press, level = await _charging_ignored_stop(hass, freezer, entry)
    hass.states.async_set(PAUSE, "unavailable")
    for _ in range(4):
        freezer.tick(timedelta(minutes=1))
        level += 0.18
        hass.states.async_set(IMPORT, f"{level:.3f}")
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert press == []


async def _paused(hass, freezer):
    entry = await _setup(hass)
    coordinator, press, level = await _charging_ignored_stop(hass, freezer, entry)
    for _ in range(4):
        freezer.tick(timedelta(minutes=1))
        level += 0.18
        hass.states.async_set(IMPORT, f"{level:.3f}")
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert coordinator.car_paused_by_us
    # paused: grid import drops
    freezer.tick(timedelta(minutes=1))
    level += 0.008
    hass.states.async_set(IMPORT, f"{level:.3f}")
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    press.clear()
    return entry, coordinator, press, level


async def test_paused_car_restarted_first_and_repeated_until_charging(hass: HomeAssistant, freezer) -> None:
    entry, coordinator, press, level = await _paused(hass, freezer)
    on = async_mock_service(hass, "switch", "turn_on")
    await coordinator.async_set("strategy", "direct")  # charging wanted again
    await hass.async_block_till_done()
    assert [c.data["entity_id"] for c in press] == [START]
    assert on == []  # car first, charger next minute
    freezer.tick(timedelta(minutes=1))
    level += 0.008
    hass.states.async_set(IMPORT, f"{level:.3f}")
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(on) == 1
    # still not charging after 3 minutes: start pressed again
    for _ in range(3):
        freezer.tick(timedelta(minutes=1))
        level += 0.008
        hass.states.async_set(IMPORT, f"{level:.3f}")
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert [c.data["entity_id"] for c in press] == [START, START]
    # charging visible on the charger's own power: pause cleared
    freezer.tick(timedelta(minutes=1))
    hass.states.async_set("sensor.iq_ev_charger_1219_vermogen", "10800",
                          {"unit_of_measurement": "W"})
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert not coordinator.car_paused_by_us


async def test_paused_car_restarted_before_deadline(hass: HomeAssistant, freezer) -> None:
    entry, coordinator, press, level = await _paused(hass, freezer)
    deadline = coordinator.data_deadline
    freezer.move_to(deadline - timedelta(minutes=80))
    hass.states.async_set(IMPORT, f"{level:.3f}")
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert START in [c.data["entity_id"] for c in press]


async def test_steering_off_unpauses_car(hass: HomeAssistant, freezer) -> None:
    entry, coordinator, press, level = await _paused(hass, freezer)
    await coordinator.async_set("active", False)
    await hass.async_block_till_done()
    assert [c.data["entity_id"] for c in press] == [START]
    assert not coordinator.car_paused_by_us


async def test_pause_survives_restart(hass: HomeAssistant, freezer) -> None:
    entry, coordinator, press, level = await _paused(hass, freezer)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    entry = hass.config_entries.async_entries("laadplanner")[0]
    assert entry.runtime_data.car_paused_by_us


async def test_safety_limit_lowers_planned_current(hass: HomeAssistant, freezer) -> None:
    hass.states.async_set("number.auto_iq_ev_charger_1219_standaard_laadniveau", "16.0")
    hass.states.async_set("sensor.iq_ev_charger_1219_elektrische_fase", "Three Phase")
    hass.states.async_set("sensor.iq_ev_charger_1219_ampere_instellen", "6",
                          {"safe_limit_active": True})
    freezer.tick(timedelta(minutes=5))
    await _setup(hass)
    plan = hass.states.get("sensor.laadplanner_plan")
    assert plan.attributes["laadstroom_a"] == 6.0



async def test_battery_charging_from_grid_is_not_taken_for_the_car(hass: HomeAssistant, freezer) -> None:
    """Review #11: the home battery charging at 7.5 kW must not look like the car."""
    entry = await _setup(hass)
    coordinator, press, level = await _charging_ignored_stop(hass, freezer, entry)
    hass.states.async_set(BATTERY, "-7474", {"unit_of_measurement": "W"})
    for _ in range(4):
        freezer.tick(timedelta(minutes=1))
        level += 0.133  # 8 kW import: battery 7.5 + house 0.5, car stopped
        hass.states.async_set(IMPORT, f"{level:.3f}")
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert press == []


async def test_battery_unknown_needs_fordpass_as_well(hass: HomeAssistant, freezer) -> None:
    entry = await _setup(hass)
    coordinator, press, level = await _charging_ignored_stop(hass, freezer, entry)
    hass.states.async_remove(BATTERY)
    for _ in range(4):  # P1 alone: not enough
        freezer.tick(timedelta(minutes=1))
        level += 0.18
        hass.states.async_set(IMPORT, f"{level:.3f}")
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert press == []
    # FordPass, refreshed after the stop, confirms: now pause
    hass.states.async_set("sensor.fordpass_jouw_vin_elvehcharging", "IN_PROGRESS")
    hass.states.async_set("sensor.fordpass_jouw_vin_lastrefresh", dt_util.utcnow().isoformat())
    freezer.tick(timedelta(minutes=1))
    level += 0.18
    hass.states.async_set(IMPORT, f"{level:.3f}")
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert [c.data["entity_id"] for c in press] == [PAUSE]


async def test_restart_not_confirmed_by_p1(hass: HomeAssistant, freezer) -> None:
    """Review #11: high import (battery) must not clear the car's pause."""
    entry, coordinator, press, level = await _paused(hass, freezer)
    async_mock_service(hass, "switch", "turn_on")
    await coordinator.async_set("strategy", "direct")
    await hass.async_block_till_done()
    hass.states.async_set(BATTERY, "-7474", {"unit_of_measurement": "W"})
    for _ in range(3):
        freezer.tick(timedelta(minutes=1))
        level += 0.133
        hass.states.async_set(IMPORT, f"{level:.3f}")
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert coordinator.car_paused_by_us
    # the charger's own power does confirm it
    hass.states.async_set("sensor.iq_ev_charger_1219_vermogen", "10800",
                          {"unit_of_measurement": "W"})
    freezer.tick(timedelta(minutes=1))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert not coordinator.car_paused_by_us


async def test_pause_at_target_is_not_undone_before_deadline(hass: HomeAssistant, freezer) -> None:
    """Review #11: un-pausing at the target would charge past it."""
    entry, coordinator, press, level = await _paused(hass, freezer)
    hass.states.async_set("sensor.fordpass_jouw_vin_soc", "80")  # target reached
    deadline = coordinator.data_deadline
    freezer.move_to(deadline - timedelta(minutes=80))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.laadplanner_plan").state == "geen"
    assert press == []
    assert coordinator.car_paused_by_us


# --- 23-11: new stop round per session, stuck start, mode hold ---------------

async def _give_up(hass, freezer, entry):
    """Charger keeps reporting 'on': five stops, then the planner goes quiet."""
    off = async_mock_service(hass, "switch", "turn_off")
    hass.states.async_set("switch.iq_ev_charger_1219", "on")
    coordinator = await _active(hass, entry, "kwartieren")
    for _ in range(6):
        freezer.tick(timedelta(minutes=2, seconds=1))
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert len(off) == 5
    return coordinator, off


async def test_new_plug_in_gets_new_stop_round(hass: HomeAssistant, freezer) -> None:
    """23-11 07:39: plugged in again after the planner gave up; it must stop
    the new session instead of letting it charge past the target."""
    entry = await _setup(hass)
    coordinator, off = await _give_up(hass, freezer, entry)
    freezer.tick(timedelta(minutes=5))
    hass.states.async_set("binary_sensor.iq_ev_charger_1219_ingeplugd", "off")
    freezer.tick(timedelta(seconds=30))
    hass.states.async_set("binary_sensor.iq_ev_charger_1219_ingeplugd", "on")
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(off) == 6


async def test_restarted_session_gets_new_stop_round(hass: HomeAssistant, freezer) -> None:
    entry = await _setup(hass)
    coordinator, off = await _give_up(hass, freezer, entry)
    freezer.tick(timedelta(minutes=5))
    hass.states.async_set("switch.iq_ev_charger_1219", "off")
    freezer.tick(timedelta(seconds=30))
    hass.states.async_set("switch.iq_ev_charger_1219", "on")   # a new session
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(off) == 6


async def test_stop_retried_after_half_hour_while_power_flows(hass: HomeAssistant, freezer) -> None:
    entry = await _setup(hass)
    coordinator, off = await _give_up(hass, freezer, entry)
    hass.states.async_set("sensor.fordpass_jouw_vin_soc", "78")  # little left: no evening quarters
    hass.states.async_set("sensor.iq_ev_charger_1219_vermogen", "3100",
                          {"unit_of_measurement": "W"})
    freezer.tick(timedelta(minutes=10))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(off) == 5                       # not yet: too soon
    freezer.tick(timedelta(minutes=10))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(off) == 6


async def test_no_new_round_when_nothing_flows(hass: HomeAssistant, freezer) -> None:
    """Switch stuck on 'on' with 0 W (23-11 night): keep quiet, no log storm."""
    entry = await _setup(hass)
    coordinator, off = await _give_up(hass, freezer, entry)
    for _ in range(4):
        freezer.tick(timedelta(minutes=20))
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert len(off) == 5


async def test_stuck_start_retried_then_alerts(hass: HomeAssistant, freezer) -> None:
    """23-11: car FAULT at plug-in, switch 'on', nothing flows all night."""
    from homeassistant.helpers import entity_registry as er
    er.async_get(hass).async_get_or_create(
        "switch", "enphase_ev", "iq1219", suggested_object_id="iq_ev_charger_1219")
    entry = await _setup(hass)
    hass.config_entries.async_update_entry(
        entry, options={**entry.data, "notify_service": "notify.mobile_app_test"})
    await hass.async_block_till_done()
    entry = hass.config_entries.async_entries("laadplanner")[0]
    hass.states.async_set("switch.iq_ev_charger_1219", "on")
    hass.states.async_set(START, "unknown")
    start = async_mock_service(hass, "enphase_ev", "start_charging")
    async_mock_service(hass, "enphase_ev", "start_live_stream")
    press = async_mock_service(hass, "button", "press")
    note = async_mock_service(hass, "persistent_notification", "create")
    push = async_mock_service(hass, "notify", "mobile_app_test")
    on = async_mock_service(hass, "switch", "turn_on")
    coordinator = await _active(hass, entry)            # direct: wants on
    assert on == []                                     # switch already 'on'
    for _ in range(20):
        freezer.tick(timedelta(minutes=1))
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert len(start) == 2
    assert [c.data["entity_id"] for c in press] == [START, START]
    assert len(note) == 1 and len(push) == 1
    assert "opnieuw in" in push[0].data["message"]


async def test_stuck_cleared_when_power_flows(hass: HomeAssistant, freezer) -> None:
    entry = await _setup(hass)
    hass.states.async_set("switch.iq_ev_charger_1219", "on")
    note = async_mock_service(hass, "persistent_notification", "create")
    coordinator = await _active(hass, entry)
    hass.states.async_set("sensor.iq_ev_charger_1219_vermogen", "10800",
                          {"unit_of_measurement": "W"})
    for _ in range(20):
        freezer.tick(timedelta(minutes=1))
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert note == []


async def test_mode_not_flipped_within_hold(hass: HomeAssistant, freezer) -> None:
    entry = await _setup(hass)
    sel = async_mock_service(hass, "select", "select_option")
    async_mock_service(hass, "switch", "turn_off")
    coordinator = await _active(hass, entry, "zon")     # -> Groen
    assert [c.data["option"] for c in sel] == ["Groen"]
    hass.states.async_set("select.iq_ev_charger_1219_laadmodus", "Groen",
                          {"options": ["Handmatig", "Gepland", "Groen"]})
    freezer.tick(timedelta(minutes=5))
    await coordinator.async_set("strategy", "kwartieren")   # not charging now
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(sel) == 1                                 # held
    freezer.tick(timedelta(minutes=11))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert [c.data["option"] for c in sel] == ["Groen", "Handmatig"]


async def test_stuck_timer_starts_fresh_after_sun(hass: HomeAssistant, freezer) -> None:
    """Review #12: a start hours after a sun period is not 'stuck' at once."""
    from homeassistant.helpers import entity_registry as er
    er.async_get(hass).async_get_or_create(
        "switch", "enphase_ev", "iq1219", suggested_object_id="iq_ev_charger_1219")
    entry = await _setup(hass)
    hass.states.async_set("switch.iq_ev_charger_1219", "on")
    start = async_mock_service(hass, "enphase_ev", "start_charging")
    async_mock_service(hass, "enphase_ev", "start_live_stream")
    async_mock_service(hass, "select", "select_option")
    coordinator = await _active(hass, entry)            # wants on, 0 W
    await coordinator.async_set("strategy", "zon")      # sun for hours
    for _ in range(3):
        freezer.tick(timedelta(hours=1))
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    await coordinator.async_set("strategy", "direct")   # back: cloud still 0 W
    for _ in range(5):
        freezer.tick(timedelta(minutes=1))
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert start == []


async def test_p1_load_suppresses_stuck_alert(hass: HomeAssistant, freezer) -> None:
    """15-11: cloud said 0 W while the car took 12 kW; P1 shows the truth."""
    entry = await _setup(hass)
    hass.states.async_set("switch.iq_ev_charger_1219", "on")
    hass.states.async_set(BATTERY, "0", {"unit_of_measurement": "W"})
    note = async_mock_service(hass, "persistent_notification", "create")
    coordinator = await _active(hass, entry)
    level = 1000.0
    for _ in range(20):
        freezer.tick(timedelta(minutes=1))
        level += 0.18                                   # ~10.8 kW from the grid
        hass.states.async_set(IMPORT, f"{level:.3f}")
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert note == []


async def test_still_charging_rounds_warn_once(hass: HomeAssistant, freezer, caplog) -> None:
    entry = await _setup(hass)
    coordinator, off = await _give_up(hass, freezer, entry)
    hass.states.async_set("sensor.fordpass_jouw_vin_soc", "78")
    hass.states.async_set("sensor.iq_ev_charger_1219_vermogen", "3100",
                          {"unit_of_measurement": "W"})
    caplog.clear()
    for _ in range(40):                                 # 80 minutes
        freezer.tick(timedelta(minutes=2, seconds=1))
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert len(off) > 6                                 # new rounds were sent
    warnings = [r for r in caplog.records
                if r.levelname == "WARNING" and "nog te laden" in r.getMessage()]
    assert warnings == []                               # already warned this session


async def test_busy_house_does_not_block_start(hass: HomeAssistant, freezer) -> None:
    """Review #12: house load on P1 must not count as 'already charging'."""
    entry = await _setup(hass)
    hass.states.async_set(BATTERY, "0", {"unit_of_measurement": "W"})
    on = async_mock_service(hass, "switch", "turn_on")
    coordinator = entry.runtime_data
    level = 1000.0
    for _ in range(2):                                  # ~3 kW house, no car
        freezer.tick(timedelta(minutes=1))
        level += 0.05
        hass.states.async_set(IMPORT, f"{level:.3f}")
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert coordinator.load_kw and coordinator.load_kw > 2.5
    hass.states.async_set("sensor.iq_ev_charger_1219_ampere_instellen", "6",
                          {"safe_limit_active": True})
    await _active(hass, entry)                          # direct, switch off
    assert len(on) == 1


# --- 28-11: one-phase sessions don't teach, keep running across a short gap ---

async def _learning_setup(hass, freezer, entry, watts):
    hass.states.async_set("number.auto_iq_ev_charger_1219_standaard_laadniveau", "16")
    hass.states.async_set("sensor.iq_ev_charger_1219_elektrische_fase", "Three Phase")
    coordinator = entry.runtime_data
    for i in range(10):                                 # 10 min steady at 16 A
        freezer.tick(timedelta(minutes=1))
        hass.states.async_set("sensor.iq_ev_charger_1219_vermogen", str(watts + i),
                              {"unit_of_measurement": "W"})
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    return coordinator


async def test_one_phase_charging_is_not_learned(hass: HomeAssistant, freezer) -> None:
    """23-11: 3.7 kW on one phase at 16 A set; that is not the car's share."""
    entry = await _setup(hass)
    coordinator = await _learning_setup(hass, freezer, entry, 3700)
    assert coordinator.charge_factor is None


async def test_three_phase_charging_is_learned(hass: HomeAssistant, freezer) -> None:
    entry = await _setup(hass)
    coordinator = await _learning_setup(hass, freezer, entry, 9900)
    assert coordinator.charge_factor is not None
    assert 0.85 < coordinator.charge_factor < 0.92


async def test_keeps_running_up_to_next_quarter(hass: HomeAssistant) -> None:
    """28-11: an evening quarter dropped out while charging (on 23:31, off
    23:34); keep charging when the next planned quarter is close."""
    from custom_components.laadplanner import planner as pl
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    now = dt_util.now().replace(hour=23, minute=34, second=0, microsecond=0)
    q = pl.floor_quarter(now)
    night = [q + timedelta(minutes=30 + 15 * i) for i in range(4)]
    coordinator.plan = pl.Plan(pl.MODE_QUARTERS, 10, 5, [q] + night, "oud")
    coordinator._commanded = True
    new = pl.Plan(pl.MODE_QUARTERS, 9.5, 4, list(night), "nieuw")
    kept = coordinator._keep_running(new, now)
    assert kept.charge_now(now)
    assert kept.slots[:2] == [q, q + timedelta(minutes=15)]
    # Not when we did not start it, or when the next quarter is far away.
    coordinator._commanded = None
    assert not coordinator._keep_running(new, now).charge_now(now)
    coordinator._commanded = True
    far = pl.Plan(pl.MODE_QUARTERS, 9.5, 4, [q + timedelta(hours=2)], "ver")
    assert not coordinator._keep_running(far, now).charge_now(now)


async def test_old_learned_factor_is_reset(hass: HomeAssistant) -> None:
    """Review #13: a factor learned before 0.7.1 may hold one-phase data."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    await coordinator._store.async_save({"charge_factor": 0.57, "measured_power_kw": 4.5})
    await coordinator.async_load()
    assert coordinator.charge_factor is None and coordinator.measured_power_kw is None
    await coordinator._store.async_save({"charge_factor": 0.88, "factor_rev": 1})
    await coordinator.async_load()
    assert coordinator.charge_factor == 0.88
    await coordinator._store.async_save({"charge_factor": 0.4, "factor_rev": 1})
    await coordinator.async_load()
    assert coordinator.charge_factor is None


async def test_one_phase_does_not_lower_measured_power(hass: HomeAssistant, freezer) -> None:
    entry = await _setup(hass)
    coordinator = await _learning_setup(hass, freezer, entry, 3700)
    assert coordinator.measured_power_kw is None


async def test_keep_running_only_on_fixed_tariff(hass: HomeAssistant) -> None:
    from custom_components.laadplanner import planner as pl
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    await coordinator.async_set("contract", "dynamisch")
    now = dt_util.now().replace(hour=23, minute=34, second=0, microsecond=0)
    q = pl.floor_quarter(now)
    night = [q + timedelta(minutes=30)]
    coordinator.plan = pl.Plan(pl.MODE_QUARTERS, 10, 2, [q] + night, "oud")
    coordinator._commanded = True
    new = pl.Plan(pl.MODE_QUARTERS, 9.5, 1, list(night), "nieuw")
    assert not coordinator._keep_running(new, now).charge_now(now)


# --- learning from the charger's own kWh meter (28-11) ------------------------

ENERGY = "sensor.iq_ev_charger_1219_levensduurenergie"
POWER = "sensor.iq_ev_charger_1219_vermogen"


def _energy(hass, kwh):
    hass.states.async_set(ENERGY, f"{kwh:.2f}", {"unit_of_measurement": "kWh",
                          "sampled_at_utc": dt_util.utcnow().isoformat()})


async def _charging_at_16a(hass, freezer):
    _current(hass, "16.0")
    freezer.tick(timedelta(minutes=10))
    entry = await _setup(hass)
    hass.states.async_set(POWER, "10000", {"unit_of_measurement": "W"})
    return entry.runtime_data


async def test_learns_from_energy_meter_not_from_jumpy_power(hass: HomeAssistant, freezer) -> None:
    coordinator = await _charging_at_16a(hass, freezer)
    kwh = 1509.80
    _energy(hass, kwh)
    await coordinator.async_refresh()
    jumpy = ["2833", "13800", "6359", "13459", "7933", "12736"]
    for minute in range(1, 13):
        freezer.tick(timedelta(minutes=1))
        kwh += 10.7 / 60                      # the car really takes 10.7 kW
        _energy(hass, kwh)
        hass.states.async_set(POWER, jumpy[minute % len(jumpy)], {"unit_of_measurement": "W"})
        await coordinator.async_refresh()
    assert abs(coordinator.charge_factor - 10.7 / 11.04) < 0.01
    assert abs(coordinator.measured_power_kw - 10.7) < 0.1


async def test_no_energy_learning_across_a_current_change(hass: HomeAssistant, freezer) -> None:
    coordinator = await _charging_at_16a(hass, freezer)
    kwh = 1500.0
    _energy(hass, kwh)
    await coordinator.async_refresh()
    for minute in range(1, 13):
        freezer.tick(timedelta(minutes=1))
        kwh += 10.7 / 60
        if minute == 5:
            _current(hass, "10.0")            # changed halfway the window
        _energy(hass, kwh)
        await coordinator.async_refresh()
    assert coordinator.charge_factor is None


async def test_no_energy_learning_in_green_mode(hass: HomeAssistant, freezer) -> None:
    coordinator = await _charging_at_16a(hass, freezer)
    hass.states.async_set("select.iq_ev_charger_1219_laadmodus", "Groen",
                          {"options": ["Handmatig", "Gepland", "Groen"]})
    kwh = 1500.0
    _energy(hass, kwh)
    await coordinator.async_refresh()
    for _ in range(12):
        freezer.tick(timedelta(minutes=1))
        kwh += 3.7 / 60
        _energy(hass, kwh)
        await coordinator.async_refresh()
    assert coordinator.charge_factor is None


async def test_falls_back_to_power_sensor_without_energy_meter(hass: HomeAssistant, freezer) -> None:
    coordinator = await _charging_at_16a(hass, freezer)
    hass.states.async_set(ENERGY, "unavailable")
    freezer.tick(timedelta(minutes=1))
    hass.states.async_set(POWER, "9936", {"unit_of_measurement": "W"})
    await coordinator.async_refresh()
    assert abs(coordinator.charge_factor - 9.936 / 11.04) < 1e-6


async def test_no_energy_learning_across_a_pause(hass: HomeAssistant, freezer) -> None:
    """Review #14: switched off and on inside the window -> not learned."""
    coordinator = await _charging_at_16a(hass, freezer)
    hass.states.async_set("switch.iq_ev_charger_1219", "on")
    freezer.tick(timedelta(minutes=1))
    kwh = 1500.0
    _energy(hass, kwh)
    await coordinator.async_refresh()
    for minute in range(1, 13):
        freezer.tick(timedelta(minutes=1))
        if minute == 4:
            hass.states.async_set("switch.iq_ev_charger_1219", "off")
        if minute == 7:
            hass.states.async_set("switch.iq_ev_charger_1219", "on")
        if not 4 <= minute < 7:
            kwh += 10.7 / 60
        _energy(hass, kwh)
        await coordinator.async_refresh()
    assert coordinator.charge_factor is None


async def test_energy_sample_without_timezone(hass: HomeAssistant, freezer) -> None:
    """Review #14: a naive sampled_at_utc must not break the update."""
    coordinator = await _charging_at_16a(hass, freezer)
    kwh = 1500.0
    for _ in range(12):
        freezer.tick(timedelta(minutes=1))
        kwh += 10.7 / 60
        naive = dt_util.utcnow().replace(tzinfo=None).isoformat()
        hass.states.async_set(ENERGY, f"{kwh:.2f}", {"unit_of_measurement": "kWh", "sampled_at_utc": naive})
        await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.charge_factor is not None


def _ems(hass: HomeAssistant, now_w: str, schedule: list[tuple[int, float]]) -> None:
    """EMHASS-style deferrable load sensor: power now plus a schedule."""
    start = dt_util.now().replace(second=0, microsecond=0)
    start = start.replace(minute=start.minute - start.minute % 15)
    items = [{"date": (start + timedelta(minutes=15 * q)).isoformat(), "p_deferrable0": str(w)}
             for q, w in schedule]
    hass.states.async_set("sensor.p_deferrable0", now_w,
                          {"unit_of_measurement": "W", "deferrables_schedule": items})


async def test_external_plan_switches_charger_on_and_off(hass: HomeAssistant, freezer) -> None:
    entry = await _setup(hass)
    _ems(hass, "11000.0", [(1, 11000.0), (2, 0.0), (3, 7920.0)])
    on = async_mock_service(hass, "switch", "turn_on")
    off = async_mock_service(hass, "switch", "turn_off")
    coordinator = await _active(hass, entry, strategy="extern")
    plan = hass.states.get("sensor.laadplanner_plan")
    assert plan.state == "extern"
    assert len(plan.attributes["kwartieren"]) == 3  # now, +1 and +3
    assert len(on) == 1
    hass.states.async_set("switch.iq_ev_charger_1219", "on")
    freezer.tick(timedelta(minutes=5))
    _ems(hass, "0.0", [(1, 0.0), (2, 7920.0)])
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.laadplanner_plan").attributes["nu_laden"] is False
    assert len(off) == 1


async def test_stale_external_plan_falls_back_to_own_plan(hass: HomeAssistant, freezer) -> None:
    entry = await _setup(hass)
    _ems(hass, "11000.0", [(1, 11000.0)])
    freezer.tick(timedelta(hours=2))  # EMHASS stopped publishing
    await _active(hass, entry, strategy="extern")
    plan = hass.states.get("sensor.laadplanner_plan")
    assert plan.state != "extern"
    assert plan.attributes["reden"].startswith("Geen extern plan")


async def test_external_on_off_helper(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    hass.config_entries.async_update_entry(
        entry, options={**entry.data, "external_plan_entity": "input_boolean.auto_laden"})
    await hass.async_block_till_done()
    entry = hass.config_entries.async_entries("laadplanner")[0]
    hass.states.async_set("input_boolean.auto_laden", "on")
    on = async_mock_service(hass, "switch", "turn_on")
    await _active(hass, entry, strategy="extern")
    assert hass.states.get("sensor.laadplanner_plan").state == "extern"
    assert len(on) == 1


async def test_unchanged_external_plan_is_not_stale(hass: HomeAssistant, freezer) -> None:
    """Review #16: EMHASS republishes the same plan; HA then only moves last_reported."""
    entry = await _setup(hass)
    _ems(hass, "11000.0", [(1, 11000.0), (2, 11000.0)])
    coordinator = await _active(hass, entry, strategy="extern")
    state = hass.states.get("sensor.p_deferrable0")
    for _ in range(14):  # 70 minutes of the same plan
        freezer.tick(timedelta(minutes=5))
        hass.states.async_set("sensor.p_deferrable0", state.state, dict(state.attributes))
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert hass.states.get("sensor.p_deferrable0").last_updated == state.last_updated
    assert hass.states.get("sensor.laadplanner_plan").state == "extern"


async def test_external_schedule_reads_own_object_id(hass: HomeAssistant) -> None:
    """Review #16: take the value under the entity's object id, not the first key."""
    entry = await _setup(hass)
    start = dt_util.now().replace(second=0, microsecond=0)
    nxt = (start + timedelta(minutes=15)).isoformat()
    hass.states.async_set("sensor.p_deferrable0", "0.0", {"deferrables_schedule": [
        {"date": nxt, "p_deferrable1": "11000.0", "p_deferrable0": "0.0"}]})
    await _active(hass, entry, strategy="extern")
    assert hass.states.get("sensor.laadplanner_plan").attributes["kwartieren"] == []


async def _by_hand(hass, service, user_id="persoon"):
    """A person taps the charger switch on a dashboard."""
    from homeassistant.core import Context
    await hass.services.async_call(
        "switch", service, {"entity_id": "switch.iq_ev_charger_1219"},
        blocking=True, context=Context(user_id=user_id))
    await hass.async_block_till_done()


async def _ems_waiting(hass, freezer):
    """Extern plan with nothing now (9-12 evening: EMHASS planned 00:30)."""
    entry = await _setup(hass)
    _ems(hass, "0.0", [(1, 0.0), (8, 10400.0)])
    on = async_mock_service(hass, "switch", "turn_on")
    off = async_mock_service(hass, "switch", "turn_off")
    coordinator = await _active(hass, entry, strategy="extern")
    assert hass.states.get("sensor.laadplanner_plan").attributes["nu_laden"] is False
    return coordinator, on, off


async def test_switched_on_by_hand_stays_on(hass: HomeAssistant, freezer) -> None:
    """9-12: switched on by hand at 22:28, switched off by us at 22:30."""
    coordinator, on, off = await _ems_waiting(hass, freezer)
    await _by_hand(hass, "turn_on")
    hass.states.async_set("switch.iq_ev_charger_1219", "on")
    for _ in range(10):
        freezer.tick(timedelta(minutes=1))
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert off == []
    assert hass.states.get("sensor.laadplanner_plan").attributes["handmatig_aan"] is True


async def test_switched_on_by_hand_stops_at_target(hass: HomeAssistant, freezer) -> None:
    coordinator, on, off = await _ems_waiting(hass, freezer)
    await _by_hand(hass, "turn_on")
    hass.states.async_set("switch.iq_ev_charger_1219", "on")
    freezer.tick(timedelta(minutes=1))
    hass.states.async_set("sensor.fordpass_jouw_vin_soc", "85")
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(off) == 1
    assert coordinator.manual_on_at is None


async def test_switched_on_by_hand_ends_when_unplugged(hass: HomeAssistant, freezer) -> None:
    coordinator, on, off = await _ems_waiting(hass, freezer)
    await _by_hand(hass, "turn_on")
    hass.states.async_set("binary_sensor.iq_ev_charger_1219_ingeplugd", "off")
    freezer.tick(timedelta(minutes=1))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.manual_on_at is None
    # Next plug-in follows the plan again.
    hass.states.async_set("binary_sensor.iq_ev_charger_1219_ingeplugd", "on")
    hass.states.async_set("switch.iq_ev_charger_1219", "on")
    await hass.async_block_till_done()  # the switch change itself triggers a run
    assert len(off) == 1
    freezer.tick(timedelta(minutes=1))  # within the resend interval: no second "off"
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(off) == 1


async def test_switched_off_by_hand_ends_manual_charge(hass: HomeAssistant, freezer) -> None:
    coordinator, on, off = await _ems_waiting(hass, freezer)
    await _by_hand(hass, "turn_on")
    assert coordinator.manual_on_at is not None
    await _by_hand(hass, "turn_off")
    assert coordinator.manual_on_at is None


async def test_automation_switching_on_is_not_by_hand(hass: HomeAssistant, freezer) -> None:
    """Calls without a user (our own, automations) never count as manual."""
    coordinator, on, off = await _ems_waiting(hass, freezer)
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": "switch.iq_ev_charger_1219"}, blocking=True)
    await hass.async_block_till_done()
    assert coordinator.manual_on_at is None
    hass.states.async_set("switch.iq_ev_charger_1219", "on")
    await hass.async_block_till_done()  # the switch change itself triggers a run
    assert len(off) == 1
    freezer.tick(timedelta(minutes=1))  # within the resend interval: no second "off"
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(off) == 1


async def test_other_switch_by_hand_is_ignored(hass: HomeAssistant, freezer) -> None:
    coordinator, on, off = await _ems_waiting(hass, freezer)
    from homeassistant.core import Context
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": "switch.iets_anders"},
        blocking=True, context=Context(user_id="persoon"))
    await hass.async_block_till_done()
    assert coordinator.manual_on_at is None


# -- SoC estimate between the car's cloud updates (0.8.2) ---------------------

def _car_soc(hass, soc: str, minutes_ago: float = 0) -> None:
    """The car's SoC as FordPass reports it, with its cloud refresh time."""
    hass.states.async_set("sensor.fordpass_jouw_vin_soc", soc)
    hass.states.async_set("sensor.fordpass_jouw_vin_lastrefresh",
                          (dt_util.utcnow() - timedelta(minutes=minutes_ago)).isoformat())


def _added_pct(kwh: float) -> float:
    return kwh * 0.9 * 0.95 / 77 * 100  # efficiency, margin, capacity


async def test_soc_estimate_adds_energy_since_car_reading(hass: HomeAssistant, freezer) -> None:
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    _car_soc(hass, "50")
    _energy(hass, 100.0)
    await coordinator.async_refresh()
    before = float(hass.states.get("sensor.laadplanner_resterende_vraag").state)
    for minute in range(1, 21):  # 20 minutes at 10.8 kW: 3.6 kWh
        freezer.tick(timedelta(minutes=1))
        _energy(hass, 100.0 + 0.18 * minute)
        await coordinator.async_refresh()
    await hass.async_block_till_done()
    plan = hass.states.get("sensor.laadplanner_plan")
    assert plan.attributes["soc_auto"] == 50
    assert plan.attributes["soc_geschat"] == pytest.approx(50 + _added_pct(3.6), abs=0.1)
    after = float(hass.states.get("sensor.laadplanner_resterende_vraag").state)
    # The demand drops by what went in (grid kWh, counted 5% low).
    assert before - after == pytest.approx(3.6 * 0.95, abs=0.15)


async def test_new_car_reading_replaces_estimate(hass: HomeAssistant, freezer) -> None:
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    _car_soc(hass, "50")
    _energy(hass, 100.0)
    await coordinator.async_refresh()
    freezer.tick(timedelta(minutes=20))
    _energy(hass, 103.6)
    await coordinator.async_refresh()
    assert coordinator.soc_estimate is not None
    freezer.tick(timedelta(minutes=1))
    _car_soc(hass, "54")  # fresh from the car: nothing went in since
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    plan = hass.states.get("sensor.laadplanner_plan")
    assert plan.attributes["soc_geschat"] is None
    assert plan.attributes["soc_auto"] == 54


async def test_estimate_looks_back_to_the_cars_refresh_time(hass: HomeAssistant, freezer) -> None:
    # FordPass shows the SoC 20 minutes late: the energy since then counts.
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    _car_soc(hass, "50")
    _energy(hass, 100.0)
    await coordinator.async_refresh()
    for minute in range(1, 21):
        freezer.tick(timedelta(minutes=1))
        _energy(hass, 100.0 + 0.18 * minute)
        await coordinator.async_refresh()
    _car_soc(hass, "53", minutes_ago=10)  # data from 10 minutes ago arrives now
    await coordinator.async_refresh()
    assert coordinator.soc_estimate == pytest.approx(53 + _added_pct(1.8), abs=0.1)


async def test_estimate_reaching_target_stops_charging(hass: HomeAssistant, freezer) -> None:
    entry = await _setup(hass)
    _car_soc(hass, "77")
    _energy(hass, 100.0)
    off = async_mock_service(hass, "switch", "turn_off")
    coordinator = await _active(hass, entry)
    hass.states.async_set("switch.iq_ev_charger_1219", "on")
    for minute in range(1, 21):  # 3.6 kWh: about 4% more, past the 80% target
        freezer.tick(timedelta(minutes=1))
        _energy(hass, 100.0 + 0.18 * minute)
        await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.laadplanner_plan").state == "geen"
    assert len(off) >= 1


async def test_no_estimate_when_unplugged(hass: HomeAssistant, freezer) -> None:
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    _car_soc(hass, "50")
    _energy(hass, 100.0)
    await coordinator.async_refresh()
    freezer.tick(timedelta(minutes=20))
    hass.states.async_set("binary_sensor.iq_ev_charger_1219_ingeplugd", "off")
    _energy(hass, 103.6)
    await coordinator.async_refresh()
    assert coordinator.soc_estimate is None
    assert coordinator._energy_history == []


async def test_estimate_after_restart_counts_from_first_reading(hass: HomeAssistant, freezer) -> None:
    # The car's reading is older than anything we saw (HA just restarted):
    # only count from our first meter reading, the safe side.
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    _car_soc(hass, "50", minutes_ago=30)
    _energy(hass, 100.0)
    await coordinator.async_refresh()
    assert coordinator.soc_estimate is None
    freezer.tick(timedelta(minutes=10))
    _energy(hass, 101.8)
    await coordinator.async_refresh()
    assert coordinator.soc_estimate == pytest.approx(50 + _added_pct(1.8), abs=0.1)


async def test_estimate_does_not_count_energy_before_car_reading_twice(hass: HomeAssistant, freezer) -> None:
    # Meter readings 10 minutes apart, car reading in between: what went in
    # before the car's reading is already in its SoC.
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    _car_soc(hass, "50", minutes_ago=30)
    _energy(hass, 100.0)
    await coordinator.async_refresh()
    freezer.tick(timedelta(minutes=10))
    _car_soc(hass, "52", minutes_ago=5)
    _energy(hass, 101.8)
    await coordinator.async_refresh()
    assert coordinator.soc_estimate is None  # nothing counted after the reading yet
    freezer.tick(timedelta(minutes=10))
    _energy(hass, 103.6)
    await coordinator.async_refresh()
    assert coordinator.soc_estimate == pytest.approx(52 + _added_pct(1.8), abs=0.1)


async def test_estimate_ignores_refresh_time_jumping_back(hass: HomeAssistant, freezer) -> None:
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    _car_soc(hass, "50")
    _energy(hass, 100.0)
    await coordinator.async_refresh()
    for minute in range(1, 21):
        freezer.tick(timedelta(minutes=1))
        _energy(hass, 100.0 + 0.18 * minute)
        await coordinator.async_refresh()
    expected = coordinator.soc_estimate
    # FordPass falls back to a refresh time days old (seen 13-12).
    hass.states.async_set("sensor.fordpass_jouw_vin_lastrefresh",
                          (dt_util.utcnow() - timedelta(days=5)).isoformat())
    await coordinator.async_refresh()
    assert coordinator.soc_estimate == expected


async def test_estimate_with_car_reading_older_than_history(hass: HomeAssistant, freezer) -> None:
    # Car reading older than the 4 hours of meter history kept: only the
    # kept part counts (too little, the safe side).
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    _car_soc(hass, "20")
    _energy(hass, 100.0)
    await coordinator.async_refresh()
    for step in range(1, 11):  # 5 hours, 1 kWh per half hour
        freezer.tick(timedelta(minutes=30))
        _energy(hass, 100.0 + step)
        await coordinator.async_refresh()
    assert 20 + _added_pct(8) <= coordinator.soc_estimate < 20 + _added_pct(10)


async def test_estimate_survives_meter_briefly_unavailable(hass: HomeAssistant, freezer) -> None:
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    _car_soc(hass, "50")
    _energy(hass, 100.0)
    await coordinator.async_refresh()
    freezer.tick(timedelta(minutes=10))
    _energy(hass, 101.8)
    await coordinator.async_refresh()
    expected = coordinator.soc_estimate
    freezer.tick(timedelta(minutes=1))
    hass.states.async_set(ENERGY, "unavailable")
    await coordinator.async_refresh()
    assert coordinator.soc_estimate == expected


async def test_estimate_survives_plug_sensor_briefly_unavailable(hass: HomeAssistant, freezer) -> None:
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    _car_soc(hass, "50")
    _energy(hass, 100.0)
    await coordinator.async_refresh()
    freezer.tick(timedelta(minutes=10))
    hass.states.async_set("binary_sensor.iq_ev_charger_1219_ingeplugd", "unavailable")
    _energy(hass, 101.8)
    await coordinator.async_refresh()
    assert coordinator.soc_estimate is None
    freezer.tick(timedelta(minutes=10))
    hass.states.async_set("binary_sensor.iq_ev_charger_1219_ingeplugd", "on")
    _energy(hass, 103.6)
    await coordinator.async_refresh()
    # Counted from the car's reading, not from when the plug came back.
    assert coordinator.soc_estimate == pytest.approx(50 + _added_pct(3.6), abs=0.1)


# --- 14-12: live charger reading via MQTT (enphase_ev 5.8) -------------------

POWER = "sensor.iq_ev_charger_1219_vermogen"


def _live_power(hass, watts: str) -> None:
    hass.states.async_set(POWER, watts, {
        "unit_of_measurement": "W", "method": "charger_mqtt", "source": "live_status",
        "sampled_at_utc": dt_util.utcnow().isoformat(), "last_window_seconds": None})


async def test_live_power_shown_on_plan(hass: HomeAssistant, freezer) -> None:
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    assert hass.states.get("sensor.laadplanner_plan").attributes["laadpaalmeting"] == "cloud"
    _live_power(hass, "10800")
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.laadplanner_plan").attributes["laadpaalmeting"] == "snel"
    # no new MQTT reading for a few minutes: no longer live
    freezer.tick(timedelta(minutes=3))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.laadplanner_plan").attributes["laadpaalmeting"] == "cloud"


async def test_cloud_estimate_is_not_live(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    hass.states.async_set(POWER, "10668", {
        "unit_of_measurement": "W", "method": "lifetime_energy_window",
        "sampled_at_utc": dt_util.utcnow().isoformat(), "last_window_seconds": 300})
    assert not entry.runtime_data._power_is_live(dt_util.utcnow())


async def test_charger_start_triggers_refresh(hass: HomeAssistant, freezer) -> None:
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    runs = []
    original = coordinator._async_update_data

    async def counting():
        runs.append(1)
        return await original()

    coordinator._async_update_data = counting
    _live_power(hass, "0")  # still not charging: no extra run
    await hass.async_block_till_done()
    assert runs == []
    _live_power(hass, "10800")  # charging starts: recalculate right away
    await hass.async_block_till_done()
    assert runs == [1]
    _live_power(hass, "10750")  # still charging: nothing new
    await hass.async_block_till_done()
    assert runs == [1]


async def test_live_power_is_proof_to_pause_car(hass: HomeAssistant, freezer) -> None:
    """Battery unknown, no FordPass: the cloud alone never paused the car;
    a live reading from the charger itself does."""
    entry = await _setup(hass)
    coordinator, press, level = await _charging_ignored_stop(hass, freezer, entry)
    hass.states.async_remove(BATTERY)
    for _ in range(4):
        freezer.tick(timedelta(minutes=1))
        level += 0.18
        hass.states.async_set(IMPORT, f"{level:.3f}")
        hass.states.async_set(POWER, "10800", {"unit_of_measurement": "W"})  # cloud
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert press == []
    freezer.tick(timedelta(minutes=1))
    _live_power(hass, "10800")
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert [c.data["entity_id"] for c in press] == [PAUSE]


# --- 19-12: Enphase keeps reporting "charging" after the car finished --------

def _car_status(hass, status: str) -> None:
    hass.states.async_set("sensor.fordpass_jouw_vin_elvehcharging", status)
    hass.states.async_set("sensor.fordpass_jouw_vin_lastrefresh",
                          dt_util.utcnow().isoformat())


async def test_stale_charger_power_outvoted_by_car_and_p1(hass: HomeAssistant) -> None:
    """Live MQTT says 10.6 kW, but the car says completed (fresh) and the
    house load without the battery is 2.6 kW: not charging."""
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    _live_power(hass, "10588")
    _car_status(hass, "COMPLETED")
    coordinator.load_kw = 2.6
    now = dt_util.utcnow()
    assert not coordinator._power_shows_charging()
    assert not coordinator._power_is_live(now)


async def test_charger_power_kept_when_only_one_source_disagrees(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    _live_power(hass, "10588")
    # car charging (e.g. on solar, low import): the charger is believed
    _car_status(hass, "IN_PROGRESS")
    coordinator.load_kw = 0.5
    assert coordinator._power_shows_charging()
    # car completed but P1 shows the car's load: believed too
    _car_status(hass, "COMPLETED")
    coordinator.load_kw = 11.0
    assert coordinator._power_shows_charging()
    # P1 unknown: believed
    coordinator.load_kw = None
    assert coordinator._power_shows_charging()


async def test_old_car_status_does_not_outvote_charger(hass: HomeAssistant, freezer) -> None:
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    _car_status(hass, "COMPLETED")
    freezer.tick(timedelta(minutes=30))
    _live_power(hass, "10588")
    coordinator.load_kw = 2.6
    assert coordinator._power_shows_charging()
