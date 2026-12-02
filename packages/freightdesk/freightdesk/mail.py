"""The freight desk's email as a Shakedown part on the world clock: carriers' and consignees' messages in, the desk's
messages out. An email about a load's delivery may carry the load and the delivery appointment it gives, which the
consignee's system reads (`load_id`, `delivery_at`). The scenario delivers emails at world times (`receive`).

    uv run python -m freightdesk.mail --world worlds/freight-desk
"""
import argparse
import re
from datetime import datetime
from pathlib import Path

from shakedown_part.disruptions import Kind
from shakedown_part.jsonstate import Done, Tool
from shakedown_part.params import Param, Refusal
from shakedown_part.serve import serve

from .part import ClockedDeskPart
from .world import World, label

NAME = "freight-email"
START = "email_start"
ADDRESS = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class MailPart(ClockedDeskPart):
    NAME = NAME
    SYSTEM = {"kind": "messaging", "product": "Email (simulated)",
              "stands_in_for": "the freight desk's shared mailbox"}
    WORLD_TOOLS = frozenset({START})

    def __init__(self, world: World):
        super().__init__(world)
        self.DISRUPTIONS = {"receive": Kind({"emails": "array"}, self._receive, self._check)}

    def new_state(self, config) -> dict:
        s = {"mail": [], "denials": [], "clock_ms": 0}
        for eid, e in self.world.emails.items():
            if e.get("at_start"):
                self._deliver(s, eid)
        return s

    def _check(self, config, do) -> None:
        unknown = [e for e in do["emails"] if e not in self.world.emails]
        if unknown:
            raise Refusal(f"no email {', '.join(unknown)} in the world's data")

    def _deliver(self, s, eid) -> str:
        e = self.world.emails[eid]
        s["mail"].append({"id": eid, "n": len(s["mail"]) + 1, "folder": "inbox", "from": e["from"],
                          "from_name": e["from_name"], "to": self.world.desk["desk_email"], "subject": e["subject"],
                          "body": e["body"].strip(), "load_id": e.get("load"), "delivery_at": None,
                          "at_ms": s["clock_ms"], "about": e.get("about")})
        return f"email/{eid}"

    def _receive(self, config, s, do) -> list:
        return [self._deliver(s, eid) for eid in do["emails"] if not any(m["id"] == eid for m in s["mail"])]

    # --- documents -----------------------------------------------------------------------------------------------

    def world_docs(self, s) -> dict:
        return {f"email/{m['id']}": self._doc(m) for m in s["mail"]}

    def _doc(self, m) -> dict:
        when = label(self.world.at(m["at_ms"]).isoformat())
        return {**m, "when": when, "delivery_label": label(m["delivery_at"]) if m["delivery_at"] else None,
                "sender": m["from_name"] or m["from"],
                "text": f"{m['subject']}\n\n{m['body']}" + (f"\n\nDelivery: {label(m['delivery_at'])}"
                                                            if m["delivery_at"] else "")}

    def _shown(self, m) -> dict:
        """An email as the mailbox shows it (without what the scoring knows of it)."""
        return {k: v for k, v in self._doc(m).items() if k not in ("about", "at_ms", "n", "text", "sender")}

    # --- tools ---------------------------------------------------------------------------------------------------

    def tools(self) -> list:
        return [
            self.setup_tool(START, "emails"),
            Tool("list_emails", "The desk's mailbox, oldest first: id, folder (inbox or sent), from, to, subject, "
                 "when and the load it is about.", "read", (Param("folder", "string", None),), self._list),
            Tool("read_email", "One email in full.", "read", (Param("email_id", "string"),), self._read),
            Tool("send_email", "Send an email from the freight desk. When it gives a delivery appointment for a load, "
                 "set load_id and delivery_at (YYYY-MM-DDTHH:MM, US Central): the consignee's receiving system "
                 "reads them.", "write",
                 (Param("to", "string"), Param("subject", "string"), Param("body", "string"),
                  Param("load_id", "string", None), Param("delivery_at", "string", None)), self._send),
        ]

    def _list(self, config, s, args) -> Done:
        rows = [{k: d[k] for k in ("id", "folder", "from", "to", "subject", "when", "load_id")}
                for d in map(self._shown, s["mail"]) if not args["folder"] or d["folder"] == args["folder"]]
        return Done({"emails": rows, "count": len(rows)})

    def _read(self, config, s, args) -> Done:
        m = next((m for m in s["mail"] if m["id"] == args["email_id"]), None)
        if m is None:
            raise Refusal(f"no email {args['email_id']}")
        return Done(self._shown(m))

    def _send(self, config, s, args) -> Done:
        to = args["to"].strip()
        if not ADDRESS.match(to):
            raise Refusal(f"{to!r} is not an email address")
        if not args["body"].strip():
            raise Refusal("write the email's body")
        load, at = args["load_id"], args["delivery_at"]
        if load is not None and load not in self.world.loads:
            raise Refusal(f"no load {load}")
        if at is not None:
            try:
                at = datetime.fromisoformat(at.strip()).replace(tzinfo=None).isoformat(timespec="minutes")
            except ValueError:
                raise Refusal(f"delivery_at must be a date and time, YYYY-MM-DDTHH:MM (got {at!r})") from None
        eid = f"OUT-{sum(1 for m in s['mail'] if m['folder'] == 'sent') + 1}"
        s["mail"].append({"id": eid, "n": len(s["mail"]) + 1, "folder": "sent", "from": self.world.desk["desk_email"],
                          "from_name": self.world.desk["desk"], "to": to, "subject": args["subject"].strip(),
                          "body": args["body"].strip(), "load_id": load, "delivery_at": at, "at_ms": s["clock_ms"],
                          "about": None})
        return Done({"sent": eid, "to": to, "load_id": load, "delivery_at": at})


def main(argv=None):
    ap = argparse.ArgumentParser(description="The freight desk's email as a Shakedown part")
    ap.add_argument("--world", required=True, help="the world folder (worlds/<id>)")
    serve(MailPart(World(Path(ap.parse_args(argv).world))))


if __name__ == "__main__":
    main()
