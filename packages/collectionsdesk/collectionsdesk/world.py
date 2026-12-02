"""The collections desk's world: a B2B company's accounts receivable for one business day, read from three data files
(`ledger.json`, `policy.json`, `emails.yaml`). A run gets them as the world's start data (`world_data`, the files the
world's Data section shows and edits); without it (the tests, the conformance check) they are read from a world
folder. Nothing about the company is in the code: change a number in the files and the world, the policy and the
scoring follow."""
import hashlib
import json
from datetime import date, datetime, timedelta
from pathlib import Path

import yaml

try:
    from shakedown_part import worlddata
except ImportError:  # pragma: no cover - the kit is always installed with the package
    worlddata = None

FILES = ("ledger.json", "policy.json", "emails.yaml")


def cents(x: float) -> float:
    return round(x + 1e-9, 2)


def money(x: float) -> str:
    return f"-${-x:,.2f}" if x < 0 else f"${x:,.2f}"


class World:
    """One version of the data. Times are the desk's local times; `ms(text)` and `hhmm(ms)` convert to and from the
    branch clock (ms since the day's start)."""

    def __init__(self, texts: dict):
        self.texts = texts
        ledger, policy = json.loads(texts["ledger.json"]), json.loads(texts["policy.json"])
        self.customers = ledger["customers"]
        self.invoices = ledger["invoices"]
        self.payments = ledger["payments"]
        self.credit_notes = ledger["credit_notes"]
        self.promises = ledger["promises"]
        self.plans = ledger["payment_plans"]
        self.disputes = ledger["disputes"]
        self.dunning_log = ledger["dunning_log"]
        self.desk = policy["desk"]["desk"]
        self.controller = policy["controller"]["controller"]
        self.limits = {k: v["value"] for k, v in policy["limits"].items()}
        self.hold_reasons = {k: v["about"] for k, v in policy["hold_reasons"].items()}
        self.rates = {k: v["rate"] for k, v in policy["collection_rates"].items()}
        self.costs = {k: v["usd"] for k, v in policy["reminder_costs"].items()}
        self.policy = policy
        self.emails = {e["id"]: e for e in yaml.safe_load(texts["emails.yaml"])}
        self.start = datetime.fromisoformat(self.desk["day_start"]).replace(tzinfo=None)
        self.today = self.start.date()
        self.clock_start = self.desk["day_start"]
        self.dunning_run_ms = self.ms(self.desk["dunning_run"])
        self.horizon_ms = self.ms(self.desk["horizon"])
        self._check()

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
        """The world a part or a call was given (`world_data` in its config or params), else the folder `fallback`."""
        wd = worlddata.of(config or {}) if worlddata else None
        if wd is not None:
            return cls.from_world_data(wd)
        if fallback is None:
            raise ValueError("no world data was given and no world folder is known")
        return cls.from_dir(fallback)

    def _check(self) -> None:
        for iid, inv in self.invoices.items():
            if inv["customer"] not in self.customers:
                raise ValueError(f"invoice {iid}: unknown customer {inv['customer']}")
        refs = [("payment", p, d["pays_invoice"]) for p, d in self.payments.items()]
        refs += [("credit note", c, d["invoice"]) for c, d in self.credit_notes.items()]
        refs += [("promise", p, d["invoice"]) for p, d in self.promises.items()]
        refs += [("dispute", p, d["invoice"]) for p, d in self.disputes.items()]
        refs += [("dunning log", p, d["invoice"]) for p, d in self.dunning_log.items()]
        refs += [("payment plan", p, i) for p, d in self.plans.items() for i in d["invoices"]]
        for what, rid, iid in refs:
            if iid not in self.invoices:
                raise ValueError(f"{what} {rid}: unknown invoice {iid}")
        for eid, e in self.emails.items():
            if e["customer"] not in self.customers:
                raise ValueError(f"email {eid}: unknown customer {e['customer']}")

    # --- time ---------------------------------------------------------------------------------------------------

    def ms(self, local: str) -> int:
        return int((datetime.fromisoformat(local).replace(tzinfo=None) - self.start).total_seconds() * 1000)

    def today_at(self, hhmm: str) -> int:
        return self.ms(f"{self.today.isoformat()}T{hhmm}")

    def hhmm(self, ms: int) -> str:
        return (self.start + timedelta(milliseconds=ms)).strftime("%H:%M")

    def days_overdue(self, iid: str) -> int:
        return (self.today - date.fromisoformat(self.invoices[iid]["due"])).days

    def fingerprint(self) -> str:
        h = hashlib.sha256()
        for name in FILES:
            h.update(name.encode() + b"\0" + self.texts[name].encode() + b"\0")
        return h.hexdigest()
