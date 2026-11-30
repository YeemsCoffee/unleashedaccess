"""Sales from Square: what each store's tills sold, each day, for the store forecast.

A store's orders from the warehouse follow what it sells, a few days later. Its sales orders
only show that after the fact; Square shows it the day it happens. So Core reads each store's
Square location and keeps, for each day, what sold: the orders taken, the net sales, and how
many of each item (with its category in Square's catalogue). Only those daily totals are kept,
never a single order, a payment or anything about a customer.

  - **Connecting**: SQUARE_ACCESS_TOKEN (a Square access token with ORDERS_READ, ITEMS_READ and
    MERCHANT_PROFILE_READ). SQUARE_ENVIRONMENT is "production" unless it's "sandbox". Core only
    ever reads from Square.
  - **Which location is which store**: set by an admin under Settings -> Square.
  - **Syncing**: after each Unleashed sync, the last 3 days are read again (late orders and
    refunds) and the history is carried further back, a couple of minutes' worth at a time,
    until it reaches as far as the forecast trains on (78 weeks).

What's read (Square's Orders API): POST /v2/orders/search for COMPLETED orders by when they
closed, GET /v2/locations, GET /v2/catalog/list for the items' categories. A day is the
location's own day (its time zone in Square). A sale is counted on the day its order closed; a
refund on the day it was made, taken off that day's totals. Net sales are after discounts and
before tax and tips.
"""
import datetime as dt
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

from unleashed.store import utc_now

API_VERSION = "2025-01-23"
HOSTS = {"production": "https://connect.squareup.com", "sandbox": "https://connect.squareupsandbox.com"}
PAGE = 500                # orders asked for at a time (Square's most is 1,000)
LOCATIONS_AT_ONCE = 10    # Square's most in one search
RECENT_DAYS = 3           # read again every sync: late orders, refunds
HISTORY_WEEKS = 80        # how far back the history is carried (the forecast trains on 78)
BACKFILL_DAYS = 14        # the history is carried back this many days at a time
OTHER = "Other"


class SquareError(Exception):
    """A problem reaching or reading Square, in words for the page."""


class HttpTransport:
    """Square over HTTPS. `request(method, path, query, body)` gives the parsed JSON."""

    def __init__(self, token, environment="production", timeout=30):
        self.token, self.base, self.timeout = token, HOSTS.get(environment, HOSTS["production"]), timeout

    def request(self, method, path, query=None, body=None):
        url = self.base + path + ("?" + urllib.parse.urlencode(query) if query else "")
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Authorization": f"Bearer {self.token}", "Square-Version": API_VERSION,
                   "Content-Type": "application/json", "Accept": "application/json"}
        for attempt in range(4):
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return json.loads(resp.read().decode() or "{}")
            except urllib.error.HTTPError as e:
                detail = _error_detail(e.read().decode(errors="replace"))
                if e.code in (429, 500, 502, 503, 504) and attempt < 3:
                    time.sleep(min(float(e.headers.get("Retry-After") or 2 ** attempt), 20))
                    continue
                if e.code == 401:
                    raise SquareError("Square refused the access token (SQUARE_ACCESS_TOKEN): it's wrong, expired or "
                                      "revoked." + (f" Square said: {detail}" if detail else "")) from None
                if e.code == 403:
                    raise SquareError("The Square access token isn't allowed to read this. It needs ORDERS_READ, ITEMS_READ "
                                      "and MERCHANT_PROFILE_READ." + (f" Square said: {detail}" if detail else "")) from None
                raise SquareError(f"Square answered {e.code}" + (f": {detail}" if detail else ".")) from None
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                if attempt < 3:
                    time.sleep(2 ** attempt)
                    continue
                raise SquareError(f"Square couldn't be reached: {getattr(e, 'reason', e)}") from None
            except ValueError:
                raise SquareError("Square's answer wasn't readable.") from None
        raise SquareError("Square couldn't be reached.")


def _error_detail(body):
    """Square's own words for an error, without anything that isn't its message."""
    try:
        errors = json.loads(body).get("errors") or []
    except ValueError:
        return ""
    return "; ".join(str(e.get("detail") or e.get("code") or "")[:200] for e in errors[:2]).strip()


def _money(value):
    """A Square money amount ({"amount": cents}) in dollars."""
    return ((value or {}).get("amount") or 0) / 100.0


def _moment(text):
    """A Square timestamp (RFC 3339, UTC) as an aware datetime; None when it isn't one."""
    try:
        return dt.datetime.fromisoformat((text or "").replace("Z", "+00:00"))
    except ValueError:
        return None


class SquareClient:
    """What Core reads from Square."""

    def __init__(self, transport):
        self.transport = transport

    def locations(self):
        """[{"id", "name", "timezone", "active"}], by name."""
        found = self.transport.request("GET", "/v2/locations").get("locations") or []
        return sorted(({"id": l["id"], "name": l.get("name") or l["id"], "timezone": l.get("timezone") or "UTC",
                        "active": (l.get("status") or "ACTIVE") == "ACTIVE"} for l in found if l.get("id")),
                      key=lambda l: l["name"].lower())

    def categories(self):
        """{an item variation's id: the name of its item's category in the catalogue} (its
        reporting category when it has one). Items in none aren't in it."""
        names, item_category, variation_item, cursor = {}, {}, {}, None
        while True:
            query = {"types": "ITEM,CATEGORY", **({"cursor": cursor} if cursor else {})}
            page = self.transport.request("GET", "/v2/catalog/list", query=query)
            for o in page.get("objects") or []:
                if o.get("type") == "CATEGORY":
                    names[o["id"]] = (o.get("category_data") or {}).get("name") or ""
                elif o.get("type") == "ITEM":
                    data = o.get("item_data") or {}
                    category = (data.get("reporting_category") or {}).get("id") or data.get("category_id") or \
                        next((c.get("id") for c in data.get("categories") or [] if c.get("id")), None)
                    if category:
                        item_category[o["id"]] = category
                    for v in data.get("variations") or []:
                        variation_item[v.get("id")] = o["id"]
            cursor = page.get("cursor")
            if not cursor:
                break
        return {variation: names[item_category[item]] for variation, item in variation_item.items()
                if item in item_category and names.get(item_category[item])}

    def orders(self, location_ids, start, end):
        """Every COMPLETED order of these locations closed from `start` up to `end` (aware
        datetimes), a page at a time: yields lists of Square's orders, oldest first."""
        for at in range(0, len(location_ids), LOCATIONS_AT_ONCE):
            cursor = None
            while True:
                body = {"location_ids": location_ids[at:at + LOCATIONS_AT_ONCE], "limit": PAGE,
                        "query": {"filter": {"state_filter": {"states": ["COMPLETED"]},
                                             "date_time_filter": {"closed_at": {"start_at": _stamp(start), "end_at": _stamp(end)}}},
                                  "sort": {"sort_field": "CLOSED_AT", "sort_order": "ASC"}}}
                if cursor:
                    body["cursor"] = cursor
                page = self.transport.request("POST", "/v2/orders/search", body=body)
                yield page.get("orders") or []
                cursor = page.get("cursor")
                if not cursor:
                    break


def _stamp(moment):
    return moment.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def daily_sales(orders, timezones, categories=None):
    """Square's orders as each location's days: {(location id, day): {"orders": how many sales,
    "net": net sales, "items": {item key: {"name", "category", "qty", "net"}}}}.

    A sale's lines count on the day its order closed (the location's own day); a refund's on the
    day it was made, taken off. An item's key is its variation's id in the catalogue, or its
    name for one typed in at the till. `timezones`: {location id: time zone name}. `categories`:
    SquareClient.categories()."""
    categories = categories or {}
    days = {}
    for o in orders:
        at = _moment(o.get("closed_at") or o.get("created_at"))
        location = o.get("location_id")
        if at is None or not location:
            continue
        try:
            zone = ZoneInfo(timezones.get(location) or "UTC")
        except (KeyError, ValueError):
            zone = dt.timezone.utc
        day = days.setdefault((location, at.astimezone(zone).date()), {"orders": 0, "net": 0.0, "items": {}})
        sold = o.get("line_items") or []
        if sold:
            day["orders"] += 1
        lines = [(l, 1) for l in sold] + [(l, -1) for r in o.get("returns") or [] for l in r.get("return_line_items") or []]
        for line, sign in lines:
            try:
                qty = float(line.get("quantity") or 0)
            except ValueError:
                continue
            gross = line.get("gross_sales_money") if sign > 0 else line.get("gross_return_money")
            net = _money(gross) - _money(line.get("total_discount_money"))
            name = (line.get("name") or "Custom amount").strip()
            if line.get("variation_name") and line["variation_name"].strip().lower() not in ("regular", name.lower(), ""):
                name = f"{name} ({line['variation_name'].strip()})"
            key = line.get("catalog_object_id") or f"name:{name.lower()}"
            item = day["items"].setdefault(key, {"name": name[:200], "category": categories.get(line.get("catalog_object_id")) or OTHER,
                                                 "qty": 0.0, "net": 0.0})
            item["qty"] += sign * qty
            item["net"] += sign * net
            day["net"] += sign * net
    return days


# ---------------------------------------------------------------- kept in Core

class SquareSales:
    """Each store's daily sales from Square, and which Square location is which store."""

    def __init__(self, db):
        self.db = db

    # ------------------------------------------------------------ locations

    def locations(self):
        """[{"location_id", "name", "timezone", "active", "store_code" (None: not a store),
        "first", "last" (the days of sales kept), "days"}], by name."""
        spans = {r["location_id"]: r for r in self.db.query(
            "SELECT location_id, MIN(day) AS first, MAX(day) AS last, COUNT(*) AS days FROM square_days GROUP BY location_id")}
        return [dict(r, active=bool(r["active"]), first=(spans.get(r["location_id"]) or {}).get("first"),
                     last=(spans.get(r["location_id"]) or {}).get("last"), days=(spans.get(r["location_id"]) or {}).get("days") or 0)
                for r in self.db.query("SELECT * FROM square_locations ORDER BY LOWER(name)")]

    def save_locations(self, found):
        """Take Square's list of locations (SquareClient.locations()), keeping each one's store."""
        known = {r["location_id"] for r in self.db.query("SELECT location_id FROM square_locations")}
        with self.db.connect() as conn:
            for l in found:
                if l["id"] in known:
                    conn.execute("UPDATE square_locations SET name = ?, timezone = ?, active = ? WHERE location_id = ?",
                                 (l["name"], l["timezone"], 1 if l["active"] else 0, l["id"]))
                else:
                    conn.execute("INSERT INTO square_locations (location_id, name, timezone, active, updated_at)"
                                 " VALUES (?, ?, ?, ?, ?)", (l["id"], l["name"], l["timezone"], 1 if l["active"] else 0, utc_now()))

    def set_stores(self, chosen, by):
        """Say which store each location is: {location id: store code, or "" for none}. One
        location for a store."""
        used = [code for code in chosen.values() if code]
        if len(used) != len(set(used)):
            raise SquareError("Two Square locations can't be the same store.")
        with self.db.connect() as conn:
            for location, code in chosen.items():
                conn.execute("UPDATE square_locations SET store_code = ?, updated_by = ?, updated_at = ? WHERE location_id = ?",
                             (code or None, by, utc_now(), location))

    def stores(self):
        """{store code: {"location_id", "name", "timezone"}} for the locations that are stores."""
        return {r["store_code"]: r for r in self.db.query(
            "SELECT * FROM square_locations WHERE store_code IS NOT NULL AND store_code <> ''")}

    # ------------------------------------------------------------ sales

    def save_days(self, location, first, last, days):
        """Replace a location's days from `first` to `last` with `days` {day: daily_sales()'s for
        it}; a day in the range with no sales is kept as one with none (it's been read)."""
        with self.db.connect() as conn:
            conn.execute("DELETE FROM square_sales WHERE location_id = ? AND day >= ? AND day <= ?",
                         (location, first.isoformat(), last.isoformat()))
            conn.execute("DELETE FROM square_days WHERE location_id = ? AND day >= ? AND day <= ?",
                         (location, first.isoformat(), last.isoformat()))
            for n in range((last - first).days + 1):
                day = first + dt.timedelta(days=n)
                found = days.get(day) or {"orders": 0, "net": 0.0, "items": {}}
                conn.execute("INSERT INTO square_days (location_id, day, orders, net, synced_at) VALUES (?, ?, ?, ?, ?)",
                             (location, day.isoformat(), found["orders"], round(found["net"], 2), utc_now()))
                for key, item in found["items"].items():
                    if abs(item["qty"]) > 1e-9 or abs(item["net"]) > 0.005:
                        conn.execute("INSERT INTO square_sales (location_id, day, item_key, name, category, qty, net)"
                                     " VALUES (?, ?, ?, ?, ?, ?, ?)",
                                     (location, day.isoformat(), key[:200], item["name"], item["category"][:100],
                                      round(item["qty"], 3), round(item["net"], 2)))

    def span(self, location):
        """(the first day kept, the last) for a location, or (None, None)."""
        rows = self.db.query("SELECT MIN(day) AS first, MAX(day) AS last FROM square_days WHERE location_id = ?", (location,))
        if not rows or not rows[0]["first"]:
            return None, None
        return dt.date.fromisoformat(rows[0]["first"]), dt.date.fromisoformat(rows[0]["last"])

    def by_store(self, start=None):
        """{store code: {day: {"orders", "net", "categories": {category: quantity sold}}}} from
        `start` on (everything when left out): what the forecast reads."""
        stores = {r["location_id"]: code for code, r in self.stores().items()}
        if not stores:
            return {}
        since = (start.isoformat(),) if start else ()
        where = " WHERE day >= ?" if start else ""
        found = {}
        for r in self.db.query("SELECT location_id, day, orders, net FROM square_days" + where, since):
            if r["location_id"] in stores:
                found.setdefault(stores[r["location_id"]], {})[dt.date.fromisoformat(r["day"])] = {
                    "orders": r["orders"], "net": r["net"], "categories": {}}
        for r in self.db.query("SELECT location_id, day, category, SUM(qty) AS qty FROM square_sales" + where
                               + " GROUP BY location_id, day, category", since):
            day = found.get(stores.get(r["location_id"]), {}).get(dt.date.fromisoformat(r["day"]))
            if day is not None:
                day["categories"][r["category"]] = r["qty"]
        return found

    def top_items(self, location, start, end, count=8):
        """A location's best sellers from `start` to `end`: [{"name", "category", "qty", "net"}]."""
        return self.db.query("SELECT name, category, SUM(qty) AS qty, SUM(net) AS net FROM square_sales WHERE location_id = ?"
                             " AND day >= ? AND day <= ? GROUP BY name, category ORDER BY SUM(net) DESC LIMIT ?",
                             (location, start.isoformat(), end.isoformat(), count))

    # ------------------------------------------------------------ syncing

    def state(self):
        rows = self.db.query("SELECT value FROM app_settings WHERE key = 'square_sync'")
        try:
            return json.loads(rows[0]["value"]) if rows else {}
        except ValueError:
            return {}

    def _note(self, **facts):
        state = {**self.state(), **facts}
        with self.db.connect() as conn:
            conn.execute("DELETE FROM app_settings WHERE key = 'square_sync'")
            conn.execute("INSERT INTO app_settings (key, value) VALUES ('square_sync', ?)", (json.dumps(state),))

    def sync(self, client, now=None, seconds=120, weeks=HISTORY_WEEKS):
        """Read Square: the locations, then for each one that's a store its last RECENT_DAYS days
        again, then its history further back, BACKFILL_DAYS at a time, until `weeks` back or
        `seconds` are up (the rest next time). `now`: an aware datetime (for tests).
        {"locations", "days": location-days read, "orders", "complete": every store's history
        reaches all the way back}. SquareError when Square can't be read; what was read before
        it stays."""
        started, now = time.monotonic(), now or dt.datetime.now(dt.timezone.utc)
        read = {"locations": 0, "days": 0, "orders": 0, "complete": True}
        try:
            self.save_locations(client.locations())
            stores = self.stores()
            read["locations"] = len(stores)
            if stores:
                categories = client.categories()

                def take(location, zone, first, last):
                    start = dt.datetime.combine(first, dt.time.min, zone)
                    end = dt.datetime.combine(last + dt.timedelta(days=1), dt.time.min, zone)
                    orders = [o for page in client.orders([location["location_id"]], start, end) for o in page]
                    days = daily_sales(orders, {location["location_id"]: location["timezone"]}, categories)
                    self.save_days(location["location_id"], first, last,
                                   {day: found for (_, day), found in days.items() if first <= day <= last})
                    read["days"] += (last - first).days + 1
                    read["orders"] += len(orders)

                zones, spans = {}, {}
                for code, location in stores.items():
                    try:
                        zones[code] = ZoneInfo(location["timezone"] or "UTC")
                    except (KeyError, ValueError):
                        zones[code] = dt.timezone.utc
                    today = now.astimezone(zones[code]).date()
                    first, last = self.span(location["location_id"])
                    # The newest days: again, and any missed since the last sync.
                    recent = today - dt.timedelta(days=RECENT_DAYS - 1)
                    take(location, zones[code], min(recent, last + dt.timedelta(days=1)) if last else recent, today)
                    spans[code] = (first or recent, today - dt.timedelta(weeks=weeks))
                # Then the history, the store that reaches least far back first.
                while True:
                    behind = [(spans[code][0], code) for code in stores if spans[code][0] > spans[code][1]]
                    if not behind:
                        break
                    if time.monotonic() - started > seconds:
                        read["complete"] = False
                        break
                    reached, code = max(behind)
                    first = max(reached - dt.timedelta(days=BACKFILL_DAYS), spans[code][1])
                    take(stores[code], zones[code], first, reached - dt.timedelta(days=1))
                    spans[code] = (first, spans[code][1])
        except SquareError as e:
            self._note(error=str(e), failed_at=utc_now())
            raise
        self._note(error=None, synced_at=utc_now(), complete=read["complete"], last=read)
        return read


def client_for(config):
    """The Square client these settings give, or None when Square isn't set up. SQUARE_MOCK (for
    tests and trying it out): a made-up Square."""
    if config.get("SQUARE_MOCK"):
        return SquareClient(config["SQUARE_MOCK"] if hasattr(config["SQUARE_MOCK"], "request") else MockSquare())
    token = (config.get("SQUARE_ACCESS_TOKEN") or "").strip()
    if not token:
        return None
    return SquareClient(HttpTransport(token, (config.get("SQUARE_ENVIRONMENT") or "production").strip().lower()))


# ---------------------------------------------------------------- a made-up Square, for tests

class MockSquare:
    """Square's API as Core uses it, with made-up data: `locations` [{"id", "name",
    "timezone"}], `orders` (Square order dicts), `catalog` (catalogue objects). The same pages,
    cursors and filters as the real one, so the client and the sync are tried for real."""

    def __init__(self, locations=None, orders=None, catalog=None, page=None):
        self.locations = locations if locations is not None else [
            {"id": "L-GARDENA", "name": "Gardena", "timezone": "America/Los_Angeles", "status": "ACTIVE"},
            {"id": "L-KTOWN", "name": "Koreatown", "timezone": "America/Los_Angeles", "status": "ACTIVE"}]
        self.orders = orders if orders is not None else []
        self.catalog = catalog if catalog is not None else []
        self.page = page
        self.calls = []

    def request(self, method, path, query=None, body=None):
        self.calls.append((method, path))
        if (method, path) == ("GET", "/v2/locations"):
            return {"locations": self.locations}
        if (method, path) == ("GET", "/v2/catalog/list"):
            at = int((query or {}).get("cursor") or 0)
            size = self.page or 100
            page = self.catalog[at:at + size]
            return {"objects": page, **({"cursor": str(at + size)} if at + size < len(self.catalog) else {})}
        if (method, path) == ("POST", "/v2/orders/search"):
            wanted = set(body.get("location_ids") or [])
            if not wanted or len(wanted) > LOCATIONS_AT_ONCE:
                raise SquareError("Square answered 400: location_ids must have 1 to 10 locations.")
            span = body["query"]["filter"]["date_time_filter"]["closed_at"]
            start, end = _moment(span["start_at"]), _moment(span["end_at"])
            states = set(body["query"]["filter"]["state_filter"]["states"])
            found = sorted((o for o in self.orders if o["location_id"] in wanted and o.get("state", "COMPLETED") in states
                            and start <= _moment(o["closed_at"]) < end), key=lambda o: o["closed_at"])
            at = int(body.get("cursor") or 0)
            size = min(self.page or body.get("limit") or PAGE, body.get("limit") or PAGE)
            return {"orders": found[at:at + size], **({"cursor": str(at + size)} if at + size < len(found) else {})}
        raise SquareError(f"Square answered 404: {method} {path}")
