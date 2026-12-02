"""Road routing for the dispatch desk (`fuel-routing`): OSRM on the OpenStreetMap road network of central North
Carolina. Read-only and deterministic given the extract, so it keeps no state of its own: every save is empty and
every restore exact.

Places are the world's: the yard, the terminals and the customers' sites, named by id (`T-CLT`, `S-07`), by
ERPNext address or warehouse name, or given as `lat,lon`. Drive minutes are OSRM's car times times the desk's
factor for a loaded tank wagon (`operations.truck_time_factor` in desk.yaml); the field's trucks drive the same.

    uv run python -m fueldispatch.routing --world worlds/fuel-dispatch
"""
import argparse
from pathlib import Path

from shakedown_part.serve import serve as serve_part
from shakedown_part.jsonstate import Done, JsonStatePart, Tool
from shakedown_part.params import Param, Refusal

from .osrm import METERS_PER_MILE, Osrm, RoutingError
from .world import World

NAME = "fuel-routing"
VERSION = "0.1.0"
MAX_PLACES = 25


class RoutingPart(JsonStatePart):
    NAME = NAME

    def __init__(self, fallback=None):
        super().__init__()
        self.fallback = fallback
        self._worlds = {}
        self.TOOLS = {t.name: t for t in (
            Tool("route", "Drive time and distance by road through places in order (a truck's trip: from where it "
                 "is, the terminal, each stop, back to the yard). Places: ids like YARD, T-CLT, S-07, H-01, ERPNext "
                 "address or warehouse names, or 'lat,lon'. Minutes are for a loaded tank wagon.", "read",
                 (Param("places", "array", items="string"),), self._route),
            Tool("matrix", "Drive minutes and miles between every pair of up to 25 places (same place names as "
                 "route), to compare options.", "read", (Param("places", "array", items="string"),), self._matrix),
            Tool("list_places", "Every place the trucks go: the yard, the terminals and the customers' sites, with "
                 "their ids, names, ERPNext address or warehouse and coordinates.", "read", (), self._places),
        )}

    def world(self, config) -> World:
        wd = (config or {}).get("world_data") or {}
        key = wd.get("digest") or "fallback"
        if key not in self._worlds:
            self._worlds[key] = World.of(config, self.fallback)
        return self._worlds[key]

    def describe_fields(self):
        return {"version": VERSION, "fingerprint": {"osrm": Osrm.of({}).fingerprint(), "code": VERSION},
                "system": {"kind": "api", "product": "OSRM (OpenStreetMap road network)",
                           "stands_in_for": "PC*MILER, Trimble Maps, Google Routes", "simulated": False}}

    def new_state(self, config):
        self.world(config)
        return {}

    def docs(self, config, state) -> dict:
        return {}

    def _resolve(self, world, names) -> list:
        if not names or len(names) > MAX_PLACES:
            raise Refusal(f"give 1 to {MAX_PLACES} places")
        out = []
        for n in names:
            p = world.place(n)
            if p is None and "," in n:
                try:
                    lat, lon = (float(x) for x in n.split(",", 1))
                    p = {"id": n, "name": n, "lat": lat, "lon": lon}
                except ValueError:
                    p = None
            if p is None:
                raise Refusal(f"unknown place {n!r}: use list_places for the ids")
            out.append(p)
        return out

    def _osrm(self, config) -> Osrm:
        osrm = Osrm.of(config)
        try:
            osrm.ensure()
        except RoutingError as e:
            raise Refusal(f"routing is unavailable: {e}") from None
        return osrm

    def _route(self, config, s, args) -> Done:
        world = self.world(config)
        places = self._resolve(world, args["places"])
        if len(places) < 2:
            raise Refusal("give at least two places")
        factor = world.desk["operations"]["truck_time_factor"]
        try:
            legs = self._osrm(config).route([(p["lat"], p["lon"]) for p in places])
        except RoutingError as e:
            raise Refusal(str(e)) from None
        rows = [{"from": a["id"], "to": b["id"], "miles": round(leg["meters"] / METERS_PER_MILE, 1),
                 "minutes": round(leg["seconds"] * factor / 60, 1)} for a, b, leg in zip(places, places[1:], legs)]
        return Done({"legs": rows, "total_miles": round(sum(r["miles"] for r in rows), 1),
                     "total_drive_minutes": round(sum(r["minutes"] for r in rows), 1),
                     "note": f"drive time only (OSRM car time x {factor} for a loaded tank wagon); add the rack wait "
                             f"and loading, and unloading at each stop"})

    def _matrix(self, config, s, args) -> Done:
        world = self.world(config)
        places = self._resolve(world, args["places"])
        factor = world.desk["operations"]["truck_time_factor"]
        try:
            t = self._osrm(config).table([(p["lat"], p["lon"]) for p in places])
        except RoutingError as e:
            raise Refusal(str(e)) from None
        ids = [p["id"] for p in places]
        return Done({"places": ids,
                     "minutes": [[None if x is None else round(x * factor / 60, 1) for x in row] for row in t["seconds"]],
                     "miles": [[None if x is None else round(x / METERS_PER_MILE, 1) for x in row] for row in t["meters"]]})

    def _places(self, config, s, args) -> Done:
        world = self.world(config)
        return Done({"places": list(world.places().values())})


def main(argv=None):
    ap = argparse.ArgumentParser(description="OSRM road routing as a Shakedown part")
    ap.add_argument("--world", help="a world folder to read when a run gives no world data")
    a = ap.parse_args(argv)
    serve_part(RoutingPart(Path(a.world) if a.world else None))


if __name__ == "__main__":
    main()
