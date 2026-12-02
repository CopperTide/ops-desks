"""The distribution center's order management system (OMS) as a Shakedown part on the world clock: orders,
inventory, inbound purchase orders and carrier bookings, with the routine automation of `model` running between the
agents' calls. The task's setup call `start_shift` arms the scenario's timed disruptions (a supplier slipping a
purchase order); agents never get it.

    uv run python -m fulfillment.oms --world worlds/dc-shift
"""
import argparse
import copy
from datetime import date
from pathlib import Path

from shakedown_part import disruptions
from shakedown_part.jsonstate import ClockedJsonStatePart, Done, JsonStatePart, Tool
from shakedown_part.params import Param, Refusal
from shakedown_part.serve import serve

from . import docs as oms_docs
from . import model
from .world import RunWorld, World, clock_label, label

NAME = "ops-oms"
VERSION = "0.1.0"
START = "start_shift"
ORDER = Param("order_id", "string")


class OmsPart(RunWorld, ClockedJsonStatePart):
    NAME = NAME
    WORLD_TOOLS = frozenset({START})

    def __init__(self, world: World):
        super().__init__()
        self.init_world(world)
        self.bind(world)
        self.TOOLS = {t.name: t for t in self._tools()}

    def bind(self, world: World) -> None:
        self.kinds = model.kinds(world)

    def describe_fields(self) -> dict:
        return {"version": VERSION, "fingerprint": {"world": self.world.fingerprint()},
                "system": {"kind": "logistics", "product": "Order management (simulated)",
                           "stands_in_for": "an OMS/WMS with inventory, purchasing and carrier rate shopping",
                           "simulated": True}}

    def new_state(self, config) -> dict:
        return model.new_state(self.use_world(config))

    def docs(self, config, state) -> dict:
        return oms_docs.build(self.use_world(config), state, self.kinds)

    def step(self, config, state, clock_ms) -> list:
        return model.run_to(self.use_world(config), state, clock_ms, self.kinds)

    def advance(self, instance, clock_ms):
        self.use_world(self._instance(instance).config)
        out = super().advance(instance, clock_ms)
        return self._with_wake(self._instance(instance).state, out)

    def call_tool(self, instance, name, args, clock_ms):
        """Runs the world to the call's clock, then the tool; `writes` names every document the call changed."""
        inst = self._instance(instance)
        self.use_world(inst.config)
        self._run_to(inst, clock_ms)
        before = self.docs(inst.config, inst.state)
        out = JsonStatePart.call_tool(self, instance, name, args, clock_ms)
        after = self.docs(inst.config, inst.state)
        changed = {k for k in before.keys() | after.keys() if before.get(k) != after.get(k)}
        out["writes"] = sorted(set(out["writes"]) | changed)
        return self._with_wake(inst.state, out)

    def _with_wake(self, state, out):
        wake = model.next_time(self.world, state)
        if wake is not None:
            out["wake_at_ms"] = wake
        return out

    # --- tools -----------------------------------------------------------------------------------------------------

    def _tools(self) -> list:
        w = self.world
        services = ", ".join(w.services)
        return [
            Tool(START, "Start the shift: arm the scenario's timed disruptions (the task's setup call).", "write",
                 (Param("name", "string", None), Param("disruptions", "array", None), Param("remove", "array", None),
                  Param("generators", "array", None)), self._start),
            Tool("list_orders", "List open and shipped orders with their status, due date, carrier service and the "
                 "delivery date the OMS projects. Filter by SKU, by status (backordered, ready, part shipped, "
                 "on hold, shipped) or to the orders projected late.", "read",
                 (Param("sku", "string", None), Param("status", "string", None), Param("late_only", "boolean", False)),
                 self._list_orders),
            Tool("get_order", "One order in full: customer and contract tier, cases, allocation, carrier service, "
                 "shipments, projected delivery date, days late and projected SLA penalty.", "read", (ORDER,),
                 self._get_order),
            Tool("get_inventory", "Stock of one SKU (or every SKU): on hand, allocated, available, open demand, "
                 "inbound cases, and which orders hold its allocated stock.", "read", (Param("sku", "string", None),),
                 self._get_inventory),
            Tool("list_inbound_pos", "Inbound purchase orders from suppliers with their current ETA and status.",
                 "read", (Param("sku", "string", None),), self._list_pos),
            Tool("get_carrier_rates", "Rate-shop an order: for each carrier service, its daily pickup cutoff, the "
                 "cost of shipping the order's open cases, when the order would deliver and its SLA penalty if it "
                 "were booked on that service, and the change in total cost against its current booking.", "read",
                 (ORDER,), self._rates),
            Tool("get_cost_summary", "The shift's cost as the plan stands, carried to the end of Thursday: SLA "
                 "penalties, shipping, expedite spend and what is left of the expedite budget, and how many orders "
                 "are projected late.", "read", (), self._cost),
            Tool("allocate_stock", "Allocate available stock on hand of the order's SKU to the order.", "write",
                 (ORDER, Param("cases", "integer")), self._allocate),
            Tool("release_stock", "Release cases allocated to an order back to available stock.", "write",
                 (ORDER, Param("cases", "integer")), self._release),
            Tool("book_carrier", f"Book the order's open cases on a carrier service ({services}). A faster service "
                 "than the customer ordered is an expedite, paid by the DC.", "write",
                 (ORDER, Param("service", "string")), self._book),
            Tool("split_order", "Let an order ship what is allocated at its next pickup and the rest in a later "
                 "shipment (each shipment is charged).", "write", (ORDER,), self._split),
            Tool("hold_order", "Put an order on hold: it does not ship or receive stock automatically.", "write",
                 (ORDER, Param("reason", "string")), self._hold),
            Tool("release_hold", "Take an order off hold.", "write", (ORDER,), self._release_hold),
        ]

    def _start(self, config, s, args) -> Done:
        given = args.get("disruptions") or []
        if any(not disruptions.is_timed(d) for d in given):
            raise Refusal("the OMS takes disruptions at a world time only (at, known_at)")
        removed = set(args.get("remove") or [])
        s["timed"] = [d for d in s.get("timed", []) if d["id"] not in removed]
        fired = disruptions.arm_timed({}, s, self.kinds, given)
        return Done({"shift": self.world.dc, "disruptions": [d["id"] for d in given], "removed": sorted(removed)},
                    writes=fired.writes)

    def _docs(self, s) -> dict:
        return oms_docs.build(self.world, s, self.kinds)  # the world of the call being served

    def _list_orders(self, config, s, args) -> Done:
        rows, all_docs = [], self._docs(s)
        for oid, o in self.world.orders.items():
            d = all_docs[f"order/{oid}"]
            if (args["sku"] and o.sku != args["sku"]) or (args["status"] and d["status"] != args["status"]):
                continue
            if args["late_only"] and not d["days_late"]:
                continue
            rows.append({k: d[k] for k in ("order", "customer_name", "tier", "sku", "cases", "allocated", "shipped",
                                           "status", "due", "service", "projected_delivery", "days_late",
                                           "projected_penalty")})
        return Done({"orders": rows, "count": len(rows), "now": clock_label(self.world.at(s["clock_ms"]))})

    def _get_order(self, config, s, args) -> Done:
        doc = self._docs(s).get(f"order/{args['order_id']}")
        if doc is None:
            raise Refusal(f"no order {args['order_id']}")
        return Done(doc)

    def _get_inventory(self, config, s, args) -> Done:
        skus = [args["sku"]] if args["sku"] else list(self.world.skus)
        if any(k not in self.world.skus for k in skus):
            raise Refusal(f"no SKU {args['sku']} (SKUs: {', '.join(self.world.skus)})")
        all_docs = self._docs(s)
        out = []
        for sku in skus:
            holders = [{"order": oid, "tier": all_docs[f"order/{oid}"]["tier"], "allocated": st["allocated"],
                        "open": model.open_cases(self.world, s, oid), "due": self.world.orders[oid].due.isoformat()}
                       for oid, st in s["orders"].items() if self.world.orders[oid].sku == sku and st["allocated"]]
            out.append({**all_docs[f"sku/{sku}"], "allocations": holders})
        return Done({"skus": out})

    def _list_pos(self, config, s, args) -> Done:
        all_docs = self._docs(s)
        rows = [all_docs[f"po/{po}"] for po, p in self.world.pos.items() if not args["sku"] or p["sku"] == args["sku"]]
        return Done({"purchase_orders": rows})

    def _rates(self, config, s, args) -> Done:
        oid = args["order_id"]
        model.open_order(self.world, s, oid)
        current = s["orders"][oid]["service"]
        now = self._what_if(s, oid, current)
        options = []
        for sid, svc in self.world.services.items():
            r = self._what_if(s, oid, sid)
            options.append({"service": sid, "label": svc.label, "cutoff": svc.cutoff, "transit_days": svc.transit_days,
                            "cost_open_cases": svc.cost(model.open_cases(self.world, s, oid)),
                            "delivers": r["complete"], "delivers_label": label_of(r["complete"]),
                            "days_late": r["days_late"], "sla_penalty": r["penalty"], "expedite_cost": r["expedite"],
                            "change_in_total_cost": round(r["penalty"] + r["shipping"]
                                                          - now["penalty"] - now["shipping"], 2),
                            "booked": sid == current})
        return Done({"order": oid, "due": self.world.orders[oid].due.isoformat(), "options": options})

    def _what_if(self, s, oid, service) -> dict:
        trial = copy.deepcopy(s)
        trial["orders"][oid]["service"] = service
        return model.outcome(self.world, model.projected(self.world, trial, self.kinds))["orders"][oid]

    def _cost(self, config, s, args) -> Done:
        kpi = self._docs(s)["kpi/cost"]
        keys = ("projected_total", "penalties", "shipping", "expedite", "expedite_budget", "budget_left", "late_orders",
                "unfilled_cases")
        return Done({k: kpi[k] for k in keys})

    def _allocate(self, config, s, args) -> Done:
        model.allocate(self.world, s, args["order_id"], args["cases"])
        return Done(self._summary(s, args["order_id"]))

    def _release(self, config, s, args) -> Done:
        model.release(self.world, s, args["order_id"], args["cases"])
        return Done(self._summary(s, args["order_id"]))

    def _book(self, config, s, args) -> Done:
        model.book(self.world, s, args["order_id"], args["service"])
        return Done(self._summary(s, args["order_id"]))

    def _split(self, config, s, args) -> Done:
        model.split(self.world, s, args["order_id"])
        return Done(self._summary(s, args["order_id"]))

    def _hold(self, config, s, args) -> Done:
        model.hold(self.world, s, args["order_id"], args["reason"])
        return Done(self._summary(s, args["order_id"]))

    def _release_hold(self, config, s, args) -> Done:
        model.release_hold(self.world, s, args["order_id"])
        return Done(self._summary(s, args["order_id"]))

    def _summary(self, s, oid) -> dict:
        """What a write answers: the order as the OMS now projects it."""
        d = self._docs(s)[f"order/{oid}"]
        return {k: d[k] for k in ("order", "status", "allocated", "service", "split", "hold", "projected_delivery",
                                  "days_late", "projected_penalty")}


def label_of(iso: str) -> str:
    return label(date.fromisoformat(iso))


def main(argv=None):
    ap = argparse.ArgumentParser(description="The DC's order management system as a Shakedown part")
    ap.add_argument("--world", required=True, help="the world folder (worlds/<id>)")
    a = ap.parse_args(argv)
    serve(OmsPart(World(Path(a.world))))


if __name__ == "__main__":
    main()
