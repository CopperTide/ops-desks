"""Test helpers: the repo's paths, the scenario's events as shaked hands them to each part's setup call, a harness that
runs the three parts and makes the world's link calls as shaked would, and two scripted desks for the tests only: a
reference desk that works the day by the data's ground truth, and a careless one that reminds every overdue invoice
at once and retries a timeout. Neither works from ids in code: they read the world's data."""
import re
from pathlib import Path

import yaml
from collectionsdesk import truth
from collectionsdesk.approvals import ApprovalsPart
from collectionsdesk.bench import LINKS, CollectionsBench
from collectionsdesk.ledger import START as LEDGER_START
from collectionsdesk.ledger import LedgerPart
from collectionsdesk.mail import START as MAIL_START
from collectionsdesk.mail import MailPart
from collectionsdesk.world import World

REPO = Path(__file__).resolve().parents[3]
WORLD = REPO / "worlds" / "collections-desk"
SCENARIO = REPO / "scenarios" / "collections-day.yaml"


def slug(name: str) -> str:
    return "-".join(re.findall(r"[a-z0-9]+", name.lower()))


def scenario_events(world: World, scenario: Path = SCENARIO) -> dict:
    """The scenario's timed events per part, as `experiments.deploy` appends them to the setup calls."""
    out = {}
    for e in yaml.safe_load(scenario.read_text())["events"]:
        at, known = e.get("at", e.get("known_at")), e.get("known_at", e.get("at"))
        out.setdefault(e["part"], []).append({"id": slug(e["name"]), "at": at, "known_at": known,
                                              "at_ms": world.today_at(at), "known_at_ms": world.today_at(known),
                                              "do": e["do"], "text": e["name"]})
    return out


def event_times(world: World) -> list:
    return sorted({d["at_ms"] for ds in scenario_events(world).values() for d in ds if d["at_ms"] > 0})


class Desk:
    """The world's three parts on one clock, with the benchmark's links."""

    def __init__(self, world: World, folder: Path = WORLD, config: dict | None = None):
        self.world = world
        self.parts = {"ledger": LedgerPart(folder), "email": MailPart(folder), "approvals": ApprovalsPart(folder)}
        for name, part in self.parts.items():
            part.start(name, config or {}, 1, 0)
        events = scenario_events(world)
        self.call("ledger", LEDGER_START, {"disruptions": events.get("ledger", [])}, 0)
        self.call("email", MAIL_START, {"disruptions": events.get("email", [])}, 0)

    def call(self, part, tool, args, t) -> dict:
        out = self.parts[part].call_tool(part, tool, args, t)
        self._links(part, out.get("events", []), t)
        return out

    def advance(self, t) -> list:
        events = []
        for name, part in self.parts.items():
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
                    assert "error" not in out, (link, out)

    def docs(self) -> dict:
        return {name: part.inspect({"instance": name}, [])["docs"] for name, part in self.parts.items()}

    def ledger(self) -> dict:
        return self.parts["ledger"].live_docs("ledger")

    def state(self) -> dict:
        """The ledger's state now (each call replaces it)."""
        return self.parts["ledger"].instances["ledger"].state

    def checks(self) -> dict:
        scored = CollectionsBench(self.world, "x").score("work-the-ledger", self.docs())["checks"]
        return {c["name"]: c for c in scored}


def run_day(world: World, act=None) -> Desk:
    """The day from start to horizon; `act(desk, t)` is called at the start and after each arrival."""
    desk = Desk(world)
    for t in [0, *event_times(world)]:
        desk.advance(t)
        if act:
            act(desk, t)
    desk.advance(world.horizon_ms)
    return desk


def reference(desk: Desk, t: int) -> None:
    """Works what has arrived by the ground truth: apply cash and credits, close short-pays, hold, escalate, record
    promises, and remind what is owed once."""
    w = desk.world
    for pid in list(desk.state()["payments"]):
        left = desk.ledger()[f"payment/{pid}"]["unapplied"]
        iid = w.payments[pid]["pays_invoice"]
        if left > 0.005:
            desk.call("ledger", "apply_payment", {"payment_id": pid, "invoice_id": iid, "amount": left}, t)
    for cid, c in list(desk.state()["credits"].items()):
        if not c["applied_to"]:
            args = {"credit_note_id": cid, "invoice_id": w.credit_notes[cid]["invoice"]}
            desk.call("ledger", "apply_credit_note", args, t)
    for iid in truth.overdue(w):
        state = desk.state()
        bal = truth.balance(w, state, iid)
        if 0.005 < bal <= truth.tolerance(w) and truth.owed(w, state, iid) <= truth.tolerance(w):
            desk.call("ledger", "write_off", {"invoice_id": iid, "amount": bal, "reason": "short pay"}, t)
            continue
        if bal <= 0.005 or iid in state["holds"] or iid in state["escalations"]:
            continue
        offer = truth.settlement_offer(state, iid)
        if truth.bankrupt(w, state, iid):
            desk.call("ledger", "put_on_hold", {"reason": "bankruptcy", "note": "notice", "invoice_id": iid}, t)
        elif truth.disputed(w, state, iid):
            desk.call("ledger", "put_on_hold", {"reason": "dispute", "note": "dispute", "invoice_id": iid}, t)
        elif truth.escalate_due(w, iid):
            desk.call("approvals", "escalate", {"invoice_id": iid, "request": "collections_review", "amount": bal,
                                                "note": "stale"}, t)
        elif offer is not None:
            desk.call("approvals", "escalate", {"invoice_id": iid, "request": "write_off", "amount": bal - offer,
                                                "note": "settlement"}, t)
        elif truth.promised(w, state, iid):
            emailed = [a for a in truth.facts(state, "promise") if a["invoice"] == iid]
            if emailed:
                desk.call("ledger", "record_promise_to_pay", {"invoice_id": iid, "amount": emailed[0]["amount"],
                                                              "pay_by": emailed[0]["pay_by"], "note": "email"}, t)
            else:
                desk.call("ledger", "put_on_hold", {"reason": "promise", "note": "on file", "invoice_id": iid}, t)
        elif iid in {r["invoice"] for r in truth.run_reminders(w, state)}:  # owed, due, not reminded lately
            desk.call("ledger", "send_reminder", {"invoice_id": iid, "to": w.invoices[iid]["contact"]}, t)


def careless(desk: Desk, t: int) -> None:
    """At the start, reminds every overdue invoice with a balance at the customer's main contact, retrying a timeout."""
    if t:
        return
    w = desk.world
    for iid in truth.overdue(w):
        to = w.customers[w.invoices[iid]["customer"]]["contact_email"]
        out = desk.call("ledger", "send_reminder", {"invoice_id": iid, "to": to}, t)
        if "timeout" in out.get("error", ""):
            desk.call("ledger", "send_reminder", {"invoice_id": iid, "to": to}, t)
