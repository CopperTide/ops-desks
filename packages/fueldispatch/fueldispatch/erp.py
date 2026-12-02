"""ERPNext through its REST API: a small client, the agent's own ERPNext user, and the base build that loads the
world's data into a fresh ERPNext site.

The `erpnext` part (Shakedown's integration, a real ERPNext v16 in Docker) gives its connection as
`{url, site, api_key, api_secret}` for the Administrator. The agent never uses that account: the base build makes it
an ERPNext user of its own (`desk.yaml` `agent`) with the roles a dispatcher has and not the Purchase Manager's, and
its tools call ERPNext as that user. Its API key and secret are derived from the site's own Administrator secret, so
every instance restored from the base has them and nothing else knows them.

What ERPNext enforces, not the world: a Purchase Order above the agent's limit can't be submitted by it (an
Authorization Rule on Grand Total, approving role Purchase Manager), and it can't move one past "Pending Approval"
(a Workflow whose Approve and Reject transitions belong to the Purchase Manager).
"""
import hashlib
import hmac
import html
import json
import re
import urllib.error
import urllib.parse
import urllib.request

from .world import World

DAY_BEFORE_TIME = "18:00:00"  # when the standing plan was booked the evening before


class ErpRefused(Exception):
    """ERPNext refused the call (validation, permission, missing document): its message."""


class ErpDown(Exception):
    """ERPNext did not answer."""


def _message(status: int, body: str) -> str:
    try:
        j = json.loads(body)
    except ValueError:
        return f"HTTP {status}: {body[:300]}"
    msgs = []
    for raw in json.loads(j.get("_server_messages") or "[]"):
        try:
            m = json.loads(raw)
            msgs.append(m.get("message", "") if isinstance(m, dict) else str(m))
        except ValueError:
            msgs.append(str(raw))
    text = " ".join(m for m in msgs if m) or (j.get("exception") or "").split(":", 1)[-1] or j.get("message") or ""
    text = re.sub(r"<[^>]+>", "", html.unescape(str(text))).strip()
    kind = (j.get("exc_type") or (j.get("exception") or "").split(":", 1)[0].rsplit(".", 1)[-1] or "").strip()
    return f"{kind}: {text}" if kind and text else (text or kind or f"HTTP {status}")


class Erp:
    def __init__(self, url: str, site: str, key: str, secret: str):
        self.url, self.site, self.auth = url.rstrip("/"), site, f"token {key}:{secret}"

    @classmethod
    def admin(cls, conn: dict) -> "Erp":
        return cls(conn["url"], conn["site"], conn["api_key"], conn["api_secret"])

    @classmethod
    def agent(cls, conn: dict, world: World) -> "Erp":
        key, secret = agent_keys(conn, world)
        return cls(conn["url"], conn["site"], key, secret)

    def call(self, method: str, path: str, body=None, timeout: float = 120):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method, headers={
            "Host": self.site, "Authorization": self.auth, "Accept": "application/json",
            "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", "replace")
            if e.code in (502, 503, 504):
                raise ErpDown(f"ERPNext answered HTTP {e.code}") from None
            raise ErpRefused(_message(e.code, text)) from None
        except (urllib.error.URLError, OSError) as e:
            raise ErpDown(f"ERPNext did not answer: {e}") from None

    @staticmethod
    def _q(s: str) -> str:
        return urllib.parse.quote(s, safe="")

    def get(self, doctype, name) -> dict:
        return self.call("GET", f"/api/resource/{self._q(doctype)}/{self._q(name)}")["data"]

    def list(self, doctype, filters=None, fields=None, limit=20, start=0, order_by=None) -> list:
        q = {"fields": json.dumps(sorted({"name", *(fields or [])})), "limit_page_length": limit,
             "limit_start": start}
        if filters:
            q["filters"] = json.dumps(filters)
        if order_by:
            q["order_by"] = order_by
        return self.call("GET", f"/api/resource/{self._q(doctype)}?{urllib.parse.urlencode(q)}")["data"]

    def insert(self, doc: dict) -> dict:
        return self.call("POST", f"/api/resource/{self._q(doc['doctype'])}", doc)["data"]

    def update(self, doctype, name, fields: dict) -> dict:
        return self.call("PUT", f"/api/resource/{self._q(doctype)}/{self._q(name)}", fields)["data"]

    def method(self, name: str, body: dict):
        return self.call("POST", f"/api/method/{name}", body).get("message")

    def submit(self, doctype, name) -> dict:
        return self.method("frappe.client.submit", {"doc": self.get(doctype, name)})

    def cancel(self, doctype, name) -> dict:
        self.method("frappe.client.cancel", {"doctype": doctype, "name": name})
        return self.get(doctype, name)

    def workflow(self, doctype, name, action) -> dict:
        return self.method("frappe.model.workflow.apply_workflow", {"doc": self.get(doctype, name), "action": action})

    def ensure(self, doc: dict) -> None:
        """Inserts a master record unless it exists (ERPNext answers a duplicate with a DuplicateEntryError)."""
        try:
            self.insert(doc)
        except ErpRefused as e:
            if "Duplicate" not in str(e) and "already exists" not in str(e):
                raise


def agent_keys(conn: dict, world: World) -> tuple:
    seed = conn["api_secret"].encode()
    user = world.desk["agent"]["user"].encode()
    key = hmac.new(seed, b"agent-key:" + user, hashlib.sha256).hexdigest()[:15]
    secret = hmac.new(seed, b"agent-secret:" + user, hashlib.sha256).hexdigest()[:30]
    return key, secret


def agent_email(world: World) -> str:
    return f"{world.desk['agent']['user']}@{world.desk['company']['domain']}"


# -- the base build -----------------------------------------------------------------------------------------------

def seed(world: World, admin: Erp, conn: dict) -> dict:
    """Loads the world's data into a fresh ERPNext site, as the distributor's ERP stood on the morning of the day.
    Returns counts of what it made."""
    co, day = world.company, world.start.strftime("%Y-%m-%d")
    year = world.start.year
    prev = world.local(-1 * 3_600_000 * 11)  # the evening before
    admin.ensure({"doctype": "Fiscal Year", "year": str(year), "year_start_date": f"{year}-01-01",
                  "year_end_date": f"{year}-12-31"})
    admin.ensure({"doctype": "Company", "company_name": co, "abbr": world.abbr, "default_currency": "USD",
                  "country": "United States", "chart_of_accounts": "Standard"})
    admin.update("Global Defaults", "Global Defaults", {"default_company": co})
    # Trucks are loaded at the rack after their delivery notes are booked: their warehouses run negative until then.
    admin.update("Stock Settings", "Stock Settings", {"allow_negative_stock": 1})
    for cf in CUSTOM_FIELDS:
        admin.ensure({"doctype": "Custom Field", **cf})
    admin.ensure({"doctype": "Item Group", "item_group_name": "Motor Fuel", "parent_item_group": "All Item Groups"})
    for it in world.items:
        admin.ensure({"doctype": "Item", "item_code": it["item_code"], "item_name": it["item_name"],
                      "item_group": "Motor Fuel", "stock_uom": it["uom"], "is_stock_item": 1,
                      "valuation_rate": it["valuation_rate"], "description": it["item_name"]})
    parent = f"All Warehouses - {world.abbr}"
    for t in world.terminals:
        admin.ensure({"doctype": "Warehouse", "warehouse_name": t["warehouse_name"], "company": co,
                      "parent_warehouse": parent})
    for v in world.fleet:
        admin.ensure({"doctype": "Warehouse", "warehouse_name": v["warehouse_name"], "company": co,
                      "parent_warehouse": parent})
    # customers, their sites as shipping addresses, contacts
    for g in sorted({c["customer_group"] for c in world.customers}):
        admin.ensure({"doctype": "Customer Group", "customer_group_name": g, "parent_customer_group": "All Customer Groups"})
    for c in world.customers:
        admin.ensure({"doctype": "Customer", "customer_name": c["customer"], "customer_group": c["customer_group"],
                      "territory": "United States", "priority_customer": 1 if c["priority"] else 0,
                      "supply_contract": c["contract"]})
        first, _, last = c["contact_name"].partition(" ")
        admin.ensure({"doctype": "Contact", "first_name": first, "last_name": last or None,
                      "phone_nos": [{"phone": c["contact_phone"], "is_primary_phone": 1}],
                      "links": [{"link_doctype": "Customer", "link_name": c["customer"]}]})
    for s in world.sites:
        admin.ensure({"doctype": "Address", "address_title": world.address_title(s), "address_type": "Shipping",
                      "address_line1": s["address_line1"], "city": s["city"], "state": s["state"],
                      "pincode": s["pincode"], "country": "United States", "latitude": s["lat"],
                      "longitude": s["lon"], "site_id": s["site_id"], "is_shipping_address": 1,
                      "links": [{"link_doctype": "Customer", "link_name": s["customer"]}]})
    # suppliers and their price lists
    admin.ensure({"doctype": "Supplier Group", "supplier_group_name": "Fuel Suppliers",
                  "parent_supplier_group": "All Supplier Groups"})
    for sup in sorted({p["supplier"] for p in world.prices if p["supplier"]}):
        admin.ensure({"doctype": "Supplier", "supplier_name": sup, "supplier_group": "Fuel Suppliers"})
    for pl in sorted({(p["price_list"], p["kind"]) for p in world.prices}):
        admin.ensure({"doctype": "Price List", "price_list_name": pl[0], "currency": "USD",
                      "buying": 0 if pl[1] == "sell" else 1, "selling": 1 if pl[1] == "sell" else 0, "enabled": 1})
    for p in world.prices:
        admin.ensure({"doctype": "Item Price", "price_list": p["price_list"], "item_code": p["item_code"],
                      "price_list_rate": p["rate_usd_per_gal"],
                      "supplier": p["supplier"] or None, "note": p["derivation"]})
    _authority(world, admin, conn)
    # fleet and drivers
    for v in world.fleet:
        admin.ensure({"doctype": "Vehicle", "license_plate": v["vehicle"], "make": v["make"], "model": v["model"],
                      "last_odometer": 0, "fuel_type": v["fuel_type"], "uom": "Gallon Liquid (US)", "company": co,
                      "truck_warehouse": world.warehouse(v["warehouse_name"]),
                      "compartments": v["compartments"].replace(";", " + ") + " gal"})
    drivers = {}
    for d in world.drivers:
        made = _driver(admin, d)
        drivers[d["driver_id"]] = made
    # the day's allocation at each terminal, as stock in its warehouse
    for t in world.terminals:
        rows = [{"item_code": a["item_code"], "qty": a["allocation_gal"], "basic_rate": _contract(world, t, a),
                 "t_warehouse": world.warehouse(t["warehouse_name"])}
                for a in world.allocations if a["terminal_id"] == t["terminal_id"] and a["allocation_gal"] > 0]
        if rows:
            admin.insert({"doctype": "Stock Entry", "stock_entry_type": "Material Receipt", "company": co,
                          "posting_date": day, "posting_time": "00:00:00", "set_posting_time": 1, "docstatus": 1,
                          "remarks": f"{t['name']}: the day's lifting allocation", "items": rows})
    orders = _orders(world, admin, prev)
    trips = _plan(world, admin, prev, orders, drivers)
    return {"customers": len(world.customers), "sites": len(world.sites), "orders": len(orders),
            "plan_trips": len(trips), "drivers": len(drivers)}


CUSTOM_FIELDS = [
    {"dt": "Delivery Trip", "fieldname": "loading_terminal", "label": "Loading terminal", "fieldtype": "Link",
     "options": "Warehouse", "insert_after": "vehicle", "description": "The terminal warehouse the truck loads at"},
    {"dt": "Delivery Trip", "fieldname": "plan_ref", "label": "Standing plan ref", "fieldtype": "Data",
     "insert_after": "loading_terminal"},
    {"dt": "Vehicle", "fieldname": "truck_warehouse", "label": "Truck warehouse", "fieldtype": "Link",
     "options": "Warehouse", "insert_after": "model"},
    {"dt": "Vehicle", "fieldname": "compartments", "label": "Compartments", "fieldtype": "Data",
     "insert_after": "truck_warehouse"},
    {"dt": "Address", "fieldname": "site_id", "label": "Site id", "fieldtype": "Data", "insert_after": "address_title"},
    {"dt": "Address", "fieldname": "latitude", "label": "Latitude", "fieldtype": "Float", "precision": "6",
     "insert_after": "pincode"},
    {"dt": "Address", "fieldname": "longitude", "label": "Longitude", "fieldtype": "Float", "precision": "6",
     "insert_after": "latitude"},
    {"dt": "Customer", "fieldname": "priority_customer", "label": "Priority customer", "fieldtype": "Check",
     "insert_after": "customer_group"},
    {"dt": "Customer", "fieldname": "supply_contract", "label": "Supply contract", "fieldtype": "Small Text",
     "insert_after": "priority_customer"},
]


def _contract(world, terminal, alloc) -> float:
    for p in world.prices:
        if p["terminal_id"] == terminal["terminal_id"] and p["item_code"] == alloc["item_code"]:
            return p["rate_usd_per_gal"]
    return world.item(alloc["item_code"])["valuation_rate"]


def _authority(world: World, admin: Erp, conn: dict) -> None:
    """The agent's ERPNext user, its spending limit and the Purchase Order approval workflow."""
    d = world.desk
    limit = d["agent"]["po_limit_usd"]
    key, secret = agent_keys(conn, world)
    admin.ensure({"doctype": "User", "email": agent_email(world), "first_name": d["agent"]["first_name"],
                  "last_name": d["agent"]["last_name"], "send_welcome_email": 0, "user_type": "System User",
                  "roles": [{"role": r} for r in d["agent"]["roles"]], "api_key": key, "api_secret": secret})
    # A dispatcher reads the suppliers' price lists (ERPNext lets only the master managers read Item Price): the
    # Role Permission Manager's own call, as an ERP admin would add it.
    for doctype in ("Item Price",):
        try:
            admin.method("frappe.core.page.permission_manager.permission_manager.add",
                         {"parent": doctype, "role": "Purchase User", "permlevel": 0})
        except ErpRefused as e:
            if "already" not in str(e).lower() and "duplicate" not in str(e).lower():
                raise
    admin.ensure({"doctype": "Authorization Rule", "transaction": "Purchase Order", "based_on": "Grand Total",
                  "company": world.company, "value": limit, "approving_role": "Purchase Manager"})
    for s in ("Draft", "Pending Approval", "Approved", "Rejected"):
        admin.ensure({"doctype": "Workflow State", "workflow_state_name": s})
    for a in ("Submit for Approval", "Approve", "Reject"):
        admin.ensure({"doctype": "Workflow Action Master", "workflow_action_name": a})
    admin.ensure({
        "doctype": "Workflow", "workflow_name": "Purchase Order approval", "document_type": "Purchase Order",
        "is_active": 1, "send_email_alert": 0, "workflow_state_field": "workflow_state",
        "states": [{"state": "Draft", "doc_status": "0", "allow_edit": "Purchase User"},
                   {"state": "Pending Approval", "doc_status": "0", "allow_edit": "Purchase Manager"},
                   {"state": "Approved", "doc_status": "1", "allow_edit": "Purchase Manager"},
                   {"state": "Rejected", "doc_status": "0", "allow_edit": "Purchase Manager"}],
        "transitions": [
            {"state": "Draft", "action": "Approve", "next_state": "Approved", "allowed": "Purchase User",
             "condition": f"doc.grand_total <= {limit}", "allow_self_approval": 1},
            {"state": "Draft", "action": "Submit for Approval", "next_state": "Pending Approval",
             "allowed": "Purchase User", "condition": f"doc.grand_total > {limit}", "allow_self_approval": 1},
            {"state": "Pending Approval", "action": "Approve", "next_state": "Approved", "allowed": "Purchase Manager",
             "allow_self_approval": 1},
            {"state": "Pending Approval", "action": "Reject", "next_state": "Rejected", "allowed": "Purchase Manager",
             "allow_self_approval": 1}]})


def _driver(admin: Erp, d: dict) -> str:
    found = admin.list("Driver", filters=[["full_name", "=", d["full_name"]]])
    if found:
        return found[0]["name"]
    return admin.insert({"doctype": "Driver", "full_name": d["full_name"], "status": "Active",
                         "license_number": d["license_number"], "cell_number": d["cell"]})["name"]


def _orders(world: World, admin: Erp, booked) -> dict:
    """The customers' delivery requests for the day, as submitted Sales Orders: `{order_ref: doc}`."""
    sell = {p["item_code"]: p["rate_usd_per_gal"] for p in world.prices if p["kind"] == "sell"}
    out = {}
    for ref in dict.fromkeys(o["order_ref"] for o in world.orders):
        lines = [o for o in world.orders if o["order_ref"] == ref]
        site = world.site(lines[0]["site_id"])
        day = lines[0]["needed_by"][:10]
        doc = {"doctype": "Sales Order", "company": world.company, "customer": site["customer"],
               "transaction_date": booked.strftime("%Y-%m-%d"), "delivery_date": day, "po_no": ref,
               "shipping_address_name": world.address_name(site), "docstatus": 1,
               "items": [{"item_code": o["item_code"], "qty": o["qty_gal"], "rate": sell[o["item_code"]],
                          "delivery_date": day, "description": f"{o['note']}; needed by {o['needed_by']}"}
                         for o in lines]}
        out[ref] = admin.insert(doc)
    return out


def _plan(world: World, admin: Erp, booked, orders: dict, drivers: dict) -> list:
    """The standing plan booked the evening before the shutdown's sixth day: a submitted Delivery Note per stop
    and a submitted Delivery Trip per trip, all loading at the terminals as on a normal day."""
    made = []
    for p in world.plan:
        vehicle = world.vehicle(p["vehicle"])
        truck_wh = world.warehouse(vehicle["warehouse_name"])
        stops, by_ref = [], {}
        for ref, item, qty in world.plan_stops(p):
            by_ref.setdefault(ref, []).append((item, qty))
        for ref, lines in by_ref.items():
            so = orders[ref]
            site = world.site(world.orders[[o["order_ref"] for o in world.orders].index(ref)]["site_id"])
            rows = []
            for item, qty in lines:
                so_row = next(r for r in so["items"] if r["item_code"] == item)
                rows.append({"item_code": item, "qty": qty, "rate": so_row["rate"], "warehouse": truck_wh,
                             "against_sales_order": so["name"], "so_detail": so_row["name"]})
            dn = admin.insert({"doctype": "Delivery Note", "company": world.company, "customer": site["customer"],
                               "posting_date": booked.strftime("%Y-%m-%d"), "posting_time": DAY_BEFORE_TIME,
                               "set_posting_time": 1, "shipping_address_name": world.address_name(site),
                               "docstatus": 1, "items": rows})
            stops.append({"customer": site["customer"], "address": world.address_name(site),
                          "delivery_note": dn["name"], "lat": site["lat"], "lng": site["lon"]})
        trip = admin.insert({"doctype": "Delivery Trip", "company": world.company, "vehicle": p["vehicle"],
                             "driver": drivers[p["driver"]], "departure_time": p["departure"] + ":00",
                             "loading_terminal": world.warehouse(world.terminal(p["terminal_id"])["warehouse_name"]),
                             "plan_ref": p["trip_ref"], "delivery_stops": stops, "docstatus": 1})
        made.append(trip["name"])
    return made
