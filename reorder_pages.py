"""Pages for reordering by vendor delivery schedule (reorder.py) and, for admins only, what each
store is expected to order next (forecast.py).

  Purchases -> Reorder plan         what to order from each vendor, by when
  Purchases -> Delivery schedules   each vendor's "ordered by ... delivered ..." (set by Warehouse)
  Store orders -> Forecast          admins only, for now: what each store will order next
"""
import datetime as dt

from flask import abort, current_app, flash, redirect, render_template, request, url_for

import forecast
import reorder
from dashboard import _ext, _person, admin_only, bp, is_admin, reports
from unleashed.client import UnleashedError


def schedules():
    return current_app.extensions["vendor_schedules"]


def local_now():
    """Now, on the business's clock (a fixed NOW or TODAY in the settings, for tests, wins)."""
    fixed = current_app.config.get("NOW")
    if fixed:
        return fixed
    ext = _ext()
    now = dt.datetime.now(ext.get("display_tz")).replace(tzinfo=None) if ext.get("display_tz") else dt.datetime.now()
    today = ext["today_fn"]()
    return now if now.date() == today else dt.datetime.combine(today, now.time())


def current_plan():
    return reorder.plan_from(reports(), schedules().all(), local_now())


@bp.get("/purchases/plan")
def reorder_plan():
    """What to order from each vendor and by when."""
    error, vendors = None, []
    try:
        vendors = current_plan()
    except UnleashedError as e:
        error = str(e)
    everything = bool(request.args.get("all"))
    return render_template("dash/reorder_plan.html", vendors=vendors, error=error, now=local_now(), everything=everything,
                           due=[v for v in vendors if v["to_order"]], unset=[v for v in vendors if v["mode"] == "none"],
                           history_days=reorder.HISTORY_DAYS)


def _vendor_or_404(code):
    for s in reports().suppliers():
        if s.get("SupplierCode") == code:
            return s
    abort(404)


@bp.get("/purchases/schedules")
def vendor_schedules():
    """Every vendor's delivery schedule."""
    saved = schedules().all()
    suppliers = sorted((s for s in reports().suppliers() if not s.get("Obsolete")),
                       key=lambda s: (s.get("SupplierName") or "").lower())
    now = local_now()
    rows = []
    for s in suppliers:
        mine = saved.get(s.get("SupplierCode")) or {"rules": [], "lead_days": None, "safety_days": None, "cover_days": None}
        slots = reorder.order_slots(mine, now, count=1)
        rows.append({"code": s.get("SupplierCode"), "name": s.get("SupplierName") or s.get("SupplierCode"),
                     "schedule": mine, "next": slots[0] if slots else None})
    return render_template("dash/vendor_schedules.html", rows=rows, days=reorder.DAY_NAMES, vendor=None)


@bp.route("/purchases/schedules/<code>", methods=["GET", "POST"])
def vendor_schedule(code):
    """One vendor's delivery schedule: when an order placed by a day and time is delivered."""
    supplier = _vendor_or_404(code)
    saved, error = schedules().get(code), None
    if request.method == "POST":
        form = request.form
        typed = list(zip(form.getlist("order_day"), form.getlist("order_time"), form.getlist("deliver_day"),
                         form.getlist("extra_weeks")))
        try:
            n = schedules().save(code, typed, form.get("lead_days"), form.get("safety_days"), form.get("cover_days"),
                                 _person())
        except reorder.ReorderError as e:
            error = str(e)
            saved = {"rules": [{"order_day": int(d) if d.isdigit() else None, "order_time": t,
                                "deliver_day": int(a) if a.isdigit() else None, "extra_weeks": int(w) if w.isdigit() else 0}
                               for d, t, a, w in typed if d != ""],
                     "lead_days": form.get("lead_days"), "safety_days": form.get("safety_days"),
                     "cover_days": form.get("cover_days")}
        else:
            name = supplier.get("SupplierName") or code
            flash(f"Saved {name}'s delivery schedule ({n} order day{'s' if n != 1 else ''})." if n
                  else f"Saved {name}'s reorder settings.", "ok")
            return redirect(url_for("dash.vendor_schedules"))
    blank = {"order_day": None, "order_time": "", "deliver_day": None, "extra_weeks": 0}
    rules = list(saved["rules"]) + [blank] * max(1, 3 - len(saved["rules"]))
    html = render_template("dash/vendor_schedules.html", vendor=supplier, schedule=saved, rules=rules, error=error,
                           days=reorder.DAY_NAMES, default_safety=reorder.DEFAULT_SAFETY_DAYS,
                           default_cover=reorder.DEFAULT_COVER_DAYS, rows=[])
    return (html, 400) if error else html


# ---------------------------------------------------------------- store forecast (admins only)

def store_forecasts(only=None):
    """[{"code", "name", **forecast.store_forecast()}] for the stores (Settings -> COGS), or `only`."""
    r = reports()
    today = r.today
    names = {c.get("CustomerCode"): c.get("CustomerName") or c.get("CustomerCode") for c in r.customers()}
    found = []
    for code in r.cogs_settings()["stores"]:
        if only and code != only:
            continue
        orders = r.sales_orders(today - dt.timedelta(weeks=forecast.HISTORY_WEEKS), today, customer=code)
        found.append({"code": code, "name": names.get(code, code),
                      **forecast.store_forecast([o for o in orders if o["customer_code"] == code], today)})
    return found


@bp.get("/store-orders/forecast")
@admin_only
def store_forecast():
    """What each store is expected to order next, from the sales orders made to it. Admins only."""
    error, stores = None, []
    try:
        stores = store_forecasts()
    except UnleashedError as e:
        error = str(e)
    chosen = request.args.get("store") or (stores[0]["code"] if stores else None)
    return render_template("dash/store_forecast.html", stores=stores, error=error, chosen=chosen,
                           store=next((s for s in stores if s["code"] == chosen), None), today=reports().today,
                           day_names=forecast.DAY_NAMES, weeks=forecast.HISTORY_WEEKS, min_orders=forecast.MIN_ORDERS)


def forecast_lines(customer):
    """(sales order lines, the day they're for) from a store's forecast, for an admin's draft
    order; ([], None) for anyone else, or a customer that isn't a store with enough history."""
    if not is_admin():
        return [], None
    found = next(iter(store_forecasts(only=customer)), None)
    if not found or not found["enough"]:
        return [], None
    return [{"product_code": l["product_code"], "qty": l["qty"],
             "hint": f"Forecast: usually {reorder_qty(l['usual'])} on "
                     + ("most orders" if l["every"] is not None and l["every"] < 1.5 else
                        f"about one order in {round(l['every'])}" if l["every"] else "an order")
                     + f"; last {reorder_qty(l['last_qty'])} on {l['last_date']:%b} {l['last_date'].day}"}
            for l in found["lines"]], found["next_date"]


def reorder_qty(value):
    return "—" if value is None else f"{float(value):,.2f}".rstrip("0").rstrip(".")
