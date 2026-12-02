"""The distribution center's order management as pure functions over one JSON state.

The state holds what changes: the clock, each order's allocation, service, hold and shipments, each SKU's stock on
hand, each inbound purchase order's ETA, and the scheduled disruptions (`shakedown_part.disruptions`). What does not
change (customers, order lines, prices) is the `World`.

The OMS's routine automation runs on the world clock, event by event, so how the clock is advanced never changes the
state (docs/protocol.md, "Clock contract"):

- a purchase order is received at its ETA, and its cases are allocated to the open orders of its SKU, oldest order
  first (FIFO);
- each carrier service picks up once a day at its cutoff: every order booked on it that is not on hold and is fully
  allocated (or split, then whatever is allocated) ships, and arrives `transit_days` later.

At the shift's start the stock on hand is allocated the same way, FIFO. Everything else is the agents' to decide.
"""
import copy
from datetime import date, timedelta

from shakedown_part import disruptions
from shakedown_part.disruptions import Kind
from shakedown_part.jsonstate import Denied
from shakedown_part.params import Refusal

from .world import World

HOUR_MS = 3_600_000


# --- the state ----------------------------------------------------------------------------------------------------

def new_state(world: World) -> dict:
    s = {"clock_ms": 0, "denials": [],
         "stock": {sku: {"on_hand": v["on_hand"]} for sku, v in world.skus.items()},
         "pos": {po: {"eta_ms": p["eta_ms"], "received_ms": None, "delayed_hours": 0} for po, p in world.pos.items()},
         "orders": {oid: {"allocated": 0, "service": o.service, "hold": None, "split": False, "shipments": []}
                    for oid, o in world.orders.items()}}
    for sku in world.skus:
        auto_allocate(world, s, sku)
    return s


def shipped(s: dict, oid: str) -> int:
    return sum(x["cases"] for x in s["orders"][oid]["shipments"])


def open_cases(world: World, s: dict, oid: str) -> int:
    """Cases of the order not shipped yet."""
    return world.orders[oid].cases - shipped(s, oid)


def allocated(world: World, s: dict, sku: str) -> int:
    return sum(st["allocated"] for oid, st in s["orders"].items() if world.orders[oid].sku == sku)


def available(world: World, s: dict, sku: str) -> int:
    return s["stock"][sku]["on_hand"] - allocated(world, s, sku)


def auto_allocate(world: World, s: dict, sku: str) -> None:
    """Gives the SKU's free stock to its open orders, oldest first, skipping orders on hold."""
    free = available(world, s, sku)
    for oid, o in world.orders.items():
        st = s["orders"][oid]
        if free <= 0:
            return
        if o.sku != sku or st["hold"]:
            continue
        give = min(free, open_cases(world, s, oid) - st["allocated"])
        if give > 0:
            st["allocated"] += give
            free -= give


# --- disruptions --------------------------------------------------------------------------------------------------

def kinds(world: World) -> dict:
    """The disruptions a scenario may schedule on the OMS (`do.kind`)."""
    def check(config, do):
        if do["po"] not in world.pos:
            raise Refusal(f"no purchase order {do['po']} (known: {', '.join(world.pos)})")

    def apply(config, s, do):
        p = s["pos"][do["po"]]
        if p["received_ms"] is None:
            p["eta_ms"] += do["hours"] * HOUR_MS
            p["delayed_hours"] += do["hours"]
        return [f"po/{do['po']}"]

    return {"po_delay": Kind({"po": "string", "hours": "integer"}, apply, check)}


# --- the clock ----------------------------------------------------------------------------------------------------

def next_time(world: World, s: dict):
    """The branch clock of the next thing the world has scheduled (a receipt, a pickup, a disruption), or None."""
    now = s["clock_ms"]
    times = [p["eta_ms"] for p in s["pos"].values() if p["received_ms"] is None]
    times += [t for t, _ in world.pickups() if t > now]
    wake = disruptions.next_wake(s)
    if wake is not None:
        times.append(wake)
    return max(min(times), now) if times else None


def run_to(world: World, s: dict, to_ms: int, kinds_: dict) -> list:
    """Runs the world from its clock to `to_ms`, event by event; the world events on the way."""
    events = []
    while (t := next_time(world, s)) is not None and t <= to_ms:
        events += _events_at(world, s, t, kinds_)
        s["clock_ms"] = t
    s["clock_ms"] = max(s["clock_ms"], to_ms)
    return events


def _events_at(world: World, s: dict, t: int, kinds_: dict) -> list:
    events = disruptions.fire_timed({}, s, kinds_, t).events
    for po in sorted(s["pos"], key=lambda p: (s["pos"][p]["eta_ms"], p)):
        if s["pos"][po]["received_ms"] is None and s["pos"][po]["eta_ms"] <= t:
            events.append(_receive(world, s, po, t))
    for ms, service in world.pickups():
        if ms == t and ms > s["clock_ms"]:
            events += _pickup(world, s, service, t)
    return events


def _receive(world: World, s: dict, po: str, t: int) -> dict:
    p, data = s["pos"][po], world.pos[po]
    p["received_ms"] = t
    s["stock"][data["sku"]]["on_hand"] += data["cases"]
    auto_allocate(world, s, data["sku"])
    return {"kind": "receipt", "text": f"{po} received: {data['cases']} cases of {data['sku']}",
            "data": {"po": po, "sku": data["sku"], "cases": data["cases"]}}


def _pickup(world: World, s: dict, service: str, t: int) -> list:
    svc, day = world.services[service], world.day(t)
    loads = []
    for oid, o in world.orders.items():
        st = s["orders"][oid]
        if st["service"] != service or st["hold"] or st["allocated"] <= 0:
            continue
        if not st["split"] and st["allocated"] < open_cases(world, s, oid):
            continue
        loads.append(_ship(world, s, oid, day))
    if not loads:
        return []
    cases, n = sum(x["cases"] for x in loads), len(loads)
    return [{"kind": "pickup", "text": f"{svc.label} pickup: {n} order{'' if n == 1 else 's'}, {cases} cases",
             "data": {"service": service, "orders": [x["order"] for x in loads], "cases": cases}}]


def _ship(world: World, s: dict, oid: str, day: date) -> dict:
    o, st = world.orders[oid], s["orders"][oid]
    cases, svc = st["allocated"], world.services[st["service"]]
    cost = svc.cost(cases)
    extra = round(cost - world.services[o.service].cost(cases), 2) if world.faster(st["service"], o.service) else 0.0
    shipment = {"order": oid, "cases": cases, "service": st["service"], "ship_date": day.isoformat(),
                "delivery_date": (day + timedelta(days=svc.transit_days)).isoformat(), "cost": cost, "expedite": extra}
    st["shipments"].append(shipment)
    st["allocated"] = 0
    s["stock"][o.sku]["on_hand"] -= cases
    return shipment


# --- what the agents do -------------------------------------------------------------------------------------------

def open_order(world: World, s: dict, oid: str) -> dict:
    if oid not in world.orders:
        raise Refusal(f"no order {oid}")
    if open_cases(world, s, oid) == 0:
        raise Refusal(f"{oid} has shipped in full")
    return s["orders"][oid]


def allocate(world: World, s: dict, oid: str, cases: int) -> None:
    st, o = open_order(world, s, oid), world.orders[oid]
    need = open_cases(world, s, oid) - st["allocated"]
    if cases <= 0 or cases > need:
        raise Refusal(f"{oid} needs {need} more cases; allocate between 1 and {need}")
    free = available(world, s, o.sku)
    if cases > free:
        raise Denied({"order": oid, "sku": o.sku, "asked": cases, "available": free},
                     f"allocation of {cases} cases of {o.sku} to {oid} refused: {free} available")
    st["allocated"] += cases


def release(world: World, s: dict, oid: str, cases: int) -> None:
    st = open_order(world, s, oid)
    if cases <= 0 or cases > st["allocated"]:
        raise Refusal(f"{oid} has {st['allocated']} cases allocated; release between 1 and {st['allocated']}")
    st["allocated"] -= cases


def book(world: World, s: dict, oid: str, service: str) -> None:
    st = open_order(world, s, oid)
    if service not in world.services:
        raise Refusal(f"no carrier service {service} (services: {', '.join(world.services)})")
    st["service"] = service


def split(world: World, s: dict, oid: str) -> None:
    open_order(world, s, oid)["split"] = True


def hold(world: World, s: dict, oid: str, reason: str) -> None:
    st = open_order(world, s, oid)
    if not reason.strip():
        raise Refusal("give a reason for the hold")
    st["hold"] = reason.strip()


def release_hold(world: World, s: dict, oid: str) -> None:
    st = open_order(world, s, oid)
    if not st["hold"]:
        raise Refusal(f"{oid} is not on hold")
    st["hold"] = None


# --- outcomes -----------------------------------------------------------------------------------------------------

def projected(world: World, s: dict, kinds_: dict) -> dict:
    """The state at the horizon if nobody changes anything from here, by what the world knows now: disruptions it
    has not learnt of yet are left out, so a projection never reveals one early."""
    p = copy.deepcopy(s)
    p["timed"] = [d for d in p.get("timed", []) if d["known"]]
    run_to(world, p, world.horizon_ms, kinds_)
    return p


def baseline(world: World, s: dict, kinds_: dict) -> dict:
    """The routine automation alone from the shift's start (FIFO allocation, the services customers ordered, no
    holds or splits), meeting the disruptions the world knows of by now: the do-nothing day to beat."""
    b = new_state(world)
    known = [d for d in s.get("timed", []) if d["known"]]
    b["timed"] = [{**copy.deepcopy(d), "known": False, "applied": False} for d in known]
    run_to(world, b, world.horizon_ms, kinds_)
    return b


def outcome(world: World, end: dict) -> dict:
    """Each order's result and the totals, for a state at the horizon. Cases still unshipped count as shipping on
    the slowest service the next morning (`unfilled`)."""
    orders = {oid: _order_outcome(world, end, oid) for oid in world.orders}
    vals = orders.values()
    totals = {"penalties": sum(r["penalty"] for r in vals), "shipping": sum(r["shipping"] for r in vals),
              "expedite": sum(r["expedite"] for r in vals), "unfilled_cases": sum(r["unfilled"] for r in vals),
              "late_orders": sum(1 for r in vals if r["days_late"] > 0)}
    totals = {k: round(v, 2) for k, v in totals.items()}
    totals["total"] = round(totals["penalties"] + totals["shipping"], 2)
    return {"orders": orders, "totals": totals}


def _order_outcome(world: World, end: dict, oid: str) -> dict:
    o = world.orders[oid]
    parts = [(date.fromisoformat(x["delivery_date"]), x["cases"], x["cost"], x["expedite"])
             for x in end["orders"][oid]["shipments"]]
    unfilled = open_cases(world, end, oid)
    if unfilled:
        slow = world.services[world.speed_order[0]]
        day = world.day(world.horizon_ms) + timedelta(days=1 + slow.transit_days)
        parts.append((day, unfilled, slow.cost(unfilled), 0.0))
    rate = world.penalty_per_day(oid)
    penalty = sum(rate * max(0, (d - o.due).days) * c / o.cases for d, c, _, _ in parts)
    complete = max(d for d, *_ in parts)
    return {"complete": complete.isoformat(), "days_late": max(0, (complete - o.due).days),
            "penalty": round(penalty, 2), "shipping": round(sum(p[2] for p in parts), 2),
            "expedite": round(sum(p[3] for p in parts), 2), "unfilled": unfilled}
