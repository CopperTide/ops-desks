"""Test helpers: the repo's paths, the scenario's disruption as shaked hands it to the OMS, and a generic triage plan
(no order ids in code: it works from the world's data)."""
import copy
from pathlib import Path

import yaml

from fulfillment import model
from fulfillment.world import World

REPO = Path(__file__).resolve().parents[3]
WORLD = REPO / "worlds" / "dc-shift"
SCENARIO = REPO / "scenarios" / "supplier-slip.yaml"


def scenario_disruptions(world: World) -> list:
    """The scenario's timed events as `experiments.deploy` appends them to the setup call (`HH:MM` on the shift's
    day)."""
    sc = yaml.safe_load(SCENARIO.read_text())
    out = []
    for e in sc["events"]:
        at, known = e.get("at", e.get("known_at")), e.get("known_at", e.get("at"))
        ms = [world.ms(world.start.replace(hour=int(t[:2]), minute=int(t[3:]))) for t in (at, known)]
        out.append({"id": "event", "at": at, "known_at": known, "at_ms": ms[0], "known_at_ms": ms[1],
                    "do": e["do"], "text": e["name"]})
    return out


def known_ms(slip) -> int:
    return max(d["known_at_ms"] for d in slip)


def triage(world: World, s: dict, kinds: dict) -> None:
    """A plain operator's plan: for each SKU that is short, give the stock on hand to the orders whose lateness
    costs most per case, then book every order still late on the service that lowers its cost most."""
    for sku in world.skus:
        late = [oid for oid, o in world.orders.items() if o.sku == sku and _late(world, s, kinds, oid)]
        if not late:
            continue
        mine = [oid for oid, o in world.orders.items() if o.sku == sku and model.open_cases(world, s, oid)]
        for oid in mine:
            if s["orders"][oid]["allocated"]:
                model.release(world, s, oid, s["orders"][oid]["allocated"])
        rank = sorted(mine, key=lambda oid: (-world.penalty_per_day(oid) / world.orders[oid].cases,
                                             world.orders[oid].due))
        for oid in rank:
            need = model.open_cases(world, s, oid)
            if need <= model.available(world, s, sku):
                model.allocate(world, s, oid, need)
    for oid in world.orders:
        if model.open_cases(world, s, oid) and _late(world, s, kinds, oid):
            best = min(world.services, key=lambda sv: _cost_with(world, s, kinds, oid, sv))
            model.book(world, s, oid, best)


def _late(world, s, kinds, oid) -> bool:
    return model.outcome(world, model.projected(world, s, kinds))["orders"][oid]["days_late"] > 0


def _cost_with(world, s, kinds, oid, service) -> float:
    trial = copy.deepcopy(s)
    trial["orders"][oid]["service"] = service
    r = model.outcome(world, model.projected(world, trial, kinds))["orders"][oid]
    return r["penalty"] + r["shipping"]
