"""The mock server's products: adding, changing and making obsolete, as Unleashed's API reference
describes them (apidocs.unleashedsoftware.com/Products).

    GET  /Products/{guid}                 one product
    POST /Products, /Products/{guid}      add one, or change one: the whole product is replaced by
                                          what's sent ("fields left blank will be removed")
    POST /Products/Obsolete/{guid}        make it obsolete: refused while it has stock on hand or
                                          open transactions
    GET  /UnitOfMeasures                  the units of measure (the API can't add one)

The rules it keeps, from the reference: ProductCode and ProductDescription are required, and the
code can only be set when adding; UnitOfMeasure can't change while the product has alternate
units; IsBatchTracked can't change while it has stock or open transactions; the purchasing unit
(DefaultPurchasesUnitOfMeasure, and the supplier's) must be the base unit or one of its alternate
units; units, groups and suppliers must be ones that exist.
"""
import datetime as dt
import uuid

from flask import jsonify, request

from .mock_data import OTHER_PURCHASE_UNITS, PURCHASE_UNITS
from .mock_orders import OPEN_PO, OPEN_SO, _error, unit_guid

EXTRA_UNITS = ("Box", "Pack", "Kg", "Litre", "Dozen", "Sleeve")


def unit_names(ds):
    """Every unit of measure in the mock account."""
    names = {p["UnitOfMeasure"] for p in ds.products.values()}
    names |= {u for u, _ in PURCHASE_UNITS.values()}
    names |= {u for units in OTHER_PURCHASE_UNITS.values() for u, _ in units}
    names |= set(EXTRA_UNITS)
    return sorted(names, key=str.lower)


def register(app, ds, serialize_product):
    """Add the product endpoints to the mock `app`, over dataset `ds`. `serialize_product(ds, p)`
    gives a product as GET /Products does."""
    if not hasattr(ds, "product_docs"):
        ds.product_docs = {}  # code -> the product as last written through the API

    def by_guid(guid):
        return next((p for p in ds.products.values() if p["Guid"].lower() == (guid or "").lower()), None)

    def unit_named(ref):
        """The unit a reference ({"Guid"} or {"Name"}) names, or None."""
        if not isinstance(ref, dict):
            return None
        for name in unit_names(ds):
            if (ref.get("Guid") and ref["Guid"].lower() == unit_guid(name)) or \
                    (ref.get("Name") and ref["Name"].strip().lower() == name.lower()):
                return name
        return None

    def has_stock_or_open(code):
        qty = ds.stock_as_at(code)[0] if code in getattr(ds, "_snap", {}) else 0.0
        open_lines = any(l["ProductCode"] == code for o in ds.sales_orders if o["OrderStatus"] in OPEN_SO
                         for l in o["Lines"]) or \
            any(l["ProductCode"] == code for o in ds.purchase_orders if o["OrderStatus"] in OPEN_PO for l in o["Lines"])
        return qty > 1e-9 or open_lines

    @app.get("/UnitOfMeasures")
    @app.get("/UnitOfMeasures/<int:page>")
    def units_of_measure(page=1):
        items = [{"Guid": unit_guid(n), "Name": n, "Obsolete": False} for n in unit_names(ds)]
        return jsonify({"Pagination": {"NumberOfItems": len(items), "PageSize": 200, "PageNumber": 1, "NumberOfPages": 1},
                        "Items": items})

    @app.get("/Products/<guid>")
    def product(guid):
        p = by_guid(guid)
        if p is None:
            return _error("Product not found", 404)
        return jsonify(serialize_product(ds, p))

    @app.post("/Products/Obsolete/<guid>")
    def obsolete(guid):
        p = by_guid(guid)
        if p is None:
            return _error("Product not found", 404)
        if has_stock_or_open(p["ProductCode"]):
            return _error(f"Product {p['ProductCode']} can't be made obsolete while it has stock on hand or open transactions")
        doc = dict(ds.product_docs.get(p["ProductCode"]) or serialize_product(ds, p))
        doc["Obsolete"] = True
        ds.product_docs[p["ProductCode"]] = doc
        p["Obsolete"], p["Modified"] = True, dt.date.today()
        return jsonify(doc)

    @app.post("/Products")
    @app.post("/Products/<guid>")
    def save(guid=None):
        b = request.get_json(silent=True)
        if not isinstance(b, dict):
            return _error("The request body isn't a product")
        guid = guid or b.get("Guid") or str(uuid.uuid4())
        if b.get("Guid") and b["Guid"].lower() != guid.lower():
            return _error("The Guid in the body isn't the one in the URI")
        current = by_guid(guid)
        code = (b.get("ProductCode") or "").strip()
        description = (b.get("ProductDescription") or "").strip()
        if not code:
            return _error("ProductCode is required")
        if not description:
            return _error("ProductDescription is required")
        if len(code) > 100 or len(description) > 500:
            return _error("ProductCode is 100 characters at most, ProductDescription 500")
        if current is None and code in ds.products:
            return _error(f"Product code {code} already exists")
        if current is not None and current["ProductCode"] != code:
            return _error("ProductCode can only be set when adding a product")
        before = serialize_product(ds, current) if current is not None else {}
        base = unit_named(b.get("UnitOfMeasure")) if b.get("UnitOfMeasure") else (before.get("UnitOfMeasure") or {}).get("Name")
        if not base:
            return _error("UnitOfMeasure isn't a unit of measure in this account")
        alternates = []
        for a in b.get("AlternateUnitsOfMeasure") or []:
            name = unit_named(a)
            if not name:
                return _error("An alternate unit of measure isn't a unit of measure in this account")
            if a.get("ConversionRate") in (None, "") or float(a["ConversionRate"]) <= 0:
                return _error(f"ConversionRate is required for {name}, more than 0")
            alternates.append({"Guid": unit_guid(name), "Name": name, "ConversionRate": float(a["ConversionRate"]),
                               "ForPurchases": a.get("ForPurchases", True) is not False})
        if current is not None:
            had = before.get("AlternateUnitsOfMeasure") or []
            if had and base != (before.get("UnitOfMeasure") or {}).get("Name"):
                return _error("UnitOfMeasure can't be updated while the product has Alternate Units of Measure")
            if bool(b.get("IsBatchTracked")) != bool(before.get("IsBatchTracked")) and has_stock_or_open(code):
                return _error("IsBatchTracked can't be changed while the product has open transactions or stock on hand")
        allowed = {base.lower()} | {a["Name"].lower() for a in alternates}
        buying = unit_named(b.get("DefaultPurchasesUnitOfMeasure")) if b.get("DefaultPurchasesUnitOfMeasure") else base
        if not buying or buying.lower() not in allowed:
            return _error("DefaultPurchasesUnitOfMeasure must be either the base UoM or a valid Alternate UoM")
        group = ((b.get("ProductGroup") or {}).get("GroupName") or "").strip()
        groups = {p["ProductGroup"] for p in ds.products.values()}
        if group and group not in groups:
            return _error(f"Product group {group} not found")
        supplier = b.get("Supplier") or None
        if supplier:
            if supplier.get("SupplierCode") not in ds.suppliers:
                return _error(f"Supplier {supplier.get('SupplierCode')} not found")
            if supplier.get("UnitOfMeasure"):
                theirs = unit_named(supplier["UnitOfMeasure"])
                if not theirs or theirs.lower() not in allowed:
                    return _error("The supplier's UnitOfMeasure must be either the base UoM or a valid Alternate UoM")
            if supplier.get("SupplierProductPrice") is not None and float(supplier["SupplierProductPrice"]) < 0:
                return _error("SupplierProductPrice cannot be negative")
        if b.get("IsBatchTracked") and (b.get("IsSerialized") or b.get("NeverDiminishing")):
            return _error("IsBatchTracked is mutually exclusive from IsSerialized and NeverDiminishing")

        # Kept as sent (the whole product replaced), with what Unleashed fills in itself.
        doc = dict(b, Guid=guid, ProductCode=code, ProductDescription=description,
                   UnitOfMeasure={"Guid": unit_guid(base), "Name": base},
                   DefaultPurchasesUnitOfMeasure={"Guid": unit_guid(buying), "Name": buying, "Obsolete": False},
                   AlternateUnitsOfMeasure=alternates,
                   ProductGroup={"GroupName": group} if group else None,
                   IsBatchTracked=bool(b.get("IsBatchTracked")), IsComponent=bool(b.get("IsComponent")),
                   IsAssembledProduct=bool(b.get("IsAssembledProduct")),
                   IsSellable=b.get("IsSellable", True) is not False, IsPurchasable=b.get("IsPurchasable", True) is not False,
                   Obsolete=bool(b.get("Obsolete")) if current is not None else False)
        if supplier:
            s = ds.suppliers[supplier["SupplierCode"]]
            theirs = unit_named(supplier.get("UnitOfMeasure")) if supplier.get("UnitOfMeasure") else buying
            doc["Supplier"] = dict(supplier, Guid=s["Guid"], SupplierName=s["SupplierName"],
                                   UnitOfMeasure={"Guid": unit_guid(theirs), "Name": theirs})
        else:
            doc["Supplier"] = None
        record = current or {"ProductCode": code, "Guid": guid, "DailyUse": 0.0, "PlanUse": 0.0}
        record.update({"ProductDescription": description, "ProductGroup": group or record.get("ProductGroup") or "",
                       "UnitOfMeasure": base, "SupplierCode": supplier["SupplierCode"] if supplier else None,
                       "BaseCost": float(b.get("DefaultPurchasePrice") or 0), "SellPrice": float(b.get("DefaultSellPrice") or 0),
                       "Obsolete": doc["Obsolete"], "Modified": dt.date.today()})
        if current is None:
            ds.products[code] = record
            ds._qty[code], ds._value[code], ds._on_order[code] = 0.0, 0.0, 0.0
            ds._snap[code] = ([], [], [])
        ds.product_docs[code] = doc
        return jsonify(serialize_product(ds, record)), (200 if current else 201)
