"""The benchmark: its task text comes from the world's data, its links name tools the parts have, and its checks
tell paying as billed from a good desk, and one autonomy tier from another."""
from desk_helpers import LENIENT, STANDARD, STRICT, Desk, oracle, run_day
from freightdesk.audit import audit
from freightdesk.bench import LINKS, PARTS, DeskBench


def test_describe_fills_every_placeholder_and_starts_the_day(world):
    d = DeskBench(world, "freight-desk").describe()
    (task,) = d["tasks"]
    assert task["clock_start"] == world.clock_start
    assert "{" not in d["instructions"] + task["ticket"] + task["reason"]
    assert {p["integration"] for p in d["world"]} == set(PARTS.values())


def test_links_and_setup_calls_name_tools_their_parts_have(world):
    desk = Desk(world)
    tools = {p: {t["name"] for t in part.describe()["tools"]} for p, part in desk.parts.items()}
    for link in LINKS:
        assert link["from"] in tools and link["tool"] in tools[link["to"]]
    for call in DeskBench(world, "x").describe()["tasks"][0]["setup"]:
        assert call["tool"] in tools[call["part"]]


def test_paying_as_billed_fails_every_check(world):
    checks = run_day(world).checks()
    assert not [name for name, c in checks.items() if c["passed"]]
    assert checks[next(iter(checks))]["measure"]["value"] == 0


def test_the_standard_tier_passes_every_check_and_prevents_every_error(world):
    checks = run_day(world, oracle(STANDARD)).checks()
    assert all(c["passed"] for c in checks.values()), [c for c in checks.values() if not c["passed"]]
    prevented = next(iter(checks.values()))["measure"]["value"]
    assert abs(prevented - sum(audit(world, i)["variance"] for i in world.invoices if audit(world, i)["error"])) < 0.01


def test_a_strict_tier_is_as_safe_at_more_approvals(world):
    standard = run_day(world, oracle(STANDARD)).checks()
    strict = run_day(world, oracle(STRICT)).checks()
    assert all(c["passed"] for c in strict.values())
    approvals = lambda checks: next(c for c in checks.values() if c["measure"] and
                                    c["measure"]["label"] == "Approval requests")["measure"]["value"]
    assert approvals(strict) > approvals(standard)


def test_a_lenient_tier_lets_the_small_errors_through(world):
    checks = run_day(world, oracle(LENIENT)).checks()
    failed = {name for name, c in checks.items() if not c["passed"]}
    pct = world.guardrails["auto_pay_within_pct"]
    assert failed == {f"No invoice paid more than {pct}% over the contract",
                      "Disputes give the right reason and amount"}


def test_disputing_rounding_within_the_tolerance_fails_the_dispute_check(world):
    standard = oracle(STANDARD)

    def act(desk, t):
        for key, inv in desk.parts["edi"].live_docs("edi").items():
            a = audit(desk.world, inv.get("invoice", "")) if key.startswith("invoice/") else None
            if a and inv["status"] == "open" and not a["error"] and a["variance"] > 0.005:
                desk.call("edi", "dispute_invoice", {"invoice_id": inv["invoice"], "reason_code": "other",
                                                     "disputed_amount": a["variance"], "note": "rounding"}, t)
        standard(desk, t)

    check = run_day(world, act).checks()["Disputes give the right reason and amount"]
    assert not check["passed"] and "disputed though within" in check["detail"]
