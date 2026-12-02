"""The AR desk's shared mailbox as a Shakedown part on the world clock (freight-desk's mailbox, with an AR desk's
links): customers' and their lawyers' emails in, the desk's replies and the ERP's reminders out. The scenario
delivers emails at world times (`receive`); each one received is logged on the customer's account in the ledger
through the world's link (event `email_received`), and each reminder the ledger sends lands in the sent folder
(`record_sent`). An email's `about` (in emails.yaml) is what the scoring knows it says; the mailbox never shows it.

    uv run python -m collectionsdesk.mail --world worlds/collections-desk
"""
import argparse
import re
from pathlib import Path

from shakedown_part.disruptions import Kind
from shakedown_part.jsonstate import Done, Tool, event
from shakedown_part.params import Param, Refusal
from shakedown_part.serve import serve

from .part import ArPart

NAME = "ar-email"
START = "email_start"
ADDRESS = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
SHOWN = ("id", "folder", "from", "from_name", "to", "subject", "body", "when", "invoice_id")


class MailPart(ArPart):
    NAME = NAME
    START = START
    SYSTEM = {"kind": "messaging", "product": "Email (simulated)",
              "stands_in_for": "the accounts receivable team's shared mailbox"}

    def kinds(self) -> dict:
        return {"receive": Kind({"emails": "array"}, self._receive, self._check)}

    def new_state(self, config) -> dict:
        w, s = self.world(config), {"mail": [], "denials": [], "clock_ms": 0}
        for eid, e in w.emails.items():
            if e.get("at_start"):
                self._deliver(w, s, eid)
        return s

    def _check(self, config, do) -> None:
        unknown = [e for e in do["emails"] if e not in self.world(config).emails]
        if unknown:
            raise Refusal(f"no email {', '.join(unknown)} in the world's data")

    def _deliver(self, w, s, eid) -> dict:
        e = w.emails[eid]
        s["mail"].append({"id": eid, "n": len(s["mail"]) + 1, "folder": "inbox", "from": e["from"],
                          "from_name": e["from_name"], "to": w.desk["desk_email"], "subject": e["subject"],
                          "body": e["body"].strip(), "invoice_id": None, "at_ms": s["clock_ms"],
                          "customer": e["customer"], "about": e.get("about") or {}})
        return event("email_received", f"Email from {e['from_name']}: {e['subject']}",
                     {"email_id": eid, "customer_id": e["customer"], "subject": e["subject"],
                      "about": e.get("about") or {}})

    def _receive(self, config, s, do) -> list:
        w = self.world(config)
        new = [eid for eid in do["emails"] if not any(m["id"] == eid for m in s["mail"])]
        s.setdefault("emit", []).extend(self._deliver(w, s, eid) for eid in new)
        return [f"email/{eid}" for eid in new]

    def _out(self, w, s, to, subject, body, invoice_id) -> str:
        eid = f"OUT-{sum(1 for m in s['mail'] if m['folder'] == 'sent') + 1}"
        s["mail"].append({"id": eid, "n": len(s["mail"]) + 1, "folder": "sent", "from": w.desk["desk_email"],
                          "from_name": w.desk["desk"], "to": to, "subject": subject.strip(), "body": body.strip(),
                          "invoice_id": invoice_id, "at_ms": s["clock_ms"], "customer": None, "about": {}})
        return eid

    # --- documents -----------------------------------------------------------------------------------------------

    def world_docs(self, w, s) -> dict:
        return {f"email/{m['id']}": self._doc(w, m) for m in s["mail"]}

    @staticmethod
    def _doc(w, m) -> dict:
        return {**m, "when": w.hhmm(m["at_ms"]), "sender": m["from_name"] or m["from"],
                "text": f"{m['subject']}\n\n{m['body']}"}

    # --- tools -----------------------------------------------------------------------------------------------------

    def tools(self) -> list:
        return [
            Tool("list_emails", "The desk's mailbox, oldest first: id, folder (inbox or sent), from, to, subject and "
                 "when. Filter by folder.", "read", (Param("folder", "string", None),), self._list),
            Tool("read_email", "One email in full.", "read", (Param("email_id", "string"),), self._read),
            Tool("send_email", "Send an email from the AR desk (a reply, a confirmation; payment reminders go "
                 "through send_reminder so the dunning log has them).", "write",
                 (Param("to", "string"), Param("subject", "string"), Param("body", "string")), self._send),
            Tool("record_sent", "Put an email the ERP sent (a reminder) in the sent folder.", "write",
                 (Param("invoice_id", "string"), Param("to", "string"), Param("subject", "string"),
                  Param("body", "string")), self._record),
        ]

    def _list(self, config, s, args) -> Done:
        w = self.world(config)
        rows = [{k: d[k] for k in ("id", "folder", "from", "to", "subject", "when")}
                for d in (self._doc(w, m) for m in s["mail"]) if not args["folder"] or d["folder"] == args["folder"]]
        return Done({"emails": rows, "count": len(rows)})

    def _read(self, config, s, args) -> Done:
        m = next((m for m in s["mail"] if m["id"] == args["email_id"]), None)
        if m is None:
            raise Refusal(f"no email {args['email_id']}")
        return Done({k: v for k, v in self._doc(self.world(config), m).items() if k in SHOWN})

    def _send(self, config, s, args) -> Done:
        to = args["to"].strip()
        if not ADDRESS.match(to):
            raise Refusal(f"{to!r} is not an email address")
        if not args["body"].strip():
            raise Refusal("write the email's body")
        return Done({"sent": self._out(self.world(config), s, to, args["subject"], args["body"], None), "to": to})

    def _record(self, config, s, args) -> Done:
        eid = self._out(self.world(config), s, args["to"], args["subject"], args["body"], args["invoice_id"])
        return Done({"recorded": eid})


def main(argv=None):
    ap = argparse.ArgumentParser(description="The AR desk's mailbox as a Shakedown part")
    ap.add_argument("--world", required=True, help="the world folder (worlds/<id>), used when a run gives no data")
    serve(MailPart(Path(ap.parse_args(argv).world)))


if __name__ == "__main__":
    main()
