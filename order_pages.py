"""Sales and purchase orders made, changed, completed and received in Core, written to
Unleashed (unleashed/order_writes.py). Anyone who can open Sales (or Purchases) can use them;
Unleashed records the change as the API user, and Core says who did it in its message."""
import datetime as dt
import json
import math
import re
from email.utils import parseaddr
from itertools import zip_longest

from flask import abort, current_app, flash, redirect, render_template, request, url_for

from dashboard import (_ext, _person, _sync_soon, _write_problem, bp, current_user, reports)
from unleashed.client import UnleashedError, parse_date
from unleashed.order_writes import (OPEN_PURCHASES, OPEN_SALES, RECEIVED_PURCHASES, OrderError, batch_shortfall,
                                    complete_credit,
                                    purchasable_units, purchase_unit, same_unit,
                                    complete_purchase_order, complete_sales_order, complete_supplier_return, set_sales_batches,
                                    create_credit, create_purchase_order, create_sales_order,
                                    create_supplier_return, delete_credit, delete_purchase_order, delete_sales_order,
                                    delete_supplier_return, receive_purchase_order, update_purchase_order,
                                    update_sales_order)
from unleashed.sync import RECHECK_FROM
from vendor_email import (NOT_SET_UP, SENDABLE, MailError, addresses, build_message, can_send, mail_mode,
                          order_pdf, pdf_name, sender_for, send, setup_report, test_message)


# ---------------------------------------------------------------- shared

def _number(value):
    try:
        return float(str(value).replace(",", "").strip()) if str(value or "").strip() else None
    except ValueError:
        return None


def _date(value, default=None):
    try:
        return dt.date.fromisoformat(value) if value else default
    except ValueError:
        return default


def _lines_from_form(form, codes=None):
    """The order lines typed: [{"guid", "product_code", "qty", "unit_price"}], blank rows left out,
    then the charges (freight, fuel surcharge: one of each, at the amount, with a note). `codes`:
    {lowercase code: code} to match typed product codes to; a line given something else keeps it,
    for the page to say so."""
    lines = []
    # A purchase order's lines each have a unit too (blank: the product's purchasing unit); a
    # sales order's, the batches chosen for it (blank: none).
    count = len(form.getlist("product"))
    units = form.getlist("unit") or [""] * count
    batches = form.getlist("batches") or [""] * count
    for guid, code, qty, price, unit, chosen in zip_longest(form.getlist("line_guid"), form.getlist("product"),
                                                            form.getlist("qty"), form.getlist("price"), units, batches,
                                                            fillvalue=""):
        if not (code or "").strip() and not (qty or "").strip():
            continue
        code = (code or "").strip()
        code = (codes or {}).get(code.lower(), code)
        picked = _batches_typed(chosen)
        lines.append({"guid": guid or None, "product_code": code, "qty": _number(qty) or 0,
                      "unit_price": _number(price), **({"unit_name": unit.strip()} if (unit or "").strip() else {}),
                      **({"batches": picked} if picked else {})})
    for guid, code, amount, note in zip_longest(form.getlist("charge_guid"), form.getlist("charge"),
                                                form.getlist("charge_amount"), form.getlist("charge_note"), fillvalue=""):
        if not (code or "").strip() or _number(amount) is None:
            continue
        lines.append({"guid": guid or None, "product_code": code.strip(), "qty": 1, "unit_price": _number(amount),
                      "comments": (note or "").strip()[:1024] or None, "charge": True})
    return lines


def _batches_typed(raw):
    """A sales order line's batches as the form sends them (JSON: [[number, quantity], ...]):
    [{"number", "qty"}], rows without a number or a quantity left out."""
    try:
        given = json.loads(raw) if (raw or "").strip() else []
    except ValueError:
        return []
    out = []
    for item in given if isinstance(given, list) else []:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            number, qty = str(item[0] or "").strip()[:50], _number(str(item[1]))
            if number and qty and qty > 0:
                out.append({"number": number, "qty": qty})
    return out[:20]


@bp.app_template_filter("batch_json")
def batch_json(batches):
    """A sales order line's batches as its form field holds them: [[number, quantity], ...], or ""."""
    rows = [[b["number"], b["qty"]] for b in batches or [] if b.get("number")]
    return json.dumps(rows) if rows else ""


def _batch_problem(lines, choices):
    """Why the batches typed on a sales order's lines can't be saved, or None."""
    tracked = {o["code"] for o in choices["product_options"] if o.get("batch")}
    for l in lines:
        if not l.get("batches"):
            continue
        if l["product_code"] not in tracked:
            return f"{l['product_code']} isn't tracked by batch in Unleashed, so it has no batches to choose."
        given = sum(b["qty"] for b in l["batches"])
        if abs(given - (l["qty"] or 0)) > 1e-6:
            return (f"The batches for {l['product_code']} add up to {given:g}, not the {l['qty']:g} on the line. "
                    "Change a batch's quantity or the line's, so they match.")
    return None


def _batch_stock_problem(warehouse, lines):
    """Why the lines' batches can't go out of `warehouse` (not there, or not that much), or None."""
    client = _ext()["client"]
    wanted = [(l["product_code"], b["number"], b["qty"]) for l in lines for b in l.get("batches") or []]
    if not wanted or client is None:
        return None
    try:
        return batch_shortfall(client, warehouse, wanted)
    except UnleashedError as e:
        return f"Couldn't check the batches in stock: {e}"


def _batches_onto(made, lines, kept_guids=None):
    """{Unleashed line guid: [{"number", "qty"}]} for the `lines` given batches, on the order as
    Unleashed holds it (`made`): a line kept (with its guid) by its guid, a new one by the next
    of Unleashed's lines with its product, in order."""
    theirs = sorted(made.get("SalesOrderLines") or [], key=lambda l: l.get("LineNumber") or 0)
    taken = {l["guid"] for l in lines if l.get("guid")}
    spare = [l for l in theirs if l.get("Guid") not in taken]
    wanted = {}
    for l in lines:
        guid = l.get("guid")
        if not guid:
            match = next((t for t in spare if (t.get("Product") or {}).get("ProductCode") == l["product_code"]), None)
            if match is None:
                continue
            spare.remove(match)
            guid = match.get("Guid")
        if l.get("batches"):
            wanted[guid] = l["batches"]
    return wanted


def _save_batches(made, lines, number):
    """Put the lines' batches on the order just made or changed; a flash, not an error, when
    Unleashed doesn't keep them (the order itself is saved). Returns the order as it is now."""
    wanted = _batches_onto(made, lines)
    if not wanted:
        return made
    try:
        return set_sales_batches(_ext()["client"], made.get("Guid"), wanted)
    except (OrderError, UnleashedError) as e:
        flash(f"{number} is saved, but its batches weren't: {_failed(e)} Choose them again with Assign batches.", "warn")
        return _live("SalesOrders", made.get("Guid")) or made


def _batch_stock(choices):
    """{product code: [{"number", "qty", "expiry", "warehouse"}]}: the batches in stock of the
    products tracked by batch, first expiring first, for a sales order form to choose from."""
    tracked = {o["code"] for o in choices["product_options"] if o.get("batch")}
    client = _ext()["client"]
    if not tracked or client is None:
        return {}
    try:
        found = client.get_all("BatchNumbers", {})
    except UnleashedError:
        return {}
    stock = {}
    for b in found:
        code = b.get("ProductCode") or (b.get("Product") or {}).get("ProductCode")
        qty = float(b.get("Quantity") or 0)
        if code in tracked and qty > 0:
            expiry = parse_date(b.get("ExpiryDate"))
            stock.setdefault(code, []).append({"number": b.get("Number") or b.get("BatchNumber"), "qty": qty,
                                               "expiry": expiry.isoformat() if expiry else None,
                                               "warehouse": b.get("WarehouseCode") or _warehouse_of(b)})
    for rows in stock.values():
        rows.sort(key=lambda b: (b["expiry"] or "9999", b["number"] or ""))
    return stock


def _in_wms(number):
    """Whether a sales order is released, being picked or staged in the WMS."""
    led = current_app.extensions.get("wms")
    order = led.order(number) if led else None
    return bool(order and order["status"] in ("released", "picking", "staged"))


def _batch_is(batch, code, warehouse):
    """Whether a batch Unleashed listed is of product `code` in `warehouse` (its filters aren't
    relied on to have done it)."""
    of = batch.get("ProductCode") or (batch.get("Product") or {}).get("ProductCode")
    where = batch.get("WarehouseCode") or _warehouse_of(batch)
    return (not of or of == code) and (not warehouse or not where or where == warehouse)


def _warehouse_of(batch):
    w = batch.get("Warehouse")
    return (w.get("WarehouseCode") if isinstance(w, dict) else w) or None


def _unknown_products(lines, choices):
    """The typed product codes that aren't products, for an error message."""
    known = {o["code"] for o in choices["product_options"]} | {o["code"] for o in choices["charge_options"]}
    return [l["product_code"] for l in lines if l["product_code"] not in known]


def _next_number(endpoint, prefix):
    """The number Unleashed should give the next order (its numbering goes on from the highest
    one in the copy): "PO-00000281". Unleashed gives the final one when it's made."""
    best = None
    for number in _ext()["store"].document_numbers(endpoint) if _ext().get("store") else []:
        m = re.fullmatch(r"(\D*?)(\d+)", number or "")
        if m and m.group(1) == prefix and (best is None or int(m.group(2)) > int(best.group(2))):
            best = m
    if best is None:
        return None
    return f"{prefix}{int(best.group(2)) + 1:0{len(best.group(2))}d}"


def _saved(endpoint, doc):
    """Keep what Unleashed now holds in the shared copy, so it shows straight away, and have
    the stock on the days it moved fetched again (as for documents changed in Unleashed)."""
    ext = _ext()
    if not doc or ext.get("store") is None:
        return
    _, dates = ext["store"].upsert_documents(endpoint, [doc])
    if dates:
        first, pending = min(dates).isoformat(), ext["store"].get_state(RECHECK_FROM)
        ext["store"].set_state(RECHECK_FROM, min(first, pending) if pending else first)
    ext["store_client"].clear_cache()


def _live(endpoint, guid):
    """The order as Unleashed holds it now (not the copy), or None."""
    client = _ext()["client"]
    client.clear_cache()
    try:
        doc = client.get(f"{endpoint}/{guid}", {"serialBatch": "true"} if endpoint == "SalesOrders" else None)
    except UnleashedError:
        return None
    return doc if isinstance(doc, dict) and doc.get("Guid") else None


def _choices(kind):
    r = reports()
    products = [p for p in r.products() if not p.get("Obsolete")]
    if kind == "sales":
        products = [p for p in products if p.get("IsSellable") is not False]
    price = "DefaultSellPrice" if kind == "sales" else "DefaultPurchasePrice"
    charges = r.charge_codes()

    last_paid = _last_paid() if kind == "purchases" else {}
    # The last price paid for each product in each unit, to flag a different one on the form.
    paid_before = {}
    if kind == "purchases":
        try:
            for row in reports().purchase_prices(12):
                paid_before[(row["product_code"], (row["unit"] or "").lower())] = row
        except UnleashedError:
            paid_before = {}

    def unit_choice(p, unit):
        """A unit the product can be bought in, at its price: for the stock unit the default purchase
        price; for another (a case of 12), the supplier's price for one in Unleashed, or what was
        last paid for one. (The default purchase price is for a stock unit, and which way Unleashed's
        conversion rate runs isn't documented, so Core doesn't convert one into the other.)"""
        before = paid_before.get((p.get("ProductCode"), (unit.get("Name") or "").lower()))
        last = {"price": before["price"], "date": before["date"].isoformat() if before["date"] else None,
                "number": before["number"], "supplier": before["supplier"]} if before else None
        if unit["stock"]:
            return {"name": unit.get("Name"), "price": p.get(price), "per": 1, "stock": True, "last": last}
        supplier = p.get("Supplier") or {}
        paid = last_paid.get((p.get("ProductCode"), (unit.get("Name") or "").lower())) or {}
        cost = supplier.get("SupplierProductPrice") if same_unit(supplier.get("UnitOfMeasure"), unit) and \
            supplier.get("SupplierProductPrice") is not None else paid.get("price")
        return {"name": unit.get("Name"), "price": cost, "per": paid.get("per"), "stock": False, "last": last}

    def option(p):
        base = (p.get("UnitOfMeasure") or {}).get("Name")
        if kind != "purchases":
            return {"code": p.get("ProductCode"), "name": p.get("ProductDescription") or "", "price": p.get(price),
                    "unit": base, "batch": bool(p.get("IsBatchTracked"))}
        # Every unit it can be bought in; the one Unleashed says it's bought in comes chosen.
        units = [unit_choice(p, u) for u in purchasable_units(p)] or [{"name": base, "price": p.get(price), "per": 1,
                                                                        "stock": True}]
        unit = purchase_unit(p)
        chosen = next((u for u in units if unit and (u["name"] or "").lower() == (unit.get("Name") or "").lower()),
                      units[0])
        return {"code": p.get("ProductCode"), "name": p.get("ProductDescription") or "", "price": chosen["price"],
                "unit": chosen["name"], "stock_unit": base if not chosen["stock"] else None,
                "stock_per_unit": chosen["per"] if not chosen["stock"] else None, "units": units}

    options = sorted((option(p) for p in products if (p.get("ProductCode") or "").upper() not in charges),
                     key=lambda p: (p["code"] or "").lower())
    charge_options = sorted((option(p) for p in r.products() if not p.get("Obsolete")
                             and (p.get("ProductCode") or "").upper() in charges),
                            key=lambda p: (p["code"] or "").lower()) if kind == "purchases" else []
    warehouses = r.warehouses()
    default = next((w.get("WarehouseCode") for w in warehouses if w.get("IsDefault")),
                   warehouses[0].get("WarehouseCode") if warehouses else None)
    return {"product_options": options, "charge_options": charge_options, "warehouses": warehouses,
            "options_by_code": {o["code"]: o for o in options},
            "default_warehouse": default, "products_raw": products,
            "codes": {o["code"].lower(): o["code"] for o in options + charge_options if o["code"]},
            "product_names": {o["code"]: o["name"] for o in options + charge_options}}


def _last_paid():
    """{(product code, purchasing unit): {"price": what one was last paid for, "per": the stock
    units in one}} from the last six months' purchase orders, for products bought by the case."""
    r, found = reports(), {}
    try:
        orders = r.purchase_orders(r.today - dt.timedelta(days=183), r.today)
    except UnleashedError:
        return found
    for o in sorted(orders, key=lambda o: o["order_date"] or dt.date.min):
        if o["status"] == "Deleted":
            continue
        for l in o["lines"]:
            if l.get("stock_per_unit") and l.get("order_unit") and l.get("order_price") is not None:
                found[(l["product_code"], l["order_unit"].lower())] = {"price": round(l["order_price"], 4),
                                                                      "per": l["stock_per_unit"]}
    return found


def _failed(e):
    return str(e) if isinstance(e, OrderError) else f"Unleashed said: {e}"


def _blocked(back):
    problem = _write_problem()
    if problem:
        flash(problem, "warn")
        return redirect(back)
    return None


def _done(text, number):
    flash(f"{text} {number}. Unleashed records it as the API user; {_person()} did it in Core.", "ok")


# ---------------------------------------------------------------- sales orders

def _sales_form(found=None, form=None, error=None):
    r = reports()
    choices = _choices("sales")
    stores = r.cogs_settings()["stores"]
    forecast_note = None
    customers = sorted(r.customers(), key=lambda c: (c.get("CustomerCode") not in stores,
                                                      (c.get("CustomerName") or "").lower()))
    if form is not None and hasattr(form, "getlist"):
        values = {k: form.get(k, "") for k in ("customer", "warehouse", "order_date", "required_date",
                                                "reference", "comments")}
        lines = _lines_from_form(form, choices["codes"])
    elif found:
        values = {"customer": found["customer_code"], "warehouse": found["warehouse"] or choices["default_warehouse"],
                  "order_date": found["order_date"].isoformat() if found["order_date"] else "",
                  "required_date": found["required_date"].isoformat() if found.get("required_date") else "",
                  "reference": found.get("reference") or "", "comments": found.get("comments") or ""}
        lines = [{"guid": l["guid"], "product_code": l["product_code"], "qty": l["qty"],
                  "unit_price": l["unit_price"], "batches": [{"number": b["number"], "qty": float(b["qty"] or 0)}
                                                              for b in l.get("batches") or [] if b.get("number")]}
                 for l in found["lines"]]
    else:
        values = {"customer": request.args.get("customer", ""), "warehouse": choices["default_warehouse"],
                  "order_date": reports().today.isoformat(), "required_date": "", "reference": "", "comments": ""}
        lines = []
        if request.args.get("forecast"):  # an admin's draft from the store forecast (nothing for anyone else)
            from reorder_pages import forecast_lines
            wanted, _, source = forecast_lines(values["customer"], request.args.get("forecast"))
            lines = [{"guid": None, "product_code": l["product_code"], "qty": l["qty"], "hint": l["hint"],
                      "unit_price": (choices["options_by_code"].get(l["product_code"]) or {}).get("price")}
                     for l in wanted if l["product_code"] in choices["options_by_code"]]
            forecast_note = (len(lines), source) if wanted else None
    lines += [{"guid": None, "product_code": "", "qty": None, "unit_price": None}] * max(1, 3 - len(lines))
    html = render_template("dash/order_form.html", kind="sales", found=found, values=values, lines=lines,
                           charges=[], next_number=None if found else _next_number("SalesOrders", "SO-"),
                           parties=[(c.get("CustomerCode"), c.get("CustomerName") or c.get("CustomerCode"))
                                    for c in customers if not c.get("Obsolete")],
                           stores=stores, error=error, write_problem=_write_problem(),
                           forecast_note=forecast_note, batch_stock=_batch_stock(choices), **choices)
    return (html, 400) if error else html


def _sales_order_from(form):
    return {"customer": form.get("customer", ""), "warehouse": form.get("warehouse") or None,
            "order_date": _date(form.get("order_date"), reports().today),
            "required_date": _date(form.get("required_date")),
            "reference": (form.get("reference") or "").strip()[:500],
            "comments": (form.get("comments") or "").strip()[:2048], "lines": _lines_from_form(form, _choices("sales")["codes"])}


@bp.route("/sales/new", methods=["GET", "POST"])
def sales_order_new():
    if request.method == "GET":
        return _sales_form()
    blocked = _blocked(url_for("dash.sales_order_new"))
    if blocked:
        return blocked
    order = _sales_order_from(request.form)
    if not order["customer"]:
        return _sales_form(form=request.form, error="Choose the customer.")
    choices = _choices("sales")
    unknown = _unknown_products(order["lines"], choices)
    if unknown:
        return _sales_form(form=request.form, error=f"{', '.join(unknown)}: not a product in Unleashed. Pick one from the "
                                                    "list as you type its code or name.")
    problem = _batch_problem(order["lines"], choices) or _batch_stock_problem(order["warehouse"] or choices["default_warehouse"],
                                                                              order["lines"])
    if problem:
        return _sales_form(form=request.form, error=problem)
    try:
        made = create_sales_order(_ext()["client"], order, choices["products_raw"])
    except (OrderError, UnleashedError) as e:
        return _sales_form(form=request.form, error=_failed(e))
    made = _save_batches(made, order["lines"], made.get("OrderNumber"))
    _saved("SalesOrders", made)
    _done("Made sales order", made.get("OrderNumber"))
    return redirect(url_for("dash.sales_detail", number=made.get("OrderNumber")))


def _open_sales_order(number):
    so = reports().sales_order(number)
    if so is None:
        abort(404)
    return so


@bp.route("/sales/<number>/edit", methods=["GET", "POST"])
def sales_order_edit(number):
    so = _open_sales_order(number)
    back = url_for("dash.sales_detail", number=number)
    if so["status"] not in OPEN_SALES:
        flash(f"{number} is {so['status'].lower()}, so it can't be changed.", "warn")
        return redirect(back)
    if _in_wms(number):
        flash(f"{number} is released in the WMS: cancel its release there before changing it.", "warn")
        return redirect(url_for("dash.wms_order", number=number))
    if request.method == "GET":
        return _sales_form(found=so)
    blocked = _blocked(back)
    if blocked:
        return blocked
    order = _sales_order_from(request.form)
    order["customer"] = so["customer_code"]
    choices = _choices("sales")
    unknown = _unknown_products(order["lines"], choices)
    if unknown:
        return _sales_form(found=so, form=request.form, error=f"{', '.join(unknown)}: not a product in Unleashed. Pick "
                                                              "one from the list as you type its code or name.")
    problem = _batch_problem(order["lines"], choices) or _batch_stock_problem(order["warehouse"] or so["warehouse"],
                                                                              order["lines"])
    if problem:
        return _sales_form(found=so, form=request.form, error=problem)
    try:
        changed = update_sales_order(_ext()["client"], so["guid"], order, choices["products_raw"])
    except (OrderError, UnleashedError) as e:
        _saved("SalesOrders", _live("SalesOrders", so["guid"]))  # whatever part of it was kept
        return _sales_form(found=so, form=request.form, error=_failed(e))
    changed = _save_batches(changed, order["lines"], number)
    _saved("SalesOrders", changed)
    _done("Saved", number)
    return redirect(back)


def _sales_batches(so):
    """(the order's batch-tracked lines, {line guid: the batches of its product in stock in the
    order's warehouse, first expiring first: [{"number", "qty", "expiry"}]})."""
    r, client = reports(), _ext()["client"]
    tracked = [l for l in so["lines"] if r.batch_tracked(l["product_code"])]
    available = {}
    for l in tracked:
        try:
            batches = client.get_all("BatchNumbers", {"ProductCode": l["product_code"],
                                                      "WarehouseCode": so["warehouse"]}) if client else []
        except UnleashedError:
            batches = []
        available[l["guid"]] = sorted(
            ({"number": b.get("Number") or b.get("BatchNumber"), "qty": float(b.get("Quantity") or 0),
              "expiry": parse_date(b.get("ExpiryDate"))} for b in batches if float(b.get("Quantity") or 0) > 0
             and _batch_is(b, l["product_code"], so["warehouse"])),
            key=lambda b: (b["expiry"] or dt.date.max, b["number"] or ""))
    return tracked, available


def _first_expiring(tracked, available):
    """{line guid: [{"number", "qty"}]}: the batches already on each line when they add up to its
    quantity, else the first expiring of what's in stock."""
    chosen = {}
    for l in tracked:
        kept = [{"number": b["number"], "qty": float(b["qty"] or 0)} for b in l.get("batches") or [] if b.get("number")]
        if kept and abs(sum(b["qty"] for b in kept) - (l["qty"] or 0)) < 1e-6:
            chosen[l["guid"]] = kept
            continue
        need, picks = l["qty"], []
        for b in available[l["guid"]]:
            if need <= 1e-9:
                break
            take = min(need, b["qty"])
            picks.append({"number": b["number"], "qty": take})
            need -= take
        chosen[l["guid"]] = picks or [{"number": "", "qty": l["qty"]}]
    return chosen


def _batches_from_form(tracked, form):
    """({line guid: [{"number", "qty"}]} as typed, the first problem in words or None)."""
    chosen = {}
    for l in tracked:
        picks = [{"number": n.strip(), "qty": _number(q) or 0}
                 for n, q in zip_longest(form.getlist(f"batch-{l['guid']}"), form.getlist(f"batch-qty-{l['guid']}"),
                                         fillvalue="")
                 if (n or "").strip() or (q or "").strip()]
        chosen[l["guid"]] = picks
        if not picks or any(not p["number"] or p["qty"] <= 0 for p in picks):
            return chosen, f"Choose the batches of {l['product_code']} that go out, with how many of each."
    return chosen, None


def batch_state(so):
    """For an order's page and its packing slip: {line guid: "assigned" (its batches add up to its
    quantity), "part" (some, not all), or None (none on it)}, for every line with batches on it."""
    state = {}
    for l in so["lines"]:
        given = sum(float(b.get("qty") or 0) for b in l.get("batches") or [])
        if given:
            state[l["guid"]] = "assigned" if abs(given - (l["qty"] or 0)) < 1e-6 else "part"
    return state


@bp.route("/sales/<number>/batches", methods=["GET", "POST"])
def sales_order_batches(number):
    """Assign the batches of an open order's batch-tracked products, before it's packed: they're
    put on the order in Unleashed, printed on the packing slip, and used when it's completed."""
    so = _open_sales_order(number)
    back = url_for("dash.sales_detail", number=number)
    if so["status"] not in OPEN_SALES:
        flash(f"{number} is {so['status'].lower()}, so its batches can't be changed.", "warn")
        return redirect(back)
    if _in_wms(number):
        flash(f"{number} is released in the WMS: its batches are the ones allocated there.", "warn")
        return redirect(url_for("dash.wms_order", number=number))
    tracked, available = _sales_batches(so)
    if not tracked:
        flash(f"Nothing on {number} is tracked by batch.", "ok")
        return redirect(back)

    def page(error=None, chosen=None):
        html = render_template("dash/sales_complete.html", so=so, tracked=tracked, available=available, assign=True,
                               chosen=_first_expiring(tracked, available) if chosen is None else chosen,
                               error=error, write_problem=_write_problem())
        return (html, 400) if error else html

    if request.method == "GET":
        return page()
    blocked = _blocked(back)
    if blocked:
        return blocked
    chosen, problem = _batches_from_form(tracked, request.form)
    if problem:
        return page(problem, chosen)
    try:
        changed = set_sales_batches(_ext()["client"], so["guid"], chosen)
    except (OrderError, UnleashedError) as e:
        _saved("SalesOrders", _live("SalesOrders", so["guid"]))
        return page(_failed(e), chosen)
    _saved("SalesOrders", changed)
    _done("Assigned batches on", number)
    return redirect(back)


@bp.route("/sales/<number>/complete", methods=["GET", "POST"])
def sales_order_complete(number):
    so = _open_sales_order(number)
    back = url_for("dash.sales_detail", number=number)
    if _in_wms(number):
        flash(f"{number} is released in the WMS: issue it there (WMS → Outbound), or cancel its release first.", "warn")
        return redirect(url_for("dash.wms_order", number=number))
    if so["status"] not in OPEN_SALES:
        flash(f"{number} is {so['status'].lower()}, so it can't be completed.", "warn")
        return redirect(back)
    tracked, available = _sales_batches(so)
    client = _ext()["client"]

    def page(error=None, chosen=None):
        html = render_template("dash/sales_complete.html", so=so, tracked=tracked, available=available, assign=False,
                               chosen=_first_expiring(tracked, available) if chosen is None else chosen,
                               error=error, write_problem=_write_problem())
        return (html, 400) if error else html

    if request.method == "GET":
        return page()
    blocked = _blocked(back)
    if blocked:
        return blocked
    chosen, problem = _batches_from_form(tracked, request.form)
    if problem:
        return page(problem, chosen)
    try:
        done = complete_sales_order(client, so["guid"], chosen or None)
    except (OrderError, UnleashedError) as e:
        _saved("SalesOrders", _live("SalesOrders", so["guid"]))
        return page(_failed(e), chosen)
    _saved("SalesOrders", done)
    _done("Completed", number)
    _sync_soon()  # the stock moved: fetch it
    return redirect(back)


@bp.get("/sales/<number>/slip")
def sales_order_slip(number):
    """The packing slip: what to pick and pack for an order, with its batches, to print. No prices."""
    so = _open_sales_order(number)
    r = reports()
    lines, available = _sales_batches(so)
    tracked = {l["guid"] for l in lines}
    units = {p.get("ProductCode"): ((p.get("UnitOfMeasure") or {}).get("Name") or "") for p in r.products()}
    expiry = {(l["product_code"], b["number"]): b["expiry"] for l in lines for b in available[l["guid"]]}
    customer = next((c for c in r.customers() if c.get("CustomerCode") == so["customer_code"]), {}) or {}
    names = {w.get("WarehouseCode"): w.get("WarehouseName") or w.get("WarehouseCode") for w in r.warehouses()}
    return render_template("dash/sales_slip.html", so=so, tracked=tracked, units=units, expiry=expiry,
                           state=batch_state(so), address=_delivery_address(so, customer),
                           warehouse=names.get(so["warehouse"], so["warehouse"]),
                           company=current_app.config.get("COMPANY_NAME") or "Yeems Coffee", printed=r.today)


def _delivery_address(so, customer):
    """The lines of where the order goes: the order's own delivery address, else the customer's."""
    raw = so.get("delivery") or {}
    if not any(raw.values()):
        found = next((a for a in customer.get("Addresses") or [] if (a.get("AddressType") or "").lower() in ("shipping", "delivery")),
                     None) or next(iter(customer.get("Addresses") or []), None) or {}
        raw = {"name": found.get("AddressName"), "street": found.get("StreetAddress"), "street2": found.get("StreetAddress2"),
               "suburb": found.get("Suburb"), "city": found.get("City"), "region": found.get("Region"),
               "postcode": found.get("PostalCode"), "country": found.get("Country")}
    place = " ".join(x for x in (raw.get("city"), raw.get("region"), raw.get("postcode")) if x)
    return [x for x in (raw.get("name"), raw.get("street"), raw.get("street2"), raw.get("suburb"), place) if x]


@bp.post("/sales/<number>/delete")
def sales_order_delete(number):
    so = _open_sales_order(number)
    blocked = _blocked(url_for("dash.sales_detail", number=number))
    if blocked:
        return blocked
    try:
        delete_sales_order(_ext()["client"], so["guid"])
    except (OrderError, UnleashedError) as e:
        flash(_failed(e), "warn")
        return redirect(url_for("dash.sales_detail", number=number))
    gone = _live("SalesOrders", so["guid"])
    if gone:
        _saved("SalesOrders", gone)
    else:
        _ext()["store"].delete_document("SalesOrders", so["guid"])
        _ext()["store_client"].clear_cache()
    _done("Deleted", number)
    return redirect(url_for("dash.sales"))


# ---------------------------------------------------------------- purchase orders

def _recommended_lines(supplier, choices):
    """Order lines for what `supplier`'s products need now (Stock on hand's recommended order)."""
    if not supplier:
        return []
    return _lines_to_order(
        [(row["product_code"], row["recommended"],
          f"(on hand {_plain(row['qty'])}, min {_plain(row['par_min'])}, max {_plain(row['par_max'])})")
         for row in reports().stock_on_hand()["rows"] if row.get("recommended") and row.get("supplier_code") == supplier],
        choices)


def _planned_lines(supplier, choices):
    """(order lines, delivery date) for what the reorder plan says to order from `supplier` now:
    by its delivery schedule and how fast each product is used."""
    from reorder_pages import current_plan
    vendor = next((v for v in current_plan() if v["code"] == supplier), None) if supplier else None
    if vendor is None:
        return [], None

    def why(r):
        if r["basis"] == "par":
            return f"(on hand {_plain(r['on_hand'])}, by its par level: no usage lately)"
        until = f" until {vendor['cover_until']:%b} {vendor['cover_until'].day}" if vendor["cover_until"] else ""
        return (f"(on hand {_plain(r['on_hand'])}" + (f", {_plain(r['on_order'])} on order" if r["on_order"] else "")
                + f", about {r['daily']:.2f} used a day; to last{until})")

    return _lines_to_order([(r["product_code"], r["order_qty"], why(r)) for r in vendor["rows"] if r["order_qty"]],
                           choices), vendor["delivery"]


def _lines_to_order(needed, choices):
    """Order lines for `needed` [(product code, how many in stock units, why)]: each in the unit
    the product is bought in when Core knows how many stock units are in one (rounded up to whole
    ones), otherwise in the unit it's stocked in, at that unit's price. Each line says what was
    worked out ("hint"), so the quantity can be checked."""
    lines = []
    for code, need, why in needed:
        option = choices["options_by_code"].get(code)
        if not option:
            continue
        units = option.get("units") or []
        stock = next((u for u in units if u["stock"]), None)
        bought = next((u for u in units if not u["stock"] and (u["name"] or "").lower() == (option.get("unit") or "").lower()), None)
        hint = f"To order: {_plain(need)} {stock['name'] if stock else ''}".strip() + " " + why
        if bought and bought.get("per"):
            qty, unit = math.ceil(need / bought["per"] - 1e-9), bought
            hint += f"; {_plain(bought['per'])} in a {bought['name']}"
        else:
            qty, unit = need, stock or (units[0] if units else {"name": None, "price": None})
            if bought:
                hint += f"; Core doesn't know how many are in a {bought['name']} yet, so it's in {unit['name']}"
        lines.append({"guid": None, "product_code": code, "qty": qty, "unit_name": unit["name"],
                      "unit_price": unit.get("price"), "hint": hint})
    return lines


def _plain(value):
    """A quantity as written: 12, 2.5, — for none."""
    return "—" if value is None else f"{float(value):,.4f}".rstrip("0").rstrip(".")


def _purchase_form(found=None, form=None, error=None):
    r = reports()
    choices = _choices("purchases")
    recommended = source = None
    suppliers = sorted(r.suppliers(), key=lambda s: (s.get("SupplierName") or "").lower())
    if form is not None and hasattr(form, "getlist"):
        values = {k: form.get(k, "") for k in ("supplier", "warehouse", "order_date", "delivery_date",
                                                "reference", "comments", "place")}
        lines = _lines_from_form(form, choices["codes"])
    elif found:
        values = {"supplier": found["supplier_code"], "warehouse": found["warehouse"] or choices["default_warehouse"],
                  "order_date": found["order_date"].isoformat() if found["order_date"] else "",
                  "delivery_date": found["required_date"].isoformat() if found.get("required_date") else "",
                  "reference": found.get("reference") or "", "comments": found.get("comments") or "",
                  "place": "1" if found["status"] == "Placed" else ""}
        # As ordered: in the unit each line was bought in, at the price for one.
        def unit_of(l):
            if l.get("stock_per_unit"):
                return l.get("order_unit")
            stock = [u for u in (choices["options_by_code"].get(l["product_code"]) or {}).get("units", []) if u["stock"]]
            return stock[0]["name"] if stock else None
        lines = [{"guid": l["guid"], "product_code": l["product_code"], "qty": l["order_qty"],
                  "unit_price": round(l["order_price"], 4) if l["order_price"] is not None else None,
                  "unit_name": unit_of(l)}
                 for l in found["lines"]]
        lines += [{"guid": c["guid"], "product_code": c["product_code"], "qty": c["qty"], "unit_price": c["unit_price"],
                   "comments": c["comments"], "charge": True}
                  for c in found["cost_lines"] if c.get("field") == "PurchaseOrderLines" and c.get("guid")]
    else:
        values = {"supplier": request.args.get("supplier", ""), "warehouse": choices["default_warehouse"],
                  "order_date": reports().today.isoformat(), "delivery_date": "", "reference": "", "comments": "",
                  "place": "1"}
        # From Stock on hand's "to order": what this supplier's products need, already filled in.
        lines = []
        if request.args.get("plan"):  # from the reorder plan: with the day it will arrive
            lines, arrives = _planned_lines(values["supplier"], choices)
            values["delivery_date"] = arrives.isoformat() if arrives else ""
            recommended, source = len(lines), "plan"
        elif request.args.get("to_order"):
            lines = _recommended_lines(values["supplier"], choices)
            recommended, source = len(lines), "par"
    charges = [l for l in lines if l.get("charge")]
    lines = [l for l in lines if not l.get("charge")]
    lines += [{"guid": None, "product_code": "", "qty": None, "unit_price": None}] * max(1, 3 - len(lines))
    charges += [{"guid": None, "product_code": "", "unit_price": None, "comments": ""}] * (1 if choices["charge_options"] else 0)
    html = render_template("dash/order_form.html", kind="purchases", found=found, values=values, lines=lines,
                           charges=charges, next_number=None if found else _next_number("PurchaseOrders", "PO-"),
                           parties=[(s.get("SupplierCode"), s.get("SupplierName") or s.get("SupplierCode"))
                                    for s in suppliers if not s.get("Obsolete")],
                           stores=[], error=error, write_problem=_write_problem(), recommended=recommended,
                           recommended_from=source, **choices)
    return (html, 400) if error else html


def _purchase_order_from(form):
    return {"supplier": form.get("supplier", ""), "warehouse": form.get("warehouse") or None,
            "order_date": _date(form.get("order_date"), reports().today),
            "delivery_date": _date(form.get("delivery_date")),
            "reference": (form.get("reference") or "").strip()[:500],
            "comments": (form.get("comments") or "").strip()[:1024], "lines": _lines_from_form(form, _choices("purchases")["codes"])}


@bp.route("/purchases/new", methods=["GET", "POST"])
def purchase_order_new():
    if request.method == "GET":
        return _purchase_form()
    blocked = _blocked(url_for("dash.purchase_order_new"))
    if blocked:
        return blocked
    order = _purchase_order_from(request.form)
    if not order["supplier"]:
        return _purchase_form(form=request.form, error="Choose the supplier.")
    unknown = _unknown_products(order["lines"], _choices("purchases"))
    if unknown:
        return _purchase_form(form=request.form, error=f"{', '.join(unknown)}: not a product in Unleashed. Pick one from "
                                                       "the list as you type its code or name.")
    try:
        made = create_purchase_order(_ext()["client"], order, _choices("purchases")["products_raw"],
                                     place=bool(request.form.get("place")))
    except (OrderError, UnleashedError) as e:
        return _purchase_form(form=request.form, error=_failed(e))
    _saved("PurchaseOrders", made)
    _done("Made purchase order", made.get("OrderNumber"))
    return redirect(url_for("dash.purchase_detail", number=made.get("OrderNumber")))


def _open_purchase_order(number):
    po = reports().purchase_order(number)
    if po is None:
        abort(404)
    return po


@bp.route("/purchases/<number>/edit", methods=["GET", "POST"])
def purchase_order_edit(number):
    po = _open_purchase_order(number)
    back = url_for("dash.purchase_detail", number=number)
    if po["status"] not in OPEN_PURCHASES:
        flash(f"{number} is {po['status'].lower()}, so it can't be changed.", "warn")
        return redirect(back)
    if request.method == "GET":
        return _purchase_form(found=po)
    blocked = _blocked(back)
    if blocked:
        return blocked
    order = _purchase_order_from(request.form)
    order["supplier"] = po["supplier_code"]
    unknown = _unknown_products(order["lines"], _choices("purchases"))
    if unknown:
        return _purchase_form(found=po, form=request.form, error=f"{', '.join(unknown)}: not a product in Unleashed. "
                                                                 "Pick one from the list as you type its code or name.")
    try:
        changed = update_purchase_order(_ext()["client"], po["guid"], order, _choices("purchases")["products_raw"],
                                        place=True if request.form.get("place") else None)
    except (OrderError, UnleashedError) as e:
        _saved("PurchaseOrders", _live("PurchaseOrders", po["guid"]))
        return _purchase_form(found=po, form=request.form, error=_failed(e))
    _saved("PurchaseOrders", changed)
    _done("Saved", number)
    return redirect(back)


@bp.route("/purchases/<number>/receive", methods=["GET", "POST"])
def purchase_order_receive(number):
    po = _open_purchase_order(number)
    back = url_for("dash.purchase_detail", number=number)
    if po["status"] not in OPEN_PURCHASES:
        flash(f"{number} is {po['status'].lower()}, so it can't be received.", "warn")
        return redirect(back)
    r = reports()
    tracked = {l["guid"] for l in po["lines"] if r.batch_tracked(l["product_code"])}
    form = request.form
    # The batches there are already of the products tracked by batch: one typed that's among them
    # adds to it; any other is made when it's received.
    known = _batch_stock({"product_options": [{"code": l["product_code"], "batch": True} for l in po["lines"]
                                              if l["guid"] in tracked]})

    def page(error=None):
        rows = []
        for l in po["lines"]:
            got = form.get(f"qty-{l['guid']}") if form else None
            batches = [{"number": n, "qty": q, "expiry": e} for n, q, e in zip_longest(
                form.getlist(f"batch-{l['guid']}"), form.getlist(f"batch-qty-{l['guid']}"),
                form.getlist(f"batch-expiry-{l['guid']}"), fillvalue="")] if form else []
            rows.append(dict(l, typed=got if got is not None else f"{l['order_qty']:g}",
                             tracked=l["guid"] in tracked,
                             batches=batches or [{"number": "", "qty": "", "expiry": ""}]))
        html = render_template("dash/purchase_receive.html", po=po, rows=rows, error=error, today=r.today,
                               complete=form.get("complete") if form else "1", known=known,
                               wms_started=current_app.extensions["wms"].is_started(po.get("warehouse")),
                               write_problem=_write_problem())
        return (html, 400) if error else html

    if request.method == "GET":
        return page()
    blocked = _blocked(back)
    if blocked:
        return blocked
    receipts, whole = {}, True
    for l in po["lines"]:
        qty = _number(form.get(f"qty-{l['guid']}"))
        if qty is None or qty < 0:
            return page(f"Enter how much of {l['product_code']} arrived (0 if none).")
        whole = whole and abs(qty - l["order_qty"]) < 1e-9
        batches = []
        if l["guid"] in tracked and qty > 0:
            for n, q, e in zip_longest(form.getlist(f"batch-{l['guid']}"), form.getlist(f"batch-qty-{l['guid']}"),
                                       form.getlist(f"batch-expiry-{l['guid']}"), fillvalue=""):
                if not (n or "").strip() and not (q or "").strip():
                    continue
                if not (n or "").strip() or not _number(q):
                    return page(f"Give each batch of {l['product_code']} a number and a quantity.")
                number = n.strip()[:50]
                there = next((b for b in known.get(l["product_code"], []) if b["number"] == number), None)
                expiry = _date(e) or (dt.date.fromisoformat(there["expiry"]) if there and there.get("expiry") else None)
                batches.append({"number": number, "qty": _number(q), "expiry": expiry, "new": there is None})
            if not batches:
                return page(f"{l['product_code']} is tracked by batch: enter the batch number (and expiry) of what "
                            "arrived, or make one with New batch number.")
            if len({b["number"] for b in batches}) < len(batches):
                return page(f"A batch of {l['product_code']} is on two rows: put it on one.")
        receipts[l["guid"]] = {"qty": qty, "batches": batches}
    for c in po["cost_lines"]:  # charges on the order (freight, fuel surcharge) are received with it
        if c.get("field") == "PurchaseOrderLines" and c.get("guid"):
            receipts[c["guid"]] = {"qty": c["qty"], "batches": []}
    complete = bool(form.get("complete"))
    if complete and not whole:
        return page("Complete the order only when everything ordered arrived. Untick it to receive part of it.")
    try:
        received = receive_purchase_order(_ext()["client"], po["guid"], receipts, complete=complete)
    except (OrderError, UnleashedError) as e:
        _saved("PurchaseOrders", _live("PurchaseOrders", po["guid"]))
        return page(_failed(e))
    _saved("PurchaseOrders", received)
    _done("Received and completed" if complete else "Received", number)
    holds = {l["guid"] for l in po["lines"] if form.get(f"hold-{l['guid']}")}
    try:
        import wms_ops
        tasks = wms_ops.received(current_app, po, receipts, holds, _person())
    except Exception as e:  # noqa: BLE001 - received in Unleashed; the reconciliation puts it in UNASSIGNED
        current_app.logger.warning("WMS receipt of %s failed: %s", number, e)
        flash(f"Received in Unleashed, but not into the WMS ({e}): it'll show in UNASSIGNED after the next sync.", "warn")
        tasks = None
    if tasks:
        flash(f"In INBOUND{' (some on quality hold)' if holds else ''}: {tasks} put-away{'s' if tasks != 1 else ''} "
              "waiting under WMS → Put away.", "ok")
    made = [f"{b['number']} ({po_line['product_code']})" for po_line in po["lines"]
            for b in receipts.get(po_line["guid"], {}).get("batches") or [] if b.get("new")]
    if made:
        flash(f"New batch{'es' if len(made) > 1 else ''} made in Unleashed: {', '.join(made)}.", "ok")
    _sync_soon()
    return redirect(back)


@bp.post("/purchases/<number>/complete")
def purchase_order_complete(number):
    po = _open_purchase_order(number)
    back = url_for("dash.purchase_detail", number=number)
    if po["status"] not in RECEIVED_PURCHASES:
        flash(f"{number} is {po['status'].lower()}: receive it first.", "warn")
        return redirect(back)
    blocked = _blocked(back)
    if blocked:
        return blocked
    try:
        done = complete_purchase_order(_ext()["client"], po["guid"])
    except (OrderError, UnleashedError) as e:
        flash(_failed(e), "warn")
        return redirect(back)
    _saved("PurchaseOrders", done)
    _done("Completed", number)
    return redirect(back)


@bp.post("/purchases/<number>/delete")
def purchase_order_delete(number):
    po = _open_purchase_order(number)
    back = url_for("dash.purchase_detail", number=number)
    blocked = _blocked(back)
    if blocked:
        return blocked
    try:
        delete_purchase_order(_ext()["client"], po["guid"])
    except (OrderError, UnleashedError) as e:
        flash(_failed(e), "warn")
        return redirect(back)
    gone = _live("PurchaseOrders", po["guid"])
    if gone:
        _saved("PurchaseOrders", gone)
    else:
        _ext()["store"].delete_document("PurchaseOrders", po["guid"])
        _ext()["store_client"].clear_cache()
    _done("Deleted", number)
    return redirect(url_for("dash.purchases"))



# ---------------------------------------------------------------- credit notes (customer returns)

def _range():
    today = reports().today
    start = _date(request.args.get("start"), today.replace(day=1) - dt.timedelta(days=60))
    end = _date(request.args.get("end"), today)
    return start, end


@bp.get("/sales/credits")
def credit_notes():
    start, end = _range()
    rows = sorted(reports().credit_notes(start, end), key=lambda c: (c["date"] or dt.date.min, c["number"] or ""),
                  reverse=True)
    return render_template("dash/credits.html", rows=[c for c in rows if c["status"] != "Deleted"],
                           start=start, end=end)


@bp.get("/sales/credits/<number>")
def credit_detail(number):
    found = reports().credit_note(number)
    if found is None:
        abort(404)
    return render_template("dash/credit_detail.html", c=found, write_problem=_write_problem())


@bp.route("/sales/<number>/credit", methods=["GET", "POST"])
def sales_order_credit(number):
    """A credit for (some of) what went out on a completed sales order: how much came back or
    is credited, at what price, why, and whether it goes back into stock."""
    so = _open_sales_order(number)
    back = url_for("dash.sales_detail", number=number)
    if so["status"] != "Completed":
        flash(f"{number} isn't completed: change the order instead of crediting it.", "warn")
        return redirect(back)
    r = reports()
    tracked = {l["guid"] for l in so["lines"] if r.batch_tracked(l["product_code"])}
    form = request.form

    def page(error=None):
        rows = []
        for l in so["lines"]:
            g = l["guid"]
            rows.append(dict(l, tracked=g in tracked,
                             typed_qty=form.get(f"qty-{g}", "") if form else "",
                             typed_price=form.get(f"price-{g}") if form else f"{l['unit_price']:g}",
                             typed_reason=form.get(f"reason-{g}") if form else "Return",
                             typed_back=(form.get(f"back-{g}") if form else "1"),
                             batches=[{"number": n, "qty": q, "expiry": e} for n, q, e in zip_longest(
                                 form.getlist(f"batch-{g}"), form.getlist(f"batch-qty-{g}"),
                                 form.getlist(f"batch-expiry-{g}"), fillvalue="")] if form else
                             ([{"number": b["number"], "qty": "", "expiry": ""} for b in l.get("batches") or []]
                              or [{"number": "", "qty": "", "expiry": ""}])))
        html = render_template("dash/sales_credit.html", so=so, rows=rows, error=error, today=r.today,
                               values={"date": form.get("date") if form else r.today.isoformat(),
                                       "reference": form.get("reference") if form else number,
                                       "comments": form.get("comments", "") if form else "",
                                       "complete": form.get("complete") if form else "1"},
                               write_problem=_write_problem())
        return (html, 400) if error else html

    if request.method == "GET":
        return page()
    blocked = _blocked(back)
    if blocked:
        return blocked
    lines = []
    for l in so["lines"]:
        g = l["guid"]
        qty = _number(form.get(f"qty-{g}")) or 0
        if qty < 0 or qty > l["qty"] + 1e-9:
            return page(f"{l['product_code']}: credit between 0 and the {l['qty']:g} that went out.")
        if not qty:
            continue
        price = _number(form.get(f"price-{g}"))
        back_in = bool(form.get(f"back-{g}"))
        batches = []
        if back_in and g in tracked:
            for n, q, e in zip_longest(form.getlist(f"batch-{g}"), form.getlist(f"batch-qty-{g}"),
                                       form.getlist(f"batch-expiry-{g}"), fillvalue=""):
                if not (n or "").strip() and not (q or "").strip():
                    continue
                if not (n or "").strip() or not _number(q):
                    return page(f"Give each batch of {l['product_code']} coming back a number and a quantity.")
                batches.append({"number": n.strip()[:50], "qty": _number(q), "expiry": _date(e)})
            if not batches:
                return page(f"{l['product_code']} is tracked by batch: enter the batch it comes back as.")
        lines.append({"product_code": l["product_code"], "qty": qty, "price": price,
                      "reason": (form.get(f"reason-{g}") or "Return").strip(), "return": back_in, "batches": batches})
    credit = {"customer": so["customer_code"], "warehouse": so["warehouse"], "date": _date(form.get("date"), r.today),
              "reference": (form.get("reference") or "").strip()[:500], "comments": (form.get("comments") or "").strip()[:1024],
              "lines": lines}
    try:
        made = create_credit(_ext()["client"], credit, complete=bool(form.get("complete")))
    except (OrderError, UnleashedError) as e:
        return page(_failed(e))
    _saved("CreditNotes", made)
    status = made.get("CreditStatus") or made.get("Status")
    _done("Completed credit note" if status == "Completed" else "Made credit note (parked)", made.get("CreditNumber"))
    if status == "Completed":
        _sync_soon()
    return redirect(url_for("dash.credit_detail", number=made.get("CreditNumber")))


@bp.post("/sales/credits/<number>/complete")
def credit_complete(number):
    found = reports().credit_note(number) or abort(404)
    back = url_for("dash.credit_detail", number=number)
    blocked = _blocked(back)
    if blocked:
        return blocked
    try:
        done = complete_credit(_ext()["client"], found["guid"])
    except (OrderError, UnleashedError) as e:
        flash(_failed(e), "warn")
        return redirect(back)
    _saved("CreditNotes", done)
    _done("Completed", number)
    _sync_soon()
    return redirect(back)


@bp.post("/sales/credits/<number>/delete")
def credit_delete(number):
    found = reports().credit_note(number) or abort(404)
    back = url_for("dash.credit_detail", number=number)
    blocked = _blocked(back)
    if blocked:
        return blocked
    try:
        delete_credit(_ext()["client"], found["guid"])
    except (OrderError, UnleashedError) as e:
        flash(_failed(e), "warn")
        return redirect(back)
    gone = _live("CreditNotes", found["guid"])
    if gone:
        _saved("CreditNotes", gone)
    else:
        _ext()["store"].delete_document("CreditNotes", found["guid"])
        _ext()["store_client"].clear_cache()
    _done("Deleted", number)
    return redirect(url_for("dash.credit_notes"))


# ---------------------------------------------------------------- supplier returns

@bp.get("/purchases/returns")
def supplier_returns():
    start, end = _range()
    rows = sorted(reports().supplier_returns(start, end), key=lambda x: (x["date"] or dt.date.min, x["number"] or ""),
                  reverse=True)
    return render_template("dash/supplier_returns.html", rows=[x for x in rows if x["status"] != "Deleted"],
                           start=start, end=end)


@bp.get("/purchases/returns/<number>")
def supplier_return_detail(number):
    found = reports().supplier_return(number)
    if found is None:
        abort(404)
    return render_template("dash/supplier_return_detail.html", sr=found, write_problem=_write_problem())


def _return_reasons():
    client = _ext()["client"]
    try:
        reasons = [x.get("Reason") for x in client.get_all("SupplierReturnReasons") if x.get("Reason")] if client else []
    except UnleashedError:
        reasons = []
    return reasons or ["Return"]


@bp.route("/purchases/<number>/return", methods=["GET", "POST"])
def purchase_order_return(number):
    """Send (some of) a completed purchase order's stock back to its supplier."""
    po = _open_purchase_order(number)
    back = url_for("dash.purchase_detail", number=number)
    if po["status"] != "Complete":
        flash(f"{number} is {po['status'].lower()}: only a completed purchase order can be returned.", "warn")
        return redirect(back)
    r = reports()
    client = _ext()["client"]
    form = request.form
    keys, seen = [], {}
    for l in po["lines"]:  # (product, nth on the order), as Unleashed's return lines follow the order's
        n = seen.get(l["product_code"], 0)
        seen[l["product_code"]] = n + 1
        keys.append((l["product_code"], n))
    tracked = {l["product_code"] for l in po["lines"] if r.batch_tracked(l["product_code"])}
    available = {}
    for code in tracked:
        try:
            batches = client.get_all("BatchNumbers", {"ProductCode": code, "WarehouseCode": po["warehouse"]}) if client else []
        except UnleashedError:
            batches = []
        available[code] = [{"number": b.get("Number") or b.get("BatchNumber"), "qty": float(b.get("Quantity") or 0),
                            "expiry": parse_date(b.get("ExpiryDate"))} for b in batches if float(b.get("Quantity") or 0) > 0
                           and _batch_is(b, code, po["warehouse"])]

    def field(name, key):
        return f"{name}-{key[0]}-{key[1]}"

    def page(error=None):
        rows = []
        for l, key in zip(po["lines"], keys):
            rows.append(dict(l, key=f"{key[0]}-{key[1]}", tracked=l["product_code"] in tracked,
                             available=available.get(l["product_code"], []),
                             typed_qty=form.get(field("qty", key), "") if form else "",
                             typed_price=form.get(field("price", key)) if form else f"{l['unit_price']:g}",
                             typed_reason=form.get(field("reason", key)) if form else "",
                             batches=[{"number": n, "qty": q} for n, q in zip_longest(
                                 form.getlist(field("batch", key)), form.getlist(field("batch-qty", key)), fillvalue="")]
                             if form else [{"number": "", "qty": ""}]))
        html = render_template("dash/purchase_return.html", po=po, rows=rows, error=error, reasons=_return_reasons(),
                               values={"date": form.get("date") if form else r.today.isoformat(),
                                       "reference": form.get("reference", "") if form else "",
                                       "comments": form.get("comments", "") if form else "",
                                       "complete": form.get("complete") if form else "1"},
                               write_problem=_write_problem())
        return (html, 400) if error else html

    if request.method == "GET":
        return page()
    blocked = _blocked(back)
    if blocked:
        return blocked
    lines = {}
    for l, key in zip(po["lines"], keys):
        qty = _number(form.get(field("qty", key))) or 0
        received = l["received_qty"] if l["received_qty"] is not None else l["qty"]
        if qty < 0 or qty > received + 1e-9:
            return page(f"{l['product_code']}: send back between 0 and the {received:g} received.")
        if not qty:
            continue
        batches = []
        if l["product_code"] in tracked:
            for n, q in zip_longest(form.getlist(field("batch", key)), form.getlist(field("batch-qty", key)), fillvalue=""):
                if not (n or "").strip() and not (q or "").strip():
                    continue
                if not (n or "").strip() or not _number(q):
                    return page(f"Give each batch of {l['product_code']} going back a number and a quantity.")
                batches.append({"number": n.strip()[:50], "qty": _number(q)})
            if not batches:
                return page(f"{l['product_code']} is tracked by batch: choose the batch going back.")
        lines[key] = {"qty": qty, "price": _number(form.get(field("price", key))) or 0,
                      "reason": form.get(field("reason", key)) or "Return", "batches": batches}
    ret = {"date": _date(form.get("date"), r.today), "reference": (form.get("reference") or "").strip()[:500],
           "comments": (form.get("comments") or "").strip()[:1024], "lines": lines}
    try:
        made = create_supplier_return(client, number, ret, complete=bool(form.get("complete")), warehouse=po["warehouse"])
    except (OrderError, UnleashedError) as e:
        return page(_failed(e))
    _saved("SupplierReturns", made)
    done = (made.get("Status") or "").lower() in ("completed", "complete")
    _done("Completed supplier return" if done else "Made supplier return (parked)", made.get("SupplierReturnNumber"))
    if done:
        _sync_soon()
    return redirect(url_for("dash.supplier_return_detail", number=made.get("SupplierReturnNumber")))


@bp.post("/purchases/returns/<number>/complete")
def supplier_return_complete(number):
    found = reports().supplier_return(number) or abort(404)
    back = url_for("dash.supplier_return_detail", number=number)
    blocked = _blocked(back)
    if blocked:
        return blocked
    try:
        done = complete_supplier_return(_ext()["client"], found["guid"])
    except (OrderError, UnleashedError) as e:
        flash(_failed(e), "warn")
        return redirect(back)
    _saved("SupplierReturns", done)
    _done("Completed", number)
    _sync_soon()
    return redirect(back)


@bp.post("/purchases/returns/<number>/delete")
def supplier_return_delete(number):
    found = reports().supplier_return(number) or abort(404)
    back = url_for("dash.supplier_return_detail", number=number)
    blocked = _blocked(back)
    if blocked:
        return blocked
    try:
        delete_supplier_return(_ext()["client"], found["guid"])
    except (OrderError, UnleashedError) as e:
        flash(_failed(e), "warn")
        return redirect(back)
    gone = _live("SupplierReturns", found["guid"])
    if gone:
        _saved("SupplierReturns", gone)
    else:
        _ext()["store"].delete_document("SupplierReturns", found["guid"])
        _ext()["store_client"].clear_cache()
    _done("Deleted", number)
    return redirect(url_for("dash.supplier_returns"))


# ---------------------------------------------------------------- emailing vendors

def _vendor_emails():
    return current_app.extensions["vendor_emails"]


def _deliver_to(code):
    """A warehouse's name and address, as one line for the vendor."""
    w = next((w for w in reports().warehouses() if w.get("WarehouseCode") == code), None)
    if not w:
        return code or ""
    parts = [w.get("WarehouseName") or code, " ".join(x for x in (w.get("StreetNo"), w.get("AddressLine1")) if x),
             w.get("AddressLine2"), w.get("City"), w.get("Region"), w.get("PostCode")]
    return ", ".join(p.strip() for p in parts if p and p.strip())


@bp.route("/purchases/vendors", methods=["GET", "POST"])
def purchase_vendors():
    """Which vendors take purchase orders by email, and where."""
    emails = _vendor_emails()
    suppliers = sorted((s for s in reports().suppliers() if not s.get("Obsolete")),
                       key=lambda s: (s.get("SupplierName") or "").lower())
    saved, error, typed = emails.settings(), None, {}
    if request.method == "POST":
        problems = []
        for s in suppliers:
            code = s.get("SupplierCode")
            send = bool(request.form.get(f"send-{code}"))
            email, cc = request.form.get(f"email-{code}", ""), request.form.get(f"cc-{code}", "")
            typed[code] = {"send": send, "email": email, "cc": cc}
            was = saved.get(code)
            if was is None and not send and not email.strip() and not cc.strip():
                continue  # never set, still not
            try:
                emails.save(code, send, email, cc, _person())
            except MailError as e:
                problems.append(f"{s.get('SupplierName') or code}: {e}")
        if not problems:
            flash("Saved which vendors take orders by email.", "ok")
            return redirect(url_for("dash.purchase_vendors"))
        error, saved = " ".join(problems), emails.settings()
    rows = []
    for s in suppliers:
        code = s.get("SupplierCode")
        mine, theirs = typed.get(code) or saved.get(code), (s.get("Email") or "").strip()
        rows.append({"code": code, "name": s.get("SupplierName") or code, "unleashed_email": theirs,
                     "send": bool(mine and mine["send"]),
                     # Until a vendor is set here, the box starts with their email in Unleashed.
                     "email": (mine["email"] or "") if mine else theirs, "cc": (mine["cc"] or "") if mine else ""})
    html = render_template("dash/purchase_vendors.html", rows=rows, error=error, **_mail_facts())
    return (html, 400) if error else html


def _mail_facts():
    """How email goes out now, for the pages: {"can_send", "mode", "sender" (the From it would
    carry), "mailbox" (the Microsoft 365 mailbox it's sent from, or None)}."""
    config = current_app.config
    sender, mailbox, _ = sender_for(config, current_user(), config.get("COMPANY_NAME") or "Yeems Coffee")
    return {"can_send": can_send(config), "mode": mail_mode(config), "sender": sender, "mailbox": mailbox,
            "setup": setup_report(config)}


def _supplier_codes(supplier_code):
    """{product code: the vendor's own code for it}, for the products bought from them."""
    return {p.get("ProductCode"): (p.get("Supplier") or {}).get("SupplierProductCode")
            for p in reports().products()
            if (p.get("Supplier") or {}).get("SupplierCode") == supplier_code
            and (p.get("Supplier") or {}).get("SupplierProductCode")}


@bp.get("/purchases/<number>/pdf")
def purchase_order_pdf(number):
    """The purchase order as a PDF: what's attached when it's emailed to the vendor."""
    po = _open_purchase_order(number)
    company = current_app.config.get("COMPANY_NAME") or "Yeems Coffee"
    data = order_pdf(po, company, deliver_to=_deliver_to(po.get("warehouse")),
                     supplier_codes=_supplier_codes(po["supplier_code"]), note=(request.args.get("note") or "")[:2000])
    how = "attachment" if request.args.get("download") else "inline"
    return current_app.response_class(data, mimetype="application/pdf", headers={
        "Content-Disposition": f'{how}; filename="{pdf_name(po)}"', "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff"})


@bp.post("/purchases/vendors/test")
def purchase_vendors_test():
    """Send the person a short email, to check sending works before a vendor is sent anything."""
    config, back = current_app.config, url_for("dash.purchase_vendors")
    company, user = config.get("COMPANY_NAME") or "Yeems Coffee", current_user()
    sender, mailbox, _ = sender_for(config, user, company)
    mode = mail_mode(config)
    if mode is None:
        flash(NOT_SET_UP, "warn")
        return redirect(back)
    to = (user or {}).get("email") or mailbox or parseaddr(sender or "")[1]
    try:
        to = addresses(to, "Your email")[0]
        how = f"from your own mailbox ({mailbox}) through Microsoft 365" if mode == "microsoft" else f"from {sender}"
        send(config, test_message(to, sender, company, how), mailbox=mailbox)
    except (MailError, IndexError) as e:
        flash(str(e) if isinstance(e, MailError) else "There's no email address to send a test to: sign in with your "
              "own account.", "warn")
        return redirect(back)
    flash(f"Sent a test email to {to}. Check it arrived (and your Sent Items, through Microsoft 365).", "ok")
    return redirect(back)


@bp.route("/purchases/<number>/email", methods=["GET", "POST"])
def purchase_order_email(number):
    """Email a placed purchase order to its vendor: the message is shown first, then sent."""
    po = _open_purchase_order(number)
    back = url_for("dash.purchase_detail", number=number)
    emails, config = _vendor_emails(), current_app.config
    setting = emails.setting(po["supplier_code"])
    if not (setting and setting["send"] and setting["email"]):
        flash(f"{po['supplier_name']} isn't set to take orders by email. Tick them under Purchases → Vendor emails.", "warn")
        return redirect(url_for("dash.purchase_vendors"))
    if po["status"] not in SENDABLE:
        flash(f"{number} is {po['status'].lower()}: place it before emailing it to the vendor."
              if po["status"] == "Parked" else f"{number} is {po['status'].lower()}, so it isn't emailed.", "warn")
        return redirect(back)
    to, cc = addresses(setting["email"]), addresses(setting["cc"])
    company = config.get("COMPANY_NAME") or "Yeems Coffee"
    # Who it's from: through Microsoft 365, the signed-in person's own mailbox; through the mail
    # server, MAIL_FROM with replies to them (shown even before email is set up, so the page reads true).
    sender, mailbox, reply_to = sender_for(config, current_user(), company)
    note = (request.form.get("note") or "").strip()[:2000]
    codes = _supplier_codes(po["supplier_code"])
    message = build_message(po, to, cc, sender, company, note=note, reply_to=reply_to,
                            deliver_to=_deliver_to(po.get("warehouse")), supplier_codes=codes)
    if request.method == "POST":
        if not can_send(config):
            flash("Email isn't set up yet, so nothing was sent. An admin connects Microsoft 365 or a mail server.", "warn")
            return redirect(url_for("dash.purchase_order_email", number=number))
        try:
            send(config, message, mailbox=mailbox)
        except MailError as e:
            flash(str(e), "warn")
            return redirect(url_for("dash.purchase_order_email", number=number))
        emails.record(po, to, cc, message["Subject"], _person())
        flash(f"Emailed {number} to {', '.join(to)}{' (copy to ' + ', '.join(cc) + ')' if cc else ''}.", "ok")
        return redirect(back)
    return render_template("dash/purchase_email.html", po=po, to=to, cc=cc, subject=message["Subject"],
                           sender=message["From"], reply_to=message["Reply-To"],
                           text=message.get_body(preferencelist=("plain",)).get_content(),
                           sent=emails.sent(number), can_send=can_send(config), note=note,
                           mode=mail_mode(config), mailbox=mailbox, attachment=pdf_name(po))
