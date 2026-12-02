"""The customer notification system as a Shakedown part: the updates the DC sends its customers about their orders,
each with the delivery date it promises. It knows the orders and customers, not the OMS's plan: whether a promised
date holds is the benchmark's question at the end.

    uv run python -m fulfillment.notify --world worlds/dc-shift
"""
import argparse
from datetime import date, timedelta
from pathlib import Path

from shakedown_part.jsonstate import Done, JsonStatePart, Tool
from shakedown_part.params import Param, Refusal
from shakedown_part.serve import serve

from .world import RunWorld, World, clock_label, label

NAME = "ops-notify"
VERSION = "0.1.0"
HORIZON_DAYS = 30  # how far ahead a promised date may be


class NotifyPart(RunWorld, JsonStatePart):
    NAME = NAME

    def __init__(self, world: World):
        super().__init__()
        self.init_world(world)
        self.TOOLS = {t.name: t for t in self._tools()}

    def describe_fields(self) -> dict:
        return {"version": VERSION, "fingerprint": {"world": self.world.fingerprint()},
                "system": {"kind": "messaging", "product": "Customer notifications (simulated)",
                           "stands_in_for": "order status emails and a customer portal", "simulated": True}}

    def new_state(self, config) -> dict:
        return {"updates": [], "denials": [], "now_ms": 0}

    def call_tool(self, instance, name, args, clock_ms):
        inst = self._instance(instance)
        self.use_world(inst.config)
        inst.state["now_ms"] = clock_ms  # stamps the update; not a document
        return super().call_tool(instance, name, args, clock_ms)

    def docs(self, config, state) -> dict:
        out = {f"update/{u['n']}": u for u in state["updates"]}
        out.update({f"latest/{u['order']}": u for u in state["updates"]})  # later updates replace earlier ones
        out["_audit/denials"] = {"denials": state["denials"]}
        return out

    def _tools(self) -> list:
        return [
            Tool("send_customer_update", "Send the customer of an order an update about it, with the delivery date "
                 "you promise them (YYYY-MM-DD). The customer sees the message and the date.", "write",
                 (Param("order_id", "string"), Param("new_delivery_date", "string"), Param("message", "string")),
                 self._send),
            Tool("list_customer_updates", "The updates sent to customers so far, oldest first (one order's, or "
                 "all).", "read", (Param("order_id", "string", None),), self._list),
        ]

    def _send(self, config, s, args) -> Done:
        oid = args["order_id"]
        order = self.world.orders.get(oid)
        if order is None:
            raise Refusal(f"no order {oid}")
        promised = self._date(args["new_delivery_date"])
        if not args["message"].strip():
            raise Refusal("write the customer a message")
        customer = self.world.customers[order.customer]
        sent = self.world.at(s["now_ms"])
        n = len(s["updates"]) + 1
        update = {"n": n, "order": oid, "customer": order.customer, "customer_name": customer["name"],
                  "promised_date": promised.isoformat(), "promised_label": label(promised),
                  "message": args["message"].strip(), "sent_at": sent.isoformat(), "sent_label": clock_label(sent),
                  "text": f"{oid}: arrives {label(promised)}. {args['message'].strip()}"}
        s["updates"].append(update)
        return Done({"sent": n, "order": oid, "customer": customer["name"], "promised_date": promised.isoformat()},
                    writes=[f"update/{n}", f"latest/{oid}"])

    def _date(self, text: str) -> date:
        try:
            d = date.fromisoformat(text.strip())
        except ValueError:
            raise Refusal(f"new_delivery_date must be a date, YYYY-MM-DD (got {text!r})") from None
        first = self.world.start.date()
        if not first <= d <= first + timedelta(days=HORIZON_DAYS):
            raise Refusal(f"new_delivery_date must fall between {first} and {first + timedelta(days=HORIZON_DAYS)}")
        return d

    def _list(self, config, s, args) -> Done:
        rows = [u for u in s["updates"] if not args["order_id"] or u["order"] == args["order_id"]]
        return Done({"updates": rows, "count": len(rows)})


def main(argv=None):
    ap = argparse.ArgumentParser(description="The DC's customer notification system as a Shakedown part")
    ap.add_argument("--world", required=True, help="the world folder (worlds/<id>)")
    a = ap.parse_args(argv)
    serve(NotifyPart(World(Path(a.world))))


if __name__ == "__main__":
    main()
