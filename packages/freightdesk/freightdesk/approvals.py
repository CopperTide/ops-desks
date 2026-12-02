"""The approvals queue as a Shakedown part on the world clock: the agent asks a person to settle an invoice, with the
amount it recommends paying and why. The approver (desk.yaml's `approver`) works the queue at fixed review times
and settles each request as recommended; the world's links hold the invoice in the EDI system when it is asked for
(event `approval_requested`) and settle it there when it is decided (event `approval_decided`). The approver is the
world's routine, like the payment run: no model plays them.

    uv run python -m freightdesk.approvals --world worlds/freight-desk
"""
import argparse
from pathlib import Path

from shakedown_part.jsonstate import Done, Tool, event
from shakedown_part.params import Param, Refusal
from shakedown_part.serve import serve

from .part import ClockedDeskPart
from .world import World, cents, label, money

NAME = "freight-approvals"


class ApprovalsPart(ClockedDeskPart):
    NAME = NAME
    SYSTEM = {"kind": "approvals", "product": "Approvals queue (simulated)",
              "stands_in_for": "a payables approval workflow worked by a person"}

    def bind(self, world: World) -> None:
        self.approver = world.desk["approver"]
        self.reviews = [world.today_at(t) for t in self.approver["reviews"]]

    def new_state(self, config) -> dict:
        return {"requests": [], "reviewed": 0, "denials": []}

    # --- the approver's reviews ----------------------------------------------------------------------------------

    def scheduled(self, s) -> list:
        return self.reviews[s["reviewed"]:]

    def run_at(self, s, t) -> list:
        if s["reviewed"] >= len(self.reviews) or self.reviews[s["reviewed"]] > t:
            return []
        while s["reviewed"] < len(self.reviews) and self.reviews[s["reviewed"]] <= t:
            s["reviewed"] += 1
        events = []
        for r in s["requests"]:
            if r["status"] == "pending":
                r.update(status="approved", decided_ms=t)
                text = (f"{self.approver['name']} approved {r['id']}: pay {money(r['recommended_pay'])} on "
                        f"{r['invoice_id']} ({r['reason_code']})")
                events.append(event("approval_decided", text,
                                    {"request_id": r["id"], "invoice_id": r["invoice_id"],
                                     "pay_amount": r["recommended_pay"], "reason_code": r["reason_code"]}))
        return events

    # --- documents -----------------------------------------------------------------------------------------------

    def world_docs(self, s) -> dict:
        docs = {f"request/{r['id']}": self._doc(r) for r in s["requests"]}
        decided = [r for r in s["requests"] if r["status"] != "pending"]
        minutes = self.approver["minutes_per_request"] * len(s["requests"])
        docs["kpi/approvals"] = {"requests": len(s["requests"]), "pending": len(s["requests"]) - len(decided),
                                 "decided": len(decided), "approver": self.approver["name"],
                                 "approver_minutes": minutes,
                                 "approver_cost": cents(minutes / 60 * self.approver["cost_per_hour"]),
                                 "next_review": self._next_review(s)}
        return docs

    def _next_review(self, s):
        left = self.scheduled(s)
        return label(self.world.at(left[0]).isoformat()) if left else "none today"

    def _doc(self, r) -> dict:
        billed = self.world.billed(r["invoice_id"])
        at = lambda ms: label(self.world.at(ms).isoformat()) if ms is not None else None
        return {**r, "carrier_name": self.world.carriers[self.world.invoices[r["invoice_id"]]["carrier"]]["name"],
                "billed": billed, "disputed": cents(billed - r["recommended_pay"]),
                "requested": at(r["requested_ms"]), "decided": at(r["decided_ms"])}

    # --- tools ---------------------------------------------------------------------------------------------------

    def tools(self) -> list:
        codes = ", ".join(self.world.desk["reason_codes"])
        return [
            Tool("request_approval", "Send an invoice to the approvals queue for a person to settle: the amount you "
                 f"recommend paying, the reason code ({codes}) and a note (asking again while it is pending changes "
                 "it). The invoice is held until they decide; "
                 "they review the queue at " + ", ".join(self.approver["reviews"]) + ".", "write",
                 (Param("invoice_id", "string"), Param("recommended_pay", "number"), Param("reason_code", "string"),
                  Param("note", "string")), self._request),
            Tool("list_approval_requests", "The approvals queue: each request, its recommendation and whether it is "
                 "decided, and when the approver next reviews.", "read", (), self._list),
        ]

    def _request(self, config, s, args) -> Done:
        iid, pay = args["invoice_id"], cents(float(args["recommended_pay"]))
        if iid not in self.world.invoices:
            raise Refusal(f"no invoice {iid}")
        if args["reason_code"] not in self.world.desk["reason_codes"]:
            raise Refusal(f"reason_code must be one of {', '.join(self.world.desk['reason_codes'])}")
        billed = self.world.billed(iid)
        if not 0 <= pay <= billed:
            raise Refusal(f"recommended_pay must be from 0 to the invoice's {money(billed)}")
        if not args["note"].strip():
            raise Refusal("give the approver a note saying why")
        r = next((r for r in s["requests"] if r["invoice_id"] == iid), None)
        if r is not None and r["status"] != "pending":
            raise Refusal(f"{iid} was decided already ({r['id']}, {r['status']})")
        if r is None:  # a new request; asking again while one is pending changes its recommendation
            r = {"id": f"APR-{len(s['requests']) + 1}", "invoice_id": iid, "status": "pending", "decided_ms": None}
            s["requests"].append(r)
        r.update(recommended_pay=pay, reason_code=args["reason_code"], note=args["note"].strip(),
                 requested_ms=s["clock_ms"])
        text = f"{r['id']}: {iid} to the approvals queue, recommend paying {money(pay)} ({r['reason_code']})"
        data = {"request_id": r["id"], "invoice_id": iid, "recommended_pay": pay, "reason_code": r["reason_code"]}
        return Done({"request": r["id"], "status": "pending", "next_review": self._next_review(s)},
                    events=[event("approval_requested", text, data)])

    def _list(self, config, s, args) -> Done:
        docs = self.world_docs(s)
        return Done({"requests": [docs[f"request/{r['id']}"] for r in s["requests"]],
                     "next_review": docs["kpi/approvals"]["next_review"]})


def main(argv=None):
    ap = argparse.ArgumentParser(description="The approvals queue as a Shakedown part")
    ap.add_argument("--world", required=True, help="the world folder (worlds/<id>)")
    serve(ApprovalsPart(World(Path(ap.parse_args(argv).world))))


if __name__ == "__main__":
    main()
