"""The WMS tab: storage locations, put-away, picking and goods issue, over the ledger in wms.py
and wms_ops.py.

Floor work (the "wms_floor" area): the overview, put away, picking, moving stock between
locations, and looking stock up. The rest (the "wms" area): starting a warehouse's ledger and
reconciling it, releasing orders, changing allocations, quality hold, goods issue, locations and
their labels, exceptions and the history.

Scan screens work with a Zebra scanner as keyboard input: the field in focus takes the scan, and
Enter (which the scanner sends) moves to the next empty field, or sends the form when it's full.
"""
import datetime as dt
import uuid

from flask import abort, current_app, flash, redirect, render_template, request, session, url_for
from markupsafe import Markup

import barcode128
import wms_ops
from dashboard import _ext, _person, _safe_next, bp, reports
from unleashed.client import UnleashedError
from unleashed.order_writes import OPEN_SALES, OrderError
from wms import EPS, KIND_NAMES, STATUS_NAMES, STATUSES, WmsError, fmt


def _ledger():
    return current_app.extensions["wms"]


def _today():
    return reports().today


def _submission():
    return uuid.uuid4().hex


def _key():
    return (request.form.get("submission") or "")[:64] or None


def _warehouses():
    found = [w for w in reports().warehouses() if not w.get("Obsolete")]
    default = next((w.get("WarehouseCode") for w in found if w.get("IsDefault")),
                   found[0].get("WarehouseCode") if found else None)
    return found, default


def _warehouse():
    """The warehouse the WMS pages show: ?w=, else the last one chosen, else the default."""
    found, default = _warehouses()
    codes = {w.get("WarehouseCode") for w in found}
    chosen = request.args.get("w") or request.form.get("w")
    if chosen in codes:
        session["wms_w"] = chosen
        return chosen
    return session.get("wms_w") if session.get("wms_w") in codes else default


def _names():
    return {w.get("WarehouseCode"): w.get("WarehouseName") or w.get("WarehouseCode") for w in reports().warehouses()}


def _products():
    return {p.get("ProductCode"): p for p in reports().products() if p.get("ProductCode")}


def _product_matches(scanned, code, products=None):
    """Whether a scan (a product code or the product's barcode) is product `code`."""
    text = (scanned or "").strip().lower()
    if not text:
        return False
    p = (products or _products()).get(code) or {}
    return text in {code.lower(), (p.get("Barcode") or "").strip().lower()} - {""}


def _number(raw):
    try:
        return float((raw or "").replace(",", "").strip())
    except ValueError:
        return None


def _ctx(**extra):
    w = _warehouse()
    started = _ledger().started()
    return dict(w=w, names=_names(), warehouses=_warehouses()[0], started=w in started, started_all=started,
                status_names=STATUS_NAMES, kind_names=KIND_NAMES, submission=_submission(), fmt=fmt, **extra)


def _need_started(w):
    if not _ledger().is_started(w):
        flash(f"{_names().get(w, w)} hasn't a WMS ledger yet: start it on WMS → Orders.", "warn")
        return redirect(url_for("dash.wms"))
    return None


@bp.app_template_filter("barcode_svg")
def barcode_svg(text):
    try:
        return Markup(barcode128.svg(text))
    except ValueError:
        return text


# ---------------------------------------------------------------- overview

@bp.get("/wms")
def wms():
    led, w = _ledger(), _warehouse()
    ctx = _ctx()
    if not ctx["started"]:
        return render_template("dash/wms.html", **ctx)
    balances = led.balances(warehouse=w)
    by = lambda pred: sum(b["qty"] for b in balances if pred(b))  # noqa: E731
    orders = led.orders(w)
    counts = {s: sum(1 for o in orders if o["status"] == s) for s in ("released", "picking", "staged")}
    ctx.update(
        tasks=led.tasks(w), unassigned=by(lambda b: b["kind"] == "unassigned"),
        unassigned_lines=sum(1 for b in balances if b["kind"] == "unassigned"),
        held=[b for b in balances if b["status"] == "hold"], inbound=by(lambda b: b["status"] == "inbound"),
        expired=[b for b in balances if b["expiry"] and b["expiry"] < _today().isoformat() and b["kind"] != "outbound"],
        counts=counts, open_lists=led.pick_lists(w, "open"), exceptions=led.exceptions(w),
        state=ctx["started_all"][w], locations=len(led.locations(w, kind="storage", active_only=True)))
    return render_template("dash/wms.html", **ctx)


@bp.post("/wms/start")
def wms_start():
    w = _warehouse()
    try:
        lines = wms_ops.start(current_app, w, _person())
    except (WmsError, UnleashedError) as e:
        flash(f"The ledger wasn't started: {e}", "warn")
        return redirect(url_for("dash.wms"))
    flash(f"Started the WMS ledger in {_names().get(w, w)}: {lines} product and batch line{'s' if lines != 1 else ''} "
          "from Unleashed are in UNASSIGNED. Set up the locations, then move the stock to where it sits.", "ok")
    return redirect(url_for("dash.wms_locations"))


@bp.post("/wms/reconcile")
def wms_reconcile():
    w = _warehouse()
    try:
        result = wms_ops.reconcile(current_app, w, _person())
    except (WmsError, UnleashedError) as e:
        flash(f"Not reconciled: {e}", "warn")
        return redirect(url_for("dash.wms"))
    if not (result["added"] or result["removed"] or result["unresolved"]):
        flash("The ledger matches Unleashed.", "ok")
    else:
        flash(f"Reconciled: {len(result['added'])} line(s) into UNASSIGNED, {len(result['removed'])} taken out"
              + (f", {len(result['unresolved'])} not settled (see Exceptions)" if result["unresolved"] else "") + ".", "ok")
    return redirect(url_for("dash.wms"))


# ---------------------------------------------------------------- locations

@bp.get("/wms/locations")
def wms_locations():
    led, w = _ledger(), _warehouse()
    used = {}
    for b in led.balances(warehouse=w):
        used[b["location_id"]] = used.get(b["location_id"], 0) + 1
    return render_template("dash/wms_locations.html", locations=led.locations(w), used=used, **_ctx())


def _location_form(location=None, error=None, values=None):
    v = values or (dict(location) if location else {"kind": "storage", "active": 1, "pick_sequence": ""})
    html = render_template("dash/wms_location_form.html", location=location, v=v, error=error, **_ctx())
    return (html, 400) if error else html


@bp.route("/wms/locations/new", methods=["GET", "POST"])
def wms_location_new():
    w = _warehouse()
    blocked = _need_started(w)
    if blocked:
        return blocked
    if request.method == "GET":
        return _location_form()
    values = dict(request.form.items(), active=bool(request.form.get("active")), kind="storage")
    try:
        new_id = _ledger().save_location(None, w, values)
    except WmsError as e:
        return _location_form(error=str(e), values=values)
    flash(f"Added location {_ledger().location(new_id)['code']}.", "ok")
    return redirect(url_for("dash.wms_locations") if not request.form.get("another")
                    else url_for("dash.wms_location_new"))


@bp.route("/wms/locations/<int:location_id>/edit", methods=["GET", "POST"])
def wms_location_edit(location_id):
    location = _ledger().location(location_id)
    if location is None:
        abort(404)
    if request.method == "GET":
        return _location_form(location)
    values = dict(request.form.items(), active=bool(request.form.get("active")), kind=location["kind"])
    try:
        _ledger().save_location(location_id, location["warehouse"], values)
    except WmsError as e:
        return _location_form(location, str(e), dict(location, **values))
    flash(f"Saved location {values.get('code', '').upper() or location['code']}.", "ok")
    return redirect(url_for("dash.wms_locations"))


@bp.get("/wms/locations/<int:location_id>")
def wms_location(location_id):
    led = _ledger()
    location = led.location(location_id)
    if location is None:
        abort(404)
    names = {c: p.get("ProductDescription") for c, p in _products().items()}
    return render_template("dash/wms_location.html", location=location, rows=led.balances(location_id=location_id),
                           history=led.transactions(location_id=location_id, limit=50), codes=led.location_codes(),
                           products=names, **_ctx())


@bp.get("/wms/labels")
def wms_labels():
    led = _ledger()
    ids = {int(i) for i in request.args.getlist("id") if i.isdigit()}
    w = _warehouse()
    chosen = [l for l in led.locations(w) if (not ids or l["id"] in ids) and l["active"]]
    return render_template("dash/wms_labels.html", locations=chosen, names=_names(), w=w)


# ---------------------------------------------------------------- stock inquiry

@bp.get("/wms/stock")
def wms_stock():
    led, w = _ledger(), _warehouse()
    blocked = _need_started(w)
    if blocked:
        return blocked
    q = (request.args.get("q") or "").strip()
    status = request.args.get("status") or ""
    batch = (request.args.get("batch") or "").strip()
    expiring = request.args.get("expiring") or ""
    products = _products()
    rows = led.balances(warehouse=w, status=status or None)
    if q:
        ql = q.lower()
        location = led.find_location(w, q)
        rows = [r for r in rows if (location and r["location_id"] == location["id"]) or ql in r["product_code"].lower()
                or ql in (products.get(r["product_code"], {}).get("ProductDescription") or "").lower()
                or _product_matches(q, r["product_code"], products)]
    if batch:
        rows = [r for r in rows if batch.lower() in r["batch"].lower()]
    if expiring:
        try:
            by = _today() + dt.timedelta(days=int(expiring))
            rows = [r for r in rows if r["expiry"] and r["expiry"] <= by.isoformat()]
        except ValueError:
            pass
    return render_template("dash/wms_stock.html", rows=rows, q=q, status=status, batch=batch, expiring=expiring,
                           products={c: p.get("ProductDescription") for c, p in products.items()},
                           statuses=STATUSES, today=_today().isoformat(), **_ctx())


@bp.post("/wms/hold")
def wms_hold():
    """Put stock on quality hold, or release it (back to available, or inbound in staging)."""
    led = _ledger()
    back = _safe_next(request.form.get("back"), url_for("dash.wms_stock"))
    rows = [b for b in led.balances() if str(b["id"]) == request.form.get("balance")]
    if not rows:
        flash("That stock isn't there any more.", "warn")
        return redirect(back)
    b = rows[0]
    qty = _number(request.form.get("qty")) or b["qty"] - b["allocated"]
    action = request.form.get("action")
    if action == "hold" and b["status"] in ("available", "inbound"):
        to = "hold"
    elif action == "release" and b["status"] == "hold":
        to = "inbound" if b["kind"] == "inbound" else "available"
    else:
        flash("That stock can't be held or released from here.", "warn")
        return redirect(back)
    note = (request.form.get("note") or "").strip()
    try:
        led.post([{"kind": "hold" if to == "hold" else "release", "warehouse": b["warehouse"],
                   "product_code": b["product_code"], "batch": b["batch"], "qty": qty,
                   "from": (b["location_id"], b["status"]), "to": (b["location_id"], to), "ref_type": "quality",
                   "note": note or ("Quality hold" if to == "hold" else "Released from quality hold")}], _person(), _key())
    except WmsError as e:
        flash(str(e), "warn")
        return redirect(back)
    flash(f"{'Held' if to == 'hold' else 'Released'} {fmt(qty)} {b['product_code']}"
          f"{' batch ' + b['batch'] if b['batch'] else ''} at {b['location']}.", "ok")
    return redirect(back)


# ---------------------------------------------------------------- put away

@bp.get("/wms/putaway")
def wms_putaway():
    led, w = _ledger(), _warehouse()
    blocked = _need_started(w)
    if blocked:
        return blocked
    tasks = led.tasks(w)
    held = {(b["product_code"], b["batch"]) for b in led.balances(warehouse=w, kind="inbound", status="hold")}
    names = {c: p.get("ProductDescription") for c, p in _products().items()}
    suggestions = {t["id"]: led.suggest(w, t["product_code"]) for t in tasks}
    return render_template("dash/wms_putaway.html", tasks=tasks, held=held, products=names, suggestions=suggestions,
                           **_ctx())


@bp.route("/wms/putaway/<int:task_id>", methods=["GET", "POST"])
def wms_putaway_task(task_id):
    led = _ledger()
    task = led.task(task_id)
    if task is None:
        abort(404)
    suggestion = led.suggest(task["warehouse"], task["product_code"])
    product = _products().get(task["product_code"], {})

    def page(error=None):
        html = render_template("dash/wms_scan_putaway.html", task=task, suggestion=suggestion, product=product,
                               error=error, typed=request.form if request.method == "POST" else {}, **_ctx())
        return (html, 400) if error else html

    if request.method == "GET":
        if task["status"] != "open":
            flash("That put-away is done.", "ok")
            return redirect(url_for("dash.wms_putaway"))
        return page()
    if not _product_matches(request.form.get("product"), task["product_code"]):
        return page(f"That isn't {task['product_code']}: scan the product (or type its code).")
    if task["batch"] and (request.form.get("batch") or "").strip() != task["batch"]:
        return page(f"That isn't batch {task['batch']}: scan or type the batch on the label.")
    location = led.find_location(task["warehouse"], request.form.get("location"))
    if location is None:
        return page("That location isn't in this warehouse: scan its label.")
    qty = _number(request.form.get("qty"))
    if qty is None:
        return page("Enter how many were put away.")
    try:
        done = led.put_away(task_id, location, qty, _person(), _key())
    except WmsError as e:
        return page(str(e))
    flash(f"Put {fmt(qty)} {task['product_code']} away in {location['code']}."
          + ("" if done["status"] == "done" else f" {fmt(done['qty'] - done['done_qty'])} left."), "ok")
    return redirect(url_for("dash.wms_putaway") if done["status"] == "done" else
                    url_for("dash.wms_putaway_task", task_id=task_id))


# ---------------------------------------------------------------- move between locations

@bp.route("/wms/move", methods=["GET", "POST"])
def wms_move():
    led, w = _ledger(), _warehouse()
    blocked = _need_started(w)
    if blocked:
        return blocked
    source = led.find_location(w, request.values.get("from"))
    names = {c: p.get("ProductDescription") for c, p in _products().items()}

    def page(error=None):
        rows = [b for b in led.balances(location_id=source["id"]) if b["status"] in ("available", "hold")
                and b["qty"] - b["allocated"] > EPS] if source else []
        html = render_template("dash/wms_move.html", source=source, rows=rows, products=names, error=error,
                               typed=request.form, scanned=request.values.get("from") or "", **_ctx())
        return (html, 400) if error else html

    if request.method == "GET" or not request.form.get("balance"):
        if request.values.get("from") and source is None:
            return page("That location isn't in this warehouse: scan its label.")
        return page()
    if source is None:
        return page("Scan the location it comes from.")
    rows = [b for b in led.balances(location_id=source["id"]) if str(b["id"]) == request.form.get("balance")]
    if not rows:
        return page("That stock isn't there any more.")
    b = rows[0]
    target = led.find_location(w, request.form.get("to"))
    if target is None or target["kind"] != "storage" or not target["active"]:
        return page("Scan an active storage location to move it to.")
    if target["id"] == source["id"]:
        return page("It's there already: scan another location.")
    qty = _number(request.form.get("qty"))
    if qty is None:
        return page("Enter how many move.")
    try:
        led.post([{"kind": "move", "warehouse": w, "product_code": b["product_code"], "batch": b["batch"], "qty": qty,
                   "from": (source["id"], b["status"]), "to": (target["id"], b["status"]), "ref_type": "move",
                   "note": (request.form.get("note") or "").strip() or None}], _person(), _key())
    except WmsError as e:
        return page(str(e))
    flash(f"Moved {fmt(qty)} {b['product_code']}{' batch ' + b['batch'] if b['batch'] else ''} from {source['code']} "
          f"to {target['code']}.", "ok")
    return redirect(url_for("dash.wms_move", **{"from": source["code"]}))


# ---------------------------------------------------------------- orders and allocation

def _open_sales(w):
    """Open sales orders shipping from `w` (Parked, Placed, Backordered), oldest first."""
    found = reports().sales_orders(status=",".join(OPEN_SALES))
    return sorted((o for o in found if o["warehouse"] == w and o["status"] in OPEN_SALES),
                  key=lambda o: (o["required_date"] or o["order_date"] or dt.date.max, o["number"]))


@bp.get("/wms/orders")
def wms_orders():
    led, w = _ledger(), _warehouse()
    ctx = _ctx()
    if not ctx["started"]:
        return render_template("dash/wms_orders.html", sales=[], wms_orders={}, **ctx)
    sales = _open_sales(w)
    return render_template("dash/wms_orders.html", sales=sales, wms_orders={o["order_number"]: o for o in led.orders(w)},
                           state=ctx["started_all"][w], **ctx)


@bp.post("/wms/orders/<number>/release")
def wms_release(number):
    try:
        _, plan, shortages, note = wms_ops.release(current_app, number, _person(), _today())
    except (WmsError, OrderError, UnleashedError) as e:
        flash(f"{number} wasn't released: {e}", "warn")
        return redirect(_safe_next(request.form.get("back"), url_for("dash.wms_orders")))
    flash(f"Released {number}: {len(plan)} pick{'s' if len(plan) != 1 else ''} allocated"
          + (f"; short of {', '.join(fmt(s['short']) + ' ' + s['product_code'] for s in shortages)}" if shortages else "")
          + ". It's placed in Unleashed.", "ok" if not shortages else "warn")
    if note:
        flash(note, "warn")
    return redirect(url_for("dash.wms_order", number=number))


@bp.get("/wms/orders/<number>")
def wms_order(number):
    led = _ledger()
    order = led.order(number)
    so = reports().sales_order(number)
    if order is None and so is None:
        abort(404)
    allocations = led.allocations(order_number=number)
    others = {}
    for a in allocations:
        if a["status"] == "allocated" and a["picked"] <= EPS and a["product_code"] not in others:
            others[a["product_code"]] = [b for b in led.balances(warehouse=a["warehouse"], product=a["product_code"],
                                                                 status="available", kind="storage")
                                         if b["qty"] - b["allocated"] >= a["qty"] - EPS]
    return render_template("dash/wms_order.html", order=order, so=so, allocations=allocations, changes=led.changes(number),
                           others=others, **_ctx())


@bp.post("/wms/orders/<number>/cancel")
def wms_order_cancel(number):
    try:
        _ledger().cancel_order(number, _person(), (request.form.get("why") or "").strip() or "release cancelled")
    except WmsError as e:
        flash(str(e), "warn")
        return redirect(url_for("dash.wms_order", number=number))
    flash(f"Cancelled the release of {number}: its stock is free again. (It stays placed in Unleashed.)", "ok")
    return redirect(url_for("dash.wms_orders"))


@bp.post("/wms/orders/<number>/unpick")
def wms_unpick(number):
    try:
        _ledger().unpick(number, _person(), _key())
    except WmsError as e:
        flash(str(e), "warn")
        return redirect(url_for("dash.wms_order", number=number))
    flash(f"Put {number}'s picked stock back where it came from; it's still allocated to it.", "ok")
    return redirect(url_for("dash.wms_order", number=number))


@bp.post("/wms/allocations/<int:allocation_id>/change")
def wms_allocation_change(allocation_id):
    led = _ledger()
    a = led.allocation(allocation_id)
    if a is None:
        abort(404)
    back = url_for("dash.wms_order", number=a["order_number"])
    choice = (request.form.get("to") or "").split("|", 1)
    why = (request.form.get("why") or "").strip()
    if len(choice) != 2 or not choice[0].isdigit():
        flash("Choose where it's picked from instead.", "warn")
        return redirect(back)
    if not why:
        flash("Say why the allocation changes: it's kept with the order.", "warn")
        return redirect(back)
    try:
        led.change_allocation(allocation_id, int(choice[0]), choice[1], _person(), why)
    except WmsError as e:
        flash(str(e), "warn")
        return redirect(back)
    flash("Allocation changed.", "ok")
    return redirect(back)


# ---------------------------------------------------------------- picking

@bp.get("/wms/picks")
def wms_picks():
    led, w = _ledger(), _warehouse()
    blocked = _need_started(w)
    if blocked:
        return blocked
    waiting = [o for o in led.orders(w, statuses=("released", "picking"))
               if any(a["status"] == "allocated" and not a["pick_list_id"] for a in led.allocations(o["order_number"]))]
    lists = []
    for p in led.pick_lists(w)[:30]:
        lines = led.allocations(pick_list_id=p["id"])
        lists.append(dict(p, lines=len(lines), left=sum(1 for l in lines if l["status"] == "allocated"),
                          orders=sorted({l["order_number"] for l in lines})))
    return render_template("dash/wms_picks.html", waiting=waiting, lists=lists, **_ctx())


@bp.post("/wms/picks/new")
def wms_pick_new():
    w = _warehouse()
    numbers = request.form.getlist("order")
    if not numbers:
        flash("Tick the orders to pick.", "warn")
        return redirect(url_for("dash.wms_picks"))
    try:
        list_id = _ledger().make_pick_list(w, set(numbers), _person())
    except WmsError as e:
        flash(str(e), "warn")
        return redirect(url_for("dash.wms_picks"))
    return redirect(url_for("dash.wms_pick_list", list_id=list_id))


@bp.get("/wms/picks/<int:list_id>")
def wms_pick_list(list_id):
    led = _ledger()
    pick_list = led.pick_list(list_id)
    if pick_list is None:
        abort(404)
    lines = led.allocations(pick_list_id=list_id)
    names = {c: p.get("ProductDescription") for c, p in _products().items()}
    return render_template("dash/wms_pick_list.html", pick_list=pick_list, lines=lines, products=names,
                           print_view=request.args.get("print") == "1", **_ctx())


@bp.route("/wms/picks/<int:list_id>/lines/<int:allocation_id>", methods=["GET", "POST"])
def wms_pick_line(list_id, allocation_id):
    led = _ledger()
    a = led.allocation(allocation_id)
    if a is None or a["pick_list_id"] != list_id:
        abort(404)
    product = _products().get(a["product_code"], {})
    lines = led.allocations(pick_list_id=list_id)

    def next_line():
        return next((l for l in lines if l["status"] == "allocated" and l["id"] != allocation_id), None)

    def page(error=None):
        html = render_template("dash/wms_scan_pick.html", a=a, list_id=list_id, product=product, error=error,
                               typed=request.form if request.method == "POST" else {},
                               left=sum(1 for l in lines if l["status"] == "allocated"), **_ctx())
        return (html, 400) if error else html

    if request.method == "GET":
        if a["status"] != "allocated":
            flash("That line is picked.", "ok")
            return redirect(url_for("dash.wms_pick_list", list_id=list_id))
        return page()
    short = request.form.get("short") == "1"
    location = led.find_location(a["warehouse"], request.form.get("location"))
    if not short:
        if location is None or location["id"] != a["location_id"]:
            return page(f"Wrong location: this pick is at {a['location']}. Scan that label.")
        if not _product_matches(request.form.get("product"), a["product_code"]):
            return page(f"That isn't {a['product_code']}: scan the product (or type its code).")
        if a["batch"] and (request.form.get("batch") or "").strip() != a["batch"]:
            return page(f"That isn't batch {a['batch']}: pick that batch, or report it short.")
    qty = _number(request.form.get("qty"))
    if qty is None:
        qty = 0.0 if short else None
    if qty is None:
        return page("Enter how many were picked.")
    left = a["qty"] - a["picked"]
    if not short and qty < left - EPS:
        return page(f"That's {fmt(qty)} of {fmt(left)}. Pick them all, or report the rest short (below).")
    try:
        led.pick(allocation_id, qty, _person(), _key(),
                 short_note=((request.form.get("note") or "").strip() or "Not found where it should be") if short else None)
    except WmsError as e:
        return page(str(e))
    led.close_pick_list_if_done(list_id)
    if short:
        flash(f"Reported {fmt(left - qty)} {a['product_code']} short at {a['location']}; it's off the order's "
              "allocation and listed under Exceptions.", "warn")
    else:
        flash(f"Picked {fmt(qty)} {a['product_code']} from {a['location']}.", "ok")
    following = next_line()
    return redirect(url_for("dash.wms_pick_line", list_id=list_id, allocation_id=following["id"]) if following
                    else url_for("dash.wms_pick_list", list_id=list_id))


# ---------------------------------------------------------------- outbound

@bp.get("/wms/outbound")
def wms_outbound():
    led, w = _ledger(), _warehouse()
    blocked = _need_started(w)
    if blocked:
        return blocked
    orders = []
    for o in led.orders(w, statuses=("picking", "staged")):
        allocations = [a for a in led.allocations(o["order_number"]) if a["status"] in ("allocated", "picked")]
        orders.append(dict(o, picked=sum(a["picked"] for a in allocations),
                           asked=sum(a["qty"] for a in allocations),
                           waiting=sum(1 for a in allocations if a["status"] == "allocated")))
    staged = led.balances(warehouse=w, kind="outbound")
    return render_template("dash/wms_outbound.html", orders=orders, staged=staged, **_ctx())


@bp.post("/wms/orders/<number>/issue")
def wms_issue(number):
    try:
        backorder = wms_ops.issue(current_app, number, _person(), _today(), split=request.form.get("split") == "1")
    except (WmsError, OrderError, UnleashedError) as e:
        flash(str(e), "warn")
        return redirect(url_for("dash.wms_order", number=number))
    from order_pages import _saved, _sync_soon
    so = reports().sales_order(number)
    if so and _ext()["client"] is not None:
        from unleashed.order_writes import _get
        _saved("SalesOrders", _get(_ext()["client"], "SalesOrders", so["guid"]))
    _sync_soon()
    flash(f"Issued {number}: completed in Unleashed with the batches picked"
          + (f"; the rest is backorder {backorder} (parked)." if backorder else "."), "ok")
    return redirect(url_for("dash.wms_outbound"))


# ---------------------------------------------------------------- exceptions and history

@bp.get("/wms/exceptions")
def wms_exceptions():
    led, w = _ledger(), _warehouse()
    show = request.args.get("show") or "open"
    return render_template("dash/wms_exceptions.html", rows=led.exceptions(w, None if show == "all" else "open"),
                           show=show, codes=led.location_codes(), **_ctx())


@bp.post("/wms/exceptions/<int:exception_id>/resolve")
def wms_exception_resolve(exception_id):
    _ledger().resolve(exception_id, _person(), request.form.get("resolution"))
    flash("Marked resolved.", "ok")
    return redirect(url_for("dash.wms_exceptions"))


@bp.get("/wms/history")
def wms_transactions():
    led, w = _ledger(), _warehouse()
    product = (request.args.get("product") or "").strip()
    batch = (request.args.get("batch") or "").strip()
    ref = (request.args.get("ref") or "").strip()
    kind = request.args.get("kind") or ""
    location = led.find_location(w, request.args.get("location")) if request.args.get("location") else None
    rows = led.transactions(warehouse=w, product=product or None, batch=batch or None, kind=kind or None, ref=ref or None,
                            location_id=location["id"] if location else None)
    kinds = ("opening", "receipt", "putaway", "move", "hold", "release", "pick", "unpick", "issue", "transfer_out",
             "transfer_in", "reconcile")
    return render_template("dash/wms_transactions.html", rows=rows, codes=led.location_codes(), product=product,
                           batch=batch, ref=ref, kind=kind, kinds=kinds, location=request.args.get("location") or "",
                           **_ctx())


@bp.get("/wms/trace")
def wms_trace():
    """A batch from its receipt through every location to the orders it went out on."""
    led = _ledger()
    product = (request.args.get("product") or "").strip()
    batch = (request.args.get("batch") or "").strip()
    rows = led.transactions(product=product or None, batch=batch, limit=2000) if batch else []
    rows = list(reversed(rows))
    receipts = sorted({r["ref_number"] for r in rows if r["kind"] in ("receipt", "transfer_in") and r["ref_number"]})
    sales = sorted({r["ref_number"] for r in rows if r["kind"] == "issue" and r["ref_number"]})
    return render_template("dash/wms_trace.html", rows=rows, product=product, batch=batch, receipts=receipts, sales=sales,
                           codes=led.location_codes(), now=led.balances(product=product or None, batch=batch) if batch else [],
                           **_ctx())
