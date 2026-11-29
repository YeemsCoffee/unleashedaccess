"""Reordering by each vendor's delivery schedule.

Par levels (Stock on hand) say "order when it's down to the minimum". This says *when* the order
has to go in and *how much*, from two things:

  - The vendor's delivery schedule, kept here: "ordered by Monday 2:00 pm, delivered Wednesday"
    (as many of those as the vendor has), or for a vendor that ships any day, "delivered N days
    after ordering".
  - How fast each product is used: what left stock over the last 8 weeks (sold, used in
    production, written off), by day of the week, the last 4 weeks counting for more.

For a vendor with a schedule, the next order (by its cutoff) arrives on a known day, and the one
after that on another. So this order has to last from its delivery until the next delivery, plus
a cushion (the safety days). What to order is that, less what will be on the shelf when it
arrives:

    to order = usage from this delivery to the next + cushion
               - (on hand - usage until this delivery + what's already on order)

Nothing is needed when what's there lasts until the next delivery with the cushion to spare. A
vendor that ships any day is ordered from when waiting another day would cut into the cushion,
for enough to last its cover days.
"""
import datetime as dt
import math

from unleashed.store import utc_now

DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MAX_RULES = 14
HISTORY_DAYS = 56          # how far back usage is read
RECENT_DAYS = 28           # the part of it that counts for more
RECENT_WEIGHT = 0.65
DEFAULT_SAFETY_DAYS = 2.0  # cushion: this many days of usage still on the shelf at the next delivery
DEFAULT_COVER_DAYS = 7     # a vendor that ships any day: an order lasts this long
LOOK_AHEAD_DAYS = 60


class ReorderError(ValueError):
    """A problem to show the person."""


def _number(value, label, low, high, whole=False):
    value = (value or "").strip() if isinstance(value, str) else value
    if value in (None, ""):
        return None
    try:
        number = float(str(value).replace(",", ""))
    except ValueError:
        raise ReorderError(f"{label} must be a number.") from None
    if whole and number != int(number):
        raise ReorderError(f"{label} must be a whole number.")
    if not low <= number <= high:
        raise ReorderError(f"{label} must be between {low} and {high}.")
    return int(number) if whole else number


def _time(value, label):
    value = (value or "").strip()
    try:
        parsed = dt.time.fromisoformat(value if len(value) > 2 else f"{int(value):02d}:00")
    except ValueError:
        raise ReorderError(f"{label} must be a time, like 14:00.") from None
    return parsed.strftime("%H:%M")


class VendorSchedules:
    """Each vendor's delivery schedule and reorder settings."""

    def __init__(self, db):
        self.db = db

    def all(self):
        """{supplier code: {"rules": [{"order_day", "order_time", "deliver_day", "extra_weeks"}],
        "lead_days", "safety_days", "cover_days" (None: not set), "by", "at"}}."""
        found = {r["supplier_code"]: {"rules": [], "lead_days": r["lead_days"], "safety_days": r["safety_days"],
                                      "cover_days": r["cover_days"], "by": r["updated_by"], "at": r["updated_at"]}
                 for r in self.db.query("SELECT * FROM vendor_reorder")}
        for r in self.db.query("SELECT * FROM vendor_delivery_rules ORDER BY supplier_code, position"):
            found.setdefault(r["supplier_code"], {"rules": [], "lead_days": None, "safety_days": None,
                                                  "cover_days": None, "by": None, "at": None})
            found[r["supplier_code"]]["rules"].append({"order_day": r["order_day"], "order_time": r["order_time"],
                                                       "deliver_day": r["deliver_day"], "extra_weeks": r["extra_weeks"]})
        return found

    def get(self, supplier_code):
        return self.all().get(supplier_code) or {"rules": [], "lead_days": None, "safety_days": None,
                                                 "cover_days": None, "by": None, "at": None}

    def save(self, supplier_code, rules, lead_days, safety_days, cover_days, by):
        """Replace a vendor's schedule. `rules`: [(order day, order time, deliver day, extra weeks)]
        as typed; a row with no order day is left out."""
        clean, seen = [], set()
        for order_day, order_time, deliver_day, extra_weeks in rules[:MAX_RULES * 2]:
            if (order_day or "") == "":
                continue
            day = _number(order_day, "The order day", 0, 6, whole=True)
            arrives = _number(deliver_day, "The delivery day", 0, 6, whole=True)
            if arrives is None:
                raise ReorderError(f"Choose the day an order placed by {DAY_NAMES[day]} is delivered.")
            at = _time(order_time or "17:00", "The time to order by")
            weeks = _number(extra_weeks, "Weeks later", 0, 8, whole=True) or 0
            if (day, at) in seen:
                raise ReorderError(f"{DAY_NAMES[day]} {at} is there twice.")
            seen.add((day, at))
            clean.append((day, at, arrives, weeks))
        if len(clean) > MAX_RULES:
            raise ReorderError(f"At most {MAX_RULES} order days for a vendor.")
        clean.sort()
        lead = _number(lead_days, "The lead time", 0, 365, whole=True)
        safety = _number(safety_days, "The safety days", 0, 60)
        cover = _number(cover_days, "The days an order should last", 1, 180, whole=True)
        with self.db.connect() as conn:
            conn.execute("DELETE FROM vendor_delivery_rules WHERE supplier_code = ?", (supplier_code,))
            conn.execute("DELETE FROM vendor_reorder WHERE supplier_code = ?", (supplier_code,))
            conn.execute("INSERT INTO vendor_reorder (supplier_code, lead_days, safety_days, cover_days, updated_by,"
                         " updated_at) VALUES (?, ?, ?, ?, ?, ?)", (supplier_code, lead, safety, cover, by, utc_now()))
            for i, (day, at, arrives, weeks) in enumerate(clean):
                conn.execute("INSERT INTO vendor_delivery_rules (supplier_code, position, order_day, order_time,"
                             " deliver_day, extra_weeks) VALUES (?, ?, ?, ?, ?, ?)",
                             (supplier_code, i, day, at, arrives, weeks))
        return len(clean)


# ---------------------------------------------------------------- when an order arrives

def delivery_for(rule, order_date):
    """The day an order placed on `order_date` (the rule's order day) is delivered: the rule's
    delivery weekday next after it (the same weekday is a week later), plus its extra weeks."""
    ahead = (rule["deliver_day"] - rule["order_day"]) % 7 or 7
    return order_date + dt.timedelta(days=ahead + 7 * (rule.get("extra_weeks") or 0))


def order_slots(schedule, now, count=3):
    """The next chances to order from a vendor: [{"cutoff": datetime, "delivery": date}], soonest
    first, each delivering later than the one before. `now`: the business's local time.
    From its rules; without any, every day at the end of the day, delivered its lead time later;
    [] when it has neither."""
    slots = []
    rules = schedule.get("rules") or []
    if rules:
        for ahead in range(0, 7 * 6):
            day = now.date() + dt.timedelta(days=ahead)
            for rule in rules:
                if rule["order_day"] != day.weekday():
                    continue
                cutoff = dt.datetime.combine(day, dt.time.fromisoformat(rule["order_time"]))
                if cutoff >= now:
                    slots.append({"cutoff": cutoff, "delivery": delivery_for(rule, day)})
    elif schedule.get("lead_days") is not None:
        for ahead in range(0, count + 1):
            day = now.date() + dt.timedelta(days=ahead)
            slots.append({"cutoff": dt.datetime.combine(day, dt.time(23, 59)),
                          "delivery": day + dt.timedelta(days=schedule["lead_days"])})
    slots.sort(key=lambda s: (s["cutoff"], s["delivery"]))
    kept = []
    for s in slots:  # a later cutoff that delivers no later than an earlier one adds nothing
        if not kept or s["delivery"] > kept[-1]["delivery"]:
            kept.append(s)
    return kept[:count]


# ---------------------------------------------------------------- how fast stock is used

def usage_rates(moves, today, history_days=HISTORY_DAYS):
    """How fast each product leaves stock, from `moves` [(date, product code, quantity out)] over
    the `history_days` before `today`: {code: {"daily": average a day, "by_weekday": [Mon..Sun
    average on that day], "days": the days of history it's from, "total", "trend": the last 4
    weeks against the 4 before (0.2: up 20%; None when there isn't enough to say)}}.

    The last 4 weeks count for more than the 4 before. A product first used partway through is
    averaged from then, not from the start (it would read too low)."""
    start, last = today - dt.timedelta(days=history_days), today - dt.timedelta(days=1)
    recent_from = today - dt.timedelta(days=RECENT_DAYS)
    by_product = {}
    for day, code, qty in moves:
        if code and qty and start <= day <= last:
            by_product.setdefault(code, []).append((day, qty))
    rates = {}
    for code, rows in by_product.items():
        total = sum(q for _, q in rows)
        if total <= 0:
            continue
        first = max(start, min(d for d, _ in rows))
        span = max((last - first).days + 1, 7)
        first = last - dt.timedelta(days=span - 1)

        def weekday_rates(a, b):
            """Average out on each weekday from `a` to `b`, or None when the span is under 2 weeks."""
            if (b - a).days + 1 < 14:
                return None
            totals, counts = [0.0] * 7, [0] * 7
            for n in range((b - a).days + 1):
                counts[(a + dt.timedelta(days=n)).weekday()] += 1
            for d, q in rows:
                if a <= d <= b:
                    totals[d.weekday()] += q
            return [t / c if c else 0.0 for t, c in zip(totals, counts)]

        whole = weekday_rates(first, last)
        if whole is None:  # under 2 weeks of it: the same every day
            daily = max(total, 0) / span
            rates[code] = {"daily": daily, "by_weekday": [daily] * 7, "days": span, "total": total, "trend": None}
            continue
        recent = weekday_rates(max(first, recent_from), last)
        earlier = weekday_rates(first, recent_from - dt.timedelta(days=1)) if first < recent_from else None
        if recent and earlier:
            by_weekday = [max(RECENT_WEIGHT * r + (1 - RECENT_WEIGHT) * e, 0.0) for r, e in zip(recent, earlier)]
            before, after = sum(earlier), sum(recent)
            trend = (after - before) / before if before > 0 else None
        else:
            by_weekday, trend = [max(w, 0.0) for w in whole], None
        rates[code] = {"daily": sum(by_weekday) / 7, "by_weekday": by_weekday, "days": span, "total": total,
                       "trend": trend}
    return rates


def used_between(rate, first, until):
    """What's expected to be used from `first` up to, not including, `until`."""
    if not rate or until <= first:
        return 0.0
    return sum(rate["by_weekday"][(first + dt.timedelta(days=n)).weekday()] for n in range((until - first).days))


# ---------------------------------------------------------------- the plan

def _incoming(open_orders):
    """{product code: [(expected date or None, outstanding quantity in stock units, order number)]}
    from the placed purchase orders."""
    coming = {}
    for o in open_orders:
        for l in o["lines"]:
            left = (l["qty"] or 0) - (l["received_qty"] or 0)
            if left > 1e-9 and l["product_code"]:
                coming.setdefault(l["product_code"], []).append((o.get("required_date"), left, o["number"]))
    return coming


def plan(now, stock_rows, open_orders, rates, schedules, supplier_names=None, unleashed_lead=None):
    """What to order from each vendor and by when.

    `now`: the business's local time. `stock_rows`: Stock on hand's rows (with their supplier and
    par levels). `open_orders`: the placed purchase orders. `rates`: usage_rates(). `schedules`:
    VendorSchedules.all(). `unleashed_lead`: {supplier code: lead days Unleashed holds}, used for
    a vendor with nothing set here.

    [{"code", "name", "mode": "schedule" | "lead" | "none", "lead_source": "core" | "unleashed" |
    None, "cutoff", "delivery", "next_cutoff", "next_delivery", "cover_until", "order_today",
    "safety_days", "rows": [...], "to_order": how many rows need ordering, "value"}], vendors with
    an order due soonest first. Each row: {"product_code", "description", "on_hand",
    "on_order", "daily", "trend", "cover_days", "runs_out" (a date within 60 days, or None),
    "short_before_delivery", "at_delivery" (expected on the shelf when this order arrives),
    "order_qty" (None: nothing needed yet), "basis": "usage" | "par" | None, "min_order",
    "par_min", "par_max", "avg_cost"}."""
    today = now.date()
    coming = _incoming(open_orders)
    by_vendor = {}
    for r in stock_rows:
        if r.get("made") or not r.get("supplier_code"):
            continue
        by_vendor.setdefault(r["supplier_code"], []).append(r)
    vendors = []
    for code, rows in by_vendor.items():
        schedule = dict(schedules.get(code) or {"rules": [], "lead_days": None, "safety_days": None, "cover_days": None})
        lead_source = "core" if schedule.get("rules") or schedule.get("lead_days") is not None else None
        if lead_source is None and (unleashed_lead or {}).get(code) is not None:
            schedule["lead_days"], lead_source = int(unleashed_lead[code]), "unleashed"
        safety_days = DEFAULT_SAFETY_DAYS if schedule.get("safety_days") is None else schedule["safety_days"]
        slots = order_slots(schedule, now)
        mode = "schedule" if schedule.get("rules") else "lead" if slots else "none"
        first = slots[0] if slots else None
        following = slots[1] if len(slots) > 1 else None
        if mode == "schedule" and first and following:
            cover_until = following["delivery"]
        elif first:
            cover_until = first["delivery"] + dt.timedelta(days=schedule.get("cover_days") or DEFAULT_COVER_DAYS)
        else:
            cover_until = None
        # Waiting for the next chance to order: when that one would arrive.
        wait_until = following["delivery"] if following else cover_until
        out = []
        for r in rows:
            rate = rates.get(r["product_code"])
            on_hand = float(r.get("qty") or 0)
            arriving = sorted(coming.get(r["product_code"], []), key=lambda c: c[0] or today)
            on_order = sum(q for _, q, _ in arriving)

            def walk(until, on_hand=on_hand, rate=rate, arriving=arriving):
                """(on the shelf at the start of `until`, the first day it runs out or None), with
                what's on order and no new order. The shelf can't go below empty: what isn't there
                isn't used. An order with no date, or one that's overdue, counts as here today."""
                level, out = on_hand, None
                for n in range(max((until - today).days, 0) + 1):
                    day = today + dt.timedelta(days=n)
                    level += sum(q for when, q, _ in arriving if (max(when, today) if when else today) == day)
                    if day == until:
                        break
                    used = rate["by_weekday"][day.weekday()] if rate else 0.0
                    if used > level + 1e-9 and out is None:
                        out = day
                    level = max(level - used, 0.0)
                return level, out

            runs_out = walk(today + dt.timedelta(days=LOOK_AHEAD_DAYS))[1] if rate and rate["daily"] > 0 else None
            row = {"product_code": r["product_code"], "description": r.get("description"), "on_hand": on_hand,
                   "on_order": on_order, "daily": rate["daily"] if rate else 0.0, "trend": rate["trend"] if rate else None,
                   "history_days": rate["days"] if rate else 0,
                   "cover_days": on_hand / rate["daily"] if rate and rate["daily"] > 0 else None,
                   "runs_out": runs_out, "short_before_delivery": False, "at_delivery": None, "order_qty": None,
                   "basis": None, "min_order": r.get("min_order"), "par_min": r.get("par_min"),
                   "par_max": r.get("par_max"), "avg_cost": r.get("avg_cost") or 0}
            if first and rate and rate["daily"] > 0:
                safety = rate["daily"] * safety_days
                at_delivery = walk(first["delivery"])[0]
                row["at_delivery"] = at_delivery
                row["short_before_delivery"] = runs_out is not None and runs_out < first["delivery"]
                # Order now when waiting for the next chance would leave less than the cushion.
                if walk(wait_until)[0] < safety - 1e-9:
                    later = sum(q for when, q, _ in arriving if when and first["delivery"] < when <= cover_until)
                    need = used_between(rate, first["delivery"], cover_until) + safety - at_delivery - later
                    if need > 1e-9:
                        qty = float(math.ceil(need - 1e-9))
                        row["order_qty"] = max(qty, float(r["min_order"])) if r.get("min_order") else qty
                        row["basis"] = "usage"
            if row["order_qty"] is None and not (rate and rate["daily"] > 0) and r.get("recommended"):
                # Nothing to go on but its par levels: as Stock on hand recommends.
                row["order_qty"], row["basis"] = r["recommended"], "par"
            out.append(row)
        out.sort(key=lambda x: (x["order_qty"] is None, not x["short_before_delivery"],
                                x["cover_days"] if x["cover_days"] is not None else 1e9, x["product_code"]))
        to_order = [x for x in out if x["order_qty"]]
        vendors.append({
            "code": code, "name": (supplier_names or {}).get(code) or rows[0].get("supplier_name") or code,
            "mode": mode, "lead_source": lead_source, "lead_days": schedule.get("lead_days"),
            "safety_days": safety_days, "cover_days": schedule.get("cover_days") or DEFAULT_COVER_DAYS,
            "cutoff": first["cutoff"] if first else None, "delivery": first["delivery"] if first else None,
            "next_cutoff": following["cutoff"] if following else None,
            "next_delivery": following["delivery"] if following else None, "cover_until": cover_until,
            "order_today": bool(first and to_order and first["cutoff"].date() == today),
            "rows": out, "to_order": len(to_order),
            "value": sum(x["order_qty"] * x["avg_cost"] for x in to_order)})
    vendors.sort(key=lambda v: (not v["to_order"], v["cutoff"] or dt.datetime.max, v["name"].lower()))
    return vendors


# ---------------------------------------------------------------- from Unleashed's records

def usage_moves(reports, today, history_days=HISTORY_DAYS):
    """What left stock on each day of the `history_days` before `today`, [(date, product code,
    quantity out)]: sold (sales orders completed), used in production, and changed by stock
    adjustments and stock counts (a count that found less is usage nobody recorded; one that
    found more takes it back)."""
    start, end = today - dt.timedelta(days=history_days), today - dt.timedelta(days=1)
    moves = []
    for o in reports._completed_sales(start, end):
        for l in o["lines"]:
            moves.append((o["completed_date"] or o["order_date"], l["product_code"], l["qty"] or 0))
    for a in reports._completed_assemblies(start, end):
        for l in a["lines"]:
            moves.append((a["completed_date"], l["product_code"], l["consumed"] or 0))
    for c in reports.stock_changes(start, end):
        if c.get("date") and c.get("qty_change"):
            moves.append((c["date"], c["product_code"], -c["qty_change"]))
    return moves


def plan_from(reports, schedules, now):
    """plan() from what Unleashed holds now. `schedules`: VendorSchedules.all()."""
    today = now.date()
    stock = reports.stock_on_hand()["rows"]
    placed = reports.purchase_orders(today - dt.timedelta(days=120), today + dt.timedelta(days=1), status="Placed")
    products = reports.products()
    lead = {}
    for p in products:  # the lead time Unleashed holds for a product's supplier, when it has one
        supplier = p.get("Supplier") or {}
        days = supplier.get("LeadTimeDays") if supplier.get("LeadTimeDays") is not None else supplier.get("DeliveryLeadTime")
        if supplier.get("SupplierCode") and days is not None:
            lead[supplier["SupplierCode"]] = max(lead.get(supplier["SupplierCode"], 0), int(days))
    names = {s.get("SupplierCode"): s.get("SupplierName") for s in reports.suppliers()}
    return plan(now, stock, placed, usage_rates(usage_moves(reports, today), today), schedules,
                supplier_names=names, unleashed_lead=lead)
