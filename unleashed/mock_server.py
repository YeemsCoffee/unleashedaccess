"""Mock Unleashed API server.

Implements the Unleashed endpoints the dashboard uses, with the same request
signing, paging and JSON shapes, backed by MockDataset. Run standalone with
`python mock_unleashed.py`, or mounted in-process by the main app.
"""
import datetime as dt
import hmac
import math

from flask import Flask, jsonify, request

from .client import sign
from . import mock_orders, mock_returns, mock_stock
from .mock_data import (BATCH_TRACKED, MINIMUM_ORDER, PER_WAREHOUSE_PAR, PURCHASE_UNITS, SUPPLIER_EMAILS, MockDataset,
                        purchasable_units)

MOCK_API_ID = "mock-api-id"
MOCK_API_KEY = "mock-api-key"
MAX_PAGE_SIZE = 1000


def create_mock_app(api_id=MOCK_API_ID, api_key=MOCK_API_KEY, today=None):
    app = Flask(__name__)
    ds = MockDataset(today=today)
    app.config["DATASET"] = ds

    @app.before_request
    def _authenticate():
        given_id = request.headers.get("api-auth-id", "")
        given_sig = request.headers.get("api-auth-signature", "")
        expected = sign(request.query_string.decode(), api_key)
        if given_id != api_id or not hmac.compare_digest(given_sig, expected):
            return jsonify({"description": "Forbidden: invalid api-auth-id or api-auth-signature"}), 403

    @app.errorhandler(404)
    def _not_found(e):
        return jsonify({"description": "Resource not found"}), 404

    # ------------------------------------------------------------ reference

    @app.get("/Warehouses")
    @app.get("/Warehouses/<int:page>")
    def warehouses(page=1):
        return _paged([_warehouse(w) for w in ds.warehouses], page)

    @app.get("/ProductGroups")
    @app.get("/ProductGroups/<int:page>")
    def product_groups(page=1):
        groups = sorted({p["ProductGroup"] for p in ds.products.values()})
        return _paged([{"GroupName": g, "Guid": None} for g in groups], page)

    @app.get("/Products")
    @app.get("/Products/<int:page>")
    def products(page=1):
        everything = (request.args.get("includeObsolete") or "").lower() == "true"
        items = [p for p in ds.products.values() if _match(p["ProductCode"], "productCode")
                 and (everything or not p.get("Obsolete"))]
        group = request.args.get("productGroup")
        if group:
            items = [p for p in items if p["ProductGroup"] == group]
        return _paged([_product(ds, p) for p in items], page)

    @app.get("/Suppliers")
    @app.get("/Suppliers/<int:page>")
    def suppliers(page=1):
        items = [{"Guid": s["Guid"], "SupplierCode": s["SupplierCode"],
                  "SupplierName": s["SupplierName"], "Currency": {"CurrencyCode": "USD"},
                  "Email": SUPPLIER_EMAILS.get(s["SupplierCode"]), "PhoneNumber": None, "Obsolete": False,
                  "Taxable": False, "TaxCode": None, "TaxRate": None}
                 for s in ds.suppliers.values() if _match(s["SupplierCode"], "supplierCode")]
        return _paged(items, page)

    @app.get("/Customers")
    @app.get("/Customers/<int:page>")
    def customers(page=1):
        items = [{"Guid": c["Guid"], "CustomerCode": c["CustomerCode"],
                  "CustomerName": c["CustomerName"], "Currency": {"CurrencyCode": "USD"},
                  # The store doesn't pay sales tax on what it's sent; other customers do.
                  **({"Taxable": False, "TaxCode": "NONE", "TaxRate": 0.0} if c["CustomerCode"] == "GDN-POS"
                     else {"Taxable": True, "TaxCode": "CA-SALES", "TaxRate": 0.095})}
                 for c in ds.customers.values() if _match(c["CustomerCode"], "customerCode")]
        return _paged(items, page)

    # ------------------------------------------------------------ stock

    @app.get("/StockOnHand")
    @app.get("/StockOnHand/<int:page>")
    def stock_on_hand(page=1):
        as_at = _date_arg("asAtDate")
        wh = request.args.get("warehouseCode")
        known = {w["WarehouseCode"]: w for w in ds.warehouses}
        if wh and wh not in known:
            return _paged([], page)
        rows = []
        for p in ds.products.values():
            if not _match(p["ProductCode"], "productCode") or p.get("NonStock"):
                continue
            if wh:  # one warehouse's stock; another than the default only lists what it holds
                qty, value = ds.stock_in(p["ProductCode"], wh, as_at)
                if wh != ds.default_warehouse and not qty:
                    continue
            else:
                qty, value = ds.stock_as_at(p["ProductCode"], as_at)
            allocated = ds.allocated(p["ProductCode"]) if as_at is None and wh in (None, ds.default_warehouse) else 0
            last_sale = ds.last_sale_date(p["ProductCode"], as_at)
            ref = as_at or ds.today
            rows.append({
                "Guid": p["Guid"], "ProductGuid": p["Guid"],
                "ProductCode": p["ProductCode"], "ProductDescription": p["ProductDescription"],
                "ProductGroupName": p["ProductGroup"],
                "Warehouse": known[wh or ds.default_warehouse]["WarehouseName"],
                "WarehouseCode": wh or ds.default_warehouse,
                "QtyOnHand": round(qty, 4), "AllocatedQty": allocated,
                "AvailableQty": round(qty - allocated, 4),
                "OnPurchase": ds.on_order(p["ProductCode"]) if as_at is None else 0,
                "AvgCost": round(value / qty, 4) if qty else 0.0,
                "TotalCost": round(value, 4),
                "DaysSinceLastSale": (ref - last_sale).days if last_sale else None,
                "LastModifiedOn": _ms(ref),
            })
        return _paged(rows, page)

    @app.get("/StockAdjustments")
    @app.get("/StockAdjustments/<int:page>")
    def stock_adjustments(page=1):
        start, end = _date_arg("startDate"), _date_arg("endDate")
        items = [a for a in ds.stock_adjustments
                 if _in_range(a["AdjustmentDate"], start, end)
                 and _modified_since(_modified(a, "AdjustmentDate"))
                 and _match(a["AdjustmentNumber"], "adjustmentNumber")]
        return _paged([app.config["MOCK_SERIALIZE_ADJUSTMENT"](a) for a in items], page)

    @app.get("/StockCounts")
    @app.get("/StockCounts/<int:page>")
    def stock_counts(page=1):
        # As documented: startDate/endDate on when a count was made, completedAfter/Before,
        # modifiedSince, warehouseCode. No status filter.
        start, end = _date_arg("startDate"), _date_arg("endDate")
        after, before = _date_arg("completedAfter"), _date_arg("completedBefore")
        warehouse = request.args.get("warehouseCode")
        items = [c for c in ds.stock_counts
                 if _in_range(c["CountDate"], start, end)
                 and (not (after or before) or (c["CompletedDate"] and _in_range(c["CompletedDate"], after, before)))
                 and (not warehouse or c["WarehouseCode"] == warehouse)
                 and _modified_since(_modified(c, "CompletedDate", "CountDate"))]
        return _paged([_stock_count(ds, c) for c in items], page)

    # ------------------------------------------------------------ orders

    @app.get("/PurchaseOrders")
    @app.get("/PurchaseOrders/<page_or_guid>")
    def purchase_orders(page_or_guid="1"):
        if not page_or_guid.isdigit():
            po = next((p for p in ds.purchase_orders if p["Guid"] == page_or_guid), None)
            return (jsonify(_purchase_order(ds, po)) if po
                    else (jsonify({"description": "Purchase order not found"}), 404))
        start, end = _date_arg("startDate"), _date_arg("endDate")
        statuses = _statuses()
        items = [p for p in ds.purchase_orders
                 if _in_range(p["OrderDate"], start, end)
                 and _modified_since(_modified(p, "CompletedDate", "OrderDate"))
                 and (not statuses or p["OrderStatus"].lower() in statuses)
                 and _match(p["SupplierCode"], "supplierCode", exact=True)
                 and _match(p["OrderNumber"], "orderNumber")]
        return _paged([_purchase_order(ds, p) for p in items], int(page_or_guid))

    @app.get("/PurchaseOrders/<guid>/Costs")
    def purchase_order_costs(guid):
        """A purchase order's cost lines (freight): as in Unleashed, only from this call."""
        po = next((p for p in ds.purchase_orders if p["Guid"] == guid), None)
        if po is None:
            return jsonify({"description": "Purchase order not found"}), 404
        freight = po["Freight"]
        items = [{"Guid": f"{po['Guid'][:-4]}c001", "Reference": "Freight", "Cost": freight, "BCCost": freight,
                  "TaxCost": 0.0, "BCTaxCost": 0.0, "TotalCost": freight, "BCTotalCost": freight,
                  "CostDate": _ms(po["ReceivedDate"] or po["OrderDate"]), "CostExchangeRate": 1.0,
                  "Currency": "USD", "DistributionMethod": "Value", "Receipted": po["ReceivedDate"] is not None,
                  "Supplier": _supplier_ref(ds, po["SupplierCode"]), "TaxCode": "NONE", "TaxRate": 0.0}] if freight else []
        return jsonify({"Items": items})

    @app.get("/SalesOrders")
    @app.get("/SalesOrders/<page_or_guid>")
    def sales_orders(page_or_guid="1"):
        if not page_or_guid.isdigit():
            so = next((s for s in ds.sales_orders if s["Guid"] == page_or_guid), None)
            return (jsonify(_sales_order(ds, so, _serial_batch())) if so
                    else (jsonify({"description": "Sales order not found"}), 404))
        start, end = _date_arg("startDate"), _date_arg("endDate")
        statuses = _statuses()
        items = [s for s in ds.sales_orders
                 if _in_range(s["OrderDate"], start, end)
                 and _modified_since(_modified(s, "CompletedDate", "OrderDate"))
                 and (not statuses or s["OrderStatus"].lower() in statuses)
                 and _match(s["CustomerCode"], "customerCode", exact=True)
                 and _match(s["OrderNumber"], "orderNumber")]
        return _paged([_sales_order(ds, s, _serial_batch()) for s in items], int(page_or_guid))

    # ------------------------------------------------------------ production

    @app.get("/BillOfMaterials")
    @app.get("/BillOfMaterials/<page_or_guid>")
    def bills_of_materials(page_or_guid="1"):
        if not page_or_guid.isdigit():
            bom = next((b for b in ds.boms if b["Guid"] == page_or_guid), None)
            return (jsonify(_bom(ds, bom)) if bom
                    else (jsonify({"description": "Bill of materials not found"}), 404))
        items = [b for b in ds.boms if _match(b["BillNumber"], "billNumber")
                 and _match(b["ProductCode"], "productCode")]
        return _paged([_bom(ds, b) for b in items], int(page_or_guid))

    @app.get("/Assemblies")
    @app.get("/Assemblies/<page_or_guid>")
    def assemblies(page_or_guid="1"):
        if not page_or_guid.isdigit():
            a = next((a for a in ds.assemblies if a["Guid"] == page_or_guid), None)
            return (jsonify(_assembly(ds, a)) if a
                    else (jsonify({"description": "Assembly not found"}), 404))
        start, end = _date_arg("startDate"), _date_arg("endDate")
        statuses = _statuses("assemblyStatus")
        items = [a for a in ds.assemblies
                 if _in_range(a["AssemblyDate"], start, end)
                 and _modified_since(_modified(a, "AssemblyDate"))
                 and (not statuses or a["Status"].lower() in statuses)
                 and _match(a["AssemblyNumber"], "assemblyNumber")
                 and _match(a["ProductCode"], "productCode", exact=True)]
        return _paged([_assembly(ds, a) for a in items], int(page_or_guid))

    @app.post("/Assemblies")
    def create_assembly():
        """A new parked assembly; Unleashed numbers it and fills its lines from the BOM."""
        body = request.get_json(silent=True) or {}
        if _ms_date_in(body):
            return _bad_date(body)
        code = (body.get("Product") or {}).get("ProductCode")
        if not code:
            return jsonify({"description": "Product is required"}), 400
        qty = float(body.get("Quantity") or 0)
        codes = {w["WarehouseCode"] for w in ds.warehouses}
        source, destination = ((body.get(f) or {}).get("WarehouseCode")
                               for f in ("SourceWarehouse", "DestinationWarehouse"))
        for wh in (source, destination):
            if wh and wh not in codes:
                return jsonify({"description": f"Warehouse {wh} not found"}), 400
        a = ds.create_assembly(code, qty, assemble_by=_body_date(body.get("AssembleBy")),
                               comments=body.get("Comments"), source=source, destination=destination)
        if a is None:
            return jsonify({"description": f"Product {code} is not an assembled product"}), 400
        return jsonify(_assembly(ds, a)), 201

    @app.put("/Assemblies/<guid>")
    def update_assembly(guid):
        """Change a parked assembly's quantity, its lines' quantities, and the batches of
        what it makes (PendingBatchNumbers, created when it's completed)."""
        a = next((a for a in ds.assemblies if a["Guid"] == guid), None)
        if a is None:
            return jsonify({"description": "Assembly not found"}), 404
        if a["Status"] != "Parked":
            return jsonify({"description": f"Assembly {a['AssemblyNumber']} is {a['Status']} and can't be changed"}), 400
        body = request.get_json(silent=True) or {}
        if _ms_date_in(body):
            return _bad_date(body)
        pending = None
        if "PendingBatchNumbers" in body:
            if a["ProductCode"] not in BATCH_TRACKED:
                return jsonify({"description": f"Product {a['ProductCode']} is not batch tracked, so "
                                               "PendingBatchNumbers can't be included"}), 400
            pending = []
            for b in body["PendingBatchNumbers"] or []:
                number = (b.get("Number") or "").strip()
                if not number or len(number) > 50 or b.get("Quantity") is None:
                    return jsonify({"description": "Each batch needs a Number (50 characters at most) "
                                                   "and a Quantity"}), 400
                pending.append({"Number": number, "Quantity": float(b["Quantity"]),
                                "ExpiryDate": _body_date(b.get("ExpiryDate"))})
        if body.get("Quantity") is not None:
            a["Quantity"] = float(body["Quantity"])
        for given in body.get("AssemblyLines") or []:
            code = (given.get("Product") or {}).get("ProductCode")
            line = next((l for i, l in enumerate(a["Lines"], 1)
                         if given.get("LineNumber") == i or l["ProductCode"] == code), None)
            if line is None:
                return jsonify({"description": f"No line for {code} on this assembly"}), 400
            for field in ("Quantity", "WastageQuantity"):
                if given.get(field) is not None:
                    line[field] = float(given[field])
        if "Comments" in body:
            if len(body["Comments"] or "") > 1024:
                return jsonify({"description": "Comments must be 1024 characters or fewer"}), 400
            a["Comments"] = body["Comments"]
        for field in ("AssemblyDate", "AssembleBy"):
            if body.get(field):
                a[field] = _body_date(body[field])
        if pending is not None:
            a["Batches"] = pending
        a["Modified"] = dt.date.today()
        return jsonify(_assembly(ds, a))

    @app.post("/Assemblies/<guid>/Complete")
    def complete_assembly(guid):
        a = next((a for a in ds.assemblies if a["Guid"] == guid), None)
        if a is None:
            return jsonify({"description": "Assembly not found"}), 404
        if a["Status"] != "Parked":
            return jsonify({"description": f"Assembly {a['AssemblyNumber']} is {a['Status']}"}), 400
        if a["ProductCode"] in BATCH_TRACKED and abs(
                sum(b["Quantity"] for b in a.get("Batches") or []) - a["Quantity"]) > 1e-9:
            # Assumed: what's made must all be in batches to complete it.
            return jsonify({"description": f"Batch numbers are required for {a['ProductCode']}"}), 400
        short = ds.complete(a)
        if short:
            return jsonify({"description": f"Not enough stock of {short} to complete the assembly"}), 400
        return jsonify(_assembly(ds, a))

    mock_orders.register(app, ds, _sales_order, _purchase_order, _body_date, _ms_date_in)
    from . import mock_products
    mock_products.register(app, ds, _product)
    mock_returns.register(app, ds, _ms, _body_date, _ms_date_in, _product_ref, _customer_ref, _supplier_ref,
                          _warehouse_ref)
    mock_stock.register(app, ds, _ms, _body_date, _ms_date_in, _product_ref, _warehouse_ref, _paged, _modified_since)
    return app


# ---------------------------------------------------------------- helpers

def _stock_count(ds, c):
    """A stock count as GET /StockCounts gives one (its documented fields)."""
    wh = next((w for w in ds.warehouses if w["WarehouseCode"] == c["WarehouseCode"]), {})
    return {
        "Guid": c["Guid"], "StockTakeCode": c["StockTakeCode"], "StockTakeName": c["StockTakeName"],
        "CountType": "Perpetual", "Description": None, "Status": c["Status"],
        "CountDate": _ms(c["CountDate"]), "CompletedDate": _ms(c["CompletedDate"]),
        "CostOfGoodsAccount": None, "LastModifiedOn": _ms(_modified(c, "CompletedDate", "CountDate")),
        "Warehouse": {"Guid": wh.get("Guid"), "WarehouseCode": c["WarehouseCode"], "WarehouseName": wh.get("WarehouseName")},
        "StockCountLines": [{
            "Guid": l["Guid"], "LineNumber": l["LineNumber"], "Product": _product_ref(ds, l["ProductCode"]),
            "OnHandQuantity": l["OnHandQuantity"], "AvailableQuantity": l["AvailableQuantity"],
            "CountQuantity": l["CountQuantity"], "AverageLandPriceAtTimeOfStockTake": l["AverageLandPriceAtTimeOfStockTake"],
            "ExpiryDate": None, "ReceiptFIFODate": _ms(c["CountDate"])} for l in c["Lines"]],
    }


def _paged(items, page):
    size = min(max(request.args.get("pageSize", default=200, type=int), 1), MAX_PAGE_SIZE)
    pages = max(1, math.ceil(len(items) / size))
    return jsonify({
        "Pagination": {"NumberOfItems": len(items), "PageSize": size,
                       "PageNumber": page, "NumberOfPages": pages},
        "Items": items[(page - 1) * size: page * size],
    })


def _ms(d):
    if d is None:
        return None
    epoch = dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc).timestamp()
    return f"/Date({int(epoch * 1000)})/"


def _date_arg(name):
    v = request.args.get(name)
    return dt.date.fromisoformat(v[:10]) if v else None


# Like the real account: a date-time sent to it is read as New Zealand time (Unleashed's
# home), and the date kept is the one that is in the account's zone, Pacific. So
# "2026-11-10T12:00:00" is the evening of Nov 9 in California, and is kept as Nov 9.
SENT_TIME_ZONE, ACCOUNT_TIME_ZONE = "Pacific/Auckland", "America/Los_Angeles"


def _body_date(v):
    """A date sent in a request body: "2026-07-15T23:00:00"."""
    if not v:
        return None
    from zoneinfo import ZoneInfo
    sent = dt.datetime.fromisoformat(v[:19]).replace(tzinfo=ZoneInfo(SENT_TIME_ZONE))
    return sent.astimezone(ZoneInfo(ACCOUNT_TIME_ZONE)).date()


def _ms_date_in(value):
    """The first "/Date(ms)/" in a request body. Unleashed returns dates that way, but
    rejects them in a request."""
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return next((found for v in value if (found := _ms_date_in(v))), None)
    return value if isinstance(value, str) and value.startswith("/Date(") else None


def _bad_date(body):
    return jsonify({"description": f"{_ms_date_in(body)} is not a valid value for DateTime."}), 400


def _modified(doc, *date_fields):
    """A document's last-modified date: an explicit "Modified", else its latest event."""
    return doc.get("Modified") or next((doc[f] for f in date_fields if doc.get(f)), None)


def _modified_since(modified):
    since = _date_arg("modifiedSince")
    return since is None or (modified is not None and modified >= since)


def _in_range(d, start, end):
    return (start is None or d >= start) and (end is None or d <= end)


def _statuses(arg="orderStatus"):
    v = request.args.get(arg)
    return {s.strip().lower() for s in v.split(",")} if v else set()


def _match(value, arg, exact=False):
    want = request.args.get(arg)
    if not want:
        return True
    return value.lower() == want.lower() if exact else want.lower() in value.lower()


def _warehouse(w):
    return {"Guid": w["Guid"], "WarehouseCode": w["WarehouseCode"],
            "WarehouseName": w["WarehouseName"], "IsDefault": w["IsDefault"]}


def _warehouse_ref(ds, code):
    w = next((w for w in ds.warehouses if w["WarehouseCode"] == code), None)
    return {"Guid": w["Guid"], "WarehouseCode": w["WarehouseCode"], "WarehouseName": w["WarehouseName"]} \
        if w else WAREHOUSE_REF


def _product_ref(ds, code):
    p = ds.products[code]
    return {"Guid": p["Guid"], "ProductCode": code, "ProductDescription": p["ProductDescription"]}


def _product(ds, p):
    written = getattr(ds, "product_docs", {}).get(p["ProductCode"])
    if written is not None:  # added or changed through the API: as it was written
        return dict(written, Obsolete=bool(p.get("Obsolete")))
    return {
        "Guid": p["Guid"], "ProductCode": p["ProductCode"],
        "ProductDescription": p["ProductDescription"],
        "ProductGroup": {"GroupName": p["ProductGroup"]},
        "UnitOfMeasure": {"Guid": mock_orders.unit_guid(p["UnitOfMeasure"]), "Name": p["UnitOfMeasure"]},
        "DefaultPurchasePrice": p["BaseCost"], "DefaultSellPrice": p["SellPrice"],
        **_purchasing(ds, p), **_par(ds, p),
        "IsSellable": p["SellPrice"] > 0, "IsAssembledProduct": p["SupplierCode"] is None and not p.get("NonStock"),
        "NeverDiminishing": bool(p.get("NonStock")),
        "IsBatchTracked": p["ProductCode"] in BATCH_TRACKED,
        "Obsolete": False,
    }


def _par(ds, p):
    """A product's stock levels: MinStockAlertLevel / MaxStockAlertLevel, or for a product with
    per-warehouse controls, none of its own and InventoryDetails for the warehouse it's kept in."""
    low, high = ds.par_levels(p["ProductCode"])
    if p["ProductCode"] in PER_WAREHOUSE_PAR:
        wh = next(w for w in ds.warehouses if w["WarehouseCode"] == ds.default_warehouse)
        return {"MinStockAlertLevel": None, "MaxStockAlertLevel": None, "InventoryDetails": [
            {"BinLocation": None, "WarehouseMinStockAlertLevel": low, "WarehouseMaxStockAlertLevel": high,
             "Warehouse": {"Guid": wh["Guid"], "WarehouseCode": wh["WarehouseCode"], "WarehouseName": wh["WarehouseName"]}}]}
    return {"MinStockAlertLevel": low, "MaxStockAlertLevel": high, "InventoryDetails": []}


def _purchasing(ds, p):
    """A product's purchasing unit (its base unit unless it's bought in another), the other units
    it can be bought in, and its supplier with the price in the purchasing unit."""
    unit, rate = PURCHASE_UNITS.get(p["ProductCode"], (p["UnitOfMeasure"], 1))
    ref = {"Guid": mock_orders.unit_guid(unit), "Name": unit}
    supplier = dict(_supplier_ref(ds, p["SupplierCode"]), UnitOfMeasure=ref,
                    SupplierProductPrice=round(p["BaseCost"] * rate, 4),
                    MinimumOrderQuantity=MINIMUM_ORDER.get(p["ProductCode"]),
                    LeadTimeDays=ds.suppliers[p["SupplierCode"]]["LeadDays"]) if p["SupplierCode"] else None
    others = [{"Guid": mock_orders.unit_guid(name), "Name": name, "ConversionRate": float(per), "ForPurchases": True}
              for name, per in purchasable_units(p["ProductCode"], p["UnitOfMeasure"]).values() if per != 1]
    return {"DefaultPurchasesUnitOfMeasure": dict(ref, Obsolete=False), "AlternateUnitsOfMeasure": others,
            "Supplier": supplier}


def _supplier_ref(ds, code):
    s = ds.suppliers[code]
    return {"Guid": s["Guid"], "SupplierCode": code, "SupplierName": s["SupplierName"]}


def _customer_ref(ds, code):
    c = ds.customers[code]
    return {"Guid": c["Guid"], "CustomerCode": code, "CustomerName": c["CustomerName"]}


WAREHOUSE_REF = {"WarehouseCode": "GDN", "WarehouseName": "Gardena Store"}


def _purchase_order(ds, po):
    tax = po.get("Tax") or {"TaxCode": "NONE", "TaxRate": 0.0}
    lines = []
    for i, l in enumerate(ds.lines_with_guids(po), 1):
        # A line in a purchasing unit: OrderQuantity and ReceiptQuantity in stock units, with the
        # PurchaseUnit... quantities beside them. Which unit UnitPrice is per isn't documented: per
        # purchasing unit here, per stock unit with ds.put_lines_in_base (the other reading).
        rate = l.get("Rate") or 1
        received = l.get("ReceiptQuantity")
        price = l["UnitPrice"] / rate if getattr(ds, "put_lines_in_base", False) else l["UnitPrice"]
        unit = l.get("Unit") or ds.products[l["ProductCode"]]["UnitOfMeasure"]
        lines.append({
            "Guid": l["Guid"], "LineNumber": i, "Product": _product_ref(ds, l["ProductCode"]),
            "OrderQuantity": l["OrderQuantity"] * rate, "PurchaseUnitOrderQuantity": l["OrderQuantity"],
            "ReceiptQuantity": received * rate if received is not None else None,
            "PurchaseUnitReceiptQuantity": received,
            "UnitOfMeasure": {"Guid": mock_orders.unit_guid(unit), "Name": unit},
            "UnitPrice": price, "LineTotal": l["LineTotal"], "LineTax": l.get("LineTax", 0.0),
            "BCUnitPrice": price, "BCSubTotal": l["LineTotal"], "Comments": l.get("Comments"),
            "DueDate": _ms(po["RequiredDate"]),
            "PendingBatchNumbers": [{"Number": b["Number"], "Quantity": b["Quantity"],
                                     "ExpiryDate": _ms(b.get("ExpiryDate"))} for b in l.get("PendingBatchNumbers") or []],
            # The batches received on it.
            "BatchNumbers": [{"Number": b["Number"], "Quantity": b["Quantity"],
                              "ExpiryDate": _ms(b.get("ExpiryDate"))} for b in l.get("BatchNumbers") or []],
        })
    freight = po["Freight"]
    tax_total = po.get("TaxTotal", 0.0)
    return {
        "Guid": po["Guid"], "OrderNumber": po["OrderNumber"], "OrderStatus": po["OrderStatus"],
        "OrderDate": _ms(po["OrderDate"]), "RequiredDate": _ms(po["RequiredDate"]),
        "DeliveryDate": _ms(po["RequiredDate"]),
        "ReceivedDate": _ms(po["ReceivedDate"]), "CompletedDate": _ms(po["CompletedDate"]),
        "Supplier": _supplier_ref(ds, po["SupplierCode"]), "Warehouse": _warehouse_ref(ds, po.get("WarehouseCode")),
        "Currency": {"CurrencyCode": "USD"}, "ExchangeRate": 1.0,
        "Tax": dict(tax), "TaxRate": tax["TaxRate"], "Comments": po.get("Comments"), "SupplierRef": po.get("SupplierRef"),
        "SubTotal": po["SubTotal"], "TaxTotal": tax_total, "Total": round(po["SubTotal"] + tax_total + freight, 2),
        "BCSubTotal": po["SubTotal"], "BCTaxTotal": tax_total, "BCTotal": round(po["SubTotal"] + tax_total + freight, 2),
        "PurchaseOrderLines": lines,
        "LastModifiedOn": _ms(_modified(po, "CompletedDate", "OrderDate")),
    }


def _serial_batch():
    """Whether a GET asked for lines' batches: Unleashed shows them only with serialBatch=true."""
    return request.args.get("serialBatch", "").lower() == "true"


def _sales_order(ds, so, batches=True):
    tax = so.get("Tax") or {"TaxCode": "NONE", "TaxRate": 0.0}
    lines = []
    for i, l in enumerate(ds.lines_with_guids(so), 1):
        lines.append({
            "Guid": l["Guid"], "LineNumber": i, "Product": _product_ref(ds, l["ProductCode"]),
            "OrderQuantity": l["OrderQuantity"], "UnitPrice": l["UnitPrice"],
            "LineTotal": l["LineTotal"], "LineTax": l.get("LineTax", 0.0), "TaxRate": tax["TaxRate"],
            "BCUnitPrice": l["UnitPrice"], "BCLineTotal": l["LineTotal"], "Comments": l.get("Comments"),
            "AverageLandedPriceAtTimeOfSale": l.get("AverageLandedPriceAtTimeOfSale"),
            **({"BatchNumbers": [{"Number": b["Number"], "Quantity": b["Quantity"]} for b in l.get("BatchNumbers") or []]}
               if batches else {}),
        })
    tax_total = so.get("TaxTotal", 0.0)
    return {
        "Guid": so["Guid"], "OrderNumber": so["OrderNumber"], "OrderStatus": so["OrderStatus"],
        "OrderDate": _ms(so["OrderDate"]), "RequiredDate": _ms(so["RequiredDate"]),
        "CompletedDate": _ms(so["CompletedDate"]),
        "Customer": _customer_ref(ds, so["CustomerCode"]), "Warehouse": _warehouse_ref(ds, so.get("WarehouseCode")),
        "Currency": {"CurrencyCode": "USD"}, "ExchangeRate": 1.0,
        "Tax": dict(tax), "TaxRate": tax["TaxRate"], "Comments": so.get("Comments"), "CustomerRef": so.get("CustomerRef"),
        "SubTotal": so["SubTotal"], "TaxTotal": tax_total, "Total": round(so["SubTotal"] + tax_total, 2),
        "BCSubTotal": so["SubTotal"], "BCTaxTotal": tax_total, "BCTotal": round(so["SubTotal"] + tax_total, 2),
        "SalesOrderLines": lines,
        "LastModifiedOn": _ms(_modified(so, "CompletedDate", "OrderDate")),
    }


def _avg_cost(ds, code):
    qty, value = ds.stock_as_at(code)
    return value / qty if qty else ds.products[code]["BaseCost"]


def _bom(ds, b):
    lines = []
    for i, l in enumerate(b["Lines"], 1):
        lines.append({
            "Guid": f"{b['Guid'][:-4]}{i:04d}", "LineNumber": i,
            "Product": _product_ref(ds, l["ProductCode"]),
            "Quantity": l["Quantity"], "WastageQuantity": l["WastageQuantity"],
            "TotalLineCost": round(l["Quantity"] * _avg_cost(ds, l["ProductCode"]), 4),
        })
    return {
        "Guid": b["Guid"], "BillNumber": b["BillNumber"],
        "Product": _product_ref(ds, b["ProductCode"]),
        "CanAutoAssemble": False, "CanAutoDisassemble": False, "Obsolete": b["Obsolete"],
        "BillOfMaterialsLines": lines, "LastModifiedOn": _ms(ds.start),
    }


def _assembly(ds, a):
    lines = []
    for i, l in enumerate(a["Lines"], 1):
        lines.append({
            "Guid": f"{a['Guid'][:-4]}{i:04d}", "LineNumber": i,
            "Product": _product_ref(ds, l["ProductCode"]),
            "Quantity": l["Quantity"], "WastageQuantity": l["WastageQuantity"],
            **({"UnitCost": l["UnitCost"]} if "UnitCost" in l else {}),
            # A batch-tracked component: which of its batches went in (once completed).
            **({"BatchNumbers": [{"Number": b["Number"], "Quantity": b["Quantity"]} for b in l["BatchNumbers"]]}
               if l.get("BatchNumbers") is not None else {}),
        })
    return {
        "Guid": a["Guid"], "AssemblyNumber": a["AssemblyNumber"],
        "Product": _product_ref(ds, a["ProductCode"]), "Quantity": a["Quantity"],
        "AssemblyDate": _ms(a["AssemblyDate"]), "AssembleBy": _ms(a["AssembleBy"]),
        "AssemblyStatus": a["Status"],
        "SourceWarehouse": _warehouse_ref(ds, a.get("SourceWarehouse")),
        "DestinationWarehouse": _warehouse_ref(ds, a.get("DestinationWarehouse")),
        "Comments": a.get("Comments"),
        # The finished product's batches, entered in the web app: pending until it's completed.
        ("BatchNumbers" if a["Status"] == "Completed" else "PendingBatchNumbers"): [
            {"Number": b["Number"], "Quantity": b["Quantity"], "ExpiryDate": _ms(b["ExpiryDate"])}
            for b in a.get("Batches") or []],
        "AssemblyLines": lines, "LastModifiedOn": _ms(_modified(a, "AssemblyDate")),
    }
