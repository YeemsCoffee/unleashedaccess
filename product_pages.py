"""Warehouse -> Products: the products in Unleashed, added, copied, changed and taken off the lists
from Core (unleashed/product_writes.py), with the same details Unleashed's own Add Product screen
sets up.

  /products                    the list (search, group, the obsolete ones too)
  /products/new[?copy=CODE]    a new product, blank or with everything but its code, description,
                               barcode and the supplier's code copied from another
  /products/<code>/edit        change one
  /products/<code>/remove      make it obsolete (Unleashed refuses while it has stock or open orders)
  /products/<code>/restore     make an obsolete one active again
"""
from flask import abort, flash, redirect, render_template, request, url_for

import dashboard
from dashboard import _ext, _person, bp, reports
from unleashed.client import UnleashedError
from unleashed.product_writes import (ProductError, add_product, change_product, check, fields_of, make_active,
                                      make_obsolete, next_code)

MAX_UNITS = 6


def _number(raw):
    raw = (raw or "").strip().replace(",", "").replace("$", "")
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return "bad"


def _units():
    """The units of measure in Unleashed (it can't add one through its API), with any a product
    already uses."""
    names = set()
    client = _ext()["client"]
    if client is not None:
        try:
            names |= {u.get("Name") for u in client.get_all("UnitOfMeasures") if u.get("Name") and not u.get("Obsolete")}
        except UnleashedError:
            pass
    for p in reports().products():
        names.add((p.get("UnitOfMeasure") or {}).get("Name"))
        names |= {a.get("Name") for a in p.get("AlternateUnitsOfMeasure") or []}
    return sorted((n for n in names if n), key=str.lower)


def _all_products(include_obsolete=False):
    """The products: from the copy, or with the obsolete ones too from Unleashed itself."""
    if include_obsolete and _ext()["client"] is not None:
        try:
            return _ext()["client"].get_all("Products", {"includeObsolete": "true"})
        except UnleashedError:
            pass
    return reports().products()


def _find(code, include_obsolete=False):
    found = next((p for p in _all_products(include_obsolete) if (p.get("ProductCode") or "") == code), None)
    if found is None and not include_obsolete:
        found = next((p for p in _all_products(True) if (p.get("ProductCode") or "") == code), None)
    if found is None:
        abort(404)
    return found


def _next_codes(products):
    """{group: the next product code in it}, for the groups whose codes are numbers."""
    by_group = {}
    for p in products:
        by_group.setdefault((p.get("ProductGroup") or {}).get("GroupName") or "", []).append(p.get("ProductCode") or "")
    return {g: n for g, codes in by_group.items() if (n := next_code(codes))}


def _form_fields(form):
    """The fields typed (product_writes' shape), and the first number that isn't one, or None."""
    numbers, bad = {}, None
    for key, label in (("purchase_price", "The purchase price"), ("sell_price", "The sell price"),
                       ("supplier_price", "The supplier's price"), ("lead_days", "The lead time"),
                       ("min_order", "The minimum order"), ("min", "The minimum stock level"),
                       ("max", "The maximum stock level")):
        value = _number(form.get(key))
        if value == "bad":
            bad = bad or f"{label} must be a number."
            value = None
        numbers[key] = value
    units = []
    for name, per in zip(form.getlist("alt_unit"), form.getlist("alt_per")):
        name = (name or "").strip()
        if not name and not (per or "").strip():
            continue
        value = _number(per)
        if value == "bad":
            bad = bad or f"How many are in one {name or 'unit'} must be a number."
            value = None
        units.append({"name": name, "per": value, "purchase": True})
    return {
        "code": (form.get("code") or "").strip(), "description": (form.get("description") or "").strip(),
        "group": (form.get("group") or "").strip(), "unit": (form.get("unit") or "").strip(), "units": units[:MAX_UNITS],
        "purchase_unit": (form.get("purchase_unit") or "").strip(), "supplier": (form.get("supplier") or "").strip(),
        "supplier_code": (form.get("supplier_code") or "").strip(), **numbers,
        "batch": bool(form.get("batch")), "component": bool(form.get("component")), "made": bool(form.get("made")),
        "sellable": bool(form.get("sellable")), "purchasable": bool(form.get("purchasable")),
        "barcode": (form.get("barcode") or "").strip(), "notes": (form.get("notes") or "").strip()[:4000],
    }, bad


def _keep(product):
    """What Unleashed now holds, in the copy straight away (an obsolete one off the lists)."""
    ext = _ext()
    store = ext.get("store")
    if store is None or not product:
        return
    if product.get("Obsolete"):
        store.drop_record("Products", product.get("Guid"))
    else:
        store.put_record("Products", product, "Guid")
    ext["store_client"].clear_cache()


def _form(fields, product=None, error=None, copied=None):
    r = reports()
    products = r.products()
    suppliers = sorted((s for s in r.suppliers() if not s.get("Obsolete")), key=lambda s: (s.get("SupplierName") or "").lower())
    stock = None
    if product is not None:
        try:
            stock = sum(row["qty"] for row in r.stock_on_hand(product=product.get("ProductCode"))["rows"]
                        if row["product_code"] == product.get("ProductCode"))
        except (UnleashedError, KeyError):
            stock = None
    html = render_template("dash/product_form.html", f=fields, product=product, error=error, copied=copied,
                           groups=r.product_groups(), units=_units(), suppliers=suppliers, stock=stock,
                           next_codes=_next_codes(products), write_problem=dashboard._write_problem(),
                           has_alternates=bool(product and product.get("AlternateUnitsOfMeasure")))
    return (html, 400) if error else html


def _blank():
    return {"code": "", "description": "", "group": "", "unit": "", "units": [], "purchase_unit": "", "supplier": "",
            "supplier_code": "", "supplier_price": None, "lead_days": None, "min_order": None, "purchase_price": None,
            "sell_price": None, "batch": False, "component": False, "made": False, "sellable": True,
            "purchasable": True, "min": None, "max": None, "barcode": "", "notes": ""}


@bp.get("/products")
def products():
    r = reports()
    obsolete = request.args.get("show") == "obsolete"
    group, q = request.args.get("group") or "", (request.args.get("q") or "").strip().lower()
    found = [fields_of(p) for p in _all_products(include_obsolete=obsolete)]
    if obsolete:
        found = [p for p in found if p["obsolete"]]
    if group:
        found = [p for p in found if p["group"] == group]
    if q:
        found = [p for p in found if q in p["code"].lower() or q in p["description"].lower()
                 or q in (p["supplier_code"] or "").lower()]
    found.sort(key=lambda p: (p["group"].lower(), p["code"].lower()))
    names = {s.get("SupplierCode"): s.get("SupplierName") for s in r.suppliers()}
    return render_template("dash/products.html", products=found, groups=r.product_groups(), group=group,
                           q=request.args.get("q") or "", obsolete=obsolete, names=names,
                           write_problem=dashboard._write_problem())


@bp.route("/products/new", methods=["GET", "POST"])
def product_new():
    copied = None
    if request.method == "GET":
        fields = _blank()
        source = request.args.get("copy")
        if source:
            original = _find(source)
            fields = dict(fields_of(original), code="", description="", barcode="", supplier_code="", guid=None)
            copied = original.get("ProductCode")
        if request.args.get("group"):
            fields["group"] = request.args["group"]
        return _form(fields, copied=copied)
    blocked = _blocked(url_for("dash.products"))
    if blocked:
        return blocked
    fields, bad = _form_fields(request.form)
    copied = request.form.get("copied") or None
    r = reports()
    problem = bad or check(fields, _units(), r.product_groups(), {s.get("SupplierCode") for s in r.suppliers()},
                           [p.get("ProductCode") or "" for p in _all_products(True)], adding=True)
    if problem:
        return _form(fields, error=problem, copied=copied)
    try:
        made = add_product(_ext()["client"], fields)
    except ProductError as e:
        _keep(_live_product(fields["code"]))
        flash(str(e), "warn")
        return redirect(url_for("dash.products", q=fields["code"]))
    except UnleashedError as e:
        return _form(fields, error=f"Unleashed said: {e}", copied=copied)
    _keep(made)
    flash(f"Added {made.get('ProductCode')} · {made.get('ProductDescription')} to Unleashed"
          + (f", set up like {copied}" if copied else "") + f". {_person()} did it in Core.", "ok")
    return redirect(url_for("dash.products", q=made.get("ProductCode")))


def _live_product(code):
    client = _ext()["client"]
    try:
        return next((p for p in client.get_all("Products", {"productCode": code, "includeObsolete": "true"})
                     if p.get("ProductCode") == code), None)
    except UnleashedError:
        return None


def _blocked(back):
    problem = dashboard._write_problem()
    if problem:
        flash(problem.replace("Production orders are started and closed out", "Products are added and changed")
              .replace("Production orders can't be started or closed out", "Products can't be added or changed"), "warn")
        return redirect(back)
    return None


@bp.route("/products/<code>/edit", methods=["GET", "POST"])
def product_edit(code):
    product = _find(code)
    if request.method == "GET":
        return _form(fields_of(product), product=product)
    back = url_for("dash.products", q=code)
    blocked = _blocked(back)
    if blocked:
        return blocked
    fields, bad = _form_fields(request.form)
    fields["code"] = code
    r = reports()
    problem = bad or check(fields, _units(), r.product_groups(), {s.get("SupplierCode") for s in r.suppliers()}, [],
                           adding=False)
    if problem:
        return _form(fields, product=product, error=problem)
    try:
        changed = change_product(_ext()["client"], product["Guid"], fields)
    except ProductError as e:
        _keep(_live_product(code))
        flash(str(e), "warn")
        return redirect(back)
    except UnleashedError as e:
        return _form(fields, product=product, error=f"Unleashed said: {e}")
    _keep(changed)
    flash(f"Saved {code} in Unleashed. {_person()} did it in Core.", "ok")
    return redirect(back)


@bp.post("/products/<code>/remove")
def product_remove(code):
    product = _find(code)
    back = url_for("dash.products", q=code)
    blocked = _blocked(back)
    if blocked:
        return blocked
    try:
        gone = make_obsolete(_ext()["client"], product["Guid"])
    except (ProductError, UnleashedError) as e:
        said = str(e).split(" failed: ", 1)[-1].strip().rstrip(".")
        flash(f"{code} wasn't removed. Unleashed said: {said}. It keeps a product while it has stock on hand or is on an "
              "open order: adjust the stock out or finish the orders first." if isinstance(e, UnleashedError) else said, "warn")
        return redirect(back)
    _keep(gone)
    flash(f"Removed {code}: it's obsolete in Unleashed, off the lists and order forms. It can be brought back under "
          "Products → Removed.", "ok")
    return redirect(url_for("dash.products"))


@bp.post("/products/<code>/restore")
def product_restore(code):
    product = _find(code, include_obsolete=True)
    back = url_for("dash.products", show="obsolete")
    blocked = _blocked(back)
    if blocked:
        return blocked
    try:
        back_again = make_active(_ext()["client"], product["Guid"])
    except (ProductError, UnleashedError) as e:
        flash(f"{code} wasn't brought back: {e}", "warn")
        return redirect(back)
    _keep(back_again)
    flash(f"Brought {code} back: it's active in Unleashed again.", "ok")
    return redirect(url_for("dash.products", q=code))
