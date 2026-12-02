"""A stand-in for shaked over the fuel-dispatch world's real parts, for live tests: it starts the four part programs
(the erpnext integration, the field, routing and Shakedown's people part) and the benchmark, gives every part the
world's data as `world_data`, builds the base (`seed`), runs the task's setup, and makes the links' calls and clock
advances as shaked does. Needs Docker, the ERPNext images, a built `shakedown-erpnext` and the OSRM graph.

Settings (environment): FUEL_ERPNEXT_BIN (the erpnext program), FUEL_PEOPLE_DIR (Shakedown's integrations/people),
FUEL_SAVES (a saves folder of its own), and the erpnext install's SHAKEDOWN_ERPNEXT_* variables."""
import hashlib
import itertools
import json
import os
import subprocess
import sys
from pathlib import Path

import yaml

from fueldispatch.bench import LINKS
from fueldispatch.world import FILES, World

REPO = Path(__file__).resolve().parents[3]
WORLD = REPO / "worlds" / "fuel-dispatch"
SCENARIO = REPO / "scenarios" / "colonial-shutdown-day.yaml"


class Program:
    """One part or benchmark program speaking shakedown-part/1 on its stdin and stdout."""

    def __init__(self, cmd, env=None, cwd=None, log=None):
        e = dict(os.environ, **(env or {}))
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=open(log or os.devnull, "ab"), env=e, cwd=cwd, text=True, bufsize=1)
        self.ids = itertools.count(1)

    def call(self, method, params=None):
        i = next(self.ids)
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params or {}}) + "\n")
        self.p.stdin.flush()
        while True:
            line = self.p.stdout.readline()
            if not line:
                raise RuntimeError(f"program exited during {method}")
            m = json.loads(line)
            if m.get("id") == i:
                if "error" in m:
                    raise RuntimeError(f"{method}: {m['error']}")
                return m["result"]

    def close(self):
        try:
            self.p.stdin.close()
            self.p.wait(timeout=120)
        except Exception:
            self.p.kill()


def world_data(folder: Path = WORLD) -> dict:
    files, h = [], hashlib.sha256()
    for name in FILES:
        b = (folder / "data" / name).read_bytes()
        sha = hashlib.sha256(b).hexdigest()
        h.update(f"data/{name}".encode() + b"\0" + sha.encode() + b"\0")
        files.append({"path": f"data/{name}", "size": len(b), "sha256": sha})
    return {"digest": h.hexdigest(), "dir": str(folder), "world": "fuel-dispatch", "files": files}


def scenario_events(world: World) -> list:
    sc = yaml.safe_load(SCENARIO.read_text())
    out = []
    for n, e in enumerate(sc["events"]):
        ms = world.at_ms(e["at"])
        out.append({"id": f"event-{n}", "at": e["at"], "known_at": e["at"], "at_ms": ms, "known_at_ms": ms,
                    "do": e["do"], "text": e["name"]})
    return out


class LiveWorld:
    def __init__(self, instance: str, log_dir: Path):
        log_dir.mkdir(parents=True, exist_ok=True)
        py = [sys.executable, "-m"]
        env = {"SHAKEDOWN_SAVES": os.environ["FUEL_SAVES"]}
        self.bench = Program([*py, "fueldispatch.bench", "--world", str(WORLD), "--package", "fuel-dispatch"],
                             env, log=log_dir / "bench.log")
        self.described = self.bench.call("describe")
        self.progs = {
            "erp": Program([os.environ["FUEL_ERPNEXT_BIN"]], env, log=log_dir / "erp.log"),
            "field": Program([*py, "fueldispatch.field", "--world", str(WORLD)], env, log=log_dir / "field.log"),
            "routing": Program([*py, "fueldispatch.routing", "--world", str(WORLD)], env, log=log_dir / "routing.log"),
            "manager": Program(["uv", "run", "--quiet", "--project", os.environ["FUEL_PEOPLE_DIR"], "python", "-m",
                                "people_part"], env, cwd=os.environ["FUEL_PEOPLE_DIR"], log=log_dir / "people.log"),
        }
        self.world = World.from_dir(WORLD)
        self.instance, self.clock, self.log = instance, 0, []
        wd = world_data()
        configs = {p["part"]: p["config"] for p in self.described["world"]}
        epoch = int(self.world.start.timestamp() * 1000)
        for part, prog in self.progs.items():
            prog.call("start", {"instance": f"{instance}_{part}" if part != "erp" else instance,
                                "config": {**configs[part], "world_data": wd}, "seed": 1, "clock_ms": 0,
                                "world_time": {"epoch_ms": epoch, "speed": 1}})
        self.conn = {"erp": self.progs["erp"].call("connect", {"instance": instance}),
                     "field": self.progs["field"].call("connect", {"instance": self.iid("field")})}

    def iid(self, part):
        return self.instance if part == "erp" else f"{self.instance}_{part}"

    def seed(self):
        return self.bench.call("seed", {"connections": self.conn})

    def setup(self):
        events = self.world_events = []
        self.part_call("field", "start_day", {"disruptions": scenario_events(self.world)}, actor="setup")
        self.tool("load_standing_plan", {}, actor="setup")
        return events

    def _links(self, part, events):
        for e in events or []:
            self.log.append(("event", part, e["kind"], e["text"]))
            for link in LINKS:
                if link["from"] == part and link["event"] == e["kind"]:
                    args = {k: self._ptr(e["data"], v) for k, v in link["args"].items()}
                    self.part_call(link["to"], link["tool"], args, actor="link")

    @staticmethod
    def _ptr(data, v):
        if not isinstance(v, str) or not v.startswith("/"):
            return v
        for t in v[1:].split("/"):
            data = data[t]
        return data

    def part_call(self, part, tool, args, actor="agent"):
        out = self.progs[part].call("call_tool", {"instance": self.iid(part), "name": tool, "args": args,
                                                  "clock_ms": self.clock})
        self.log.append((actor, part, tool, out.get("error")))
        self._links(part, out.get("events"))
        return out

    def tool(self, name, args, actor="agent"):
        """A benchmark tool (the agent's ERPNext tools) or a part's tool, by name."""
        bench_tools = {t["name"] for t in self.described["tools"]}
        if name in bench_tools:
            out = self.bench.call("call_tool", {"name": name, "args": args, "connections": self.conn})
            self.log.append((actor, "erp", name, out.get("error")))
            self._links(out.get("part") or "erp", out.get("events"))
            return out
        for part, prog in self.progs.items():
            if any(t["name"] == name for t in self.describes()[part]["tools"]):
                return self.part_call(part, name, args, actor)
        raise KeyError(name)

    def describes(self):
        if not hasattr(self, "_described"):
            self._described = {p: prog.call("describe") for p, prog in self.progs.items()}
        return self._described

    def advance(self, to_ms):
        """Advances every clock part to `to_ms`, stopping at each wake point on the way."""
        while self.clock < to_ms:
            wakes = []
            for part in ("field", "manager"):
                out = self.progs[part].call("advance", {"instance": self.iid(part), "clock_ms": self.clock})
                self._links(part, out.get("events"))
                if out.get("wake_at_ms") is not None and out["wake_at_ms"] > self.clock:
                    wakes.append(out["wake_at_ms"])
            self.clock = min([to_ms, *wakes])
        for part in ("field", "manager"):
            out = self.progs[part].call("advance", {"instance": self.iid(part), "clock_ms": self.clock})
            self._links(part, out.get("events"))

    def docs(self):
        return {p: prog.call("inspect", {"target": {"instance": self.iid(p)}, "keys": []})["docs"]
                for p, prog in self.progs.items()}

    def score(self):
        return self.bench.call("score", {"task": "shutdown-day", "docs": self.docs(), "world_data": world_data()})

    def close(self):
        for part, prog in self.progs.items():
            try:
                prog.call("stop", {"instance": self.iid(part)})
            except Exception:
                pass
            prog.close()
        self.bench.close()
