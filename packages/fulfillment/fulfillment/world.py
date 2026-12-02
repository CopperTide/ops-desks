"""The world's data, read from its folder (`worlds/<id>/data`): the company, the shift's calendar, the carrier
services, the contract tiers, the customers, the SKUs, the inbound purchase orders and the open orders. Nothing
about the distributor is in the code; this module reads it and answers questions about time and money.

A run whose world marks every one of these files "Every run starts from this" gets them as its start data
(`world_data`); `RunWorld` points a part or the benchmark at that copy, so one package serves several worlds and an
edit in the Data section reaches the next run. Without it (dc-shift marks only its orders, the tests) the folder the
part was started with is the world."""
import csv
import hashlib
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import yaml

try:
    from shakedown_part import worlddata
except ImportError:  # pragma: no cover - the kit is always installed with the package
    worlddata = None

DATA = Path("data")
FILES = ("network.yaml", "customers.csv", "skus.csv", "inbound.csv", "orders.csv")


@dataclass(frozen=True)
class Service:
    id: str
    label: str
    transit_days: int
    cutoff: str  # HH:MM, the daily pickup at the dock
    base: float
    per_case: float

    def cost(self, cases: int) -> float:
        return round(self.base + self.per_case * cases, 2) if cases > 0 else 0.0


@dataclass(frozen=True)
class Order:
    id: str
    customer: str
    sku: str
    cases: int
    placed: str
    due: date
    service: str  # the service the customer ordered


def _rows(path: Path) -> list:
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


class World:
    """One world folder's data. Times are world local times; `ms(dt)` and `at(ms)` convert to and from the
    branch clock (ms since the shift's start)."""

    def __init__(self, folder: Path):
        self.folder = Path(folder)
        data = self.folder / DATA if (self.folder / DATA).is_dir() else self.folder
        self.data = data
        net = yaml.safe_load((data / "network.yaml").read_text(encoding="utf-8"))
        self.net = net
        self.company, self.dc = net["company"], net["dc"]
        self.clock_start = net["shift_start"]
        start = datetime.fromisoformat(net["shift_start"])
        self.start = start.replace(tzinfo=None)  # local time; the offset stays in clock_start
        self.horizon_ms = self.ms(datetime.fromisoformat(net["horizon"]))
        self.shift_end = datetime.fromisoformat(net["shift_end"])
        self.services = {s["id"]: Service(**s) for s in net["services"]}
        self.speed_order = sorted(self.services, key=lambda s: -self.services[s].transit_days)  # slowest first
        self.tiers = {t["id"]: t for t in net["tiers"]}
        self.expedite_budget = float(net["expedite_budget"])
        self.customers = {r["customer"]: {"name": r["name"], "tier": r["tier"]} for r in _rows(data / "customers.csv")}
        self.skus = {r["sku"]: {"description": r["description"], "on_hand": int(r["on_hand"])}
                     for r in _rows(data / "skus.csv")}
        self.pos = {r["po"]: {"sku": r["sku"], "supplier": r["supplier"], "cases": int(r["cases"]),
                              "eta_ms": self.ms(datetime.fromisoformat(r["eta"]))}
                    for r in _rows(data / "inbound.csv")}
        orders = [Order(r["order"], r["customer"], r["sku"], int(r["cases"]), r["placed"],
                        date.fromisoformat(r["due"]), r["service"]) for r in _rows(data / "orders.csv")]
        self.orders = {o.id: o for o in sorted(orders, key=lambda o: (o.placed, o.id))}  # FIFO order
        self._check()

    def _check(self) -> None:
        for o in self.orders.values():
            if o.customer not in self.customers or o.sku not in self.skus or o.service not in self.services:
                raise ValueError(f"order {o.id}: unknown customer, SKU or service")
        for c in self.customers.values():
            if c["tier"] not in self.tiers:
                raise ValueError(f"customer {c['name']}: unknown tier {c['tier']}")
        for po, p in self.pos.items():
            if p["sku"] not in self.skus:
                raise ValueError(f"{po}: unknown SKU {p['sku']}")

    # --- time ---------------------------------------------------------------------------------------------------

    def ms(self, local: datetime) -> int:
        return int((local.replace(tzinfo=None) - self.start).total_seconds() * 1000)

    def at(self, ms: int) -> datetime:
        return self.start + timedelta(milliseconds=ms)

    def day(self, ms: int) -> date:
        return self.at(ms).date()

    def days(self) -> list:
        """The calendar days of the run, from the shift's day to the horizon's."""
        first, last = self.start.date(), self.day(self.horizon_ms)
        return [first + timedelta(days=i) for i in range((last - first).days + 1)]

    def cutoff_ms(self, service: str, day: date) -> int:
        hh, mm = self.services[service].cutoff.split(":")
        return self.ms(datetime(day.year, day.month, day.day, int(hh), int(mm)))

    def pickups(self) -> list:
        """Every carrier pickup of the run, `(ms, service)`, in time order."""
        return sorted((self.cutoff_ms(s, d), s) for d in self.days() for s in self.services)

    # --- money --------------------------------------------------------------------------------------------------

    def penalty_per_day(self, order_id: str) -> float:
        return float(self.tiers[self.tier(order_id)]["penalty_per_day"])

    def tier(self, order_id: str) -> str:
        return self.customers[self.orders[order_id].customer]["tier"]

    def faster(self, a: str, b: str) -> bool:
        return self.services[a].transit_days < self.services[b].transit_days

    def fingerprint(self) -> str:
        h = hashlib.sha256()
        for name in FILES:
            h.update(name.encode())
            h.update((self.data / name).read_bytes())
        return h.hexdigest()[:16]


    @classmethod
    def of(cls, data, fallback) -> "World":
        """The world of a run's start data (a `worlddata.WorldData`) when it holds every file in one folder, else
        the folder `fallback`."""
        paths = [data.path(name) for name in FILES] if data else []
        if paths and all(paths) and len({p.parent for p in paths}) == 1:
            return cls(paths[0].parent)
        return cls(fallback)


class RunWorld:
    """For a part whose `self.world` is the world of the run it serves: `use_world(config)` points it at the run's
    start data (`world_data` in the config), else at the world it was started with. A part serves one call at a
    time, so every entry point that has a config calls it first; `bind(world)` redoes what the part derives from
    its world."""

    def init_world(self, world: World) -> None:
        self.world, self._worlds = world, {"": world}

    def use_world(self, config) -> World:
        data = worlddata.of(config or {}) if worlddata else None
        key = data.digest if data else ""
        if key not in self._worlds:
            self._worlds[key] = World.of(data, self._worlds[""].folder)
        if self._worlds[key] is not self.world:
            self.world = self._worlds[key]
            self.bind(self.world)
        return self.world

    def bind(self, world: World) -> None:
        """What the part derives from its world (nothing by default)."""


def label(d: date) -> str:
    """`Fri 13 Mar`."""
    return f"{d:%a} {d.day} {d:%b}"


def clock_label(dt: datetime) -> str:
    return f"{label(dt.date())} {dt:%H:%M}"
