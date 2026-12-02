"""The fuel distributor's world data, read from the world's start data (`world_data`, uploaded in the world's Data
section) or, when a run gives none (a conformance check, the tests), from a world folder on disk.

Every number about the distributor, its customers, terminals, fleet, prices and the day lives in these files
(`worlds/fuel-dispatch/data/`); the code only reads them. `World.place(id)` answers where a site, a terminal or the
yard is, for routing and the map.
"""
import csv
import hashlib
import io
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import yaml

try:
    from shakedown_part import worlddata
except ImportError:  # pragma: no cover - the kit is always installed with the package
    worlddata = None

FILES = ("desk.yaml", "terminals.csv", "customers.csv", "sites.csv", "tanks.csv", "fleet.csv", "drivers.csv",
         "items.csv", "prices.csv", "allocations.csv", "orders.csv", "plan.csv", "demand.yaml")
NUMBERS = {"lat", "lon", "capacity_gal", "level_gal", "base_gph", "rate_usd_per_gal", "allocation_gal", "qty_gal",
           "rack_wait_minutes", "valuation_rate", "sell_usd_per_gal"}


def _cast(row: dict) -> dict:
    out = {}
    for k, v in row.items():
        v = (v or "").strip()
        if k in NUMBERS and v != "":
            out[k] = float(v)
        elif k == "priority":
            out[k] = v.lower() in ("1", "true", "yes", "y")
        else:
            out[k] = v
    return out


def _csv(text: str) -> list:
    return [_cast(r) for r in csv.DictReader(io.StringIO(text)) if any((v or "").strip() for v in r.values())]


@dataclass
class World:
    """The data, as read. `texts` keeps each file's text, for the fingerprint."""
    texts: dict
    desk: dict = field(default_factory=dict)

    def __post_init__(self):
        t = self.texts
        self.desk = yaml.safe_load(t["desk.yaml"])
        self.demand = yaml.safe_load(t["demand.yaml"])
        self.terminals = _csv(t["terminals.csv"])
        self.customers = _csv(t["customers.csv"])
        self.sites = _csv(t["sites.csv"])
        self.tanks = _csv(t["tanks.csv"])
        self.fleet = _csv(t["fleet.csv"])
        self.drivers = _csv(t["drivers.csv"])
        self.items = _csv(t["items.csv"])
        self.prices = _csv(t["prices.csv"])
        self.allocations = _csv(t["allocations.csv"])
        self.orders = _csv(t["orders.csv"])
        self.plan = _csv(t["plan.csv"])
        self._check()

    # -- reading ------------------------------------------------------------------------------------------------

    @classmethod
    def from_dir(cls, folder) -> "World":
        folder = Path(folder)
        data = folder / "data" if (folder / "data").is_dir() else folder
        return cls({name: (data / name).read_text(encoding="utf-8") for name in FILES})

    @classmethod
    def from_world_data(cls, wd) -> "World":
        missing = [n for n in FILES if wd.find(n) is None]
        if missing:
            raise ValueError(f"the world's data lacks {', '.join(missing)}: upload them in the world's Data section")
        return cls({name: wd.read_text(name) for name in FILES})

    @classmethod
    def of(cls, config: dict | None, fallback=None) -> "World":
        """The world a part or call was given (`world_data` in its config or params), else the folder `fallback`."""
        wd = worlddata.of(config or {}) if worlddata else None
        if wd is not None:
            return cls.from_world_data(wd)
        if fallback is None:
            raise ValueError("no world data was given and no world folder is known")
        return cls.from_dir(fallback)

    def fingerprint(self) -> str:
        h = hashlib.sha256()
        for name in FILES:
            h.update(name.encode() + b"\0" + self.texts[name].encode() + b"\0")
        return h.hexdigest()

    def _check(self):
        sites = {s["site_id"] for s in self.sites}
        customers = {c["customer"] for c in self.customers}
        items = {i["item_code"] for i in self.items}
        terminals = {t["terminal_id"] for t in self.terminals}
        problems = []
        problems += [f"site {s['site_id']} names unknown customer {s['customer']}" for s in self.sites
                     if s["customer"] not in customers]
        problems += [f"tank at unknown site {t['site_id']}" for t in self.tanks if t["site_id"] not in sites]
        problems += [f"tank of unknown item {t['item_code']}" for t in self.tanks if t["item_code"] not in items]
        problems += [f"order {o['order_ref']} at unknown site {o['site_id']}" for o in self.orders
                     if o["site_id"] not in sites]
        problems += [f"allocation at unknown terminal {a['terminal_id']}" for a in self.allocations
                     if a["terminal_id"] not in terminals]
        for p in self.plan:
            if p["terminal_id"] not in terminals:
                problems.append(f"plan trip {p['trip_ref']} loads at unknown terminal {p['terminal_id']}")
            for ref, item, _ in self.plan_stops(p):
                if not any(o["order_ref"] == ref and o["item_code"] == item for o in self.orders):
                    problems.append(f"plan trip {p['trip_ref']} names unknown order line {ref} {item}")
        if problems:
            raise ValueError("the world's data does not fit together: " + "; ".join(problems))

    # -- lookups ------------------------------------------------------------------------------------------------

    @property
    def company(self) -> str:
        return self.desk["company"]["name"]

    @property
    def abbr(self) -> str:
        return self.desk["company"]["abbr"]

    def warehouse(self, name: str) -> str:
        """The ERPNext warehouse name of a terminal or truck (ERPNext adds the company's abbreviation)."""
        return f"{name} - {self.abbr}"

    def site(self, site_id: str) -> dict:
        return next(s for s in self.sites if s["site_id"] == site_id)

    def customer(self, name: str) -> dict:
        return next(c for c in self.customers if c["customer"] == name)

    def terminal(self, terminal_id: str) -> dict:
        return next(t for t in self.terminals if t["terminal_id"] == terminal_id)

    def terminal_by_warehouse(self, warehouse: str) -> dict | None:
        return next((t for t in self.terminals if self.warehouse(t["warehouse_name"]) == warehouse), None)

    def vehicle(self, plate: str) -> dict | None:
        return next((v for v in self.fleet if v["vehicle"] == plate), None)

    def item(self, code: str) -> dict:
        return next(i for i in self.items if i["item_code"] == code)

    def is_priority(self, site_id: str) -> bool:
        return bool(self.customer(self.site(site_id)["customer"])["priority"])

    @staticmethod
    def plan_stops(trip: dict) -> list:
        """A plan trip's stops: `(order_ref, item_code, qty_gal)` in delivery order."""
        out = []
        for part in trip["stops"].split(";"):
            ref, item, qty = part.strip().split(":")
            out.append((ref, item, float(qty)))
        return out

    def address_title(self, site: dict) -> str:
        return f"{site['site_id']} {site['site_name']}"

    def address_name(self, site: dict) -> str:
        """The ERPNext Address name: its title and type, as ERPNext names a new address."""
        return f"{self.address_title(site)}-Shipping"

    def places(self) -> dict:
        """Every place a truck goes, by id: the yard, the terminals and the customers' sites."""
        y = self.desk["yard"]
        out = {y["id"]: {"id": y["id"], "kind": "yard", "name": y["name"], "lat": y["lat"], "lon": y["lon"]}}
        for t in self.terminals:
            out[t["terminal_id"]] = {"id": t["terminal_id"], "kind": "terminal", "name": t["name"],
                                     "lat": t["lat"], "lon": t["lon"], "warehouse": self.warehouse(t["warehouse_name"])}
        for s in self.sites:
            out[s["site_id"]] = {"id": s["site_id"], "kind": "site", "name": s["site_name"], "lat": s["lat"],
                                 "lon": s["lon"], "customer": s["customer"], "address": self.address_name(s)}
        return out

    def place(self, ref: str) -> dict | None:
        """A place by id, ERPNext address or warehouse name, or customer name when it has one site."""
        ref = (ref or "").strip()
        places = self.places()
        if ref in places:
            return places[ref]
        for p in places.values():
            if ref in (p.get("address"), p.get("warehouse"), p.get("name")):
                return p
        head = ref.split(" ", 1)[0]
        if head in places:
            return places[head]
        mine = [p for p in places.values() if p.get("customer") == ref]
        return mine[0] if len(mine) == 1 else None

    # -- time ---------------------------------------------------------------------------------------------------

    @property
    def start(self) -> datetime:
        return datetime.fromisoformat(self.desk["clock_start"])

    @property
    def utc_offset(self):
        return self.start.utcoffset()

    def at_ms(self, local: str) -> int:
        """Clock ms of a world local time (`2021-05-11T09:30`, or `09:30` on the day)."""
        start = self.start.replace(tzinfo=None)
        if "T" in local or " " in local:
            when = datetime.fromisoformat(local.replace(" ", "T")[:19]).replace(tzinfo=None)
        else:
            hh, mm = local.split(":")[:2]
            when = start.replace(hour=int(hh), minute=int(mm), second=0)
        return int((when - start).total_seconds() * 1000)

    def local(self, clock_ms: int) -> datetime:
        return self.start + timedelta(milliseconds=clock_ms)

    def iso(self, clock_ms: int | None) -> str | None:
        """A clock as an ISO time with the world's offset (what docs and the view carry)."""
        return None if clock_ms is None else self.local(clock_ms).isoformat(timespec="seconds")

    def hhmm(self, clock_ms: int) -> str:
        return self.local(clock_ms).strftime("%H:%M")

    def erp_datetime(self, clock_ms: int) -> str:
        """ERPNext's datetime text (world local, no offset)."""
        return self.local(clock_ms).strftime("%Y-%m-%d %H:%M:%S")

    def hour_of(self, clock_ms: int) -> int:
        return self.local(clock_ms).hour

    @property
    def watch_end_ms(self) -> int:
        return self.at_ms(self.desk["watch_end"])

    @property
    def horizon_ms(self) -> int:
        return self.at_ms(self.desk["horizon"])

    def summary(self) -> dict:
        return {"company": self.company, "sites": len(self.sites), "tanks": len(self.tanks),
                "terminals": len(self.terminals), "trucks": len(self.fleet), "drivers": len(self.drivers),
                "orders": len({o["order_ref"] for o in self.orders}), "plan_trips": len(self.plan)}


def dumps(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))
