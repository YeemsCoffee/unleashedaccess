"""A trained model of what a store will order next, learning alongside the rules in forecast.py.

The rules (forecast.py) are fixed arithmetic: smoothing and counting. This is fitted to the data:
its weights are worked out from every past order of every store, so it can pick up what the rules
have no place for: that a longer gap since the last order means a bigger one, that a product is
ordered more toward the end of the year, that the rules run a little low for one kind of product.

It is two small models, trained together on one row for each product on each past order:

  - **Whether** a product is on the order: a logistic regression. What it's given: how often the
    product has been on the last 5, 10 and 20 orders and on orders made that day of the week, how
    many orders since it last was against how far apart it usually comes, whether the rules call
    it due, how long since the store's last order against its usual gap (and whether this
    product has gone with long gaps before), how long since the product was last ordered, whether it's being ordered more or less lately, the day of the week
    and the time of year.
  - **How much** when it is: a ridge regression on where the size falls in the product's own
    range (so one model serves a product ordered in 2s and one in 40s, and a product always
    ordered in 5s stays at 5), given its last sizes, its
    size on that weekday, the gap (and how much this product's size has followed the gap before:
    milk does, cups don't), the trend, the day of the week and the time of year.

Both are trained on all the stores at once (what's true of one store's ordering mostly is of
another's, and there's more to learn from), up to 78 weeks back. It's trained again whenever
there are orders it hasn't seen, and kept in the database between.

**How right it's been** is measured the same way as the rules', on the same orders: for each of
a store's last orders the model is trained only on orders made before that day, then asked.

Needs numpy; without it the rules carry on alone.
"""
import datetime as dt
import hashlib
import json
import math
import statistics
import threading

import forecast
from unleashed.store import utc_now

TRAIN_WEEKS = 78
MIN_ROWS = 150         # product-on-order rows before anything is trained
MIN_ORDERED = 40       # ... and rows where the product was ordered
RIDGE = 1.0            # how hard the weights are held toward nothing (per feature, after scaling)
THRESHOLDS = (0.3, 0.35, 0.4, 0.45, 0.5, 0.55, 0.6, 0.65)
MODEL_NAME = "store-orders"
VERSION = 1            # a change to the features or the fitting: models kept from before are trained again

WEEKDAYS = [f"weekday_{d}" for d in forecast.DAY_NAMES]
ON_ORDER = ["on_last_5", "on_last_10", "on_last_20", "on_that_weekday", "rules_due", "orders_since",
            "usual_interval", "overdue_by", "gap", "gap_lift", "days_since", "trend", "season_sin", "season_cos"] + WEEKDAYS
SIZE = ["last_size", "last_3_sizes", "weekday_size", "gap", "gap_pull", "days_since", "trend", "season_sin",
        "season_cos"] + WEEKDAYS
LABELS = {"on_last_5": "on most of the last 5 orders", "on_last_10": "on most of the last 10 orders",
          "on_last_20": "on most of the last 20 orders", "on_that_weekday": "usually on orders made that day of the week",
          "rules_due": "the rules call it due", "orders_since": "many orders since it was last on one",
          "usual_interval": "it usually comes many orders apart", "overdue_by": "past its usual number of orders apart",
          "gap": "a long gap since the store's last order",
          "gap_lift": "a long gap, for a product that's been ordered after long gaps before",
          "gap_pull": "a long gap, for a product ordered in bigger sizes after one", "days_since": "a long time since it was last ordered",
          "trend": "ordered more lately than before", "season_sin": "the time of year", "season_cos": "the time of year",
          "last_size": "its last order was a big one", "last_3_sizes": "its last 3 orders were big ones",
          "weekday_size": "it's ordered in bigger sizes that day of the week",
          **{f"weekday_{d}": f"the order is made on a {d}" for d in forecast.DAY_NAMES}}


class NotTrained(Exception):
    """Why there's no trained model (shown on the page)."""


def _numpy():
    try:
        import numpy
    except ImportError:  # the rules carry on alone
        raise NotTrained("The trained model needs numpy, which isn't installed here (it's in requirements.txt).") from None
    return numpy


# ---------------------------------------------------------------- what the model is given

def _ratio(a, b, low=-3.0, high=3.0):
    """log(a / b), held between `low` and `high`; 0 when either isn't known."""
    if not a or not b or a <= 0 or b <= 0:
        return 0.0
    return max(low, min(high, math.log(a / b)))


def product_rows(history, on_day):
    """One row for each product the store has ordered lately, as the model sees it for an order
    made on `on_day` after `history` (its orders before, oldest first): [{"product_code",
    "description", "on_order": [..ON_ORDER], "size": [..SIZE], "base": its usual size, "spread":
    how much its size varies (the size model answers in these: where in the product's own range
    this order falls, so a product always ordered in 5s stays at 5), "whole", "rules": the rules'
    quantity}]. [] with too little history."""
    rules = forecast.predict(history, on_day)
    if not rules:
        return []
    run = history[-40:]
    last = history[-1]["date"]
    dates = [o["date"] for o in history[-13:]]
    usual_gap = statistics.median([(b - a).days for a, b in zip(dates, dates[1:])]) or 1
    gap = _ratio(max((on_day - last).days, 0.5), usual_gap)
    same_day = [o for o in run if o["date"].weekday() == on_day.weekday()]
    year = 2 * math.pi * on_day.timetuple().tm_yday / 365.25
    season = [math.sin(year), math.cos(year)]
    weekday = [1.0 if d == on_day.weekday() else 0.0 for d in range(7)]
    recent_from, before_from = on_day - dt.timedelta(days=28), on_day - dt.timedelta(days=56)
    # The gap before each of the last orders, on the same scale: what each product did with it.
    gaps = [_ratio(max((b["date"] - a["date"]).days, 0.5), usual_gap) for a, b in zip(run, run[1:])]
    usual = sum(gaps) / len(gaps) if gaps else 0.0
    rows = []
    for r in rules:
        code = r["product_code"]
        sizes = [o["lines"][code] for o in run if code in o["lines"]]
        base = float(r["usual"] or sizes[-1] or 1)

        def share(orders, code=code):
            return sum(1 for o in orders if code in o["lines"]) / len(orders) if orders else 0.0

        every = r["every"] or float(len(run))
        that_day = share(same_day) if len(same_day) >= forecast.SLOT_MIN_ORDERS else share(run[-20:])
        day_sizes = [o["lines"][code] for o in same_day if code in o["lines"]]
        recent = sum(o["lines"].get(code, 0) for o in run if recent_from <= o["date"] < on_day)
        before = sum(o["lines"].get(code, 0) for o in run if before_from <= o["date"] < recent_from)
        trend = _ratio(recent + base, before + base, -2.0, 2.0)
        days_since = _ratio(max((on_day - r["last_date"]).days, 0.5), every * usual_gap)
        # This product and the gap, so far: is it on orders that follow long gaps (lift), and is
        # it ordered bigger after one (pull: 1 is "twice the gap, twice as much")?
        with_it = [g for g, o in zip(gaps, run[1:]) if code in o["lines"]]
        without = [g for g, o in zip(gaps, run[1:]) if code not in o["lines"]]
        lift = sum(with_it) / len(with_it) - sum(without) / len(without) if len(with_it) >= 3 and len(without) >= 3 else 0.0
        pull, middle = 0.0, usual
        if len(with_it) >= 6:
            middle = sum(with_it) / len(with_it)
            spread = sum((g - middle) ** 2 for g in with_it)
            if spread > 0.05:
                logs = [math.log(o["lines"][code]) for o in run[1:] if code in o["lines"]]
                level = sum(logs) / len(logs)
                pull = max(-0.5, min(2.0, sum((g - middle) * (y - level) for g, y in zip(with_it, logs)) / spread))
        # How much its size varies, order to order (in logs: 0.1 is about 10%).
        logs = [math.log(x) for x in sizes]
        spread = max(statistics.pstdev(logs), 0.05) if len(logs) >= 3 else 0.25

        def within(value, spread=spread):
            """A size against its usual, in the product's own spreads."""
            return max(-3.0, min(3.0, value / spread))

        rows.append({
            "product_code": code, "description": r["description"], "base": base, "spread": spread, "whole": r["whole"],
            "rules": r["qty"],
            "on_order": [share(run[-5:]), share(run[-10:]), share(run[-20:]), that_day, 1.0 if r["qty"] else 0.0,
                         math.log1p(min(r["since"], 30)), math.log1p(min(every, 30)),
                         _ratio(r["since"] + 1, every, -2.0, 2.0), gap, lift * (gap - usual), days_since, trend]
                        + season + weekday,
            "size": [within(_ratio(sizes[-1], base)), within(_ratio(sum(sizes[-3:]) / len(sizes[-3:]), base)),
                     within(_ratio(sum(day_sizes) / len(day_sizes), base)) if day_sizes else 0.0, gap,
                     within(pull * (gap - middle)), days_since, trend]
                    + season + weekday})
    return rows


def training_rows(orders_by_store):
    """Every past order of every store as the model would have seen it the day it was made, with
    what was ordered: [{**product_rows() row, "store", "date", "numbers", "ordered": qty or 0}],
    oldest first. An order with too few before it isn't one."""
    rows = []
    for store, orders in orders_by_store.items():
        for i in range(forecast.MIN_ORDERS, len(orders)):
            order = orders[i]
            for row in product_rows(orders[:i], order["date"]):
                rows.append(dict(row, store=store, date=order["date"], numbers=order["numbers"],
                                 ordered=float(order["lines"].get(row["product_code"], 0))))
    rows.sort(key=lambda r: r["date"])
    return rows


# ---------------------------------------------------------------- fitting

def _scaled(np, x, mean=None, std=None):
    """The columns of `x` on one scale (so one ridge serves them all), with a 1 in front."""
    if mean is None:
        mean, std = x.mean(axis=0), x.std(axis=0)
        std[std < 1e-9] = 1.0
    return np.hstack([np.ones((x.shape[0], 1)), (x - mean) / std]), mean, std


def fit(rows):
    """The two models fitted to `rows` (training_rows()): {"on_order": {"w", "mean", "std"},
    "size": {...}, "threshold", "rows", "ordered"}, every number a plain float. NotTrained when
    there's too little to fit."""
    np = _numpy()
    ordered = [r for r in rows if r["ordered"] > 0]
    if len(rows) < MIN_ROWS or len(ordered) < MIN_ORDERED:
        raise NotTrained(f"Still gathering: {len(rows)} product lines on past orders so far "
                         f"({len(ordered)} ordered), and it needs {MIN_ROWS} ({MIN_ORDERED} ordered) to train on.")
    # Whether it's on the order: logistic regression, by Newton's method, held toward nothing.
    x, mean, std = _scaled(np, np.array([r["on_order"] for r in rows], dtype=float))
    y = np.array([1.0 if r["ordered"] > 0 else 0.0 for r in rows])
    hold = np.eye(x.shape[1]) * RIDGE
    hold[0, 0] = 0.0  # not the constant
    w = np.zeros(x.shape[1])
    for _ in range(30):
        p = 1.0 / (1.0 + np.exp(-np.clip(x @ w, -30, 30)))
        step = np.linalg.solve((x * (p * (1 - p) + 1e-6)[:, None]).T @ x + hold, x.T @ (y - p) - hold @ w)
        w += step
        if np.abs(step).max() < 1e-7:
            break
    on_order = {"w": w.tolist(), "mean": mean.tolist(), "std": std.tolist()}
    # How much when it is: ridge regression on the size against its usual size.
    xs, mean, std = _scaled(np, np.array([r["size"] for r in ordered], dtype=float))
    ys = np.array([max(-3.0, min(3.0, _ratio(r["ordered"], r["base"]) / r["spread"])) for r in ordered])
    hold = np.eye(xs.shape[1]) * RIDGE
    hold[0, 0] = 0.0
    ws = np.linalg.solve(xs.T @ xs + hold, xs.T @ ys)
    model = {"on_order": on_order, "size": {"w": ws.tolist(), "mean": mean.tolist(), "std": std.tolist()},
             "threshold": 0.5, "rows": len(rows), "ordered": len(ordered)}
    # How sure it has to be to expect a product: whichever line got the most of these orders right.
    chance, sizes = _answers(np, model, rows)
    actual = np.array([r["ordered"] for r in rows])
    best = (-1.0, 0.5)
    for t in THRESHOLDS:
        guess = np.where(chance >= t, sizes, 0.0)
        most = np.maximum(guess, actual).sum()
        right = np.minimum(guess, actual).sum() / most if most else 0.0
        if right > best[0] + 1e-9:
            best = (right, t)
    model["threshold"] = best[1]
    return model


def _answers(np, model, rows):
    """(the chance each row's product is on the order, its size if it is) as arrays."""
    part = model["on_order"]
    x, _, _ = _scaled(np, np.array([r["on_order"] for r in rows], dtype=float), np.array(part["mean"]), np.array(part["std"]))
    chance = 1.0 / (1.0 + np.exp(-np.clip(x @ np.array(part["w"]), -30, 30)))
    part = model["size"]
    x, _, _ = _scaled(np, np.array([r["size"] for r in rows], dtype=float), np.array(part["mean"]), np.array(part["std"]))
    sizes = np.array([r["base"] for r in rows]) * np.exp(
        np.array([r["spread"] for r in rows]) * np.clip(x @ np.array(part["w"]), -3.0, 3.0))
    sizes = np.array([max(round(s), 1) if r["whole"] else round(s, 2) for s, r in zip(sizes.tolist(), rows)], dtype=float)
    return chance, sizes


def answer(model, rows):
    """What the model expects for `rows` (product_rows()): [{"product_code", "description", "qty"
    (0: not expected), "chance" (0 to 1 that it's on the order), "size" (how much if it is)}],
    biggest first."""
    if not rows:
        return []
    np = _numpy()
    chance, sizes = _answers(np, model, rows)
    out = [{"product_code": r["product_code"], "description": r["description"], "chance": float(c), "size": float(s),
            "qty": float(s) if c >= model["threshold"] else 0.0}
           for r, c, s in zip(rows, chance.tolist(), sizes.tolist())]
    out.sort(key=lambda r: (-r["qty"], r["description"].lower()))
    return out


def learned(model, count=6):
    """What weighs most in whether a product is expected, in words: [{"label", "more": True when
    it makes it more likely, "weight"}], the heaviest first (each feature on the same scale)."""
    weights = sorted(zip(ON_ORDER, model["on_order"]["w"][1:]), key=lambda nw: -abs(nw[1]))
    out, seen = [], set()
    for name, w in weights:
        label = LABELS[name]
        if label in seen or abs(w) < 0.05:
            continue
        seen.add(label)
        out.append({"label": label, "more": w > 0, "weight": w})
    return out[:count]


# ---------------------------------------------------------------- how right it's been

def checked(rows, orders_by_store, count=forecast.CHECKED_ORDERS):
    """The model against each store's last `count` orders, trained each time only on orders made
    before that day: {store: [{"date", "numbers", "score", "lines": [{"product_code",
    "description", "predicted", "ordered"}]}]}, newest first. Orders it had too little before to
    train for are left out."""
    found, fitted = {}, {}
    for store, orders in orders_by_store.items():
        found[store] = []
        for order in reversed(orders[max(forecast.MIN_ORDERS, len(orders) - count):]):
            day = order["date"]
            if day not in fitted:
                try:
                    fitted[day] = fit([r for r in rows if r["date"] < day])
                except NotTrained:
                    fitted[day] = None
            asked = [r for r in rows if r["store"] == store and r["date"] == day]
            if fitted[day] is None or not asked:
                continue
            guess = answer(fitted[day], asked)
            by_code = {g["product_code"]: g for g in guess}
            lines = [{"product_code": c, "description": order["names"].get(c) or (by_code.get(c) or {}).get("description") or c,
                      "predicted": (by_code.get(c) or {}).get("qty", 0), "ordered": order["lines"].get(c, 0)}
                     for c in sorted(set(order["lines"]) | {c for c, g in by_code.items() if g["qty"]})]
            found[store].append({"date": day, "numbers": order["numbers"], "score": forecast.score(guess, order["lines"]),
                                 "lines": lines})
    return found


# ---------------------------------------------------------------- kept between looks

def fingerprint(orders_by_store):
    """What the model was trained on, in a word: it changes when any store has an order it didn't."""
    seen = [(store, [(o["date"].isoformat(), sorted(o["numbers"]), sorted(o["lines"].items())) for o in orders])
            for store, orders in sorted(orders_by_store.items())]
    return hashlib.sha256(json.dumps([VERSION, seen], default=str).encode()).hexdigest()[:32]


class ForecastModels:
    """The trained model and its check, kept in the database so every instance has the same one."""

    def __init__(self, db):
        self.db = db
        self.training = threading.Lock()

    def get(self, name=MODEL_NAME):
        rows = self.db.query("SELECT * FROM forecast_models WHERE name = ?", (name,))
        if not rows:
            return None
        try:
            return dict(json.loads(rows[0]["payload"]), fingerprint=rows[0]["fingerprint"], trained_at=rows[0]["trained_at"])
        except ValueError:
            return None

    def save(self, found, mark, name=MODEL_NAME):
        with self.db.connect() as conn:
            conn.execute("DELETE FROM forecast_models WHERE name = ?", (name,))
            conn.execute("INSERT INTO forecast_models (name, fingerprint, trained_at, payload) VALUES (?, ?, ?, ?)",
                         (name, mark, utc_now(), json.dumps(found, default=str)))

    def current(self, orders_by_store):
        """The model for these orders: the one kept when it has seen them all, else trained now
        (a second or two) and kept. NotTrained when it can't be."""
        mark = fingerprint(orders_by_store)
        kept = self.get()
        if kept and kept["fingerprint"] == mark:
            return kept
        with self.training:
            kept = self.get()  # another request may have trained it meanwhile
            if kept and kept["fingerprint"] == mark:
                return kept
            found = train(orders_by_store)
            self.save(found, mark)
            return self.get()


def train(orders_by_store):
    """Train on every store's orders and check it against each store's last ones: {"model",
    "checked": {store: [...]}, "accuracy": {store: average score or None}, "learned", "rows",
    "ordered", "orders", "stores", "first", "last" (ISO dates)}."""
    rows = training_rows(orders_by_store)
    model = fit(rows)
    past = checked(rows, orders_by_store)
    dates = [o["date"] for orders in orders_by_store.values() for o in orders]
    return {"model": model, "learned": learned(model), "rows": len(rows), "ordered": model["ordered"],
            "orders": len(dates), "stores": sum(1 for orders in orders_by_store.values() if orders),
            "first": min(dates).isoformat(), "last": max(dates).isoformat(),
            "checked": {store: [dict(c, date=c["date"].isoformat()) for c in found] for store, found in past.items()},
            "accuracy": {store: (sum(c["score"] for c in found) / len(found) if found else None)
                         for store, found in past.items()}}
