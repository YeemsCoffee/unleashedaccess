"""A made-up chain of stores ordering from the warehouse, to try the store forecasts on more
stores than there are yet (tests/test_reorder.py, and by hand: python tools/simulate_stores.py).

Each store uses stock every day (its size, the day of the week, the time of year, how it's
growing, and chance), and on its order days orders what it needs to get back to its par levels,
in whole packs: perishables every order, the rest when they've run low. Sometimes an order day
is missed, and the next order is bigger. So the orders have the shape real ones do, for reasons
a forecast can and can't see.
"""
import datetime as dt
import math
import random

# code, a day's use in a middling store, pack size, kept days (perishable: short), summer lift
PRODUCTS = [
    ("MILK-WHL", 9.0, 1, 5, 0.0), ("MILK-OAT", 4.5, 1, 20, 0.1), ("MILK-ALM", 1.6, 1, 20, 0.1), ("CREAM", 2.8, 1, 7, 0.0),
    ("COLD-BREW", 2.2, 1, 10, 0.6), ("ESPRESSO", 1.9, 1, 30, -0.1), ("DECAF", 0.25, 1, 30, 0.0), ("MATCHA", 0.5, 1, 14, 0.2),
    ("SWEET-CREAM", 1.2, 1, 7, 0.3), ("SYR-VAN", 1.0, 6, 90, 0.2), ("SYR-CAR", 0.5, 6, 90, 0.1), ("SYR-HAZ", 0.3, 6, 90, 0.0),
    ("SAUCE-CHOC", 0.25, 1, 90, -0.3), ("CUP-HOT", 0.22, 1, 365, -0.4), ("CUP-COLD", 0.24, 1, 365, 0.6), ("LID-HOT", 0.1, 1, 365, -0.4),
    ("LID-COLD", 0.11, 1, 365, 0.6), ("STRAW", 0.05, 1, 365, 0.5), ("NAPKIN", 0.08, 1, 365, 0.0), ("PASTRY-BOX", 0.3, 5, 365, 0.0),
    ("TEA-CHAI", 0.6, 1, 30, -0.3), ("TEA-BLACK", 0.2, 1, 180, 0.2), ("LEMONADE", 0.7, 1, 14, 0.9), ("SANITIZER", 0.04, 1, 365, 0.0),
]
# name, size, order weekdays, weekend lift, yearly growth, opened this many days before the end
STORES = [
    ("GARDENA", 1.6, (0, 1, 2, 3, 4, 5, 6), 0.25, 0.05, 520), ("TORRANCE", 1.1, (0, 2, 4), 0.1, 0.0, 520),
    ("LONG-BEACH", 0.9, (0, 3), 0.3, 0.1, 520), ("CARSON", 0.7, (1, 4), -0.1, 0.0, 520),
    ("DOWNTOWN", 1.9, (0, 1, 2, 3, 4), -0.35, 0.0, 430), ("IRVINE", 1.2, (0, 2, 4), 0.2, 0.2, 330),
    ("PASADENA", 0.8, (1, 5), 0.35, 0.0, 240), ("CULVER", 1.0, (0, 3), 0.0, 0.3, 150),
    ("BURBANK", 0.6, (2, 5), 0.15, 0.0, 60), ("NEWEST", 1.3, (0, 2, 4), 0.1, 0.0, 16),
]


# What each product goes into at the till: the category it sells under, how many are sold for each
# unit used, and the price of one. (Cups and the like go out with every drink: no category.)
SOLD_AS = {"MILK-WHL": ("Lattes", 14, 5.5), "MILK-OAT": ("Lattes", 8, 6.25), "MILK-ALM": ("Lattes", 8, 6.25),
           "CREAM": ("Drip coffee", 30, 3.5), "COLD-BREW": ("Cold brew", 12, 5.0), "ESPRESSO": ("Lattes", 0, 0),
           "DECAF": ("Drip coffee", 40, 3.5), "MATCHA": ("Matcha", 10, 6.5), "SWEET-CREAM": ("Cold brew", 0, 0),
           "TEA-CHAI": ("Tea", 12, 5.5), "TEA-BLACK": ("Tea", 60, 3.75), "LEMONADE": ("Lemonade", 8, 4.5),
           "PASTRY-BOX": ("Pastries", 12, 4.25)}


def _poisson(rng, mean):
    """A count around `mean` (a normal one when it's large)."""
    if mean <= 0:
        return 0
    if mean > 30:
        return max(0, round(rng.gauss(mean, math.sqrt(mean))))
    limit, k, p = math.exp(-mean), 0, 1.0
    while True:
        p *= rng.random()
        if p <= limit:
            return k
        k += 1


def chain(end, seed=3, stores=STORES, products=PRODUCTS, miss=0.04, sales=None, evening=False):
    """{store: [{"date", "numbers", "lines": {code: qty}, "names"}]} up to `end`, as
    forecast.store_orders() gives them. `sales`: a dict to fill with what each store's tills took
    each day, as SquareSales.by_store() gives it ({store: {day: {"orders", "net", "categories":
    {category: quantity}}}}): what was sold is what was used, give or take. `evening`: the orders
    are made after the store has closed for the day (the day's trade is behind them), not before
    it opens."""
    rng = random.Random(seed)
    till = random.Random(seed + 1000)  # its own chance, so the orders are the same with or without
    found = {}
    for name, size, days, weekend, growth, age in stores:
        # A store doesn't carry everything: the big ones nearly all, the small ones the main lines.
        carried = [p for p in products if p[1] >= 0.2 or rng.random() < 0.35 + 0.3 * size]
        taste = {p[0]: rng.lognormvariate(0, 0.3) for p in carried}  # this store's own liking for it
        opened = end - dt.timedelta(days=age)
        stock = {p[0]: 0.0 for p in carried}
        orders, missed = [], 0

        def use(code, daily, summer, day):
            season = 1 + summer * 0.5 * math.cos(2 * math.pi * (day.timetuple().tm_yday - 200) / 365.25)
            week = 1 + (weekend if day.weekday() >= 5 else -weekend * 2 / 5)
            grown = 1 + growth * (day - opened).days / 365
            return max(daily * size * taste[code] * season * week * grown, 0.0)

        def trade(day):
            """The day's trade: what's used comes off the shelf, and is what the tills take."""
            sold, net = {}, 0.0
            for code, daily, pack, kept, summer in carried:
                used = _poisson(rng, use(code, daily, summer, day))
                # What isn't on the shelf isn't sold.
                used = min(used, stock[code])
                stock[code] = max(stock[code] - used, 0.0)
                category, each, price = SOLD_AS.get(code, (None, 0, 0))
                if sales is not None and category and each:
                    count = max(round(used * each * till.lognormvariate(0, 0.08)), 0)
                    sold[category] = sold.get(category, 0) + count
                    net += count * price
            if sales is not None:
                sales.setdefault(name, {})[day] = {"orders": round(sum(sold.values()) / 1.6), "net": round(net, 2), "categories": sold}

        for n in range(age + 1):
            day = opened + dt.timedelta(days=n)
            if evening:
                trade(day)
            if day.weekday() in days and not (n and rng.random() < miss):
                # How long until the order after this one arrives: what this one has to cover.
                ahead = next(k for k in range(1, 8) if (day + dt.timedelta(days=k)).weekday() in days)
                lines = {}
                for code, daily, pack, kept, summer in carried:
                    need = sum(use(code, daily, summer, day + dt.timedelta(days=k))
                               for k in (range(1, ahead + 2) if evening else range(ahead + 1)))
                    if kept <= 10:  # perishable: topped up to what's needed, every order
                        want = need * 1.15 - stock[code]
                    else:  # the rest: when it's run low, a few weeks' worth
                        low = need * 1.5 + use(code, daily, summer, day) * 2
                        want = use(code, daily, summer, day) * min(kept, 18) - stock[code] if stock[code] < low else 0
                    packs = math.ceil(want / pack - 0.2) if want > 0 else 0
                    if packs > 0:
                        lines[code] = packs * pack
                        stock[code] += packs * pack
                if lines:
                    orders.append({"date": day, "numbers": [f"{name}-{len(orders) + 1}"], "lines": lines,
                                   "names": {c: c.replace("-", " ").title() for c in lines}})
            if not evening:
                trade(day)
        found[name] = orders
    return found


if __name__ == "__main__":
    import sys
    sys.path.insert(0, ".")
    import forecast
    stores = chain(dt.date.today())
    for name, orders in stores.items():
        past = forecast.checked(orders)
        print(f"{name:11} {len(orders):4} orders, {len({c for o in orders for c in o['lines']}):2} products, "
              f"about {sum(len(o['lines']) for o in orders[-20:]) / max(len(orders[-20:]), 1):.1f} lines an order; rules "
              + (f"{sum(c['score'] for c in past) / len(past):.0%}" if past else "—"))
