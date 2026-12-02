"""The controller's approvals queue as a Shakedown part on the world clock (freight-desk's approvals queue, for AR): the
agent escalates an invoice for a write-off or settlement over its limit, or for a collections review, with the amount
and why. The controller (policy.json's `controller`) works the queue at fixed review times and approves each request
as recommended; the world's links hold the invoice in the ledger when it is asked for (event `escalation_requested`)
and apply the decision there (event `escalation_decided`). The controller is the world's routine, like the dunning
run: no model plays them.

    uv run python -m collectionsdesk.approvals --world worlds/collections-desk
"""
import argparse
from pathlib import Path

from shakedown_part.jsonstate import Done, Tool, event
from shakedown_part.params import Param, Refusal
from shakedown_part.serve import serve

from .part import ArPart
from .world import cents, money

NAME = "ar-approvals"
REQUESTS = {"write_off": "write off the amount (a settlement writes off what the customer will not pay)",
            "collections_review": "hand the account to the controller for collections review (agency or legal)"}


class ApprovalsPart(ArPart):
    NAME = NAME
    SYSTEM = {"kind": "approvals", "product": "Approvals queue (simulated)",
              "stands_in_for": "a finance approval workflow worked by the controller"}

    def new_state(self, config) -> dict:
        return {"requests": [], "reviewed": 0, "denials": []}

    def _reviews(self, w) -> list:
        return [w.today_at(t) for t in w.controller["reviews"]]

    # --- the controller's reviews --------------------------------------------------------------------------------

    def scheduled(self, w, s) -> list:
        return self._reviews(w)[s["reviewed"]:]

    def run_at(self, w, s, t) -> list:
        reviews = self._reviews(w)
        if s["reviewed"] >= len(reviews) or reviews[s["reviewed"]] > t:
            return []
        while s["reviewed"] < len(reviews) and reviews[s["reviewed"]] <= t:
            s["reviewed"] += 1
        events = []
        for r in s["requests"]:
            if r["status"] == "pending":
                r.update(status="approved", decided_ms=t)
                text = f"{w.controller['name']} approved {r['id']}: {r['request']} on {r['invoice_id']}"
                events.append(event("escalation_decided", text,
                                    {"request_id": r["id"], "invoice_id": r["invoice_id"], "request": r["request"],
                                     "amount": r["amount"]}))
        return events

    # --- documents -------------------------------------------------------------------------------------------------

    def world_docs(self, w, s) -> dict:
        at = lambda ms: w.hhmm(ms) if ms is not None else None
        docs = {f"request/{r['id']}": {**r, "customer": w.customers[w.invoices[r["invoice_id"]]["customer"]]["name"],
                                       "requested": at(r["requested_ms"]), "decided": at(r["decided_ms"])}
                for r in s["requests"]}
        left = self.scheduled(w, s)
        docs["kpi/escalations"] = {"requests": len(s["requests"]),
                                   "pending": sum(1 for r in s["requests"] if r["status"] == "pending"),
                                   "controller": w.controller["name"],
                                   "controller_minutes": w.controller["minutes_per_request"] * len(s["requests"]),
                                   "next_review": w.hhmm(left[0]) if left else "none today"}
        return docs

    # --- tools -----------------------------------------------------------------------------------------------------

    def tools(self) -> list:
        kinds = "; ".join(f"`{k}`: {v}" for k, v in REQUESTS.items())
        return [
            Tool("escalate", f"Send an invoice to the controller: the request ({kinds}), the amount and a note "
                 "saying why. The invoice is held until they decide; asking again while it is pending changes it. "
                 "list_escalations says when they next review.", "write",
                 (Param("invoice_id", "string"), Param("request", "string"), Param("amount", "number"),
                  Param("note", "string")), self._escalate),
            Tool("list_escalations", "The controller's queue: each request, whether it is decided, and when they "
                 "next review.", "read", (), self._list),
        ]

    def _escalate(self, config, s, args) -> Done:
        w, iid, amount = self.world(config), args["invoice_id"], cents(args["amount"])
        if iid not in w.invoices:
            raise Refusal(f"no invoice {iid}")
        if args["request"] not in REQUESTS:
            raise Refusal(f"request must be one of {', '.join(REQUESTS)}")
        if not 0 < amount <= w.invoices[iid]["open_balance"]:
            raise Refusal(f"amount must be more than 0 and at most {iid}'s {money(w.invoices[iid]['open_balance'])}")
        if not args["note"].strip():
            raise Refusal("give the controller a note saying why")
        r = next((r for r in s["requests"] if r["invoice_id"] == iid), None)
        if r is not None and r["status"] != "pending":
            raise Refusal(f"{iid} was decided already ({r['id']}, {r['status']})")
        if r is None:
            r = {"id": f"ESC-{len(s['requests']) + 1}", "invoice_id": iid, "status": "pending", "decided_ms": None}
            s["requests"].append(r)
        r.update(request=args["request"], amount=amount, note=args["note"].strip(), requested_ms=s["clock_ms"])
        text = f"{r['id']}: {iid} to the controller, {r['request']} {money(amount)}"
        left = self.scheduled(w, s)
        return Done({"request": r["id"], "status": "pending", "next_review": w.hhmm(left[0]) if left else "none today"},
                    events=[event("escalation_requested", text, {"request_id": r["id"], "invoice_id": iid,
                                                                 "request": r["request"], "amount": amount})])

    def _list(self, config, s, args) -> Done:
        docs = self.world_docs(self.world(config), s)
        return Done({"requests": [docs[f"request/{r['id']}"] for r in s["requests"]],
                     "next_review": docs["kpi/escalations"]["next_review"]})


def main(argv=None):
    ap = argparse.ArgumentParser(description="The controller's approvals queue as a Shakedown part")
    ap.add_argument("--world", required=True, help="the world folder (worlds/<id>), used when a run gives no data")
    serve(ApprovalsPart(Path(ap.parse_args(argv).world)))


if __name__ == "__main__":
    main()
