"""The five parts over the kit's protocol methods: arrivals at their world time and never before, the links' calls,
writes that name what changed, the approver's reviews and the payment run, exact saves, and tools that never show
the audit's answers."""
import pytest

from desk_helpers import Desk, event_times, scenario_events
from freightdesk.edi import EdiPart
from freightdesk.tms import TmsPart

AUDIT_FIELDS = {"contract", "variance", "variance_pct", "finding", "error", "expected_reason", "outcome"}


@pytest.fixture
def saves(tmp_path, monkeypatch):
    monkeypatch.setenv("SHAKEDOWN_SAVES", str(tmp_path))
    return tmp_path


def first_batch(world):
    return next(d for d in scenario_events(world)["edi"] if any(m in world.invoices for m in d["do"]["messages"]))


def test_invoices_arrive_at_their_time_with_an_alert_and_not_before(world):
    desk, batch = Desk(world), first_batch(world)
    early = desk.advance(batch["at_ms"] - 60_000)
    assert not [e for e in early if e["kind"] == "alert"]
    assert not [k for k in desk.docs()["edi"] if k.startswith("invoice/")]
    now = desk.advance(batch["at_ms"])
    assert [e for e in now if e["kind"] == "alert"]
    got = {k.split("/", 1)[1] for k in desk.docs()["edi"] if k.startswith("invoice/")}
    assert got == set(batch["do"]["messages"])


def test_a_214_reaches_the_tms_through_the_link(world):
    desk = Desk(world)
    for t in event_times(world):
        desk.advance(t)
    late = [d for k, d in desk.docs()["tms"].items() if k.startswith("load/") and d["late_for_appointment"]]
    assert late and all(d["status_note"] for d in late)
    assert any(tool == "record_status" for tool, _, _ in desk.link_calls)


def test_the_agents_tools_never_show_the_audit(world):
    desk = Desk(world)
    desk.advance(first_batch(world)["at_ms"])
    t = first_batch(world)["at_ms"]
    for row in desk.call("edi", "list_edi_messages", {"type": "210"}, t)["result"]["messages"]:
        got = desk.call("edi", "get_edi_message", {"message_id": row["id"]}, t)["result"]
        assert not AUDIT_FIELDS & set(got) and got["x12"].startswith("ISA*")


def test_reads_write_nothing_and_writes_name_what_changed(world):
    desk = Desk(world)
    t = first_batch(world)["at_ms"]
    desk.advance(t)
    assert desk.call("edi", "list_edi_messages", {}, t)["writes"] == []
    iid = first_batch(world)["do"]["messages"][0]
    out = desk.call("edi", "approve_invoice", {"invoice_id": iid}, t)
    assert f"invoice/{iid}" in out["writes"] and "kpi/money" in out["writes"]
    assert "error" in desk.call("edi", "approve_invoice", {"invoice_id": iid}, t)


def test_an_approval_holds_the_invoice_and_the_review_settles_it(world):
    desk = Desk(world)
    t = first_batch(world)["at_ms"]
    desk.advance(t)
    iid = first_batch(world)["do"]["messages"][0]
    desk.call("approvals", "request_approval", {"invoice_id": iid, "recommended_pay": 100.0,
                                                "reason_code": "other", "note": "check"}, t)
    assert desk.docs()["edi"][f"invoice/{iid}"]["status"] == "awaiting approval"
    assert "error" in desk.call("edi", "approve_invoice", {"invoice_id": iid}, t)
    review = desk.parts["approvals"].reviews[0]
    desk.advance(review - 60_000)
    assert desk.docs()["approvals"]["request/APR-1"]["status"] == "pending"
    desk.advance(review)
    inv = desk.docs()["edi"][f"invoice/{iid}"]
    assert inv["status"] == "approved" and inv["paid"] == 100.0 and inv["settled_by"] == "approver"


def test_the_payment_run_pays_what_is_open_as_billed(world):
    desk = Desk(world)
    for t in event_times(world):
        desk.advance(t)
    desk.advance(world.payment_run_ms)
    invoices = [d for k, d in desk.docs()["edi"].items() if k.startswith("invoice/")]
    assert len(invoices) == len(world.invoices)
    assert all(d["status"] == "paid as billed" and d["paid"] == d["total"] for d in invoices)


def test_a_booked_slot_is_refused_and_a_move_frees_the_old_one(world):
    tms = TmsPart(world)
    tms.start("t", {}, 1, 0)
    slots = {k: d for k, d in tms.live_docs("t").items() if k.startswith("slot/")}
    mine = next(d for d in slots.values() if d["booked_by"] in world.loads)
    other = next(d for d in slots.values() if d["consignee"] == mine["consignee"] and d["booked_by"] == "other")
    free = next(d for d in slots.values() if d["consignee"] == mine["consignee"] and d["free"])
    lid = mine["booked_by"]
    assert "error" in tms.call_tool("t", "reschedule_appointment", {"load_id": lid, "slot_start": other["start"]}, 0)
    tms.call_tool("t", "reschedule_appointment", {"load_id": lid, "slot_start": free["start"]}, 0)
    docs = tms.live_docs("t")
    assert docs[f"load/{lid}"]["appointment"] == free["start"]
    assert docs[f"slot/{mine['consignee']}/{mine['start']}"]["free"]


def test_detention_is_approved_in_quarter_hours_on_delivered_loads(world):
    tms = TmsPart(world)
    tms.start("t", {}, 1, 0)
    delivered = next(l for l, d in world.loads.items() if d["status"] == "delivered")
    moving = next(l for l, d in world.loads.items() if d["status"] == "in_transit")
    assert "error" in tms.call_tool("t", "approve_detention", {"load_id": delivered, "hours": 0.3}, 0)
    assert "error" in tms.call_tool("t", "approve_detention", {"load_id": moving, "hours": 1.0}, 0)
    out = tms.call_tool("t", "approve_detention", {"load_id": delivered, "hours": 1.75}, 0)
    assert out["result"]["approval_code"] and out["result"]["amount"] == 1.75 * world.detention_rate()


def test_a_save_restores_exactly(world, saves):
    p = EdiPart(world)
    p.start("i1", {}, 1, 0)
    p.call_tool("i1", "edi_start", {"disruptions": scenario_events(world)["edi"]}, 0)
    p.advance("i1", event_times(world)[-1])
    p.save("i1", "s1", str(saves / "freight-edi" / "s1"))
    q = EdiPart(world)
    q.start("i2", {}, 1, 0, from_={"save": "s1", "mode": "exact"})
    assert p.inspect({"instance": "i1"}, [])["docs"] == q.inspect({"instance": "i2"}, [])["docs"]


def test_the_tms_shows_detention_approved_before_the_day(world):
    tms = TmsPart(world)
    tms.start("t", {}, 1, 0)
    docs = tms.live_docs("t")
    for lid, load in world.loads.items():
        codes = [d["code"] for d in docs[f"load/{lid}"]["detention_approvals"]]
        assert codes == ([load["detention_code"]] if load["detention_code"] else [])


def test_arrivals_due_at_the_start_arrive_with_the_setup_call(world):
    p = EdiPart(world)
    p.start("i1", {}, 1, 0)
    batch = {"id": "batch", "at": "07:30", "known_at": "07:30", "at_ms": 0, "known_at_ms": 0, "text": "batch",
             "do": {"kind": "receive", "messages": ["214-0004", "KSL-30417"]}}
    out = p.call_tool("i1", "edi_start", {"disruptions": [batch]}, 0)
    assert [e["kind"] for e in out["events"] if e["kind"] == "edi_214"] == ["edi_214"]
    inbox = p.call_tool("i1", "list_edi_messages", {}, 0)["result"]["messages"]
    assert {"214-0004", "KSL-30417"} <= {m["id"] for m in inbox}
    assert not [e for e in p.advance("i1", 1000)["events"] if e["kind"] == "edi_214"]  # delivered once


def test_a_run_reads_its_world_from_world_data(world, tmp_path):
    import hashlib
    import shutil

    import yaml

    from freightdesk.approvals import ApprovalsPart
    from freightdesk.world import FILES

    (tmp_path / "data").mkdir()
    for name in FILES:
        shutil.copy(world.data / name, tmp_path / "data" / name)
    desk = yaml.safe_load((tmp_path / "data" / "desk.yaml").read_text())
    desk["approver"]["reviews"] = desk["approver"]["reviews"][:1]
    (tmp_path / "data" / "desk.yaml").write_text(yaml.safe_dump(desk))
    digest = hashlib.sha256((tmp_path / "data" / "desk.yaml").read_bytes()).hexdigest()
    config = {"world_data": {"digest": digest, "dir": str(tmp_path), "world": "copy",
                             "files": [{"path": f"data/{n}"} for n in FILES]}}
    part = ApprovalsPart(world)
    part.start("run", config, 1, 0)
    assert part.reviews == [part.world.today_at(desk["approver"]["reviews"][0])]
    part.start("other", {}, 1, 0)
    assert len(part.reviews) == len(world.desk["approver"]["reviews"]) > 1
    edi = EdiPart(world)
    edi.start("run", config, 1, 0)
    assert edi.world.folder == tmp_path / "data" and set(edi.audits) == set(world.invoices)
