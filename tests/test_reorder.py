"""The reorder plan (reorder.py) and the store forecast (forecast.py): the working, without the app."""
import datetime as dt
import unittest

import forecast
import reorder

MON = dt.date(2026, 11, 30)  # a Monday


def day(n):
    return MON + dt.timedelta(days=n)


class OrderSlotTests(unittest.TestCase):
    RULES = {"rules": [{"order_day": 0, "order_time": "14:00", "deliver_day": 2, "extra_weeks": 0},
                       {"order_day": 3, "order_time": "14:00", "deliver_day": 5, "extra_weeks": 0}]}

    def test_the_next_chances_to_order_and_when_each_arrives(self):
        slots = reorder.order_slots(self.RULES, dt.datetime(2026, 11, 30, 9, 0))
        self.assertEqual([(s["cutoff"], s["delivery"]) for s in slots],
                         [(dt.datetime(2026, 11, 30, 14, 0), day(2)), (dt.datetime(2026, 12, 3, 14, 0), day(5)),
                          (dt.datetime(2026, 12, 7, 14, 0), day(9))])
        # After Monday's cutoff, Thursday's is the next.
        late = reorder.order_slots(self.RULES, dt.datetime(2026, 11, 30, 14, 1))
        self.assertEqual(late[0]["cutoff"], dt.datetime(2026, 12, 3, 14, 0))

    def test_the_same_weekday_is_a_week_later_and_extra_weeks_add(self):
        rule = {"order_day": 0, "order_time": "10:00", "deliver_day": 0, "extra_weeks": 0}
        self.assertEqual(reorder.delivery_for(rule, MON), day(7))
        self.assertEqual(reorder.delivery_for(dict(rule, deliver_day=4, extra_weeks=1), MON), day(11))

    def test_a_vendor_that_ships_any_day_and_one_with_nothing_set(self):
        slots = reorder.order_slots({"rules": [], "lead_days": 3}, dt.datetime(2026, 11, 30, 9, 0))
        self.assertEqual([s["delivery"] for s in slots], [day(3), day(4), day(5)])
        self.assertEqual(reorder.order_slots({"rules": [], "lead_days": None}, dt.datetime(2026, 11, 30, 9, 0)), [])


class UsageTests(unittest.TestCase):
    def test_usage_by_weekday_with_recent_weeks_counting_for_more(self):
        # 8 weeks: 4 a day on weekdays, none at weekends; then the last 4 weeks at 8 a day.
        moves = [(MON - dt.timedelta(days=n), "MILK", 8 if n <= 28 else 4)
                 for n in range(1, 57) if (MON - dt.timedelta(days=n)).weekday() < 5]
        rate = reorder.usage_rates(moves, MON)["MILK"]
        self.assertEqual(rate["by_weekday"][5:], [0.0, 0.0])
        self.assertAlmostEqual(rate["by_weekday"][0], 0.65 * 8 + 0.35 * 4)
        self.assertAlmostEqual(rate["trend"], 1.0)  # twice what it was
        self.assertAlmostEqual(reorder.used_between(rate, MON, day(7)), 5 * 6.6)
        self.assertEqual(reorder.used_between(rate, day(5), day(7)), 0.0)  # a weekend

    def test_a_product_first_used_lately_is_averaged_from_then(self):
        moves = [(MON - dt.timedelta(days=n), "NEW", 2) for n in range(1, 8)]
        rate = reorder.usage_rates(moves, MON)["NEW"]
        self.assertAlmostEqual(rate["daily"], 2.0)
        self.assertEqual(rate["days"], 7)
        self.assertNotIn("GONE", reorder.usage_rates([(MON - dt.timedelta(days=80), "GONE", 5)], MON))


class PlanTests(unittest.TestCase):
    SCHEDULES = {"DAIRY": {**OrderSlotTests.RULES, "lead_days": None, "safety_days": 1, "cover_days": None}}

    def _rate(self, daily):
        return {"daily": daily, "by_weekday": [daily] * 7, "days": 56, "total": daily * 56, "trend": None}

    def _row(self, code, qty, **more):
        return {"product_code": code, "description": code, "qty": qty, "supplier_code": "DAIRY", "supplier_name": "Dairy",
                "avg_cost": 2.0, "min_order": None, "par_min": None, "par_max": None, "recommended": None, **more}

    def _plan(self, rows, rates, orders=(), now=dt.datetime(2026, 11, 30, 9, 0), schedules=None, **more):
        return reorder.plan(now, rows, list(orders), rates, self.SCHEDULES if schedules is None else schedules, **more)

    def test_an_order_lasts_from_its_delivery_to_the_next_with_the_cushion(self):
        # 10 a day, 25 on hand. Ordered Monday, here Wednesday (5 left); the next delivery is
        # Saturday: 3 days (30) + a day's cushion (10) - the 5 left = 35.
        (vendor,) = self._plan([self._row("MILK", 25)], {"MILK": self._rate(10)})
        (row,) = vendor["rows"]
        self.assertEqual((vendor["delivery"], vendor["next_delivery"], vendor["cover_until"]), (day(2), day(5), day(5)))
        self.assertTrue(vendor["order_today"])
        self.assertEqual((row["at_delivery"], row["order_qty"], row["basis"]), (5.0, 35.0, "usage"))
        self.assertFalse(row["short_before_delivery"])
        self.assertEqual(vendor["value"], 70.0)

    def test_nothing_is_ordered_while_it_lasts_past_the_next_delivery(self):
        # 70 on hand lasts to Saturday (20 left, over the cushion of 10): Thursday's order will do.
        (vendor,) = self._plan([self._row("MILK", 70)], {"MILK": self._rate(10)})
        self.assertIsNone(vendor["rows"][0]["order_qty"])
        self.assertEqual((vendor["to_order"], vendor["order_today"]), (0, False))
        # 55 leaves 5 on Saturday, under the cushion: it's ordered now, to have 10 left then.
        (vendor,) = self._plan([self._row("MILK", 55)], {"MILK": self._rate(10)})
        self.assertEqual(vendor["rows"][0]["order_qty"], 5.0)

    def test_what_is_on_order_counts_and_an_empty_shelf_is_not_owed(self):
        coming = [{"number": "PO-1", "required_date": day(1), "lines": [{"product_code": "MILK", "qty": 40, "received_qty": 10}]}]
        (vendor,) = self._plan([self._row("MILK", 25)], {"MILK": self._rate(10)}, coming)
        row = vendor["rows"][0]
        self.assertEqual((row["on_order"], row["at_delivery"], row["order_qty"]), (30.0, 35.0, 5.0))
        # 5 on hand runs out tomorrow, before Wednesday's delivery; the order isn't bigger for it.
        (vendor,) = self._plan([self._row("MILK", 5)], {"MILK": self._rate(10)})
        row = vendor["rows"][0]
        self.assertTrue(row["short_before_delivery"])
        self.assertEqual((row["runs_out"], row["at_delivery"], row["order_qty"]), (MON, 0.0, 40.0))

    def test_the_fewest_the_vendor_sells_and_whole_units(self):
        (vendor,) = self._plan([self._row("MILK", 25, min_order=48), self._row("CREAM", 3.4)],
                               {"MILK": self._rate(10), "CREAM": self._rate(1.5)})
        by_code = {r["product_code"]: r for r in vendor["rows"]}
        self.assertEqual(by_code["MILK"]["order_qty"], 48.0)
        # Cream: 0.4 left Wednesday; 4.5 + 1.5 - 0.4 = 5.6, so 6.
        self.assertEqual(by_code["CREAM"]["order_qty"], 6.0)

    def test_a_vendor_that_ships_any_day_is_ordered_when_waiting_would_cut_into_the_cushion(self):
        schedules = {"DAIRY": {"rules": [], "lead_days": 2, "safety_days": 1, "cover_days": 7}}
        # 45 on hand: ordered tomorrow it's here Thursday with 15 left, over the cushion.
        (vendor,) = self._plan([self._row("MILK", 45)], {"MILK": self._rate(10)}, schedules=schedules)
        self.assertEqual((vendor["mode"], vendor["rows"][0]["order_qty"]), ("lead", None))
        # 35: tomorrow's would arrive with 5 left. Ordered today (here Wednesday with 15), for 7 days.
        (vendor,) = self._plan([self._row("MILK", 35)], {"MILK": self._rate(10)}, schedules=schedules)
        self.assertEqual(vendor["rows"][0]["order_qty"], 70 + 10 - 15)

    def test_without_a_schedule_or_usage_par_levels_are_what_there_is(self):
        rows = [self._row("CUPS", 2, recommended=6.0), self._row("MADE", 1, made=True)]
        (vendor,) = self._plan(rows, {}, schedules={})
        self.assertEqual((vendor["mode"], vendor["lead_source"], vendor["cutoff"]), ("none", None, None))
        self.assertEqual([(r["product_code"], r["order_qty"], r["basis"]) for r in vendor["rows"]], [("CUPS", 6.0, "par")])
        # The lead time Unleashed holds is used until a schedule is set here.
        (vendor,) = self._plan(rows, {}, schedules={}, unleashed_lead={"DAIRY": 4})
        self.assertEqual((vendor["mode"], vendor["lead_source"], vendor["delivery"]), ("lead", "unleashed", day(4)))


class ForecastTests(unittest.TestCase):
    def _orders(self, rows):
        """[(date, {code: qty})] as the store's orders."""
        return [{"date": d, "numbers": [f"SO-{i}"], "lines": dict(lines), "names": {c: c.title() for c in lines}}
                for i, (d, lines) in enumerate(rows)]

    def _weekly(self, weeks=10):
        """A store that orders Mondays (milk 10, syrup every third order) and Thursdays (milk 6)."""
        rows = []
        for w in range(weeks, 0, -1):
            monday = MON - dt.timedelta(weeks=w)
            rows.append((monday, {"MILK": 10, **({"SYRUP": 6} if w % 3 == 0 else {})}))
            rows.append((monday + dt.timedelta(days=3), {"MILK": 6}))
        return self._orders(rows)

    def test_only_completed_orders_are_learned_from_and_the_same_days_are_one(self):
        so = lambda n, d, status, lines: {"number": n, "order_date": d, "status": status,  # noqa: E731
                                          "lines": [{"product_code": c, "qty": q, "description": c} for c, q in lines]}
        sales = [so("SO-2", day(1), "Completed", [("MILK", 4)]), so("SO-1", day(0), "Completed", [("MILK", 5)]),
                 so("SO-3", day(1), "Completed", [("MILK", 1), ("CREAM", 2)]),
                 so("SO-4", day(2), "Deleted", [("MILK", 9)]), so("SO-5", day(3), "Completed", []),
                 # Still being put together: it may yet be changed, so it isn't learned from.
                 so("SO-6", day(4), "Parked", [("MILK", 7)]), so("SO-7", day(4), "Placed", [("CREAM", 1)])]
        found = forecast.store_orders(sales)
        self.assertEqual([(o["date"], o["lines"]) for o in found], [(day(0), {"MILK": 5}), (day(1), {"MILK": 5, "CREAM": 2})])
        self.assertEqual([(o["number"], o["status"]) for o in forecast.open_orders(sales)], [("SO-6", "Parked"), ("SO-7", "Placed")])
        whole = forecast.store_forecast(sales, day(4))
        self.assertEqual((whole["orders"], [o["number"] for o in whole["open"]], whole["ordered_today"]), (2, ["SO-6", "SO-7"], None))
        # Once it's completed, it counts.
        sales[5]["status"] = "Completed"
        self.assertEqual(forecast.store_orders(sales)[-1]["lines"], {"MILK": 7})

    def test_when_a_store_orders_and_when_the_next_is_expected(self):
        orders = self._weekly()
        when = forecast.cadence(orders)
        self.assertEqual(when["usual_days"], [0, 3])
        self.assertEqual(when["gap"], 3.5)
        # Its last order was Thursday; the next is Monday.
        self.assertEqual(forecast.next_order_date(orders, MON - dt.timedelta(days=2)), (MON, False))
        # Still none by Wednesday the week after: expected now (its next usual day), and late.
        self.assertEqual(forecast.next_order_date(orders, day(9)), (day(10), True))
        # A store that orders every other Tuesday.
        fortnightly = self._orders([(day(1) - dt.timedelta(weeks=2 * n), {"MILK": 5}) for n in range(6, 0, -1)])
        self.assertEqual(forecast.next_order_date(fortnightly, MON - dt.timedelta(days=6)), (day(1), False))

    def test_what_is_expected_depends_on_the_day_and_on_what_is_due(self):
        orders = self._weekly()
        monday = {r["product_code"]: r for r in forecast.predict(orders, MON)}
        thursday = {r["product_code"]: r for r in forecast.predict(orders, day(3))}
        self.assertEqual((monday["MILK"]["qty"], thursday["MILK"]["qty"]), (10, 6))
        # Syrup comes every third Monday (every 6 orders); the last was 3 weeks ago, so it's due.
        self.assertEqual((monday["SYRUP"]["qty"], round(monday["SYRUP"]["every"])), (6, 6))
        # A week earlier it wasn't yet.
        earlier = {r["product_code"]: r for r in forecast.predict(orders[:-2], MON - dt.timedelta(weeks=1))}
        self.assertEqual(earlier["SYRUP"]["qty"], 0)
        self.assertEqual(forecast.predict(orders[:3], MON), [])  # too little to go on

    def test_recent_orders_count_for_more_and_one_off_products_are_not_expected(self):
        rows = [(MON - dt.timedelta(weeks=w), {"MILK": 10 if w > 3 else 20}) for w in range(10, 0, -1)]
        rows[4][1]["CAKE"] = 3  # once, weeks ago
        got = {r["product_code"]: r for r in forecast.predict(self._orders(rows), MON)}
        self.assertTrue(15 <= got["MILK"]["qty"] <= 19)
        self.assertEqual((got["CAKE"]["qty"], got["CAKE"]["every"]), (0, None))

    def test_the_score_is_how_much_of_the_order_matched(self):
        guess = [{"product_code": "MILK", "qty": 10}, {"product_code": "SYRUP", "qty": 2}, {"product_code": "CAKE", "qty": 0}]
        self.assertEqual(forecast.score(guess, {"MILK": 10, "SYRUP": 2}), 1.0)
        self.assertAlmostEqual(forecast.score(guess, {"MILK": 8, "CREAM": 2}), 8 / 14)  # 2 over, syrup wrong, cream missed
        self.assertEqual(forecast.score([], {}), 1.0)

    def test_the_whole_forecast_with_its_check_against_the_last_orders(self):
        sales = [{"number": o["numbers"][0], "order_date": o["date"], "status": "Completed",
                  "lines": [{"product_code": c, "qty": q, "description": c.title()} for c, q in o["lines"].items()]}
                 for o in self._weekly(12)]
        found = forecast.store_forecast(sales, MON)
        self.assertEqual((found["orders"], found["enough"], found["next_date"], found["late"]), (24, True, MON, False))
        self.assertEqual({l["product_code"]: l["qty"] for l in found["lines"]}, {"MILK": 10, "SYRUP": 6})
        self.assertEqual(len(found["checked"]), forecast.CHECKED_ORDERS)
        self.assertGreater(found["accuracy"], 0.95)  # a store this regular is read right
        self.assertEqual(found["checked"][0]["date"], MON - dt.timedelta(days=4))
        few = forecast.store_forecast(sales[:2], MON)
        self.assertEqual((few["enough"], few["lines"], few["next_date"]), (False, [], None))


try:
    import numpy  # noqa: F401
    import forecast_ml
except ImportError:  # the trained model is optional
    forecast_ml = None


@unittest.skipIf(forecast_ml is None, "numpy isn't installed")
class TrainedForecastTests(unittest.TestCase):
    """The trained model beside the rules: it has to learn what the rules have no place for."""

    def _stores(self, orders=110):
        """Two stores whose orders depend on the gap since the last one, which the rules don't
        look at: milk is 3 for each day since the last order, and cake is only ordered after a
        week or more."""
        import random
        stores = {}
        for name, seed in (("A", 7), ("B", 11)):
            rng, day, found = random.Random(seed), MON - dt.timedelta(days=500), []
            for i in range(orders):
                gap = rng.choice([2, 2, 3, 3, 7, 8])
                day += dt.timedelta(days=gap)
                lines = {"MILK": 3 * gap, "CUPS": 5}
                if gap >= 7:
                    lines["CAKE"] = 2
                found.append({"date": day, "numbers": [f"{name}-{i}"], "lines": lines, "names": {c: c.title() for c in lines}})
            stores[name] = found
        return stores

    def test_it_learns_what_the_gap_since_the_last_order_means(self):
        stores = self._stores()
        whole = forecast_ml.train(stores)
        found = whole["simple"]
        self.assertGreater(whole["rows"], 500)
        # Too little here for the boosted kind, which says so; the simple one carries on.
        self.assertIsNone(whole["boosted"]["model"])
        self.assertIn("Still gathering", whole["boosted"]["problem"])
        for name, orders in stores.items():
            rules = forecast.checked(orders)
            by_rules = sum(c["score"] for c in rules) / len(rules)
            self.assertEqual(len(found["checked"][name]), forecast.CHECKED_ORDERS)
            self.assertGreater(found["accuracy"][name], 0.85)
            self.assertGreater(found["accuracy"][name], by_rules + 0.1)
        # Asked about an order a week after the last: cake, and a week's milk. Two days after: neither.
        last = stores["A"][-1]["date"]
        chain = forecast_ml.chain_index(stores)
        week = {a["product_code"]: a for a in forecast_ml.answer(
            found["model"], forecast_ml.product_rows(stores["A"], last + dt.timedelta(days=7), chain, "A"), "A")}
        soon = {a["product_code"]: a for a in forecast_ml.answer(
            found["model"], forecast_ml.product_rows(stores["A"], last + dt.timedelta(days=2), chain, "A"), "A")}
        self.assertEqual((week["CAKE"]["qty"], soon["CAKE"]["qty"]), (2.0, 0.0))
        self.assertGreater(week["CAKE"]["chance"], 0.8)
        self.assertLess(soon["CAKE"]["chance"], 0.2)
        self.assertTrue(18 <= week["MILK"]["qty"] <= 24 and 5 <= soon["MILK"]["qty"] <= 8, (week["MILK"], soon["MILK"]))
        self.assertEqual((week["CUPS"]["qty"], soon["CUPS"]["qty"]), (5.0, 5.0))
        self.assertIn("a long gap since the store's last order", [l["label"] for l in found["learned"]])

    def test_each_check_is_trained_only_on_orders_before_it(self):
        stores = self._stores(60)
        rows = forecast_ml.training_rows(stores)
        seen = []

        def watched(given):
            seen.append(max(r["date"] for r in given))
            return forecast_ml.fit(given)

        # A batch for every day: each day's model has seen nothing from that day on.
        past = forecast_ml.checked(rows, stores, count=3, fitter=watched, refits=100)
        days = sorted({c["date"] for found in past.values() for c in found})
        self.assertEqual(len(days), len(seen))
        for newest, day in zip(sorted(seen), days):
            self.assertLess(newest, day)
        # In 2 batches: 2 models, the first trained on nothing from any of the days checked.
        del seen[:]
        again = forecast_ml.checked(rows, stores, count=3, fitter=watched, refits=2)
        self.assertEqual(len(seen), 2)
        self.assertLess(min(seen), days[0])
        self.assertLess(max(seen), days[len(days) // 2 + len(days) % 2])
        self.assertEqual(sorted({c["date"] for found in again.values() for c in found}), days)

    def test_what_the_other_stores_show_as_of_a_day(self):
        order = lambda day, **lines: {"date": day, "numbers": ["x"], "lines": lines, "names": {}}  # noqa: E731
        stores = {"A": [order(MON - dt.timedelta(days=70), MILK=4), order(MON - dt.timedelta(days=40), MILK=4, CAKE=2),
                        order(MON - dt.timedelta(days=10), MILK=12), order(MON, MILK=99)],
                  "B": [order(MON - dt.timedelta(days=5), MILK=6, CUPS=1)],
                  "ME": [order(MON - dt.timedelta(days=3), MILK=500)]}
        index = forecast_ml.chain_index(stores)
        seen = forecast_ml.chain_view(index, "ME", "MILK", MON)
        # A's orders 40 and 10 days back and B's: milk on all 3 (22 in all); 25 units on the 3 orders.
        # Not ME's own, not A's of today, not A's from before the 8 weeks.
        self.assertEqual((seen["on"], seen["size"], seen["basket"]), (1.0, 22 / 3, 25 / 3))
        self.assertGreater(seen["trend"], 0)  # A (open through both months) ordered 12 after 4
        self.assertEqual(forecast_ml.chain_view(index, "ME", "CAKE", MON)["on"], 1 / 3)
        cake = forecast_ml.chain_view(index, "A", "CAKE", MON)  # neither B nor ME has ordered it
        self.assertEqual((cake["on"], cake["size"]), (0.0, None))
        self.assertIsNone(forecast_ml.chain_view(index, "A", "MILK", MON - dt.timedelta(days=30)))  # nobody else had ordered yet

    def test_a_stores_sales_against_its_usual(self):
        days = {MON - dt.timedelta(days=n): {"net": 200.0 if n <= 3 else 100.0, "orders": 10,
                                            "categories": {"Lattes": 40 if n <= 3 else 20, "Tea": 5}}
                for n in range(1, 40) if n != 20}  # a day missing: closed, or not read
        sold = forecast_ml.StoreSales(days)
        self.assertEqual(sold.categories, ["Lattes", "Tea"])
        pace, by_category = sold.pace(MON - dt.timedelta(days=3), MON)
        # Twice its usual day (the 28 days before, one of them missing), in logs; tea the same as ever.
        self.assertAlmostEqual(pace, 0.693, places=2)
        self.assertAlmostEqual(by_category[0], 0.693, places=2)
        self.assertAlmostEqual(by_category[1], 0.0)
        self.assertAlmostEqual(sold.pace(MON - dt.timedelta(days=10), MON - dt.timedelta(days=5))[0], 0.0)
        self.assertEqual(sold.pace(MON + dt.timedelta(days=5), MON + dt.timedelta(days=9)), (None, [None, None]))  # no sales yet
        self.assertEqual(forecast_ml.StoreSales({}).pace(MON, MON + dt.timedelta(days=1)), (None, []))

    def test_it_learns_what_the_tills_show(self):
        """Orders that follow what was sold since the last one, through the day they're made (after
        the store has closed): milk the store's sales as a whole, matcha the matcha drinks. The gap
        is always the same, so only the sales can say."""
        import random
        stores, sales = {}, {}
        for name, seed in (("A", 5), ("B", 9)):
            rng, days, found = random.Random(seed), {}, []
            start = MON - dt.timedelta(days=400)
            for n in range(400):
                busy = rng.choice([0.6, 0.8, 1.0, 1.2, 1.6])
                matcha = rng.choice([4, 8, 12, 20])
                days[start + dt.timedelta(days=n)] = {"net": 1000.0 * busy + matcha * 6, "orders": round(180 * busy),
                                                      "categories": {"Lattes": round(170 * busy), "Matcha": matcha}}
                if n >= 40 and n % 3 == 0:
                    since = [days[start + dt.timedelta(days=k)] for k in range(n - 2, n + 1)]
                    lines = {"MILK": round(sum(d["categories"]["Lattes"] for d in since) / 30), "CUPS": 5,
                             "MATCHA": max(round(sum(d["categories"]["Matcha"] for d in since) / 6), 1)}
                    found.append({"date": start + dt.timedelta(days=n), "numbers": [f"{name}-{n}"], "lines": lines,
                                  "names": {c: c.title() for c in lines}})
            stores[name], sales[name] = found, days

        def average(found):
            return sum(found.values()) / len(found)

        blind = forecast_ml.train(stores)["simple"]
        seeing = forecast_ml.train(stores, sales=sales)
        self.assertEqual(seeing["with_sales"], ["A", "B"])
        self.assertGreater(average(seeing["simple"]["accuracy"]), 0.85)
        self.assertGreater(average(seeing["simple"]["accuracy"]), average(blind["accuracy"]) + 0.08)
        self.assertNotEqual(forecast_ml.fingerprint(stores), forecast_ml.fingerprint(stores, sales))
        # The newest day is still being added to: it doesn't make them train again; a settled one does.
        later = {**sales, "A": {**sales["A"], MON: {"net": 5.0, "orders": 1, "categories": {}}}}
        newest = max(sales["A"])
        still = {**sales, "A": {**sales["A"], newest: dict(sales["A"][newest], net=1.0)}}
        self.assertEqual(forecast_ml.fingerprint(stores, sales), forecast_ml.fingerprint(stores, still))
        self.assertNotEqual(forecast_ml.fingerprint(stores, sales), forecast_ml.fingerprint(stores, later))
        # Asked after a strong few days and after a slow few: more milk, and the cups the same.
        views = forecast_ml.sales_views(sales)
        last = stores["A"][-1]["date"]
        day = last + dt.timedelta(days=3)

        def asked(busy, matcha):
            mine = dict(sales["A"])
            for k in range(1, 4):  # the 3 days since the last order, the order's own day the last of them
                mine[last + dt.timedelta(days=k)] = {"net": 1000.0 * busy + matcha * 6, "orders": 100,
                                                     "categories": {"Lattes": round(170 * busy), "Matcha": matcha}}
            rows = forecast_ml.product_rows(stores["A"], day, forecast_ml.chain_index(stores), "A", forecast_ml.StoreSales(mine))
            return {a["product_code"]: a["qty"] for a in forecast_ml.answer(seeing["simple"]["model"], rows, "A")}

        strong, slow = asked(1.6, 20), asked(0.6, 4)
        self.assertGreater(strong["MILK"], slow["MILK"] + 5)
        self.assertGreater(strong["MATCHA"], slow["MATCHA"] + 3)
        self.assertEqual((strong["CUPS"], slow["CUPS"]), (5.0, 5.0))
        self.assertIsNotNone(views["A"].first)

    def test_a_chain_of_ten_stores_with_the_boosted_kind(self):
        try:
            import sklearn  # noqa: F401
        except ImportError:
            self.skipTest("scikit-learn isn't installed")
        import json
        import sys
        sys.path.insert(0, "tools")
        import simulate_stores
        end = dt.date(2026, 11, 29)
        stores = simulate_stores.chain(end)
        self.assertEqual(len(stores), 10)
        found = forecast_ml.train(stores, count=20)
        self.assertIsNone(found["boosted"]["problem"])
        self.assertGreater(found["rows"], 20000)

        def average(scores):
            scores = [s for s in scores if s is not None]
            return sum(scores) / len(scores)

        rules = []
        for orders in stores.values():
            past = forecast.checked(orders, count=20)
            rules.append(sum(c["score"] for c in past) / len(past) if past else None)
        # Trained across the chain, both read it better than the rules do store by store; the
        # boosted kind best.
        simple, boosted = average(found["simple"]["accuracy"].values()), average(found["boosted"]["accuracy"].values())
        self.assertGreater(simple, average(rules))
        self.assertGreater(boosted, simple)
        self.assertGreater(boosted, average(rules) + 0.02)
        # The store open two weeks is read too, from its first orders, with what the others taught.
        self.assertTrue(found["boosted"]["checked"]["NEWEST"])
        # The trees are kept as plain numbers: they say the same after going through JSON.
        kept = json.loads(json.dumps(found["boosted"]["model"]))
        self.assertEqual(kept["kind"], "boosted")
        chain = forecast_ml.chain_index(stores)
        rows = forecast_ml.product_rows(stores["TORRANCE"], end + dt.timedelta(days=1), chain, "TORRANCE")
        self.assertEqual(forecast_ml.answer(kept, rows), forecast_ml.answer(found["boosted"]["model"], rows))
        self.assertTrue(any(a["qty"] for a in forecast_ml.answer(kept, rows)))

    def test_too_little_to_train_on_says_so_and_a_new_order_changes_the_mark(self):
        stores = self._stores(12)
        with self.assertRaises(forecast_ml.NotTrained) as raised:
            forecast_ml.train({"A": stores["A"][:8]})
        self.assertIn("Still gathering", str(raised.exception))
        mark = forecast_ml.fingerprint(stores)
        self.assertEqual(mark, forecast_ml.fingerprint({"B": stores["B"], "A": stores["A"]}))
        self.assertNotEqual(mark, forecast_ml.fingerprint({"A": stores["A"][:-1], "B": stores["B"]}))
        self.assertEqual(forecast_ml.product_rows(stores["A"][:3], MON), [])


if __name__ == "__main__":
    unittest.main()
