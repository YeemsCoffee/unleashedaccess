"""Square (square.py): reading the stores' sales, keeping them by day, and the settings page."""
import datetime as dt
import unittest

import square
from test_unleashed import make_app

UTC = dt.timezone.utc
LA = "America/Los_Angeles"


def money(dollars):
    return {"amount": round(dollars * 100), "currency": "USD"}


def line(name, qty, each, variation=None, item=None, discount=0.0):
    return {"name": name, "quantity": str(qty), "variation_name": variation, "catalog_object_id": item,
            "gross_sales_money": money(qty * each), "total_discount_money": money(discount),
            "total_money": money(qty * each - discount)}


def order(number, location, closed, lines=(), returns=()):
    return {"id": f"O{number}", "location_id": location, "state": "COMPLETED", "closed_at": closed, "line_items": list(lines),
            "returns": [{"return_line_items": [dict(l, gross_return_money=l["gross_sales_money"]) for l in returns]}] if returns else []}


CATALOG = [
    {"type": "CATEGORY", "id": "C-HOT", "category_data": {"name": "Hot drinks"}},
    {"type": "CATEGORY", "id": "C-COLD", "category_data": {"name": "Cold drinks"}},
    {"type": "ITEM", "id": "I-LATTE", "item_data": {"name": "Latte", "reporting_category": {"id": "C-HOT"},
                                                    "variations": [{"id": "V-LATTE-12"}, {"id": "V-LATTE-16"}]}},
    {"type": "ITEM", "id": "I-BREW", "item_data": {"name": "Cold brew", "categories": [{"id": "C-COLD"}],
                                                   "variations": [{"id": "V-BREW"}]}},
    {"type": "ITEM", "id": "I-MUG", "item_data": {"name": "Mug", "variations": [{"id": "V-MUG"}]}},
]


class DailySalesTests(unittest.TestCase):
    def test_orders_become_each_locations_own_days(self):
        categories = square.SquareClient(square.MockSquare(catalog=CATALOG, page=2)).categories()
        self.assertEqual(categories, {"V-LATTE-12": "Hot drinks", "V-LATTE-16": "Hot drinks", "V-BREW": "Cold drinks"})
        orders = [
            # 07:30 UTC on the 30th is 11:30 pm on the 29th in Los Angeles.
            order(1, "L1", "2026-11-30T07:30:00Z", [line("Latte", 2, 5.0, "12 oz", "V-LATTE-12"), line("Cold brew", 1, 4.5, "Regular", "V-BREW")]),
            order(2, "L1", "2026-11-30T18:00:00Z", [line("Latte", 1, 5.0, "12 oz", "V-LATTE-12", discount=1.0), line("Tip jar special", 1, 3.0)]),
            order(3, "L2", "2026-11-30T18:00:00Z", [line("Mug", 1, 12.0, None, "V-MUG")]),
            # A refund made on the 30th of a latte sold the day before: off the 30th, and not a sale.
            order(4, "L1", "2026-11-30T19:00:00Z", returns=[line("Latte", 1, 5.0, "12 oz", "V-LATTE-12")]),
        ]
        days = square.daily_sales(orders, {"L1": LA, "L2": LA}, categories)
        late = days[("L1", dt.date(2026, 11, 29))]
        self.assertEqual((late["orders"], late["net"]), (1, 14.5))
        self.assertEqual(late["items"]["V-LATTE-12"], {"name": "Latte (12 oz)", "category": "Hot drinks", "qty": 2.0, "net": 10.0})
        self.assertEqual(late["items"]["V-BREW"]["name"], "Cold brew")  # "Regular" isn't worth saying
        day = days[("L1", dt.date(2026, 11, 30))]
        self.assertEqual((day["orders"], day["net"]), (1, 4.0 + 3.0 - 5.0))
        self.assertEqual((day["items"]["V-LATTE-12"]["qty"], day["items"]["V-LATTE-12"]["net"]), (0.0, -1.0))
        self.assertEqual(day["items"]["name:tip jar special"]["category"], "Other")
        self.assertEqual(days[("L2", dt.date(2026, 11, 30))]["items"]["V-MUG"]["category"], "Other")

    def test_orders_are_read_a_page_at_a_time_ten_locations_at_once(self):
        locations = [{"id": f"L{n}", "name": f"Store {n}", "timezone": LA} for n in range(12)]
        orders = [order(n, f"L{n % 12}", f"2026-11-{20 + n % 5:02d}T20:00:00Z", [line("Latte", 1, 5.0)]) for n in range(30)]
        mock = square.MockSquare(locations, orders, page=4)
        client = square.SquareClient(mock)
        self.assertEqual([l["name"] for l in client.locations()][:3], ["Store 0", "Store 1", "Store 10"])
        start, end = dt.datetime(2026, 11, 20, tzinfo=UTC), dt.datetime(2026, 11, 23, tzinfo=UTC)
        got = [o["id"] for page in client.orders([l["id"] for l in locations], start, end) for o in page]
        self.assertEqual(sorted(got), sorted(o["id"] for o in orders if o["closed_at"] < "2026-11-23"))
        self.assertGreater(sum(1 for c in mock.calls if c[1] == "/v2/orders/search"), 4)  # pages, and two lots of locations

    def test_squares_own_words_for_an_error_and_nothing_else(self):
        self.assertEqual(square._error_detail('{"errors": [{"category": "AUTHENTICATION_ERROR", "code": "UNAUTHORIZED", '
                                              '"detail": "This request could not be authorized."}]}'),
                         "This request could not be authorized.")
        self.assertEqual(square._error_detail("<html>gateway</html>"), "")
        self.assertIsNone(square.client_for({"SQUARE_ACCESS_TOKEN": "  "}))
        self.assertIsInstance(square.client_for({"SQUARE_ACCESS_TOKEN": "x"}).transport, square.HttpTransport)


class SquareSyncTests(unittest.TestCase):
    NOW = dt.datetime(2026, 11, 30, 20, 0, tzinfo=UTC)  # noon in Los Angeles

    def setUp(self):
        # A latte or two an hour at Gardena every day for 60 days; Koreatown only lately.
        orders, n = [], 0
        for back in range(60):
            day = dt.date(2026, 11, 30) - dt.timedelta(days=back)
            for hour in (17, 21) if back else (17,):  # 9 am and 1 pm in Los Angeles; it's noon today
                n += 1
                orders.append(order(n, "L-GARDENA", f"{day.isoformat()}T{hour}:00:00Z", [line("Latte", 2, 5.0, "12 oz", "V-LATTE-12")]))
            if back < 5:
                n += 1
                orders.append(order(n, "L-KTOWN", f"{day.isoformat()}T18:00:00Z", [line("Cold brew", 3, 4.5, None, "V-BREW")]))
        self.mock = square.MockSquare(orders=orders, catalog=CATALOG, page=50)
        self.app = make_app(self, UNLEASHED_MODE="mock", SQUARE_MOCK=self.mock)
        self.sales = self.app.extensions["square"]
        self.client = square.SquareClient(self.mock)

    def test_only_stores_are_read_the_newest_days_first_then_the_history(self):
        # Nothing's a store yet: the locations are listed, no sales are read.
        read = self.sales.sync(self.client, now=self.NOW)
        self.assertEqual((read["locations"], read["days"]), (0, 0))
        self.assertEqual([l["name"] for l in self.sales.locations()], ["Gardena", "Koreatown"])
        self.sales.set_stores({"L-GARDENA": "GDN-POS", "L-KTOWN": ""}, "Owner")
        with self.assertRaises(square.SquareError):
            self.sales.set_stores({"L-GARDENA": "GDN-POS", "L-KTOWN": "GDN-POS"}, "Owner")
        # With no time for the history: the last 3 days, and it says there's more to come.
        read = self.sales.sync(self.client, now=self.NOW, seconds=-1, weeks=6)
        self.assertEqual((read["locations"], read["days"], read["orders"], read["complete"]), (1, 3, 5, False))
        self.assertEqual(self.sales.span("L-GARDENA"), (dt.date(2026, 11, 28), dt.date(2026, 11, 30)))
        self.assertFalse(self.sales.state()["complete"])
        # With time: back 6 weeks, two weeks at a time.
        read = self.sales.sync(self.client, now=self.NOW, weeks=6)
        self.assertTrue(read["complete"])
        self.assertEqual(self.sales.span("L-GARDENA"), (dt.date(2026, 10, 19), dt.date(2026, 11, 30)))
        by_store = self.sales.by_store()
        self.assertEqual(list(by_store), ["GDN-POS"])
        day = by_store["GDN-POS"][dt.date(2026, 11, 10)]
        self.assertEqual((day["orders"], day["net"], day["categories"]), (2, 20.0, {"Hot drinks": 4.0}))
        self.assertEqual(by_store["GDN-POS"][dt.date(2026, 11, 30)]["orders"], 1)  # only the 9 am one so far today
        # Read again, nothing is counted twice; a sale since is taken in.
        self.mock.orders.append(order(999, "L-GARDENA", "2026-11-30T19:30:00Z", [line("Mug", 1, 12.0, None, "V-MUG")]))
        self.sales.sync(self.client, now=self.NOW, weeks=6)
        again = self.sales.by_store()["GDN-POS"]
        self.assertEqual((again[dt.date(2026, 11, 10)]["net"], again[dt.date(2026, 11, 30)]["net"]), (20.0, 22.0))
        self.assertEqual(again[dt.date(2026, 11, 30)]["categories"], {"Hot drinks": 2.0, "Other": 1.0})
        self.assertEqual(self.sales.top_items("L-GARDENA", dt.date(2026, 11, 24), dt.date(2026, 11, 30))[0]["name"], "Latte (12 oz)")
        self.assertEqual(len(self.sales.by_store(dt.date(2026, 11, 29))["GDN-POS"]), 2)

    def test_a_day_without_sales_is_kept_as_read_and_a_failure_is_noted(self):
        self.sales.sync(self.client, now=self.NOW)
        self.sales.set_stores({"L-GARDENA": "", "L-KTOWN": "CATER-01"}, "Owner")
        self.sales.sync(self.client, now=self.NOW, weeks=2)
        days = self.sales.by_store()["CATER-01"]
        self.assertEqual(len(days), 15)  # 2 weeks and today, though it only sold on 5
        self.assertEqual((days[dt.date(2026, 11, 20)]["orders"], days[dt.date(2026, 11, 20)]["net"]), (0, 0.0))
        self.assertEqual(days[dt.date(2026, 11, 29)]["categories"], {"Cold drinks": 3.0})

        class Down:
            def request(self, *a, **k):
                raise square.SquareError("Square refused the access token (SQUARE_ACCESS_TOKEN): it's wrong, expired or revoked.")
        with self.assertRaises(square.SquareError):
            self.sales.sync(square.SquareClient(Down()), now=self.NOW)
        self.assertIn("refused the access token", self.sales.state()["error"])
        self.assertEqual(len(self.sales.by_store()["CATER-01"]), 15)  # what was read before stays
        self.sales.sync(self.client, now=self.NOW, weeks=2)
        self.assertIsNone(self.sales.state()["error"])

    def test_the_settings_page(self):
        import reorder_pages
        c = self.app.test_client()
        self.app.extensions["unleashed"]["store"].set_state("cogs_stores", '["GDN-POS", "CATER-01"]')
        page = c.get("/settings/square").get_data(as_text=True)
        self.assertIn("A made-up Square", page)
        self.assertIn("No locations read yet", page)
        self.assertIn("Read the locations from Square", c.post("/settings/square", data={"action": "locations"},
                                                                follow_redirects=True).get_data(as_text=True))
        refused = c.post("/settings/square", data={"action": "stores", "store-L-GARDENA": "NOT-A-STORE"}, follow_redirects=True)
        self.assertIn("Choose each location&#39;s store from the list", refused.get_data(as_text=True))
        c.post("/settings/square", data={"action": "stores", "store-L-GARDENA": "GDN-POS", "store-L-KTOWN": ""})
        self.assertEqual(list(self.sales.stores()), ["GDN-POS"])
        # After a sync (as after each Unleashed sync), the page shows what's kept.
        read = reorder_pages.sync_square(self.app)
        self.assertEqual(read["locations"], 1)
        self.assertIsNone(reorder_pages.sync_square(self.app))  # just done: not again for 10 minutes
        self.assertIsNotNone(reorder_pages.sync_square(self.app, force=True))
        page = c.get("/settings/square").get_data(as_text=True)
        for text in ("Gardena", "Koreatown", "Not a store", "All 80 weeks", "days"):
            self.assertIn(text, page)
        self.assertIn("Reading Square now", c.post("/settings/square", data={"action": "sync"}, follow_redirects=True).get_data(as_text=True))
        reorder_pages._square_work["thread"].join(60)
        # Without a token it says how to connect, and reads nothing.
        self.app.config["SQUARE_MOCK"] = None
        page = c.get("/settings/square").get_data(as_text=True)
        self.assertIn("SQUARE_ACCESS_TOKEN", page)
        self.assertIn("Square isn&#39;t connected yet", c.post("/settings/square", data={"action": "sync"},
                                                               follow_redirects=True).get_data(as_text=True))
        self.assertIsNone(reorder_pages.sync_square(self.app, force=True))


class SquareInTheForecastTests(unittest.TestCase):
    def test_a_stores_sales_reach_the_forecast(self):
        import reorder_pages
        # (Square's days are the location's own; UTC here, as the made-up Unleashed's are.)
        mock = square.MockSquare(locations=[{"id": "L-GARDENA", "name": "Gardena", "timezone": "UTC"},
                                            {"id": "L-KTOWN", "name": "Koreatown", "timezone": "UTC"}], catalog=CATALOG)
        app = make_app(self, UNLEASHED_MODE="mock", SQUARE_MOCK=mock)
        ext = app.extensions["unleashed"]
        today = ext["today_fn"]()
        for back in range(45):  # some lattes every morning, more on some days than others
            day = today - dt.timedelta(days=back)
            mock.orders.append(order(back, "L-GARDENA", f"{day.isoformat()}T18:00:00Z",
                                     [line("Latte", 20 + (back * 7) % 13, 5.0, "12 oz", "V-LATTE-12")]))
        ext["store"].set_state("cogs_stores", '["GDN-POS"]')
        c = app.test_client()
        before = c.get("/store-orders/forecast").get_data(as_text=True)
        self.assertIn("connect Square", before)
        self.assertNotIn("Sales (Square)", before)
        c.post("/settings/square", data={"action": "locations"})
        c.post("/settings/square", data={"action": "stores", "store-L-GARDENA": "GDN-POS", "store-L-KTOWN": ""})
        self.assertEqual(reorder_pages.sync_square(app, force=True)["locations"], 1)
        # Through the day today's sales are still coming in; once the stores have closed (5 pm,
        # and 45 minutes for the last of them to be read) the day is whole.
        with app.app_context():
            sold = reorder_pages.stores_sales(app, today, dt.datetime.combine(today, dt.time(17, 30)))["GDN-POS"]
            self.assertNotIn(today, sold)
            self.assertEqual(sold[today - dt.timedelta(days=1)]["categories"], {"Hot drinks": 27.0})
            self.assertIn(today, reorder_pages.stores_sales(app, today, dt.datetime.combine(today, dt.time(17, 45)))["GDN-POS"])
        # The models are trained again with them at night, and the page says so.
        app.config["NOW"] = dt.datetime.combine(today, dt.time(22, 10))
        reorder_pages.refresh_forecast(app)
        self.assertEqual(app.extensions["forecast_models"].get()["with_sales"], ["GDN-POS"])
        page = c.get("/store-orders/forecast").get_data(as_text=True)
        self.assertIn("given the sales from Square of 1 store", page)
        self.assertIn("Sales (Square), last 7 days:", page)
        self.assertNotIn("learning the newest orders now", page)


if __name__ == "__main__":
    unittest.main()
