"""What every system of the freight desk shares: a JSON-state part over the world's data whose writes are named by the
documents a call changed, and, for the systems on the world clock, scheduled work of their own (an approver's
review, a payment run) beside the scenario's timed arrivals (`disruptions`), with the next of them as `wake_at_ms`.

`self.world` is the world of the run being served: its start data (`world_data`) when its world marks every data
file, else the folder the part was started with. A part serves one call at a time, so every entry point that has a
config calls `use_world` first, and `bind(world)` redoes what a part derives from its world.
"""
from shakedown_part import disruptions
from shakedown_part.jsonstate import ClockedJsonStatePart, Done, JsonStatePart, Tool, denials_doc
from shakedown_part.params import Param, Refusal

from .world import World

VERSION = "0.1.2"


class DeskPart(JsonStatePart):
    SYSTEM: dict = {}

    def __init__(self, world: World):
        super().__init__()
        self.world, self._worlds = world, {"": world}
        self.bind(world)
        self.TOOLS = {t.name: t for t in self.tools()}

    def bind(self, world: World) -> None:
        """What the part derives from its world (nothing by default)."""

    def use_world(self, config) -> World:
        key = (((config or {}).get("world_data") or {}).get("digest")) or ""
        if key not in self._worlds:
            self._worlds[key] = World.of_config(config, self._worlds[""].folder)
        if self._worlds[key] is not self.world:
            self.world = self._worlds[key]
            self.bind(self.world)
        return self.world

    def start(self, instance, config, seed, clock_ms, from_=None):
        self.use_world(config)
        return super().start(instance, config, seed, clock_ms, from_)

    def tools(self) -> list:
        raise NotImplementedError("tools")

    def world_docs(self, state) -> dict:
        """The part's documents (`{key: doc}`): what its reads answer, the view draws and the benchmark scores."""
        raise NotImplementedError("world_docs")

    def docs(self, config, state) -> dict:
        self.use_world(config)
        return {**self.world_docs(state), **denials_doc(state), **disruptions.docs(state)}

    def describe_fields(self) -> dict:
        return {"version": VERSION, "fingerprint": {"world": self.world.fingerprint()},
                "system": {**self.SYSTEM, "simulated": True}}

    def sync(self, inst, clock_ms) -> None:
        """Runs the part's world to the call's clock (a part on the clock)."""

    def with_wake(self, state, out: dict) -> dict:
        return out

    def call_tool(self, instance, name, args, clock_ms):
        """Runs the tool at the call's clock; `writes` names every document the call changed."""
        inst = self._instance(instance)
        self.use_world(inst.config)
        self.sync(inst, clock_ms)
        before = self.docs(inst.config, inst.state)
        out = JsonStatePart.call_tool(self, instance, name, args, clock_ms)
        after = self.docs(inst.config, inst.state)
        changed = {k for k in before.keys() | after.keys() if before.get(k) != after.get(k)}
        out["writes"] = sorted(set(out["writes"]) | changed)
        return self.with_wake(inst.state, out)


class ClockedDeskPart(DeskPart, ClockedJsonStatePart):
    """A desk system on the world clock. `scheduled(state)` gives the clocks of its own work not done yet and
    `run_at(state, t)` does what is due at `t` (marking it done) and gives its events; the scenario's timed
    arrivals (`DISRUPTIONS`) are armed by its setup tool (`setup_tool`)."""
    DISRUPTIONS: dict = {}

    def scheduled(self, state) -> list:
        return []

    def run_at(self, state, t) -> list:
        return []

    def next_time(self, state):
        times = self.scheduled(state)
        wake = disruptions.next_wake(state)
        if wake is not None:
            times.append(wake)
        return max(min(times), state["clock_ms"]) if times else None

    def step(self, config, state, clock_ms) -> list:
        self.use_world(config)
        events = []
        while (t := self.next_time(state)) is not None and t <= clock_ms:
            state["clock_ms"] = t
            events += disruptions.fire_timed(config, state, self.DISRUPTIONS, t).events
            events += self.run_at(state, t)
        state["clock_ms"] = max(state["clock_ms"], clock_ms)
        return events

    def sync(self, inst, clock_ms) -> None:
        self._run_to(inst, clock_ms)

    def with_wake(self, state, out: dict) -> dict:
        wake = self.next_time(state)
        if wake is not None:
            out["wake_at_ms"] = wake
        return out

    def advance(self, instance, clock_ms):
        self.use_world(self._instance(instance).config)
        out = ClockedJsonStatePart.advance(self, instance, clock_ms)
        return self.with_wake(self._instance(instance).state, out)

    def setup_tool(self, name: str, what: str) -> Tool:
        """The task's setup call: arms the scenario's timed arrivals (agents never get it)."""
        params = (Param("name", "string", None), Param("disruptions", "array", None), Param("remove", "array", None),
                  Param("generators", "array", None))
        return Tool(name, f"Start the day: arm the scenario's timed {what} (the task's setup call).", "write",
                    params, self._arm)

    def _arm(self, config, s, args) -> Done:
        given = args.get("disruptions") or []
        if any(not disruptions.is_timed(d) for d in given):
            raise Refusal("this system takes scenario events at a world time only (at, known_at)")
        removed = set(args.get("remove") or [])
        s["timed"] = [d for d in s.get("timed", []) if d["id"] not in removed]
        armed = disruptions.arm_timed({}, s, self.DISRUPTIONS, given)
        # What is due already (a batch in the inbox when the day starts) arrives with this call, so its events and
        # their links (a 214 updating the TMS) are part of the setup, before any agent and any fork point.
        due = self.step(config, s, s["clock_ms"])
        return Done({"armed": [d["id"] for d in given], "removed": sorted(removed)}, writes=armed.writes, events=due)
