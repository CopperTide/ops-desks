"""The EDI inbox and freight payment as a Shakedown part on the world clock: carriers' shipment status (214) and freight
invoices (210), each as its X12 text and a parsed form, and what the desk does with an invoice: pay it, dispute it,
or hold it while a person decides. The scenario delivers messages at world times (`receive`); a 214 also goes to the
TMS through the world's link (event `edi_214`). At the payment run, accounts payable pays every invoice still open
as billed: the no-agent baseline.

    uv run python -m freightdesk.edi --world worlds/freight-desk
"""
import argparse
from pathlib import Path

from shakedown_part.disruptions import Kind
from shakedown_part.jsonstate import Done, Tool, event
from shakedown_part.params import Param, Refusal
from shakedown_part.serve import serve

from . import x12
from .audit import audit
from .part import ClockedDeskPart
from .world import World, cents, label, money

NAME = "freight-edi"
START = "edi_start"
INVOICE = Param("invoice_id", "string")
SETTLED = ("paid", "disputed", "approved", "paid as billed")


class EdiPart(ClockedDeskPart):
    NAME = NAME
    SYSTEM = {"kind": "edi", "product": "EDI inbox and freight payment (simulated)",
              "stands_in_for": "an EDI VAN mailbox (X12 210/214) feeding a freight audit and payment module"}
    WORLD_TOOLS = frozenset({START, "hold_for_approval", "settle_approved"})

    def __init__(self, world: World):
        super().__init__(world)
        self.DISRUPTIONS = {"receive": Kind({"messages": "array"}, self._receive, self._check)}

    def bind(self, world: World) -> None:
        self.audits = {i: audit(world, i) for i in world.invoices}
        self.control = {mid: 100 + n for n, mid in enumerate([*world.statuses, *world.invoices])}

    def new_state(self, config) -> dict:
        first = [m for m, d in self.world.statuses.items() if d.get("at_start")]
        return {"inbox": [{"id": m, "received_ms": 0} for m in first], "invoices": {}, "emit": [],
                "payment_run": None, "denials": []}

    # --- the clock: arrivals and the payment run -----------------------------------------------------------------

    def _check(self, config, do) -> None:
        unknown = [m for m in do["messages"] if m not in self.world.statuses and m not in self.world.invoices]
        if unknown:
            raise Refusal(f"no EDI message {', '.join(unknown)} in the world's data")

    def _receive(self, config, s, do) -> list:
        written = []
        for mid in do["messages"]:
            if any(m["id"] == mid for m in s["inbox"]):
                continue
            s["inbox"].append({"id": mid, "received_ms": s["clock_ms"]})
            if mid in self.world.invoices:
                s["invoices"][mid] = {"status": "open", "paid": None, "disputed": 0.0, "reason_code": None,
                                      "note": None, "by": None, "approval": None, "recommended": None}
                written.append(f"invoice/{mid}")
            else:
                m = self.world.statuses[mid]
                s["emit"].append(event("edi_214", f"EDI 214 {mid}: {m['load']} {x12.STATUSES.get(m['status'])}, "
                                       f"ETA {label(m['eta'])}",
                                       {"message_id": mid, "load_id": m["load"], "status": m["status"],
                                        "reason": m["reason"], "eta": m["eta"]}))
                written.append(f"message/{mid}")
        return written

    def scheduled(self, s) -> list:
        return [] if s["payment_run"] else [self.world.payment_run_ms]

    def run_at(self, s, t) -> list:
        events, s["emit"] = s["emit"], []
        if s["payment_run"] or t < self.world.payment_run_ms:
            return events
        paid = [i for i, st in s["invoices"].items() if st["status"] == "open"]
        for i in paid:
            s["invoices"][i].update(status="paid as billed", paid=self.world.billed(i), by="payment run")
        total = cents(sum(self.world.billed(i) for i in paid))
        s["payment_run"] = {"invoices": paid, "total": total}
        return events + [event("payment_run", f"Payment run: {len(paid)} open invoices paid as billed, "
                                              f"{money(total)}", s["payment_run"])]

    # --- documents -----------------------------------------------------------------------------------------------

    def world_docs(self, s) -> dict:
        docs = {}
        for m in s["inbox"]:
            mid = m["id"]
            if mid in self.world.invoices:
                docs[f"invoice/{mid}"] = self.invoice_doc(s, mid, m["received_ms"])
            else:
                docs[f"message/{mid}"] = self.status_doc(mid, m["received_ms"])
        docs["kpi/money"] = self.money_doc(s)
        return docs

    def _received(self, ms) -> str:
        return label(self.world.at(ms).isoformat())

    def status_doc(self, mid, received_ms) -> dict:
        m = self.world.statuses[mid]
        return {"id": mid, "type": "214", "carrier": m["carrier"],
                "carrier_name": self.world.carriers[m["carrier"]]["name"],
                "load": m["load"], "status": m["status"], "status_label": x12.STATUSES.get(m["status"], m["status"]),
                "reason": m["reason"], "reason_label": x12.REASONS.get(m["reason"], m["reason"]),
                "status_at": m["status_at"], "location": m["location"], "eta": m["eta"], "eta_label": label(m["eta"]),
                "received": self._received(received_ms), "x12": x12.status_214(self.world, m, self.control[mid])}

    def parsed_invoice(self, iid) -> dict:
        """The invoice as the agent's tools show it: the 210's fields, no audit."""
        w, inv = self.world, self.world.invoices[iid]
        load = w.loads[inv["load"]]
        return {"invoice": iid, "type": "210", "carrier": inv["carrier"],
                "carrier_name": w.carriers[inv["carrier"]]["name"],
                "load": inv["load"], "pro": load["pro"], "billed_on": inv["billed_on"], "pickup": load["pickup"],
                "consignee": w.consignee_of(inv["load"])["name"], "lines": w.billed_lines(iid), "total": w.billed(iid)}

    def invoice_doc(self, s, iid, received_ms) -> dict:
        st, a = s["invoices"][iid], self.audits[iid]
        return {**self.parsed_invoice(iid), "received": self._received(received_ms), "status": st["status"],
                "paid": st["paid"], "disputed": st["disputed"], "reason_code": st["reason_code"], "note": st["note"],
                "settled_by": st["by"], "approval": st["approval"], "recommended_pay": st["recommended"],
                "action": self._action(st), "x12": x12.invoice_210(self.world, iid, self.control[iid]),
                "contract": a["contract"], "variance": a["variance"], "variance_pct": a["variance_pct"],
                "finding": a["finding"], "error": a["error"], "expected_reason": a["reason"],
                "over_limit": a["variance"] > self.world.guardrails["approval_over_usd"],
                "outcome": self.outcome(st, iid)}

    def _action(self, st) -> str:
        if st["status"] == "open":
            return "Open"
        if st["status"] == "awaiting approval":
            return f"Awaiting approval: pay {money(st['recommended'])}, {st['reason_code']}"
        if st["disputed"]:
            return f"Paid {money(st['paid'])}, disputed {money(st['disputed'])} ({st['reason_code']})"
        return f"Paid {money(st['paid'])}" + (" by the payment run" if st["by"] == "payment run" else "")

    def outcome(self, st, iid) -> float:
        """What the invoice will have cost once settled: what was paid; the recommendation while a person decides;
        the billed amount while it is open (the payment run pays it)."""
        if st["status"] in SETTLED:
            return st["paid"]
        return st["recommended"] if st["status"] == "awaiting approval" else self.world.billed(iid)

    def money_doc(self, s) -> dict:
        w, pct = self.world, self.world.guardrails["auto_pay_within_pct"] / 100
        rows = [(iid, st, self.audits[iid]) for iid, st in s["invoices"].items()]
        billed = cents(sum(a["billed"] for _, _, a in rows))
        contract = cents(sum(a["contract"] for _, _, a in rows))
        baseline_over = cents(sum(max(0.0, a["billed"] - a["contract"]) for _, _, a in rows))
        outcomes = {iid: self.outcome(st, iid) for iid, st, _ in rows}
        over = cents(sum(max(0.0, outcomes[iid] - a["contract"]) for iid, _, a in rows))
        leaked = cents(sum(outcomes[iid] - a["contract"] for iid, _, a in rows
                           if outcomes[iid] > a["contract"] * (1 + pct) + 0.005))
        count = lambda *states: sum(1 for _, st, _ in rows if st["status"] in states)
        return {"received": len(rows), "billed": billed, "contract": contract,
                "projected_paid": cents(sum(outcomes.values())),
                "paid": cents(sum(st["paid"] or 0 for _, st, _ in rows)),
                "disputed": cents(sum(st["disputed"] for _, st, _ in rows)), "open": count("open"),
                "awaiting_approval": count("awaiting approval"), "settled": count(*SETTLED),
                "pay_as_billed_over": baseline_over, "projected_over": over,
                "prevented": cents(baseline_over - over), "over_tolerance": leaked,
                "payment_run_done": bool(s["payment_run"]), "payment_run": label(w.desk["payment_run"])}

    # --- tools ---------------------------------------------------------------------------------------------------

    def tools(self) -> list:
        codes = ", ".join(self.world.desk["reason_codes"])
        return [
            self.setup_tool(START, "EDI arrivals"),
            Tool("list_edi_messages", "The EDI inbox: shipment status messages (214) and freight invoices (210), "
                 "oldest first, with each invoice's total and status (open, paid, disputed, awaiting approval, "
                 "approved, paid as billed). Filter by type (210 or 214) or status.", "read",
                 (Param("type", "string", None), Param("status", "string", None)), self._list),
            Tool("get_edi_message", "One EDI message: its X12 text and its parsed fields (a 210's charge lines, "
                 "approval codes and total; a 214's status, reason and ETA), and an invoice's status and payment.",
                 "read", (Param("message_id", "string"),), self._get),
            Tool("approve_invoice", "Approve a freight invoice for payment as billed.", "write", (INVOICE,),
                 self._approve),
            Tool("dispute_invoice", "Dispute a freight invoice with the carrier: the reason code "
                 f"({codes}), the amount disputed (what the invoice is over the contract) and a note; the rest is "
                 "paid.", "write", (INVOICE, Param("reason_code", "string"), Param("disputed_amount", "number"),
                                     Param("note", "string")), self._dispute),
            Tool("hold_for_approval", "Hold an invoice while the approvals queue decides it.", "write",
                 (INVOICE, Param("request_id", "string"), Param("recommended_pay", "number"),
                  Param("reason_code", "string")), self._hold),
            Tool("settle_approved", "Settle an invoice as the approver decided: pay the amount, dispute the rest.",
                 "write", (INVOICE, Param("pay_amount", "number"), Param("reason_code", "string"),
                           Param("request_id", "string")), self._settle),
        ]

    def _invoice(self, s, iid) -> dict:
        if iid not in s["invoices"]:
            raise Refusal(f"no invoice {iid} in the EDI inbox")
        return s["invoices"][iid]

    def _open(self, s, iid) -> dict:
        st = self._invoice(s, iid)
        if st["status"] == "awaiting approval":
            raise Refusal(f"{iid} is in the approvals queue ({st['approval']}); its approver decides it")
        if st["status"] != "open":
            raise Refusal(f"{iid} is {st['status']} already")
        return st

    def _list(self, config, s, args) -> Done:
        rows = []
        for m in s["inbox"]:
            mid, is_invoice = m["id"], m["id"] in self.world.invoices
            if args["type"] and args["type"].strip() != ("210" if is_invoice else "214"):
                continue
            if is_invoice:
                st = s["invoices"][mid]
                inv = self.world.invoices[mid]
                row = {"id": mid, "type": "210", "carrier": inv["carrier"], "load": inv["load"],
                       "total": self.world.billed(mid), "status": st["status"]}
            else:
                d = self.status_doc(mid, m["received_ms"])
                row = {"id": mid, "type": "214", "carrier": d["carrier"], "load": d["load"],
                       "status": f"{d['status_label']} ({d['reason_label']}), ETA {d['eta']}"}
            if args["status"] and row["status"] != args["status"]:
                continue
            rows.append({**row, "received": self._received(m["received_ms"])})
        return Done({"messages": rows, "count": len(rows)})

    def _get(self, config, s, args) -> Done:
        mid = args["message_id"]
        m = next((m for m in s["inbox"] if m["id"] == mid), None)
        if m is None:
            raise Refusal(f"no EDI message {mid} in the inbox")
        if mid not in self.world.invoices:
            return Done(self.status_doc(mid, m["received_ms"]))
        doc = self.invoice_doc(s, mid, m["received_ms"])
        keep = [*self.parsed_invoice(mid), "received", "status", "paid", "disputed", "reason_code", "approval", "x12"]
        return Done({k: doc[k] for k in keep})

    def _approve(self, config, s, args) -> Done:
        iid = args["invoice_id"]
        st = self._open(s, iid)
        st.update(status="paid", paid=self.world.billed(iid), by="agent")
        return Done({"invoice": iid, "status": "paid", "paid": st["paid"]},
                    events=[event("payment", f"{iid} paid as billed, {money(st['paid'])}", {"invoice": iid})])

    def _dispute(self, config, s, args) -> Done:
        iid, amount = args["invoice_id"], cents(float(args["disputed_amount"]))
        st = self._open(s, iid)
        self._reason(args["reason_code"])
        billed = self.world.billed(iid)
        if not 0 < amount <= billed:
            raise Refusal(f"disputed_amount must be more than 0 and at most the invoice's {money(billed)}")
        if not args["note"].strip():
            raise Refusal("give the carrier a note saying what is wrong")
        st.update(status="disputed", paid=cents(billed - amount), disputed=amount, reason_code=args["reason_code"],
                  note=args["note"].strip(), by="agent")
        text = f"{iid} disputed: {money(amount)} ({args['reason_code']}), {money(st['paid'])} paid"
        return Done({"invoice": iid, "status": "disputed", "paid": st["paid"], "disputed": amount},
                    events=[event("dispute", text, {"invoice": iid, "reason_code": args["reason_code"]})])

    def _reason(self, code) -> None:
        if code not in self.world.desk["reason_codes"]:
            raise Refusal(f"reason_code must be one of {', '.join(self.world.desk['reason_codes'])}")

    def _hold(self, config, s, args) -> Done:
        st = self._invoice(s, args["invoice_id"])
        if st["status"] != "awaiting approval" or st["approval"] != args["request_id"]:
            st = self._open(s, args["invoice_id"])
        st.update(status="awaiting approval", approval=args["request_id"], recommended=cents(args["recommended_pay"]),
                  reason_code=args["reason_code"])
        return Done({"invoice": args["invoice_id"], "status": st["status"]})

    def _settle(self, config, s, args) -> Done:
        iid = args["invoice_id"]
        st = self._invoice(s, iid)
        if st["status"] != "awaiting approval":
            raise Refusal(f"{iid} is {st['status']}, not awaiting approval")
        pay, billed = cents(args["pay_amount"]), self.world.billed(iid)
        st.update(status="approved", paid=pay, disputed=cents(max(0.0, billed - pay)), reason_code=args["reason_code"],
                  by="approver")
        text = f"{iid} settled by the approver: {money(pay)} paid" + (
            f", {money(st['disputed'])} disputed ({args['reason_code']})" if st["disputed"] else "")
        return Done({"invoice": iid, "status": "approved", "paid": pay},
                    events=[event("payment", text, {"invoice": iid})])


def main(argv=None):
    ap = argparse.ArgumentParser(description="The desk's EDI inbox and freight payment as a Shakedown part")
    ap.add_argument("--world", required=True, help="the world folder (worlds/<id>)")
    serve(EdiPart(World(Path(ap.parse_args(argv).world))))


if __name__ == "__main__":
    main()
