"""The Transactions tab: recent stock transactions, the full history, stock movement, and
stock adjustments, warehouse transfers and stock counts made in Core and written to
Unleashed (unleashed/stock_writes.py; counts are kept in Core, stock_counts.py)."""
import datetime as dt
from itertools import zip_longest

from flask import abort, current_app, flash, redirect, render_template, request, url_for

from dashboard import _csv, _csv_url, _ext, _person, _range_args, _round, _wants_csv, bp, reports
import dashboard
from order_pages import _batch_stock, _batch_stock_problem, _batches_typed, _blocked, _done, _number, _saved
from stock_counts import CountError, differences
from unleashed.client import UnleashedError
from unleashed.stock_writes import (OPEN_TRANSFERS, StockWriteError, adjustment_reasons, complete_transfer_with_batches,
                                    create_adjustment, create_transfer, delete_transfer, update_transfer)

RECENT_DAYS = 2  # the Transactions page shows today and yesterday
COUNT_REASON = "Stock count"


# ---------------------------------------------------------------- shared

def _counts():
    return current_app.extensions["stock_counts"]


def _failed(e):
    return str(e) if isinstance(e, StockWriteError) else f"Unleashed said: {e}"


def _warehouses():
    r = reports()
    found = r.warehouses()
    default = next((w.get("WarehouseCode") for w in found if w.get("IsDefault")),
                   found[0].get("WarehouseCode") if found else None)
    return [w for w in found if not w.get("Obsolete")], default


def _warehouse_names():
    return {w.get("WarehouseCode"): w.get("WarehouseName") or w.get("WarehouseCode") for w in reports().warehouses()}


def _stock_products():
    """Products that hold stock (not charges, not obsolete): [{"code", "name", "unit", "group",
    "cost", "batch"}], by code."""
    r = reports()
    charges = r.charge_codes()
    out = []
    for p in r.products():
        code = p.get("ProductCode") or ""
        if not code or p.get("Obsolete") or p.get("NeverDiminishing") or code.upper() in charges:
            continue
        out.append({"code": code, "name": p.get("ProductDescription") or "", "unit": (p.get("UnitOfMeasure") or {}).get("Name"),
                    "group": (p.get("ProductGroup") or {}).get("GroupName") or "", "cost": p.get("DefaultPurchasePrice"),
                    "batch": bool(p.get("IsBatchTracked"))})
    return sorted(out, key=lambda p: p["code"].lower())


def _stock_in(warehouse, fresh=True):
    """{product code: {"qty", "value", "avg"}} in `warehouse` now, read from Unleashed itself
    (not the copy, which can be a sync behind): an adjustment sets the quantity there should be,
    so it has to start from what's there. `fresh=False` (what a form shows) takes an answer
    Unleashed gave in the last couple of minutes."""
    client = _ext()["client"]
    if client is None:  # an instance without the API key reads the copy
        rows = reports().stock_on_hand(warehouse=warehouse)["rows"]
    else:
        if fresh:
            client.clear_cache()
        rows = _live_stock(client, _ext()["today_fn"], warehouse)
    return _by_product(rows)


def _live_stock(client, today_fn, warehouse):
    from unleashed.reports import Reports
    return Reports(client, today_fn=today_fn).stock_on_hand(warehouse=warehouse)["rows"]


def _by_product(rows):
    return {r["product_code"]: {"qty": r["qty"], "value": r["value"],
                                "avg": (r["value"] / r["qty"]) if r["qty"] else (r["avg_cost"] or 0)} for r in rows}


def _stock_levels(warehouses):
    """{warehouse: {product code: [qty, value]}} for the forms to show what's there: every
    warehouse asked of Unleashed at once (each answer takes it a moment)."""
    from concurrent.futures import ThreadPoolExecutor
    codes = [w.get("WarehouseCode") for w in warehouses]
    client, today_fn = _ext()["client"], _ext()["today_fn"]

    def one(code):
        try:
            found = _by_product(_live_stock(client, today_fn, code)) if client is not None else _stock_in(code, fresh=False)
        except UnleashedError:
            return code, {}
        return code, {k: [round(v["qty"], 4), round(v["value"], 4)] for k, v in found.items()}

    if client is None or len(codes) < 2:
        return dict(one(c) for c in codes)
    with ThreadPoolExecutor(max_workers=min(len(codes), 6)) as pool:
        return dict(pool.map(one, codes))


def _batches(code, warehouse):
    """The batches of a product in a warehouse now: [{"number", "qty", "expiry"}], soonest expiring first."""
    client = _ext()["client"] or _ext()["live_client"]
    try:
        items = client.get_all("BatchNumbers", {"ProductCode": code, "WarehouseCode": warehouse})
    except UnleashedError:
        return []
    from unleashed.client import parse_date
    out = [{"number": b.get("Number"), "qty": float(b.get("Quantity") or 0),
            "expiry": parse_date(b.get("ExpiryDate")).isoformat() if b.get("ExpiryDate") else None}
           for b in items if (b.get("WarehouseCode") in (None, warehouse))
           and (b.get("ProductCode") or "").lower() == code.lower() and float(b.get("Quantity") or 0) > 0]
    return sorted(out, key=lambda b: (b["expiry"] or "9999", b["number"] or ""))


def _code(typed, products):
    typed = (typed or "").strip()
    match = {p["code"].lower(): p["code"] for p in products}
    return match.get(typed.lower(), typed)


def _reasons():
    client = _ext()["client"]
    return adjustment_reasons(client) if client is not None else []


def _value_change(have, change, unit_cost):
    """The value an adjustment of `change` moves (signed like it): what's taken out goes at the
    average cost; what's added at `unit_cost` (the average cost when none is given)."""
    if change <= 0:
        return change * (have["avg"] or 0.0)
    return change * (unit_cost if unit_cost is not None else (have["avg"] or 0.0))


def _quantities(warehouse):
    """{product code: quantity on hand in the warehouse now}, from Unleashed: what an adjustment
    is checked against before and after it's sent."""
    return {code: row["qty"] for code, row in _stock_in(warehouse).items()}


# ---------------------------------------------------------------- recent, history

@bp.get("/transactions")
def transactions():
    r = reports()
    today = r.today
    start = today - dt.timedelta(days=RECENT_DAYS - 1)
    rows = r.transactions(start, today)[::-1]
    return render_template("dash/transactions.html", rows=rows, start=start, today=today,
                           open_transfers=r.transfers(status=",".join(OPEN_TRANSFERS)),
                           counting=_counts().counts("counting"), names=_warehouse_names())


@bp.get("/transactions/history")
def transactions_history():
    r = reports()
    start, end = _range_args()
    doc_type = request.args.get("type") or None
    product = request.args.get("product") or None
    # Nothing loads until a range is chosen and run (the form sends start and end).
    asked = "start" in request.args or "end" in request.args
    rows = r.transactions(start, end, product=product, doc_type=doc_type)[::-1] if asked else None
    if _wants_csv() and asked:
        return _csv("transactions", [
            ("Date", lambda x: x["date"].isoformat()), ("Type", "type"), ("Number", "number"),
            ("Party", "party"), ("Warehouse", "warehouse"), ("Product Code", "product_code"), ("Qty", "qty"),
            ("Value", lambda x: _round(x["value"], 4)),
        ], rows)
    return render_template("dash/transactions_history.html", rows=rows, start=start, end=end,
                           doc_type=doc_type, product=product, products=r.products(),
                           csv_url=_csv_url() if asked else None)


# ---------------------------------------------------------------- adjustments

def _adjustment_form(form=None, error=None, batch_rows=None, status=200):
    warehouses, default = _warehouses()
    products = _stock_products()
    reasons = _reasons()
    form = form or {}
    lines = []
    if hasattr(form, "getlist"):
        for code, change, new, cost, note in zip_longest(form.getlist("product"), form.getlist("change"),
                                                         form.getlist("new_qty"), form.getlist("unit_cost"),
                                                         form.getlist("line_comment"), fillvalue=""):
            if code or change or new:
                lines.append({"product_code": code, "change": change, "new_qty": new, "unit_cost": cost, "comments": note})
    lines += [{"product_code": "", "change": "", "new_qty": "", "unit_cost": "", "comments": ""}] * max(1, 3 - len(lines))
    return render_template("dash/adjustment_form.html", form=form, error=error, lines=lines, products=products,
                           names={p["code"]: p["name"] for p in products}, warehouses=warehouses,
                           warehouse=form.get("warehouse") or default, reasons=reasons,
                           reason=form.get("reason") or "", levels=_stock_levels(warehouses),
                           batch_rows=batch_rows or {}, write_problem=_write_problem_text()), status


def _write_problem_text():
    from dashboard import _write_problem
    problem = _write_problem()
    return problem.replace("Production orders can't be started or closed out", "Stock can't be changed") \
        .replace("Production orders are started and closed out", "Stock is changed") if problem else None


@bp.route("/adjustments/new", methods=["GET", "POST"])
def adjustment_new():
    if request.method == "GET":
        return _adjustment_form(form={"warehouse": request.args.get("warehouse") or ""})
    blocked = _blocked(url_for("dash.adjustment_new"))
    if blocked:
        return blocked
    form = request.form
    warehouse = form.get("warehouse") or ""
    reason = (form.get("reason") or form.get("reason_other") or "").strip()
    products = _stock_products()
    by_code = {p["code"]: p for p in products}
    try:
        have = _stock_in(warehouse) if warehouse else {}
    except UnleashedError as e:
        return _adjustment_form(form, f"Couldn't read the stock in {warehouse} from Unleashed: {e}", status=400)
    lines, unknown, need_batches = [], [], {}
    for typed, change, new, cost, note in zip_longest(form.getlist("product"), form.getlist("change"),
                                                      form.getlist("new_qty"), form.getlist("unit_cost"),
                                                      form.getlist("line_comment"), fillvalue=""):
        if not (typed or "").strip() and not (change or "").strip() and not (new or "").strip():
            continue
        code = _code(typed, products)
        if code not in by_code:
            unknown.append(code or "(blank)")
            continue
        now = have.get(code, {"qty": 0.0, "value": 0.0, "avg": by_code[code]["cost"] or 0.0})
        now = dict(now, avg=now["avg"] or by_code[code]["cost"] or 0.0)
        # The change typed, or the quantity there should be less what Unleashed has now.
        change = _number(change)
        if change is None and _number(new) is not None:
            change = _number(new) - now["qty"]
        if change is None:
            return _adjustment_form(form, f"Enter how much {code} changes by, or how much there should be.", status=400)
        if now["qty"] + change < -1e-9:
            return _adjustment_form(form, f"That would leave {now['qty'] + change:g} of {code} in {warehouse}: there can't be "
                                          "less than 0.", status=400)
        unit_cost = _number(cost)
        if unit_cost is not None and unit_cost < 0:
            return _adjustment_form(form, f"The cost of {code} can't be below 0.", status=400)
        line = {"product_code": code, "change": change, "comments": note,
                "value_change": _value_change(now, change, unit_cost)}
        if by_code[code]["batch"]:
            if form.get(f"batches-shown-{code}"):
                there = {b["number"]: b for b in _batches(code, warehouse)}
                batches = []
                for number, qty, expiry in zip_longest(form.getlist(f"batch-number-{code}"), form.getlist(f"batch-qty-{code}"),
                                                       form.getlist(f"batch-expiry-{code}"), fillvalue=""):
                    number, qty = (number or "").strip(), _number(qty)
                    if not number and qty is None:
                        continue
                    if not number:
                        return _adjustment_form(form, f"Give the batch number for {qty:g} of {code}.",
                                                _batch_rows(form, warehouse), status=400)
                    if qty is None or qty < 0:
                        return _adjustment_form(form, f"Enter how much of batch {number} of {code} there should be.",
                                                _batch_rows(form, warehouse), status=400)
                    # Each batch moves by the quantity it should be less what it holds now; a batch
                    # not on the form is left as it is.
                    moved = qty - (there[number]["qty"] if number in there else 0.0)
                    if abs(moved) > 1e-9:
                        batches.append({"number": number[:50], "change": moved,
                                        "expiry": (expiry or None) if number not in there else None})
                line["batches"] = batches
                line["change"] = sum(b["change"] for b in batches)
                line["value_change"] = _value_change(now, line["change"], unit_cost)
            else:
                need_batches[code] = now["qty"] + change
        lines.append(line)
    if unknown:
        return _adjustment_form(form, f"{', '.join(unknown)}: not a product that holds stock. Pick one from the list as you "
                                      "type its code or name.", status=400)
    if need_batches:
        return _adjustment_form(form, f"{', '.join(need_batches)} {'is' if len(need_batches) == 1 else 'are'} tracked by batch: "
                                      "say how much of each batch there should be below, then make the adjustment.",
                                _batch_rows(form, warehouse, need_batches), status=400)
    changing = [l for l in lines if abs(l["change"]) > 1e-9 or l.get("batches")]
    if not changing:
        return _adjustment_form(form, "Nothing changes: enter a change or the quantity there should be.", status=400)
    try:
        made = create_adjustment(_ext()["client"], {"warehouse": warehouse, "reason": reason, "lines": changing},
                                 stock_fn=_quantities)
    except (StockWriteError, UnleashedError) as e:
        return _adjustment_form(form, _failed(e), _batch_rows(form, warehouse) if any(
            by_code[l["product_code"]]["batch"] for l in lines) else None, status=400)
    _saved("StockAdjustments", made)
    _done("Made stock adjustment", made.get("AdjustmentNumber"))
    return redirect(url_for("dash.adjustment_detail", number=made.get("AdjustmentNumber")))


def _batch_rows(form, warehouse, wanted=None):
    """{product code: {"rows": [{"number", "had", "qty", "expiry", "existing"}], "target"}} for the batch-tracked
    products on the form: the batches there now (with what was typed for them), and room for a new one."""
    products = {p["code"]: p for p in _stock_products()}
    out = {}
    codes = [_code(c, products.values()) for c in form.getlist("product")]
    for code in codes:
        if code not in products or not products[code]["batch"] or code in out:
            continue
        typed = {}
        if form.get(f"batches-shown-{code}"):
            for number, qty, expiry in zip_longest(form.getlist(f"batch-number-{code}"), form.getlist(f"batch-qty-{code}"),
                                                   form.getlist(f"batch-expiry-{code}"), fillvalue=""):
                if (number or "").strip():
                    typed[number.strip()] = (qty, expiry)
        rows = []
        for b in _batches(code, warehouse):
            qty, expiry = typed.pop(b["number"], (("%g" % b["qty"]), b["expiry"]))
            rows.append({"number": b["number"], "had": b["qty"], "qty": qty, "expiry": b["expiry"], "existing": True})
        for number, (qty, expiry) in typed.items():
            rows.append({"number": number, "had": 0, "qty": qty, "expiry": expiry, "existing": False})
        rows.append({"number": "", "had": 0, "qty": "", "expiry": "", "existing": False})
        out[code] = {"rows": rows, "target": (wanted or {}).get(code), "name": products[code]["name"]}
    return out


@bp.get("/adjustments/<number>")
def adjustment_detail(number):
    found = reports().stock_adjustment(number)
    if found is None:
        abort(404)
    return render_template("dash/adjustment_detail.html", a=found, names=_warehouse_names())


# ---------------------------------------------------------------- transfers

@bp.get("/transfers")
def transfers():
    r = reports()
    start, end = _range_args()
    return render_template("dash/transfers.html", open=r.transfers(status=",".join(OPEN_TRANSFERS)),
                           done=r.transfers(start, end), start=start, end=end)


def _tbatches():
    return current_app.extensions["transfer_batches"]


def _transfer_from(form, products):
    lines = []
    for guid, typed, qty, note, chosen in zip_longest(form.getlist("line_guid"), form.getlist("product"),
                                                      form.getlist("qty"), form.getlist("line_comment"),
                                                      form.getlist("batches"), fillvalue=""):
        if not (typed or "").strip() and not (qty or "").strip():
            continue
        lines.append({"guid": guid or None, "product_code": _code(typed, products), "qty": _number(qty) or 0,
                      "comments": note, "batches": _batches_typed(chosen)})
    return {"source": form.get("source") or "", "destination": form.get("destination") or "",
            "comments": form.get("comments") or "", "lines": lines}


def _transfer_form(found=None, form=None, error=None, status=200):
    warehouses, default = _warehouses()
    products = _stock_products()
    if form is not None and hasattr(form, "getlist"):
        t = _transfer_from(form, products)
        lines = [dict(l, qty=f"{l['qty']:g}" if l["qty"] else "") for l in t["lines"]]
    elif found:
        t = {"source": found["source"], "destination": found["destination"], "comments": found["comments"] or ""}
        chosen = _tbatches().chosen(found["guid"])
        lines = [{"guid": l["guid"], "product_code": l["product_code"], "qty": f"{l['qty']:g}", "comments": l["comments"] or "",
                  "batches": chosen.get(l["guid"]) or []} for l in found["lines"]]
    else:
        others = [w.get("WarehouseCode") for w in warehouses if w.get("WarehouseCode") != default]
        t = {"source": request.args.get("from") or default, "destination": request.args.get("to") or (others[0] if others else ""),
             "comments": ""}
        lines = []
    lines += [{"guid": None, "product_code": "", "qty": "", "comments": ""}] * max(1, 3 - len(lines))
    return render_template("dash/transfer_form.html", found=found, t=t, lines=lines, error=error, products=products,
                           names={p["code"]: p["name"] for p in products}, warehouses=warehouses,
                           levels=_stock_levels(warehouses), batch_stock=_batch_stock({"product_options": products}),
                           write_problem=_write_problem_text()), status


def _batch_problem(t, products, completing):
    """Why the batches given on a transfer's lines can't be used, or None: each has to be in the
    warehouse it comes from, with that much. Completing it, every line of a product tracked by
    batch needs them."""
    tracked = {p["code"] for p in products if p.get("batch")}
    for l in t["lines"]:
        if l["batches"] and l["product_code"] not in tracked:
            return f"{l['product_code']} isn't tracked by batch in Unleashed, so it has no batches to choose."
        if l["product_code"] in tracked and completing and not l["batches"]:
            return f"{l['product_code']} is tracked by batch: choose the batches it moves."
        given = sum(b["qty"] for b in l["batches"])
        if l["batches"] and abs(given - (l["qty"] or 0)) > 1e-6:
            return (f"The batches for {l['product_code']} add up to {given:g}, not the {l['qty']:g} it moves. Change a "
                    "batch's quantity or the line's, so they match.")
    return _batch_stock_problem(t["source"], t["lines"])


def _keep_batches(made, lines):
    """Keep the lines' batches against the transfer as Unleashed holds it (`made`): a kept line by
    its guid, a new one by the next of Unleashed's lines with its product, in order."""
    theirs = sorted(made.get("TransferDetails") or [], key=lambda l: l.get("LineNumber") or 0)
    taken = {l["guid"] for l in lines if l.get("guid")}
    spare = [l for l in theirs if l.get("Guid") not in taken]
    keep = {}
    for l in lines:
        guid = l.get("guid")
        if not guid:
            match = next((x for x in spare if (x.get("Product") or {}).get("ProductCode") == l["product_code"]), None)
            if match is None:
                continue
            spare.remove(match)
            guid = match.get("Guid")
        if l.get("batches"):
            keep[guid] = (l["product_code"], l["batches"])
    _tbatches().choose(made.get("Guid"), keep, _person())


def _short(transfer):
    """The lines asking for more than the source warehouse has, in words (none if all are there)."""
    have = _stock_in(transfer["source"])
    short = [f"{l['product_code']} ({have.get(l['product_code'], {}).get('qty', 0):g} there)" for l in transfer["lines"]
             if have.get(l["product_code"], {}).get("qty", 0) + 1e-9 < l["qty"]]
    return short


@bp.route("/transfers/new", methods=["GET", "POST"])
def transfer_new():
    if request.method == "GET":
        return _transfer_form()
    blocked = _blocked(url_for("dash.transfer_new"))
    if blocked:
        return blocked
    products = _stock_products()
    t = _transfer_from(request.form, products)
    known = {p["code"] for p in products}
    unknown = [l["product_code"] or "(blank)" for l in t["lines"] if l["product_code"] not in known]
    if unknown:
        return _transfer_form(form=request.form, error=f"{', '.join(unknown)}: not a product that holds stock. Pick one "
                                                       "from the list as you type its code or name.", status=400)
    then = request.form.get("then") or "park"
    problem = _batch_problem(t, products, completing=then == "complete")
    if problem:
        return _transfer_form(form=request.form, error=problem, status=400)
    if then == "complete":
        try:
            short = _short(t)
        except UnleashedError as e:
            return _transfer_form(form=request.form, error=f"Couldn't read the stock in {t['source']}: {e}", status=400)
        if short:
            return _transfer_form(form=request.form, error=f"{t['source']} hasn't enough of {', '.join(short)} to move "
                                                           "now. Save it parked, or change the quantities.", status=400)
    client = _ext()["client"]
    try:
        made = create_transfer(client, t, place=then in ("place", "complete"))
    except (StockWriteError, UnleashedError) as e:
        return _transfer_form(form=request.form, error=_failed(e), status=400)
    _saved("WarehouseStockTransfers", made)
    _keep_batches(made, t["lines"])
    number = made.get("TransferOrderNumber")
    if then == "complete":
        return _complete(made["Guid"], number, made_now=True)
    else:
        _done("Made transfer", number)
    return redirect(url_for("dash.transfer_detail", number=number))


def _open_transfer(number):
    found = reports().transfer(number)
    if found is None:
        abort(404)
    return found


@bp.get("/transfers/<number>")
def transfer_detail(number):
    found = _open_transfer(number)
    short = []
    if found["status"] in OPEN_TRANSFERS:
        try:
            short = _short(found)
        except UnleashedError:
            short = []
    tracked = {p["code"] for p in _stock_products() if p.get("batch")}
    return render_template("dash/transfer_detail.html", t=found, short=short, open_statuses=OPEN_TRANSFERS,
                           chosen=_tbatches().chosen(found["guid"]), result=_tbatches().result(found["guid"]),
                           tracked=tracked, write_problem=_write_problem_text())


@bp.route("/transfers/<number>/edit", methods=["GET", "POST"])
def transfer_edit(number):
    found = _open_transfer(number)
    back = url_for("dash.transfer_detail", number=number)
    if found["status"] not in OPEN_TRANSFERS:
        flash(f"{number} is {found['status'].lower()}, so it can't be changed.", "warn")
        return redirect(back)
    if request.method == "GET":
        return _transfer_form(found=found)
    blocked = _blocked(back)
    if blocked:
        return blocked
    products = _stock_products()
    t = _transfer_from(request.form, products)
    known = {p["code"] for p in products}
    unknown = [l["product_code"] or "(blank)" for l in t["lines"] if l["product_code"] not in known]
    if unknown:
        return _transfer_form(found, request.form, f"{', '.join(unknown)}: not a product that holds stock.", status=400)
    then = request.form.get("then") or "save"
    problem = _batch_problem(t, products, completing=then == "complete")
    if problem:
        return _transfer_form(found, request.form, problem, status=400)
    client = _ext()["client"]
    try:
        made = update_transfer(client, found["guid"], t, place=True if then in ("place", "complete") else None)
    except (StockWriteError, UnleashedError) as e:
        return _transfer_form(found, request.form, _failed(e), status=400)
    _saved("WarehouseStockTransfers", made)
    _keep_batches(made, t["lines"])
    if then == "complete":
        return _complete(found["guid"], number)
    _done("Saved transfer", number)
    return redirect(back)


def _complete(guid, number, made_now=False):
    """Complete the transfer, moving the batches chosen for it (transfer_batches)."""
    tracked = {p["code"] for p in _stock_products() if p.get("batch")}
    try:
        made, report = complete_transfer_with_batches(_ext()["client"], guid, _tbatches().chosen(guid), tracked)
    except (StockWriteError, UnleashedError) as e:
        flash((f"Made transfer {number}, but it didn't complete: " if made_now else f"{number} didn't complete: ")
              + _failed(e) + (" Complete it below." if made_now else ""), "warn")
        return redirect(url_for("dash.transfer_detail", number=number))
    _saved("WarehouseStockTransfers", made)
    try:
        import wms_ops
        wms_ops.transferred(current_app, made, report, _person())
    except Exception as e:  # noqa: BLE001 - moved in Unleashed; the reconciliation settles the ledger
        current_app.logger.warning("WMS transfer of %s failed: %s", number, e)
        flash(f"Moved in Unleashed, but not in the WMS ledger ({e}): the next reconciliation settles it.", "warn")
    if report and report["outcome"] != "none":
        _tbatches().record(guid, report, _person())
        for adjustment in report.get("made") or []:  # those putting the batches right, in the copy straight away
            _saved("StockAdjustments", adjustment)
    if report and report["outcome"] == "differs":
        flash(f"Completed transfer {number}, but its batches need a look: {report['note']}", "warn")
    else:
        _done("Made and completed transfer" if made_now else "Completed transfer", number)
        if report and report["outcome"] == "corrected":
            flash(report["note"], "ok")
    return redirect(url_for("dash.transfer_detail", number=number))


@bp.post("/transfers/<number>/complete")
def transfer_complete(number):
    found = _open_transfer(number)
    blocked = _blocked(url_for("dash.transfer_detail", number=number))
    return blocked or _complete(found["guid"], number)


@bp.post("/transfers/<number>/delete")
def transfer_delete(number):
    found = _open_transfer(number)
    blocked = _blocked(url_for("dash.transfer_detail", number=number))
    if blocked:
        return blocked
    try:
        delete_transfer(_ext()["client"], found["guid"])
    except (StockWriteError, UnleashedError) as e:
        flash(f"{number} wasn't deleted: {_failed(e)}", "warn")
        return redirect(url_for("dash.transfer_detail", number=number))
    _tbatches().forget(found["guid"])
    if _ext().get("store") is not None:  # gone from the copy, whether Unleashed keeps it as deleted or not
        _ext()["store"].delete_document("WarehouseStockTransfers", found["guid"])
        _ext()["store_client"].clear_cache()
    flash(f"Deleted transfer {number}.", "ok")
    return redirect(url_for("dash.transfers"))


# ---------------------------------------------------------------- stock counts

@bp.get("/stock-counts")
def stock_counts():
    return render_template("dash/stock_counts.html", counts=_counts().counts(), names=_warehouse_names())


@bp.route("/stock-counts/new", methods=["GET", "POST"])
def stock_count_new():
    warehouses, default = _warehouses()
    groups = reports().product_groups()
    form = request.form if request.method == "POST" else {"warehouse": request.args.get("warehouse") or default,
                                                          "include_zero": "1"}

    def page(error=None, status=200):
        return render_template("dash/stock_count_new.html", form=form, warehouses=warehouses, groups=groups,
                               error=error, today=reports().today), status

    if request.method == "GET":
        return page()
    warehouse, group = form.get("warehouse") or "", form.get("group") or ""
    try:
        have = _stock_in(warehouse) if warehouse else {}
    except UnleashedError as e:
        return page(f"Couldn't read the stock in {warehouse} from Unleashed: {e}", 400)
    rows = []
    for p in _stock_products():
        if group and p["group"] != group:
            continue
        there = have.get(p["code"])
        if not there and not form.get("include_zero"):
            continue
        row = {"product_code": p["code"], "description": p["name"], "group": p["group"],
               "expected": there["qty"] if there else 0.0,
               "avg_cost": (there["avg"] if there else None) or p["cost"] or 0.0, "batches": None}
        if p["batch"]:
            row["batches"] = [b for b in _batches(p["code"], warehouse)]
        rows.append(row)
    where = _warehouse_names().get(warehouse, warehouse)
    name = form.get("name") or f"{where} {'· ' + group + ' ' if group else ''}count {reports().today.isoformat()}"
    try:
        count_id = _counts().start(name, warehouse, group, rows, _person())
    except CountError as e:
        return page(str(e), 400)
    flash(f"Started {name}: {len(rows)} product{'s' if len(rows) != 1 else ''} to count.", "ok")
    return redirect(url_for("dash.stock_count", count_id=count_id))


@bp.route("/stock-counts/<int:count_id>", methods=["GET", "POST"])
def stock_count(count_id):
    counts = _counts()
    found = counts.count(count_id)
    if found is None:
        abort(404)
    if request.method == "POST":
        entries = [(int(k.split("-", 1)[1]), v, request.form.get(f"orig-{k.split('-', 1)[1]}"))
                   for k, v in request.form.items() if k.startswith("counted-") and k.split("-", 1)[1].isdigit()]
        try:
            changed = counts.record(count_id, entries, _person())
        except CountError as e:
            flash(str(e), "warn")
            return redirect(url_for("dash.stock_count", count_id=count_id))
        flash(f"Saved {changed} count{'s' if changed != 1 else ''}." if changed else "Nothing changed since the page opened.",
              "ok")
        return redirect(url_for("dash.stock_count", count_id=count_id) + (request.form.get("anchor") or ""))
    reasons = _reasons()
    default_reason = next((x for x in reasons if x.lower() == COUNT_REASON.lower()),
                          next((x for x in reasons if "count" in x.lower()), COUNT_REASON))
    return render_template("dash/stock_count.html", c=found, names=_warehouse_names(), reasons=reasons,
                           default_reason=default_reason, hide=request.args.get("blind") == "1",
                           write_problem=_write_problem_text())


@bp.post("/stock-counts/<int:count_id>/post")
def stock_count_post(count_id):
    counts = _counts()
    found = counts.count(count_id)
    if found is None:
        abort(404)
    back = url_for("dash.stock_count", count_id=count_id)
    if found["status"] != "counting":
        flash(f"This count is {found['status_label'].lower()}.", "warn")
        return redirect(back)
    blocked = _blocked(back)
    if blocked:
        return blocked
    if not found["counted"]:
        flash("Nothing's been counted yet.", "warn")
        return redirect(back)
    reason = (request.form.get("reason") or COUNT_REASON).strip()
    changes = differences(found)
    if not changes:
        counts.posted(count_id, reason, None, _person())
        flash("Everything counted matches Unleashed, so there was nothing to adjust. The count is done.", "ok")
        return redirect(back)
    warehouse = found["warehouse"]
    products = {p["code"]: p for p in _stock_products()}
    try:
        have = _stock_in(warehouse)
    except UnleashedError as e:
        flash(f"Couldn't read the stock in {warehouse} from Unleashed: {e}", "warn")
        return redirect(back)
    lines, below = [], []
    for code, change in changes.items():
        now = have.get(code, {"qty": 0.0, "value": 0.0, "avg": 0.0})
        unit = now["avg"] or change["avg_cost"] or (products.get(code) or {}).get("cost") or 0.0
        # Each counted line moves the stock by counted - expected (the change is what Unleashed
        # takes), so what sold or arrived while counting stands.
        line = {"product_code": code, "change": change["change"], "comments": f"Stock count: {found['name']}"[:200]}
        if change["batches"]:  # each counted batch by its own difference; the others stay as they are
            there = {b["number"]: b["qty"] for b in _batches(code, warehouse)}
            if any(there.get(number, 0.0) + moved < -1e-9 for number, moved in change["batches"].items()):
                below.append(code)
                continue
            line["batches"] = [{"number": number, "change": moved, "expiry": None}
                               for number, moved in change["batches"].items() if abs(moved) > 1e-9]
            line["change"] = sum(b["change"] for b in line["batches"])
        if now["qty"] + line["change"] < -1e-9:
            below.append(code)
            continue
        line["value_change"] = _value_change(dict(now, avg=unit), line["change"], unit)
        lines.append(line)
    if below:
        flash(f"{', '.join(below)} would go below 0: stock went out of {warehouse} since the count started. "
              "Recount them, then post.", "warn")
        return redirect(back)
    try:
        made = create_adjustment(_ext()["client"], {"warehouse": warehouse, "reason": reason, "lines": lines},
                                 stock_fn=_quantities)
    except (StockWriteError, UnleashedError) as e:
        flash(f"The count wasn't posted: {_failed(e)}", "warn")
        return redirect(back)
    _saved("StockAdjustments", made)
    counts.posted(count_id, reason, made.get("AdjustmentNumber"), _person())
    _done("Posted the count as stock adjustment", made.get("AdjustmentNumber"))
    return redirect(back)


@bp.post("/stock-counts/<int:count_id>/cancel")
def stock_count_cancel(count_id):
    _counts().cancel(count_id)
    flash("Cancelled the count. Nothing was sent to Unleashed.", "ok")
    return redirect(url_for("dash.stock_counts"))


# ---------------------------------------------------------------- batches

@bp.get("/batches")
def batches():
    """Batches in stock: those expiring soon (or expired) first, and a trace of any one batch."""
    r = reports()
    try:
        within = max(0, min(int(request.args.get("within") or 14), 365))
    except ValueError:
        within = 14
    problem, rows = None, []
    try:
        rows = r.batches()
    except UnleashedError as e:
        problem = f"Unleashed's batch list couldn't be read: {e}"
    expiring = [b for b in rows if b["days_left"] is not None and b["days_left"] <= within]
    if _wants_csv():
        return _csv("batches", [("Product Code", "product_code"), ("Description", "description"), ("Warehouse", "warehouse"),
                                ("Batch", "number"), ("Qty", "qty"), ("Expiry", lambda b: b["expiry"].isoformat() if b["expiry"] else ""),
                                ("Days Left", "days_left"), ("Value", lambda b: _round(b["value"]))],
                    expiring if request.args.get("only") == "expiring" else rows)
    product = (request.args.get("product") or "").strip()
    number = (request.args.get("batch") or "").strip()
    codes = {p.get("ProductCode", "").lower(): p.get("ProductCode") for p in r.products()}
    product = codes.get(product.lower(), product)
    trace = r.batch_trace(product, number) if product and number else None
    tracked = sorted({b["product_code"] for b in rows} | {p.get("ProductCode") for p in r.products() if p.get("IsBatchTracked")})
    return render_template("dash/batches.html", rows=rows, expiring=expiring, within=within, problem=problem,
                           trace=trace, product=product, number=number, tracked=tracked,
                           names={p.get("ProductCode"): p.get("ProductDescription") for p in r.products()},
                           value=sum(b["value"] for b in expiring), csv_url=_csv_url())


# ---------------------------------------------------------------- waste log

@bp.route("/waste", methods=["GET", "POST"])
def waste():
    """Record what was thrown out (posted to Unleashed as one stock adjustment), and see this
    month's waste by reason and by product."""
    from waste import MAX_LINES, REASONS
    r = reports()
    log = current_app.extensions["waste"]
    today = r.today
    warehouses = r.warehouses()
    default = next((w.get("WarehouseCode") for w in warehouses if w.get("IsDefault")),
                   warehouses[0].get("WarehouseCode") if warehouses else None)
    products = _stock_products()
    by_code = {p["code"]: p for p in products}
    form, error = request.form, None
    if request.method == "POST":
        blocked = _blocked(url_for("dash.waste"))
        if blocked:
            return blocked
        warehouse = form.get("warehouse") or default
        rows = []
        try:
            for code, qty, why, note in zip_longest(form.getlist("product"), form.getlist("qty"), form.getlist("reason"),
                                                    form.getlist("note"), fillvalue=""):
                code = _code(code, products)
                if not code and not (qty or "").strip():
                    continue
                if code not in by_code:
                    raise ValueError(f"{code or 'A line'}: pick a product from the list.")
                amount = _number(qty)
                if not amount or amount <= 0:
                    raise ValueError(f"Say how much {by_code[code]['name'] or code} was thrown out.")
                if why not in REASONS:
                    raise ValueError(f"Choose why {by_code[code]['name'] or code} was thrown out.")
                rows.append({"product_code": code, "qty": amount, "reason": why, "note": (note or "").strip()[:200] or None})
            if not rows:
                raise ValueError("Nothing to record: add a product and how much.")
            if len(rows) > MAX_LINES:
                raise ValueError(f"{MAX_LINES} lines at most at a time.")
        except ValueError as e:
            error = str(e)
        if error is None:
            try:
                have = _stock_in(warehouse)
            except UnleashedError as e:
                have, error = None, f"Couldn't read the stock in {warehouse} from Unleashed: {e}"
        if error is None:
            totals = {}
            for row in rows:
                totals[row["product_code"]] = totals.get(row["product_code"], 0.0) + row["qty"]
            short = [c for c, q in totals.items() if have.get(c, {"qty": 0.0})["qty"] + 1e-9 < q]
            if short:
                error = (f"{', '.join(short)}: there's less than that in {warehouse} in Unleashed. Check the amount, "
                         "or count it first.")
        if error is None:
            lines = []
            for row in rows:
                now = have.get(row["product_code"], {"qty": 0.0, "value": 0.0, "avg": 0.0})
                line = {"product_code": row["product_code"], "change": -row["qty"],
                        "value_change": _value_change(now, -row["qty"], None),
                        "comments": (f"Waste: {row['reason']}" + (f" - {row['note']}" if row["note"] else ""))[:200]}
                if by_code[row["product_code"]]["batch"]:  # soonest expiring first
                    need, picked = row["qty"], []
                    for b in _batches(row["product_code"], warehouse):
                        take = min(need, b["qty"])
                        if take > 0:
                            picked.append({"number": b["number"], "change": -take, "expiry": None})
                            need -= take
                    if need > 1e-9:
                        error = f"{row['product_code']}: its batches in {warehouse} don't hold that much."
                        break
                    line["batches"] = picked
                lines.append(line)
            reason = _waste_reason()
        if error is None:
            try:
                made = create_adjustment(_ext()["client"], {"warehouse": warehouse, "reason": reason, "lines": lines},
                                         stock_fn=_quantities)
            except (StockWriteError, UnleashedError) as e:
                error = f"The waste wasn't recorded: {_failed(e)}"
            else:
                _saved("StockAdjustments", made)
                log.record(today, warehouse, [dict(row, description=by_code[row["product_code"]]["name"],
                                                   value=-l["value_change"]) for row, l in zip(rows, lines)],
                           made.get("AdjustmentNumber"), _person())
                worth = sum(-l["value_change"] for l in lines)
                flash(f"Recorded {len(rows)} line{'s' if len(rows) != 1 else ''} of waste, worth ${worth:,.2f}, as "
                      f"stock adjustment {made.get('AdjustmentNumber')}.", "ok")
                return redirect(url_for("dash.waste"))
    start = today.replace(day=1)
    summary = log.summary(start, today)
    lines = list(zip_longest(form.getlist("product"), form.getlist("qty"), form.getlist("reason"), form.getlist("note"),
                             fillvalue="")) if error else []
    lines += [("", "", "", "")] * max(1, 3 - len(lines))
    html = render_template("dash/waste.html", products=products, warehouses=warehouses, default_warehouse=form.get("warehouse") or default,
                           reasons=REASONS, lines=lines, error=error, summary=summary, month=start, max_lines=MAX_LINES,
                           write_problem=dashboard._write_problem())
    return (html, 400) if error else html


def _waste_reason():
    """The Unleashed adjustment reason waste goes under: one named for waste or spoilage if the
    account has one, else the first it lists (the line comments say why each was thrown out)."""
    reasons = _reasons()
    names = [r if isinstance(r, str) else (r.get("name") or r.get("AdjustmentReason") or "") for r in reasons]
    for word in ("waste", "wastage", "spoil", "write"):
        found = next((n for n in names if word in n.lower()), None)
        if found:
            return found
    return names[0] if names else "Waste"
