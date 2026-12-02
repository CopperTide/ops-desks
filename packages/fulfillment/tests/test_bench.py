"""The benchmark: its task and policy text come from the world's data, and its checks tell the do-nothing day from a
good shift."""
from helpers import known_ms, triage
from fulfillment import bench as bench_mod
from fulfillment.bench import ShiftBench
from fulfillment.notify import NotifyPart
from fulfillment.oms import START, OmsPart


def test_describe_fills_every_placeholder_and_starts_the_shift(world):
    d = ShiftBench(world, "ops-dc-shift").describe()
    (task,) = d["tasks"]
    assert task["clock_start"] == world.clock_start and task["setup"][0]["tool"] == START
    assert "{" not in d["instructions"] + task["ticket"] + task["reason"]
    assert {p["integration"] for p in d["world"]} == {"ops-oms", "ops-notify"}


def run_shift(world, slip, act):
    oms, notify = OmsPart(world), NotifyPart(world)
    oms.start("o", {}, 1, 0)
    notify.start("n", {}, 1, 0)
    oms.call_tool("o", START, {"disruptions": slip}, 0)
    t = known_ms(slip)
    oms.advance("o", t)
    act(oms, notify, t)
    oms.advance("o", world.horizon_ms)
    docs = {"oms": oms.inspect({"instance": "o"}, [])["docs"], "notify": notify.inspect({"instance": "n"}, [])["docs"]}
    return {c["name"]: c for c in ShiftBench(world, "x").score("run-the-shift", docs)["checks"]}


def test_the_do_nothing_day_fails_cost_and_customers(world, slip):
    checks = run_shift(world, slip, lambda oms, notify, t: None)
    assert not checks["Total cost below the FIFO baseline"]["passed"]
    assert not checks["Every late order's customer told"]["passed"]


def test_a_good_shift_passes_every_check(world, slip, kinds):
    def act(oms, notify, t):
        inst = oms._instance("o")
        triage(world, inst.state, kinds)
        for row in oms.call_tool("o", "list_orders", {"late_only": True}, t)["result"]["orders"]:
            notify.call_tool("n", "send_customer_update", {"order_id": row["order"], "message": "Sorry, it is late.",
                                                           "new_delivery_date": row["projected_delivery"]}, t)
    checks = run_shift(world, slip, act)
    assert all(c["passed"] for c in checks.values()), [c for c in checks.values() if not c["passed"]]
    cost = checks["Total cost below the FIFO baseline"]["measure"]
    assert cost["value"] < cost["reference"]["value"]


def test_money_reads_as_dollars():
    assert bench_mod.money(1234.5) == "$1,234.50"
