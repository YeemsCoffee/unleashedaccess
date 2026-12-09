"""Deterministic mock dataset for the mock Unleashed server.

Simulates ~13 months of Gardena café activity day by day through a small
inventory engine (weighted-average landed cost, freight apportioned into
product cost on receipt), so stock-on-hand, purchases, sales and adjustments
all reconcile the way a real Unleashed account does:

    opening value + received purchases (incl. freight) - closing value
        == cost of sales + net adjustment write-offs

House-made products are assembled from bills of materials: an assembly uses
its components (quantity plus wastage) at their average cost and adds the same
value to the made product, so assemblies move value without changing the total.
"""
import bisect
import datetime as dt
import math
import random
import uuid

WAREHOUSES = [
    {"WarehouseCode": "GDN", "WarehouseName": "Gardena Store", "IsDefault": True},
    # Holds nothing in the simulation; stock gets there by transfer (or an order or
    # adjustment made in it).
    {"WarehouseCode": "COM", "WarehouseName": "Commissary", "IsDefault": False},
]

# Products bought in another unit than they're stocked in: code -> (purchasing unit, how many
# stock units one is). Orders made through the API can be in it; the simulated history isn't.
PURCHASE_UNITS = {"MILK-OAT-QT": ("Case", 12)}
# Other units a product can also be bought in (Unleashed's AlternateUnitsOfMeasure marked
# ForPurchases), its default staying as above: code -> [(unit, how many stock units one is)].
# Vanilla syrup is bought by the bottle, or by the case of 6.
OTHER_PURCHASE_UNITS = {"SYR-VAN-750": [("Case", 6)]}


def purchasable_units(code, stock_unit):
    """{lowercase unit name: (name, stock units in one)}: every unit `code` can be bought in, its
    stock unit included."""
    units = {stock_unit.lower(): (stock_unit, 1)}
    for name, rate in ([PURCHASE_UNITS[code]] if code in PURCHASE_UNITS else []) + OTHER_PURCHASE_UNITS.get(code, []):
        units[name.lower()] = (name, rate)
    return units

# code, description, group, unit, supplier, base cost, sell price, avg daily use.
# Products without a supplier are made in-house (see BILLS_OF_MATERIALS).
PRODUCTS = [
    ("MILK-WHL-GAL", "Whole Milk 1 gal", "Dairy", "Each", "SUP-DAIRY", 4.20, 13.50, 9.0),
    ("CRM-HVY-HG", "Heavy Cream 1/2 gal", "Dairy", "Each", "SUP-DAIRY", 9.50, 28.00, 2.5),
    ("MILK-OAT-QT", "Oat Milk Barista 32 oz", "Dairy", "Each", "SUP-DAIRY", 3.10, 11.00, 4.0),
    ("MILK-ALM-QT", "Almond Milk Barista 32 oz", "Dairy", "Each", "SUP-DAIRY", 2.90, 10.00, 1.5),
    ("COF-ESP-5LB", "Espresso Blend 5 lb", "Coffee & Tea", "Bag", "SUP-ROAST", 42.00, 160.00, 1.4),
    ("COF-DEC-5LB", "Decaf Blend 5 lb", "Coffee & Tea", "Bag", "SUP-ROAST", 45.00, 165.00, 0.2),
    ("TEA-MATCHA-1KG", "Ceremonial Matcha 1 kg", "Coffee & Tea", "Bag", "SUP-ROAST", 68.00, 250.00, 0.08),
    ("SYR-VAN-750", "Vanilla Syrup 750 ml", "Syrups & Sauces", "Bottle", "SUP-SYRUP", 7.20, 26.00, 0.9),
    ("SYR-CAR-750", "Caramel Syrup 750 ml", "Syrups & Sauces", "Bottle", "SUP-SYRUP", 7.20, 26.00, 0.5),
    ("SAU-CHOC-64", "Chocolate Sauce 64 oz", "Syrups & Sauces", "Bottle", "SUP-SYRUP", 14.50, 48.00, 0.3),
    ("CUP-12-HOT", "Hot Cup 12 oz (case 1000)", "Packaging", "Case", "SUP-PACK", 78.00, 190.00, 0.12),
    ("CUP-16-COLD", "Cold Cup 16 oz (case 1000)", "Packaging", "Case", "SUP-PACK", 92.00, 220.00, 0.15),
    ("LID-HOT", "Hot Lid (case 1000)", "Packaging", "Case", "SUP-PACK", 41.00, 100.00, 0.12),
    ("JUG-GAL", "Gallon Jug", "Packaging", "Each", "SUP-PACK", 0.85, 0.00, 0.0),
    ("CB-CONC-GAL", "Cold Brew Concentrate 1 gal", "House-made", "Each", None, None, 38.00, 1.6),
    ("VSC-HG", "Vanilla Sweet Cream 1/2 gal", "House-made", "Each", None, None, 30.00, 1.2),
    ("MATCHA-QT", "Matcha Concentrate 32 oz", "House-made", "Each", None, None, 32.00, 0.5),
]

# Products Unleashed tracks by batch number (and expiry): one made, one bought.
BATCH_TRACKED = {"VSC-HG", "CRM-HVY-HG"}

# bill number, made product, [(component, qty per unit, wastage per unit)], batch days
BILLS_OF_MATERIALS = [
    ("BOM-CB", "CB-CONC-GAL", [("COF-ESP-5LB", 0.35, 0.01), ("JUG-GAL", 1, 0)], 4),
    ("BOM-VSC", "VSC-HG", [("CRM-HVY-HG", 0.5, 0.02), ("MILK-WHL-GAL", 0.25, 0),
                           ("SYR-VAN-750", 0.2, 0)], 3),
    ("BOM-MATCHA", "MATCHA-QT", [("TEA-MATCHA-1KG", 0.04, 0.002), ("SYR-VAN-750", 0.1, 0)], 6),
]
# An old recipe kept in Unleashed but no longer made.
OBSOLETE_BOMS = [("BOM-CB-OLD", "CB-CONC-GAL", [("COF-ESP-5LB", 0.4, 0.02), ("JUG-GAL", 1, 0)])]

# Where each supplier takes orders by email (Unleashed's Supplier.Email); the packaging supplier has none.
SUPPLIER_EMAILS = {"SUP-DAIRY": "orders@mockdairy.example", "SUP-ROAST": "wholesale@mockroasters.example",
                   "SUP-SYRUP": "sales@mocksyrup.example"}
# Par levels (Unleashed's MinStockAlertLevel / MaxStockAlertLevel) come from each bought product's
# use: the minimum covers the supplier's lead time twice over, the maximum its days of cover.
# These have theirs per warehouse instead (InventoryDetails, with Per Warehouse Controls on):
PER_WAREHOUSE_PAR = {"SYR-VAN-750"}
# The fewest a supplier sells at a time (Product.Supplier.MinimumOrderQuantity).
MINIMUM_ORDER = {"CUP-12-HOT": 2}

# code, name, order weekdays (Mon=0), lead days, freight per PO, days of cover
SUPPLIERS = [
    ("SUP-DAIRY", "Mock Dairy Distributors", (0, 3), 1, 18.00, 5),
    ("SUP-ROAST", "Mock Coffee Roasters", (0,), 3, 22.50, 12),
    ("SUP-SYRUP", "Mock Syrup & Sauce Co", (1,), 4, 15.00, 16),
    ("SUP-PACK", "Mock Packaging Supply", (2,), 5, 45.00, 24),
]

CUSTOMERS = [
    ("GDN-POS", "Gardena POS (daily sales)"),
    ("WHSL-01", "Mock Wholesale Cafe"),
    ("CATER-01", "Mock Catering Client"),
]

# Mon..Sun demand multipliers
WEEKDAY_FACTOR = (0.9, 0.9, 0.95, 1.0, 1.1, 1.3, 1.2)
MONTHLY_INFLATION = 0.004


class MockDataset:
    def __init__(self, today=None, seed=20260727, history_months=13):
        self.today = today or dt.date.today()
        self.rng = random.Random(seed)
        self.start = _add_months(self.today.replace(day=1), -history_months)

        self.warehouses = [dict(w, Guid=self._guid()) for w in WAREHOUSES]
        self.products = {}
        for code, desc, group, uom, sup, cost, price, use in PRODUCTS:
            self.products[code] = {
                "ProductCode": code, "ProductDescription": desc, "ProductGroup": group,
                "UnitOfMeasure": uom, "SupplierCode": sup, "BaseCost": cost,
                "SellPrice": price, "DailyUse": use, "Guid": self._guid(),
            }
        self.suppliers = {
            code: {"SupplierCode": code, "SupplierName": name, "OrderDays": days,
                   "LeadDays": lead, "Freight": freight, "CoverDays": cover, "Guid": self._guid()}
            for code, name, days, lead, freight, cover in SUPPLIERS
        }
        self.customers = {code: {"CustomerCode": code, "CustomerName": name, "Guid": self._guid()}
                          for code, name in CUSTOMERS}
        self.boms = [self._bom(number, code, lines, batch_days)
                     for number, code, lines, batch_days in BILLS_OF_MATERIALS]
        self.boms += [self._bom(number, code, lines, None, obsolete=True)
                      for number, code, lines in OBSOLETE_BOMS]
        for p in self.products.values():
            p["PlanUse"] = p["DailyUse"]  # sales plus what production uses
        for bom in self.active_boms():
            made = self.products[bom["ProductCode"]]
            made["BaseCost"] = round(sum(self.products[l["ProductCode"]]["BaseCost"] * _per_unit(l)
                                         for l in bom["Lines"]), 4)
            for l in bom["Lines"]:
                self.products[l["ProductCode"]]["PlanUse"] += _per_unit(l) * made["DailyUse"]

        self.purchase_orders = []
        self.sales_orders = []
        self.stock_adjustments = []
        # Stock counts completed in Unleashed's own Stock Count screen: they move stock without a
        # stock adjustment (GET /StockCounts). None in the simulated history; tests add them.
        self.stock_counts = []
        self.assemblies = []
        self.batches = []  # batch-tracked stock: Number, ProductCode, WarehouseCode, Quantity, ExpiryDate
        self.ledger = []  # every stock movement, chronological
        self.transfers = []  # warehouse stock transfers
        # Stock in warehouses other than the default: (date, warehouse, product code, qty);
        # the default warehouse holds the rest of each product's stock.
        self.wh_moves = []

        # engine state
        self._qty = {c: 0.0 for c in self.products}
        self._value = {c: 0.0 for c in self.products}
        self._on_order = {c: 0.0 for c in self.products}
        self._snap = {c: ([], [], []) for c in self.products}  # ordinals, qty, value
        self._seq = {"PO": 0, "SO": 0, "SA": 0, "ASM": 0}

        self._simulate()

        # Charges bought on purchase orders, not stock (Unleashed can't take cost lines through its
        # API, so freight and fuel surcharges go on as lines on these). Added after the
        # simulation, which they take no part in.
        for code, desc in (("FREIGHT", "Freight"), ("FUEL-SURCHARGE", "Fuel surcharge")):
            self.products[code] = {"ProductCode": code, "ProductDescription": desc, "ProductGroup": "Charges",
                                   "UnitOfMeasure": "Each", "SupplierCode": None, "BaseCost": 0.0, "SellPrice": 0.0,
                                   "DailyUse": 0.0, "PlanUse": 0.0, "NonStock": True,
                                   "Guid": str(uuid.uuid5(uuid.NAMESPACE_URL, f"product:{code}"))}
            self._qty[code], self._value[code], self._on_order[code] = 0.0, 0.0, 0.0
            self._snap[code] = ([], [], [])

    # ------------------------------------------------------------ public api

    @property
    def default_warehouse(self):
        return next(w["WarehouseCode"] for w in self.warehouses if w.get("IsDefault"))

    def stock_in(self, product_code, warehouse, as_at=None):
        """(qty, value) in `warehouse` at end of day `as_at` (None = now), at average cost."""
        qty, value = self.stock_as_at(product_code, as_at)
        elsewhere = {}
        for day, wh, code, moved in self.wh_moves:
            if code == product_code and (as_at is None or day <= as_at):
                elsewhere[wh] = elsewhere.get(wh, 0.0) + moved
        here = qty - sum(elsewhere.values()) if warehouse == self.default_warehouse else elsewhere.get(warehouse, 0.0)
        here = 0.0 if abs(here) < 1e-9 else here
        return here, (value / qty * here if qty else 0.0)

    def stock_as_at(self, product_code, as_at=None):
        """(qty, value) at end of day `as_at` (None = now)."""
        ords, qtys, vals = self._snap[product_code]
        if as_at is None:
            i = len(ords)
        else:
            i = bisect.bisect_right(ords, as_at.toordinal())
        if i == 0:
            return 0.0, 0.0
        return qtys[i - 1], vals[i - 1]

    def on_order(self, product_code):
        """On purchase, as Unleashed's StockOnHand says: the simulated orders still to come, and
        what's still to arrive on orders placed through the API (in stock units)."""
        placed = sum(max(0.0, (l["OrderQuantity"] - (l.get("Received") or 0)) * (l.get("Rate") or 1))
                     for po in self.purchase_orders if po.get("FromApi") and po["OrderStatus"] in ("Placed", "Receipted")
                     for l in po["Lines"] if l["ProductCode"] == product_code)
        return self._on_order[product_code] + placed

    def active_boms(self):
        return [b for b in self.boms if not b["Obsolete"]]

    def allocated(self, product_code):
        """Set aside for open sales orders and, as Unleashed does, for the components of
        parked assemblies."""
        sales = sum(line["OrderQuantity"] for so in self.sales_orders
                    if so["OrderStatus"] in ("Parked", "Placed")
                    for line in so["Lines"] if line["ProductCode"] == product_code)
        production = sum(line["Quantity"] + line["WastageQuantity"] for a in self.assemblies
                         if a["Status"] == "Parked"
                         for line in a["Lines"] if line["ProductCode"] == product_code)
        return sales + production

    def last_sale_date(self, product_code, as_at=None):
        last = None
        for so in self.sales_orders:
            if so["OrderStatus"] == "Completed" and (as_at is None or so["CompletedDate"] <= as_at):
                if any(l["ProductCode"] == product_code for l in so["Lines"]):
                    last = so["CompletedDate"]
        return last

    # ------------------------------------------------------------ simulation

    def _simulate(self):
        day = self.start
        pending_receipts = []  # POs awaiting receipt

        self._opening_balance(day)
        while day <= self.today:
            month_factor = (1 + MONTHLY_INFLATION) ** _months_between(self.start, day)

            for po in [p for p in pending_receipts if p["ReceivedDate"] == day]:
                self._receive(po)
                pending_receipts.remove(po)

            self._produce(day)
            self._pos_sales(day, month_factor)
            if day.weekday() == 4:
                self._wholesale_order(day)
            if self.rng.random() < 0.1:
                self._catering_order(day)

            if (day + dt.timedelta(days=1)).day == 1:
                self._month_end_adjustments(day)

            for sup in self.suppliers.values():
                if day.weekday() in sup["OrderDays"]:
                    po = self._place_po(day, sup, month_factor)
                    if po:
                        pending_receipts.append(po)
            day += dt.timedelta(days=1)

        # What's in stock of each batch-tracked product, in two batches.
        warehouse = next(w["WarehouseCode"] for w in self.warehouses if w["IsDefault"])
        for code in sorted(BATCH_TRACKED):
            qty = math.floor(self._qty[code])
            first = math.ceil(qty * 0.6)
            for suffix, n, days in (("A", first, 5), ("B", qty - first, 12)):
                if n > 0:
                    self._add_batch(code, warehouse, f"{code}-{suffix}", n, self.today + dt.timedelta(days=days))

        # anything not yet received stays Placed (open on-order)
        for po in pending_receipts:
            po["OrderStatus"] = "Placed"
            po["ReceivedDate"] = None
            po["CompletedDate"] = None

        self._open_documents()

    def _opening_balance(self, day):
        lines = []
        for p in self.products.values():
            cover = self.suppliers[p["SupplierCode"]]["CoverDays"] if p["SupplierCode"] else 3
            qty = math.ceil(p["PlanUse"] * cover * 0.8) or 1
            lines.append((p["ProductCode"], qty, p["BaseCost"]))
        self._adjustment(day, "Opening Balance", [
            {"ProductCode": c, "Qty": q, "Value": round(q * cost, 2), "Comments": "Opening stock"}
            for c, q, cost in lines
        ])

    def _place_po(self, day, sup, month_factor):
        lines = []
        for p in self.products.values():
            if p["SupplierCode"] != sup["SupplierCode"]:
                continue
            target = p["PlanUse"] * sup["CoverDays"]
            position = self._qty[p["ProductCode"]] + self._on_order[p["ProductCode"]]
            if position >= target * 0.6:
                continue
            qty = max(1, math.ceil(target - position))
            price = round(p["BaseCost"] * month_factor * self.rng.uniform(0.97, 1.03), 2)
            lines.append({"ProductCode": p["ProductCode"], "OrderQuantity": qty, "UnitPrice": price,
                          "LineTotal": round(qty * price, 2)})
        if not lines:
            return None
        for l in lines:
            self._on_order[l["ProductCode"]] += l["OrderQuantity"]
        received = day + dt.timedelta(days=sup["LeadDays"])
        recent = (self.today - received).days <= 3
        po = {
            "Guid": self._guid(), "OrderNumber": self._next("PO"), "OrderDate": day,
            "RequiredDate": received, "ReceivedDate": received, "CompletedDate": received,
            "OrderStatus": "Receipted" if recent else "Complete",
            "SupplierCode": sup["SupplierCode"], "Lines": lines,
            "Freight": round(sup["Freight"] * self.rng.uniform(0.95, 1.1), 2),
        }
        po["SubTotal"] = round(sum(l["LineTotal"] for l in lines), 2)
        self.purchase_orders.append(po)
        return po

    def _receive(self, po):
        sub = po["SubTotal"] or 1
        for line in po["Lines"]:
            code = line["ProductCode"]
            freight_share = po["Freight"] * line["LineTotal"] / sub
            value = line["LineTotal"] + freight_share
            line["ReceiptQuantity"] = line["OrderQuantity"]
            line["LandedValue"] = round(value, 4)
            self._on_order[code] -= line["OrderQuantity"]
            self._move(po["ReceivedDate"], "Purchase", po["OrderNumber"], po["SupplierCode"],
                       code, line["OrderQuantity"], value)

    def _produce(self, day):
        """Make a batch of each house-made product that's running low, before the day's sales."""
        for bom in self.active_boms():
            made = self.products[bom["ProductCode"]]
            if self._qty[made["ProductCode"]] >= made["DailyUse"] * 1.5:
                continue
            qty = min(math.ceil(made["DailyUse"] * bom["BatchDays"]), self._buildable(bom))
            if qty >= 1:
                self._assemble(day, bom, qty)

    def _buildable(self, bom):
        return min(int(self._qty[l["ProductCode"]] / _per_unit(l)) for l in bom["Lines"])

    def _assemble(self, day, bom, qty, status="Completed", due=None):
        made = bom["ProductCode"]
        asm = {"Guid": self._guid(), "AssemblyNumber": self._next("ASM"), "ProductCode": made,
               "Quantity": qty, "AssemblyDate": day, "AssembleBy": due or day, "Status": status,
               "Lines": []}
        for l in bom["Lines"]:
            code = l["ProductCode"]
            line = {"ProductCode": code, "Quantity": round(l["Quantity"] * qty, 4),
                    "WastageQuantity": round(l["WastageQuantity"] * qty, 4)}
            if status == "Completed" and l["WastageQuantity"] and self.rng.random() < 0.3:
                # a messier batch than planned
                extra = round(l["Quantity"] * qty * self.rng.uniform(0.01, 0.06), 4)
                line["WastageQuantity"] = round(min(line["WastageQuantity"] + extra,
                                                    self._qty[code] - line["Quantity"]), 4)
            asm["Lines"].append(line)
        if status == "Completed":
            self._complete(asm, day)
        self.assemblies.append(asm)
        return asm

    def create_assembly(self, code, qty, assemble_by=None, comments=None, source=None, destination=None):
        """A new parked assembly with components from the product's bill of materials, or None
        if the product has no current bill of materials (isn't an assembled product).
        `source` and `destination` are warehouse codes (the default warehouse if not given)."""
        bom = next((b for b in self.active_boms() if b["ProductCode"] == code), None)
        if bom is None:
            return None
        default = next(w["WarehouseCode"] for w in self.warehouses if w["IsDefault"])
        asm = {"Guid": self._guid(), "AssemblyNumber": self._next("ASM"), "ProductCode": code,
               "Quantity": qty, "AssemblyDate": self.today, "AssembleBy": assemble_by or self.today,
               "Status": "Parked", "Comments": comments, "Modified": dt.date.today(),
               "SourceWarehouse": source or default, "DestinationWarehouse": destination or default,
               "Lines": [{"ProductCode": l["ProductCode"], "Quantity": round(l["Quantity"] * qty, 4),
                          "WastageQuantity": round(l["WastageQuantity"] * qty, 4)} for l in bom["Lines"]]}
        self.assemblies.append(asm)
        return asm

    def complete(self, asm):
        """Complete a parked assembly as it now stands (its quantities may have been edited),
        today. Returns the first component without enough stock, or None once done."""
        for line in asm["Lines"]:
            if self._qty[line["ProductCode"]] + 1e-9 < line["Quantity"] + line["WastageQuantity"]:
                return line["ProductCode"]
        # A batch-tracked component is taken from its batches soonest expiring first, and the
        # line says which (as Unleashed's assembly lines do once completed).
        for line in asm["Lines"]:
            if line["ProductCode"] in BATCH_TRACKED:
                need, used = line["Quantity"] + line["WastageQuantity"], []
                warehouse = asm.get("SourceWarehouse") or "GDN"
                for b in sorted((b for b in self.batches if b["ProductCode"] == line["ProductCode"]
                                 and b["WarehouseCode"] == warehouse and b["Quantity"] > 0),
                                key=lambda b: (b.get("ExpiryDate") or dt.date.max, b["Number"])):
                    take = min(need, b["Quantity"])
                    if take > 0:
                        b["Quantity"] -= take
                        used.append({"Number": b["Number"], "Quantity": take})
                        need -= take
                line["BatchNumbers"] = used
        self._complete(asm, self.today)
        asm["Modified"] = dt.date.today()  # Unleashed stamps changes with the real clock
        for b in asm.get("Batches") or []:
            self._add_batch(asm["ProductCode"], asm.get("DestinationWarehouse") or "GDN", b["Number"],
                            b["Quantity"], b.get("ExpiryDate"))
        return None

    # ------------------------------------------------------------ orders written through the API

    def next_number(self, prefix):
        return self._next(prefix)

    def lines_with_guids(self, doc):
        """A document's lines, each with a Guid (simulated ones get one from the document's)."""
        for i, line in enumerate(doc["Lines"], 1):
            line.setdefault("Guid", f"{doc['Guid'][:-4]}{i:04d}")
        return doc["Lines"]

    def sell(self, so):
        """Complete a sales order today: its stock goes out at average cost, from its batches
        for a batch-tracked product. Returns why it can't be, or None once done."""
        for line in so["Lines"]:
            code, qty = line["ProductCode"], line["OrderQuantity"]
            if self.stock_in(code, so.get("WarehouseCode") or self.default_warehouse)[0] + 1e-9 < qty:
                return f"Not enough stock of {code} to complete the order"
            if code in BATCH_TRACKED:
                given = line.get("BatchNumbers") or []
                if abs(sum(b["Quantity"] for b in given) - qty) > 1e-9:
                    return f"Batch numbers are required for {code}"
                for b in given:
                    have = self._batch(code, so.get("WarehouseCode") or "GDN", b["Number"])
                    if have is None or have["Quantity"] + 1e-9 < b["Quantity"]:
                        return f"Batch {b['Number']} of {code} doesn't have {b['Quantity']:g}"
        for line in so["Lines"]:
            code, qty = line["ProductCode"], line["OrderQuantity"]
            avg = self._value[code] / self._qty[code] if self._qty[code] else 0.0
            line["AverageLandedPriceAtTimeOfSale"] = round(avg, 4)
            self._move(self.today, "Sale", so["OrderNumber"], so["CustomerCode"], code, -qty, -qty * avg,
                       so.get("WarehouseCode"))
            for b in line.get("BatchNumbers") or []:
                self._batch(code, so.get("WarehouseCode") or "GDN", b["Number"])["Quantity"] -= b["Quantity"]
        so["OrderStatus"], so["CompletedDate"], so["Modified"] = "Completed", self.today, dt.date.today()
        return None

    def receive(self, po, complete=False):
        """Receipt each line's ReceiptQuantity not yet received (all of it when completing),
        today, at its unit price, with its pending batches. Returns why it can't be, or None."""
        lines = self.lines_with_guids(po)
        for line in lines:
            want = line["OrderQuantity"] if complete and line.get("ReceiptQuantity") is None \
                else (line.get("ReceiptQuantity") or 0)
            new = want - (line.get("Received") or 0)
            if line["ProductCode"] in BATCH_TRACKED and new > 1e-9 and abs(
                    sum(b["Quantity"] for b in line.get("PendingBatchNumbers") or []) - new) > 1e-9:
                return f"Batch numbers are required for {line['ProductCode']}"
        for line in lines:
            want = line["OrderQuantity"] if complete and line.get("ReceiptQuantity") is None \
                else (line.get("ReceiptQuantity") or 0)
            new = want - (line.get("Received") or 0)
            if new > 1e-9 and self.products[line["ProductCode"]].get("NonStock"):  # a charge: no stock
                line["Received"] = line["ReceiptQuantity"] = want
            elif new > 1e-9:
                code = line["ProductCode"]
                rate = line.get("Rate") or 1  # the line is in its purchasing unit: stock moves in stock units
                self._move(self.today, "Purchase", po["OrderNumber"], po["SupplierCode"], code, new * rate,
                           new * line["UnitPrice"], po.get("WarehouseCode"))
                if not po.get("FromApi"):  # one placed through the API counts what's still to arrive itself
                    self._on_order[code] -= new * rate
                for b in line.get("PendingBatchNumbers") or []:
                    self._add_batch(code, po.get("WarehouseCode") or "GDN", b["Number"], b["Quantity"],
                                    b.get("ExpiryDate"))
                line["BatchNumbers"] = (line.get("BatchNumbers") or []) + list(line.get("PendingBatchNumbers") or [])
                line["PendingBatchNumbers"] = []
                line["Received"] = want
                line["ReceiptQuantity"] = want
        po["ReceivedDate"] = self.today
        po["OrderStatus"] = "Complete" if complete else "Receipted"
        if complete:
            po["CompletedDate"] = self.today
        po["Modified"] = dt.date.today()
        return None

    def average_cost(self, code):
        return self._value[code] / self._qty[code] if self._qty[code] else self.products[code]["BaseCost"] or 0.0

    def stock_qty(self, code):
        return self._qty[code]

    def move_stock(self, day, kind, number, party, code, qty, value, warehouse=None):
        self._move(day, kind, number, party, code, qty, value, warehouse)

    def par_levels(self, code):
        """(minimum, maximum) stock level of a bought product; (None, None) for one made in-house
        or not stocked."""
        p = self.products[code]
        if p.get("NonStock"):
            return None, None
        if not p.get("SupplierCode"):  # made here: two days' use at least, four at most
            low = math.ceil(p["DailyUse"] * 2) or 1
            return float(low), float(max(math.ceil(p["DailyUse"] * 4), low + 1))
        sup = self.suppliers[p["SupplierCode"]]
        low = math.ceil(p["PlanUse"] * sup["LeadDays"] * 2) or 1
        return float(low), float(max(math.ceil(p["PlanUse"] * sup["CoverDays"]), low + 1))

    def count_stock(self, day, counted, warehouse=None, completed=True):
        """A stock count done in Unleashed: `counted` {product code: quantity counted}. Completed,
        each product's stock moves to what was counted, at its average cost (no adjustment is made).
        Returns the count."""
        warehouse = warehouse or self.default_warehouse
        number = f"ST-{len(self.stock_counts) + 1:08d}"
        count = {"Guid": self._guid(), "StockTakeCode": number, "StockTakeName": f"Count {number}",
                 "CountDate": day, "CompletedDate": day if completed else None,
                 "Status": "Completed" if completed else "Active", "WarehouseCode": warehouse, "Lines": [],
                 "Modified": dt.date.today()}  # Unleashed stamps changes with the real clock
        for i, (code, qty) in enumerate(counted.items(), 1):
            on_hand = self.stock_in(code, warehouse) if warehouse != self.default_warehouse else self._qty[code]
            avg = self.average_cost(code)
            count["Lines"].append({"Guid": self._guid(), "LineNumber": i, "ProductCode": code,
                                   "OnHandQuantity": on_hand, "AvailableQuantity": on_hand,
                                   "CountQuantity": qty, "AverageLandPriceAtTimeOfStockTake": round(avg, 4)})
            if completed and abs(qty - on_hand) > 1e-9:
                self._move(day, "Stock count", number, warehouse, code, qty - on_hand, (qty - on_hand) * avg, warehouse)
        self.stock_counts.append(count)
        return count

    def shift_stock(self, day, code, qty, source, destination):
        """Move `qty` of a product between warehouses (its total stock and value unchanged)."""
        for wh, moved in ((source, -qty), (destination, qty)):
            if wh != self.default_warehouse:
                self.wh_moves.append((day, wh, code, moved))

    def find_batch(self, code, warehouse, number):
        return self._batch(code, warehouse, number)

    def add_batch(self, code, warehouse, number, qty, expiry):
        self._add_batch(code, warehouse, number, qty, expiry)

    def _batch(self, code, warehouse, number):
        return next((b for b in self.batches if b["ProductCode"] == code and b["WarehouseCode"] == warehouse
                     and b["Number"] == number), None)

    def _add_batch(self, code, warehouse, number, qty, expiry):
        found = self._batch(code, warehouse, number)
        if found:
            found["Quantity"] += qty
            found["OriginalQty"] += qty
        else:
            self.batches.append({"Guid": str(uuid.uuid5(uuid.NAMESPACE_URL, f"batch:{code}:{warehouse}:{number}")),
                                 "Number": number, "ProductCode": code,
                                 "WarehouseCode": warehouse, "Quantity": float(qty), "OriginalQty": float(qty),
                                 "ExpiryDate": expiry})

    def _complete(self, asm, day):
        made, total = asm["ProductCode"], 0.0
        for line in asm["Lines"]:
            code = line["ProductCode"]
            used = line["Quantity"] + line["WastageQuantity"]
            avg = self._value[code] / self._qty[code] if self._qty[code] else 0.0
            self._move(day, "Assembly", asm["AssemblyNumber"], made, code, -used, -used * avg)
            line["UnitCost"] = round(avg, 4)
            total += used * avg
        self._move(day, "Assembly", asm["AssemblyNumber"], made, made, asm["Quantity"], total)
        asm["Status"], asm["AssemblyDate"] = "Completed", day

    def _pos_sales(self, day, month_factor):
        lines = []
        for p in self.products.values():
            want = _random_round(self.rng, p["DailyUse"] * WEEKDAY_FACTOR[day.weekday()]
                                 * self.rng.uniform(0.8, 1.2))
            qty = min(want, int(self._qty[p["ProductCode"]]))
            if qty > 0:
                lines.append((p["ProductCode"], qty, round(p["SellPrice"] * month_factor, 2)))
        if lines:
            self._sale(day, "GDN-POS", lines)

    def _wholesale_order(self, day):
        qty = min(self.rng.randint(1, 3), int(self._qty["COF-ESP-5LB"]))
        if qty > 0:
            self._sale(day, "WHSL-01", [("COF-ESP-5LB", qty, 120.00)])

    def _catering_order(self, day):
        lines = []
        for code, q, price in (("COF-ESP-5LB", 1, 150.00), ("MILK-OAT-QT", 4, 9.50),
                               ("CUP-12-HOT", 1, 180.00)):
            if self._qty[code] >= q:
                lines.append((code, q, price))
        if lines:
            self._sale(day, "CATER-01", lines)

    def _sale(self, day, customer, lines, status="Completed"):
        so_lines = []
        for code, qty, price in lines:
            avg = self._value[code] / self._qty[code] if self._qty[code] else 0.0
            so_lines.append({"ProductCode": code, "OrderQuantity": qty, "UnitPrice": price,
                             "LineTotal": round(qty * price, 2),
                             "AverageLandedPriceAtTimeOfSale": round(avg, 4)})
        so = {
            "Guid": self._guid(), "OrderNumber": self._next("SO"), "OrderDate": day,
            "RequiredDate": day, "CompletedDate": day if status == "Completed" else None,
            "OrderStatus": status, "CustomerCode": customer, "Lines": so_lines,
        }
        so["SubTotal"] = round(sum(l["LineTotal"] for l in so_lines), 2)
        self.sales_orders.append(so)
        if status == "Completed":
            for line in so_lines:
                code, qty = line["ProductCode"], line["OrderQuantity"]
                avg = self._value[code] / self._qty[code]
                self._move(day, "Sale", so["OrderNumber"], customer, code, -qty, -qty * avg)
        return so

    def _month_end_adjustments(self, day):
        lines = []
        for p in self.products.values():
            code = p["ProductCode"]
            if p["ProductGroup"] == "Dairy":
                qty = min(self.rng.randint(0, 3), int(self._qty[code]))
                reason = "Spoilage"
            elif self.rng.random() < 0.25:
                qty = min(1, int(self._qty[code]))
                reason = "Stocktake variance"
            else:
                continue
            if qty > 0:
                avg = self._value[code] / self._qty[code]
                lines.append({"ProductCode": code, "Qty": -qty, "Value": -qty * avg,
                              "Comments": reason})
        if lines:
            self._adjustment(day, "Month-end stocktake", lines)

    def _adjustment(self, day, reason, lines):
        sa = {"Guid": self._guid(), "AdjustmentNumber": self._next("SA"), "AdjustmentDate": day,
              "AdjustmentReason": reason, "Status": "Completed", "Lines": []}
        for l in lines:
            code = l["ProductCode"]
            self._move(day, "Adjustment", sa["AdjustmentNumber"], reason, code, l["Qty"], l["Value"])
            # As Unleashed gives them: the signed change in quantity and in value (its API reference's
            # "Lost 2 somewhere" line is NewQuantity -2, NewActualValue -18.884). There are no other
            # change fields.
            sa["Lines"].append({"ProductCode": code, "NewQuantity": l["Qty"],
                                "NewActualValue": round(l["Value"], 4),
                                "Comments": l["Comments"]})
        self.stock_adjustments.append(sa)

    def _open_documents(self):
        """A parked PO draft and an open wholesale order, for realism."""
        sup = self.suppliers["SUP-ROAST"]
        lines = [{"ProductCode": "COF-ESP-5LB", "OrderQuantity": 6, "UnitPrice": 44.00,
                  "LineTotal": 264.00}]
        self.purchase_orders.append({
            "Guid": self._guid(), "OrderNumber": self._next("PO"), "OrderDate": self.today,
            "RequiredDate": self.today + dt.timedelta(days=sup["LeadDays"]),
            "ReceivedDate": None, "CompletedDate": None, "OrderStatus": "Parked",
            "SupplierCode": sup["SupplierCode"], "Lines": lines, "Freight": 22.50, "SubTotal": 264.00,
        })
        self._sale(self.today, "WHSL-01", [("COF-ESP-5LB", 2, 120.00)], status="Placed")
        # A deleted adjustment: never moved stock and carries no change fields.
        self.stock_adjustments.append({
            "Guid": self._guid(), "AdjustmentNumber": self._next("SA"),
            "AdjustmentDate": self.today - dt.timedelta(days=2), "AdjustmentReason": "Entered in error",
            "Status": "Deleted",
            "Lines": [{"ProductCode": "MILK-WHL-GAL", "NewQuantity": 0, "NewActualValue": 0.0,
                       "Comments": "Wrong product"}],
        })
        # Planned production: the next batch of each product, an overdue catering batch
        # that needs more matcha than is in stock, and a cancelled one.
        boms = {b["ProductCode"]: b for b in self.active_boms()}
        for i, bom in enumerate(boms.values(), 1):
            made = self.products[bom["ProductCode"]]
            self._assemble(self.today, bom, math.ceil(made["DailyUse"] * bom["BatchDays"]),
                           status="Parked", due=self.today + dt.timedelta(days=i))
        self._assemble(self.today - dt.timedelta(days=4), boms["MATCHA-QT"], 60, status="Parked",
                       due=self.today - dt.timedelta(days=1))
        self._assemble(self.today - dt.timedelta(days=6), boms["CB-CONC-GAL"], 5, status="Deleted")

    # ------------------------------------------------------------ primitives

    def _move(self, day, kind, number, party, code, qty, value, warehouse=None):
        if warehouse and warehouse != self.default_warehouse:
            self.wh_moves.append((day, warehouse, code, qty))
        self._qty[code] += qty
        self._value[code] += value
        if abs(self._qty[code]) < 1e-9:
            self._qty[code], self._value[code] = 0.0, 0.0
        ords, qtys, vals = self._snap[code]
        ords.append(day.toordinal())
        qtys.append(self._qty[code])
        vals.append(self._value[code])
        self.ledger.append({"Date": day, "Type": kind, "Number": number, "Party": party,
                            "ProductCode": code, "Quantity": qty, "Value": value,
                            "QtyAfter": self._qty[code], "ValueAfter": self._value[code]})

    def _bom(self, number, code, lines, batch_days, obsolete=False):
        return {"Guid": self._guid(), "BillNumber": number, "ProductCode": code,
                "BatchDays": batch_days, "Obsolete": obsolete,
                "Lines": [{"ProductCode": c, "Quantity": q, "WastageQuantity": w} for c, q, w in lines]}

    def _next(self, prefix):
        self._seq[prefix] = self._seq.get(prefix, 0) + 1
        return f"{prefix}-{self._seq[prefix]:08d}"

    def _guid(self):
        return str(uuid.UUID(int=self.rng.getrandbits(128), version=4))


def _per_unit(bom_line):
    """Component used per unit made, wastage included."""
    return bom_line["Quantity"] + bom_line["WastageQuantity"]


def _random_round(rng, x):
    base = int(x)
    return base + (1 if rng.random() < x - base else 0)


def _add_months(d, n):
    m = d.month - 1 + n
    return d.replace(year=d.year + m // 12, month=m % 12 + 1, day=1)


def _months_between(a, b):
    return (b.year - a.year) * 12 + (b.month - a.month)
