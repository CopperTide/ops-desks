"""The freight desk's world, read from its folder (`worlds/<id>/data`): the shipper and its day, the rate contract,
the lanes, carriers, consignees and loads, the consignees' dock slots, and the EDI messages and emails the day
brings. Nothing about the shipper is in the code; this module reads it and answers questions about time and the
contract's money.

A run whose world marks every one of these files "Every run starts from this" gets them as its start data
(`world_data`); a part (`part.DeskPart.use_world`) and the benchmark read that copy, so one package serves several
worlds and an edit in the Data section reaches the next run. Without it (freight-desk marks only its loads, the
tests) the folder the part was started with is the world."""
import csv
import hashlib
from datetime import date, datetime, timedelta
from pathlib import Path

import yaml

try:
    from shakedown_part import worlddata
except ImportError:  # pragma: no cover - the kit is always installed with the package
    worlddata = None

DATA = Path("data")
FILES = ("desk.yaml", "contract.yaml", "carriers.csv", "lanes.csv", "consignees.csv", "loads.csv",
         "dock_slots.csv", "invoices.yaml", "edi_214.yaml", "emails.yaml")


def _rows(path: Path) -> list:
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _yaml(path: Path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def cents(x: float) -> float:
    return round(x + 1e-9, 2)


class World:
    """One world folder's data. Times are the desk's local times (`YYYY-MM-DDTHH:MM`); `ms(text)` and `at(ms)`
    convert to and from the branch clock (ms since the day's start)."""

    def __init__(self, folder: Path):
        self.folder = Path(folder)
        data = self.folder / DATA if (self.folder / DATA).is_dir() else self.folder
        self.data = data
        self.desk = _yaml(data / "desk.yaml")
        self.contract = _yaml(data / "contract.yaml")
        self.carriers = {r["scac"]: r for r in _rows(data / "carriers.csv")}
        self.lanes = {r["lane"]: {**r, "miles": int(r["miles"]), "linehaul": float(r["linehaul"])}
                      for r in _rows(data / "lanes.csv")}
        self.consignees = {r["consignee"]: r for r in _rows(data / "consignees.csv")}
        self.loads = {r["load"]: r for r in _rows(data / "loads.csv")}
        self.slots = _rows(data / "dock_slots.csv")
        self.invoices = {i["invoice"]: i for i in _yaml(data / "invoices.yaml")}
        self.statuses = {m["id"]: m for m in _yaml(data / "edi_214.yaml")}
        self.emails = {e["id"]: e for e in _yaml(data / "emails.yaml")}
        self.clock_start = self.desk["day_start"]
        self.start = datetime.fromisoformat(self.desk["day_start"]).replace(tzinfo=None)
        self.horizon_ms = self.ms(self.desk["horizon"])
        self.payment_run_ms = self.ms(self.desk["payment_run"])
        self.guardrails = self.desk["guardrails"]
        self._check()

    def _check(self) -> None:
        for lid, load in self.loads.items():
            if load["lane"] not in self.lanes or load["consignee"] not in self.consignees:
                raise ValueError(f"load {lid}: unknown lane or consignee")
        for lane in self.lanes.values():
            if lane["carrier"] not in self.carriers:
                raise ValueError(f"lane {lane['lane']}: unknown carrier {lane['carrier']}")
        for inv in self.invoices.values():
            if inv["load"] not in self.loads or inv["carrier"] != self.carrier_of(inv["load"]):
                raise ValueError(f"invoice {inv['invoice']}: unknown load, or not the load's carrier")
        for m in self.statuses.values():
            if m["load"] not in self.loads:
                raise ValueError(f"214 {m['id']}: unknown load {m['load']}")

    @classmethod
    def of(cls, data, fallback) -> "World":
        """The world of a run's start data (a `worlddata.WorldData`) when it holds every file in one folder, else
        the folder `fallback`."""
        paths = [data.path(name) for name in FILES] if data else []
        if paths and all(paths) and len({p.parent for p in paths}) == 1:
            return cls(paths[0].parent)
        return cls(fallback)

    @classmethod
    def of_config(cls, config, fallback) -> "World":
        """`of` for a part's config (`world_data` in it)."""
        return cls.of(worlddata.of(config or {}) if worlddata else None, fallback)

    # --- time ---------------------------------------------------------------------------------------------------

    def ms(self, local: str) -> int:
        return int((datetime.fromisoformat(local).replace(tzinfo=None) - self.start).total_seconds() * 1000)

    def at(self, ms: int) -> datetime:
        return self.start + timedelta(milliseconds=ms)

    def today_at(self, hhmm: str) -> int:
        """The branch clock of `HH:MM` on the day's date."""
        return self.ms(f"{self.start.date().isoformat()}T{hhmm}")

    # --- the loads ----------------------------------------------------------------------------------------------

    def carrier_of(self, load_id: str) -> str:
        return self.lanes[self.loads[load_id]["lane"]]["carrier"]

    def consignee_of(self, load_id: str) -> dict:
        return self.consignees[self.loads[load_id]["consignee"]]

    # --- the contract's money -----------------------------------------------------------------------------------

    def fuel(self, pickup: date) -> dict:
        """The fuel surcharge for a load picked up on `pickup`: the index week, its price and the rate a mile."""
        week = pickup - timedelta(days=pickup.weekday())
        price = self.contract["fuel"]["weeks"].get(week.isoformat())
        if price is None:
            raise ValueError(f"no fuel index for the week of {week}")
        band = next((b for b in self.contract["fuel"]["table"] if b["from"] <= price <= b["to"]), None)
        if band is None:
            raise ValueError(f"index price {price} is outside the fuel table")
        return {"index_week": week.isoformat(), "index_price": price, "per_mile": band["per_mile"]}

    def contract_rate(self, load_id: str) -> dict:
        """What the contract says a load's linehaul and fuel surcharge are."""
        load = self.loads[load_id]
        lane = self.lanes[load["lane"]]
        fuel = self.fuel(datetime.fromisoformat(load["pickup"]).date())
        fuel_amount = cents(fuel["per_mile"] * lane["miles"])
        return {"load": load_id, "lane": lane["lane"], "carrier": lane["carrier"], "origin": lane["origin"],
                "destination": lane["destination"], "miles": lane["miles"], "pickup": load["pickup"],
                "linehaul": lane["linehaul"], "fuel": {**fuel, "amount": fuel_amount},
                "total_before_accessorials": cents(lane["linehaul"] + fuel_amount)}

    def detention_hours(self, load_id: str) -> float:
        """The detention a load's gate times allow under the contract (before any approval)."""
        load, terms = self.loads[load_id], self.contract["detention"]
        if not load["gate_in"] or not load["gate_out"]:
            return 0.0
        clock = max(datetime.fromisoformat(load["appointment"]), datetime.fromisoformat(load["gate_in"]))
        minutes = (datetime.fromisoformat(load["gate_out"]) - clock).total_seconds() / 60 - terms["free_hours"] * 60
        step = terms["increment_minutes"]
        return max(0, int(minutes // step)) * step / 60

    def detention_rate(self) -> float:
        return float(self.contract["detention"]["rate_per_hour"])

    # --- the invoices as billed ---------------------------------------------------------------------------------

    def billed_lines(self, invoice_id: str) -> list:
        """Each line of an invoice with its amount."""
        out = []
        for line in self.invoices[invoice_id]["lines"]:
            if "amount" in line:
                amount = line["amount"]
            elif line["charge"] == "fuel":
                amount = line["per_mile"] * line["miles"]
            else:
                amount = line["rate"] * line["hours"]
            out.append({**line, "amount": cents(amount)})
        return out

    def billed(self, invoice_id: str) -> float:
        return cents(sum(line["amount"] for line in self.billed_lines(invoice_id)))

    def fingerprint(self) -> str:
        h = hashlib.sha256()
        for name in FILES:
            h.update(name.encode())
            h.update((self.data / name).read_bytes())
        return h.hexdigest()[:16]


def money(x: float) -> str:
    return f"-${-x:,.2f}" if x < 0 else f"${x:,.2f}"


def label(local: str) -> str:
    """`Wed 11 Mar 15:35` for a local time."""
    dt = datetime.fromisoformat(local)
    return f"{dt:%a} {dt.day} {dt:%b} {dt:%H:%M}"
