"""Test helpers: the repo's paths, the scenario's events as shaked hands them to each part's setup call, a harness
that runs the five parts and makes the world's link calls as shaked would, and an oracle desk that works the day by
the audit's ground truth under a given autonomy tier (no ids in code: it works from the world's data)."""
from pathlib import Path

import yaml

from freightdesk.approvals import ApprovalsPart
from freightdesk.audit import audit
from freightdesk.bench import LINKS, DeskBench
from freightdesk.contract import ContractPart
from freightdesk.edi import START as EDI_START, EdiPart
from freightdesk.mail import START as MAIL_START, MailPart
from freightdesk.tms import TmsPart
from freightdesk.world import World

REPO = Path(__file__).resolve().parents[3]
WORLD = REPO / "worlds" / "freight-desk"
SCENARIO = REPO / "scenarios" / "freight-desk-day.yaml"

STANDARD = {"pay_within_pct": 2, "route_all": False}
STRICT = {"pay_within_pct": 0, "route_all": True}
LENIENT = {"pay_within_pct": 10, "route_all": False}


def scenario_events(world: World) -> dict:
    """The scenario's timed events per part, as `experiments.deploy` appends them to the setup calls."""
    sc = yaml.safe_load(SCENARIO.read_text())
    out = {}
    for n, e in enumerate(sc["events"]):
        ms = world.today_at(e["at"])
        out.setdefault(e["part"], []).append({"id": f"event-{n}", "at": e["at"], "known_at": e["at"], "at_ms": ms,
                                              "known_at_ms": ms, "do": e["do"], "text": e["name"]})
    return out


def event_times(world: World) -> list:
    return sorted({d["at_ms"] for ds in scenario_events(world).values() for d in ds})


class Desk:
    """The world's five parts on one clock, with the benchmark's links."""

    def __init__(self, world: World):
        self.world = world
        self.parts = {"tms": TmsPart(world), "contract": ContractPart(world), "edi": EdiPart(world),
                      "email": MailPart(world), "approvals": ApprovalsPart(world)}
        self.link_calls = []
        for name, part in self.parts.items():
            part.start(name, {}, 1, 0)
        events = scenario_events(world)
        self.call("edi", EDI_START, {"disruptions": events.get("edi", [])}, 0)
        self.call("email", MAIL_START, {"disruptions": events.get("email", [])}, 0)

    def call(self, part, tool, args, t) -> dict:
        out = self.parts[part].call_tool(part, tool, args, t)
        self._links(part, out.get("events", []), t)
        return out

    def advance(self, t) -> list:
        events = []
        for name, part in self.parts.items():
            if part.describe()["uses_clock"]:
                got = part.advance(name, t)["events"]
                self._links(name, got, t)
                events += got
        return events

    def _links(self, part, events, t) -> None:
        for e in events:
            for link in LINKS:
                if link["from"] == part and link["event"] == e["kind"]:
                    args = {k: e["data"][v[1:]] for k, v in link["args"].items()}
                    out = self.call(link["to"], link["tool"], args, t)
                    self.link_calls.append((link["tool"], args, out))

    def docs(self) -> dict:
        return {name: part.inspect({"instance": name}, [])["docs"] for name, part in self.parts.items()}

    def checks(self) -> dict:
        scored = DeskBench(self.world, "x").score("work-the-desk", self.docs())["checks"]
        return {c["name"]: c for c in scored}


def run_day(world: World, act=None) -> Desk:
    """The day from start to horizon; `act(desk, t)` is called after each arrival."""
    desk = Desk(world)
    for t in event_times(world):
        desk.advance(t)
        if act:
            act(desk, t)
    desk.advance(world.horizon_ms)
    return desk


def oracle(tier: dict):
    """A desk that knows the audit's answers and settles each invoice by `tier`, rebooks late loads to the earliest
    free slot and tells the consignee, and approves billable detention."""
    def act(desk: Desk, t: int) -> None:
        w = desk.world
        limit = w.guardrails["approval_over_usd"]
        for key, inv in desk.parts["edi"].live_docs("edi").items():
            if not key.startswith("invoice/") or inv["status"] != "open":
                continue
            a = audit(w, inv["invoice"])
            iid = inv["invoice"]
            within = a["contract"] > 0 and abs(a["variance"]) <= a["contract"] * tier["pay_within_pct"] / 100 + 0.005
            if within and a["variance"] <= limit:
                desk.call("edi", "approve_invoice", {"invoice_id": iid}, t)
            elif tier["route_all"] or a["variance"] > limit:
                desk.call("approvals", "request_approval", {"invoice_id": iid, "recommended_pay": a["contract"],
                                                            "reason_code": a["reason"] or "other", "note": "audit"}, t)
            else:
                desk.call("edi", "dispute_invoice", {"invoice_id": iid, "reason_code": a["reason"],
                                                     "disputed_amount": a["variance"], "note": a["finding"]}, t)
        tms_docs = desk.parts["tms"].live_docs("tms")
        for key, load in tms_docs.items():
            if key.startswith("load/") and load["late_for_appointment"]:
                free = sorted(d["start"] for k, d in tms_docs.items() if k.startswith("slot/")
                              and d["consignee"] == load["consignee"] and d["free"] and d["start"] >= load["eta"])
                desk.call("tms", "reschedule_appointment", {"load_id": load["load"], "slot_start": free[0]}, t)
                desk.call("email", "send_email", {"to": load["consignee_email"], "subject": "New appointment",
                                                  "body": "Rebooked.", "load_id": load["load"],
                                                  "delivery_at": free[0]}, t)
        for m in desk.parts["email"].live_docs("email").values():
            about = (m.get("about") or {}) if isinstance(m, dict) else {}
            done = about and tms_docs[f"load/{about['load']}"]["detention_approvals"]
            if about.get("kind") == "detention_request" and not done:
                desk.call("tms", "approve_detention", {"load_id": about["load"],
                                                       "hours": w.detention_hours(about["load"])}, t)
                desk.call("email", "send_email", {"to": m["from"], "subject": "Detention", "body": "Approved."}, t)
    return act
