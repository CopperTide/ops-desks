"""What the collections desk's three systems share (the pattern of freight-desk's `part.py`): a JSON-state part on the
world clock whose writes name every document a call changed, with scheduled work of its own (the dunning run, the
controller's reviews) beside the scenario's timed arrivals, and the next of them as `wake_at_ms`.

Unlike freight-desk, each run's world comes from the run's own start data (`world_data` in its config, the files the
world's Data section edits), so `self.world(config)` replaces a world fixed at start-up; a folder is the fallback for
the tests and the conformance check.
"""
from shakedown_part import disruptions
from shakedown_part.jsonstate import ClockedJsonStatePart, Done, Tool, denials_doc
from shakedown_part.params import Param, Refusal

from .world import World

VERSION = "0.1.0"


class ArPart(ClockedJsonStatePart):
    NAME = ""
    START = ""  # the task's setup tool, which arms the scenario's timed arrivals (none: the system takes no events)
    SYSTEM: dict = {}

    def __init__(self, fallback=None):
        super().__init__()
        self.fallback, self._worlds = fallback, {}
        self.DISRUPTIONS = self.kinds()
        setup = [self._setup_tool()] if self.START else []
        self.TOOLS = {t.name: t for t in [*setup, *self.tools()]}

    # --- what a system gives ----------------------------------------------------------------------------------------

    def kinds(self) -> dict:
        """The scenario events it takes (`{do.kind: disruptions.Kind}`)."""
        return {}

    def tools(self) -> list:
        raise NotImplementedError("tools")

    def world_docs(self, w: World, s) -> dict:
        raise NotImplementedError("world_docs")

    def scheduled(self, w: World, s) -> list:
        """The clocks of its own work not done yet."""
        return []

    def run_at(self, w: World, s, t) -> list:
        """Does its own work due at `t` and gives the events."""
        return []

    # --- the world and the clock --------------------------------------------------------------------------------

    def world(self, config) -> World:
        key = ((config or {}).get("world_data") or {}).get("digest") or "fallback"
        if key not in self._worlds:
            self._worlds[key] = World.of(config, self.fallback)
        return self._worlds[key]

    def describe_fields(self) -> dict:
        try:
            fp = World.from_dir(self.fallback).fingerprint() if self.fallback else "world_data"
        except (OSError, ValueError):
            fp = "world_data"
        return {"version": VERSION, "fingerprint": {"world": fp}, "system": {**self.SYSTEM, "simulated": True}}

    def docs(self, config, state) -> dict:
        return {**self.world_docs(self.world(config), state), **denials_doc(state), **disruptions.docs(state)}

    def next_time(self, w: World, s):
        times = self.scheduled(w, s)
        wake = disruptions.next_wake(s)
        if wake is not None:
            times.append(wake)
        return max(min(times), s["clock_ms"]) if times else None

    def step(self, config, state, clock_ms) -> list:
        w, events = self.world(config), []
        while (t := self.next_time(w, state)) is not None and t <= clock_ms:
            state["clock_ms"] = t
            events += disruptions.fire_timed(config, state, self.DISRUPTIONS, t).events
            events += state.pop("emit", [])  # a timed effect's own events (the kit's timed effects give keys only)
            events += self.run_at(w, state, t)
        state["clock_ms"] = max(state["clock_ms"], clock_ms)
        return events

    def _with_wake(self, inst, out: dict) -> dict:
        wake = self.next_time(self.world(inst.config), inst.state)
        if wake is not None:
            out["wake_at_ms"] = wake
        return out

    def call_tool(self, instance, name, args, clock_ms):
        """Runs the tool at the call's clock; `writes` names every document the call changed."""
        inst = self._instance(instance)
        self._run_to(inst, clock_ms)
        before = self.docs(inst.config, inst.state)
        out = super().call_tool(instance, name, args, clock_ms)
        after = self.docs(inst.config, inst.state)
        changed = {k for k in before.keys() | after.keys() if before.get(k) != after.get(k)}
        out["writes"] = sorted(set(out.get("writes", [])) | changed)
        return self._with_wake(inst, out)

    def advance(self, instance, clock_ms):
        out = super().advance(instance, clock_ms)
        return self._with_wake(self._instance(instance), out)

    # --- the task's setup call ------------------------------------------------------------------------------------

    def _setup_tool(self) -> Tool:
        params = (Param("name", "string", None), Param("disruptions", "array", None), Param("remove", "array", None),
                  Param("generators", "array", None))
        return Tool(self.START, "Start the day: arm the scenario's timed events (the task's setup call).", "write",
                    params, self._arm)

    def _arm(self, config, s, args) -> Done:
        given = args.get("disruptions") or []
        if any(not disruptions.is_timed(d) for d in given):
            raise Refusal("this system takes scenario events at a world time only (at, known_at)")
        removed = set(args.get("remove") or [])
        s["timed"] = [d for d in s.get("timed", []) if d["id"] not in removed]
        armed = disruptions.arm_timed(config, s, self.DISRUPTIONS, given)
        due = self.step(config, s, s["clock_ms"])  # what is due when the day starts arrives with the setup
        return Done({"armed": [d["id"] for d in given], "removed": sorted(removed)}, writes=armed.writes, events=due)
