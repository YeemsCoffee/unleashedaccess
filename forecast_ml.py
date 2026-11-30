"""Trained models of what a store will order next, learning alongside the rules in forecast.py.

The rules (forecast.py) are fixed arithmetic: smoothing and counting, one store at a time. These
are fitted to the data, on every store at once, so what one store's orders show helps read
another's, and a store that has just opened is read with what the others have taught.

Each is two models, trained together on one row for each product on each past order:

  - **Whether** a product is on the order, as a chance from 0 to 1.
  - **How much** when it is, as where the size falls in the product's own range (so one model
    serves a product ordered in 2s and one in 40s, and a product always ordered in 5s stays at 5).

What they're given, for a product on an order made on a day:

  - The store's own record of it: how often it's been on the last 5, 10 and 20 orders and on
    orders made that weekday; how many orders since it last was against how far apart it usually
    comes; whether the rules call it due; its last sizes and its size that weekday; whether it's
    being ordered more or less lately; and how much of its last order should be left, at the
    rate the store goes through it.
  - The gap since the store's last order against its usual gap, and what this product has done
    with long gaps before (milk follows the gap, cups don't).
  - The chain: how often the *other* stores have had it on their orders lately, whether they're
    ordering more or less of it than a month ago (a season or a promotion shows there first), and
    what size it would be here if this store took it like they do, for its size.
  - The store's sales, when Square is connected (square.py): whether it has sold more or less
    than usual since its last order (through the order's own day: orders are made after the
    stores close) and this week, what this product has done after strong sales before, and whether the kind of item it goes into (the Square category its orders have
    followed most closely) is selling more than usual. A store orders what it has sold, a few
    days later, so this is the nearest thing to seeing its shelves.
  - How many orders the store has made (a new store's own record counts for less), the day of the
    week and the time of year.

Two kinds are trained, and scored against the same orders as the rules:

  - **simple**: a logistic regression and a ridge regression (numpy). Steady on little data, and
    its weights can be read. Each store has its own, fitted to every store's orders with that
    store's own counting 4 times the others': what the stores share is learned from all of them,
    and a big daily store still isn't read like a small twice-a-week one.
  - **boosted**: gradient-boosted trees (scikit-learn's HistGradientBoosting, 150 small trees
    each). They find what the simple one can't say: "this matters only for big stores, only on
    Fridays" (they're told each store's orders a week and how big its orders are). They need more data to be worth it, so they're trained once there are 2,000 product
    lines to learn from. The trees are kept as plain numbers and read back with numpy, so only
    training needs scikit-learn: the pages never load it.

They learn from **completed** orders only (one still open may yet be changed), and at night:
after the first sync past FORECAST_TRAIN_HOUR (10 pm, business time), when the stores have closed
and the day's orders are completed, they're trained again if there's anything they haven't seen,
in the background, and kept in the database (as JSON, never anything executable). Through the day
the pages use last night's, and say when there's something they'll learn tonight; an admin can
have them train now.

**How right they've been** is measured the same way as the rules', on the same orders: each
store's last orders, each forecast made by models trained only on orders from before it (the
orders are taken in up to 6 batches, oldest first, each batch read by models trained on what
came before the batch).

Needs numpy, and scikit-learn for the boosted kind; without them the rest carries on.
"""
import bisect
import datetime as dt
import hashlib
import json
import logging
import math
import statistics
import threading

import forecast
from unleashed.store import utc_now

TRAIN_WEEKS = 78
MIN_ROWS = 150          # product-on-order rows before anything is trained
MIN_ORDERED = 40        # ... and rows where the product was ordered
MIN_BOOSTED_ROWS = 2000  # ... and before the boosted kind is
RIDGE = 1.0             # how hard the simple kind's weights are held toward nothing (after scaling)
OWN_WEIGHT = 4.0        # the simple kind, for one store: its own orders count this many times the others'
MIN_OWN_ROWS = 150      # ... once the store has this many product lines of its own
THRESHOLDS = (0.3, 0.35, 0.4, 0.45, 0.5, 0.55, 0.6, 0.65)
MAX_REFITS = 6          # the batches the check's orders are taken in
CHAIN_DAYS = 56         # how far back the other stores are read
BOOSTING = {"max_iter": 150, "learning_rate": 0.06, "max_leaf_nodes": 12, "min_samples_leaf": 25,
            "l2_regularization": 1.0, "early_stopping": False, "random_state": 0}
MODEL_NAME = "store-orders"
VERSION = 5             # a change to what's given or the fitting: models kept from before are trained again
KINDS = ("simple", "boosted")
KIND_NAMES = {"rules": "the rules", "simple": "the simple model", "boosted": "the boosted model"}

WEEKDAYS = [f"weekday_{d}" for d in forecast.DAY_NAMES]
ON_ORDER = ["on_last_5", "on_last_10", "on_last_20", "on_that_weekday", "rules_due", "orders_since",
            "usual_interval", "overdue_by", "gap", "gap_lift", "days_since", "cover_left", "trend", "chain_on", "chain_trend",
            "store_orders", "has_sales", "sales_pace", "sales_week", "sales_lift", "season_sin", "season_cos"] + WEEKDAYS
SIZE = ["last_size", "last_3_sizes", "weekday_size", "gap", "gap_pull", "days_since", "cover_left", "trend", "chain_size",
        "chain_trend", "has_sales", "sales_pace", "sales_week", "sales_pull", "category_pull", "season_sin",
        "season_cos"] + WEEKDAYS
LABELS = {"on_last_5": "on most of the last 5 orders", "on_last_10": "on most of the last 10 orders",
          "on_last_20": "on most of the last 20 orders", "on_that_weekday": "usually on orders made that day of the week",
          "rules_due": "the rules call it due", "orders_since": "many orders since it was last on one",
          "usual_interval": "it usually comes many orders apart", "overdue_by": "past its usual number of orders apart",
          "gap": "a long gap since the store's last order",
          "gap_lift": "a long gap, for a product that's been ordered after long gaps before",
          "gap_pull": "a long gap, for a product ordered in bigger sizes after one",
          "days_since": "a long time since it was last ordered",
          "cover_left": "its last order should still be lasting, at the rate the store goes through it",
          "trend": "ordered more lately than before", "chain_on": "the other stores have it on most of their orders",
          "chain_trend": "the other stores are ordering more of it than a month ago",
          "chain_size": "the other stores order it in bigger sizes, for their size",
          "store_orders": "the store has a long record of orders",
          "has_sales": "the store's sales are known (from Square)",
          "sales_pace": "the store has sold more than usual since its last order",
          "sales_week": "the store's sales this week are above its usual",
          "sales_lift": "sales have been strong, for a product that's been ordered after strong sales before",
          "sales_pull": "sales have been strong, for a product ordered in bigger sizes after strong sales",
          "category_pull": "the kind of item it goes into has been selling more than usual",
          "season_sin": "the time of year", "season_cos": "the time of year",
          "last_size": "its last order was a big one", "last_3_sizes": "its last 3 orders were big ones",
          "weekday_size": "it's ordered in bigger sizes that day of the week",
          **{f"weekday_{d}": f"the order is made on a {d}" for d in forecast.DAY_NAMES}}
log = logging.getLogger(__name__)


class NotTrained(Exception):
    """Why there's no trained model (shown on the page)."""


def _numpy():
    try:
        import numpy
    except ImportError:  # the rules carry on alone
        raise NotTrained("The trained models need numpy, which isn't installed here (it's in requirements.txt).") from None
    return numpy


# ---------------------------------------------------------------- what the models are given

def _ratio(a, b, low=-3.0, high=3.0):
    """log(a / b), held between `low` and `high`; 0 when either isn't known."""
    if not a or not b or a <= 0 or b <= 0:
        return 0.0
    return max(low, min(high, math.log(a / b)))


def chain_index(orders_by_store):
    """Every store's orders laid out to be read quickly as of any day: {"stores": {store: (order
    dates, units ordered up to each)}, "products": {code: {store: (dates it was ordered, quantity
    up to each)}}}."""
    index = {"stores": {}, "products": {}}
    for store, orders in orders_by_store.items():
        dates, units, by_product = [], [0.0], {}
        for o in orders:
            dates.append(o["date"])
            units.append(units[-1] + sum(o["lines"].values()))
            for code, qty in o["lines"].items():
                when, total = by_product.setdefault(code, ([], [0.0]))
                when.append(o["date"])
                total.append(total[-1] + qty)
        index["stores"][store] = (dates, units)
        for code, found in by_product.items():
            index["products"].setdefault(code, {})[store] = found
    return index


def _between(found, start, end):
    """(how many, their total) of a (dates, running total) pair from `start` up to, not on, `end`."""
    dates, total = found
    a, b = bisect.bisect_left(dates, start), bisect.bisect_left(dates, end)
    return b - a, total[b] - total[a]


def chain_view(index, store, code, on_day):
    """What the other stores have done with a product in the CHAIN_DAYS before `on_day`: {"on":
    the share of their orders it was on, "trend": log of what they ordered in the last 4 weeks
    against the 4 before (from the stores open through both), "size": its average size on their
    orders, "basket": the average units on one of their orders}; None when no other store has
    ordered in that time."""
    start, middle = on_day - dt.timedelta(days=CHAIN_DAYS), on_day - dt.timedelta(days=CHAIN_DAYS // 2)
    orders = with_it = quantity = units = recent = before = 0
    by_store = index["products"].get(code) or {}
    for other, record in index["stores"].items():
        if other == store:
            continue
        n, basket = _between(record, start, on_day)
        if not n:
            continue
        orders += n
        units += basket
        if other in by_store:
            k, qty = _between(by_store[other], start, on_day)
            with_it += k
            quantity += qty
            if record[0][0] <= start:  # open through both halves
                recent += _between(by_store[other], middle, on_day)[1]
                before += _between(by_store[other], start, middle)[1]
    if not orders:
        return None
    size = quantity / with_it if with_it else None
    cushion = 1 + (size or 0)
    return {"on": with_it / orders, "trend": _ratio(recent + cushion, before + cushion, -2.0, 2.0), "size": size,
            "basket": units / orders}


SALES_BASE_DAYS = 28    # a store's usual sales: its average day over this long before
SALES_CATEGORIES = 8    # the categories followed for each store (its biggest)


class StoreSales:
    """One store's daily sales (from Square), laid out to be read quickly between any two days.
    `days`: {date: {"net": net sales, "orders", "categories": {category: quantity sold}}}."""

    def __init__(self, days):
        self.first = min(days) if days else None
        span = (max(days) - self.first).days + 1 if days else 0
        totals = {}
        for found in days.values():
            for category, qty in (found.get("categories") or {}).items():
                totals[category] = totals.get(category, 0) + qty
        self.categories = sorted(totals, key=lambda c: -totals[c])[:SALES_CATEGORIES]
        self.have, self.net = [0] * (span + 1), [0.0] * (span + 1)
        self.sold = {c: [0.0] * (span + 1) for c in self.categories}
        for n in range(span):
            found = days.get(self.first + dt.timedelta(days=n))
            self.have[n + 1] = self.have[n] + (1 if found else 0)
            self.net[n + 1] = self.net[n] + ((found or {}).get("net") or 0)
            for c in self.categories:
                self.sold[c][n + 1] = self.sold[c][n] + (((found or {}).get("categories") or {}).get(c) or 0)
        self._paces = {}

    def _rate(self, running, start, end):
        """The average a day from `start` up to, not on, `end`, over the days there are sales for;
        None when there are none."""
        if self.first is None:
            return None
        a = min(max((start - self.first).days, 0), len(self.have) - 1)
        b = min(max((end - self.first).days, 0), len(self.have) - 1)
        days = self.have[b] - self.have[a]
        return (running[b] - running[a]) / days if days > 0 else None

    def pace(self, start, end):
        """How the store sold from `start` up to `end` against its usual (its average day over the
        SALES_BASE_DAYS before `start`), as a log: (net sales, [each followed category]); None
        for one there aren't the sales to say."""
        key = (start, end)
        if key not in self._paces:
            before = start - dt.timedelta(days=SALES_BASE_DAYS)

            def against(running):
                now, usual = self._rate(running, start, end), self._rate(running, before, start)
                return _ratio(now, usual, -2.0, 2.0) if now and usual else None

            self._paces[key] = (against(self.net), [against(self.sold[c]) for c in self.categories])
        return self._paces[key]


def _slope(pairs, least=6, spread=0.02):
    """(how much y moves for each 1 of x, the middle x) over `pairs` [(x, y)]; (0, 0) with too few
    or too little spread in x to say."""
    if len(pairs) < least:
        return 0.0, 0.0
    middle = sum(x for x, _ in pairs) / len(pairs)
    level = sum(y for _, y in pairs) / len(pairs)
    wide = sum((x - middle) ** 2 for x, _ in pairs)
    if wide <= spread:
        return 0.0, middle
    return max(-2.0, min(2.0, sum((x - middle) * (y - level) for x, y in pairs) / wide)), middle


def product_rows(history, on_day, chain=None, store=None, sales=None):
    """One row for each product the store has ordered lately, as the models see it for an order
    made on `on_day` after `history` (its orders before, oldest first): [{"product_code",
    "description", "on_order": [..ON_ORDER], "size": [..SIZE], "base": its usual size, "spread":
    how much its size varies (the size model answers in these), "whole", "rules": the rules'
    quantity}]. `chain`, `store`: chain_index() and which store this is, for what the other
    stores show (nothing when left out). `sales`: the store's StoreSales, for what its tills
    show (nothing when left out). [] with too little history."""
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
    basket = sum(sum(o["lines"].values()) for o in run[-20:]) / len(run[-20:])
    seen = math.log1p(min(len(history), 200))
    # The store's sales: its pace since its last order and this week, and before each of its last
    # orders (what each product did after strong sales).
    pace = week = None
    paces, categories = [], []
    if sales is not None and sales.first is not None:
        # An order is made after the store has closed for the day, so the day's own sales are part
        # of what it answers: from the day after the last order through the order's own day.
        day = dt.timedelta(days=1)
        pace, categories = sales.pace(last + day, on_day + day)
        week = sales.pace(on_day - dt.timedelta(days=6), on_day + day)[0]
        paces = [sales.pace(a["date"] + day, b["date"] + day) for a, b in zip(run, run[1:])]
    has_sales = 1.0 if pace is not None else 0.0
    # What kind of store it is, for the trees to tell a big daily one from a small twice-a-week one.
    weeks = max((last - run[0]["date"]).days, 7) / 7
    shape = [len(run) / weeks, math.log(max(basket, 0.5))]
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
        # How long its last order should last at the rate the store goes through it, less how
        # long ago that was: what should be left on the shelf, in the store's usual gaps.
        days = max((run[-1]["date"] - run[0]["date"]).days, 1)
        rate = (sum(sizes) - sizes[-1]) / days if len(sizes) > 1 else 0.0
        cover_left = max(-4.0, min(4.0, (r["last_qty"] / rate - (on_day - r["last_date"]).days) / usual_gap)) if rate > 0 else 0.0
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

        # After strong sales: is it on the order (lift), is it bigger (pull), and does it follow one
        # kind of item's sales more closely than the store's sales as a whole?
        sales_lift = sales_pull = category_pull = 0.0
        if has_sales:
            after = [(p[0], o) for p, o in zip(paces, run[1:]) if p[0] is not None]
            on = [x for x, o in after if code in o["lines"]]
            off = [x for x, o in after if code not in o["lines"]]
            if len(on) >= 3 and len(off) >= 3:
                sales_lift = (sum(on) / len(on) - sum(off) / len(off)) * (pace - sum(x for x, _ in after) / len(after))
            slope, middle_pace = _slope([(x, math.log(o["lines"][code])) for x, o in after if code in o["lines"]])
            sales_pull = within(slope * (pace - middle_pace))
            best = 0.0
            for n, now in enumerate(categories):
                if now is None:
                    continue
                pairs = [(p[1][n], math.log(o["lines"][code])) for p, o in zip(paces, run[1:])
                         if code in o["lines"] and len(p[1]) > n and p[1][n] is not None]
                slope, middle_pace = _slope(pairs, least=8)
                if abs(slope) > abs(best):
                    best, category_pull = slope, within(slope * (now - middle_pace))
        # The other stores: how often they have it, whether that's moving, and its size there
        # brought to this store's scale (its orders against theirs, in units).
        others = chain_view(chain, store, code, on_day) if chain is not None else None
        chain_on = others["on"] if others else share(run[-20:])
        chain_trend = others["trend"] if others else 0.0
        chain_size = 0.0
        if others and others["size"] and others["basket"]:
            chain_size = within(_ratio(others["size"] * basket / others["basket"], base))
        rows.append({
            "product_code": code, "description": r["description"], "base": base, "spread": spread, "whole": r["whole"],
            "rules": r["qty"], "shape": shape,
            "on_order": [share(run[-5:]), share(run[-10:]), share(run[-20:]), that_day, 1.0 if r["qty"] else 0.0,
                         math.log1p(min(r["since"], 30)), math.log1p(min(every, 30)),
                         _ratio(r["since"] + 1, every, -2.0, 2.0), gap, lift * (gap - usual), days_since, cover_left, trend,
                         chain_on, chain_trend, seen, has_sales, pace or 0.0, week or 0.0, sales_lift] + season + weekday,
            "size": [within(_ratio(sizes[-1], base)), within(_ratio(sum(sizes[-3:]) / len(sizes[-3:]), base)),
                     within(_ratio(sum(day_sizes) / len(day_sizes), base)) if day_sizes else 0.0, gap,
                     within(pull * (gap - middle)), days_since, cover_left, trend, chain_size, chain_trend,
                     has_sales, pace or 0.0, week or 0.0, sales_pull, category_pull]
                    + season + weekday})
    return rows


def sales_views(sales):
    """{store: StoreSales} from {store: {day: ...}} (SquareSales.by_store()); {} without any."""
    return {store: StoreSales(days) for store, days in (sales or {}).items() if days}


def training_rows(orders_by_store, chain=None, sales=None):
    """Every past order of every store as the models would have seen it the day it was made, with
    what was ordered: [{**product_rows() row, "store", "date", "numbers", "ordered": qty or 0}],
    oldest first. An order with too few before it isn't one. `sales`: sales_views()."""
    chain = chain_index(orders_by_store) if chain is None else chain
    sales = sales or {}
    rows = []
    for store, orders in orders_by_store.items():
        for i in range(forecast.MIN_ORDERS, len(orders)):
            order = orders[i]
            for row in product_rows(orders[:i], order["date"], chain, store, sales.get(store)):
                rows.append(dict(row, store=store, date=order["date"], numbers=order["numbers"],
                                 ordered=float(order["lines"].get(row["product_code"], 0))))
    rows.sort(key=lambda r: r["date"])
    return rows


def _enough(rows, least=MIN_ROWS):
    ordered = [r for r in rows if r["ordered"] > 0]
    if len(rows) < least or len(ordered) < MIN_ORDERED:
        raise NotTrained(f"Still gathering: {len(rows):,} product lines on past orders so far "
                         f"({len(ordered):,} ordered), and it needs {least:,} ({MIN_ORDERED} ordered) to train on.")
    return ordered


def _targets(np, rows, ordered):
    """(whether each row's product was ordered, where each ordered one's size fell in its range)."""
    return (np.array([1.0 if r["ordered"] > 0 else 0.0 for r in rows]),
            np.array([max(-3.0, min(3.0, _ratio(r["ordered"], r["base"]) / r["spread"])) for r in ordered]))


def _sizes(np, rows, place):
    """Sizes from where the size model places each row in its product's range."""
    sizes = np.array([r["base"] for r in rows]) * np.exp(np.array([r["spread"] for r in rows]) * np.clip(place, -3.0, 3.0))
    return np.array([max(round(s), 1) if r["whole"] else round(s, 2) for s, r in zip(sizes.tolist(), rows)], dtype=float)


def _threshold(np, chance, sizes, rows):
    """How sure a model has to be to expect a product: whichever line got the most of these orders right."""
    actual = np.array([r["ordered"] for r in rows])
    best = (-1.0, 0.5)
    for t in THRESHOLDS:
        guess = np.where(chance >= t, sizes, 0.0)
        most = np.maximum(guess, actual).sum()
        right = np.minimum(guess, actual).sum() / most if most else 0.0
        if right > best[0] + 1e-9:
            best = (right, t)
    return best[1]


# ---------------------------------------------------------------- the simple kind

def _scaled(np, x, mean=None, std=None):
    """The columns of `x` on one scale (so one ridge serves them all), with a 1 in front."""
    if mean is None:
        mean, std = x.mean(axis=0), x.std(axis=0)
        std[std < 1e-9] = 1.0
    return np.hstack([np.ones((x.shape[0], 1)), (x - mean) / std]), mean, std


def _fit_simple(np, rows, weight=None):
    """The simple kind's two regressions fitted to `rows`, each counting `weight(row)` times (once
    when left out): {"on_order": {"w", "mean", "std"}, "size": {...}, "threshold"}."""
    ordered = [r for r in rows if r["ordered"] > 0]
    y, ys = _targets(np, rows, ordered)
    counts = np.array([weight(r) for r in rows]) if weight else np.ones(len(rows))
    counts_ordered = np.array([weight(r) for r in ordered]) if weight else np.ones(len(ordered))
    # Whether it's on the order: logistic regression, by Newton's method, held toward nothing.
    x, mean, std = _scaled(np, np.array([r["on_order"] for r in rows], dtype=float))
    hold = np.eye(x.shape[1]) * RIDGE
    hold[0, 0] = 0.0  # not the constant
    w = np.zeros(x.shape[1])
    for _ in range(30):
        p = 1.0 / (1.0 + np.exp(-np.clip(x @ w, -30, 30)))
        step = np.linalg.solve((x * (counts * (p * (1 - p) + 1e-6))[:, None]).T @ x + hold,
                               x.T @ (counts * (y - p)) - hold @ w)
        w += step
        if np.abs(step).max() < 1e-7:
            break
    on_order = {"w": w.tolist(), "mean": mean.tolist(), "std": std.tolist()}
    # How much when it is: ridge regression on where the size falls in the product's range.
    xs, mean, std = _scaled(np, np.array([r["size"] for r in ordered], dtype=float))
    hold = np.eye(xs.shape[1]) * RIDGE
    hold[0, 0] = 0.0
    ws = np.linalg.solve((xs * counts_ordered[:, None]).T @ xs + hold, xs.T @ (counts_ordered * ys))
    model = {"on_order": on_order, "size": {"w": ws.tolist(), "mean": mean.tolist(), "std": std.tolist()}, "threshold": 0.5}
    # How sure it has to be: by the orders that count most (the store's own, when it's for one).
    mine = [r for r in rows if weight(r) > 1] if weight else rows
    chance, sizes = _one_simple(np, model, mine or rows)
    model["threshold"] = _threshold(np, chance, sizes, mine or rows)
    return model


def fit(rows):
    """The simple kind fitted to `rows` (training_rows()): {"kind": "simple", "pooled": the two
    regressions on every store alike, "stores": {store: them again with that store's own orders
    counting OWN_WEIGHT times the others' (a store with MIN_OWN_ROWS of its own)}, "rows",
    "ordered"}, every number a plain float. So what the stores share is learned from all of them,
    and each is still read mostly by how it orders itself: a big daily store isn't read like a
    small twice-a-week one. NotTrained when there's too little to fit."""
    np = _numpy()
    ordered = _enough(rows)
    own = {}
    for r in rows:
        own[r.get("store")] = own.get(r.get("store"), 0) + 1
    return {"kind": "simple", "pooled": _fit_simple(np, rows), "rows": len(rows), "ordered": len(ordered),
            "stores": {store: _fit_simple(np, rows, lambda r, store=store: OWN_WEIGHT if r.get("store") == store else 1.0)
                       for store, n in own.items() if store is not None and n >= MIN_OWN_ROWS and len(own) > 1}}


def _simple_answers(np, model, rows, store=None):
    """By the store's own regressions when it has them, else the ones for every store alike."""
    return _one_simple(np, model["stores"].get(store) or model["pooled"], rows), (model["stores"].get(store) or model["pooled"])["threshold"]


def _one_simple(np, model, rows):
    part = model["on_order"]
    x, _, _ = _scaled(np, np.array([r["on_order"] for r in rows], dtype=float), np.array(part["mean"]), np.array(part["std"]))
    chance = 1.0 / (1.0 + np.exp(-np.clip(x @ np.array(part["w"]), -30, 30)))
    part = model["size"]
    x, _, _ = _scaled(np, np.array([r["size"] for r in rows], dtype=float), np.array(part["mean"]), np.array(part["std"]))
    return chance, _sizes(np, rows, x @ np.array(part["w"]))


def learned(model, count=6):
    """What weighs most in whether the simple kind expects a product (across every store alike), in
    words: [{"label", "more": True when it makes it more likely, "weight"}], the heaviest first
    (each on the same scale)."""
    weights = sorted(zip(ON_ORDER, model["pooled"]["on_order"]["w"][1:]), key=lambda nw: -abs(nw[1]))
    out, seen = [], set()
    for name, w in weights:
        label = LABELS[name]
        if label in seen or abs(w) < 0.05:
            continue
        seen.add(label)
        out.append({"label": label, "more": w > 0, "weight": w})
    return out[:count]


# ---------------------------------------------------------------- the boosted kind

def _given(np, rows):
    """Everything a row carries, for the trees: both models' columns, its usual size and spread, and
    the store's shape (its orders a week and how many units are on one)."""
    return np.array([r["on_order"] + r["size"] + [math.log(r["base"]), r["spread"]] + r["shape"] for r in rows], dtype=float)


def _trees(np, fitted):
    """A fitted HistGradientBoosting model as plain numbers: {"base", "trees": [{"f": the column
    each node splits on, "t": at what, "l"/"r": the nodes below, "v": a leaf's value, "leaf"}]}."""
    trees = []
    for stage in fitted._predictors:
        nodes = stage[0].nodes
        # A split can sit exactly on a value in the data, so it's kept to the last digit.
        trees.append({"f": nodes["feature_idx"].astype(int).tolist(), "t": nodes["num_threshold"].astype(float).tolist(),
                      "l": nodes["left"].astype(int).tolist(), "r": nodes["right"].astype(int).tolist(),
                      "v": nodes["value"].astype(float).tolist(), "leaf": nodes["is_leaf"].astype(int).tolist()})
    return {"base": float(np.ravel(fitted._baseline_prediction)[0]), "trees": trees}


def _trees_say(np, kept, x):
    """What kept trees add up to for each row of `x` (before any squashing to a chance)."""
    out = np.full(x.shape[0], kept["base"], dtype=float)
    for tree in kept["trees"]:
        column, at, left, right = np.array(tree["f"]), np.array(tree["t"]), np.array(tree["l"]), np.array(tree["r"])
        value, leaf = np.array(tree["v"]), np.array(tree["leaf"], dtype=bool)
        node = np.zeros(x.shape[0], dtype=int)
        for _ in range(64):
            going = np.nonzero(~leaf[node])[0]
            if not going.size:
                break
            at_node = node[going]
            node[going] = np.where(x[going, column[at_node]] <= at[at_node], left[at_node], right[at_node])
        out += value[node]
    return out


def fit_boosted(rows):
    """The boosted kind fitted to `rows`: {"kind": "boosted", "on_order": trees, "size": trees,
    "threshold", "rows", "ordered"}, plain numbers. NotTrained when there's too little, when
    scikit-learn isn't installed, or when the trees don't read back the same as it made them."""
    np = _numpy()
    ordered = _enough(rows, MIN_BOOSTED_ROWS)
    try:
        from sklearn.ensemble import HistGradientBoostingClassifier, HistGradientBoostingRegressor
    except ImportError:
        raise NotTrained("The boosted model needs scikit-learn, which isn't installed here (it's in "
                         "requirements.txt).") from None
    y, ys = _targets(np, rows, ordered)
    if y.min() == y.max():
        raise NotTrained("Every product has been on every order so far, so there's nothing to tell apart yet.")
    x, xs = _given(np, rows), _given(np, ordered)
    whether = HistGradientBoostingClassifier(**BOOSTING).fit(x, y)
    how_much = HistGradientBoostingRegressor(**BOOSTING).fit(xs, ys)
    model = {"kind": "boosted", "on_order": _trees(np, whether), "size": _trees(np, how_much), "threshold": 0.5,
             "rows": len(rows), "ordered": len(ordered)}
    # The trees are read back here with numpy alone; they have to say what scikit-learn says.
    check = slice(0, min(len(rows), 500))
    if np.abs(_trees_say(np, model["on_order"], x[check]) - whether.decision_function(x[check])).max() > 1e-5 or \
            np.abs(_trees_say(np, model["size"], xs[:500]) - how_much.predict(xs[:500])).max() > 1e-5:
        raise NotTrained("The boosted model couldn't be kept: this version of scikit-learn stores its trees differently.")
    return model


def _boosted_answers(np, model, rows):
    x = _given(np, rows)
    chance = 1.0 / (1.0 + np.exp(-np.clip(_trees_say(np, model["on_order"], x), -30, 30)))
    return (chance, _sizes(np, rows, _trees_say(np, model["size"], x))), model["threshold"]


FITTERS = {"simple": fit, "boosted": fit_boosted}


# ---------------------------------------------------------------- asking a model

def _answers(np, model, rows, store=None):
    """((the chance each row's product is on the order, its size if it is), how sure the model
    has to be to expect one)."""
    return _boosted_answers(np, model, rows) if model.get("kind") == "boosted" else _simple_answers(np, model, rows, store)


def answer(model, rows, store=None):
    """What a model expects for `rows` (product_rows() for one store's order; `store`: which, for
    the simple kind's own reading of it): [{"product_code", "description", "qty" (0: not
    expected), "chance" (0 to 1 that it's on the order), "size" (how much if it is)}], biggest
    first."""
    if not rows:
        return []
    np = _numpy()
    (chance, sizes), sure = _answers(np, model, rows, store)
    out = [{"product_code": r["product_code"], "description": r["description"], "chance": float(c), "size": float(s),
            "qty": float(s) if c >= sure else 0.0}
           for r, c, s in zip(rows, chance.tolist(), sizes.tolist())]
    out.sort(key=lambda r: (-r["qty"], r["description"].lower()))
    return out


# ---------------------------------------------------------------- how right they've been

def checked(rows, orders_by_store, count=forecast.CHECKED_ORDERS, fitter=fit, refits=MAX_REFITS):
    """A kind of model against each store's last `count` orders, never trained on an order it's
    asked about or any after it: {store: [{"date", "numbers", "score", "lines": [{"product_code",
    "description", "predicted", "ordered"}]}]}, newest first.

    The days those orders were made are taken in up to `refits` batches, oldest first; each
    batch is read by a model trained on the orders from before the batch's first day. Orders
    there was too little before to train for are left out."""
    asked = {store: orders[max(forecast.MIN_ORDERS, len(orders) - count):] for store, orders in orders_by_store.items()}
    days = sorted({o["date"] for orders in asked.values() for o in orders})
    size = max(math.ceil(len(days) / max(refits, 1)), 1)
    model_for = {}
    for start in range(0, len(days), size):
        batch = days[start:start + size]
        try:
            model = fitter([r for r in rows if r["date"] < batch[0]])
        except NotTrained:
            model = None
        model_for.update({day: model for day in batch})
    by_order = {}
    for r in rows:
        by_order.setdefault((r["store"], r["date"]), []).append(r)
    found = {}
    for store, orders in asked.items():
        found[store] = []
        for order in reversed(orders):
            model, given = model_for.get(order["date"]), by_order.get((store, order["date"]))
            if model is None or not given:
                continue
            guess = answer(model, given, store)
            by_code = {g["product_code"]: g for g in guess}
            lines = [{"product_code": c, "description": order["names"].get(c) or (by_code.get(c) or {}).get("description") or c,
                      "predicted": (by_code.get(c) or {}).get("qty", 0), "ordered": order["lines"].get(c, 0)}
                     for c in sorted(set(order["lines"]) | {c for c, g in by_code.items() if g["qty"]})]
            found[store].append({"date": order["date"], "numbers": order["numbers"],
                                 "score": forecast.score(guess, order["lines"]), "lines": lines})
    return found


def train(orders_by_store, count=forecast.CHECKED_ORDERS, sales=None):
    """Train both kinds on every store's orders and check each against every store's last ones:
    {"rows", "ordered", "orders", "stores", "first", "last" (ISO dates), "simple": {"model",
    "checked": {store: [...]}, "accuracy": {store: average score or None}, "learned", "problem":
    None}, "boosted": {"model" or None, "checked", "accuracy", "problem": why there isn't one}}.
    `sales`: {store: {day: ...}} (the stores' sales from Square), when there are any.
    NotTrained when there's too little for even the simple kind."""
    views = sales_views(sales)
    rows = training_rows(orders_by_store, sales=views)
    dates = [o["date"] for orders in orders_by_store.values() for o in orders]
    found = {"rows": len(rows), "ordered": sum(1 for r in rows if r["ordered"] > 0), "orders": len(dates),
             "stores": sum(1 for orders in orders_by_store.values() if orders),
             "with_sales": sorted(store for store in views if orders_by_store.get(store)),
             "first": min(dates).isoformat() if dates else None, "last": max(dates).isoformat() if dates else None}
    for kind in KINDS:
        try:
            model = FITTERS[kind](rows)
        except NotTrained as e:
            if kind == "simple":
                raise
            found[kind] = {"model": None, "checked": {}, "accuracy": {}, "problem": str(e)}
            continue
        past = checked(rows, orders_by_store, count, FITTERS[kind])
        found[kind] = {"model": model, "problem": None,
                       "checked": {store: [dict(c, date=c["date"].isoformat()) for c in each] for store, each in past.items()},
                       "accuracy": {store: (sum(c["score"] for c in each) / len(each) if each else None)
                                    for store, each in past.items()}}
    found["simple"]["learned"] = learned(found["simple"]["model"])
    return found


# ---------------------------------------------------------------- kept between looks

def fingerprint(orders_by_store, sales=None):
    """What the models were trained on, in a word: it changes when any store has an order they
    didn't, or another day of sales (the newest day, still being added to, doesn't count)."""
    seen = [(store, [(o["date"].isoformat(), sorted(o["numbers"]), sorted(o["lines"].items())) for o in orders])
            for store, orders in sorted(orders_by_store.items())]
    sold = []
    for store, days in sorted((sales or {}).items()):
        settled = sorted(days)[:-1]
        if settled:
            sold.append((store, settled[0].isoformat(), settled[-1].isoformat(), round(sum(days[d]["net"] for d in settled))))
    return hashlib.sha256(json.dumps([VERSION, seen, sold], default=str).encode()).hexdigest()[:32]


class ForecastModels:
    """The trained models and their checks, kept in the database (as JSON) so every instance has
    the same ones, and trained again in the background when there are orders they haven't seen."""

    def __init__(self, db):
        self.db = db
        self.training = threading.Lock()
        self.worker = None
        self.failed = {}  # {the orders' mark: why training on them failed}, so it isn't tried over and over

    def get(self, name=MODEL_NAME):
        rows = self.db.query("SELECT * FROM forecast_models WHERE name = ?", (name,))
        if not rows:
            return None
        try:
            found = json.loads(rows[0]["payload"])
        except ValueError:
            return None
        if found.get("version") != VERSION:
            return None
        return dict(found, fingerprint=rows[0]["fingerprint"], trained_at=rows[0]["trained_at"])

    def save(self, found, mark, name=MODEL_NAME):
        with self.db.connect() as conn:
            conn.execute("DELETE FROM forecast_models WHERE name = ?", (name,))
            conn.execute("INSERT INTO forecast_models (name, fingerprint, trained_at, payload) VALUES (?, ?, ?, ?)",
                         (name, mark, utc_now(), json.dumps(dict(found, version=VERSION), default=str)))

    def _train(self, orders_by_store, mark, sales=None):
        with self.training:
            kept = self.get()  # another request, or another instance, may have trained them meanwhile
            if kept and kept["fingerprint"] == mark:
                return kept
            self.save(train(orders_by_store, sales=sales), mark)
            return self.get()

    def current(self, orders_by_store, wait=False, sales=None, retrain=False):
        """The models for these orders, with "stale": True when they haven't seen all of them yet.

        Kept ones that have seen every order are given as they are. Otherwise: when there are
        none kept (or `wait`) they're trained now; with `retrain` they're trained in the
        background while the last ones are given, stale; else the last ones are given, stale,
        and left for tonight. NotTrained when they can't be."""
        mark = fingerprint(orders_by_store, sales)
        kept = self.get()
        if kept and kept["fingerprint"] == mark:
            return dict(kept, stale=False)
        if mark in self.failed:
            if kept:
                return dict(kept, stale=True)
            raise NotTrained(self.failed[mark])
        if kept is None or wait:
            try:
                return dict(self._train(orders_by_store, mark, sales), stale=False)
            except NotTrained as e:
                self.failed = {mark: str(e)}
                if kept:
                    return dict(kept, stale=True)
                raise
        if not retrain:
            return dict(kept, stale=True, training=self.worker is not None and self.worker.is_alive())
        if self.worker is None or not self.worker.is_alive():
            def work():
                try:
                    self._train(orders_by_store, mark, sales)
                except NotTrained as e:
                    self.failed = {mark: str(e)}
                except Exception as e:  # noqa: BLE001 (the last models, and the rules, carry on)
                    log.warning("Training the store forecast failed: %s", e)
                    self.failed = {mark: "The models couldn't be trained on the newest orders; the last ones are shown."}
            self.worker = threading.Thread(target=work, name="forecast-training", daemon=True)
            self.worker.start()
        return dict(kept, stale=True, training=True)

    def finish(self, timeout=120):
        """Wait for training in the background to end (for tests)."""
        if self.worker is not None:
            self.worker.join(timeout)
