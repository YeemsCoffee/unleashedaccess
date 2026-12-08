"""Sales and purchase orders made, changed, completed and received from Core.

Unleashed stays the system of record; these write to it through the API, as documented at
apidocs.unleashedsoftware.com (SalesOrders, Purchases):

  Sales orders:    POST /SalesOrders/{guid} (created parked), PUT /SalesOrders/{guid} (header),
                   POST/PUT/DELETE /SalesOrders/{guid}/Lines[/{lineGuid}], POST .../Complete
                   (the stock goes out), DELETE /SalesOrders/{guid}.
  Purchase orders: the same under /PurchaseOrders, with POST .../Receipt receiving each line's
                   ReceiptQuantity (and PendingBatchNumbers) into stock, and .../Complete.

Unleashed leaves the arithmetic to the caller and checks it: LineTotal = round(quantity x
unit price, 2), LineTax = round(LineTotal x tax rate, 2), SubTotal, TaxTotal and Total their
sums. A field left out of a PUT is blanked, so a header change sends the order back as it is
with the changes made. Every change is read back: if Unleashed didn't keep it, OrderError
says so and nothing further is sent (an order is never completed or received unchecked).
"""
import uuid
from decimal import ROUND_HALF_UP, Decimal

from .client import UnleashedError, body_date, writable

OPEN_SALES = ("Parked", "Placed", "Backordered")
OPEN_PURCHASES = ("Parked", "Placed")
RECEIVED_PURCHASES = ("Receipted", "Costed")
TOLERANCE = 0.0051  # Unleashed may round quantities to a product's decimal places


class OrderError(Exception):
    """Why a change to an order stopped, in words for the person making it."""


def money(x):
    return float(Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


# ---------------------------------------------------------------- taxes and currency

def _one(client, endpoint, field, code):
    items = client.get_all(endpoint, {field: code})
    key = "CustomerCode" if endpoint == "Customers" else "SupplierCode"
    found = next((i for i in items if (i.get(key) or "").lower() == (code or "").lower()), None)
    if found is None:
        raise OrderError(f"{code} isn't in Unleashed.")
    return found


def _tax(client, party, revenue):
    """{"code", "rate"}: the customer's (`revenue`) or supplier's tax, none if not taxable."""
    if party.get("Taxable") is False:
        return {"code": "NONE", "rate": 0.0}
    code, rate = party.get("TaxCode"), party.get("TaxRate")
    if code is None and rate is None:
        return {"code": "NONE", "rate": 0.0}
    if rate is None or code is None:
        side = "CanApplyToRevenue" if revenue else "CanApplyToExpenses"
        taxes = [t for t in client.get_all("Taxes") if not t.get("Obsolete") and t.get(side, True)]
        match = next((t for t in taxes if (code and t.get("TaxCode") == code)
                      or (code is None and rate is not None and abs((t.get("TaxRate") or 0) - rate) < 1e-9)), None)
        if match is None:
            raise OrderError(f"The tax for {party.get('CustomerCode') or party.get('SupplierCode')} "
                             f"({code or rate}) isn't in Unleashed's tax list.")
        code, rate = match.get("TaxCode"), match.get("TaxRate") or 0.0
    return {"code": code, "rate": float(rate)}


def _currency(client, party, who):
    """The party's currency code, if it's the account's base currency (or neither says)."""
    code = (party.get("Currency") or {}).get("CurrencyCode")
    companies = client.get("Companies")
    items = companies.get("Items") if isinstance(companies, dict) else companies
    base = ((items or [{}])[0] or {}).get("BaseCurrencyCode")
    if code and base and code != base:
        raise OrderError(f"{who} is billed in {code}, not {base}. Orders in another currency need an "
                         "exchange rate, so make them in Unleashed.")
    return code or base


def _priced(lines, rate, taxable):
    """Lines with LineTotal and LineTax, and the totals: (lines, sub, tax)."""
    out = []
    for l in lines:
        total = money(l["qty"] * l["unit_price"])
        tax = money(total * rate) if taxable(l["product_code"]) else 0.0
        out.append(dict(l, line_total=total, line_tax=tax))
    sub = money(sum(l["line_total"] for l in out))
    tax = money(sum(l["line_tax"] for l in out))
    return out, sub, tax


def _taxable(products, field):
    """Whether a product is taxed (Unleashed's TaxableSales / TaxablePurchase; yes if unsaid)."""
    flags = {p.get("ProductCode"): p.get(field) for p in products}
    return lambda code: flags.get(code) is not False


def _check_lines(lines):
    if not lines:
        raise OrderError("Add at least one product.")
    for l in lines:
        if not l.get("product_code"):
            raise OrderError("Choose a product for each line.")
        if not l["qty"] or l["qty"] <= 0:
            raise OrderError(f"Enter a quantity for {l['product_code']}.")
        if l["unit_price"] is None or l["unit_price"] < 0:
            raise OrderError(f"Enter a price for {l['product_code']} (0 or more).")


def same_unit(a, b):
    """Whether two units of measure ({"Guid", "Name"}) are the same one."""
    a, b = a or {}, b or {}
    return bool((a.get("Guid") and a.get("Guid") == b.get("Guid")) or
                (a.get("Name") and (a.get("Name") or "").lower() == (b.get("Name") or "").lower()))


def purchase_unit(product):
    """The unit a product is bought in when that isn't its stock unit ({"Guid", "Name"}, as
    Unleashed's DefaultPurchasesUnitOfMeasure gives it); None when it's bought in its stock unit."""
    base, unit = product.get("UnitOfMeasure") or {}, product.get("DefaultPurchasesUnitOfMeasure") or {}
    if unit.get("Obsolete") or not (unit.get("Guid") or unit.get("Name")):
        return None
    return None if same_unit(unit, base) else {k: unit[k] for k in ("Guid", "Name") if unit.get(k)}


def purchasable_units(product):
    """Every unit a product can be bought in: [{"Guid", "Name", "stock"}], its stock unit first
    ("stock": True), then its default purchasing unit, then the other units Unleashed lists for
    it (AlternateUnitsOfMeasure) unless they're marked not for purchases. Obsolete ones are left out."""
    found = []

    def add(unit, stock=False):
        if not unit or unit.get("Obsolete") or not (unit.get("Guid") or unit.get("Name")):
            return
        if any(same_unit(unit, f) for f in found):
            return
        found.append(dict({k: unit[k] for k in ("Guid", "Name") if unit.get(k)}, stock=stock))

    add(product.get("UnitOfMeasure"), stock=True)
    add(product.get("DefaultPurchasesUnitOfMeasure"))
    for unit in product.get("AlternateUnitsOfMeasure") or []:
        if unit.get("ForPurchases") is not False:
            add(unit)
    return found


def _line_units(lines, products):
    """Each purchase order line with the unit it's ordered in: "unit" {"Guid", "Name"} to send, or
    None for the product's stock unit (sent without one, Unleashed takes stock units). The unit is
    the one chosen ("unit_name") or, when none was, the product's purchasing unit; a line already on
    the order with none chosen keeps its own ("unit" left out, "unit_default" what a new one gets)."""
    by_code = {p.get("ProductCode"): p for p in products}
    out = []
    for l in lines:
        product = by_code.get(l["product_code"]) or {}
        default = purchase_unit(product)
        chosen = (l.get("unit_name") or "").strip()
        if not chosen:
            out.append(dict(l, unit_default=default) if l.get("guid") else dict(l, unit=default))
            continue
        match = next((u for u in purchasable_units(product) if (u.get("Name") or "").lower() == chosen.lower()), None)
        if match is None:
            raise OrderError(f"{l['product_code']} isn't bought by the {chosen} in Unleashed: choose one of its units.")
        out.append(dict(l, unit=None if match["stock"] else {k: match[k] for k in ("Guid", "Name") if match.get(k)}))
    return out


def ordered(line):
    """A purchase order line's quantity in the unit it was ordered in (PurchaseUnitOrderQuantity
    beside OrderQuantity in stock units; the same when it's ordered in its stock unit)."""
    bought = line.get("PurchaseUnitOrderQuantity")
    return float(bought if bought is not None else line.get("OrderQuantity") or 0)


def taken_in(line):
    got = line.get("PurchaseUnitReceiptQuantity")
    return float(got if got is not None else line.get("ReceiptQuantity") or 0)


def in_purchase_unit(line):
    """Whether the line is in a purchasing unit other than the product's stock unit."""
    bought = line.get("PurchaseUnitOrderQuantity")
    return bought is not None and abs(float(bought) - float(line.get("OrderQuantity") or 0)) > TOLERANCE


def _price(line):
    """A line's price per unit ordered. Which unit Unleashed's UnitPrice is per isn't documented for a
    line in a purchasing unit, so there it's the line's total over the quantity ordered."""
    if not in_purchase_unit(line):
        return float(line.get("UnitPrice") or 0)
    qty, off = ordered(line), 1 - float(line.get("DiscountRate") or 0)
    return float(line.get("LineTotal") or 0) / qty / off if qty and off else 0.0


def _same_lines(doc_lines, wanted):
    """Whether Unleashed's lines are the ones wanted (product, quantity, price): the quantity in
    the unit ordered, and the price by the unit price or, for a line in a purchasing unit, the
    line's total."""
    def key(code, qty, price):
        return (code, round(float(qty or 0), 3), round(float(price or 0), 3))
    have = sorted(key((l.get("Product") or {}).get("ProductCode"), ordered(l), _price(l))
                  for l in doc_lines or [])
    want = sorted(key(l["product_code"], l["qty"], l["unit_price"]) for l in wanted)
    return len(have) == len(want) and all(
        h[0] == w[0] and abs(h[1] - w[1]) <= TOLERANCE and
        (abs(h[2] - w[2]) <= 0.005 or abs(h[1] * h[2] - w[1] * w[2]) <= 0.011) for h, w in zip(have, want))


def _status(doc):
    return doc.get("OrderStatus") or ""


# A sales order's lines show their batches only when asked for them (GET ...?serialBatch=true).
SERIAL_BATCH = {"serialBatch": "true"}


def _get(client, endpoint, guid):
    client.clear_cache()
    try:
        doc = client.get(f"{endpoint}/{guid}", SERIAL_BATCH if endpoint == "SalesOrders" else None)
    except UnleashedError as e:
        if e.status_code == 404:
            return None
        raise
    return doc if isinstance(doc, dict) and doc.get("Guid") else None


# ---------------------------------------------------------------- batches in stock

def batch_levels(client, codes):
    """{(warehouse, product code, batch number): (quantity, expiry)} in stock now, read from
    Unleashed itself, for `codes`."""
    client.clear_cache()
    out = {}
    for b in client.get_all("BatchNumbers", {}):
        code = b.get("ProductCode") or (b.get("Product") or {}).get("ProductCode")
        if code not in codes:
            continue
        w = b.get("WarehouseCode") or b.get("Warehouse")
        w = w.get("WarehouseCode") if isinstance(w, dict) else w
        number = b.get("Number") or b.get("BatchNumber")
        qty, expiry = out.get((w, code, number), (0.0, None))
        out[(w, code, number)] = (qty + float(b.get("Quantity") or 0), expiry or b.get("ExpiryDate"))
    return out


def batch_shortfall(client, warehouse, wanted, levels=None):
    """Why batches can't be taken out of `warehouse`, in words, or None: `wanted` [(product code,
    batch number, quantity)], the same batch on several lines counted together. A batch must be
    in Unleashed, in that warehouse, with that much in stock. (Unleashed itself takes a batch it
    doesn't have without a word, and allocates nothing.)"""
    need = {}
    for code, number, qty in wanted:
        if number:
            need[(code, number)] = need.get((code, number), 0.0) + float(qty or 0)
    if not need:
        return None
    levels = levels if levels is not None else batch_levels(client, {code for code, _ in need})
    for (code, number), qty in need.items():
        have = levels.get((warehouse, code, number), (0.0, None))[0]
        if have <= TOLERANCE:
            elsewhere = sorted(w for (w, c, n), (q, _) in levels.items() if c == code and n == number and q > TOLERANCE)
            return (f"Batch {number} of {code} isn't in stock in {warehouse}"
                    + (f" (it's in {', '.join(elsewhere)})" if elsewhere else "") + ". Choose a batch that's there.")
        if have + TOLERANCE < qty:
            return f"Batch {number} of {code} has only {have:g} in {warehouse}, not {qty:g}. Take the rest from another batch."
    return None


# ---------------------------------------------------------------- sales orders

def create_sales_order(client, order, products):
    """Make a parked sales order. `order`: {"customer", "warehouse", "order_date",
    "required_date", "reference", "comments", "lines": [{"product_code", "qty",
    "unit_price"}]}. Returns the order as Unleashed holds it."""
    _check_lines(order["lines"])
    customer = _one(client, "Customers", "customerCode", order["customer"])
    tax = _tax(client, customer, revenue=True)
    currency = _currency(client, customer, customer.get("CustomerName") or order["customer"])
    lines, sub, tax_total = _priced(order["lines"], tax["rate"], _taxable(products, "TaxableSales"))
    guid = str(uuid.uuid4())
    body = {
        "Guid": guid, "OrderStatus": "Parked", "OrderDate": body_date(order["order_date"]),
        "RequiredDate": body_date(order["required_date"]) if order.get("required_date") else None,
        "Customer": {"CustomerCode": customer["CustomerCode"]}, "Warehouse": {"WarehouseCode": order["warehouse"]},
        "Currency": {"CurrencyCode": currency}, "ExchangeRate": 1.0,
        "Tax": {"TaxCode": tax["code"], "TaxRate": tax["rate"]}, "TaxRate": tax["rate"],
        "CustomerRef": order.get("reference") or None, "Comments": order.get("comments") or None,
        "SalesOrderLines": [{"Guid": str(uuid.uuid4()), "LineNumber": i, "Product": {"ProductCode": l["product_code"]},
                             "OrderQuantity": l["qty"], "UnitPrice": l["unit_price"], "LineTotal": l["line_total"],
                             "LineTax": l["line_tax"], "DiscountRate": 0, "Comments": l.get("comments") or None}
                            for i, l in enumerate(lines, 1)],
        "SubTotal": sub, "TaxTotal": tax_total, "Total": money(sub + tax_total),
    }
    client.post(f"SalesOrders/{guid}", body)
    made = _get(client, "SalesOrders", guid)
    if made is None:
        raise OrderError("Unleashed took the order, but reading it back failed. It shows under Sales after the "
                         "next sync; check it there before making it again.")
    if not _same_lines(made.get("SalesOrderLines"), order["lines"]):
        raise OrderError(f"Unleashed made {made.get('OrderNumber')} but its lines aren't as entered. Open it and "
                         "check them before completing it.")
    return made


def update_sales_order(client, guid, order, products):
    """Change an open sales order: its warehouse, dates, reference, comments and lines
    (`order` as for create, with each kept line's "guid"). The customer can't change."""
    _check_lines(order["lines"])
    current = _get(client, "SalesOrders", guid)
    if current is None:
        raise OrderError("That sales order isn't in Unleashed any more.")
    number = current.get("OrderNumber")
    if _status(current) not in OPEN_SALES:
        raise OrderError(f"{number} is {_status(current).lower()}, so it can't be changed.")
    customer = (current.get("Customer") or {}).get("CustomerCode")
    if order.get("customer") and order["customer"] != customer:
        raise OrderError("The customer of an order can't be changed. Delete it and make a new one.")
    rate = (current.get("Tax") or {}).get("TaxRate")
    rate = float(current.get("TaxRate") if rate is None else rate or 0)

    # The header: the order as it is, with the changes (a field left out is blanked).
    body = writable(current)
    body.update({"OrderDate": body_date(order["order_date"]),
                 "RequiredDate": body_date(order["required_date"]) if order.get("required_date") else None,
                 "Warehouse": {"WarehouseCode": order["warehouse"]},
                 "CustomerRef": order.get("reference") or None, "Comments": order.get("comments") or None})
    client.put(f"SalesOrders/{guid}", body)
    _change_lines(client, f"SalesOrders/{guid}", current.get("SalesOrderLines") or [], order["lines"], rate,
                  _taxable(products, "TaxableSales"), sales=True)
    changed = _get(client, "SalesOrders", guid)
    if changed is None or not _same_lines(changed.get("SalesOrderLines"), order["lines"]):
        raise OrderError(f"Unleashed didn't keep all the changes to {number}. Open it and check its lines.")
    return changed


def _change_lines(client, path, current, wanted, rate, taxable, sales):
    """Add, change and remove lines (each wanted line with "guid" when it's a current one):
    new lines first, so an order is never left without one. A purchase order's lines carry the
    unit they're in (_line_units)."""
    by_guid = {l.get("Guid"): l for l in current if l.get("Guid")}

    def replaced(l):
        old = by_guid.get(l.get("guid"))
        if old is None:
            return l
        # A line's product can't be changed: a line given another product replaces it.
        if (old.get("Product") or {}).get("ProductCode") != l["product_code"]:
            return dict(l, guid=None, unit=l["unit"] if "unit" in l else l.get("unit_default"))
        if sales:
            return l
        was = old.get("UnitOfMeasure") if in_purchase_unit(old) else None
        unit = l["unit"] if "unit" in l else ({k: was[k] for k in ("Guid", "Name") if was.get(k)} if was else None)
        comments = l["comments"] if "comments" in l else old.get("Comments")
        # Nor can its unit: a line given another unit is taken off and put on again in that one.
        if (unit is None) != (was is None) or (unit and not same_unit(unit, was)):
            return dict(l, guid=None, unit=unit, comments=comments)
        # And which unit a changed quantity would be read in isn't documented: a changed line in a
        # purchasing unit is taken off and put on again in that unit.
        if was and (abs(ordered(old) - l["qty"]) > TOLERANCE or abs(_price(old) - l["unit_price"]) > 0.005
                    or (comments or None) != (old.get("Comments") or None)):
            return dict(l, guid=None, unit=unit, comments=comments)
        return l

    wanted = [replaced(l) for l in wanted]
    kept = {l["guid"] for l in wanted if l.get("guid")}
    unknown = kept - set(by_guid)
    if unknown:
        raise OrderError("A line changed in Unleashed since this page was opened. Reload it and try again.")
    priced, _, _ = _priced(wanted, rate, taxable)
    next_number = max([l.get("LineNumber") or 0 for l in current] or [0]) + 1
    for l in priced:
        if l.get("guid"):
            continue
        body = {"Guid": str(uuid.uuid4()), "LineNumber": next_number, "Product": {"ProductCode": l["product_code"]},
                "OrderQuantity": l["qty"], "UnitPrice": l["unit_price"], "LineTotal": l["line_total"],
                "LineTax": l["line_tax"], "DiscountRate": 0, "Comments": l.get("comments") or None}
        if l.get("unit") and not sales:
            body["UnitOfMeasure"] = l["unit"]
        next_number += 1
        client.post(f"{path}/Lines", body)
    for l in priced:
        old = by_guid.get(l.get("guid"))
        if old is None:
            continue
        comments = l["comments"] if "comments" in l else old.get("Comments")
        if not sales and in_purchase_unit(old):
            continue  # unchanged (a changed one was replaced above)
        if abs((old.get("OrderQuantity") or 0) - l["qty"]) <= TOLERANCE and \
                abs((old.get("UnitPrice") or 0) - l["unit_price"]) <= 0.00005 and (comments or None) == (old.get("Comments") or None):
            continue
        body = {"Guid": l["guid"], "OrderQuantity": l["qty"], "UnitPrice": l["unit_price"], "LineTotal": l["line_total"],
                "LineTax": l["line_tax"], "DiscountRate": old.get("DiscountRate") or 0,
                "Comments": comments or None}
        if not sales:
            body["ReceiptQuantity"] = old.get("ReceiptQuantity")
        client.put(f"{path}/Lines/{l['guid']}", body)
    for line_guid in set(by_guid) - kept:
        client.delete(f"{path}/Lines/{line_guid}")


def set_sales_batches(client, guid, batches, current=None):
    """Put the batches on an open sales order's lines, without completing it: `batches` {line
    guid: [{"number", "qty"}]}, each line's adding up to its quantity. Read back: an OrderError
    when Unleashed didn't keep them as given. Returns the order as Unleashed holds it."""
    current = current or _get(client, "SalesOrders", guid)
    if current is None:
        raise OrderError("That sales order isn't in Unleashed any more.")
    number = current.get("OrderNumber")
    if _status(current) not in OPEN_SALES:
        raise OrderError(f"{number} is {_status(current).lower()}, so its batches can't be changed.")
    lines = {l.get("Guid"): l for l in current.get("SalesOrderLines") or []}
    for line_guid, chosen in (batches or {}).items():
        line = lines.get(line_guid)
        if line is None:
            raise OrderError(f"A line of {number} changed in Unleashed since this page was opened. Reload it.")
        code = (line.get("Product") or {}).get("ProductCode")
        if abs(sum(b["qty"] for b in chosen) - (line.get("OrderQuantity") or 0)) > TOLERANCE:
            raise OrderError(f"The batches for {code} add up to {sum(b['qty'] for b in chosen):g}, "
                             f"not the {line.get('OrderQuantity'):g} on the order.")
    warehouse = (current.get("Warehouse") or {}).get("WarehouseCode")
    problem = batch_shortfall(client, warehouse, [((lines[g].get("Product") or {}).get("ProductCode"), b["number"], b["qty"])
                                                  for g, chosen in (batches or {}).items() for b in chosen])
    if problem:
        raise OrderError(problem)
    for line_guid, chosen in (batches or {}).items():
        line = lines[line_guid]
        # The line's Guid goes in the body as well as the URI, or Unleashed refuses it ("Object line
        # guid and parameter line guid do not match").
        client.put(f"SalesOrders/{guid}/Lines/{line_guid}", {
            "Guid": line_guid, "OrderQuantity": line.get("OrderQuantity"), "UnitPrice": line.get("UnitPrice"),
            "DiscountRate": line.get("DiscountRate") or 0, "Comments": line.get("Comments"),
            "BatchNumbers": [{"Number": b["number"], "Quantity": b["qty"]} for b in chosen]}, SERIAL_BATCH)
    ready = _get(client, "SalesOrders", guid) or {}
    if batches:
        for l in ready.get("SalesOrderLines") or []:
            chosen = batches.get(l.get("Guid"))
            if chosen and sorted(
                    (b.get("Number"), round(float(b.get("Quantity") or 0), 3)) for b in l.get("BatchNumbers") or []) != \
                    sorted((b["number"], round(b["qty"], 3)) for b in chosen):
                raise OrderError(f"Unleashed didn't keep the batches for {(l.get('Product') or {}).get('ProductCode')} "
                                 f"on {number}. Check them and try again.")
    return ready


def complete_sales_order(client, guid, batches=None):
    """Complete an open sales order, so its stock goes out. `batches`: {line guid: [{"number",
    "qty"}]} for batch-tracked products, set on the lines first and read back. Returns the
    order as Unleashed holds it."""
    current = _get(client, "SalesOrders", guid)
    if current is None:
        raise OrderError("That sales order isn't in Unleashed any more.")
    number = current.get("OrderNumber")
    if _status(current) == "Completed":
        return current
    if _status(current) not in OPEN_SALES:
        raise OrderError(f"{number} is {_status(current).lower()}, so it can't be completed.")
    if batches:
        try:
            set_sales_batches(client, guid, batches, current)
        except OrderError as e:
            raise OrderError(f"{e} It wasn't completed.") from None
    client.post(f"SalesOrders/{guid}/Complete", {})
    done = _get(client, "SalesOrders", guid) or {}
    if _status(done) != "Completed":
        raise OrderError(f"Unleashed didn't complete {number} (it's {_status(done).lower() or 'without a status'}). "
                         "Nothing left stock.")
    return done


def delete_sales_order(client, guid):
    current = _get(client, "SalesOrders", guid)
    if current is None or _status(current) == "Deleted":
        return
    if _status(current) != "Parked":
        raise OrderError(f"{current.get('OrderNumber')} is {_status(current).lower()}. Only a parked order can be "
                         "deleted.")
    client.delete(f"SalesOrders/{guid}")
    after = _get(client, "SalesOrders", guid)
    if after is not None and _status(after) != "Deleted":
        raise OrderError(f"Unleashed didn't delete {current.get('OrderNumber')}.")


# ---------------------------------------------------------------- purchase orders

def create_purchase_order(client, order, products, place=True):
    """Make a purchase order, placed (or parked). `order`: {"supplier", "warehouse",
    "order_date", "delivery_date", "reference", "comments", "lines": [{"product_code",
    "qty", "unit_price"}]}. Returns the order as Unleashed holds it."""
    _check_lines(order["lines"])
    # Each line in the unit chosen, or else the one the product is bought in: left out, Unleashed
    # takes the quantity as stock units ("If not provided, defaults to the product's base unit").
    wanted = _line_units(order["lines"], products)
    supplier = _one(client, "Suppliers", "supplierCode", order["supplier"])
    tax = _tax(client, supplier, revenue=False)
    currency = _currency(client, supplier, supplier.get("SupplierName") or order["supplier"])
    lines, sub, tax_total = _priced(wanted, tax["rate"], _taxable(products, "TaxablePurchase"))
    guid = str(uuid.uuid4())
    body = {
        "Guid": guid, "OrderStatus": "Placed" if place else "Parked", "OrderDate": body_date(order["order_date"]),
        "DeliveryDate": body_date(order["delivery_date"]) if order.get("delivery_date") else None,
        "Supplier": {"SupplierCode": supplier["SupplierCode"]}, "Warehouse": {"WarehouseCode": order["warehouse"]},
        "Currency": {"CurrencyCode": currency}, "ExchangeRate": 1.0,
        "Tax": {"TaxCode": tax["code"], "TaxRate": tax["rate"]}, "TaxCode": tax["code"], "TaxRate": tax["rate"],
        "SupplierRef": order.get("reference") or None, "Comments": order.get("comments") or None,
        "PurchaseOrderLines": [{"Guid": str(uuid.uuid4()), "LineNumber": i, "Product": {"ProductCode": l["product_code"]},
                                "OrderQuantity": l["qty"], "UnitPrice": l["unit_price"], "LineTotal": l["line_total"],
                                "LineTax": l["line_tax"], "DiscountRate": 0, "Comments": l.get("comments") or None,
                                **({"UnitOfMeasure": l["unit"]} if l.get("unit") else {})}
                               for i, l in enumerate(lines, 1)],
        "SubTotal": sub, "TaxTotal": tax_total, "Total": money(sub + tax_total),
    }
    client.post(f"PurchaseOrders/{guid}", body)
    made = _get(client, "PurchaseOrders", guid)
    if made is None:
        raise OrderError("Unleashed took the purchase order, but reading it back failed. It shows under Purchases "
                         "after the next sync; check it there before making it again.")
    if not _same_lines(made.get("PurchaseOrderLines"), order["lines"]):
        raise OrderError(f"Unleashed made {made.get('OrderNumber')} but its lines aren't as entered. Open it and "
                         "check them before receiving it.")
    wrong = _wrong_units(made.get("PurchaseOrderLines"), wanted, products)
    if wrong:
        raise OrderError(f"Unleashed made {made.get('OrderNumber')}, but not in the unit chosen for {', '.join(wrong)}. "
                         "Open it and check its quantities before receiving it.")
    return made


def _wrong_units(doc_lines, wanted, products):
    """The products with a line in a unit none of their wanted lines is in (when Unleashed says
    which unit a line is in). A line without "unit" is checked as its stock unit."""
    stock = {p.get("ProductCode"): p.get("UnitOfMeasure") or {} for p in products}
    want = {}
    for l in wanted:
        if "unit" in l:
            want.setdefault(l["product_code"], []).append(l["unit"] or stock.get(l["product_code"]) or {})
    wrong = []
    for l in doc_lines or []:
        code, got = (l.get("Product") or {}).get("ProductCode"), l.get("UnitOfMeasure") or {}
        if code in want and (got.get("Guid") or got.get("Name")) and not any(same_unit(w, got) for w in want[code]) \
                and code not in wrong:
            wrong.append(code)
    return wrong


def update_purchase_order(client, guid, order, products, place=None):
    """Change an open purchase order (as update_sales_order). `place`: True places a parked
    one, None leaves its status."""
    _check_lines(order["lines"])
    current = _get(client, "PurchaseOrders", guid)
    if current is None:
        raise OrderError("That purchase order isn't in Unleashed any more.")
    number = current.get("OrderNumber")
    if _status(current) not in OPEN_PURCHASES:
        raise OrderError(f"{number} is {_status(current).lower()}, so it can't be changed.")
    supplier = (current.get("Supplier") or {}).get("SupplierCode")
    if order.get("supplier") and order["supplier"] != supplier:
        raise OrderError("The supplier of a purchase order can't be changed. Delete it and make a new one.")
    rate = (current.get("Tax") or {}).get("TaxRate")
    rate = float(current.get("TaxRate") if rate is None else rate or 0)
    body = writable(current)
    body.update({"OrderDate": body_date(order["order_date"]),
                 "DeliveryDate": body_date(order["delivery_date"]) if order.get("delivery_date") else None,
                 "Warehouse": {"WarehouseCode": order["warehouse"]},
                 "SupplierRef": order.get("reference") or None, "Comments": order.get("comments") or None})
    if place:
        body["OrderStatus"] = "Placed"
    wanted = _line_units(order["lines"], products)
    client.put(f"PurchaseOrders/{guid}", body)
    _change_lines(client, f"PurchaseOrders/{guid}", current.get("PurchaseOrderLines") or [], wanted, rate,
                  _taxable(products, "TaxablePurchase"), sales=False)
    changed = _get(client, "PurchaseOrders", guid)
    if changed is None or not _same_lines(changed.get("PurchaseOrderLines"), order["lines"]):
        raise OrderError(f"Unleashed didn't keep all the changes to {number}. Open it and check its lines.")
    wrong = _wrong_units(changed.get("PurchaseOrderLines"), wanted, products)
    if wrong:
        raise OrderError(f"Unleashed changed {number}, but not in the unit chosen for {', '.join(wrong)}. "
                         "Open it and check its quantities before receiving it.")
    return changed


def receive_purchase_order(client, guid, receipts, complete=False):
    """Receive a purchase order's delivery into stock. `receipts`: {line guid: {"qty": total
    received, "batches": [{"number", "qty", "expiry"}]}} (batches for batch-tracked
    products). The quantities are set on the lines and read back before the receipt is
    posted. `complete`: also complete it (once every line is received in full)."""
    current = _get(client, "PurchaseOrders", guid)
    if current is None:
        raise OrderError("That purchase order isn't in Unleashed any more.")
    number = current.get("OrderNumber")
    if _status(current) not in OPEN_PURCHASES:
        raise OrderError(f"{number} is {_status(current).lower()}, so it can't be received.")
    lines = {l.get("Guid"): l for l in current.get("PurchaseOrderLines") or []}
    if not any(r["qty"] > 0 for r in receipts.values()):
        raise OrderError("Enter how much of at least one product arrived.")
    if _status(current) == "Parked":  # a parked order is placed before it's received
        body = writable(current)
        body["OrderStatus"] = "Placed"
        client.put(f"PurchaseOrders/{guid}", body)
    for line_guid, r in receipts.items():
        line = lines.get(line_guid)
        if line is None:
            raise OrderError(f"A line of {number} changed in Unleashed since this page was opened. Reload it.")
        code = (line.get("Product") or {}).get("ProductCode")
        # Quantities here are in the unit the line was ordered in (cases, for a product bought by the case).
        if r["qty"] < 0 or r["qty"] > ordered(line) + TOLERANCE:
            raise OrderError(f"{code}: receive between 0 and the {ordered(line):g} ordered. "
                             "To receive more, change the order first.")
        if r.get("batches") and abs(sum(b["qty"] for b in r["batches"]) - r["qty"]) > TOLERANCE:
            raise OrderError(f"The batches for {code} add up to {sum(b['qty'] for b in r['batches']):g}, "
                             f"not the {r['qty']:g} received.")
        extra = {"LineTax": line.get("LineTax") or 0, "DiscountRate": line.get("DiscountRate") or 0,
                 "Comments": line.get("Comments"), "LineTotal": line.get("LineTotal")}
        if r.get("batches"):
            extra["PendingBatchNumbers"] = [{"Number": b["number"], "Quantity": b["qty"],
                                             "ExpiryDate": body_date(b["expiry"]) if b.get("expiry") else None}
                                            for b in r["batches"]]
        path = f"PurchaseOrders/{guid}/Lines/{line_guid}"
        if not in_purchase_unit(line):
            client.put(path, {"Guid": line_guid, "OrderQuantity": line.get("OrderQuantity"), "UnitPrice": line.get("UnitPrice"),
                              "ReceiptQuantity": r["qty"], **extra})
            continue
        # A line in a purchasing unit. The reference says a new line's quantities are read in that
        # unit; for a change to an existing line it doesn't say. So: send them in the purchasing
        # unit, read the line back, and if Unleashed took them as stock units (the order quantity
        # moved), send them in stock units instead, which also puts the order quantity back.
        per = float(line.get("OrderQuantity") or 0) / ordered(line)  # stock units in one, from the line itself
        client.put(path, {"Guid": line_guid, "OrderQuantity": ordered(line), "UnitPrice": round(_price(line), 4),
                          "ReceiptQuantity": r["qty"], **extra})
        if not _received_as(_line(client, guid, line_guid), line, r["qty"]):
            client.put(path, {"Guid": line_guid, "OrderQuantity": line.get("OrderQuantity"), "UnitPrice": line.get("UnitPrice"),
                              "ReceiptQuantity": round(r["qty"] * per, 4), **extra})
            if not _received_as(_line(client, guid, line_guid), line, r["qty"]):
                raise OrderError(f"Unleashed didn't keep the quantity received for {code} on {number} "
                                 f"({line.get('UnitOfMeasure', {}).get('Name') or 'its purchasing unit'}), so nothing was "
                                 "received. Open the order in Unleashed and check that line's quantity before trying again.")
    ready = _get(client, "PurchaseOrders", guid) or {}
    for l in ready.get("PurchaseOrderLines") or []:
        r = receipts.get(l.get("Guid"))
        if r and abs(taken_in(l) - r["qty"]) > TOLERANCE:
            raise OrderError(f"Unleashed didn't keep the quantity received for "
                             f"{(l.get('Product') or {}).get('ProductCode')} on {number}, so nothing was received. "
                             "Check it and try again.")
    client.post(f"PurchaseOrders/{guid}/Receipt", {})
    received = _get(client, "PurchaseOrders", guid) or {}
    if _status(received) not in RECEIVED_PURCHASES + ("Complete",):
        raise OrderError(f"Unleashed didn't receive {number} (it's {_status(received).lower() or 'without a status'}).")
    if complete:
        return complete_purchase_order(client, guid)
    return received


def _line(client, guid, line_guid):
    """One line of a purchase order as Unleashed holds it now."""
    order = _get(client, "PurchaseOrders", guid) or {}
    return next((l for l in order.get("PurchaseOrderLines") or [] if l.get("Guid") == line_guid), {})


def _received_as(now, before, qty):
    """Whether the line still orders what it did and now has `qty` (in its purchasing unit) to receive."""
    return abs(ordered(now) - ordered(before)) <= TOLERANCE and \
        abs(float(now.get("OrderQuantity") or 0) - float(before.get("OrderQuantity") or 0)) <= TOLERANCE and \
        abs(taken_in(now) - qty) <= TOLERANCE


def complete_purchase_order(client, guid):
    current = _get(client, "PurchaseOrders", guid)
    if current is None:
        raise OrderError("That purchase order isn't in Unleashed any more.")
    if _status(current) == "Complete":
        return current
    if _status(current) not in RECEIVED_PURCHASES:
        raise OrderError(f"{current.get('OrderNumber')} is {_status(current).lower()}: receive it before completing it.")
    client.post(f"PurchaseOrders/{guid}/Complete", {})
    done = _get(client, "PurchaseOrders", guid) or {}
    if _status(done) != "Complete":
        raise OrderError(f"Unleashed didn't complete {current.get('OrderNumber')} "
                         f"(it's {_status(done).lower() or 'without a status'}).")
    return done


def delete_purchase_order(client, guid):
    current = _get(client, "PurchaseOrders", guid)
    if current is None or _status(current) == "Deleted":
        return
    if _status(current) not in OPEN_PURCHASES:
        raise OrderError(f"{current.get('OrderNumber')} is {_status(current).lower()}, so it can't be deleted.")
    client.delete(f"PurchaseOrders/{guid}")
    after = _get(client, "PurchaseOrders", guid)
    if after is not None and _status(after) != "Deleted":
        raise OrderError(f"Unleashed didn't delete {current.get('OrderNumber')}.")


# ---------------------------------------------------------------- credit notes (customer returns)

def create_credit(client, credit, complete=False):
    """Make a free-entry credit note (the only kind Unleashed's API makes), and complete it if
    asked: lines marked "return" go back into stock then. `credit`: {"customer", "warehouse",
    "date", "reference", "comments", "lines": [{"product_code", "qty", "price", "reason",
    "return", "batches": [{"number", "qty", "expiry"}]}]}. Returns it as Unleashed holds it."""
    lines = [l for l in credit["lines"] if l["qty"] > 0]
    if not lines:
        raise OrderError("Enter how much of at least one product is credited.")
    for l in lines:
        if l["price"] is None or l["price"] < 0:
            raise OrderError(f"Enter the credit price for {l['product_code']} (0 or more).")
        if l.get("batches") and abs(sum(b["qty"] for b in l["batches"]) - l["qty"]) > TOLERANCE:
            raise OrderError(f"The batches for {l['product_code']} add up to {sum(b['qty'] for b in l['batches']):g}, "
                             f"not the {l['qty']:g} coming back.")
    customer = _one(client, "Customers", "customerCode", credit["customer"])
    _currency(client, customer, customer.get("CustomerName") or credit["customer"])
    body = {
        "CreditDate": body_date(credit["date"]), "ExchangeRate": 1.0,
        "Customer": {"CustomerCode": customer["CustomerCode"]}, "Warehouse": {"WarehouseCode": credit["warehouse"]},
        "Reference": credit.get("reference") or None, "Comments": credit.get("comments") or None,
        "CreditLines": [dict({"Product": {"ProductCode": l["product_code"]}, "CreditQuantity": l["qty"],
                              "CreditPrice": l["price"], "Reason": (l.get("reason") or "Return")[:100],
                              "Return": bool(l.get("return")), "Comments": None},
                             **({"BatchNumbers": [{"Number": b["number"], "Quantity": b["qty"],
                                                   "ExpiryDate": body_date(b["expiry"]) if b.get("expiry") else None}
                                                  for b in l["batches"]]} if l.get("batches") else {}))
                        for l in lines],
    }
    made = client.post("CreditNotes/FreeCredit", body)
    guid = made.get("Guid") if isinstance(made, dict) else None
    if not guid:
        raise OrderError("Unleashed took the credit note but didn't say which one it is. It shows under Credit notes "
                         "after the next sync; check it there before making it again.")
    held = _get(client, "CreditNotes", guid) or {}
    number = held.get("CreditNumber") or "the credit note"
    have = sorted(((l.get("Product") or {}).get("ProductCode"), round(float(l.get("CreditQuantity") or 0), 3),
                   round(float(l.get("CreditPrice") or 0), 3), bool(l.get("Return", l.get("ReturnToStock"))))
                  for l in held.get("CreditLines") or [])
    want = sorted((l["product_code"], round(l["qty"], 3), round(l["price"], 3), bool(l.get("return"))) for l in lines)
    if have != want:
        raise OrderError(f"Unleashed made {number} but its lines aren't as entered, so it was left parked. Open it and "
                         "check it before completing it.")
    return complete_credit(client, guid) if complete else held


def complete_credit(client, guid):
    current = _get(client, "CreditNotes", guid)
    if current is None:
        raise OrderError("That credit note isn't in Unleashed any more.")
    status = current.get("CreditStatus") or current.get("Status") or ""
    number = current.get("CreditNumber")
    if status.lower() in ("completed", "complete"):
        return current
    if status != "Parked":
        raise OrderError(f"{number} is {status.lower()}, so it can't be completed.")
    client.post(f"CreditNotes/{guid}/Complete", {})
    done = _get(client, "CreditNotes", guid) or {}
    now = done.get("CreditStatus") or done.get("Status") or ""
    if now.lower() not in ("completed", "complete"):
        raise OrderError(f"Unleashed didn't complete {number} (it's {now.lower() or 'without a status'}). It's left "
                         "parked: nothing went back into stock.")
    return done


def delete_credit(client, guid):
    current = _get(client, "CreditNotes", guid)
    status = (current or {}).get("CreditStatus") or (current or {}).get("Status") or ""
    if current is None or status == "Deleted":
        return
    if status != "Parked":
        raise OrderError(f"{current.get('CreditNumber')} is {status.lower()}. Only a parked credit can be deleted.")
    client.delete(f"CreditNotes/{guid}")
    after = _get(client, "CreditNotes", guid)
    if after is not None and (after.get("CreditStatus") or after.get("Status")) != "Deleted":
        raise OrderError(f"Unleashed didn't delete {current.get('CreditNumber')}.")


# ---------------------------------------------------------------- supplier returns

def _return_lines_by_product(doc):
    """{(product code, nth time on the order): line} for a supplier return's lines."""
    seen, out = {}, {}
    for l in sorted(doc.get("SupplierReturnLines") or [], key=lambda l: l.get("LineNumber") or 0):
        code = (l.get("Product") or {}).get("ProductCode")
        n = seen.get(code, 0)
        seen[code] = n + 1
        out[(code, n)] = l
    return out


def create_supplier_return(client, po_number, ret, complete=False, warehouse=None):
    """Send stock from a completed purchase order back to its supplier. `ret`: {"date",
    "reference", "comments", "lines": {(product code, nth on the order): {"qty", "price",
    "reason", "batches": [{"number", "qty"}]}}}; lines not given aren't returned. Unleashed
    makes the return from the order (parked), then each line's quantity, price and reason,
    and the batches, are set and read back before it's completed (if asked). With `warehouse`
    (the order's), the batches are checked to be there, with that much, before anything's made."""
    going = {k: v for k, v in ret["lines"].items() if v["qty"] > 0}
    if not going:
        raise OrderError("Enter how much of at least one product goes back.")
    for (code, _), v in going.items():
        if v.get("batches") and abs(sum(b["qty"] for b in v["batches"]) - v["qty"]) > TOLERANCE:
            raise OrderError(f"The batches for {code} add up to {sum(b['qty'] for b in v['batches']):g}, "
                             f"not the {v['qty']:g} going back.")
    if warehouse:
        problem = batch_shortfall(client, warehouse, [(code, b["number"], b["qty"]) for (code, _), v in going.items()
                                                      for b in v.get("batches") or []])
        if problem:
            raise OrderError(problem)
    made = client.post("SupplierReturns", {"PurchaseOrder": {"OrderNumber": po_number}})
    guid = made.get("Guid") if isinstance(made, dict) else None
    if not guid:
        raise OrderError("Unleashed took the supplier return but didn't say which one it is. It shows under Supplier "
                         "returns after the next sync; check it there before making it again.")
    doc = _get(client, "SupplierReturns", guid) or {}
    number = doc.get("SupplierReturnNumber") or "The supplier return"
    try:
        body = {"Comments": ret.get("comments") or None, "SupplierRef": ret.get("reference") or None,
                "ReturnDate": body_date(ret["date"]),
                "Warehouse": {"WarehouseCode": (doc.get("Warehouse") or {}).get("WarehouseCode")}}
        client.put(f"SupplierReturns/{guid}", body)
        lines = _return_lines_by_product(doc)
        missing = [code for code, _ in going if not any(k[0] == code for k in lines)]
        if missing:
            raise OrderError(f"{number} has no line for {', '.join(missing)}.")
        for key, line in lines.items():
            v = going.get(key)
            if v is None:
                client.delete(f"SupplierReturns/{guid}/Lines/{line.get('Guid')}")
                continue
            if v["qty"] > (line.get("OrderQuantity") or 0) + TOLERANCE:
                raise OrderError(f"{key[0]}: only {line.get('OrderQuantity'):g} were ordered.")
            client.put(f"SupplierReturns/{guid}/Lines/{line.get('Guid')}", {
                "Guid": line.get("Guid"), "PurchaseUnitReturnQuantity": v["qty"], "ReturnPrice": v["price"],
                "ReturnCost": line.get("ReturnCost"), "ReturnReason": v.get("reason") or "Return",
                "ReturnToSupplier": True, "Comments": line.get("Comments")})
        batches = [{"Product": {"ProductCode": code}, "Batches": [{"BatchNumber": b["number"], "Quantity": b["qty"]}
                                                                  for b in v["batches"]]}
                   for (code, _), v in going.items() if v.get("batches")]
        if batches:
            client.post(f"SupplierReturns/{guid}/ProductTracking", {"ProductBatches": batches})
        client.clear_cache()
        held = client.get(f"SupplierReturns/{guid}", {"serialBatch": "true"})
        kept = _return_lines_by_product(held)
        for key, v in going.items():
            line = kept.get(key) or {}
            qty = line.get("ReturnQuantity") if line.get("ReturnQuantity") is not None else line.get("PurchaseUnitReturnQuantity")
            if abs((qty or 0) - v["qty"]) > TOLERANCE:
                raise OrderError(f"Unleashed didn't keep the quantity going back for {key[0]}.")
        if batches and held.get("ProductBatches") is not None:
            have = sorted((pb.get("Product", {}).get("ProductCode"), b.get("BatchNumber"), round(float(b.get("Quantity") or 0), 3))
                          for pb in held.get("ProductBatches") or [] for b in pb.get("Batches") or [])
            want = sorted((code, b["number"], round(b["qty"], 3)) for (code, _), v in going.items() for b in v.get("batches") or [])
            if have != want:
                raise OrderError("Unleashed didn't keep the batches going back.")
    except (OrderError, UnleashedError) as e:
        raise OrderError(f"{number} was made in Unleashed but left parked: {e} Open it to fix or delete it.") from e
    return complete_supplier_return(client, guid) if complete else held


def complete_supplier_return(client, guid):
    current = _get(client, "SupplierReturns", guid)
    if current is None:
        raise OrderError("That supplier return isn't in Unleashed any more.")
    number, status = current.get("SupplierReturnNumber"), current.get("Status") or ""
    if status.lower() in ("completed", "complete"):
        return current
    if status != "Parked":
        raise OrderError(f"{number} is {status.lower()}, so it can't be completed.")
    client.post(f"SupplierReturns/{guid}/Complete", {})
    done = _get(client, "SupplierReturns", guid) or {}
    if (done.get("Status") or "").lower() not in ("completed", "complete"):
        raise OrderError(f"Unleashed didn't complete {number} (it's {(done.get('Status') or 'without a status').lower()}). "
                         "It's left parked: no stock left.")
    return done


def delete_supplier_return(client, guid):
    current = _get(client, "SupplierReturns", guid)
    if current is None or current.get("Status") == "Deleted":
        return
    if current.get("Status") != "Parked":
        raise OrderError(f"{current.get('SupplierReturnNumber')} is {(current.get('Status') or '').lower()}. Only a "
                         "parked return can be deleted.")
    client.delete(f"SupplierReturns/{guid}")
    after = _get(client, "SupplierReturns", guid)
    if after is not None and after.get("Status") != "Deleted":
        raise OrderError(f"Unleashed didn't delete {current.get('SupplierReturnNumber')}.")
