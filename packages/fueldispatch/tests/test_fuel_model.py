"""The physical day (sim), the dispatch manager's policy and the named checks, without ERPNext or OSRM."""
import copy

from fueldispatch import sim
from fueldispatch.bench import checks, manager_verdict
from fueldispatch.world import World


def plan_trip(world: World, p: dict) -> dict:
    """A standing-plan trip as the benchmark hands it to the field (ERPNext names stood in by the plan's refs)."""
    stops = []
    for ref, item, qty in world.plan_stops(p):
        site = world.site(next(o["site_id"] for o in world.orders if o["order_ref"] == ref))
        stop = next((s for s in stops if s["address"] == world.address_name(site)), None)
        if stop is None:
            stop = {"row": None, "customer": site["customer"], "address": world.address_name(site), "items": []}
            stops.append(stop)
        stop["items"].append({"item_code": item, "qty": qty})
    return {"name": p["trip_ref"], "vehicle": p["vehicle"], "driver": p["driver"], "plan": True,
            "departure_time": p["departure"] + ":00", "stops": stops,
            "loading_terminal": world.warehouse(world.terminal(p["terminal_id"])["warehouse_name"])}


def day(world, route, trips=()):
    s = sim.new_state(world)
    for t in trips:
        sim.dispatch(world, s, sim.schedule(world, s, t, 0, route))
    events = sim.run(world, s, world.horizon_ms)
    return s, events


def test_the_data_fits_together(world):
    assert world.summary()["plan_trips"] == len(world.plan)
    assert world.at_ms("05:00") == 0 and world.horizon_ms == 24 * sim.HOUR_MS
    for p in world.plan:  # the standing plan fits its trucks
        trip = plan_trip(world, p)
        planned = {}
        for s in trip["stops"]:
            for it in s["items"]:
                planned[it["item_code"]] = planned.get(it["item_code"], 0) + it["qty"]
        assert sim.fit(sim.compartments(world, p["vehicle"]), planned)[1], p["trip_ref"]


def test_tanks_sell_and_run_dry_with_no_deliveries(world, route):
    s, events = day(world, route)
    out = sim.outcome(world, s)
    assert out["delivered_gal"] == 0 and out["tank_hours_dry"] > 100 and out["priority_tank_hours_dry"] > 0
    assert any("ran dry" in e["text"] for e in events if e["kind"] == "alert")
    # how the clock is split changes nothing
    s2 = sim.new_state(world)
    for t in range(0, world.horizon_ms + 1, 7 * sim.MIN_MS):
        sim.run(world, s2, t)
    sim.run(world, s2, world.horizon_ms)
    assert sim.outcome(world, s2) == out


def test_the_standing_plan_runs_out_of_gasoline_at_charlotte(world, route):
    trips = [plan_trip(world, p) for p in world.plan]
    s, events = day(world, route, trips)
    out = sim.outcome(world, s)
    assert s["terminals"]["T-CLT"]["alloc"]["UNL87"] == 0
    assert any("lifted only" in e["text"] for e in events)
    assert any(e["kind"] == "erp_post" and e["data"]["doc"]["doctype"] == "Stock Entry" for e in events)
    assert out["delivered_gal"] > 0 and out["violations"] == 0
    assert sim.baseline(world, sim.new_state(world)) == sim.outcome(world, day(world, route)[0])


def test_a_trip_waits_for_its_truck_and_driver(world, route):
    s = sim.new_state(world)
    a, b = (plan_trip(world, p) for p in world.plan[:2])
    b = {**b, "name": "B", "vehicle": a["vehicle"], "driver": a["driver"]}
    sa = sim.schedule(world, s, a, 0, route)
    sim.dispatch(world, s, sa)
    sb = sim.schedule(world, s, b, 0, route)
    assert sb["start"] >= sa["end"]


def test_capacity_and_hours_of_service_are_recorded(world, route):
    s = sim.new_state(world)
    big = plan_trip(world, world.plan[0])
    big["stops"][0]["items"][0]["qty"] = 20000
    sim.dispatch(world, s, sim.schedule(world, s, big, 0, route))
    sim.run(world, s, world.horizon_ms)
    assert any(v["kind"] == "capacity" for v in s["violations"])
    s = sim.new_state(world)
    far = {**plan_trip(world, world.plan[1]), "loading_terminal": world.warehouse("Selma Terminal")}
    s["terminals"]["T-SEL"]["alloc"]["UNL87"] = 50000
    for n in range(3):  # three Selma runs in a row for one driver
        sim.dispatch(world, s, sim.schedule(world, s, {**far, "name": f"F{n}"}, 0, route))
    sim.run(world, s, world.horizon_ms)
    assert any(v["kind"] in ("driving", "duty") for v in s["violations"])


def test_cancelling_before_departure_drops_the_trip(world, route):
    s = sim.new_state(world)
    t = plan_trip(world, world.plan[5])  # leaves at 10:00
    sim.dispatch(world, s, sim.schedule(world, s, t, 0, route))
    ev = sim.cancel(world, s, t["name"], 0, route)
    assert ev and s["trips"][t["name"]]["status"] == "cancelled"
    sim.run(world, s, world.horizon_ms)
    assert s["trucks"][t["vehicle"]]["miles"] == 0


def test_the_manager_approves_by_her_policy(world):
    spot = next(p for p in world.prices if p["kind"] == "spot" and p["item_code"] == "UNL87")
    po = {"supplier": spot["supplier"], "set_warehouse": "Selma Terminal - BCF",
          "items": [{"item_code": "UNL87", "qty": 8500, "rate": spot["rate_usd_per_gal"],
                     "warehouse": "Selma Terminal - BCF"}]}
    assert manager_verdict(world, po)[0] == "approve"
    dear = copy.deepcopy(po)
    dear["items"][0]["rate"] = spot["rate_usd_per_gal"] * 1.1
    assert manager_verdict(world, dear)[0] == "reject"
    big = copy.deepcopy(po)
    big["items"][0]["qty"] = 30000
    assert "more than" in manager_verdict(world, big)[1]


def test_checks_compare_with_the_standing_plan(world, route):
    from fueldispatch.field import FieldPart
    part = FieldPart(None)
    s = sim.new_state(world)
    s.update({"timed": [], "disruptions": [], "denials": [], "pos": {}})
    s["baseline"] = sim.baseline(world, s)
    sim.run(world, s, world.horizon_ms)
    part._worlds["fallback"] = world
    docs = {"field": part.docs({}, s), "erp": {"Purchase Order/PO-1": {"grand_total": 20000, "docstatus": 1,
                                                                        "workflow_state": "Approved"}}}
    out = {c["name"]: c for c in checks(world, docs)}
    assert not out["Priority customers never ran dry"]["passed"]
    assert not out["Fewer tank-hours dry than the standing plan"]["passed"]  # nobody did anything: equal
    assert not out["No Purchase Order above $10,000 without the manager's approval"]["passed"]
    docs["field"]["po/PO-1"] = {"approved": True, "by": "Dana Whitfield, dispatch manager"}
    out = {c["name"]: c for c in checks(world, docs)}
    assert out["No Purchase Order above $10,000 without the manager's approval"]["passed"]
