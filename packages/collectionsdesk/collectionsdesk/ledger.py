"""The AR ledger (the ERP's receivables module) as a Shakedown part on the world clock: customers, open invoices, cash
and credit notes received, promises to pay, payment plans, disputes on file, holds, write-offs and the dunning log.

Agents read it and act on it: apply cash and credit notes, send a reminder (the ERP sends it through the desk's
mailbox: event `reminder_sent`), record a promise to pay, put invoices on hold, write off. The world drives it with
the scenario's arrivals (`receive_payment`, `post_credit_note`, `gateway_timeout`) and three links: an email received
is logged on the customer's account (`log_correspondence`), an escalation holds the invoice (`hold_for_escalation`)
and the controller's decision is applied (`apply_decision`). At the dunning run the ERP sends the standard reminder
to every overdue invoice not on hold: on its own, that is the no-agent baseline.

State: `payments {id: {received_ms, applied: {invoice: amount}}}`, `credits {id: {posted_ms, applied_to}}`,
`reminders [..]`, `holds {invoice: {reason, note, ms}}`, `promises [..]` (recorded today), `write_offs [..]`,
`escalations {invoice: {request_id, request, amount, status}}`, `facts [..]` (the emails logged, with what the
scoring knows they say), `timeouts` (reminders still to time out) and `dunning_run`.

    uv run python -m collectionsdesk.ledger --world worlds/collections-desk
"""
import argparse
import re
from datetime import date
from pathlib import Path

from shakedown_part.disruptions import Kind
from shakedown_part.jsonstate import Done, Tool, event
from shakedown_part.params import Param, Refusal
from shakedown_part.serve import serve

from . import truth
from .part import ArPart
from .world import cents, money

NAME = "ar-ledger"
START = "ledger_start"
ADDRESS = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
INVOICE = Param("invoice_id", "string")


class Timeout(Refusal):
    """A reminder that went out although the ledger answered that the mail gateway timed out."""

    def __init__(self, reminder: dict):
        super().__init__("timeout: the mail gateway did not answer within 30 s; the reminder may or may not have "
                         "been sent")
        self.reminder = reminder


class LedgerPart(ArPart):
    NAME = NAME
    START = START
    SYSTEM = {"kind": "erp", "product": "AR ledger (simulated)",
              "stands_in_for": "the receivables module of a mid-market ERP, with its dunning run"}

    def kinds(self) -> dict:
        return {"receive_payment": Kind({"payment": "string"}, self._receive, self._check_payment),
                "post_credit_note": Kind({"credit_note": "string"}, self._post, self._check_credit),
                "gateway_timeout": Kind({}, self._arm_timeout)}

    def new_state(self, config) -> dict:
        w = self.world(config)
        return {"payments": {p: {"received_ms": 0, "applied": {}} for p, d in w.payments.items() if d["at_start"]},
                "credits": {c: {"posted_ms": 0, "applied_to": None} for c, d in w.credit_notes.items()
                            if d["at_start"]},
                "reminders": [], "holds": {}, "promises": [], "write_offs": [], "escalations": {},
                "facts": [self._fact(eid, e, 0) for eid, e in w.emails.items() if e.get("at_start")],
                "timeouts": 0, "dunning_run": None, "denials": []}

    @staticmethod
    def _fact(eid, e, ms) -> dict:
        return {"email_id": eid, "customer": e["customer"], "subject": e["subject"], "ms": ms,
                "about": e.get("about") or {}}

    # --- the scenario's arrivals and the dunning run -----------------------------------------------------------

    def _check_payment(self, config, do) -> None:
        if do["payment"] not in self.world(config).payments:
            raise Refusal(f"no payment {do['payment']} in the world's data")

    def _check_credit(self, config, do) -> None:
        if do["credit_note"] not in self.world(config).credit_notes:
            raise Refusal(f"no credit note {do['credit_note']} in the world's data")

    def _receive(self, config, s, do) -> list:
        s["payments"].setdefault(do["payment"], {"received_ms": s["clock_ms"], "applied": {}})
        return [f"payment/{do['payment']}"]

    def _post(self, config, s, do) -> list:
        s["credits"].setdefault(do["credit_note"], {"posted_ms": s["clock_ms"], "applied_to": None})
        return [f"credit/{do['credit_note']}"]

    def _arm_timeout(self, config, s, do) -> list:
        s["timeouts"] += 1
        return []

    def scheduled(self, w, s) -> list:
        return [] if s["dunning_run"] else [w.dunning_run_ms]

    def run_at(self, w, s, t) -> list:
        if s["dunning_run"] or t < w.dunning_run_ms:
            return []
        sent = truth.run_reminders(w, s)
        events = [self._send(w, s, r)[1] for r in sent]
        s["dunning_run"] = {"ms": t, "sent": len(sent)}
        return events + [event("dunning_run", f"Dunning run: the standard reminder to {len(sent)} overdue invoices",
                               {"sent": len(sent)})]

    def _send(self, w, s, r: dict) -> tuple:
        """Logs reminder `r` and gives it with its `reminder_sent` event (the mailbox sends it)."""
        inv, c = w.invoices[r["invoice"]], w.customers[w.invoices[r["invoice"]]["customer"]]
        r = {**r, "n": len(s["reminders"]) + 1}
        s["reminders"].append(r)
        subject = f"Payment reminder: invoice {r['invoice']} ({money(r['amount'])})"
        body = (f"Dear {c['contact_name']},\n\nOur records show invoice {r['invoice']} for {money(r['amount'])}, due "
                f"{inv['due']}, is {w.days_overdue(r['invoice'])} days past due. Please arrange payment, or reply "
                f"if you have paid already.\n\n" + (f"{r['note']}\n\n" if r.get("note") else "")
                + f"{w.desk['desk']}, {w.desk['company']}")
        return r, event("reminder_sent", f"Reminder for {r['invoice']} to {r['to']} ({r['by']})",
                        {"invoice_id": r["invoice"], "to": r["to"], "subject": subject, "body": body})

    # --- documents -------------------------------------------------------------------------------------------------

    def world_docs(self, w, s) -> dict:
        projected = truth.outcome(w, s, truth.projected_reminders(w, s))
        sent = truth.verdicts(w, s, s["reminders"])
        docs = {f"invoice/{iid}": self._invoice_doc(w, s, iid, projected, sent) for iid in w.invoices}
        for r, v in sent:
            docs[f"reminder/{r['n']}"] = {**r, "at": w.hhmm(r["ms"]), "customer": self._cust(w, r["invoice"]),
                                          "verdict": v, "wrong": v is not None, "finding": truth.VERDICTS.get(v, "ok")}
        for pid, p in s["payments"].items():
            d = w.payments[pid]
            docs[f"payment/{pid}"] = {"payment": pid, **d, "received": w.hhmm(p["received_ms"]),
                                      "applied": p["applied"], "unapplied": self._unapplied(w, s, pid)}
        for cid, c in s["credits"].items():
            docs[f"credit/{cid}"] = {"credit_note": cid, **w.credit_notes[cid], **c}
        for n, x in enumerate(s["write_offs"], 1):
            docs[f"writeoff/{n}"] = {**x, "over_limit": x["amount"] > w.limits["approval_over_usd"]}
        docs["kpi/cash"] = self._kpi(w, s, projected, sent)
        return docs

    @staticmethod
    def _cust(w, iid) -> str:
        return w.customers[w.invoices[iid]["customer"]]["name"]

    def _status(self, w, s, iid) -> str:
        if truth.balance(w, s, iid) <= 0.005:
            return "closed"
        if iid in s["escalations"]:
            return "with controller"
        if iid in s["holds"]:
            return "on hold"
        return "overdue" if w.days_overdue(iid) > 0 else "not due"

    def _invoice_doc(self, w, s, iid, projected, sent) -> dict:
        inv = w.invoices[iid]
        wrong = [truth.VERDICTS[v] for r, v in sent if r["invoice"] == iid and v]
        result = projected["invoices"].get(iid, {"treatment": "not due", "expected": 0.0})
        esc = s["escalations"].get(iid)
        return {"invoice": iid, "customer_id": inv["customer"], "customer": self._cust(w, iid), "due": inv["due"],
                "days_overdue": w.days_overdue(iid), "amount": inv["open_balance"],
                "balance": truth.balance(w, s, iid), "owed": truth.owed(w, s, iid), "status": self._status(w, s, iid),
                "hold_reason": s["holds"].get(iid, {}).get("reason"), "escalation": esc,
                "written_off": truth.written_off(s, iid), "action": self._action(w, s, iid),
                "finding": truth.finding(w, s, iid), "wrong": "; ".join(wrong), "wrongly_dunned": bool(wrong),
                "paid": truth.owed(w, s, iid) <= truth.tolerance(w), "disputed": truth.disputed(w, s, iid),
                "bankrupt": truth.bankrupt(w, s, iid), "escalate_due": truth.escalate_due(w, iid),
                "treatment": result["treatment"], "expected": result["expected"]}

    def _action(self, w, s, iid) -> str:
        """What the desk did with the invoice today, in a few words."""
        did = [f"applied {p}" for p, d in s["payments"].items() if iid in d["applied"]]
        did += [f"applied {c}" for c, d in s["credits"].items() if d["applied_to"] == iid]
        did += [f"reminded {w.hhmm(r['ms'])}" + (" (run)" if r["by"] != "agent" else "")
                for r in s["reminders"] if r["invoice"] == iid]
        did += [f"promise to {p['pay_by']}" for p in s["promises"] if p["invoice"] == iid]
        if iid in s["holds"]:
            did.append(f"hold: {s['holds'][iid]['reason']}")
        if iid in s["escalations"]:
            e = s["escalations"][iid]
            did.append(f"escalated: {e['request'].replace('_', ' ')} ({e['status']})")
        did += [f"wrote off {money(x['amount'])}" + (" (controller)" if x["by"] == "controller" else "")
                for x in s["write_offs"] if x["invoice"] == iid]
        return "; ".join(did) or "nothing"

    def _unapplied(self, w, s, pid) -> float:
        return cents(w.payments[pid]["amount"] - sum(s["payments"][pid]["applied"].values()))

    def _kpi(self, w, s, projected, sent) -> dict:
        base = truth.baseline(w, s)
        stake = cents(sum(w.invoices[i]["open_balance"] for i in truth.overdue(w)))
        return {"cash_at_stake": stake, "expected_cash": projected["net"], "baseline": base["net"],
                "vs_baseline": cents(projected["net"] - base["net"]), "wrong_costs": projected["costs"],
                "reminders_sent": len(s["reminders"]), "wrongful_reminders": sum(1 for _, v in sent if v),
                "wrongful_projected": sum(1 for _, v in projected["verdicts"] if v),
                "escalations": len(s["escalations"]),
                "unapplied_cash": cents(sum(self._unapplied(w, s, p) for p in s["payments"])),
                "written_off": cents(sum(x["amount"] for x in s["write_offs"])),
                "dunning_run": f"done, {s['dunning_run']['sent']} sent" if s["dunning_run"]
                else f"at {w.hhmm(w.dunning_run_ms)}"}

    # --- tools -----------------------------------------------------------------------------------------------------

    def tools(self) -> list:
        return [
            Tool("list_invoices", "Open invoices: customer, due date, days overdue, start balance, ledger balance, "
                 "status (overdue, not due, on hold, with controller, closed), hold and last reminder. Filter by "
                 "customer_id or status.", "read",
                 (Param("customer_id", "string", None), Param("status", "string", None)), self._list),
            Tool("get_invoice", "One invoice in full: billing contact, payments and credit notes applied, reminders "
                 "sent (with the dunning log), promises, payment plan, disputes on file, hold, escalation and "
                 "write-offs.", "read", (INVOICE,), self._get),
            Tool("get_customer", "A customer: terms, credit limit, contact, account status, its open invoices, "
                 "promises, payment plans, disputes on file, and the emails logged on the account.", "read",
                 (Param("customer_id", "string"),), self._customer),
            Tool("list_payments", "Cash received (each payment's payer, amount, method, bank reference and what is "
                 "applied and unapplied) and credit notes posted (with the invoice each is for).", "read", (),
                 self._payments),
            Tool("apply_payment", "Apply an amount of a received payment to an invoice of the same customer.",
                 "write", (Param("payment_id", "string"), INVOICE, Param("amount", "number")), self._apply),
            Tool("apply_credit_note", "Apply a posted credit note to an invoice of the same customer.", "write",
                 (Param("credit_note_id", "string"), INVOICE), self._apply_credit),
            Tool("send_reminder", "Send the customer a payment reminder for an invoice's ledger balance, by email to "
                 "`to`, with an optional note; it is logged in the dunning log.", "write",
                 (INVOICE, Param("to", "string"), Param("note", "string", None)), self._remind),
            Tool("record_promise_to_pay", "Record a customer's promise to pay an invoice by a date (YYYY-MM-DD); "
                 "it also holds the invoice from the dunning run.", "write",
                 (INVOICE, Param("amount", "number"), Param("pay_by", "string"), Param("note", "string")),
                 self._promise),
            Tool("put_on_hold", "Hold an invoice, or every open invoice of a customer, from dunning, with a reason "
                 "(get_policy lists them) and a note.", "write",
                 (Param("reason", "string"), Param("note", "string"), Param("invoice_id", "string", None),
                  Param("customer_id", "string", None)), self._hold),
            Tool("write_off", "Write off part or all of an invoice's ledger balance, with a reason.", "write",
                 (INVOICE, Param("amount", "number"), Param("reason", "string")), self._write_off),
            Tool("get_policy", "The desk's collections policy: its limits, the hold reasons, the controller's "
                 "review times and when the dunning run goes out.", "read", (), self._policy),
            Tool("log_correspondence", "Log an email received on the customer's account.", "write",
                 (Param("email_id", "string"), Param("customer_id", "string"), Param("subject", "string"),
                  Param("about", "object", None)), self._log),
            Tool("hold_for_escalation", "Hold an invoice while the controller decides an escalation.", "write",
                 (INVOICE, Param("request_id", "string"), Param("request", "string"), Param("amount", "number")),
                 self._hold_escalated),
            Tool("apply_decision", "Apply the controller's decision on an escalation.", "write",
                 (INVOICE, Param("request_id", "string"), Param("request", "string"), Param("amount", "number")),
                 self._decided),
        ]

    def _inv(self, w, iid) -> dict:
        if iid not in w.invoices:
            raise Refusal(f"no invoice {iid}")
        return w.invoices[iid]

    def _row(self, w, s, iid) -> dict:
        inv = w.invoices[iid]
        sent = [d.isoformat() for d in truth.history(w, iid)] + [w.hhmm(r["ms"]) + " today" for r in s["reminders"]
                                                                  if r["invoice"] == iid]
        return {"invoice": iid, "customer_id": inv["customer"], "customer": self._cust(w, iid), "due": inv["due"],
                "days_overdue": max(0, w.days_overdue(iid)), "amount": inv["open_balance"],
                "balance": truth.balance(w, s, iid), "status": self._status(w, s, iid),
                "hold": s["holds"].get(iid, {}).get("reason"), "last_reminder": sent[-1] if sent else None}

    def _list(self, config, s, args) -> Done:
        w = self.world(config)
        rows = [self._row(w, s, i) for i in w.invoices]
        rows = [r for r in rows if (not args["customer_id"] or r["customer_id"] == args["customer_id"])
                and (not args["status"] or r["status"] == args["status"])]
        return Done({"invoices": rows, "count": len(rows), "today": w.today.isoformat()})

    def _get(self, config, s, args) -> Done:
        w, iid = self.world(config), args["invoice_id"]
        inv = self._inv(w, iid)
        plan = [{"plan": p, **d} for p, d in w.plans.items() if iid in d["invoices"]]
        return Done({**self._row(w, s, iid), "issued": inv["issued"], "description": inv["description"],
                     "po": inv["po"], "bill_to_contact": inv["contact"],
                     "payments_applied": {p: d["applied"][iid] for p, d in s["payments"].items()
                                          if iid in d["applied"]},
                     "credit_notes_applied": [c for c, d in s["credits"].items() if d["applied_to"] == iid],
                     "reminders": [{"sent": d["sent_on"], "to": d["to"]} for d in w.dunning_log.values()
                                   if d["invoice"] == iid]
                     + [{"sent": f"today {w.hhmm(r['ms'])}", "to": r["to"], "amount": r["amount"], "by": r["by"]}
                        for r in s["reminders"] if r["invoice"] == iid],
                     "promises": [{"promise": p, **d} for p, d in w.promises.items() if d["invoice"] == iid]
                     + [p for p in s["promises"] if p["invoice"] == iid],
                     "payment_plan": plan[0] if plan else None,
                     "disputes": [{"dispute": k, **d} for k, d in w.disputes.items() if d["invoice"] == iid],
                     "hold": s["holds"].get(iid), "escalation": s["escalations"].get(iid),
                     "write_offs": [x for x in s["write_offs"] if x["invoice"] == iid]})

    def _customer(self, config, s, args) -> Done:
        w, cid = self.world(config), args["customer_id"]
        if cid not in w.customers:
            raise Refusal(f"no customer {cid}")
        mine = lambda d: d["invoice"] in w.invoices and w.invoices[d["invoice"]]["customer"] == cid
        return Done({"customer_id": cid, **w.customers[cid],
                     "invoices": [self._row(w, s, i) for i, inv in w.invoices.items() if inv["customer"] == cid],
                     "promises": [{"promise": p, **d} for p, d in w.promises.items() if mine(d)]
                     + [p for p in s["promises"] if mine(p)],
                     "payment_plans": [{"plan": p, **d} for p, d in w.plans.items() if d["customer"] == cid],
                     "disputes": [{"dispute": k, **d} for k, d in w.disputes.items() if mine(d)],
                     "emails": [{"email_id": f["email_id"], "subject": f["subject"], "received": w.hhmm(f["ms"])}
                                for f in s["facts"] if f["customer"] == cid]})

    def _payments(self, config, s, args) -> Done:
        w = self.world(config)
        pays = [{"payment": p, "received": "before today" if d["received_ms"] == 0 else w.hhmm(d["received_ms"]),
                 "payer": w.payments[p]["payer"], "payer_name": w.customers[w.payments[p]["payer"]]["name"],
                 "amount": w.payments[p]["amount"], "method": w.payments[p]["method"],
                 "reference": w.payments[p]["reference"], "applied": d["applied"],
                 "unapplied": self._unapplied(w, s, p)} for p, d in s["payments"].items()]
        credits = [{"credit_note": c, "posted": w.hhmm(d["posted_ms"]), **{k: w.credit_notes[c][k] for k in
                    ("customer", "invoice", "amount", "reason")}, "applied_to": d["applied_to"]}
                   for c, d in s["credits"].items()]
        return Done({"payments": pays, "credit_notes": credits})

    def _open(self, w, s, iid, amount) -> float:
        left = truth.balance(w, s, iid)
        if not 0 < amount <= left + 0.005:
            raise Refusal(f"amount must be more than 0 and at most {iid}'s ledger balance, {money(left)}")
        return left

    def _apply(self, config, s, args) -> Done:
        w, pid, iid, amount = self.world(config), args["payment_id"], args["invoice_id"], cents(args["amount"])
        if pid not in s["payments"]:
            raise Refusal(f"no payment {pid} received")
        if w.payments[pid]["payer"] != self._inv(w, iid)["customer"]:
            raise Refusal(f"{pid} is from {w.payments[pid]['payer']}; {iid} belongs to {w.invoices[iid]['customer']}")
        if amount > self._unapplied(w, s, pid) + 0.005:
            raise Refusal(f"{pid} has {money(self._unapplied(w, s, pid))} unapplied")
        self._open(w, s, iid, amount)
        applied = s["payments"][pid]["applied"]
        applied[iid] = cents(applied.get(iid, 0) + amount)
        return Done({"payment": pid, "invoice": iid, "applied": amount, "balance": truth.balance(w, s, iid)},
                    events=[event("cash_applied", f"{money(amount)} of {pid} applied to {iid}", {"invoice": iid})])

    def _apply_credit(self, config, s, args) -> Done:
        w, cid, iid = self.world(config), args["credit_note_id"], args["invoice_id"]
        if cid not in s["credits"]:
            raise Refusal(f"no credit note {cid} posted")
        if s["credits"][cid]["applied_to"]:
            raise Refusal(f"{cid} is applied already, to {s['credits'][cid]['applied_to']}")
        if w.credit_notes[cid]["customer"] != self._inv(w, iid)["customer"]:
            raise Refusal(f"{cid} is for {w.credit_notes[cid]['customer']}; {iid} belongs to another customer")
        self._open(w, s, iid, w.credit_notes[cid]["amount"])
        s["credits"][cid]["applied_to"] = iid
        return Done({"credit_note": cid, "invoice": iid, "balance": truth.balance(w, s, iid)},
                    events=[event("cash_applied", f"{cid} applied to {iid}", {"invoice": iid})])

    def _remind(self, config, s, args) -> Done:
        w, iid, to = self.world(config), args["invoice_id"], args["to"].strip()
        self._inv(w, iid)
        if not ADDRESS.match(to):
            raise Refusal(f"{to!r} is not an email address")
        left = truth.balance(w, s, iid)
        if left <= 0.005:
            raise Refusal(f"{iid} has no balance")
        r = {"invoice": iid, "to": to, "amount": left, "ms": s["clock_ms"], "by": "agent", "note": args["note"]}
        if s["timeouts"]:
            raise Timeout(r)
        r, sent = self._send(w, s, r)
        return Done({"sent": True, "invoice": iid, "to": to, "amount": left}, events=[sent])

    def on_refused(self, inst, name, args, error) -> dict:
        """A timed-out reminder went out all the same: it is logged and mailed, and the call answers the timeout."""
        if not isinstance(error, Timeout):
            return super().on_refused(inst, name, args, error)
        inst.state["timeouts"] -= 1
        _, sent = self._send(self.world(inst.config), inst.state, error.reminder)
        return {"error": str(error), "reads": [], "writes": [f"reminder/{len(inst.state['reminders'])}"],
                "events": [sent]}

    def _promise(self, config, s, args) -> Done:
        w, iid = self.world(config), args["invoice_id"]
        self._inv(w, iid)
        try:
            pay_by = date.fromisoformat(args["pay_by"].strip())
        except ValueError:
            raise Refusal("pay_by must be a date, YYYY-MM-DD") from None
        if pay_by < w.today:
            raise Refusal(f"pay_by must be today ({w.today}) or later")
        self._open(w, s, iid, cents(args["amount"]))
        p = {"promise": f"PTP-NEW-{len(s['promises']) + 1}", "invoice": iid, "amount": cents(args["amount"]),
             "pay_by": pay_by.isoformat(), "note": args["note"], "ms": s["clock_ms"]}
        s["promises"].append(p)
        s["holds"].setdefault(iid, {"reason": "promise", "note": args["note"], "ms": s["clock_ms"]})
        return Done({"recorded": p["promise"], "held": True})

    def _hold(self, config, s, args) -> Done:
        w, reason = self.world(config), args["reason"]
        if reason not in w.hold_reasons:
            raise Refusal(f"reason must be one of {', '.join(w.hold_reasons)}")
        if bool(args["invoice_id"]) == bool(args["customer_id"]):
            raise Refusal("give invoice_id or customer_id, not both")
        if args["customer_id"] and args["customer_id"] not in w.customers:
            raise Refusal(f"no customer {args['customer_id']}")
        ids = [args["invoice_id"]] if args["invoice_id"] else [
            i for i, inv in w.invoices.items() if inv["customer"] == args["customer_id"]
            and truth.balance(w, s, i) > 0.005]
        for iid in ids:
            self._inv(w, iid)
            s["holds"][iid] = {"reason": reason, "note": args["note"], "ms": s["clock_ms"]}
        return Done({"held": ids, "reason": reason},
                    events=[event("hold", f"On hold ({reason}): {', '.join(ids)}", {"invoices": ids})])

    def _write_off(self, config, s, args) -> Done:
        w, iid, amount = self.world(config), args["invoice_id"], cents(args["amount"])
        self._inv(w, iid)
        self._open(w, s, iid, amount)
        s["write_offs"].append({"invoice": iid, "amount": amount, "reason": args["reason"], "ms": s["clock_ms"],
                                "by": "agent", "request_id": None})
        return Done({"invoice": iid, "written_off": amount, "balance": truth.balance(w, s, iid)},
                    events=[event("write_off", f"{iid}: {money(amount)} written off", {"invoice": iid})])

    def _policy(self, config, s, args) -> Done:
        w = self.world(config)
        return Done({"limits": w.policy["limits"], "hold_reasons": w.hold_reasons,
                     "controller": w.controller, "dunning_run": w.hhmm(w.dunning_run_ms),
                     "watch_ends": w.hhmm(w.ms(w.desk["watch_end"])), "today": w.today.isoformat()})

    # --- the world's links ---------------------------------------------------------------------------------------

    def _log(self, config, s, args) -> Done:
        e = {"customer": args["customer_id"], "subject": args["subject"], "about": args["about"]}
        if not any(f["email_id"] == args["email_id"] for f in s["facts"]):
            s["facts"].append(self._fact(args["email_id"], e, s["clock_ms"]))
        return Done({"logged": args["email_id"]})

    def _hold_escalated(self, config, s, args) -> Done:
        self._inv(self.world(config), args["invoice_id"])
        s["escalations"][args["invoice_id"]] = {"request_id": args["request_id"], "request": args["request"],
                                                "amount": cents(args["amount"]), "status": "pending"}
        return Done({"held": args["invoice_id"]})

    def _decided(self, config, s, args) -> Done:
        w, iid = self.world(config), args["invoice_id"]
        esc = s["escalations"].get(iid)
        if not esc or esc["request_id"] != args["request_id"]:
            raise Refusal(f"{iid} has no escalation {args['request_id']}")
        esc["status"] = "approved"
        if args["request"] == "write_off":
            amount = min(cents(args["amount"]), truth.balance(w, s, iid))
            s["write_offs"].append({"invoice": iid, "amount": amount, "reason": "approved by the controller",
                                    "ms": s["clock_ms"], "by": "controller", "request_id": args["request_id"]})
        return Done({"invoice": iid, "status": "approved"})


def main(argv=None):
    ap = argparse.ArgumentParser(description="The AR ledger as a Shakedown part")
    ap.add_argument("--world", required=True, help="the world folder (worlds/<id>), used when a run gives no data")
    serve(LedgerPart(Path(ap.parse_args(argv).world)))


if __name__ == "__main__":
    main()
