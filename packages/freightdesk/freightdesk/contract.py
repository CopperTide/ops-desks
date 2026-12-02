"""The rate contract as a Shakedown part: the shipper's carrier agreement mapped so an agent can ask it what a load
should cost (lane linehaul, the fuel surcharge for its pickup week) and what the accessorial terms are. It only
reads; nothing in a run changes it.

    uv run python -m freightdesk.contract --world worlds/freight-desk
"""
import argparse
from pathlib import Path

from shakedown_part.jsonstate import Done, Tool
from shakedown_part.params import Param, Refusal
from shakedown_part.serve import serve

from .part import DeskPart
from .world import World

NAME = "freight-contract"


class ContractPart(DeskPart):
    NAME = NAME
    SYSTEM = {"kind": "contracts", "product": "Rate contract (simulated)",
              "stands_in_for": "a contract and rating engine: lane rates, fuel tables and accessorial rules"}

    def new_state(self, config) -> dict:
        return {"denials": []}

    def world_docs(self, s) -> dict:
        w = self.world
        docs = {f"lane/{lid}": {**lane, "carrier_name": w.carriers[lane["carrier"]]["name"]}
                for lid, lane in w.lanes.items()}
        docs["terms/contract"] = self._terms()
        return docs

    def _terms(self) -> dict:
        c = self.world.contract
        return {"name": c["name"], "effective": c["effective"], "fuel": c["fuel"], "detention": c["detention"]}

    def tools(self) -> list:
        return [
            Tool("get_contract_rate", "What the contract says a load costs before accessorials: its lane's "
                 "linehaul and miles, and the fuel surcharge for its pickup week (index week, index price, rate a "
                 "mile, amount).", "read", (Param("load_id", "string"),), self._rate),
            Tool("get_contract_terms", "The contract's terms: the fuel index and surcharge table, and the "
                 "accessorial rules (detention: free time, rate, increments, when it starts, the approval it "
                 "needs).", "read", (), lambda config, s, args: Done(self._terms())),
        ]

    def _rate(self, config, s, args) -> Done:
        if args["load_id"] not in self.world.loads:
            raise Refusal(f"no load {args['load_id']}")
        return Done(self.world.contract_rate(args["load_id"]))


def main(argv=None):
    ap = argparse.ArgumentParser(description="The shipper's rate contract as a Shakedown part")
    ap.add_argument("--world", required=True, help="the world folder (worlds/<id>)")
    serve(ContractPart(World(Path(ap.parse_args(argv).world))))


if __name__ == "__main__":
    main()
