"""The OMS's state as documents (`inspect`): what the agents' reads answer, what the world's view draws and what the
benchmark scores. Every projected figure is the plan as it stands carried to the horizon by the routine automation,
with only the disruptions the world knows of (`model.projected`), so a document never reveals one early."""
from datetime import date

from . import model
from .world import World, clock_label, label


def build(world: World, s: dict, kinds: dict) -> dict:
    """Every document of the OMS for state `s`."""
    plan = model.outcome(world, model.projected(world, s, kinds))
    base = model.outcome(world, model.baseline(world, s, kinds))
    docs = {f"order/{oid}": order(world, s, oid, plan["orders"][oid]) for oid in world.orders}
    docs.update({f"sku/{sku}": sku_doc(world, s, sku) for sku in world.skus})
    docs.update({f"po/{po}": po_doc(world, s, po) for po in world.pos})
    docs["kpi/cost"] = cost(world, plan["totals"], base["totals"])
    docs["_audit/denials"] = {"denials": s["denials"]}
    docs.update({f"_disruption/{d['id']}": d for d in s.get("timed", [])})
    return docs


def status(world: World, s: dict, oid: str) -> str:
    st, open_ = s["orders"][oid], model.open_cases(world, s, oid)
    if open_ == 0:
        return "shipped"
    if st["hold"]:
        return "on hold"
    if model.shipped(s, oid):
        return "part shipped"
    return "ready" if st["allocated"] >= open_ else "backordered"


def order(world: World, s: dict, oid: str, result: dict) -> dict:
    o, st = world.orders[oid], s["orders"][oid]
    customer = world.customers[o.customer]
    services = world.services
    return {"order": oid, "customer": o.customer, "customer_name": customer["name"],
            "tier": world.tiers[customer["tier"]]["label"], "sku": o.sku, "cases": o.cases,
            "due": o.due.isoformat(), "due_label": label(o.due),
            "ordered_service": services[o.service].label, "service": services[st["service"]].label,
            "service_id": st["service"], "expedited": world.faster(st["service"], o.service),
            "allocated": st["allocated"], "shipped": model.shipped(s, oid), "open": model.open_cases(world, s, oid),
            "status": status(world, s, oid), "hold": st["hold"], "split": st["split"],
            "projected_delivery": result["complete"], "projected_label": label(date.fromisoformat(result["complete"])),
            "days_late": result["days_late"], "penalty_per_day": world.penalty_per_day(oid),
            "projected_penalty": result["penalty"], "shipments": st["shipments"]}


def sku_doc(world: World, s: dict, sku: str) -> dict:
    inbound = [po for po, p in world.pos.items() if p["sku"] == sku and s["pos"][po]["received_ms"] is None]
    demand = sum(model.open_cases(world, s, oid) for oid, o in world.orders.items() if o.sku == sku)
    on_hand = s["stock"][sku]["on_hand"]
    return {"sku": sku, "description": world.skus[sku]["description"], "on_hand": on_hand,
            "allocated": model.allocated(world, s, sku), "available": model.available(world, s, sku),
            "open_demand": demand, "short_until_receipt": max(0, demand - on_hand),
            "inbound_cases": sum(world.pos[po]["cases"] for po in inbound),
            "next_receipt": min((po_eta(world, s, po) for po in inbound), default="none")}


def po_eta(world: World, s: dict, po: str) -> str:
    return clock_label(world.at(s["pos"][po]["eta_ms"]))


def po_doc(world: World, s: dict, po: str) -> dict:
    p, live = world.pos[po], s["pos"][po]
    state = "received" if live["received_ms"] is not None else ("delayed" if live["delayed_hours"] else "expected")
    return {"po": po, "sku": p["sku"], "supplier": p["supplier"], "cases": p["cases"],
            "eta": world.at(live["eta_ms"]).isoformat(), "eta_label": po_eta(world, s, po), "status": state,
            "delayed_hours": live["delayed_hours"]}


def cost(world: World, plan: dict, base: dict) -> dict:
    budget = world.expedite_budget
    return {"projected_total": plan["total"], "penalties": plan["penalties"], "shipping": plan["shipping"],
            "expedite": plan["expedite"], "expedite_budget": budget, "budget_left": round(budget - plan["expedite"], 2),
            "late_orders": plan["late_orders"], "unfilled_cases": plan["unfilled_cases"],
            "baseline_total": base["total"], "baseline_penalties": base["penalties"],
            "baseline_late_orders": base["late_orders"], "saving_vs_baseline": round(base["total"] - plan["total"], 2)}
