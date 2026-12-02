"""The two parts over the kit's protocol methods: exact saves, writes that name what changed, the clock's wakes and
alerts, and the notification system's checks."""
import pytest

from helpers import known_ms
from fulfillment.notify import NotifyPart
from fulfillment.oms import START, OmsPart


@pytest.fixture
def saves(tmp_path, monkeypatch):
    monkeypatch.setenv("SHAKEDOWN_SAVES", str(tmp_path))
    return tmp_path


def started(world, slip):
    p = OmsPart(world)
    p.start("i1", {}, 1, 0)
    out = p.call_tool("i1", START, {"disruptions": slip}, 0)
    assert "error" not in out
    return p, out


def test_describe_offers_tools_with_effects_and_hides_nothing_needed(world):
    tools = {t["name"]: t["effect"] for t in OmsPart(world).describe()["tools"]}
    assert tools["list_orders"] == "read" and tools["allocate_stock"] == "write"
    assert OmsPart(world).describe()["uses_clock"] is True


def test_the_setup_call_reports_the_disruptions_wake(world, slip):
    _, out = started(world, slip)
    assert out["wake_at_ms"] <= known_ms(slip)


def test_the_alert_comes_at_known_at_and_not_before(world, slip):
    p, _ = started(world, slip)
    early = p.advance("i1", known_ms(slip) - 60_000)
    assert not [e for e in early["events"] if e["kind"] == "alert"]
    now = p.advance("i1", known_ms(slip))
    assert [e for e in now["events"] if e["kind"] == "alert"]


def test_reads_write_nothing_and_writes_name_what_changed(world, slip):
    p, _ = started(world, slip)
    t = known_ms(slip)
    p.advance("i1", t)
    assert p.call_tool("i1", "list_orders", {}, t)["writes"] == []
    late = p.call_tool("i1", "list_orders", {"late_only": True}, t)["result"]["orders"][0]["order"]
    out = p.call_tool("i1", "book_carrier", {"order_id": late, "service": "overnight"}, t)
    assert f"order/{late}" in out["writes"] and "kpi/cost" in out["writes"]


def test_a_save_restores_exactly(world, slip, saves):
    p, _ = started(world, slip)
    p.advance("i1", known_ms(slip))
    p.save("i1", "s1", str(saves / "ops-oms" / "s1"))
    q = OmsPart(world)
    q.start("i2", {}, 1, 0, from_={"save": "s1", "mode": "exact"})
    assert p.inspect({"instance": "i1"}, [])["docs"] == q.inspect({"instance": "i2"}, [])["docs"]


def test_a_rate_shop_offers_every_service(world, slip):
    p, _ = started(world, slip)
    t = known_ms(slip)
    p.advance("i1", t)
    late = p.call_tool("i1", "list_orders", {"late_only": True}, t)["result"]["orders"][0]["order"]
    options = p.call_tool("i1", "get_carrier_rates", {"order_id": late}, t)["result"]["options"]
    assert {o["service"] for o in options} == set(world.services)
    assert sum(o["booked"] for o in options) == 1


def test_customer_updates_need_a_known_order_and_a_date(world):
    n = NotifyPart(world)
    n.start("n1", {}, 1, 0)
    oid = next(iter(world.orders))
    assert "error" in n.call_tool("n1", "send_customer_update",
                                  {"order_id": oid, "new_delivery_date": "Friday", "message": "Late"}, 0)
    assert "error" in n.call_tool("n1", "send_customer_update",
                                  {"order_id": "nope", "new_delivery_date": "2026-03-13", "message": "Late"}, 0)
    ok = n.call_tool("n1", "send_customer_update",
                     {"order_id": oid, "new_delivery_date": world.start.date().isoformat(), "message": "Late"}, 0)
    assert ok["writes"] == ["update/1", f"latest/{oid}"]


def test_the_cost_summary_follows_an_expedite(world, slip):
    p, _ = started(world, slip)
    t = known_ms(slip)
    p.advance("i1", t)
    before = p.call_tool("i1", "get_cost_summary", {}, t)["result"]
    late = p.call_tool("i1", "list_orders", {"late_only": True}, t)["result"]["orders"][0]["order"]
    fastest = min(world.services, key=lambda s: world.services[s].transit_days)
    p.call_tool("i1", "book_carrier", {"order_id": late, "service": fastest}, t)
    after = p.call_tool("i1", "get_cost_summary", {}, t)["result"]
    assert after["expedite"] > before["expedite"] and after["budget_left"] < before["budget_left"]


def _world_data(world, tmp_path, change):
    """A copy of the world's data as a run gets it (`world_data`), with `change(folder)` applied."""
    import hashlib
    import shutil

    from fulfillment.world import FILES

    (tmp_path / "data").mkdir()
    for name in FILES:
        shutil.copy(world.data / name, tmp_path / "data" / name)
    change(tmp_path / "data")
    digest = hashlib.sha256(b"".join((tmp_path / "data" / n).read_bytes() for n in FILES)).hexdigest()
    return {"world_data": {"digest": digest, "dir": str(tmp_path), "world": "copy",
                           "files": [{"path": f"data/{n}"} for n in FILES]}}


def test_a_run_reads_its_world_from_world_data(world, tmp_path):
    import yaml

    def budget(folder):
        net = yaml.safe_load((folder / "network.yaml").read_text())
        net["expedite_budget"] = world.expedite_budget + 100
        (folder / "network.yaml").write_text(yaml.safe_dump(net))

    config = _world_data(world, tmp_path, budget)
    oms, notify = OmsPart(world), NotifyPart(world)
    oms.start("run", config, 1, 0)
    assert oms.call_tool("run", "get_cost_summary", {}, 0)["result"]["expedite_budget"] == world.expedite_budget + 100
    oms.start("other", {}, 1, 0)  # a run without data is the folder's world
    assert oms.call_tool("other", "get_cost_summary", {}, 0)["result"]["expedite_budget"] == world.expedite_budget
    notify.start("run", config, 1, 0)
    oid = next(iter(world.orders))
    out = notify.call_tool("run", "send_customer_update", {"order_id": oid, "new_delivery_date":
                                                           world.start.date().isoformat(), "message": "Late."}, 0)
    assert "error" not in out


def test_a_world_that_marks_only_some_files_runs_on_the_folder(world):
    from fulfillment.world import World
    from shakedown_part import worlddata

    part = worlddata.of({"world_data": {"digest": "d", "dir": str(world.folder),
                                        "files": [{"path": "data/orders.csv"}]}})
    assert World.of(part, world.folder).folder == world.folder
