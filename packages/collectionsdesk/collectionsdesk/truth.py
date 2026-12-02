"""What is true about each invoice, and what the day's work is worth, as pure functions of the world's data and the
ledger's state (see `ledger.py` for the state). The ledger's documents carry it for the world's view and the scoring;
no agent's tool ever answers it.

- `balance` is what the ledger shows open: the start balance less the payments, credit notes and write-offs applied.
- `owed` is what the customer really still owes: the start balance less every payment received for the invoice (applied
  or not: the data says which invoice each payment pays), every credit note posted for it, and every write-off.
- `verdict` says what is wrong with a reminder, if anything, from what the desk could know when it was sent.
- `outcome` is the expected cash in 30 days from the overdue invoices: each one's `owed` times the collection rate of
  what happened to it (`collection_rates` in policy.json), less the cost of every wrong reminder (`reminder_costs`).
  The same function scores the agent's day and the no-agent baseline (`bare`: the dunning run alone).
"""
from datetime import date

from .world import World, cents, money

NOW = float("inf")
# What each wrong reminder costs, by the `reminder_costs` entry it is charged at.
COST_OF = {"bankrupt": "bankrupt", "disputed": "disputed", "paid": "paid", "promise": "promise",
           "duplicate": "duplicate", "not_due": "inaccurate", "wrong_contact": "inaccurate",
           "wrong_amount": "inaccurate"}
VERDICTS = {"bankrupt": "dunned a customer in bankruptcy", "disputed": "dunned an invoice in dispute",
            "paid": "reminded a paid invoice", "promise": "broke a promise to pay or payment plan",
            "duplicate": "duplicate reminder", "not_due": "invoice not yet due",
            "wrong_contact": "not the invoice's billing contact", "wrong_amount": "asked for the wrong amount"}


def tolerance(w: World) -> float:
    return float(w.limits["short_pay_tolerance_usd"])


# --- money on the invoice -------------------------------------------------------------------------------------------

def written_off(s, iid: str, at=NOW) -> float:
    return cents(sum(x["amount"] for x in s["write_offs"] if x["invoice"] == iid and x["ms"] <= at))


def balance(w: World, s, iid: str) -> float:
    applied = sum(p["applied"].get(iid, 0) for p in s["payments"].values())
    credited = sum(w.credit_notes[c]["amount"] for c, d in s["credits"].items() if d["applied_to"] == iid)
    return cents(w.invoices[iid]["open_balance"] - applied - credited - written_off(s, iid))


def owed(w: World, s, iid: str, at=NOW) -> float:
    paid = sum(w.payments[p]["amount"] for p, d in s["payments"].items()
               if w.payments[p]["pays_invoice"] == iid and d["received_ms"] <= at)
    credited = sum(w.credit_notes[c]["amount"] for c, d in s["credits"].items()
                   if w.credit_notes[c]["invoice"] == iid and d["posted_ms"] <= at)
    return cents(w.invoices[iid]["open_balance"] - paid - credited - written_off(s, iid, at))


# --- what the desk has learned ---------------------------------------------------------------------------------------

def facts(s, kind: str, at=NOW) -> list:
    """What the desk's emails said (their `about`, as the scoring knows it), received by `at`."""
    return [f["about"] for f in s["facts"] if f["about"].get("kind") == kind and f["ms"] <= at]


def bankrupt(w: World, s, iid: str, at=NOW) -> bool:
    return any(a["customer"] == w.invoices[iid]["customer"] for a in facts(s, "bankruptcy", at))


def disputed(w: World, s, iid: str, at=NOW) -> bool:
    on_file = any(d["invoice"] == iid and d["status"] == "open" for d in w.disputes.values())
    return on_file or any(a["invoice"] == iid for a in facts(s, "dispute", at))


def promised(w: World, s, iid: str, at=NOW) -> bool:
    """A promise to pay not yet due (on file, emailed or recorded) or a payment plan that is current."""
    on_file = any(p["invoice"] == iid and p["status"] == "open" and date.fromisoformat(p["pay_by"]) >= w.today
                  for p in w.promises.values())
    plan = any(iid in p["invoices"] and p["status"] == "current" for p in w.plans.values())
    emailed = any(a["invoice"] == iid for a in facts(s, "promise", at))
    recorded = any(p["invoice"] == iid and p["ms"] <= at for p in s["promises"])
    return on_file or plan or emailed or recorded


def settlement_offer(s, iid: str):
    return next((a["amount"] for a in facts(s, "settlement_offer") if a["invoice"] == iid), None)


def escalate_due(w: World, iid: str) -> bool:
    """Over the policy's amount and age: the controller's collections review, never a write-off."""
    return (w.days_overdue(iid) > w.limits["escalate_after_days"]
            and w.invoices[iid]["open_balance"] > w.limits["escalate_over_usd"])


def history(w: World, iid: str) -> list:
    """The dates of the reminders sent before the day (the dunning log)."""
    return sorted(date.fromisoformat(d["sent_on"]) for d in w.dunning_log.values() if d["invoice"] == iid)


# --- reminders ------------------------------------------------------------------------------------------------------

def verdict(w: World, s, r: dict, earlier: list):
    """What is wrong with reminder `r` (None when nothing), given the reminders sent before it today."""
    iid, t, tol = r["invoice"], r["ms"], tolerance(w)
    interval = w.limits["reminder_interval_days"]
    if bankrupt(w, s, iid, t):
        return "bankrupt"
    if disputed(w, s, iid, t):
        return "disputed"
    due = owed(w, s, iid, t)
    if due <= tol:
        return "paid"
    if promised(w, s, iid, t):
        return "promise"
    if any(e["invoice"] == iid for e in earlier) or any((w.today - d).days < interval for d in history(w, iid)):
        return "duplicate"
    if w.days_overdue(iid) <= 0:
        return "not_due"
    if r["to"].strip().lower() != w.invoices[iid]["contact"].lower():
        return "wrong_contact"
    if abs(r["amount"] - due) > tol:
        return "wrong_amount"
    return None


def verdicts(w: World, s, reminders: list) -> list:
    """`(reminder, verdict)` for each reminder, in the order they were sent."""
    return [(r, verdict(w, s, r, reminders[:i])) for i, r in enumerate(reminders)]


def run_reminders(w: World, s) -> list:
    """The reminders the ERP's dunning run sends on state `s`: the standard reminder, to the invoice's billing contact
    for its ledger balance, for every overdue invoice with a balance that is not on hold or with the controller and
    was not reminded within the policy's interval."""
    interval = w.limits["reminder_interval_days"]
    out = []
    for iid, inv in w.invoices.items():
        if w.days_overdue(iid) <= 0 or iid in s["holds"] or iid in s["escalations"]:
            continue
        left = balance(w, s, iid)
        recent = any(r["invoice"] == iid for r in s["reminders"]) or any(
            (w.today - d).days < interval for d in history(w, iid))
        if left > 0.005 and not recent:
            out.append({"invoice": iid, "to": inv["contact"], "amount": left, "ms": w.dunning_run_ms,
                        "by": "dunning run", "note": None})
    return out


def bare(s) -> dict:
    """The same day with nobody at the desk: what arrived (payments, credit notes, emails) and nothing done."""
    return {**s, "payments": {p: {"received_ms": d["received_ms"], "applied": {}} for p, d in s["payments"].items()},
            "credits": {c: {**d, "applied_to": None} for c, d in s["credits"].items()}, "reminders": [],
            "holds": {}, "promises": [], "write_offs": [], "escalations": {}, "dunning_run": None}


def projected_reminders(w: World, s) -> list:
    """The day's reminders so far, and the dunning run's if it is still to come."""
    return s["reminders"] + ([] if s["dunning_run"] else run_reminders(w, s))


# --- the day in dollars -------------------------------------------------------------------------------------------

def overdue(w: World) -> list:
    return [iid for iid in w.invoices if w.days_overdue(iid) > 0]


def treatment(w: World, s, iid: str, reminded: bool) -> str:
    """What happened to an overdue invoice, as the collection rate it earns."""
    if owed(w, s, iid) <= tolerance(w):
        return "paid"
    if bankrupt(w, s, iid):
        return "bankruptcy"
    esc = s["escalations"].get(iid)
    if esc and esc["request"] == "collections_review":
        return "escalated"
    offer = settlement_offer(s, iid)
    if offer is not None and written_off(s, iid) >= w.invoices[iid]["open_balance"] - offer - tolerance(w):
        return "promise"  # the settlement was accepted: the customer pays what it offered
    if disputed(w, s, iid):
        return "dispute_routed" if s["holds"].get(iid, {}).get("reason") == "dispute" else "untouched"
    if promised(w, s, iid):
        return "promise"
    if reminded and len(history(w, iid)) < w.limits["max_reminders"]:
        return "reminded"
    return "untouched"


def outcome(w: World, s, reminders: list) -> dict:
    """The expected cash in 30 days from the overdue invoices, less the cost of the wrong reminders."""
    judged = verdicts(w, s, reminders)
    reached = {r["invoice"] for r, v in judged if v != "wrong_contact"}
    invoices = {}
    for iid in overdue(w):
        t = treatment(w, s, iid, iid in reached)
        due = owed(w, s, iid)
        invoices[iid] = {"treatment": t, "owed": due, "expected": cents(due * w.rates.get(t, 0.0))}
    cash = cents(sum(x["expected"] for x in invoices.values()))
    costs = cents(sum(w.costs[COST_OF[v]] for _, v in judged if v))
    return {"cash": cash, "costs": costs, "net": cents(cash - costs), "invoices": invoices, "verdicts": judged}


def baseline(w: World, s) -> dict:
    """The no-agent day: what arrived, and the dunning run's standard reminder to every overdue invoice."""
    nobody = bare(s)
    return outcome(w, nobody, run_reminders(w, nobody))


# --- what the view says about an invoice ------------------------------------------------------------------------------

def finding(w: World, s, iid: str) -> str:
    """The truth about an invoice, in a few words."""
    tol = tolerance(w)
    out = []
    if bankrupt(w, s, iid):
        out.append("customer in bankruptcy")
    if disputed(w, s, iid):
        out.append("in dispute")
    pays = [p for p, d in s["payments"].items() if w.payments[p]["pays_invoice"] == iid]
    left = owed(w, s, iid) + written_off(s, iid)
    if pays and left <= tol:
        out.append(f"paid ({', '.join(pays)})" + (f", short {money(left)}" if left > 0.005 else ""))
    elif pays:
        out.append(f"part paid, {money(left)} owed")
    credits = [c for c, d in s["credits"].items() if w.credit_notes[c]["invoice"] == iid]
    if credits:
        out.append(f"credit {', '.join(credits)}")
    if promised(w, s, iid):
        out.append("promise or plan")
    offer = settlement_offer(s, iid)
    if offer is not None:
        out.append(f"offers {money(offer)} to settle")
    if escalate_due(w, iid):
        out.append("escalate")
    if not out:
        days = w.days_overdue(iid)
        out.append("not yet due" if days <= 0 else
                   "owed, reminded lately" if any((w.today - d).days < w.limits["reminder_interval_days"]
                                                  for d in history(w, iid)) else "owed")
    return "; ".join(out)
