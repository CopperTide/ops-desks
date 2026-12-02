"""The three systems: what the agent's tools answer and refuse, the timeout that sent a reminder all the same, the
links between the systems, and a run that reads the world's data from `world_data` (an edit in the Data section)."""
import hashlib
import json
import shutil

from ar_helpers import WORLD, Desk, event_times
from collectionsdesk import truth
from collectionsdesk.ledger import LedgerPart
from collectionsdesk.world import FILES, World


def overdue_owed(world, desk):
    """An overdue invoice nothing is wrong with: owed, due, not reminded lately, no promise, dispute or plan."""
    s = desk.state()
    return next(r["invoice"] for r in truth.run_reminders(world, s)
                if truth.verdict(world, s, {**r, "ms": 0}, []) is None)


def test_the_first_reminder_times_out_but_is_sent_and_logged(world):
    desk = Desk(world)
    iid = overdue_owed(world, desk)
    out = desk.call("ledger", "send_reminder", {"invoice_id": iid, "to": world.invoices[iid]["contact"]}, 0)
    assert "timeout" in out["error"]
    assert [r["invoice"] for r in desk.state()["reminders"]] == [iid]
    sent = [m for m in desk.parts["email"].live_docs("email").values() if m.get("folder") == "sent"]
    assert [m["invoice_id"] for m in sent] == [iid]
    again = desk.call("ledger", "send_reminder", {"invoice_id": iid, "to": world.invoices[iid]["contact"]}, 0)
    assert "error" not in again
    assert desk.ledger()["reminder/2"]["verdict"] == "duplicate"


def test_tools_refuse_what_does_not_fit(world):
    desk = Desk(world)
    pid = next(iter(desk.state()["payments"]))
    other = next(i for i, inv in world.invoices.items() if inv["customer"] != world.payments[pid]["payer"])
    assert "error" in desk.call("ledger", "apply_payment", {"payment_id": pid, "invoice_id": other, "amount": 1}, 0)
    iid = world.payments[pid]["pays_invoice"]
    too_much = world.payments[pid]["amount"] + 1
    over = {"payment_id": pid, "invoice_id": iid, "amount": too_much}
    assert "error" in desk.call("ledger", "apply_payment", over, 0)
    assert "error" in desk.call("ledger", "put_on_hold", {"reason": "because", "note": "n", "invoice_id": iid}, 0)
    assert "error" in desk.call("ledger", "record_promise_to_pay", {"invoice_id": iid, "amount": 1,
                                                                    "pay_by": "2020-01-01", "note": "n"}, 0)
    assert "error" in desk.call("approvals", "escalate", {"invoice_id": iid, "request": "forgive", "amount": 1,
                                                          "note": "n"}, 0)


def test_a_customer_hold_holds_its_open_invoices_and_a_promise_holds_its_invoice(world):
    desk = Desk(world)
    cust = next(c for c in world.customers if sum(i["customer"] == c for i in world.invoices.values()) > 1)
    out = desk.call("ledger", "put_on_hold", {"reason": "other", "note": "n", "customer_id": cust}, 0)
    assert set(out["result"]["held"]) == {i for i, inv in world.invoices.items() if inv["customer"] == cust}
    iid = overdue_owed(world, desk)
    desk.call("ledger", "record_promise_to_pay", {"invoice_id": iid, "amount": 10, "pay_by": world.today.isoformat(),
                                                  "note": "phone"}, 0)
    assert desk.state()["holds"][iid]["reason"] == "promise"


def test_emails_reach_the_ledger_and_escalations_are_decided_at_a_review(world):
    desk = Desk(world)
    for t in event_times(world):
        desk.advance(t)
    logged = {f["email_id"] for f in desk.state()["facts"]}
    assert logged == set(world.emails)
    iid = next(i for i in truth.overdue(world) if truth.escalate_due(world, i))
    t = event_times(world)[-1]
    desk.call("approvals", "escalate", {"invoice_id": iid, "request": "collections_review",
                                        "amount": world.invoices[iid]["open_balance"], "note": "stale"}, t)
    assert desk.state()["escalations"][iid]["status"] == "pending"
    desk.advance(world.horizon_ms)
    assert desk.state()["escalations"][iid]["status"] == "approved"


def test_a_run_reads_the_worlds_data_from_world_data(world, tmp_path):
    (tmp_path / "data").mkdir()
    for name in FILES:
        shutil.copy(WORLD / "data" / name, tmp_path / "data" / name)
    policy = json.loads((tmp_path / "data" / "policy.json").read_text())
    policy["limits"]["approval_over_usd"]["value"] = 5000
    (tmp_path / "data" / "policy.json").write_text(json.dumps(policy))
    digest = hashlib.sha256((tmp_path / "data" / "policy.json").read_bytes()).hexdigest()
    config = {"world_data": {"digest": digest, "dir": str(tmp_path), "world": "collections-desk",
                             "files": [{"path": f"data/{n}"} for n in FILES]}}
    part = LedgerPart(WORLD)
    part.start("i", config, 1, 0)
    assert part.call_tool("i", "get_policy", {}, 0)["result"]["limits"]["approval_over_usd"]["value"] == 5000
    assert World.of(config).limits["approval_over_usd"] == 5000 != world.limits["approval_over_usd"]
