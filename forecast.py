"""What a store will order next, learned from the sales orders made to it.

These are the rules: fixed arithmetic. Nothing is stored or trained ahead of time: every look
reads the store's sales orders (the last 26 weeks) and works it out again, so it takes in each
new order as soon as it's made. A trained model runs beside them (forecast_ml.py) and is scored
against the same orders.

For a store:

  - **When**: the days of the week its orders are usually made on, and how far apart they are,
    give the day the next one is expected.
  - **What**: for each product, how much is usually on an order made on that day of the week
    (recent orders count for more), and how often it's on one at all. A product on most orders is
    expected on the next; one ordered every third order is expected when it's about due.
  - **How good it is**: the same working is run as it would have been before each of the last
    orders, and compared with what was actually ordered. The score is how much of the order it
    got right: 100% is every product and quantity matched.
"""
import datetime as dt
import statistics

HISTORY_WEEKS = 26
MIN_ORDERS = 4          # fewer than this and there's nothing to go on yet
SMOOTHING = 0.35        # how much the newest order counts against what came before
USUAL_DAY_SHARE = 0.5   # a weekday with at least this much of the busiest weekday's orders is a usual order day
CADENCE_DAYS = 84       # the weeks the usual order days are read from
SLOT_MIN_ORDERS = 3     # orders on a weekday before that weekday is worked out by itself
CHECKED_ORDERS = 8      # how many past orders the working is checked against
DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def store_orders(sales_orders):
    """A store's orders as the forecast reads them, oldest first: one per day (two orders made
    the same day are one delivery's worth), [{"date", "numbers": [...], "lines": {code: qty},
    "names": {code: description}}].

    Only **completed** orders: one still parked or placed may yet be changed, and what's learned
    from has to be what was really sent. An order counts from the moment it's completed. Deleted
    orders and empty ones are left out."""
    days = {}
    for o in sales_orders:
        if (o.get("status") or "").lower() != "completed" or not o.get("order_date"):
            continue
        day = days.setdefault(o["order_date"], {"date": o["order_date"], "numbers": [], "lines": {}, "names": {}})
        day["numbers"].append(o["number"])
        for l in o["lines"]:
            if l.get("product_code") and (l.get("qty") or 0) > 0:
                day["lines"][l["product_code"]] = day["lines"].get(l["product_code"], 0) + l["qty"]
                day["names"][l["product_code"]] = l.get("description") or l["product_code"]
    return [d for _, d in sorted(days.items()) if d["lines"]]


def open_orders(sales_orders):
    """A store's orders that aren't finished yet (parked, placed, backordered): [{"number",
    "status", "date"}], oldest first. Shown, not learned from."""
    return sorted(({"number": o["number"], "status": o.get("status"), "date": o.get("order_date")} for o in sales_orders
                   if (o.get("status") or "").lower() not in ("completed", "deleted") and o.get("order_date")),
                  key=lambda o: (o["date"], o["number"]))


def _smoothed(values):
    """Recent values counting for more: each new one moves the level SMOOTHING of the way to it."""
    level = None
    for v in values:
        level = v if level is None else level + SMOOTHING * (v - level)
    return level


def cadence(orders):
    """When a store orders: {"usual_days": [weekdays], "day_share": [Mon..Sun share of orders],
    "gap": the usual days between orders (median of the last 12 gaps), or None with under 2}."""
    since = orders[-1]["date"] - dt.timedelta(days=CADENCE_DAYS)
    recent = [o for o in orders if o["date"] > since]
    if len(recent) < MIN_ORDERS:
        recent = orders[-MIN_ORDERS * 2:]
    counts = [0] * 7
    for o in recent:
        counts[o["date"].weekday()] += 1
    total = sum(counts) or 1
    share = [c / total for c in counts]
    usual = [d for d in range(7) if counts[d] and counts[d] >= USUAL_DAY_SHARE * max(counts)]
    dates = [o["date"] for o in orders[-13:]]
    gaps = [(b - a).days for a, b in zip(dates, dates[1:])]
    return {"usual_days": usual, "day_share": share, "gap": statistics.median(gaps) if gaps else None}


def next_order_date(orders, today, when=None):
    """(the day the next order is expected, whether it's late). A store that orders weekly or
    more often: its next usual day after its last order. Less often: its usual gap after the
    last one, on the nearest usual day. Never before `today`: an order expected earlier that
    hasn't come is late, and is expected now."""
    when = when or cadence(orders)
    last = orders[-1]["date"]
    usual = set(when["usual_days"])

    def next_usual(after):
        return next(after + dt.timedelta(days=n) for n in range(1, 8) if (after + dt.timedelta(days=n)).weekday() in usual)

    gap = when["gap"] or 7
    if gap <= 7:
        expected = next_usual(last)
    else:
        target = last + dt.timedelta(days=round(gap))
        near = [target + dt.timedelta(days=n) for n in (0, 1, -1, 2, -2, 3, -3)]
        expected = next((d for d in near if d.weekday() in usual and d > last), target)
    if expected >= today:
        return expected, False
    # It hasn't come: today if today's a usual day, else the next one.
    late = (today - expected).days > 1
    return (today if today.weekday() in usual else next_usual(today)), late


def predict(orders, on_day):
    """What's expected on an order made on `on_day`, from the `orders` before it:
    [{"product_code", "description", "qty" (0: not due on this one), "usual" (the size when it's
    ordered), "every" (on one order in this many), "since" (orders since it was last on one),
    "on_orders" (how many of the orders considered it was on), "of_orders", "last_date",
    "last_qty", "whole"}], biggest first. [] with too little history."""
    if len(orders) < MIN_ORDERS:
        return []
    # How much: from orders made on that weekday when there are enough (a Friday order isn't a
    # Monday one). How often: from every order in turn, whatever day it was made.
    same_day = [o for o in orders if o["date"].weekday() == on_day.weekday()]
    sized_on = same_day[-16:] if len(same_day) >= SLOT_MIN_ORDERS else orders[-16:]
    run = orders[-40:]
    names, out = {}, []
    for o in orders:
        names.update(o["names"])
    for code in sorted({c for o in run for c in o["lines"]}):
        on = [i for i, o in enumerate(run) if code in o["lines"]]
        sizes = [o["lines"][code] for o in sized_on if code in o["lines"]]
        if len(sizes) < 2:  # hardly ever on that weekday's orders: its size from all of them
            sizes = [o["lines"][code] for o in run if code in o["lines"]]
        last_date, last_qty = run[on[-1]]["date"], run[on[-1]]["lines"][code]
        usual = _smoothed(sizes)
        # How many orders apart it comes: 1 is every order.
        intervals = [b - a for a, b in zip(on, on[1:])]
        every = _smoothed(intervals) if intervals else None
        since = len(run) - 1 - on[-1]  # orders since it was last on one
        whole = all(float(x).is_integer() for x in sizes)
        # Once isn't a pattern. Otherwise it's due when about its usual number of orders have gone
        # by; and dropped when several times that have, without it.
        due = every is not None and since + 1 >= every - 0.5 and since + 1 <= max(3 * every, every + 4)
        qty = (max(round(usual), 1) if whole else round(usual, 2)) if due else 0
        out.append({"product_code": code, "description": names.get(code, code), "qty": qty,
                    "usual": round(usual) if whole else round(usual, 2), "every": every, "since": since,
                    "on_orders": len(on), "of_orders": len(run), "last_date": last_date, "last_qty": last_qty,
                    "whole": whole})
    out.sort(key=lambda r: (-r["qty"], r["description"].lower()))
    return out


def score(predicted, actual):
    """How much of an order the prediction got right, 0 to 1: for each product the smaller of
    predicted and ordered counts as right, against the larger of the two. Right about everything
    is 1; a product missed, or one expected that wasn't ordered, counts wholly against."""
    wanted = {r["product_code"]: r["qty"] for r in predicted if r["qty"]}
    codes = set(wanted) | set(actual)
    most = sum(max(wanted.get(c, 0), actual.get(c, 0)) for c in codes)
    return sum(min(wanted.get(c, 0), actual.get(c, 0)) for c in codes) / most if most else 1.0


def checked(orders, count=CHECKED_ORDERS):
    """The working run as it would have been before each of the last `count` orders, against what
    was ordered: [{"date", "numbers", "score", "lines": [{"product_code", "description",
    "predicted", "ordered"}]}], newest first. Only orders with enough before them."""
    out = []
    for i in range(len(orders) - 1, max(len(orders) - 1 - count, MIN_ORDERS - 1), -1):
        order, before = orders[i], orders[:i]
        predicted = predict(before, order["date"])
        if not predicted:
            continue
        guess = {r["product_code"]: r for r in predicted}
        lines = [{"product_code": c, "description": order["names"].get(c) or (guess.get(c) or {}).get("description") or c,
                  "predicted": (guess.get(c) or {}).get("qty", 0), "ordered": order["lines"].get(c, 0)}
                 for c in sorted(set(order["lines"]) | {c for c, r in guess.items() if r["qty"]})]
        out.append({"date": order["date"], "numbers": order["numbers"], "score": score(predicted, order["lines"]),
                    "lines": lines})
    return out


def trends(orders, today):
    """{product code: (a week now, change)}: the average ordered a week over the last 4 weeks, and
    how that compares with the 4 weeks before (0.2: up 20%; None when there was too little before to
    say: under 4)."""
    recent_from, before_from = today - dt.timedelta(days=28), today - dt.timedelta(days=56)
    recent, before = {}, {}
    for o in orders:
        bucket = recent if recent_from <= o["date"] < today else before if before_from <= o["date"] < recent_from else None
        if bucket is None:
            continue
        for code, qty in o["lines"].items():
            bucket[code] = bucket.get(code, 0) + qty
    return {c: (recent.get(c, 0) / 4, ((recent.get(c, 0) - before[c]) / before[c]) if before.get(c, 0) >= 4 else None)
            for c in set(recent) | set(before)}


def store_forecast(sales_orders, today):
    """Everything the forecast page shows for one store: {"orders": how many it's from, "first",
    "last" (dates), "enough": bool, "usual_days", "day_share", "gap", "next_date", "late",
    "lines": predict() for that day with "weekly" and "trend" added, "not_due": the ones not
    expected on it, "checked": checked(), "accuracy": the average score (None without any),
    "ordered_today": the order already completed today, if one was, "open": open_orders() (not
    learned from until they're completed)}."""
    orders = store_orders(sales_orders)
    start = today - dt.timedelta(weeks=HISTORY_WEEKS)
    orders = [o for o in orders if start <= o["date"] <= today]
    made_today = next((o for o in orders if o["date"] == today), None)
    found = {"orders": len(orders), "first": orders[0]["date"] if orders else None,
             "last": orders[-1]["date"] if orders else None, "enough": len(orders) >= MIN_ORDERS,
             "usual_days": [], "day_share": [0] * 7, "gap": None, "next_date": None, "late": False,
             "lines": [], "not_due": [], "checked": [], "accuracy": None, "ordered_today": made_today,
             "open": open_orders(sales_orders)}
    if not found["enough"]:
        return found
    when = cadence(orders)
    next_date, late = next_order_date(orders, today, when)
    weekly = trends(orders, today)
    lines = predict(orders, next_date)
    for l in lines:
        l["weekly"], l["trend"] = weekly.get(l["product_code"], (0, None))
    past = checked(orders)
    found.update(usual_days=when["usual_days"], day_share=when["day_share"], gap=when["gap"], next_date=next_date,
                 late=late, lines=[l for l in lines if l["qty"]], not_due=[l for l in lines if not l["qty"]],
                 checked=past, accuracy=sum(c["score"] for c in past) / len(past) if past else None)
    return found
