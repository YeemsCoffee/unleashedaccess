"""Adding products to Unleashed, changing them, and making them obsolete (taking them off the
lists) or active again, as its API reference describes (apidocs.unleashedsoftware.com/Products):

    POST /Products/{guid}            add a product, or change one. A change replaces the whole
                                     product: "fields left blank will be removed". So a change is
                                     made to the product as Unleashed holds it, read first, and
                                     everything Core doesn't show (sell price tiers, accounts,
                                     dimensions, images...) goes back as it was.
    POST /Products/Obsolete/{guid}   make it obsolete. Refused while it has stock on hand or open
                                     transactions.

What's written is read back and checked, field by field.

The fields (`fields` below) are the ones on Unleashed's own Add Product screen that a product is
set up with: {"code", "description", "group", "unit" (the base unit, kept in stock), "units":
[{"name", "per" (how many base units in one), "purchase": bool}], "purchase_unit" (the unit it's
bought in: the base unit or one of `units`), "supplier", "supplier_code" (the supplier's own
code), "supplier_price" (theirs, for one purchase unit), "lead_days", "min_order", "purchase_price"
(per base unit), "sell_price", "batch", "component", "made", "sellable", "purchasable", "min",
"max", "barcode", "notes"}.

Units of measure can only be listed through the API (GET /UnitOfMeasures), not added: a unit has
to exist in Unleashed first.

Unleashed's ConversionRate on an alternate unit is taken as how many base units are in one of it
(a case of 6 bottles: 6), as its Add Unit of Measure screen asks for it.
"""
import uuid

from .client import UnleashedError, writable
from .order_writes import OrderError

TOLERANCE = 1e-6


class ProductError(OrderError):
    """A problem to show the person."""


def _ref_name(ref):
    return ((ref or {}).get("Name") or "").strip()


def fields_of(product):
    """A product as Unleashed holds it, as the fields Core shows and changes."""
    supplier = product.get("Supplier") or {}
    units = [{"name": _ref_name(a) or a.get("Name"), "per": a.get("ConversionRate"),
              "purchase": a.get("ForPurchases", True) is not False}
             for a in product.get("AlternateUnitsOfMeasure") or [] if _ref_name(a) or a.get("Name")]
    return {
        "guid": product.get("Guid"), "code": product.get("ProductCode") or "",
        "description": product.get("ProductDescription") or "",
        "group": (product.get("ProductGroup") or {}).get("GroupName") or "",
        "unit": _ref_name(product.get("UnitOfMeasure")), "units": units,
        "purchase_unit": _ref_name(product.get("DefaultPurchasesUnitOfMeasure")) or _ref_name(supplier.get("UnitOfMeasure"))
        or _ref_name(product.get("UnitOfMeasure")),
        "supplier": supplier.get("SupplierCode") or "", "supplier_code": supplier.get("SupplierProductCode") or "",
        "supplier_price": supplier.get("SupplierProductPrice"), "lead_days": supplier.get("LeadTimeDays"),
        "min_order": supplier.get("MinimumOrderQuantity") if supplier.get("MinimumOrderQuantity") is not None
        else product.get("MinimumOrderQuantity"),
        "purchase_price": product.get("DefaultPurchasePrice"), "sell_price": product.get("DefaultSellPrice"),
        "batch": bool(product.get("IsBatchTracked")), "component": bool(product.get("IsComponent")),
        "made": bool(product.get("IsAssembledProduct")), "sellable": product.get("IsSellable", True) is not False,
        "purchasable": product.get("IsPurchasable", True) is not False,
        "min": product.get("MinStockAlertLevel"), "max": product.get("MaxStockAlertLevel"),
        "barcode": product.get("Barcode") or "", "notes": product.get("Notes") or "",
        "obsolete": bool(product.get("Obsolete")),
    }


def check(fields, units, groups, suppliers, codes, adding):
    """Why `fields` can't be saved, or None. `units`, `groups`, `suppliers`: the names and codes
    that exist; `codes`: the product codes in use (other than this one's)."""
    code, description = fields["code"].strip(), fields["description"].strip()
    if adding:
        if not code:
            return "Give the product a code."
        if len(code) > 100:
            return "A product code is 100 characters at most."
        if code.lower() in {c.lower() for c in codes}:
            return f"{code} is already a product code in Unleashed."
    if not description:
        return "Give the product a description."
    if len(description) > 500:
        return "A description is 500 characters at most."
    known = {u.lower(): u for u in units}
    if fields["unit"].lower() not in known:
        return "Choose the unit it's kept in stock in from the list (a new unit is added in Unleashed first)."
    if fields["group"] and fields["group"] not in groups:
        return "Choose the product group from the list."
    seen = {fields["unit"].lower()}
    for u in fields["units"]:
        if u["name"].lower() not in known:
            return f"{u['name']}: choose each other unit from the list."
        if u["name"].lower() in seen:
            return f"{u['name']} is there twice."
        seen.add(u["name"].lower())
        if not u["per"] or u["per"] <= 0:
            return f"Say how many {fields['unit']} are in one {u['name']}."
    if fields["purchase_unit"] and fields["purchase_unit"].lower() not in seen:
        return "The unit it's bought in has to be the unit it's kept in, or one of the other units."
    if fields["supplier"] and fields["supplier"] not in suppliers:
        return "Choose the supplier from the list."
    if not fields["supplier"] and (fields["supplier_code"] or fields["supplier_price"] is not None):
        return "Choose the supplier the supplier's code and price are for."
    for label, value in (("The purchase price", fields["purchase_price"]), ("The sell price", fields["sell_price"]),
                         ("The supplier's price", fields["supplier_price"]), ("The minimum order", fields["min_order"]),
                         ("The minimum stock level", fields["min"]), ("The maximum stock level", fields["max"])):
        if value is not None and value < 0:
            return f"{label} can't be less than 0."
    if fields["lead_days"] is not None and (fields["lead_days"] < 0 or fields["lead_days"] != int(fields["lead_days"])):
        return "The lead time is a whole number of days, 0 or more."
    if fields["min"] is not None and fields["max"] is not None and fields["max"] < fields["min"]:
        return "The maximum stock level can't be below the minimum."
    return None


def _body(fields, current=None):
    """The product to send: `current` (as Unleashed holds it; None when adding) with `fields` on it."""
    body = writable(dict(current)) if current else {}
    for gone in ("LastModifiedOn", "LastModifiedBy", "CreatedOn", "CreatedBy", "AverageLandPrice", "AverageLandedCost",
                 "LastCost", "CustomerSellPrice", "ImageUrl", "Images", "InventoryDetails", "AttributeSet"):
        body.pop(gone, None)
    had = {(_ref_name(a) or a.get("Name") or "").lower(): a for a in (current or {}).get("AlternateUnitsOfMeasure") or []}
    alternates = []
    for u in fields["units"]:
        kept = dict(writable(had.get(u["name"].lower()) or {}))
        kept.update({"Name": u["name"], "ConversionRate": u["per"], "ForPurchases": bool(u.get("purchase", True))})
        alternates.append(kept)
    buying = fields["purchase_unit"] or fields["unit"]
    body.update({
        "ProductDescription": fields["description"].strip(),
        "UnitOfMeasure": {"Name": fields["unit"]},
        "AlternateUnitsOfMeasure": alternates,
        "DefaultPurchasesUnitOfMeasure": {"Name": buying},
        "ProductGroup": {"GroupName": fields["group"]} if fields["group"] else None,
        "DefaultPurchasePrice": fields["purchase_price"], "DefaultSellPrice": fields["sell_price"],
        "IsBatchTracked": bool(fields["batch"]), "IsComponent": bool(fields["component"]),
        "IsAssembledProduct": bool(fields["made"]), "IsSellable": bool(fields["sellable"]),
        "IsPurchasable": bool(fields["purchasable"]),
        "MinStockAlertLevel": fields["min"], "MaxStockAlertLevel": fields["max"],
        "Barcode": fields["barcode"].strip() or None, "Notes": fields["notes"].strip() or None,
    })
    if fields["supplier"]:
        kept = dict(writable((current or {}).get("Supplier") or {})) \
            if ((current or {}).get("Supplier") or {}).get("SupplierCode") == fields["supplier"] else {}
        kept.pop("Guid", None)
        kept.update({"SupplierCode": fields["supplier"], "SupplierProductCode": fields["supplier_code"].strip() or None,
                     "SupplierProductPrice": fields["supplier_price"], "LeadTimeDays":
                         int(fields["lead_days"]) if fields["lead_days"] is not None else None,
                     "MinimumOrderQuantity": fields["min_order"], "UnitOfMeasure": {"Name": buying}})
        body["Supplier"] = kept
    else:
        body["Supplier"] = None
    if current is None:
        body.update({"ProductCode": fields["code"].strip(), "Obsolete": False})
    return body


def _differences(fields, held):
    """What Unleashed kept differently from what was sent, in words: [] when it's all there."""
    now = fields_of(held)
    out = []

    def same(a, b):
        if a in (None, "") and b in (None, ""):
            return True
        if isinstance(a, bool) or isinstance(b, bool):
            return bool(a) == bool(b)
        if isinstance(a, (int, float)) or isinstance(b, (int, float)):
            try:
                return abs(float(a) - float(b)) <= TOLERANCE
            except (TypeError, ValueError):
                return False
        return str(a or "").strip().lower() == str(b or "").strip().lower()

    for key, label in (("description", "description"), ("group", "group"), ("unit", "unit"),
                       ("purchase_unit", "unit it's bought in"), ("supplier", "supplier"), ("batch", "batch tracking"),
                       ("purchase_price", "purchase price"), ("sell_price", "sell price"), ("min", "minimum stock level"),
                       ("max", "maximum stock level")):
        want = fields[key] if key != "purchase_unit" else (fields["purchase_unit"] or fields["unit"])
        if not same(want, now[key]):
            out.append(label)
    want_units = sorted((u["name"].lower(), round(float(u["per"]), 6)) for u in fields["units"])
    have_units = sorted(((u["name"] or "").lower(), round(float(u["per"] or 0), 6)) for u in now["units"])
    if want_units != have_units:
        out.append("other units and how many are in each")
    return out


def _held(client, guid):
    client.clear_cache()
    try:
        found = client.get(f"Products/{guid}")
    except UnleashedError:
        return None
    return found if isinstance(found, dict) and found.get("Guid") else None


def add_product(client, fields):
    """Add a product. Returns it as Unleashed holds it; ProductError when it isn't there as sent
    (it may have been added all the same: the message says)."""
    guid = str(uuid.uuid4())
    body = dict(_body(fields), Guid=guid)
    client.post(f"Products/{guid}", body)
    held = _held(client, guid)
    if held is None:
        raise ProductError(f"Unleashed took {fields['code']}, but reading it back failed. It shows under Products "
                           "after the next sync; check it there before adding it again.")
    wrong = _differences(fields, held)
    if wrong:
        raise ProductError(f"Unleashed added {fields['code']}, but didn't keep its {', '.join(wrong)} as entered. "
                           "Open it and check them.")
    return held


def change_product(client, guid, fields):
    """Change a product: the fields Core shows, on the product as Unleashed holds it now, the rest
    sent back as it is. Returns it as Unleashed holds it after."""
    current = _held(client, guid)
    if current is None:
        raise ProductError("That product isn't in Unleashed any more.")
    fields = dict(fields, code=current.get("ProductCode") or fields["code"])
    client.post(f"Products/{guid}", _body(fields, current))
    held = _held(client, guid)
    if held is None:
        raise ProductError(f"Unleashed took the change to {fields['code']}, but reading it back failed. Check it after "
                           "the next sync.")
    wrong = _differences(fields, held)
    if wrong:
        raise ProductError(f"Unleashed didn't keep the {', '.join(wrong)} of {fields['code']} as entered. Check them.")
    return held


def make_obsolete(client, guid):
    """Take a product off the lists (Unleashed's Obsolete). Refused by Unleashed while it has stock
    on hand or open transactions. Returns it as Unleashed holds it after."""
    current = _held(client, guid)
    if current is None:
        raise ProductError("That product isn't in Unleashed any more.")
    if current.get("Obsolete"):
        return current
    client.post(f"Products/Obsolete/{guid}", {})
    held = _held(client, guid) or {}
    if not held.get("Obsolete"):
        raise ProductError(f"Unleashed didn't make {current.get('ProductCode')} obsolete.")
    return held


def make_active(client, guid):
    """Bring an obsolete product back onto the lists. Returns it as Unleashed holds it after."""
    current = _held(client, guid)
    if current is None:
        raise ProductError("That product isn't in Unleashed any more.")
    if not current.get("Obsolete"):
        return current
    body = _body(fields_of(current), current)
    body["Obsolete"] = False
    client.post(f"Products/{current['Guid']}", body)
    held = _held(client, guid) or {}
    if held.get("Obsolete") is not False:
        raise ProductError(f"Unleashed didn't make {current.get('ProductCode')} active again.")
    return held


def next_code(codes_in_group):
    """The next product code in a group whose codes are numbers: one more than the highest, as
    long (30000055 -> 30000056); None when the group's codes aren't numbers."""
    numbers = [c for c in codes_in_group if c and c.isdigit()]
    if not numbers:
        return None
    top = max(numbers, key=int)
    return str(int(top) + 1).zfill(len(top))
