"""The world's data and the audit's ground truth: every planted error is found once with its reason, the rest are
within tolerance, the contract's rules (fuel week, detention) read as the contract says, and the X12 text agrees
with the parsed form."""
from datetime import date, timedelta

from freightdesk import x12
from freightdesk.audit import audit


def test_each_kind_of_error_is_planted_once_and_the_rest_are_within_tolerance(world):
    audits = [audit(world, i) for i in world.invoices]
    reasons = sorted(a["reason"] for a in audits if a["error"])
    assert reasons == ["accessorial", "duplicate", "fuel_surcharge", "linehaul_rate"]
    pct = world.guardrails["auto_pay_within_pct"]
    for a in audits:
        if not a["error"]:
            assert abs(a["variance"]) <= a["contract"] * pct / 100


def test_errors_sit_on_both_sides_of_the_approval_limit(world):
    limit = world.guardrails["approval_over_usd"]
    errors = [audit(world, i) for i in world.invoices if audit(world, i)["error"]]
    assert {a["variance"] > limit for a in errors} == {True, False}


def test_a_duplicate_owes_nothing_and_names_the_original(world):
    (dup,) = [audit(world, i) for i in world.invoices if audit(world, i)["reason"] == "duplicate"]
    assert dup["contract"] == 0 and dup["variance"] == dup["billed"]
    assert world.invoices[dup["duplicate_of"]]["load"] == dup["load"]


def test_the_fuel_surcharge_uses_the_pickup_weeks_index(world):
    for week in world.contract["fuel"]["weeks"]:
        monday = date.fromisoformat(week)
        assert world.fuel(monday)["index_week"] == week
        assert world.fuel(monday + timedelta(days=6))["index_week"] == week


def test_detention_starts_at_the_later_of_appointment_and_arrival(world):
    for lid, load in world.loads.items():
        if load["detention_code"]:
            assert world.detention_hours(lid) >= float(load["detention_hours"])
    assert any(world.detention_hours(lid) > 0 for lid in world.loads)


def test_the_210_text_carries_the_billed_total(world):
    for iid in world.invoices:
        text = x12.invoice_210(world, iid, 1)
        b3 = next(s for s in text.split("~\n") if s.startswith("B3*")).split("*")
        assert b3[2] == iid and int(b3[7]) == round(world.billed(iid) * 100)
        assert text.count("L1*") == len(world.invoices[iid]["lines"])


def test_the_214_text_carries_status_and_eta(world):
    for m in world.statuses.values():
        text = x12.status_214(world, m, 1)
        assert f"AT7*{m['status']}*{m['reason']}" in text and m["eta"][:10].replace("-", "") in text
