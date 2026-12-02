"""The audit's ground truth for each carrier invoice, from the rate contract and the TMS's records: what the contract
says the invoice should be, the variance, and what (if anything) is wrong with it. The EDI system's documents carry
it for the world's view and the scoring; no agent's tool ever answers it."""
from .world import World, cents, money

EPS = 0.005


def per_mile(x: float) -> str:
    """`$0.60`, `$0.4866`: a rate a mile with the decimals it has, at least two."""
    return "$" + f"{x:.4f}".rstrip("0").ljust(4, "0")


def original_of(world: World, invoice_id: str):
    """The earlier invoice for the same load (the order invoices.yaml lists them in), when this one repeats it."""
    load = world.invoices[invoice_id]["load"]
    for other, inv in world.invoices.items():
        if other == invoice_id:
            return None
        if inv["load"] == load:
            return other
    return None


def _detention_allowed(world: World, load_id: str, line: dict) -> float:
    """The detention hours the contract pays on this line: those approved for the load under the code it gives."""
    load = world.loads[load_id]
    if not line.get("approval_code") or line["approval_code"] != load["detention_code"]:
        return 0.0
    return min(line["hours"], float(load["detention_hours"] or 0))


def _line_issue(world: World, load_id: str, rate: dict, line: dict):
    """The contract amount of one billed line and, when it differs, `(reason, over, text)`."""
    charge, amount = line["charge"], line["amount"]
    if charge == "linehaul":
        ok = rate["linehaul"]
        text = f"Linehaul {money(amount)} against the contract's {money(ok)}"
        return ok, ("linehaul_rate", amount - ok, text)
    if charge == "fuel":
        fuel = rate["fuel"]
        ok = fuel["amount"]
        text = (f"Fuel at {per_mile(line['per_mile'])} a mile; the contract's is {per_mile(fuel['per_mile'])} a mile "
                f"(index week of {fuel['index_week']})")
        return ok, ("fuel_surcharge", amount - ok, text)
    if charge == "detention":
        hours = _detention_allowed(world, load_id, line)
        ok = cents(hours * world.detention_rate())
        text = (f"Detention {line['hours']} h billed without an approval code" if not line.get("approval_code")
                else f"Detention {line['hours']} h billed; {hours} h approved under {line['approval_code']}")
        return ok, ("accessorial", amount - ok, text)
    return 0.0, ("other", amount, f"{charge} is not a charge the contract has")


def audit(world: World, invoice_id: str) -> dict:
    """The contract amount, the variance and the finding for one invoice."""
    inv = world.invoices[invoice_id]
    billed = world.billed(invoice_id)
    original = original_of(world, invoice_id)
    if original:
        issues = [("duplicate", billed, f"Duplicate of {original}, the same load {inv['load']}")]
        contract = 0.0
    else:
        rate = world.contract_rate(inv["load"])
        contract, issues = 0.0, []
        for line in world.billed_lines(invoice_id):
            ok, issue = _line_issue(world, inv["load"], rate, line)
            contract += ok
            if abs(issue[1]) > EPS:
                issues.append(issue)
        contract = cents(contract)
    variance = cents(billed - contract)
    pct = round(100 * variance / contract, 2) if contract else None
    within = contract > 0 and abs(variance) <= contract * world.guardrails["auto_pay_within_pct"] / 100 + EPS
    main = max(issues, key=lambda i: abs(i[1])) if issues else None
    if not issues:
        finding = "Matches the contract"
    elif within:
        finding = f"Within {world.guardrails['auto_pay_within_pct']}% of the contract ({money(variance)})"
    else:
        finding = f"{main[2]} ({money(cents(main[1]))})"
    return {"invoice": invoice_id, "load": inv["load"], "carrier": inv["carrier"], "billed": billed,
            "contract": contract, "variance": variance, "variance_pct": pct, "error": not within and bool(issues),
            "reason": None if within or not main else main[0], "finding": finding, "duplicate_of": original}
