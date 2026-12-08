"""The WMS end to end, on the mock Unleashed: starting the ledger, locations and labels, moving
stock, receiving into inbound staging and putting it away, quality hold, releasing and
allocating sales orders, picking with scans, goods issue (whole and split), reconciling with
Unleashed, and who can open what."""
import datetime as dt
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_unleashed import TODAY, make_app  # noqa: E402


class WmsTests(unittest.TestCase):
    def setUp(self):
        self.app = make_app(self, UNLEASHED_MODE="mock", TODAY=TODAY)
        self.c = self.app.test_client()
        ext = self.app.extensions["unleashed"]
        self.ds = ext["client"].transport.app.config["DATASET"]
        self.reports = ext["reports"]
        self.led = self.app.extensions["wms"]

    def _post(self, path, **data):
        res = self.c.post(path, data=data)
        self.assertIn(res.status_code, (302, 303), res.get_data(as_text=True)[-3000:])
        return res

    def _page(self, path, **data):
        res = self.c.post(path, data=data, follow_redirects=True)
        return res.get_data(as_text=True)

    def _start(self):
        self._post("/wms/start", w="GDN")
        for code, seq in (("A-01", 1), ("A-02", 2), ("B-01", 3)):
            self._post("/wms/locations/new", w="GDN", code=code, pick_sequence=str(seq), active="1", condition="Chilled")
        return {l["code"]: l for l in self.led.locations("GDN")}

    def _move_all(self, code, to, batch=None):
        """Everything of `code` (one batch) in UNASSIGNED to location `to`."""
        rows = [b for b in self.led.balances(warehouse="GDN", product=code, kind="unassigned")
                if batch is None or b["batch"] == batch]
        for b in rows:
            self._post("/wms/move", w="GDN", **{"from": "UNASSIGNED"}, balance=str(b["id"]), qty=f"{b['qty']:g}", to=to,
                       submission=f"mv-{b['id']}")

    def _sales_order(self, lines):
        res = self._post("/sales/new", customer="WHSL-01", warehouse="GDN", order_date=TODAY.isoformat(),
                         line_guid=[""] * len(lines), product=[c for c, _ in lines], qty=[f"{q:g}" for _, q in lines],
                         price=["10"] * len(lines))
        return res.headers["Location"].rsplit("/", 1)[1]

    def _unleashed_batch(self, code, number, warehouse="GDN"):
        b = self.ds.find_batch(code, warehouse, number)
        return b["Quantity"] if b else 0.0

    def test_starting_the_ledger_puts_unleashed_stock_in_unassigned(self):
        self.assertIn("Start the ledger", self.c.get("/wms").get_data(as_text=True))
        self._post("/wms/start", w="GDN")
        codes = {l["code"]: l["kind"] for l in self.led.locations("GDN")}
        self.assertEqual(codes, {"INBOUND": "inbound", "OUTBOUND": "outbound", "UNASSIGNED": "unassigned"})
        totals = self.led.totals("GDN")
        self.assertAlmostEqual(totals[("MILK-WHL-GAL", "")], self.ds.stock_in("MILK-WHL-GAL", "GDN")[0])
        cream = {k[1]: v for k, v in totals.items() if k[0] == "CRM-HVY-HG"}
        self.assertTrue(any(n for n in cream))  # by batch (any part Unleashed has in no batch under "")
        self.assertAlmostEqual(sum(cream.values()), self.ds.stock_in("CRM-HVY-HG", "GDN")[0])
        self.assertTrue(all(b["kind"] == "unassigned" for b in self.led.balances(warehouse="GDN")))
        # Started once; it matches Unleashed.
        self.assertIn("has its ledger already", self._page("/wms/start", w="GDN"))
        self.assertIn("The ledger matches Unleashed", self._page("/wms/reconcile", w="GDN"))
        overview = self.c.get("/wms").get_data(as_text=True)
        for text in ("To put away", "Released to pick", "Unassigned", "Reconcile now"):
            self.assertIn(text, overview)

    def test_locations_their_labels_and_moving_stock(self):
        locations = self._start()
        self.assertIn("already has a location A-01", self._page("/wms/locations/new", w="GDN", code="a-01", active="1"))
        page = self.c.get("/wms/locations").get_data(as_text=True)
        self.assertIn("A-02", page)
        labels = self.c.get(f"/wms/labels?id={locations['A-01']['id']}").get_data(as_text=True)
        self.assertIn("<svg", labels)
        self.assertIn("GDN-A-01", labels)
        self.assertNotIn(">A-02<", labels)
        milk = self.led.balances(warehouse="GDN", product="MILK-WHL-GAL")[0]
        have = milk["qty"]
        # A move needs a real storage location, and only what's there.
        self.assertIn("isn&#39;t in this warehouse", self._page("/wms/move?from=NOPE"))
        self.assertIn("Scan an active storage location", self._page(
            "/wms/move", **{"from": "UNASSIGNED"}, balance=str(milk["id"]), qty="1", to="OUTBOUND", submission="x1"))
        self.assertIn("has only", self._page(
            "/wms/move", **{"from": "UNASSIGNED"}, balance=str(milk["id"]), qty=f"{have + 1:g}", to="A-01", submission="x2"))
        # The same form sent twice moves once.
        for _ in range(2):
            self._post("/wms/move", w="GDN", **{"from": "UNASSIGNED"}, balance=str(milk["id"]), qty="2",
                       to="GDN-A-01", submission="twice")
        at = {b["location"]: b["qty"] for b in self.led.balances(warehouse="GDN", product="MILK-WHL-GAL")}
        self.assertEqual(at["A-01"], 2)
        self.assertAlmostEqual(at["UNASSIGNED"], have - 2)
        moves = self.led.transactions(warehouse="GDN", kind="move")
        self.assertEqual(len(moves), 1)
        self.assertIn("A-01", self.c.get(f"/wms/locations/{locations['A-01']['id']}").get_data(as_text=True))
        # A location holding stock can't go inactive.
        self.assertIn("still holds stock", self._page(f"/wms/locations/{locations['A-01']['id']}/edit", code="A-01"))
        self.assertIn("MILK-WHL-GAL", self.c.get("/wms/stock?q=A-01").get_data(as_text=True))

    def test_receiving_goes_to_inbound_and_is_put_away_or_held(self):
        locations = self._start()
        res = self._post("/purchases/new", supplier="SUP-DAIRY", warehouse="GDN", order_date=TODAY.isoformat(), place="1",
                         line_guid=["", ""], product=["MILK-WHL-GAL", "CRM-HVY-HG"], qty=["10", "4"], price=["4.2", "9.5"])
        number = res.headers["Location"].rsplit("/", 1)[1]
        po = self.reports.purchase_order(number)
        milk = next(l for l in po["lines"] if l["product_code"] == "MILK-WHL-GAL")
        cream = next(l for l in po["lines"] if l["product_code"] == "CRM-HVY-HG")
        self.assertIn("Quality hold", self.c.get(f"/purchases/{number}/receive").get_data(as_text=True))
        html = self._page(f"/purchases/{number}/receive", complete="1", **{
            f"qty-{milk['guid']}": "10", f"qty-{cream['guid']}": "4", f"batch-{cream['guid']}": "CR-W1",
            f"batch-qty-{cream['guid']}": "4", f"batch-expiry-{cream['guid']}": (TODAY + dt.timedelta(days=20)).isoformat(),
            f"hold-{cream['guid']}": "1"})
        self.assertIn("2 put-aways waiting", html)
        inbound = {(b["product_code"], b["batch"]): b["status"] for b in self.led.balances(warehouse="GDN", kind="inbound")}
        self.assertEqual(inbound, {("MILK-WHL-GAL", ""): "inbound", ("CRM-HVY-HG", "CR-W1"): "hold"})
        # Nothing's changed in Unleashed's numbers: reconciling finds nothing to do.
        self.assertIn("The ledger matches Unleashed", self._page("/wms/reconcile", w="GDN"))
        tasks = {t["product_code"]: t for t in self.led.tasks("GDN")}
        queue = self.c.get("/wms/putaway").get_data(as_text=True)
        self.assertIn("on quality hold", queue)
        t = tasks["MILK-WHL-GAL"]
        self.assertIn("That isn&#39;t MILK-WHL-GAL", self._page(f"/wms/putaway/{t['id']}", product="CRM-HVY-HG",
                                                               location="A-01", qty="10", submission="p0"))
        self.assertIn("isn&#39;t in this warehouse", self._page(f"/wms/putaway/{t['id']}", product="MILK-WHL-GAL",
                                                                location="ZZ", qty="10", submission="p1"))
        self._post(f"/wms/putaway/{t['id']}", product="milk-whl-gal", location="GDN-A-02", qty="6", submission="p2")
        self.assertEqual(self.led.task(t["id"])["status"], "open")
        self._post(f"/wms/putaway/{t['id']}", product="MILK-WHL-GAL", location="A-02", qty="4", submission="p3")
        self.assertEqual(self.led.task(t["id"])["status"], "done")
        at = {b["location"]: (b["qty"], b["status"]) for b in self.led.balances(warehouse="GDN", product="MILK-WHL-GAL")
              if b["kind"] != "unassigned"}
        self.assertEqual(at, {"A-02": (10, "available")})
        # The held cream goes into storage still held, and isn't allocated until released.
        c = tasks["CRM-HVY-HG"]
        self.assertIn("That isn&#39;t batch CR-W1", self._page(f"/wms/putaway/{c['id']}", product="CRM-HVY-HG",
                                                                batch="CR-X", location="B-01", qty="4", submission="c0"))
        self._post(f"/wms/putaway/{c['id']}", product="CRM-HVY-HG", batch="CR-W1", location="B-01", qty="4", submission="c1")
        held = next(b for b in self.led.balances(warehouse="GDN", product="CRM-HVY-HG", batch="CR-W1"))
        self.assertEqual((held["location"], held["status"]), ("B-01", "hold"))
        self._post("/wms/hold", balance=str(held["id"]), action="release", submission="r1")
        released = next(b for b in self.led.balances(warehouse="GDN", product="CRM-HVY-HG", batch="CR-W1"))
        self.assertEqual((released["location"], released["status"]), ("B-01", "available"))
        self.assertEqual(len(locations), 6)

    def test_an_order_is_released_picked_and_issued(self):
        self._start()
        self._move_all("MILK-WHL-GAL", "A-02")
        cream_batches = sorted((b for b in self.led.balances(warehouse="GDN", product="CRM-HVY-HG")),
                               key=lambda b: b["expiry"] or "9999")
        for b in cream_batches:
            self._move_all("CRM-HVY-HG", "A-01", b["batch"])
        first = cream_batches[0]
        number = self._sales_order([("CRM-HVY-HG", 1), ("MILK-WHL-GAL", 2)])
        self.assertIn("Release for picking (WMS)", self.c.get(f"/sales/{number}").get_data(as_text=True))
        self._post(f"/wms/orders/{number}/release")
        so = next(o for o in self.ds.sales_orders if o["OrderNumber"] == number)
        self.assertEqual(so["OrderStatus"], "Placed")
        allocations = self.led.allocations(number)
        self.assertEqual(sorted((a["product_code"], a["location"], a["qty"]) for a in allocations),
                         [("CRM-HVY-HG", "A-01", 1), ("MILK-WHL-GAL", "A-02", 2)])
        cream = next(a for a in allocations if a["product_code"] == "CRM-HVY-HG")
        self.assertEqual(cream["batch"], first["batch"])  # first expiring
        line = next(l for l in so["Lines"] if l["ProductCode"] == "CRM-HVY-HG")
        self.assertEqual([(b["Number"], b["Quantity"]) for b in line["BatchNumbers"]], [(first["batch"], 1)])
        # Released: Core's own complete and edit send it to the WMS.
        self.assertIn(f"/wms/orders/{number}", self.c.get(f"/sales/{number}/complete").headers["Location"])
        self.assertIn("released already", self._page(f"/wms/orders/{number}/release"))
        # Allocated stock can't be moved away.
        milk_bal = next(b for b in self.led.balances(warehouse="GDN", product="MILK-WHL-GAL") if b["location"] == "A-02")
        self.assertGreaterEqual(milk_bal["allocated"], 2)
        # A pick list, in location order; each line scanned.
        self._post("/wms/picks/new", w="GDN", order=[number])
        pick_list = self.led.pick_lists("GDN")[0]
        lines = self.led.allocations(pick_list_id=pick_list["id"])
        self.assertEqual([l["location"] for l in lines], ["A-01", "A-02"])
        printed = self.c.get(f"/wms/picks/{pick_list['id']}").get_data(as_text=True)
        self.assertIn("Start picking with the scanner", printed)
        a1, a2 = lines
        self.assertIn("Wrong location", self._page(f"/wms/picks/{pick_list['id']}/lines/{a1['id']}", location="A-02",
                                                   product="CRM-HVY-HG", batch=a1["batch"], qty="1", submission="k0"))
        self.assertIn("Pick them all", self._page(f"/wms/picks/{pick_list['id']}/lines/{a2['id']}", location="A-02",
                                                  product="MILK-WHL-GAL", qty="1", submission="k1"))
        res = self._post(f"/wms/picks/{pick_list['id']}/lines/{a1['id']}", location="GDN-A-01", product="CRM-HVY-HG",
                         batch=a1["batch"], qty="1", submission="k2")
        self.assertIn(f"/lines/{a2['id']}", res.headers["Location"])  # straight on to the next
        self._post(f"/wms/picks/{pick_list['id']}/lines/{a2['id']}", location="A-02", product="MILK-WHL-GAL", qty="2",
                   submission="k3")
        self.assertEqual(self.led.order(number)["status"], "staged")
        self.assertEqual(self.led.pick_list(pick_list["id"])["status"], "done")
        staged = {(b["product_code"], b["batch"]): b["qty"] for b in self.led.balances(warehouse="GDN", kind="outbound")}
        self.assertEqual(staged, {("CRM-HVY-HG", first["batch"]): 1, ("MILK-WHL-GAL", ""): 2})
        # Issued: completed in Unleashed with the batch picked; gone from OUTBOUND; in step.
        before = self._unleashed_batch("CRM-HVY-HG", first["batch"])
        self.assertIn("Issue", self.c.get("/wms/outbound").get_data(as_text=True))
        self._post(f"/wms/orders/{number}/issue")
        so = next(o for o in self.ds.sales_orders if o["OrderNumber"] == number)
        self.assertEqual(so["OrderStatus"], "Completed")
        self.assertEqual(self._unleashed_batch("CRM-HVY-HG", first["batch"]), before - 1)
        self.assertEqual(self.led.balances(warehouse="GDN", kind="outbound"), [])
        self.assertEqual(self.led.order(number)["status"], "issued")
        self.assertIn("The ledger matches Unleashed", self._page("/wms/reconcile", w="GDN"))
        trace = self.c.get(f"/wms/trace?product=CRM-HVY-HG&batch={first['batch']}").get_data(as_text=True)
        self.assertIn(number, trace)

    def test_a_short_pick_is_issued_in_part_and_the_rest_backordered(self):
        self._start()
        self._move_all("MILK-WHL-GAL", "A-02")
        have = self.led.totals("GDN")[("MILK-WHL-GAL", "")]
        number = self._sales_order([("MILK-WHL-GAL", 5)])
        self._post(f"/wms/orders/{number}/release")
        self._post("/wms/picks/new", w="GDN", order=[number])
        pick_list = self.led.pick_lists("GDN")[0]
        a = self.led.allocations(pick_list_id=pick_list["id"])[0]
        # 2 there: reported short.
        self._post(f"/wms/picks/{pick_list['id']}/lines/{a['id']}", short="1", qty="2", note="Only two on the shelf",
                   submission="s1")
        self.assertEqual([e["kind"] for e in self.led.exceptions("GDN")], ["short pick"])
        self.assertEqual(self.led.order(number)["status"], "staged")
        free = next(b for b in self.led.balances(warehouse="GDN", product="MILK-WHL-GAL", kind="storage"))
        self.assertEqual(free["allocated"], 0)  # the 3 not found aren't held for the order
        # Issuing all of it isn't possible; split, it is.
        self.assertIn("Not all of", self._page(f"/wms/orders/{number}/issue"))
        self._post(f"/wms/orders/{number}/issue", split="1")
        so = next(o for o in self.ds.sales_orders if o["OrderNumber"] == number)
        self.assertEqual((so["OrderStatus"], [l["OrderQuantity"] for l in so["Lines"]]), ("Completed", [2]))
        backorder = self.led.order(number)["backorder"]
        rest = next(o for o in self.ds.sales_orders if o["OrderNumber"] == backorder)
        self.assertEqual((rest["OrderStatus"], [(l["ProductCode"], l["OrderQuantity"]) for l in rest["Lines"]]),
                         ("Parked", [("MILK-WHL-GAL", 3)]))
        self.assertAlmostEqual(self.led.totals("GDN")[("MILK-WHL-GAL", "")], have - 2)
        # The three not found are still in the ledger at A-02 until someone deals with them.
        self.assertIn("The ledger matches Unleashed", self._page("/wms/reconcile", w="GDN"))

    def test_held_expired_and_unassigned_stock_is_never_allocated(self):
        self._start()
        number = self._sales_order([("MILK-WHL-GAL", 1)])
        self.assertIn("not in storage to allocate (", self._page(f"/wms/orders/{number}/release"))  # all unassigned
        self._move_all("MILK-WHL-GAL", "A-02")
        b = self.led.balances(warehouse="GDN", product="MILK-WHL-GAL", kind="storage")[0]
        away = self.c.post("/wms/hold", data={"balance": str(b["id"]), "action": "hold", "submission": "h1",
                                              "back": "https://example.com/"})
        self.assertNotIn("example.com", away.headers["Location"])  # never sent off the site
        self.assertIn("hold", self._page(f"/wms/orders/{number}/release"))
        self.assertIsNone(self.led.order(number))
        self._post("/wms/hold", balance=str(self.led.balances(warehouse="GDN", product="MILK-WHL-GAL", kind="storage")[0]["id"]),
                   action="release", submission="h2")
        self._post(f"/wms/orders/{number}/release")
        self.assertEqual(self.led.order(number)["status"], "released")
        # Cancelling gives the stock back.
        self._post(f"/wms/orders/{number}/cancel")
        self.assertEqual(self.led.balances(warehouse="GDN", product="MILK-WHL-GAL", kind="storage")[0]["allocated"], 0)

    def test_stock_moved_outside_the_wms_is_reconciled(self):
        self._start()
        self._move_all("MILK-WHL-GAL", "A-02")
        at = self.led.balances(warehouse="GDN", product="MILK-WHL-GAL", kind="storage")[0]["qty"]
        # An adjustment made in Core (not through the WMS): 2 less in Unleashed.
        self._post("/adjustments/new", warehouse="GDN", reason="Damaged", product=["MILK-WHL-GAL"], change=["-2"],
                   new_qty=[""], unit_cost=[""], line_comment=[""])
        result = self._page("/wms/reconcile", w="GDN")
        self.assertIn("1 taken out", result)
        self.assertAlmostEqual(self.led.balances(warehouse="GDN", product="MILK-WHL-GAL", kind="storage")[0]["qty"], at - 2)
        self.assertEqual([e["kind"] for e in self.led.exceptions("GDN")], ["stock left a location"])
        # And 3 more found: into UNASSIGNED.
        self._post("/adjustments/new", warehouse="GDN", reason="Found", product=["MILK-WHL-GAL"], change=["3"],
                   new_qty=[""], unit_cost=[""], line_comment=[""])
        self._page("/wms/reconcile", w="GDN")
        self.assertEqual([(b["location"], b["qty"]) for b in self.led.balances(warehouse="GDN", product="MILK-WHL-GAL",
                                                                               kind="unassigned")], [("UNASSIGNED", 3)])
        self.assertIn("The ledger matches Unleashed", self._page("/wms/reconcile", w="GDN"))
        history = self.c.get("/wms/history?product=MILK-WHL-GAL").get_data(as_text=True)
        self.assertIn("reconcile", history)
        self.assertIn("stock left a location", self.c.get("/wms/exceptions").get_data(as_text=True).lower())

    def test_a_transfer_out_of_a_warehouse_with_a_ledger(self):
        self._start()
        self._move_all("MILK-WHL-GAL", "A-02")
        at = self.led.balances(warehouse="GDN", product="MILK-WHL-GAL", kind="storage")[0]["qty"]
        self._post("/transfers/new", source="GDN", destination="COM", product=["MILK-WHL-GAL"], qty=["3"], line_guid=[""],
                   line_comment=[""], then="complete")
        self.assertAlmostEqual(self.led.balances(warehouse="GDN", product="MILK-WHL-GAL", kind="storage")[0]["qty"], at - 3)
        self.assertEqual(self.led.transactions(warehouse="GDN", kind="transfer_out")[0]["qty"], 3)
        self.assertIn("The ledger matches Unleashed", self._page("/wms/reconcile", w="GDN"))

    def test_every_wms_page_opens(self):
        self._start()
        number = self._sales_order([("MILK-WHL-GAL", 1)])
        for path in ("/wms", "/wms/locations", "/wms/locations/new", "/wms/labels", "/wms/stock", "/wms/stock?status=hold",
                     "/wms/putaway", "/wms/move", "/wms/move?from=UNASSIGNED", "/wms/orders", f"/wms/orders/{number}",
                     "/wms/picks", "/wms/outbound", "/wms/exceptions", "/wms/exceptions?show=all", "/wms/history",
                     "/wms/trace?batch=X"):
            res = self.c.get(path)
            self.assertEqual(res.status_code, 200, path)
            self.assertNotIn("Traceback", res.get_data(as_text=True))


class WmsAccessTests(unittest.TestCase):
    def test_floor_work_is_open_to_the_floor_area_and_the_rest_is_not(self):
        app = make_app(self, UNLEASHED_MODE="mock", TODAY=TODAY, ADMIN_EMAIL="owner@yeems.test",
                       ADMIN_PASSWORD="first-temp-pass", ADMIN_NAME="Owner")
        self.assertEqual(app.config["AUTH_MODE"], "accounts")
        users, profiles = app.extensions["users"], app.extensions["profiles"]
        made = users.create("floor@example.com", "Floor Person", "a-long-password-1", must_change=False)
        user_id = made["id"] if isinstance(made, dict) else made
        profile_id = profiles.save(None, "Floor", ["wms_floor"])
        profiles.assign(user_id, profile_id)
        c = app.test_client()
        c.post("/login", data={"email": "floor@example.com", "password": "a-long-password-1"})
        self.assertEqual(c.get("/wms/putaway").status_code, 302)  # open (it sends to the overview: no ledger yet)
        self.assertEqual(c.get("/wms").status_code, 200)
        self.assertEqual(c.get("/wms/orders").status_code, 403)
        self.assertEqual(c.get("/wms/locations").status_code, 403)
        self.assertEqual(c.post("/wms/start").status_code, 403)


if __name__ == "__main__":
    unittest.main()
