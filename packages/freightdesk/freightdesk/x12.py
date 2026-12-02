"""EDI messages as the carriers send them: X12 004010 text for a 214 (shipment status) and a 210 (freight invoice),
rendered from the parsed form in the world's data, so the raw segments and the parsed fields always agree."""
from datetime import datetime

from .world import World

RECEIVER = "CORVANE"
# X12 code lists: a 210's special charge code and rate basis per charge, and a 214's status and reason codes.
CHARGE_CODES = {"linehaul": ("400", "FR"), "fuel": ("FUE", "PM"), "detention": ("DTV", "PH")}
STATUSES = {"X6": "En route to delivery location", "SD": "Shipment delayed", "AG": "Estimated delivery",
            "X1": "Arrived at delivery location", "D1": "Completed unloading"}
REASONS = {"NS": "Normal status", "AI": "Mechanical breakdown", "AO": "Weather related"}


def _d(local: str) -> str:
    return datetime.fromisoformat(local).strftime("%Y%m%d")


def _t(local: str) -> str:
    return datetime.fromisoformat(local).strftime("%H%M")


def _n2(amount: float) -> str:
    """An X12 N2 amount: implied two decimals."""
    return str(int(round(amount * 100)))


def _envelope(sender: str, group: str, control: int, sent: str, body: list) -> str:
    st = [f"ST*{body[0]}*{control:04d}", *body[1:]]
    segments = [
        f"ISA*00*{' ' * 10}*00*{' ' * 10}*02*{sender:<15}*ZZ*{RECEIVER:<15}*{_d(sent)[2:]}*{_t(sent)}*U*00401*"
        f"{control:09d}*0*P*>",
        f"GS*{group}*{sender}*{RECEIVER}*{_d(sent)}*{_t(sent)}*{control}*X*004010",
        *st,
        f"SE*{len(st) + 1}*{control:04d}",
        f"GE*1*{control}",
        f"IEA*1*{control:09d}",
    ]
    return "~\n".join(segments) + "~"


def status_214(world: World, m: dict, control: int) -> str:
    load = world.loads[m["load"]]
    city, state = (s.strip() for s in m["location"].split(","))
    body = ["214", f"B10*{load['pro']}*{m['load']}*{m['carrier']}", f"L11*{m['load']}*BM",
            f"N1*ST*{world.consignees[load['consignee']]['name'].upper()}", "LX*1",
            f"AT7*{m['status']}*{m['reason']}***{_d(m['status_at'])}*{_t(m['status_at'])}*CT",
            f"MS1*{city.upper()}*{state}*US", f"AT7*AG*NS***{_d(m['eta'])}*{_t(m['eta'])}*CT"]
    return _envelope(m["carrier"], "QM", control, m["status_at"], body)


def invoice_210(world: World, invoice_id: str, control: int) -> str:
    inv = world.invoices[invoice_id]
    load = world.loads[inv["load"]]
    lines = world.billed_lines(invoice_id)
    total = sum(line["amount"] for line in lines)
    billed_on = inv["billed_on"] + "T00:00"
    delivered = load["gate_out"] or load["appointment"]
    body = ["210", f"B3**{invoice_id}*{load['pro']}*PP**{_d(billed_on)}*{_n2(total)}**{_d(delivered)}*035*"
                   f"{inv['carrier']}*{_d(load['pickup'])}",
            f"N9*BM*{inv['load']}"]
    body += [f"N9*ZZ*{line['approval_code']}" for line in lines if line.get("approval_code")]
    body += [f"G62*86*{_d(load['pickup'])}", f"N1*SH*{world.desk['company'].upper()}",
             f"N1*CN*{world.consignees[load['consignee']]['name'].upper()}", "LX*1", "L5*1*GENERAL MERCHANDISE"]
    for n, line in enumerate(lines, start=1):
        code, basis = CHARGE_CODES[line["charge"]]
        rate = line.get("per_mile", line.get("rate", line["amount"]))
        body.append(f"L1*{n}*{rate}*{basis}*{_n2(line['amount'])}****{code}")
    body.append(f"L3*****{_n2(total)}")
    return _envelope(inv["carrier"], "IM", control, billed_on, body)
