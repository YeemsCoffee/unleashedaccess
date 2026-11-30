"""Pages for reordering by vendor delivery schedule (reorder.py) and, for admins only, what each
store is expected to order next (forecast.py).

  Purchases -> Reorder plan         what to order from each vendor, by when
  Purchases -> Delivery schedules   each vendor's "ordered by ... delivered ..." (set by Warehouse)
  Store orders -> Forecast          admins only, for now: what each store will order next
"""
import datetime as dt
import json

from flask import abort, current_app, flash, redirect, render_template, request, url_for

import forecast
import forecast_ml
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

def stores_history(r):
    """({store: its sales orders}, {store: them as the forecasts read them}) for the stores
    (Settings -> COGS), as far back as the trained models go."""
    today = r.today
    sales, history = {}, {}
    for code in r.cogs_settings()["stores"]:
        orders = r.sales_orders(today - dt.timedelta(weeks=forecast_ml.TRAIN_WEEKS), today, customer=code)
        sales[code] = [o for o in orders if o["customer_code"] == code]
        history[code] = [o for o in forecast.store_orders(sales[code]) if o["date"] <= today]
    return sales, history


def stores_sales(app, today, now=None):
    """{store: {day: ...}}: the stores' sales from Square as far back as the models train. Today's
    count once the stores have closed (STORES_CLOSE_HOUR, and 45 minutes for the last of them to
    be read); until then they're still coming in, and it's up to yesterday. `now`: the business's
    local time (local_now() when left out). {} when Square isn't set up."""
    found = app.extensions["square"].by_store(today - dt.timedelta(weeks=forecast_ml.TRAIN_WEEKS + 6))
    now = now or local_now()
    closed = dt.datetime.combine(today, dt.time(min(int(app.config.get("STORES_CLOSE_HOUR", 17)), 23))) + dt.timedelta(minutes=45)
    last = today if now >= closed else today - dt.timedelta(days=1)
    return {store: {day: v for day, v in days.items() if day <= last} for store, days in found.items()}


def refresh_forecast(app, force=False):
    """Train the store forecast's models on what they haven't seen. It's called after each sync,
    and trains at night: from FORECAST_TRAIN_HOUR (business time) on, when the stores have closed
    and the day's orders are completed, so nothing half-entered is learned. Before that hour it
    leaves the models alone, unless there are none yet or `force` (the Train now button)."""
    with app.app_context():
        try:
            models = app.extensions["forecast_models"]
            night = local_now().hour >= int(app.config.get("FORECAST_TRAIN_HOUR", 22))
            if not (force or night or models.get() is None):
                return
            r = app.extensions["unleashed"]["reports"]
            _, history = stores_history(r)
            if any(history.values()):
                models.current(history, wait=True, sales=stores_sales(app, r.today))
        except forecast_ml.NotTrained:
            pass  # too little to train on yet; the page says so
        except Exception as e:  # noqa: BLE001 (the sync, and the rules, carry on)
            app.logger.warning("Training the store forecast after the sync failed: %s", e)


# ---------------------------------------------------------------- Square (admins, under Settings)

_square_work = {"thread": None}


def sync_square(app, force=False):
    """Read the stores' sales from Square (square.py), when it's set up: after each sync, and
    from the Sync button. Another instance having done it in the last 10 minutes is enough,
    unless `force`. Returns what was read, or None when nothing was."""
    import square
    with app.app_context():
        client = square.client_for(app.config)
        sales = app.extensions["square"]
        if client is None:
            return None
        state = sales.state()
        if not force and state.get("synced_at") and state.get("complete"):
            try:
                age = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(state["synced_at"]).replace(tzinfo=dt.timezone.utc)
                if age < dt.timedelta(minutes=10):
                    return None
            except ValueError:
                pass
        try:
            return sales.sync(client)
        except square.SquareError as e:
            app.logger.warning("Square wasn't read: %s", e)
        except Exception as e:  # noqa: BLE001 (the sync, and the forecast, carry on)
            app.logger.warning("Reading Square failed: %s", e)
        return None


@bp.route("/settings/square", methods=["GET", "POST"])
@admin_only
def square_setup():
    """Square: whether it's connected, which location is which store, and the sales read."""
    import threading

    import square
    config, sales = current_app.config, current_app.extensions["square"]
    client = square.client_for(config)
    back = url_for("dash.square_setup")
    stores = [(code, name) for code, name in _store_names().items()]
    if request.method == "POST":
        action = request.form.get("action")
        if client is None:
            flash("Square isn't connected yet: it needs SQUARE_ACCESS_TOKEN in the settings.", "warn")
        elif action == "locations":
            try:
                sales.save_locations(client.locations())
                flash("Read the locations from Square.", "ok")
            except square.SquareError as e:
                flash(str(e), "warn")
        elif action == "stores":
            known = {code for code, _ in stores}
            chosen = {l["location_id"]: request.form.get(f"store-{l['location_id']}", "") for l in sales.locations()}
            if any(code and code not in known for code in chosen.values()):
                flash("Choose each location's store from the list.", "warn")
            else:
                try:
                    sales.set_stores(chosen, _person())
                    flash("Saved which location is which store. Its sales are read at the next sync, or press Sync now.", "ok")
                except square.SquareError as e:
                    flash(str(e), "warn")
        elif action == "sync":
            working = _square_work["thread"]
            if working is not None and working.is_alive():
                flash("Square is being read now.", "ok")
            else:
                app = current_app._get_current_object()
                _square_work["thread"] = threading.Thread(target=sync_square, args=(app, True), name="square-sync", daemon=True)
                _square_work["thread"].start()
                flash("Reading Square now, in the background. Open this page again in a minute to see how far it's got.", "ok")
        return redirect(back)
    today = reports().today
    locations = sales.locations()
    for l in locations:
        l["week"] = None
        if l["store_code"] and l["last"]:
            rows = sales.db.query("SELECT SUM(net) AS net, SUM(orders) AS orders FROM square_days WHERE location_id = ? AND day > ?",
                                  (l["location_id"], (today - dt.timedelta(days=7)).isoformat()))
            l["week"] = rows[0] if rows and rows[0]["net"] is not None else None
            l["top"] = sales.top_items(l["location_id"], today - dt.timedelta(days=7), today, 5)
    working = _square_work["thread"]
    return render_template("dash/square.html", connected=client is not None, mock=bool(config.get("SQUARE_MOCK")),
                           environment=config.get("SQUARE_ENVIRONMENT") or "production", locations=locations, stores=stores,
                           state=sales.state(), syncing=working is not None and working.is_alive(),
                           weeks=square.HISTORY_WEEKS, target=today - dt.timedelta(weeks=square.HISTORY_WEEKS))


def _store_names():
    """{store code: name} for the stores (Settings -> COGS)."""
    r = reports()
    names = {c.get("CustomerCode"): c.get("CustomerName") or c.get("CustomerCode") for c in r.customers()}
    return {code: names.get(code, code) for code in r.cogs_settings()["stores"]}


LIKE_KEY = "forecast_like"  # {a new store: {"like": the store it's forecast like, "scale": percent}}


def store_likes():
    rows = current_app.extensions["db"].query("SELECT value FROM app_settings WHERE key = ?", (LIKE_KEY,))
    try:
        return json.loads(rows[0]["value"]) if rows else {}
    except ValueError:
        return {}


def _basket(orders):
    """The average units on one of a store's last 20 orders."""
    last = orders[-20:]
    return sum(sum(o["lines"].values()) for o in last) / len(last) if last else 0.0


def store_forecasts(only=None):
    """([one for each store (Settings -> COGS), or just `only`], the trained models).

    Three forecasts side by side: the rules (forecast.py) and the two trained kinds
    (forecast_ml.py: "simple" and "boosted"). Each store: {"code", "name",
    **forecast.store_forecast() (the rules), "models": {kind: {"lines", "checked": {date: ...},
    "accuracy"}}, "better": the kind that's been most right ("rules" among them) or None,
    "combined": every product any of them expects on the next order, [{"product_code",
    "description", "rules", "simple", "boosted" (quantities), "chance": {kind: 0 to 1}, **the
    rules' facts about it}], "neither": the products none expects, "like": for a store too new to
    forecast, the forecast borrowed from another (see store_likes()), or None}.

    The models: {"problem": why there are none, or None, "stale": True while they're being
    trained on newer orders, **ForecastModels.current()}."""
    r = reports()
    today = r.today
    names = {c.get("CustomerCode"): c.get("CustomerName") or c.get("CustomerCode") for c in r.customers()}
    sales, history = stores_history(r)
    sold = stores_sales(current_app, today)
    views = forecast_ml.sales_views(sold)
    model = {"problem": None, "stale": False}
    try:
        model.update(current_app.extensions["forecast_models"].current(history, sales=sold))
    except forecast_ml.NotTrained as e:
        model["problem"] = str(e)
    except Exception as e:  # noqa: BLE001 (the rules carry on alone)
        current_app.logger.warning("The trained store forecast failed: %s", e)
        model["problem"] = "The trained models couldn't be worked out this time; the rules below are unaffected."
    chain = forecast_ml.chain_index(history)
    found = []
    for code in sales:
        store = {"code": code, "name": names.get(code, code), **forecast.store_forecast(sales[code], today),
                 "models": {}, "better": None, "like": None, "sold": _sold_lately(sold.get(code), today)}
        rules = {l["product_code"]: l for l in store["lines"] + store["not_due"]}
        expected = {}
        if store["enough"] and not model["problem"]:
            try:
                rows = forecast_ml.product_rows(history[code], store["next_date"], chain, code, views.get(code))
                for kind in forecast_ml.KINDS:
                    part = model.get(kind) or {}
                    if not part.get("model"):
                        continue
                    answers = forecast_ml.answer(part["model"], rows, code)
                    past = [dict(c, date=dt.date.fromisoformat(c["date"])) for c in part["checked"].get(code) or []]
                    store["models"][kind] = {"lines": [a for a in answers if a["qty"]], "checked": {c["date"]: c for c in past},
                                             "accuracy": part["accuracy"].get(code)}
                    expected[kind] = {a["product_code"]: a for a in answers}
            except Exception as e:  # noqa: BLE001 (this store's rules carry on)
                current_app.logger.warning("The trained forecast for %s failed: %s", code, e)
                store["models"], expected = {}, {}
        # Which has been most right for this store: one has to beat the ones before it clearly.
        scores = [("rules", store["accuracy"])] + [(k, v["accuracy"]) for k, v in store["models"].items()]
        scores = [(k, v) for k, v in scores if v is not None]
        if len(scores) > 1:
            best = scores[0]
            for kind, value in scores[1:]:
                if value > best[1] + 0.005:
                    best = (kind, value)
            store["better"] = best[0]
        combined = []
        for product in sorted(set(rules) | {c for each in expected.values() for c in each}):
            rule = rules.get(product) or {}
            theirs = {kind: (each.get(product) or {}) for kind, each in expected.items()}
            if rule.get("qty") or any(t.get("qty") for t in theirs.values()):
                description = rule.get("description") or next((t["description"] for t in theirs.values() if t), product)
                combined.append({**rule, "product_code": product, "description": description, "rules": rule.get("qty") or 0,
                                 **{kind: t.get("qty") or 0 for kind, t in theirs.items()},
                                 "chance": {kind: t.get("chance") for kind, t in theirs.items()}})
        combined.sort(key=lambda l: (-max([l["rules"]] + [l.get(k, 0) for k in forecast_ml.KINDS]), l["description"].lower()))
        store["combined"] = combined
        store["neither"] = [l for l in store["not_due"]
                            if not any((each.get(l["product_code"]) or {}).get("qty") for each in expected.values())]
        found.append(store)
    # A store too new to forecast borrows another's, at a size: "like Torrance at 80%".
    by_code = {s["code"]: s for s in found}
    likes = store_likes()
    for store in found:
        if store["enough"]:
            continue
        store["like_choices"] = [(s["code"], s["name"]) for s in found if s["enough"]]
        chosen = likes.get(store["code"]) or {}
        other = by_code.get(chosen.get("like"))
        if not other or not other["enough"]:
            continue
        scale = float(chosen.get("scale") or 100) / 100
        source = other["better"] or "rules"
        lines = other["lines"] if source == "rules" else other["models"][source]["lines"]
        mine, theirs = _basket(history[store["code"]]), _basket(history[other["code"]])
        store["like"] = {
            "code": other["code"], "name": other["name"], "scale": scale * 100, "source": source,
            "next_date": other["next_date"],
            # What its own first orders say its size is against the other's, to set the percent by.
            "observed": mine / theirs * 100 if mine and theirs else None,
            "lines": [{"product_code": l["product_code"], "description": l["description"], "theirs": l["qty"],
                       "qty": max(round(l["qty"] * scale), 1) if float(l["qty"]).is_integer() else round(l["qty"] * scale, 2)}
                      for l in lines]}
    return [s for s in found if not only or s["code"] == only], model


def _sold_lately(days, today):
    """A store's sales (from Square) over the last 7 days against its usual week: {"net", "usual"
    (its average week over the 4 before), "change" (0.1: up 10%; None without the 4 weeks), "to":
    the last day there are sales for}; None without any lately."""
    if not days:
        return None
    week = [days[d]["net"] for d in days if today - dt.timedelta(days=7) <= d < today]
    before = [days[d]["net"] for d in days if today - dt.timedelta(days=35) <= d < today - dt.timedelta(days=7)]
    if not week:
        return None
    usual = sum(before) / len(before) * 7 if len(before) >= 14 else None
    net = sum(week) / len(week) * 7
    return {"net": net, "usual": usual, "change": (net - usual) / usual if usual else None, "to": max(days)}


@bp.get("/store-orders/forecast")
@admin_only
def store_forecast():
    """What each store is expected to order next, from the sales orders made to it: by the rules
    and by the trained models, side by side. Admins only."""
    error, stores, model = None, [], {"problem": None, "stale": False}
    try:
        stores, model = store_forecasts()
    except UnleashedError as e:
        error = str(e)
    chosen = request.args.get("store") or (stores[0]["code"] if stores else None)
    return render_template("dash/store_forecast.html", stores=stores, error=error, chosen=chosen, model=model,
                           store=next((s for s in stores if s["code"] == chosen), None), today=reports().today,
                           day_names=forecast.DAY_NAMES, weeks=forecast.HISTORY_WEEKS, min_orders=forecast.MIN_ORDERS,
                           train_weeks=forecast_ml.TRAIN_WEEKS, kinds=forecast_ml.KINDS, kind_names=forecast_ml.KIND_NAMES,
                           boosted_rows=forecast_ml.MIN_BOOSTED_ROWS, training=_training(),
                           train_hour=dt.time(min(int(current_app.config.get("FORECAST_TRAIN_HOUR", 22)), 23)))


_forecast_work = {"thread": None}


def _training():
    working = _forecast_work["thread"]
    return working is not None and working.is_alive()


@bp.post("/store-orders/forecast/train")
@admin_only
def store_forecast_train():
    """Have the trained models learn what they haven't seen now, not tonight. Admins only."""
    import threading
    if not _training():
        app = current_app._get_current_object()
        _forecast_work["thread"] = threading.Thread(target=refresh_forecast, args=(app, True), name="forecast-train-now",
                                                    daemon=True)
        _forecast_work["thread"].start()
    flash("The models are training now, in the background. Open this page again in a minute for them.", "ok")
    return redirect(url_for("dash.store_forecast", store=request.form.get("store") or None))


@bp.post("/store-orders/forecast/like")
@admin_only
def store_forecast_like():
    """Forecast a store too new to have its own like another, at a size. Admins only."""
    stores = reports().cogs_settings()["stores"]
    store, like = request.form.get("store") or "", request.form.get("like") or ""
    back = url_for("dash.store_forecast", store=store)
    if store not in stores:
        abort(404)
    likes = store_likes()
    if not like:
        likes.pop(store, None)
        flash("It isn't forecast like another store any more.", "ok")
    else:
        try:
            scale = float((request.form.get("scale") or "100").replace("%", "").strip())
        except ValueError:
            scale = None
        if like not in stores or like == store or scale is None or not 10 <= scale <= 400:
            flash("Choose another store, and a size between 10% and 400% of it.", "warn")
            return redirect(back)
        likes[store] = {"like": like, "scale": scale}
        flash("Saved. It's forecast like that store until it has enough orders of its own.", "ok")
    db = current_app.extensions["db"]
    with db.connect() as conn:
        conn.execute("DELETE FROM app_settings WHERE key = ?", (LIKE_KEY,))
        conn.execute("INSERT INTO app_settings (key, value) VALUES (?, ?)", (LIKE_KEY, json.dumps(likes)))
    return redirect(back)


def forecast_lines(customer, which="rules"):
    """(sales order lines, the day they're for, which forecast they're from) for an admin's draft
    order. `which`: "rules", "simple" or "boosted", "best" (whichever has been most right for the
    store), or "like" (a new store's, borrowed from another). ([], None, None) for anyone else,
    or a customer that isn't a store with a forecast."""
    if not is_admin():
        return [], None, None
    stores, _ = store_forecasts(only=customer)
    found = next(iter(stores), None)
    if not found:
        return [], None, None
    if not found["enough"]:
        like = found.get("like")
        if not like:
            return [], None, None
        return [{"product_code": l["product_code"], "qty": l["qty"],
                 "hint": f"Like {like['name']} at {like['scale']:.0f}%: {reorder_qty(l['theirs'])} there"}
                for l in like["lines"]], like["next_date"], "like"
    which = {"trained": "simple", "1": "rules"}.get(which, which)
    if which == "best":
        which = found["better"] or "rules"
    if which in found["models"]:
        return [{"product_code": l["product_code"], "qty": l["qty"],
                 "hint": f"{which.capitalize()} model: {l['chance'] * 100:.0f}% likely on this order"}
                for l in found["models"][which]["lines"]], found["next_date"], which
    return [{"product_code": l["product_code"], "qty": l["qty"],
             "hint": f"Forecast: usually {reorder_qty(l['usual'])} on "
                     + ("most orders" if l["every"] is not None and l["every"] < 1.5 else
                        f"about one order in {round(l['every'])}" if l["every"] else "an order")
                     + f"; last {reorder_qty(l['last_qty'])} on {l['last_date']:%b} {l['last_date'].day}"}
            for l in found["lines"]], found["next_date"], "rules"


def reorder_qty(value):
    return "—" if value is None else f"{float(value):,.2f}".rstrip("0").rstrip(".")
