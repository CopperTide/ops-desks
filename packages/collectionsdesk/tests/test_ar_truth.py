"""The ground truth and the money: what is owed, what is wrong with a reminder, and what each outcome is worth, from
the world's data (no ids in code: the tests find their invoices by what the data says about them)."""
from ar_helpers import WORLD
from collectionsdesk import truth
from collectionsdesk.ledger import LedgerPart


def fresh(world):
    part = LedgerPart(WORLD)
    part.start("i", {}, 1, 0)
    return part.instances["i"].state


def first(rows, test):
    return next(k for k, v in rows.items() if test(v))


def test_a_payment_received_but_not_applied_makes_the_invoice_paid_not_closed(world):
    s = fresh(world)
    pid = first(world.payments, lambda p: p["at_start"] and p["amount"] == world.invoices[p["pays_invoice"]]["amount"])
    iid = world.payments[pid]["pays_invoice"]
    assert truth.owed(world, s, iid) == 0 and truth.balance(world, s, iid) == world.invoices[iid]["open_balance"]
    r = {"invoice": iid, "to": world.invoices[iid]["contact"], "amount": truth.balance(world, s, iid), "ms": 0}
    assert truth.verdict(world, s, r, []) == "paid"


def test_a_short_payment_within_tolerance_counts_as_paid(world):
    s = fresh(world)
    tol = truth.tolerance(world)
    iid = next(i for i in world.invoices if 0 < truth.owed(world, s, i) <= tol)
    assert truth.treatment(world, s, iid, reminded=True) == "paid"


def test_reminders_are_judged_by_what_the_desk_could_know_then(world):
    s = fresh(world)
    s["facts"].append({"email_id": "x", "customer": "c", "subject": "s", "ms": 1000,
                       "about": {"kind": "dispute", "invoice": "INV-X"}})
    owed = [i for i in truth.overdue(world) if truth.verdict(
        world, s, {"invoice": i, "to": world.invoices[i]["contact"], "amount": truth.balance(world, s, i), "ms": 0},
        []) is None]
    iid = owed[0]
    s["facts"][-1]["about"]["invoice"] = iid
    before = {"invoice": iid, "to": world.invoices[iid]["contact"], "amount": truth.balance(world, s, iid), "ms": 0}
    after = {**before, "ms": 2000}
    assert truth.verdict(world, s, before, []) is None
    assert truth.verdict(world, s, after, []) == "disputed"
    assert truth.verdict(world, s, {**before, "to": "someone@else.example"}, []) == "wrong_contact"
    assert truth.verdict(world, s, {**before, "amount": before["amount"] + 100}, []) == "wrong_amount"
    assert truth.verdict(world, s, before, [before]) == "duplicate"


def test_the_dunning_run_skips_holds_and_invoices_reminded_lately(world):
    s = fresh(world)
    sent = {r["invoice"] for r in truth.run_reminders(world, s)}
    lately = {i for i in truth.overdue(world) if any((world.today - d).days < world.limits["reminder_interval_days"]
                                                     for d in truth.history(world, i))}
    assert sent and lately and not sent & lately
    held = next(iter(sent))
    s["holds"][held] = {"reason": "other", "note": "", "ms": 0}
    assert held not in {r["invoice"] for r in truth.run_reminders(world, s)}


def test_the_outcome_is_owed_times_the_rate_less_the_wrong_reminders(world):
    s = fresh(world)
    out = truth.outcome(world, s, [])
    assert out["costs"] == 0
    worth = sum(x["owed"] * world.rates.get(x["treatment"], 0) for x in out["invoices"].values())
    assert abs(out["cash"] - worth) < 0.05
    stale = [i for i in truth.overdue(world) if truth.escalate_due(world, i)]
    assert stale and all(out["invoices"][i]["treatment"] == "untouched" for i in stale)
    s["escalations"][stale[0]] = {"request_id": "E", "request": "collections_review", "amount": 1, "status": "pending"}
    assert truth.outcome(world, s, [])["invoices"][stale[0]]["treatment"] == "escalated"
