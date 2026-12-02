"""The shipper's transportation management system (TMS) as a Shakedown part: loads with their lane, carrier,
consignee, delivery appointment, ETA and gate times, the consignees' dock slots, and detention approvals. Carrier
status (EDI 214) reaches it through the world's link from the EDI system (`record_status`, never an agent's tool).

    uv run python -m freightdesk.tms --world worlds/freight-desk
"""
import argparse
from datetime import datetime
from pathlib import Path

from shakedown_part.jsonstate import Done, Tool, event
from shakedown_part.params import Param, Refusal
from shakedown_part.serve import serve

from .part import DeskPart
from .world import World, cents, label
from .x12 import REASONS, STATUSES

NAME = "freight-tms"
LOAD = Param("load_id", "string")


class TmsPart(DeskPart):
    NAME = NAME
    SYSTEM = {"kind": "tms", "product": "Transportation management (simulated)",
              "stands_in_for": "a shipper's TMS: loads, appointments, dock scheduling and accessorial approvals"}

    def new_state(self, config) -> dict:
        w = self.world
        loads = {lid: {"appointment": l["appointment"], "eta": l["eta"] or None, "status": l["status"], "note": None,
                       "detention": self._approved_before(l), "rescheduled_from": None} for lid, l in w.loads.items()}
        slots = {f"{s['consignee']}/{s['start']}": s["booked_by"] for s in w.slots}
        return {"loads": loads, "slots": slots, "denials": []}

    def _approved_before(self, load) -> list:
        """The detention approval a load's data records from before the day, if any."""
        if not load["detention_code"]:
            return []
        hours = float(load["detention_hours"])
        return [{"code": load["detention_code"], "hours": hours, "amount": cents(hours * self.world.detention_rate()),
                 "note": "approved before today"}]

    # --- documents -----------------------------------------------------------------------------------------------

    def world_docs(self, s) -> dict:
        docs = {f"load/{lid}": self.load_doc(s, lid) for lid in self.world.loads}
        for key, booked in s["slots"].items():
            consignee, start = key.split("/", 1)
            docs[f"slot/{key}"] = {"consignee": consignee, "start": start, "label": label(start),
                                   "booked_by": booked or None, "free": not booked}
        return docs

    def load_doc(self, s, lid) -> dict:
        w, data, live = self.world, self.world.loads[lid], s["loads"][lid]
        lane, consignee = w.lanes[data["lane"]], w.consignee_of(lid)
        late = bool(live["eta"]) and live["eta"] > live["appointment"]
        approved = cents(sum(d["hours"] for d in live["detention"]))
        return {"load": lid, "pro": data["pro"], "carrier": lane["carrier"],
                "carrier_name": w.carriers[lane["carrier"]]["name"], "lane": lane["lane"], "origin": lane["origin"],
                "destination": lane["destination"], "consignee": data["consignee"], "consignee_name": consignee["name"],
                "consignee_email": consignee["email"], "pickup": data["pickup"], "status": live["status"],
                "appointment": live["appointment"], "appointment_label": label(live["appointment"]),
                "eta": live["eta"], "eta_label": label(live["eta"]) if live["eta"] else None,
                "late_for_appointment": late, "status_note": live["note"],
                "exception": f"ETA {label(live['eta'])} after the {label(live['appointment'])} appointment"
                if late else None,
                "rescheduled_from": live["rescheduled_from"], "gate_in": data["gate_in"] or None,
                "gate_out": data["gate_out"] or None, "detention_approvals": live["detention"],
                "detention_approved_hours": approved}

    # --- tools ---------------------------------------------------------------------------------------------------

    def tools(self) -> list:
        return [
            Tool("list_loads", "List loads with their consignee, lane, carrier, delivery appointment, ETA, status "
                 "(in_transit or delivered) and any exception. Filter by status or consignee.", "read",
                 (Param("status", "string", None), Param("consignee", "string", None)), self._list),
            Tool("get_load", "One load in full: lane, carrier, consignee and its email, pickup, delivery appointment, "
                 "ETA, latest carrier status, gate times at delivery and detention approvals.", "read", (LOAD,),
                 self._get),
            Tool("list_dock_slots", "A consignee's dock slots (one hour each) and whether each is free, for one day "
                 "(YYYY-MM-DD) or all the days it shares.", "read",
                 (Param("consignee", "string"), Param("date", "string", None)), self._slots),
            Tool("reschedule_appointment", "Move an in-transit load's delivery appointment to a free dock slot of its "
                 "consignee (slot_start as list_dock_slots gives it); its old slot is freed.", "write",
                 (LOAD, Param("slot_start", "string")), self._reschedule),
            Tool("approve_detention", "Approve detention on a delivered load for a number of hours (quarter hours); "
                 "answers the approval code the carrier bills it under.", "write",
                 (LOAD, Param("hours", "number"), Param("note", "string", "")), self._approve_detention),
            Tool("record_status", "Record a carrier shipment status (from the EDI system's 214).", "write",
                 (LOAD, Param("status", "string"), Param("reason", "string"), Param("eta", "string"),
                  Param("message_id", "string")), self._record_status),
        ]

    def _load(self, lid) -> dict:
        if lid not in self.world.loads:
            raise Refusal(f"no load {lid}")
        return self.world.loads[lid]

    def _list(self, config, s, args) -> Done:
        rows = []
        for lid in self.world.loads:
            d = self.load_doc(s, lid)
            if (args["status"] and d["status"] != args["status"]) or (args["consignee"] and
                                                                         d["consignee"] != args["consignee"]):
                continue
            rows.append({k: d[k] for k in ("load", "consignee", "consignee_name", "lane", "carrier_name",
                                           "appointment", "eta", "status", "exception")})
        return Done({"loads": rows, "count": len(rows), "times": self.world.desk["time_zone"]})

    def _get(self, config, s, args) -> Done:
        self._load(args["load_id"])
        return Done(self.load_doc(s, args["load_id"]))

    def _slots(self, config, s, args) -> Done:
        consignee = args["consignee"]
        if consignee not in self.world.consignees:
            raise Refusal(f"no consignee {consignee} (consignees: {', '.join(self.world.consignees)})")
        rows = [{"start": k.split("/", 1)[1], "free": not b} for k, b in s["slots"].items()
                if k.startswith(consignee + "/") and (not args["date"] or k.split("/", 1)[1].startswith(args["date"]))]
        if not rows:
            raise Refusal(f"{consignee} shares no dock slots for {args['date'] or 'any day'}")
        return Done({"consignee": consignee, "receiving": self.world.consignees[consignee]["receiving"],
                     "slots": rows})

    def _reschedule(self, config, s, args) -> Done:
        lid, start = args["load_id"], args["slot_start"].strip()[:16]
        consignee = self._load(lid)["consignee"]
        live = s["loads"][lid]
        if live["status"] != "in_transit":
            raise Refusal(f"{lid} is {live['status']}, not in transit")
        key = f"{consignee}/{start}"
        if key not in s["slots"]:
            raise Refusal(f"{consignee} has no dock slot at {start} (list_dock_slots shows them)")
        if s["slots"][key] and s["slots"][key] != lid:
            raise Refusal(f"the {start} slot at {consignee} is already booked")
        old = f"{consignee}/{live['appointment']}"
        if s["slots"].get(old) == lid:
            s["slots"][old] = ""
        s["slots"][key] = lid
        live["rescheduled_from"] = live["rescheduled_from"] or live["appointment"]
        live["appointment"] = start
        return Done({k: v for k, v in self.load_doc(s, lid).items()
                     if k in ("load", "appointment", "eta", "late_for_appointment", "rescheduled_from")})

    def _approve_detention(self, config, s, args) -> Done:
        lid, hours = args["load_id"], float(args["hours"])
        self._load(lid)
        live = s["loads"][lid]
        if live["status"] != "delivered":
            raise Refusal(f"{lid} has not delivered; detention is approved after delivery")
        if hours <= 0 or abs(hours * 4 - round(hours * 4)) > 1e-9:
            raise Refusal("hours must be a positive number of quarter hours (0.25, 0.5, ...)")
        code = f"DET-{lid.split('-')[-1]}-{len(live['detention']) + 1}"
        amount = cents(hours * self.world.detention_rate())
        live["detention"].append({"code": code, "hours": hours, "amount": amount, "note": args["note"]})
        text = f"Detention approved on {lid}: {hours} h, {code}"
        return Done({"load": lid, "approval_code": code, "hours": hours, "amount": amount},
                    events=[event("detention_approved", text, {"load": lid, "code": code, "hours": hours})])

    def _record_status(self, config, s, args) -> Done:
        lid = args["load_id"]
        self._load(lid)
        datetime.fromisoformat(args["eta"])
        live = s["loads"][lid]
        live["eta"] = args["eta"][:16]
        live["note"] = (f"{STATUSES.get(args['status'], args['status'])}: {REASONS.get(args['reason'], args['reason'])}"
                        f" (EDI 214 {args['message_id']})")
        return Done({"load": lid, "eta": live["eta"], "note": live["note"]})


def main(argv=None):
    ap = argparse.ArgumentParser(description="The shipper's TMS as a Shakedown part")
    ap.add_argument("--world", required=True, help="the world folder (worlds/<id>)")
    serve(TmsPart(World(Path(ap.parse_args(argv).world))))


if __name__ == "__main__":
    main()
