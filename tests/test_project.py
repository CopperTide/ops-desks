"""The project folder: the scenario fits the world's data, every setup is a team of models whose tools the world
offers, every reference resolves, and the folder loads in shaked with no problems (`shaked mcp --project`, which
needs no database; set OPS_SHAKED to a built shaked). Nothing here deploys or calls a model."""
import json
import os
from datetime import datetime
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

import fulfillment.world
import freightdesk.world
from freightdesk.approvals import ApprovalsPart
from freightdesk.bench import DeskBench
from freightdesk.contract import ContractPart
from freightdesk.edi import EdiPart
from freightdesk.mail import MailPart
from freightdesk.tms import TmsPart
from fulfillment.bench import ShiftBench
from fulfillment.notify import NotifyPart
from fulfillment.oms import OmsPart
from fueldispatch.bench import FuelBench
from fueldispatch.field import FieldPart
from fueldispatch.routing import RoutingPart
from fueldispatch.world import World as FuelWorld
from collectionsdesk.approvals import ApprovalsPart as ArApprovalsPart
from collectionsdesk.bench import CollectionsBench
from collectionsdesk.ledger import LedgerPart
from collectionsdesk.mail import MailPart as ArMailPart
from collectionsdesk.world import World as ArWorld

REPO = Path(__file__).resolve().parents[1]
# Each benchmark package of the repo: how to read its world folder, its benchmark (from the folder and the world
# read) and its own parts by integration name (each made from the folder and the world). Parts of Shakedown's own
# integrations (erpnext, people) are not here.
BENCHMARKS = {
    "ops-dc-shift": (fulfillment.world.World, lambda f, w, p: ShiftBench(w, p),
                     {c.NAME: (lambda c: lambda f, w: c(w))(c) for c in (OmsPart, NotifyPart)}),
    "freight-desk": (freightdesk.world.World, lambda f, w, p: DeskBench(w, p),
                     {c.NAME: (lambda c: lambda f, w: c(w))(c) for c in (TmsPart, ContractPart, EdiPart, MailPart,
                                                                         ApprovalsPart)}),
    "fuel-dispatch": (FuelWorld.from_dir, lambda f, w, p: FuelBench(f, p),
                      {FieldPart.NAME: lambda f, w: FieldPart(f), RoutingPart.NAME: lambda f, w: RoutingPart(f)}),
    "collections-desk": (ArWorld.from_dir, lambda f, w, p: CollectionsBench(w, p),
                         {c.NAME: (lambda c: lambda f, w: c(f))(c) for c in (LedgerPart, ArMailPart, ArApprovalsPart)}),
}
# The team design studies' desks run the same code on their own worlds.
BENCHMARKS.update({"team-collections": BENCHMARKS["collections-desk"], "team-warehouse": BENCHMARKS["ops-dc-shift"],
                   "team-freight": BENCHMARKS["freight-desk"]})


def load(kind):
    return {p.stem: yaml.safe_load(p.read_text()) for p in sorted((REPO / kind).glob("*.yaml"))}


def worlds():
    return {p.parent.name: (p.parent, yaml.safe_load(p.read_text())) for p in (REPO / "worlds").glob("*/world.yaml")}


def manifests():
    return {p.parent.relative_to(REPO).as_posix(): tomllib.loads(p.read_text())
            for p in REPO.rglob("shakedown-package.toml") if ".venv" not in p.parts}


def test_each_world_runs_on_a_benchmark_of_this_repo():
    names = {m["name"] for m in manifests().values() if m["kind"] == "benchmark"}
    for _, (_, w) in worlds().items():
        assert w["package"] in names


def loaded(world_id):
    """A world of the repo: its World, its benchmark's description and its parts by part id."""
    folder, w = worlds()[world_id]
    read, bench, makers = BENCHMARKS[w["package"]]
    world = read(folder)
    described = bench(folder, world, w["package"]).describe()
    return world, described, {p["part"]: makers[p["integration"]](folder, world) for p in described["world"]
                              if p["integration"] in makers}


def at_ms(clock_start: str, hhmm: str) -> int:
    start = datetime.fromisoformat(clock_start).replace(tzinfo=None)
    when = datetime.fromisoformat(hhmm) if "T" in hhmm else start.replace(hour=int(hhmm[:2]), minute=int(hhmm[3:]))
    return int((when.replace(tzinfo=None) - start).total_seconds() * 1000)


def test_scenarios_fit_the_world_data():
    for sid, s in load("scenarios").items():
        world, described, parts = loaded(s["world"])
        (task,) = [t for t in described["tasks"] if t["id"] == s["preset"]]
        if "clock" in s:  # a stepped day runs to the world's horizon; a batch has no clock of its own
            assert at_ms(task["clock_start"], s["clock"]["horizon"]) == world.horizon_ms, sid
        setup = {c["part"]: c["tool"] for c in task["setup"]}
        for e in s["events"]:
            ms = at_ms(task["clock_start"], e["at"])
            given = {"id": "e", "at": e["at"], "at_ms": ms, "known_at_ms": ms, "do": e["do"], "text": e["name"]}
            part = parts[e["part"]]
            part.start("i", {}, 1, 0)
            out = part.call_tool("i", setup[e["part"]], {"disruptions": [given]}, 0)
            assert "error" not in out, (sid, e["name"], out)


def test_setups_use_tools_the_world_offers():
    offered, world_tools = set(), set()
    for world_id in worlds():
        _, described, parts = loaded(world_id)
        world_tools |= {c["tool"] for t in described["tasks"] for c in t.get("setup", [])}
        world_tools |= {link["tool"] for link in described.get("links", [])}
        offered |= {t["name"] for p in parts.values() for t in p.describe()["tools"]}
    for sid, setup in load("setups").items():
        agents = setup["team"]["agents"]
        assert agents[0]["role"].startswith("Policy"), sid  # the lead's policy, the sentence a fork changes
        for a in agents:
            assert a["model"] and a["key"] == "openrouter", sid
            assert set(a.get("tools") or []) - {"*"} <= offered - world_tools, (sid, a["id"])


def test_experiments_name_items_that_exist():
    scenarios, setups = load("scenarios"), load("setups")
    for eid, e in load("experiments").items():
        assert e["scenario"] in scenarios and scenarios[e["scenario"]]["world"] == e["world"]
        assert set(e["setups"]) <= set(setups), eid


def test_the_project_folder_loads_in_shaked():
    binary = Path(os.environ.get("OPS_SHAKED", "/nonexistent"))
    if not binary.is_file():
        pytest.skip("set OPS_SHAKED to a built shaked")
    calls = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}},
             {"jsonrpc": "2.0", "method": "notifications/initialized"}]
    names = ["project_status", "setups_list", "experiments_list", "scenarios_list", "worlds_list"]
    calls += [{"jsonrpc": "2.0", "id": i + 2, "method": "tools/call", "params": {"name": n, "arguments": {}}}
              for i, n in enumerate(names)]
    env = {k: v for k, v in os.environ.items() if not k.startswith("SHAKEDOWN_")}
    out = subprocess.run([str(binary), "mcp", "--project", str(REPO)], input="\n".join(json.dumps(c) for c in calls),
                         capture_output=True, text=True, timeout=120, env=env)
    answers = {r["id"]: r for r in map(json.loads, out.stdout.splitlines()) if "id" in r}
    assert answers[2]["result"]["structuredContent"]["problems"] == []
    for i, n in enumerate(names[1:], start=3):
        items = answers[i]["result"]["structuredContent"]["items"]
        assert items and all(not x["problems"] for x in items), (n, [x for x in items if x["problems"]])
