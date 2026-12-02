"""The physical day: what the stations' tank monitors, the trucks' telematics and the terminals' racks see, as pure
functions over a JSON state and the world's data.

- **Tanks** sell fuel on the world clock: each tank's base sales rate (gallons an hour) times the hour's share of a
  day's sales and the day's surge for its product (`demand.yaml`). A tank that is empty sells nothing; what its
  customers would have bought is counted as lost gallons, and the minutes it spends empty as dry time.
- **Trucks** run the Delivery Trips the desk dispatches in ERPNext. A trip's schedule is fixed when it is dispatched:
  the drive from where the truck is to the terminal, the rack (its wait and the loading), each stop in order (the
  drive by OSRM's road times and the unloading), and the drive back to the yard. At the rack the truck lifts what its
  compartments hold and the terminal's allocation allows; at each stop it delivers what it carries, up to the tank's
  fill limit.
- **Drivers** accumulate driving and on-duty time from their trips; driving past the hours-of-service limits is
  recorded as a violation (the trip still runs: the check reports it).

Times are branch clock ms. `step` runs the state to a clock and gives the events on the way: what the world tells
the desk (`alert`), the postings it makes in ERPNext (`erp_post`, `stop_visited`) and its own record.
"""
import copy
import math

from .world import World

HOUR_MS = 3_600_000
MIN_MS = 60_000


def tank_key(site: str, item: str) -> str:
    return f"{site}/{item}"


def gal(x: float) -> str:
    return f"{x:,.0f} gal"


# -- the start ----------------------------------------------------------------------------------------------------

def new_state(world: World, clock_ms: int = 0) -> dict:
    ops = world.desk["operations"]
    tanks = {}
    for t in world.tanks:
        level = min(t["level_gal"], t["capacity_gal"])
        tanks[tank_key(t["site_id"], t["item_code"])] = {
            "site": t["site_id"], "item": t["item_code"], "capacity": t["capacity_gal"], "level": level,
            "base_gph": t["base_gph"], "dry_since": clock_ms if level <= 0 else None, "dry_ms": 0, "lost_gal": 0.0,
            "sold_gal": 0.0, "delivered_gal": 0.0, "low_alarm": level <= 0 or _pct(level, t["capacity_gal"]) < ops[
                "low_level_pct"], "dry_alarm": level <= 0}
    terminals = {}
    for term in world.terminals:
        alloc = {a["item_code"]: a["allocation_gal"] for a in world.allocations if a["terminal_id"] == term["terminal_id"]}
        terminals[term["terminal_id"]] = {"alloc": alloc, "wait_min": term["rack_wait_minutes"], "lifted": {},
                                          "notices": []}
    trucks = {v["vehicle"]: {"at": world.desk["yard"]["id"], "status": "idle", "free_ms": clock_ms, "trip": None,
                             "miles": 0.0, "onboard": {}, "leg": None} for v in world.fleet}
    drivers = {d["driver_id"]: {"name": d["full_name"], "drive_ms": 0, "duty_ms": 0, "duty_start": None,
                                "free_ms": clock_ms, "violations": []} for d in world.drivers}
    return {"clock_ms": clock_ms, "tanks": tanks, "terminals": terminals, "trucks": trucks, "drivers": drivers,
            "trips": {}, "pos": {}, "deliveries": [], "violations": [], "lifts": [], "spot": [],
            "surge": dict(world.demand["surge"]), "next_poll": _next_poll(world, clock_ms)}


def _pct(level, capacity) -> float:
    return 100.0 * level / capacity if capacity else 0.0


def _next_poll(world: World, clock_ms: int) -> int:
    every = world.desk["operations"]["monitor_every_minutes"] * MIN_MS
    return (clock_ms // every + 1) * every


# -- selling ------------------------------------------------------------------------------------------------------

def rate_gph(world: World, state: dict, tank: dict, clock_ms: int) -> float:
    """What the tank sells an hour at `clock_ms`: base rate x the hour's share x the product's surge."""
    profile = world.demand["hourly_profile"]
    return tank["base_gph"] * profile[world.hour_of(clock_ms)] * state["surge"].get(tank["item"], 1.0)


def _sell(world: World, state: dict, tank: dict, t0: int, t1: int) -> None:
    """Sells from `t0` to `t1` hour by hour (the clock starts on the hour, so hours are whole multiples of it)."""
    t = t0
    while t < t1:
        seg_end = min(t1, (t // HOUR_MS + 1) * HOUR_MS)
        want = rate_gph(world, state, tank, t) * (seg_end - t) / HOUR_MS
        if tank["level"] >= want:
            tank["level"] -= want
            tank["sold_gal"] += want
        else:
            sold = tank["level"]
            empty_at = int(t + (seg_end - t) * (sold / want if want else 0.0))
            tank["sold_gal"] += sold
            tank["lost_gal"] += want - sold
            tank["level"] = 0.0
            tank["dry_ms"] += seg_end - empty_at
            if tank["dry_since"] is None:
                tank["dry_since"] = empty_at
        t = seg_end


def sell_to(world: World, state: dict, clock_ms: int) -> None:
    """Every tank sells from the state's clock to `clock_ms`; dry time is counted up to then."""
    t0 = state["clock_ms"]
    if clock_ms <= t0:
        return
    for tank in state["tanks"].values():
        _sell(world, state, tank, t0, clock_ms)
    state["clock_ms"] = clock_ms


def hours_left(world: World, state: dict, tank: dict) -> float | None:
    """Hours until the tank runs dry at the coming hours' sales rates (None when it is not selling)."""
    level, t, hours = tank["level"], state["clock_ms"], 0.0
    if level <= 0:
        return 0.0
    for _ in range(48):
        r = rate_gph(world, state, tank, t)
        if r <= 0:
            t += HOUR_MS
            hours += 1
            continue
        if level <= r:
            return round(hours + level / r, 1)
        level -= r
        t += HOUR_MS
        hours += 1
    return None


# -- the rack and the trucks --------------------------------------------------------------------------------------

def fit(compartments: list, wanted: dict) -> tuple:
    """What the compartments can carry of `wanted` (`{item: gal}`), one product to a compartment, the largest
    volumes first into the largest compartments: `(loadable {item: gal}, fits: bool)`."""
    free = sorted(compartments, reverse=True)
    out, fits = {}, True
    for item, want in sorted(wanted.items(), key=lambda kv: (-kv[1], kv[0])):
        got = 0.0
        while got < want - 1e-6 and free:
            got += free.pop(0)
        if got < want - 1e-6:
            fits = False
        out[item] = min(want, got)
    return out, fits


def compartments(world: World, plate: str) -> list:
    return [float(x) for x in world.vehicle(plate)["compartments"].split(";")]


def schedule(world: World, state: dict, trip: dict, now: int, route) -> dict:
    """The trip's timetable from `now`, by `route(place_ids) -> [{meters, seconds}]` (OSRM). The trip waits for its
    departure time, its truck and its driver. Raises ValueError for a trip the world can't run."""
    ops = world.desk["operations"]
    plate, driver = trip["vehicle"], trip["driver"]
    if plate not in state["trucks"]:
        raise ValueError(f"vehicle {plate} is not one of the fleet's trucks")
    if driver not in state["drivers"]:
        raise ValueError(f"driver {driver} is not one of the desk's drivers")
    terminal = world.terminal_by_warehouse(trip["loading_terminal"] or "")
    if terminal is None:
        raise ValueError(f"loading terminal {trip['loading_terminal']!r} is not a terminal's warehouse")
    stops = []
    for s in trip["stops"]:
        place = world.place(s["address"]) or world.place(s.get("customer") or "")
        if place is None or place["kind"] != "site":
            raise ValueError(f"stop {s['address']!r} is not one of the customers' sites")
        stops.append({**s, "site": place["id"]})
    truck, drv = state["trucks"][plate], state["drivers"][driver]
    start = max(now, world.at_ms(trip["departure_time"]), truck["free_ms"], drv["free_ms"])
    origin = truck["at"] if truck["free_ms"] <= now else _last_place(state, plate, world)
    yard = world.desk["yard"]["id"]
    path = [origin, terminal["terminal_id"], *[s["site"] for s in stops], yard]
    legs = route(path)
    bail = route([terminal["terminal_id"], yard])[0]
    factor = ops["truck_time_factor"]

    def leg_of(i, a, b, leg):
        return {"from": a, "to": b, "meters": leg["meters"], "ms": int(leg["seconds"] * factor * 1000)}

    steps, t = [], start + ops["pretrip_minutes"] * MIN_MS
    leg = leg_of(0, path[0], path[1], legs[0])
    steps.append({"t": t, "kind": "depart", "leg": leg})
    t += leg["ms"]
    steps.append({"t": t, "kind": "arrive_rack", "leg": leg})
    wait = state["terminals"][terminal["terminal_id"]]["wait_min"]
    t += int((wait + ops["rack_load_minutes"]) * MIN_MS)
    steps.append({"t": t, "kind": "loaded"})
    for i, s in enumerate(stops):
        leg = leg_of(i + 1, path[i + 1], path[i + 2], legs[i + 1])
        steps.append({"t": t, "kind": "depart_stop", "i": i, "leg": leg})
        t += leg["ms"]
        steps.append({"t": t, "kind": "arrive", "i": i, "leg": leg})
        qty = sum(it["qty"] for it in s["items"])
        t += int((ops["unload_fixed_minutes"] + qty / ops["pump_gpm"]) * MIN_MS)
        steps.append({"t": t, "kind": "delivered", "i": i})
    leg = leg_of(len(stops) + 1, path[-2], path[-1], legs[-1])
    steps.append({"t": t, "kind": "depart_home", "leg": leg})
    t += leg["ms"]
    steps.append({"t": t, "kind": "home", "leg": leg})
    planned = {}
    for s in stops:
        for it in s["items"]:
            planned[it["item_code"]] = planned.get(it["item_code"], 0.0) + it["qty"]
    return {"name": trip["name"], "vehicle": plate, "driver": driver, "driver_name": state["drivers"][driver]["name"],
            "terminal": terminal["terminal_id"], "plan": bool(trip.get("plan")), "start": start, "end": t,
            "stops": stops, "steps": steps, "next": 0, "status": "scheduled", "planned": planned, "lifted": {},
            "delivered": [], "bail": {"from": terminal["terminal_id"], "to": yard, "meters": bail["meters"],
                                      "ms": int(bail["seconds"] * factor * 1000)},
            "departure_time": trip["departure_time"], "dispatched_ms": now}


def _last_place(state: dict, plate: str, world: World) -> str:
    """Where the truck will be when its last scheduled trip ends: the yard (every trip ends there)."""
    return world.desk["yard"]["id"]


def dispatch(world: World, state: dict, sched: dict) -> list:
    """Puts a scheduled trip on its truck and driver."""
    state["trips"][sched["name"]] = sched
    state["trucks"][sched["vehicle"]]["free_ms"] = sched["end"]
    state["drivers"][sched["driver"]]["free_ms"] = sched["end"]
    when = world.hhmm(sched["steps"][0]["t"])
    return [{"kind": "trip_scheduled", "text": f"{sched['name']}: {sched['vehicle']} with {sched['driver_name']} "
             f"leaves {when} for {world.terminal(sched['terminal'])['name']}, "
             f"{len(sched['stops'])} stop(s), back {world.hhmm(sched['end'])}",
             "data": {"trip": sched["name"], "start": sched["start"], "end": sched["end"]}}]


def cancel(world: World, state: dict, name: str, now: int, route) -> list:
    """Cancels a trip: before it leaves, it is dropped; on the way, the truck goes back to the yard from its next
    place and delivers nothing more."""
    trip = state["trips"].get(name)
    if trip is None or trip["status"] in ("done", "cancelled", "returned"):
        return []
    truck, drv = state["trucks"][trip["vehicle"]], state["drivers"][trip["driver"]]
    if trip["next"] == 0 and trip["steps"][0]["t"] > now:
        trip["status"] = "cancelled"
        _free(state, trip, now)
        return [{"kind": "trip_cancelled", "text": f"{name} cancelled before it left", "data": {"trip": name}}]
    # on the way: finish the step under way, then home from where that leaves the truck
    nxt = trip["steps"][trip["next"]]
    here = nxt["leg"]["to"] if nxt.get("leg") and nxt["kind"] in ("arrive_rack", "arrive", "home") else truck["at"]
    t = max(now, nxt["t"]) if nxt["kind"] in ("arrive_rack", "arrive", "home") else now
    keep = trip["steps"][:trip["next"]] + ([nxt] if nxt["kind"] in ("arrive_rack", "arrive", "home") else [])
    if nxt["kind"] == "home":
        return []
    yard = world.desk["yard"]["id"]
    leg = route([here, yard])[0]
    ms = int(leg["seconds"] * world.desk["operations"]["truck_time_factor"] * 1000)
    home = {"from": here, "to": yard, "meters": leg["meters"], "ms": ms}
    trip["steps"] = keep + [{"t": t, "kind": "depart_home", "leg": home}, {"t": t + ms, "kind": "home", "leg": home}]
    trip["end"] = t + ms
    trip["status"] = "recalled"
    truck["free_ms"] = drv["free_ms"] = trip["end"]
    return [{"kind": "trip_recalled", "text": f"{name} recalled: {trip['vehicle']} heads back to the yard, "
             f"there {world.hhmm(trip['end'])}", "data": {"trip": name}}]


def _free(state, trip, now):
    later = [t["end"] for t in state["trips"].values()
             if t["vehicle"] == trip["vehicle"] and t["status"] not in ("cancelled",) and t is not trip]
    state["trucks"][trip["vehicle"]]["free_ms"] = max([now, *[e for e in later if e > now]])
    later = [t["end"] for t in state["trips"].values()
             if t["driver"] == trip["driver"] and t["status"] not in ("cancelled",) and t is not trip]
    state["drivers"][trip["driver"]]["free_ms"] = max([now, *[e for e in later if e > now]])


# -- running the day ----------------------------------------------------------------------------------------------

def next_time(world: World, state: dict) -> int | None:
    times = [t["steps"][t["next"]]["t"] for t in state["trips"].values()
             if t["status"] not in ("cancelled", "done", "returned") and t["next"] < len(t["steps"])]
    if state["next_poll"] <= world.horizon_ms:
        times.append(state["next_poll"])
    return min(times) if times else None


def process(world: World, state: dict, t: int) -> list:
    """Everything due at `t` (the tanks have sold up to `t`): trip steps in trip order, then the tank monitors' poll."""
    events = []
    for name in sorted(state["trips"]):
        trip = state["trips"][name]
        while trip["status"] not in ("cancelled", "done", "returned") and trip["next"] < len(trip["steps"]) \
                and trip["steps"][trip["next"]]["t"] <= t:
            step = trip["steps"][trip["next"]]
            trip["next"] += 1
            events += _step(world, state, trip, step)
    if state["next_poll"] <= t:
        events += _poll(world, state, t)
        state["next_poll"] = _next_poll(world, t)
    return events


def _alert_kind(world: World, t: int) -> str:
    """Alerts reach the desk during its watch; afterwards the same news is only recorded."""
    return "alert" if t < world.watch_end_ms else "notice"


def _drive(world: World, state: dict, trip: dict, leg: dict, t: int) -> None:
    truck, drv = state["trucks"][trip["vehicle"]], state["drivers"][trip["driver"]]
    truck["miles"] += leg["meters"] / 1609.344
    trip["miles"] = trip.get("miles", 0.0) + leg["meters"] / 1609.344
    drv["drive_ms"] += leg["ms"]
    hos = world.desk["hos"]
    if drv["drive_ms"] > hos["max_driving_hours"] * HOUR_MS:
        _violation(state, trip, "driving", f"{drv['name']} has driven {drv['drive_ms'] / HOUR_MS:.1f} h, over the "
                   f"{hos['max_driving_hours']} h driving limit", t)
    if drv["duty_start"] is not None and t > drv["duty_start"] + hos["max_duty_hours"] * HOUR_MS:
        _violation(state, trip, "duty", f"{drv['name']} drove after the {hos['max_duty_hours']}th hour on duty "
                   f"(on duty since {world.hhmm(drv['duty_start'])})", t)


def _violation(state, trip, kind, text, t):
    if any(v["driver"] == trip["driver"] and v["kind"] == kind for v in state["violations"]):
        return
    v = {"kind": kind, "driver": trip["driver"], "trip": trip["name"], "vehicle": trip["vehicle"], "text": text, "t": t}
    state["violations"].append(v)
    state["drivers"][trip["driver"]]["violations"].append(v)


def _moving(truck, leg, t):
    truck["leg"] = {"from": leg["from"], "to": leg["to"], "depart": t, "arrive": t + leg["ms"]}


def _step(world: World, state: dict, trip: dict, step: dict) -> list:
    truck, drv, t, kind = state["trucks"][trip["vehicle"]], state["drivers"][trip["driver"]], step["t"], step["kind"]
    name = trip["name"]
    if kind == "depart":
        trip["status"] = "en route"
        truck.update(status="to terminal", trip=name)
        start = trip["start"]
        drv["duty_start"] = start if drv["duty_start"] is None else min(drv["duty_start"], start)
        _moving(truck, step["leg"], t)
        return []
    if kind in ("depart_stop", "depart_home"):
        truck["status"] = "to yard" if kind == "depart_home" else "to stop"
        _moving(truck, step["leg"], t)
        return []
    if kind == "arrive_rack":
        _drive(world, state, trip, step["leg"], t)
        truck.update(at=trip["terminal"], status="at rack", leg=None)
        return []
    if kind == "loaded":
        return _load(world, state, trip, t)
    if kind == "arrive":
        _drive(world, state, trip, step["leg"], t)
        truck.update(at=trip["stops"][step["i"]]["site"], status="unloading", leg=None)
        return []
    if kind == "delivered":
        return _deliver(world, state, trip, step["i"], t)
    if kind == "home":
        _drive(world, state, trip, step["leg"], t)
        truck.update(at=step["leg"]["to"], status="idle", trip=None, leg=None)
        drv["duty_ms"] += t - trip["start"]
        was = trip["status"]
        trip["status"] = "done" if was in ("en route",) else "returned"
        got = sum(d["qty"] for d in trip["delivered"])
        where = ", ".join(sorted({d["site"] for d in trip["delivered"]})) or "nowhere"
        left = {k: round(v) for k, v in truck["onboard"].items() if v > 0.5}
        text = (f"{trip['vehicle']} ({trip['driver_name']}) is back at the yard at {world.hhmm(t)} after {name}: "
                f"delivered {gal(got)} to {where}" + (f"; still on board {left}" if left else "") + ".")
        return [{"kind": _alert_kind(world, t), "text": text,
                 "data": {"trip": name, "vehicle": trip["vehicle"], "delivered_gal": got}}]
    return []


def _load(world: World, state: dict, trip: dict, t: int) -> list:
    truck, term = state["trucks"][trip["vehicle"]], state["terminals"][trip["terminal"]]
    loadable, fits = fit(compartments(world, trip["vehicle"]), trip["planned"])
    if not fits:
        _violation(state, trip, "capacity", f"{trip['name']} planned {gal(sum(trip['planned'].values()))} "
                   f"({', '.join(f'{k} {gal(v)}' for k, v in trip['planned'].items())}), more than "
                   f"{trip['vehicle']}'s compartments hold", t)
    lifted, short = {}, []
    for item, want in sorted(loadable.items()):
        have = term["alloc"].get(item, 0.0)
        got = max(0.0, min(want, have))
        if got > 0:
            lifted[item] = got
            term["alloc"][item] = have - got
            term["lifted"][item] = term["lifted"].get(item, 0.0) + got
        if got < trip["planned"][item] - 0.5:
            short.append(f"{item} {gal(got)} of {gal(trip['planned'][item])}")
    trip["lifted"] = lifted
    truck["onboard"] = {k: truck["onboard"].get(k, 0.0) + v for k, v in lifted.items()}
    truck["status"] = "loaded"
    terminal = world.terminal(trip["terminal"])
    events = []
    if lifted:
        state["lifts"].append({"trip": trip["name"], "terminal": trip["terminal"], "vehicle": trip["vehicle"],
                               "t": t, "items": lifted})
        doc = {"doctype": "Stock Entry", "stock_entry_type": "Material Transfer", "company": world.company,
               "posting_date": world.local(t).strftime("%Y-%m-%d"), "posting_time": world.local(t).strftime("%H:%M:%S"),
               "set_posting_time": 1, "docstatus": 1,
               "remarks": f"Rack lift for {trip['name']} at {terminal['name']} (world posting from the terminal's BOL)",
               "items": [{"item_code": k, "qty": round(v, 1), "s_warehouse": world.warehouse(terminal["warehouse_name"]),
                          "t_warehouse": world.warehouse(world.vehicle(trip["vehicle"])["warehouse_name"])}
                         for k, v in sorted(lifted.items())]}
        events.append({"kind": "erp_post", "text": f"BOL: {trip['vehicle']} lifted "
                       f"{', '.join(f'{k} {gal(v)}' for k, v in sorted(lifted.items()))} at {terminal['name']}",
                       "data": {"doc": doc}})
    if short:
        out = any(term["alloc"].get(i, 0) <= 0.5 for i in trip["planned"])
        why = "the terminal's allocation for the product is used up" if out else "the compartments are full"
        text = (f"Rack {terminal['name']} {world.hhmm(t)}: {trip['vehicle']} for {trip['name']} lifted only "
                f"{'; '.join(short)} ({why}).")
        if not lifted:
            text += " Nothing to deliver: the truck is heading back to the yard."
        events.append({"kind": _alert_kind(world, t), "text": text, "data": {"trip": trip["name"], "short": short}})
    if not lifted:
        bail = trip["bail"]
        trip["steps"] = trip["steps"][:trip["next"]] + [{"t": t, "kind": "depart_home", "leg": bail},
                                                         {"t": t + bail["ms"], "kind": "home", "leg": bail}]
        trip["end"] = t + bail["ms"]
        trip["status"] = "returning empty"
        state["trucks"][trip["vehicle"]]["free_ms"] = trip["end"]
        state["drivers"][trip["driver"]]["free_ms"] = trip["end"]
    return events


def _deliver(world: World, state: dict, trip: dict, i: int, t: int) -> list:
    truck, stop = state["trucks"][trip["vehicle"]], trip["stops"][i]
    limit = world.desk["operations"]["fill_limit_pct"] / 100.0
    got = []
    for it in stop["items"]:
        key = tank_key(stop["site"], it["item_code"])
        tank = state["tanks"].get(key)
        on = truck["onboard"].get(it["item_code"], 0.0)
        room = max(0.0, tank["capacity"] * limit - tank["level"]) if tank else 0.0
        qty = max(0.0, min(it["qty"], on, room))
        if qty > 0:
            tank["level"] += qty
            tank["delivered_gal"] += qty
            if tank["dry_since"] is not None:
                tank["dry_since"] = None
            if _pct(tank["level"], tank["capacity"]) >= world.desk["operations"]["low_level_pct"]:
                tank["low_alarm"] = False
            tank["dry_alarm"] = False
            truck["onboard"][it["item_code"]] = on - qty
        rec = {"trip": trip["name"], "site": stop["site"], "item": it["item_code"], "qty": round(qty, 1),
               "planned": it["qty"], "t": t, "delivery_note": stop.get("delivery_note"),
               "why_short": None if qty >= it["qty"] - 0.5 else
               ("no such tank at the site" if tank is None else "not on the truck" if on < it["qty"] - 0.5
                else "the tank was full")}
        trip["delivered"].append(rec)
        state["deliveries"].append(rec)
        got.append(rec)
    stop["visited"] = True
    rows = [{**(s.get("erp_row") or {"name": s["row"], "customer": s.get("customer"), "address": s["address"],
                                     "delivery_note": s.get("delivery_note")}),
             "visited": 1 if s.get("visited") else 0} for s in trip["stops"] if s.get("row")]
    events = []
    if rows:
        events.append({"kind": "stop_visited", "text": f"{trip['vehicle']} delivered at {stop['site']} "
                       f"({', '.join(f'{r['item']} {gal(r['qty'])}' for r in got)})",
                       "data": {"doctype": "Delivery Trip", "name": trip["name"], "fields": {"delivery_stops": rows}}})
    return events


def _poll(world: World, state: dict, t: int) -> list:
    """The tank monitors' report: tanks that ran dry or fell below the low level since the last one."""
    low_pct = world.desk["operations"]["low_level_pct"]
    dry, low = [], []
    for key in sorted(state["tanks"]):
        tank = state["tanks"][key]
        if tank["level"] <= 0.5 and not tank["dry_alarm"]:
            tank["dry_alarm"] = tank["low_alarm"] = True
            dry.append(f"{key} ran dry" + (" (priority customer)" if world.is_priority(tank["site"]) else ""))
        elif _pct(tank["level"], tank["capacity"]) < low_pct and not tank["low_alarm"]:
            tank["low_alarm"] = True
            left = hours_left(world, state, tank)
            low.append(f"{key} at {_pct(tank['level'], tank['capacity']):.0f}% ({gal(tank['level'])}, about "
                       f"{left} h of sales left)" + (" (priority customer)" if world.is_priority(tank["site"]) else ""))
    if not dry and not low:
        return []
    text = f"Tank monitors {world.hhmm(t)}: " + "; ".join(dry + low) + "."
    return [{"kind": _alert_kind(world, t), "text": text, "data": {"dry": dry, "low": low}}]


def run(world: World, state: dict, to_ms: int, extra=None) -> list:
    """Runs the state to `to_ms`. `extra(state, t)` (the part's scheduled disruptions) is consulted for its own
    times: `extra.next(state)` and `extra.fire(state, t) -> events`."""
    events = []
    while True:
        times = [x for x in (next_time(world, state), extra.next(state) if extra else None) if x is not None]
        t = min(times) if times else None
        if t is None or t > to_ms:
            break
        t = max(t, state["clock_ms"])
        sell_to(world, state, t)
        if extra:
            events += extra.fire(state, t)
        events += process(world, state, t)
    sell_to(world, state, max(to_ms, state["clock_ms"]))
    return events


# -- money and outcomes -------------------------------------------------------------------------------------------

def outcome(world: World, state: dict) -> dict:
    """The day's figures so far: dry time, lost gallons, miles, and the cost lines in dollars."""
    c = world.desk["costs"]
    tanks = state["tanks"].values()
    dry_h = sum(t["dry_ms"] for t in tanks) / HOUR_MS
    prio_dry_h = sum(t["dry_ms"] for t in tanks if world.is_priority(t["site"])) / HOUR_MS
    lost = sum(t["lost_gal"] for t in tanks)
    miles = sum(tr["miles"] for tr in state["trucks"].values())
    duty_h = {d: v["duty_ms"] / HOUR_MS for d, v in state["drivers"].items()}
    ot_h = sum(max(0.0, h - c["overtime_after_hours"]) for h in duty_h.values())
    labor = sum(duty_h.values()) * c["driver_wage_usd_per_hour"] + ot_h * c["driver_wage_usd_per_hour"] * (
        c["overtime_multiplier"] - 1)
    premium = sum(p["premium_usd"] for p in state["spot"])
    lines = {"operating_usd": round(miles * c["per_mile_usd"], 2), "labor_usd": round(labor, 2),
             "spot_premium_usd": round(premium, 2), "lost_margin_usd": round(lost * c["lost_margin_usd_per_gal"], 2),
             "priority_dry_usd": round(prio_dry_h * c["priority_dry_usd_per_hour"], 2)}
    delivered = sum(d["qty"] for d in state["deliveries"])
    return {"tank_hours_dry": round(dry_h, 2), "priority_tank_hours_dry": round(prio_dry_h, 2),
            "lost_gal": round(lost, 1), "delivered_gal": round(delivered, 1), "miles": round(miles, 1),
            "overtime_hours": round(ot_h, 2), "violations": len(state["violations"]),
            "dry_tanks_now": sum(1 for t in tanks if t["level"] <= 0.5), **lines,
            "total_cost_usd": round(sum(lines.values()), 2)}


def baseline(world: World, state: dict, extra=None) -> dict:
    """The day as it ends if nobody changes the plan: a copy of the state run to the horizon, events dropped."""
    copy_ = copy.deepcopy(state)
    run(world, copy_, world.horizon_ms, extra)
    return outcome(world, copy_)


def ceil_minute(ms: int) -> int:
    return int(math.ceil(ms / MIN_MS) * MIN_MS)
