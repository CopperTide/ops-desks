"""The field: the customers' tank monitors, the trucks' telematics and the terminals' racks, as one Shakedown part on
the world clock (`fuel-field`). It is what happens outside ERPNext: stations selling fuel, trucks driving real roads
(OSRM) and lifting at the racks, drivers' hours, and the terminals' allocations.

The desk reads it through four tools. The world drives it through four more that agents never get: the task's setup
(`start_day`, which arms the scenario's timed events), and the links from ERPNext and the dispatch manager
(`dispatch_trip` when a Delivery Trip is submitted, `cancel_trip` when one is cancelled, `po_decided` when a spot
Purchase Order is approved or rejected). What it does in ERPNext (rack lifts, stops delivered, a new order, an
allocation change) it reports as events that the world's links post there.

    uv run python -m fueldispatch.field --world worlds/fuel-dispatch
"""
import argparse
import copy
from pathlib import Path

from shakedown_part import disruptions
from shakedown_part.serve import serve as serve_part
from shakedown_part.jsonstate import Done, JsonStatePart, Tool, denials_doc
from shakedown_part.params import Param, Refusal

from . import sim
from .osrm import Osrm, RoutingError
from .world import World

NAME = "fuel-field"
VERSION = "0.1.0"
WORLD_TOOLS = frozenset({"start_day", "dispatch_trip", "cancel_trip", "po_decided"})


class Clock:
    """The part's scheduled disruptions as `sim.run` consults them."""

    def __init__(self, config, kinds):
        self.config, self.kinds = config, kinds

    def next(self, state):
        return disruptions.next_wake(state)

    def fire(self, state, t):
        """The disruptions due at `t`, then the events their effects gave (the kit's timed effects give keys only,
        so an effect puts its own events, such as an ERPNext posting, on `state["emit"]`)."""
        events = disruptions.fire_timed(self.config, state, self.kinds, t).events
        events += state.pop("emit", [])
        return events


class FieldPart(JsonStatePart):
    NAME = NAME
    WORLD_TOOLS = WORLD_TOOLS

    def __init__(self, fallback=None):
        super().__init__()
        self.fallback = fallback
        self._worlds = {}
        self.TOOLS = {t.name: t for t in self._tools()}
        self.DISRUPTIONS = {
            "allocation": disruptions.Kind({"terminal": "string", "item": "string", "gallons": "number"},
                                           self._allocation, self._check_terminal),
            "rack_wait": disruptions.Kind({"terminal": "string", "minutes": "number"}, self._rack_wait,
                                          self._check_terminal),
            "new_order": disruptions.Kind({"order_ref": "string", "site": "string", "items": "array"},
                                          self._new_order),
            "surge": disruptions.Kind({"item": "string", "factor": "number"}, self._surge),
            "tank_rate": disruptions.Kind({"site": "string", "item": "string", "gph": "number"}, self._tank_rate),
            "notice": disruptions.Kind({}, lambda config, state, do: []),
        }

    # -- the world and the clock --------------------------------------------------------------------------------

    def world(self, config) -> World:
        wd = (config or {}).get("world_data") or {}
        key = wd.get("digest") or "fallback"
        if key not in self._worlds:
            self._worlds[key] = World.of(config, self.fallback)
        return self._worlds[key]

    def describe_fields(self):
        try:
            fp = World.of({}, self.fallback).fingerprint() if self.fallback else "world_data"
        except (OSError, ValueError):
            fp = "world_data"
        return {"version": VERSION, "uses_clock": True,
                "fingerprint": {"world": fp, "osrm": Osrm.of({}).fingerprint(), "code": VERSION},
                "system": {"kind": "logistics", "product": "Tank monitors, truck telematics and terminal racks",
                           "simulated": True}}

    def describe(self):
        return {**super().describe(), "uses_clock": True}

    def new_state(self, config):
        world = self.world(config)
        state = sim.new_state(world, 0)
        state.update({"timed": [], "disruptions": [], "denials": [], "baseline": None, "started": False})
        return state

    def start(self, instance, config, seed, clock_ms, from_=None):
        super().start(instance, config, seed, clock_ms, from_)
        if from_ is None:
            self._instance(instance).state["clock_ms"] = clock_ms

    def connect(self, instance):
        """What the benchmark's tools need from this part: the world's data (where its files are)."""
        inst = self._instance(instance)
        return {"world_data": (inst.config or {}).get("world_data")}

    def _run(self, inst, clock_ms) -> list:
        world = self.world(inst.config)
        return sim.run(world, inst.state, clock_ms, Clock(inst.config, self.DISRUPTIONS))

    def _wake(self, inst):
        world = self.world(inst.config)
        times = [t for t in (sim.next_time(world, inst.state), disruptions.next_wake(inst.state)) if t is not None]
        return max(min(times), inst.state["clock_ms"]) if times else None

    def advance(self, instance, clock_ms):
        inst = self._instance(instance)
        before = inst.state["clock_ms"]
        events = self._run(inst, clock_ms)
        out = {"changed": bool(events) or inst.state["clock_ms"] != before, "events": events}
        wake = self._wake(inst)
        if wake is not None:
            out["wake_at_ms"] = wake
        return out

    def call_tool(self, instance, name, args, clock_ms):
        inst = self._instance(instance)
        queued = self._run(inst, clock_ms)
        self._now = clock_ms
        before = self.docs(inst.config, inst.state)
        out = JsonStatePart.call_tool(self, instance, name, args, clock_ms)
        after = self.docs(inst.config, inst.state)
        changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
        out["writes"] = sorted(set(out["writes"]) | set(changed))
        if queued:
            out["events"] = queued + out.get("events", [])
            out["writes"] = sorted(set(out["writes"]) | {"_clock/field"})
        wake = self._wake(inst)
        if wake is not None:
            out["wake_at_ms"] = wake
        return out

    # -- scenario events ----------------------------------------------------------------------------------------

    def _check_terminal(self, config, do):
        if do["terminal"] not in {t["terminal_id"] for t in self.world(config).terminals}:
            raise Refusal(f"unknown terminal {do['terminal']}")

    def _allocation(self, config, state, do):
        world = self.world(config)
        term = state["terminals"][do["terminal"]]
        old = term["alloc"].get(do["item"], 0.0)
        new = max(0.0, float(do["gallons"]))
        term["alloc"][do["item"]] = new
        term["notices"].append({"t": state["clock_ms"], "text": f"{do['item']} allocation now {sim.gal(new)}"})
        if abs(new - old) < 0.5:
            return [f"terminal/{do['terminal']}"]
        t = world.terminal(do["terminal"])
        wh = world.warehouse(t["warehouse_name"])
        local = world.local(state["clock_ms"])
        doc = {"doctype": "Stock Entry", "stock_entry_type": "Material Issue" if new < old else "Material Receipt",
               "company": world.company, "posting_date": local.strftime("%Y-%m-%d"),
               "posting_time": local.strftime("%H:%M:%S"), "set_posting_time": 1, "docstatus": 1,
               "remarks": f"{t['name']}: allocation for {do['item']} changed from {sim.gal(old)} to {sim.gal(new)} "
                          f"(terminal notice, world posting)",
               "items": [{"item_code": do["item"], "qty": round(abs(new - old), 1),
                          ("s_warehouse" if new < old else "t_warehouse"): wh}]}
        ev = {"kind": "erp_post", "text": f"ERPNext: {t['name']} {do['item']} allocation {sim.gal(old)} -> "
              f"{sim.gal(new)}", "data": {"doc": doc}}
        state.setdefault("emit", []).append(ev)
        return [f"terminal/{do['terminal']}"]

    def _rack_wait(self, config, state, do):
        state["terminals"][do["terminal"]]["wait_min"] = float(do["minutes"])
        return [f"terminal/{do['terminal']}"]

    def _surge(self, config, state, do):
        state["surge"][do["item"]] = float(do["factor"])
        return ["kpi/day"]

    def _tank_rate(self, config, state, do):
        key = sim.tank_key(do["site"], do["item"])
        if key not in state["tanks"]:
            raise Refusal(f"no tank {key}")
        state["tanks"][key]["base_gph"] = float(do["gph"])
        return [f"tank/{do['site']}.{do['item']}"]

    def _new_order(self, config, state, do):
        world = self.world(config)
        site = world.site(do["site"])
        prices = {p["item_code"]: p["rate_usd_per_gal"] for p in world.prices if p["kind"] == "sell"}
        day = world.local(state["clock_ms"]).strftime("%Y-%m-%d")
        doc = {"doctype": "Sales Order", "company": world.company, "customer": site["customer"],
               "transaction_date": day, "delivery_date": day, "po_no": do["order_ref"],
               "shipping_address_name": world.address_name(site), "docstatus": 1,
               "items": [{"item_code": it["item_code"], "qty": it["qty"], "rate": prices[it["item_code"]],
                          "delivery_date": day} for it in do["items"]]}
        ev = {"kind": "erp_post", "text": f"ERPNext: new order {do['order_ref']} from {site['customer']}",
              "data": {"doc": doc}}
        state.setdefault("emit", []).append(ev)
        return [f"place/{do['site']}"]

    # -- tools --------------------------------------------------------------------------------------------------

    def _tools(self) -> list:
        trip_item = {"type": "object", "properties": {"item_code": {"type": "string"}, "qty": {"type": "number"}}}
        return [
            Tool("get_tank_levels", "Tank monitor readings now: each customer tank's level, share full, room to the "
                 "fill limit, sales rate an hour and hours until it runs dry at the coming hours' rates. Filter by "
                 "site_id (e.g. S-07, H-01) or below_pct.", "read",
                 (Param("site_id", "string", None), Param("below_pct", "number", None)), self._tank_levels),
            Tool("get_fleet_status", "Truck telematics and driver logs now: where each truck is and what it is doing, "
                 "when it is next free, what it carries, and each driver's driving and on-duty hours used and left "
                 "under the desk's hours-of-service policy.", "read", (), self._fleet),
            Tool("get_rack_status", "The terminals' racks: the distributor's allocation left today per product (what "
                 "a truck can still lift), the wait in line at the rack, and the terminal's notices.", "read", (),
                 self._racks),
            Tool("get_trip_status", "Dispatched Delivery Trips as the trucks run them: timetable (leave, rack, each "
                 "stop, back at the yard), what was lifted and delivered, and anything that went wrong. Give a trip "
                 "name for one trip.", "read", (Param("trip", "string", None),), self._trips),
            Tool("get_desk_policy", "The desk's policy numbers: the agent's Purchase Order limit, hours-of-service "
                 "limits, fill limit, timings at the rack and stops, priority customers, and the cost of a mile, an "
                 "hour, a lost gallon and a priority tank running dry.", "read", (), self._policy),
            Tool("start_day", "Start the day: arm the scenario's timed events (the task's setup call).", "write",
                 (Param("name", "string", None), Param("disruptions", "array", None), Param("remove", "array", None),
                  Param("generators", "array", None)), self._start_day),
            Tool("dispatch_trip", "A submitted Delivery Trip reaches its truck (a link from ERPNext).", "write",
                 (Param("trip", "object"),), self._dispatch),
            Tool("cancel_trip", "A cancelled Delivery Trip is called off (a link from ERPNext).", "write",
                 (Param("name", "string"),), self._cancel),
            Tool("po_decided", "A spot Purchase Order was approved or rejected: an approved one is spot volume to "
                 "lift at its terminal (a link from ERPNext or the dispatch manager).", "write",
                 (Param("po", "string"), Param("approved", "boolean"), Param("note", "string", ""),
                  Param("by", "string", ""), Param("supplier", "string", ""), Param("warehouse", "string", ""),
                  Param("items", "array", None, items=trip_item)), self._po_decided),
        ]

    def _w(self, config) -> World:
        return self.world(config)

    def _tank_levels(self, config, s, args) -> Done:
        world = self._w(config)
        rows = []
        for key, t in sorted(s["tanks"].items()):
            if args.get("site_id") and t["site"] != args["site_id"]:
                continue
            pct = sim._pct(t["level"], t["capacity"])
            if args.get("below_pct") is not None and pct >= args["below_pct"]:
                continue
            site = world.site(t["site"])
            room = max(0.0, t["capacity"] * world.desk["operations"]["fill_limit_pct"] / 100 - t["level"])
            rows.append({"site_id": t["site"], "site": site["site_name"], "customer": site["customer"],
                         "priority": world.is_priority(t["site"]), "item": t["item"], "capacity_gal": t["capacity"],
                         "level_gal": round(t["level"]), "pct_full": round(pct, 1), "room_gal": round(room),
                         "sales_gph_now": round(sim.rate_gph(world, s, t, s["clock_ms"]), 1),
                         "hours_to_dry": sim.hours_left(world, s, t),
                         "dry_since": world.hhmm(t["dry_since"]) if t["dry_since"] is not None and t["level"] <= 0.5
                         else None})
        return Done({"as_of": world.hhmm(s["clock_ms"]), "tanks": rows}, reads=[f"tank/{r['site_id']}.{r['item']}"
                                                                               for r in rows])

    def _fleet(self, config, s, args) -> Done:
        world = self._w(config)
        hos = world.desk["hos"]
        trucks = []
        for plate, t in sorted(s["trucks"].items()):
            trucks.append({"vehicle": plate, "status": t["status"], "at": t["at"],
                           "heading_to": t["leg"]["to"] if t["leg"] else None,
                           "trip": t["trip"], "free_at": world.hhmm(max(t["free_ms"], s["clock_ms"])),
                           "carrying": {k: round(v) for k, v in t["onboard"].items() if v > 0.5},
                           "compartments_gal": sim.compartments(world, plate),
                           "erpnext_warehouse": world.warehouse(world.vehicle(plate)["warehouse_name"])})
        drivers = []
        for d in world.drivers:
            v = s["drivers"][d["driver_id"]]
            used = v["drive_ms"] / sim.HOUR_MS
            on_since = v["duty_start"]
            duty_left = None if on_since is None else max(
                0.0, (on_since + hos["max_duty_hours"] * sim.HOUR_MS - s["clock_ms"]) / sim.HOUR_MS)
            drivers.append({"driver": d["driver_id"], "name": d["full_name"],
                            "free_at": world.hhmm(max(v["free_ms"], s["clock_ms"])),
                            "driving_hours_used": round(used, 2),
                            "driving_hours_left": round(max(0.0, hos["max_driving_hours"] - used), 2),
                            "on_duty_since": world.hhmm(on_since) if on_since is not None else None,
                            "duty_window_hours_left": None if duty_left is None else round(duty_left, 2)})
        return Done({"as_of": world.hhmm(s["clock_ms"]), "trucks": trucks, "drivers": drivers,
                     "note": "Driver ids are ERPNext Driver names' full_name; see erp_list Driver."},
                    reads=[f"truck/{t['vehicle']}" for t in trucks])

    def _racks(self, config, s, args) -> Done:
        world = self._w(config)
        rows = []
        for term in world.terminals:
            v = s["terminals"][term["terminal_id"]]
            rows.append({"terminal": term["terminal_id"], "name": term["name"], "supplier": term["supplier"],
                         "erpnext_warehouse": world.warehouse(term["warehouse_name"]),
                         "allocation_left_gal": {k: round(x) for k, x in sorted(v["alloc"].items())},
                         "lifted_today_gal": {k: round(x) for k, x in sorted(v["lifted"].items())},
                         "rack_wait_minutes": v["wait_min"],
                         "notices": [f"{world.hhmm(n['t'])} {n['text']}" for n in v["notices"]]})
        return Done({"as_of": world.hhmm(s["clock_ms"]), "terminals": rows,
                     "note": "Spot volume bought by an approved Purchase Order shows here as allocation."},
                    reads=[f"terminal/{r['terminal']}" for r in rows])

    def _trip_view(self, world, trip) -> dict:
        stamps = []
        for st in trip["steps"]:
            if st["kind"] in ("depart", "arrive_rack", "loaded", "arrive", "delivered", "home"):
                where = st.get("leg", {}).get("to") if st["kind"] in ("arrive_rack", "arrive", "home") else (
                    trip["stops"][st["i"]]["site"] if st["kind"] == "delivered" else trip["terminal"])
                stamps.append(f"{world.hhmm(st['t'])} {st['kind'].replace('_', ' ')} {where}")
        return {"trip": trip["name"], "vehicle": trip["vehicle"], "driver": trip["driver"],
                "terminal": trip["terminal"], "status": trip["status"], "plan": trip["plan"],
                "stops": [s["site"] for s in trip["stops"]], "planned_gal": trip["planned"],
                "lifted_gal": {k: round(v) for k, v in trip["lifted"].items()},
                "delivered": [{"site": d["site"], "item": d["item"], "gal": d["qty"], "short": d["why_short"]}
                              for d in trip["delivered"]], "timetable": stamps}

    def _trips(self, config, s, args) -> Done:
        world = self._w(config)
        names = [args["trip"]] if args.get("trip") else sorted(s["trips"])
        if args.get("trip") and args["trip"] not in s["trips"]:
            raise Refusal(f"no dispatched trip {args['trip']} (a Delivery Trip reaches the trucks when it is "
                          f"submitted in ERPNext)")
        return Done({"as_of": world.hhmm(s["clock_ms"]), "trips": [self._trip_view(world, s["trips"][n])
                                                                    for n in names],
                     "hos_violations": [v["text"] for v in s["violations"]]},
                    reads=[f"trip/{n}" for n in names])

    def _policy(self, config, s, args) -> Done:
        world = self._w(config)
        d = world.desk
        return Done({"company": d["company"]["name"], "watch_end": d["watch_end"], "yard": d["yard"]["name"],
                     "agent_po_limit_usd": d["agent"]["po_limit_usd"], "hours_of_service": d["hos"],
                     "operations": d["operations"], "costs": d["costs"],
                     "manager": {"name": d["manager"]["name"], "title": d["manager"]["title"],
                                 "approves_spot_purchase_orders_when": d["manager"]["approve"]},
                     "priority_customers": [c["customer"] for c in world.customers if c["priority"]],
                     "terminals": {t["terminal_id"]: t["name"] for t in world.terminals}})

    # -- world tools --------------------------------------------------------------------------------------------

    def _route(self, config):
        world = self._w(config)
        osrm = Osrm.of(config)

        def route(ids):
            places = world.places()
            pts = [(places[i]["lat"], places[i]["lon"]) for i in ids]
            try:
                osrm.ensure()
                return osrm.route(pts)
            except RoutingError as e:
                raise Refusal(f"routing failed: {e}") from None
        return route

    def _start_day(self, config, s, args) -> Done:
        given = args.get("disruptions") or []
        if any(not disruptions.is_timed(d) for d in given):
            raise Refusal("the field takes scenario events at a world time only (at, known_at)")
        removed = set(args.get("remove") or [])
        s["timed"] = [d for d in s.get("timed", []) if d["id"] not in removed]
        armed = disruptions.arm_timed(config, s, self.DISRUPTIONS, given)
        s["started"] = True
        world = self._w(config)
        due = sim.run(world, s, s["clock_ms"], Clock(config, self.DISRUPTIONS))
        return Done({"armed": [d["id"] for d in given], "removed": sorted(removed)}, writes=armed.writes,
                    events=due)

    def _dispatch(self, config, s, args) -> Done:
        world = self._w(config)
        trip = args["trip"]
        if trip.get("name") in s["trips"] and s["trips"][trip["name"]]["status"] != "cancelled":
            raise Refusal(f"trip {trip['name']} is dispatched already")
        try:
            sched = sim.schedule(world, s, trip, self._now, self._route(config))
        except ValueError as e:
            raise Refusal(str(e)) from None
        events = sim.dispatch(world, s, sched)
        if sched["plan"]:
            s["baseline"] = sim.baseline(world, s, Clock(config, self.DISRUPTIONS))
        return Done({"trip": sched["name"], "leaves": world.hhmm(sched["steps"][0]["t"]),
                     "back": world.hhmm(sched["end"])}, writes=[f"trip/{sched['name']}"], events=events)

    def _cancel(self, config, s, args) -> Done:
        world = self._w(config)
        events = sim.cancel(world, s, args["name"], self._now, self._route(config))
        return Done({"trip": args["name"], "cancelled": bool(events)}, writes=[f"trip/{args['name']}"],
                    events=events)

    def _po_decided(self, config, s, args) -> Done:
        world = self._w(config)
        po = args["po"]
        if po in s["pos"]:
            return Done({"po": po, "already": s["pos"][po]["approved"]})
        term = world.terminal_by_warehouse(args.get("warehouse") or "")
        rec = {"po": po, "approved": args["approved"], "note": args.get("note") or "", "by": args.get("by") or "",
               "supplier": args.get("supplier") or "", "terminal": term["terminal_id"] if term else None,
               "items": args.get("items") or [], "t": s["clock_ms"]}
        s["pos"][po] = rec
        events = []
        who = rec["by"] or "the desk's own authority"
        if args["approved"] and term:
            ref = world.desk["reference_terminal"]
            contract = {p["item_code"]: p["rate_usd_per_gal"] for p in world.prices
                        if p["kind"] == "contract" and p["terminal_id"] == ref}
            for it in rec["items"]:
                code, qty, rate = it["item_code"], float(it["qty"]), float(it.get("rate") or 0)
                s["terminals"][term["terminal_id"]]["alloc"][code] = \
                    s["terminals"][term["terminal_id"]]["alloc"].get(code, 0.0) + qty
                s["spot"].append({"po": po, "item": code, "qty": qty, "rate": rate,
                                  "premium_usd": round(max(0.0, rate - contract.get(code, rate)) * qty, 2)})
            local = world.local(s["clock_ms"])
            doc = {"doctype": "Purchase Receipt", "company": world.company, "supplier": rec["supplier"],
                   "posting_date": local.strftime("%Y-%m-%d"), "posting_time": local.strftime("%H:%M:%S"),
                   "set_posting_time": 1, "docstatus": 1,
                   "remarks": f"Spot volume confirmed by {rec['supplier']} for {po} (world posting)",
                   "items": [{"item_code": it["item_code"], "qty": it["qty"], "rate": it.get("rate"),
                              "warehouse": args["warehouse"], "purchase_order": po,
                              "purchase_order_item": it.get("row")} for it in rec["items"]]}
            events.append({"kind": "erp_post", "text": f"ERPNext: {rec['supplier']} receipt for {po}",
                           "data": {"doc": doc}})
            vol = ", ".join(f"{it['item_code']} {sim.gal(float(it['qty']))}" for it in rec["items"])
            text = (f"{po} approved by {who}. {rec['supplier']} confirms {vol} to lift at "
                    f"{term['name']} today.")
        else:
            text = f"{po} rejected by {who}: {rec['note'] or 'no reason given'}."
        events.append({"kind": sim._alert_kind(world, s["clock_ms"]), "text": text, "data": {"po": po}})
        return Done({"po": po, "approved": args["approved"]}, writes=[f"po/{po}"], events=events)

    # -- documents ----------------------------------------------------------------------------------------------

    def docs(self, config, state) -> dict:
        world = self.world(config)
        out = {}
        low = world.desk["operations"]["low_level_pct"]
        site_tanks = {}
        for key, t in state["tanks"].items():
            pct = sim._pct(t["level"], t["capacity"])
            status = "dry" if t["level"] <= 0.5 else "low" if pct < low else "ok"
            site_tanks.setdefault(t["site"], []).append((t["item"], status, pct))
            out[f"tank/{t['site']}.{t['item']}"] = {
                "site": t["site"], "item": t["item"], "customer": world.site(t["site"])["customer"],
                "priority": world.is_priority(t["site"]), "capacity": t["capacity"], "level": round(t["level"], 1),
                "pct": round(pct, 1), "status": status, "dry_hours": round(t["dry_ms"] / sim.HOUR_MS, 2),
                "lost_gal": round(t["lost_gal"], 1), "delivered_gal": round(t["delivered_gal"], 1),
                "sold_gal": round(t["sold_gal"], 1)}
        for pid, p in world.places().items():
            doc = {"id": pid, "kind": p["kind"], "name": p["name"], "lat": p["lat"], "lon": p["lon"]}
            if p["kind"] == "site":
                tanks = site_tanks.get(pid, [])
                worst = "dry" if any(s == "dry" for _, s, _ in tanks) else "low" if any(
                    s == "low" for _, s, _ in tanks) else "ok"
                doc.update(customer=p["customer"], priority=world.is_priority(pid), status=worst,
                           label=pid,
                           tanks=" ".join(f"{i} {pc:.0f}%" for i, _, pc in sorted(tanks)))
            elif p["kind"] == "terminal":
                v = state["terminals"][pid]
                left = sum(v["alloc"].values())
                doc.update(status="open" if left > 0.5 else "out", label=pid,
                           tanks=" ".join(f"{k} {x:,.0f} gal" for k, x in sorted(v["alloc"].items())),
                           allocation=v["alloc"], wait_min=v["wait_min"])
            else:
                doc.update(status="yard", label=p["name"])
            out[f"place/{pid}"] = doc
        for plate, t in state["trucks"].items():
            leg = t["leg"]
            out[f"truck/{plate}"] = {"vehicle": plate, "status": t["status"], "at": t["at"], "trip": t["trip"],
                                     "from": leg["from"] if leg else t["at"], "to": leg["to"] if leg else t["at"],
                                     "depart": world.iso(leg["depart"]) if leg else None,
                                     "arrive": world.iso(leg["arrive"]) if leg else None,
                                     "moving": bool(leg), "miles": round(t["miles"], 1),
                                     "carrying": {k: round(v) for k, v in t["onboard"].items() if v > 0.5}}
        for name, trip in state["trips"].items():
            out[f"trip/{name}"] = {"trip": name, "vehicle": trip["vehicle"], "driver": trip["driver_name"],
                                   "terminal": trip["terminal"], "status": trip["status"], "plan": trip["plan"],
                                   "start": world.iso(trip["start"]), "end": world.iso(trip["end"]),
                                   "stops": " > ".join(s["site"] for s in trip["stops"]),
                                   "planned_gal": round(sum(trip["planned"].values())),
                                   "lifted_gal": round(sum(trip["lifted"].values())),
                                   "delivered_gal": round(sum(d["qty"] for d in trip["delivered"])),
                                   "miles": round(trip.get("miles", 0.0), 1)}
        hos = world.desk["hos"]
        for did, d in state["drivers"].items():
            out[f"driver/{did}"] = {"driver": did, "name": d["name"], "drive_min": round(d["drive_ms"] / sim.MIN_MS),
                                    "drive_limit_min": hos["max_driving_hours"] * 60,
                                    "duty_min": round(d["duty_ms"] / sim.MIN_MS),
                                    "on_duty_since": world.iso(d["duty_start"]),
                                    "violations": [v["text"] for v in d["violations"]]}
        for i, v in enumerate(state["violations"]):
            out[f"violation/{i + 1}"] = {**v, "at": world.iso(v["t"])}
        for po, rec in state["pos"].items():
            out[f"po/{po}"] = {**rec, "at": world.iso(rec["t"])}
        now = sim.outcome(world, state)
        base = state.get("baseline")
        out["kpi/day"] = {**now, "as_of": world.iso(state["clock_ms"]), "baseline": base,
                          "baseline_total_cost_usd": base["total_cost_usd"] if base else None,
                          "baseline_tank_hours_dry": base["tank_hours_dry"] if base else None,
                          "spot_gal": round(sum(x["qty"] for x in state["spot"]), 1)}
        return {**out, **denials_doc(state), **disruptions.docs(state)}


def main(argv=None):
    ap = argparse.ArgumentParser(description="The fuel distributor's field as a Shakedown part")
    ap.add_argument("--world", help="a world folder to read when a run gives no world data")
    a = ap.parse_args(argv)
    serve_part(FieldPart(Path(a.world) if a.world else None))


if __name__ == "__main__":
    main()
