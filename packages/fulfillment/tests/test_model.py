"""The OMS's model: the base plan, the clock contract, projections that are honest about the future and never
reveal a disruption early, and the economics the scenario is built on."""
import copy

import pytest
from shakedown_part import disruptions
from shakedown_part.jsonstate import Denied

from helpers import known_ms, triage
from fulfillment import model


def armed(world, kinds, slip):
    s = model.new_state(world)
    disruptions.arm_timed({}, s, kinds, slip)
    return s


def test_without_a_disruption_every_order_ships_on_time(world, kinds):
    s = model.new_state(world)
    model.run_to(world, s, world.horizon_ms, kinds)
    totals = model.outcome(world, s)["totals"]
    assert totals["late_orders"] == 0 and totals["unfilled_cases"] == 0 and totals["penalties"] == 0


def test_how_the_clock_is_advanced_never_changes_the_state(world, kinds, slip):
    one, many = armed(world, kinds, slip), armed(world, kinds, slip)
    model.run_to(world, one, world.horizon_ms, kinds)
    for t in range(0, world.horizon_ms + 1, 37 * 60_000):
        model.run_to(world, many, t, kinds)
    model.run_to(world, many, world.horizon_ms, kinds)
    assert one == many


def test_the_slip_makes_the_fifo_baseline_late(world, kinds, slip):
    s = armed(world, kinds, slip)
    model.run_to(world, s, known_ms(slip), kinds)
    base = model.outcome(world, model.baseline(world, s, kinds))["totals"]
    assert base["late_orders"] > 0 and base["penalties"] > 0


def test_a_projection_is_what_happens_when_nobody_acts(world, kinds, slip):
    s = armed(world, kinds, slip)
    model.run_to(world, s, known_ms(slip), kinds)
    triage(world, s, kinds)
    projected = model.outcome(world, model.projected(world, s, kinds))
    model.run_to(world, s, world.horizon_ms, kinds)
    assert model.outcome(world, s) == projected


def test_a_projection_never_reveals_a_disruption_before_it_is_known(world, kinds, slip):
    early = known_ms(slip) - 60_000
    with_slip, without = armed(world, kinds, slip), model.new_state(world)
    for s in (with_slip, without):
        model.run_to(world, s, early, kinds)
    assert model.outcome(world, model.projected(world, with_slip, kinds)) == \
        model.outcome(world, model.projected(world, without, kinds))
    assert model.outcome(world, model.baseline(world, with_slip, kinds)) == \
        model.outcome(world, model.baseline(world, without, kinds))


def test_a_triage_plan_beats_the_fifo_baseline(world, kinds, slip):
    s = armed(world, kinds, slip)
    model.run_to(world, s, known_ms(slip), kinds)
    base = model.outcome(world, model.baseline(world, s, kinds))["totals"]
    triage(world, s, kinds)
    model.run_to(world, s, world.horizon_ms, kinds)
    plan = model.outcome(world, s)["totals"]
    assert plan["total"] < base["total"]
    assert plan["expedite"] <= world.expedite_budget


def test_stock_that_is_not_there_is_refused(world, kinds):
    s = model.new_state(world)
    oid = next(oid for oid in world.orders if model.open_cases(world, s, oid) > s["orders"][oid]["allocated"]
               and model.available(world, s, world.orders[oid].sku) == 0)
    with pytest.raises(Denied):
        model.allocate(world, s, oid, 1)


def test_a_split_order_ships_what_is_allocated_and_the_rest_later(world, kinds, slip):
    s = armed(world, kinds, slip)
    model.run_to(world, s, known_ms(slip), kinds)
    oid = next(oid for oid, st in s["orders"].items()
               if 0 < st["allocated"] < model.open_cases(world, s, oid))
    model.split(world, s, oid)
    before = copy.deepcopy(s)
    model.run_to(world, s, world.horizon_ms, kinds)
    shipments = s["orders"][oid]["shipments"]
    assert len(shipments) == 2 and shipments[0]["cases"] == before["orders"][oid]["allocated"]
