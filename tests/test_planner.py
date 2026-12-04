"""Tests for the pure planner logic."""

from datetime import datetime, time, timedelta
import importlib.util
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

_PATH = Path(__file__).parents[1] / "custom_components" / "laadplanner" / "planner.py"
_spec = importlib.util.spec_from_file_location("planner", _PATH)
p = importlib.util.module_from_spec(_spec)
sys.modules["planner"] = p
_spec.loader.exec_module(p)

TZ = ZoneInfo("Europe/Amsterdam")


def base(**kw):
    now = kw.pop("now", datetime(2026, 11, 12, 18, 7, tzinfo=TZ))
    args = dict(
        now=now,
        soc_pct=40.0,
        target_pct=80.0,
        capacity_kwh=77.0,
        efficiency=0.9,
        charge_power_kw=11.0,
        deadline=p.next_deadline(now, time(7, 0)),
        plugged_in=True,
        strategy=p.STRATEGY_AUTO,
        contract=p.CONTRACT_FIXED,
    )
    args.update(kw)
    return p.PlanInput(**args)


def test_needed_energy_includes_losses():
    inp = base()
    assert abs(p.needed_energy_kwh(inp) - 0.4 * 77 / 0.9) < 1e-6


def test_quarters_round_up():
    assert p.quarters_for(34.2, 11.0) == 13
    assert p.quarters_for(0, 11.0) == 0
    assert p.quarters_for(2.75, 11.0) == 1


def test_not_plugged_in_gives_preview():
    plan = p.make_plan(base(plugged_in=False))
    assert plan.mode == p.MODE_PREVIEW
    assert len(plan.slots) == plan.quarters_needed == 13
    assert plan.reason.startswith("Voorlopig")
    # a preview is never steered
    assert not plan.charge_now(datetime(2026, 11, 12, 22, 5, tzinfo=TZ))


def test_not_plugged_in_and_full_is_idle():
    plan = p.make_plan(base(plugged_in=False, soc_pct=85))
    assert plan.mode == p.MODE_IDLE and plan.slots == []


def test_preview_of_direct_is_never_steered():
    plan = p.make_plan(base(plugged_in=False, strategy=p.STRATEGY_DIRECT))
    assert plan.mode == p.MODE_PREVIEW
    assert not plan.charge_now(datetime(2026, 11, 12, 18, 7, tzinfo=TZ))


def test_full_is_idle():
    plan = p.make_plan(base(soc_pct=80))
    assert plan.mode == p.MODE_IDLE


def test_fixed_contract_picks_night_quarters_in_order():
    plan = p.make_plan(base())
    assert plan.mode == p.MODE_QUARTERS
    assert plan.feasible
    assert len(plan.slots) == plan.quarters_needed == 13
    assert plan.slots[0] == datetime(2026, 11, 12, 22, 0, tzinfo=TZ)
    assert all(p.is_night(s, time(22), time(7)) for s in plan.slots)
    assert plan.slots == sorted(plan.slots)


def test_dynamic_contract_picks_cheapest():
    now = datetime(2026, 11, 12, 18, 0, tzinfo=TZ)
    prices = []
    start = now
    for i in range(13 * 4):
        price = 0.30
        if i in (20, 21, 30):  # three cheap quarters
            price = 0.10
        prices.append(p.PriceSlot(start + i * p.QUARTER, start + (i + 1) * p.QUARTER, price))
    plan = p.make_plan(base(now=now, contract=p.CONTRACT_DYNAMIC, prices=prices,
                            soc_pct=72))
    assert plan.quarters_needed == 3
    assert set(plan.slots) == {now + 20 * p.QUARTER, now + 21 * p.QUARTER,
                               now + 30 * p.QUARTER}


def test_dynamic_unknown_prices_fall_back_to_night():
    now = datetime(2026, 11, 12, 18, 0, tzinfo=TZ)
    prices = [p.PriceSlot(now + i * p.QUARTER, now + (i + 1) * p.QUARTER, 0.2)
              for i in range(8)]  # only until 20:00
    plan = p.make_plan(base(now=now, contract=p.CONTRACT_DYNAMIC, prices=prices))
    assert plan.feasible
    assert "zonder bekende prijs" in plan.reason


def test_enough_sun_goes_green():
    plan = p.make_plan(base(solar_before_deadline_kwh=80, solar_surplus_factor=0.5))
    assert plan.mode == p.MODE_SOLAR and plan.slots == []


def test_partial_sun_tops_up():
    plan = p.make_plan(base(solar_before_deadline_kwh=30, solar_surplus_factor=0.5))
    assert plan.mode == p.MODE_SOLAR_TOPUP
    rest = plan.needed_kwh - 15
    assert len(plan.slots) == p.quarters_for(rest, 11.0)


def test_direct():
    plan = p.make_plan(base(strategy=p.STRATEGY_DIRECT))
    assert plan.mode == p.MODE_DIRECT
    assert plan.charge_now(datetime(2026, 11, 12, 18, 7, tzinfo=TZ))


def test_not_feasible_when_too_little_time():
    now = datetime(2026, 11, 13, 6, 10, tzinfo=TZ)
    plan = p.make_plan(base(now=now, soc_pct=10))
    assert not plan.feasible
    assert "niet haalbaar" in plan.reason


def test_charge_now_and_next_start():
    plan = p.make_plan(base())
    assert not plan.charge_now(datetime(2026, 11, 12, 21, 50, tzinfo=TZ))
    assert plan.charge_now(datetime(2026, 11, 12, 22, 5, tzinfo=TZ))
    assert plan.next_start(datetime(2026, 11, 12, 18, 7, tzinfo=TZ)) == datetime(
        2026, 11, 12, 22, 0, tzinfo=TZ)


def test_unknown_soc_uses_fallback():
    plan = p.make_plan(base(soc_pct=None, fallback_kwh=11))
    assert plan.needed_kwh == 11
    assert plan.quarters_needed == 4


def test_hourly_prices_are_spread_over_quarters():
    now = datetime(2026, 11, 12, 18, 0, tzinfo=TZ)
    lookup = p._price_lookup([p.PriceSlot(now, now + timedelta(hours=1), 0.25)])
    assert len(lookup) == 4


def test_solar_share_overnight_deadline():
    now = datetime(2026, 11, 12, 12, 30, tzinfo=TZ)
    dl = p.next_deadline(now, time(7, 0))
    assert p.solar_share_before(dl, now, 5.0, 20.0) == 5.0
    dl_noon = p.next_deadline(now, time(12, 30)) # tomorrow 12:30
    share = p.solar_share_before(dl_noon, now, 5.0, 18.0)
    assert abs(share - (5.0 + 18.0 * 270 / 540)) < 1e-6


def test_quarter_costs():
    t = p.Tariffs(fixed_import=0.30, fixed_export=0.05,
                  dyn_import_markup=0.15, dyn_export_markup=0.02)
    fixed, dyn = p.quarter_costs(1.0, 0.5, 0.10, t)
    assert abs(fixed - (0.30 - 0.025)) < 1e-9
    assert abs(dyn - (0.25 - 0.04)) < 1e-9
    fixed, dyn = p.quarter_costs(1.0, 0.0, None, t)
    assert dyn is None


def test_fixed_contract_starts_at_configured_night_start():
    plan = p.make_plan(base(night_start=time(0, 0)))
    assert plan.slots[0] == datetime(2026, 11, 13, 0, 0, tzinfo=TZ)
    assert all(s.hour < 7 for s in plan.slots)
    assert "vanaf 00:00" in plan.reason


def test_short_night_fills_with_latest_evening_quarters():
    # needs 13 quarters but the night (06:00-07:00) only has 4
    plan = p.make_plan(base(night_start=time(6, 0)))
    assert plan.feasible
    assert datetime(2026, 11, 13, 6, 0, tzinfo=TZ) in plan.slots
    assert datetime(2026, 11, 13, 5, 45, tzinfo=TZ) in plan.slots
    assert datetime(2026, 11, 12, 18, 0, tzinfo=TZ) not in plan.slots


def test_dst_night_has_correct_number_of_quarters():
    # 25 Oct 2026: clocks go back at 03:00, so 18:00 -> 07:00 lasts 14 hours
    now = datetime(2026, 10, 24, 18, 0, tzinfo=TZ)
    slots = p.candidate_quarters(now, p.next_deadline(now, time(7, 0)))
    assert len(slots) == 14 * 4
    assert len({s.timestamp() for s in slots}) == len(slots)
    # 29 Mar 2026: clocks go forward at 02:00, so the night lasts 12 hours
    now = datetime(2026, 3, 28, 18, 0, tzinfo=TZ)
    slots = p.candidate_quarters(now, p.next_deadline(now, time(7, 0)))
    assert len(slots) == 12 * 4


def test_car_reports_completed_below_our_target():
    # car stopped at its own 70% limit while we aim for 80%
    plan = p.make_plan(base(soc_pct=70, car_done=True))
    assert plan.mode == p.MODE_IDLE
    assert plan.needed_kwh == 0 and plan.slots == []
    assert "laadgrens van de auto" in plan.reason


def test_car_completed_is_ignored_when_unplugged():
    plan = p.make_plan(base(soc_pct=70, car_done=True, plugged_in=False))
    assert plan.mode == p.MODE_PREVIEW


def test_topup_hysteresis():
    """Need ~34 kWh; sun covering 20% stays top-up once in it, but does not
    start it (23-11: the plan flipped six times in 1.5 h)."""
    need = p.needed_energy_kwh(base())
    sun = 0.2 * need / 0.5          # surplus factor 0.5 -> 20% of the need
    fresh = p.make_plan(base(solar_before_deadline_kwh=sun))
    assert fresh.mode == p.MODE_QUARTERS
    held = p.make_plan(base(solar_before_deadline_kwh=sun, prev_mode=p.MODE_SOLAR_TOPUP))
    assert held.mode == p.MODE_SOLAR_TOPUP
    low = p.make_plan(base(solar_before_deadline_kwh=0.1 * need / 0.5,
                           prev_mode=p.MODE_SOLAR_TOPUP))
    assert low.mode == p.MODE_QUARTERS


def test_external_follows_outside_quarters():
    now = datetime(2026, 11, 12, 22, 7, tzinfo=TZ)
    ems = [datetime(2026, 11, 12, 23, 30, tzinfo=TZ), datetime(2026, 11, 12, 23, 45, tzinfo=TZ),
           datetime(2026, 11, 12, 21, 0, tzinfo=TZ)]  # an old quarter is dropped
    plan = p.make_plan(base(now=now, strategy=p.STRATEGY_EXTERNAL, external_slots=ems))
    assert plan.mode == p.MODE_EXTERNAL
    assert plan.slots == ems[:2]
    assert not plan.feasible  # 2 quarters for ~34 kWh is not enough
    assert plan.charge_now(datetime(2026, 11, 12, 23, 31, tzinfo=TZ))
    assert not plan.charge_now(now)


def test_external_without_outside_plan_plans_itself():
    plan = p.make_plan(base(strategy=p.STRATEGY_EXTERNAL, external_slots=None))
    assert plan.mode in (p.MODE_QUARTERS, p.MODE_SOLAR_TOPUP, p.MODE_SOLAR)
    assert plan.reason.startswith("Geen extern plan")


def test_external_still_stops_at_target():
    ems = [datetime(2026, 11, 12, 23, 30, tzinfo=TZ)]
    plan = p.make_plan(base(soc_pct=85, strategy=p.STRATEGY_EXTERNAL, external_slots=ems))
    assert plan.mode == p.MODE_IDLE
