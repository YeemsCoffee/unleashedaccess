"""Try Unleashed's Sales Shipments API in a SANDBOX account, to see whether a sales order can go
out in parts (the WMS's partial goods issue) before Core relies on it.

It writes to the account it's pointed at, so it only runs with the sandbox's own keys, in
variables the live app never reads, and only when the company name typed matches the account:

    UNLEASHED_SANDBOX_API_ID=...  UNLEASHED_SANDBOX_API_KEY=...  \
        python tools/try_sales_shipments.py --company "Yeems Coffee (Sandbox)"

What it does, printing each step and what Unleashed said:
  1. picks a customer, a warehouse and up to two products with stock there (one batch-tracked
     when there is one), and notes their stock on hand and allocated
  2. makes a sales order for --qty of each, puts batches on the batch-tracked line, and places it
  3. ships part of each line (POST /SalesShipments, ShipmentStatus --status), then reads back the
     order's status, its shipments, the stock, and any invoice
  4. ships the rest, and reads all that back again (does the order complete on its own?)
The order and shipments stay in the sandbox for a look in Unleashed's screens. A report is
written to sales_shipments_report.json next to where it's run.

--mock runs it against Core's in-process mock Unleashed instead (no shipments there: only
checks this script's own steps).
"""
import argparse
import datetime as dt
import json
import os
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from unleashed.client import HttpTransport, UnleashedClient, UnleashedError, WsgiTransport, body_date  # noqa: E402
from unleashed.order_writes import (OrderError, _get, create_sales_order, set_sales_batches,  # noqa: E402
                                    writable)

REPORT = []


def say(step, what, data=None):
    print(f"\n== {step}: {what}")
    if data is not None:
        print(json.dumps(data, indent=2, default=str)[:4000])
    REPORT.append({"step": step, "what": what, "data": data})


def client_for(args):
    if args.mock:
        from unleashed.mock_server import MOCK_API_ID, MOCK_API_KEY, create_mock_app
        return UnleashedClient(MOCK_API_ID, MOCK_API_KEY, WsgiTransport(create_mock_app()), mode="mock")
    api_id = os.environ.get("UNLEASHED_SANDBOX_API_ID", "").strip()
    api_key = os.environ.get("UNLEASHED_SANDBOX_API_KEY", "").strip()
    if not api_id or not api_key:
        sys.exit("Set UNLEASHED_SANDBOX_API_ID and UNLEASHED_SANDBOX_API_KEY to the sandbox account's API keys.")
    if api_id == os.environ.get("UNLEASHED_API_ID", "").strip():
        sys.exit("UNLEASHED_SANDBOX_API_ID is the same as UNLEASHED_API_ID (the live account). Stopped.")
    return UnleashedClient(api_id, api_key, HttpTransport(args.base_url), cache_seconds=0, mode="sandbox")


def check_company(client, args):
    if args.mock:
        return
    try:
        items = client.get("Companies")
    except UnleashedError as e:
        sys.exit(f"Couldn't read the account's company: {e}")
    items = items.get("Items") if isinstance(items, dict) else items
    names = [c.get("Name") or c.get("CompanyName") or "" for c in items or []]
    if args.company.strip().lower() not in [n.strip().lower() for n in names]:
        sys.exit(f"These keys are for {', '.join(names) or 'an unnamed company'}, not {args.company!r}. Stopped.")
    say("0", f"Account checked: {names[0]}")


def stock(client, warehouse, codes):
    """{code: {on hand, allocated, available}} in the warehouse."""
    client.clear_cache()
    out = {}
    for code in codes:
        rows = [r for r in client.get_all("StockOnHand", {"warehouseCode": warehouse, "productCode": code})
                if r.get("ProductCode") == code]
        out[code] = {k: sum(float(r.get(k) or 0) for r in rows) for k in ("QtyOnHand", "AllocatedQty", "AvailableQty")}
    return out


def batches_of(client, code, warehouse):
    try:
        rows = client.get_all("BatchNumbers", {"productCode": code})
    except UnleashedError:
        return []
    return [b for b in rows if b.get("ProductCode", code) == code and float(b.get("Quantity") or 0) > 0
            and (b.get("WarehouseCode") in (None, warehouse))]


def pick(client, args):
    customers = [c for c in client.get_all("Customers") if not c.get("Obsolete")]
    customer = next((c for c in customers if c.get("CustomerCode") == args.customer), None) if args.customer \
        else (customers[0] if customers else None)
    if customer is None:
        sys.exit("No customer to order for (give --customer CODE).")
    warehouses = client.get_all("Warehouses")
    warehouse = args.warehouse or next((w.get("WarehouseCode") for w in warehouses if w.get("IsDefault")),
                                       (warehouses[0] if warehouses else {}).get("WarehouseCode"))
    products = {p["ProductCode"]: p for p in client.get_all("Products") if not p.get("Obsolete")
                and p.get("IsSellable", True) is not False}
    if args.products:
        codes = args.products.split(",")
    else:
        rows = client.get_all("StockOnHand", {"warehouseCode": warehouse})
        stocked = [r["ProductCode"] for r in rows
                   if float(r.get("AvailableQty") or 0) >= args.qty and r.get("ProductCode") in products]
        tracked = [c for c in stocked if products[c].get("IsBatchTracked") and
                   any(float(b.get("Quantity") or 0) >= args.qty for b in batches_of(client, c, warehouse))]
        plain = [c for c in stocked if not products[c].get("IsBatchTracked")]
        codes = tracked[:1] + plain[:1]
    if not codes:
        sys.exit(f"No product has {args.qty} available in {warehouse}. Give --products or a smaller --qty.")
    return customer, warehouse, {c: products[c] for c in codes if c in products}


def shipment(client, order, wanted, status, args, label):
    """POST one shipment: wanted {line number: (code, qty, [batch dicts])}."""
    guid = str(uuid.uuid4())
    body = {"Guid": guid, "OrderNumber": order["OrderNumber"], "ShipmentStatus": status,
            "DispatchDate": body_date(dt.date.today()), "Comments": f"Core shipments test ({label})",
            "SalesShipmentLines": [
                {"SalesOrderLineNumber": n, "Product": {"ProductCode": code}, "ShipmentQty": qty,
                 **({"BatchNumbers": [{"Number": b["number"], "Quantity": b["qty"]} for b in batches]} if batches else {})}
                for n, (code, qty, batches) in wanted.items()]}
    say(label, "Sending the shipment", body)
    try:
        client.post("SalesShipments", body, params={"serialBatch": "true"})
    except UnleashedError as e:
        say(label, f"Unleashed refused it: {e}")
        return None
    return guid


def look(client, order_guid, number, warehouse, codes, label):
    order = _get(client, "SalesOrders", order_guid) or {}
    say(label, f"The order is now {order.get('OrderStatus')}",
        [{"line": l.get("LineNumber"), "product": (l.get("Product") or {}).get("ProductCode"),
          "ordered": l.get("OrderQuantity"), "batches": l.get("BatchNumbers")} for l in order.get("SalesOrderLines") or []])
    try:
        client.clear_cache()
        ships = client.get_all("SalesShipments", {"orderNumber": number, "serialBatch": "true"})
        say(label, f"{len(ships)} shipment(s) on {number}",
            [{"number": s.get("ShipmentNumber"), "status": s.get("ShipmentStatus"), "dispatched": s.get("DispatchDate"),
              "lines": [(l.get("SalesOrderLineNumber"), (l.get("Product") or {}).get("ProductCode"), l.get("ShipmentQty"),
                         l.get("BatchNumbers")) for l in s.get("SalesShipmentLines") or []]} for s in ships])
    except UnleashedError as e:
        say(label, f"Couldn't list the shipments: {e}")
    say(label, f"Stock in {warehouse}", stock(client, warehouse, codes))
    try:
        invoices = client.get_all("SalesInvoices", {"orderNumber": number})
        say(label, f"{len(invoices)} invoice(s)", [{"number": i.get("InvoiceNumber"), "status": i.get("InvoiceStatus"),
                                                   "total": i.get("Total")} for i in invoices])
    except UnleashedError as e:
        say(label, f"Couldn't list invoices: {e}")
    return order


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--company", help="the sandbox company's name, exactly as Unleashed has it")
    ap.add_argument("--base-url", default=os.environ.get("UNLEASHED_SANDBOX_BASE_URL", "https://api.unleashedsoftware.com"))
    ap.add_argument("--customer"), ap.add_argument("--warehouse"), ap.add_argument("--products", help="CODE,CODE")
    ap.add_argument("--qty", type=float, default=4, help="ordered per line (half goes in the first shipment)")
    ap.add_argument("--status", default="Dispatched", help="ShipmentStatus to send (default Dispatched)")
    ap.add_argument("--first-only", action="store_true", help="stop after the partial shipment")
    ap.add_argument("--mock", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if not args.mock and not args.company:
        ap.error("--company is required: the sandbox company's name, so the live account can't be used by mistake")

    client = client_for(args)
    check_company(client, args)
    customer, warehouse, products = pick(client, args)
    codes = list(products)
    say("1", f"Using customer {customer.get('CustomerCode')}, warehouse {warehouse}, products {codes}",
        {c: {"batch tracked": bool(p.get("IsBatchTracked"))} for c, p in products.items()})
    say("1", "Stock before", stock(client, warehouse, codes))

    try:
        order = create_sales_order(client, {
            "customer": customer["CustomerCode"], "warehouse": warehouse, "order_date": dt.date.today(),
            "reference": "Core shipments test", "comments": "Made by tools/try_sales_shipments.py",
            "lines": [{"product_code": c, "qty": args.qty, "unit_price": 1.0} for c in codes]}, list(products.values()))
    except (OrderError, UnleashedError) as e:
        sys.exit(f"Couldn't make the sales order: {e}")
    number, guid = order["OrderNumber"], order["Guid"]
    say("2", f"Made {number} (parked)")

    lines = {l["LineNumber"]: l for l in order.get("SalesOrderLines") or []}
    chosen = {}  # line number -> [{"number", "qty"}] for the whole line
    for n, l in lines.items():
        code = (l.get("Product") or {}).get("ProductCode")
        if products[code].get("IsBatchTracked"):
            have = sorted(batches_of(client, code, warehouse), key=lambda b: str(b.get("ExpiryDate") or ""))
            batch = next((b for b in have if float(b.get("Quantity") or 0) >= args.qty), None)
            if batch is None:
                sys.exit(f"No single batch of {code} has {args.qty:g}.")
            chosen[n] = [{"number": batch.get("BatchNumber") or batch.get("Number"), "qty": args.qty}]
    if chosen:
        try:
            set_sales_batches(client, guid, {lines[n]["Guid"]: b for n, b in chosen.items()})
            say("2", "Batches put on the order", chosen)
        except (OrderError, UnleashedError) as e:
            say("2", f"Batches weren't kept: {e}")

    current = _get(client, "SalesOrders", guid)
    body = writable(current)
    body["OrderStatus"] = "Placed"
    try:
        client.put(f"SalesOrders/{guid}", body)
    except UnleashedError as e:
        say("2", f"Placing it failed: {e}")
    look(client, guid, number, warehouse, codes, "2")

    half = {}
    for n, l in lines.items():
        code = (l.get("Product") or {}).get("ProductCode")
        qty = round(args.qty / 2, 4)
        half[n] = (code, qty, [{"number": b["number"], "qty": qty} for b in chosen.get(n, [])][:1])
    if shipment(client, order, half, args.status, args, "3"):
        look(client, guid, number, warehouse, codes, "3")
    if not args.first_only:
        rest = {n: (code, round(args.qty - qty, 4), [dict(b, qty=round(args.qty - qty, 4)) for b in batches])
                for n, (code, qty, batches) in half.items()}
        if shipment(client, order, rest, args.status, args, "4"):
            look(client, guid, number, warehouse, codes, "4")

    with open("sales_shipments_report.json", "w") as f:
        json.dump(REPORT, f, indent=2, default=str)
    print(f"\nDone. {number} is left in the account; the full report is in sales_shipments_report.json.")


if __name__ == "__main__":
    main()
