"""The WMS ledger: where in each warehouse the stock is, and in what state.

Unleashed stays the system of record for stock by warehouse, product and batch (with its costs).
Core keeps this ledger under it, by location and status, and it always adds up to Unleashed's
numbers: wms_ops.reconcile parks any difference in the warehouse's UNASSIGNED location.

Statuses: available (can be allocated and picked), inbound (received, not put away), hold (quality
hold: never allocated or picked; Unleashed still counts it as available) and staged (picked,
waiting in OUTBOUND to go). A balance's `allocated` is the part promised to sales orders.

Every movement goes through Ledger.post: one database transaction, each decrease a conditional
UPDATE that only takes what's there (nothing goes below zero, nor below what's allocated, even
with two people at it at once), every movement written to wms_transactions, which is never
changed. A form carries a submission key, and a key posts once.
"""
import datetime as dt
import json

from unleashed.store import utc_now

EPS = 1e-6
STATUSES = ("available", "inbound", "hold", "staged")
STATUS_NAMES = {"available": "Available", "inbound": "Inbound (not put away)", "hold": "Quality hold",
                "staged": "Picked, staged"}
KINDS = ("storage", "inbound", "outbound", "unassigned")
KIND_NAMES = {"storage": "Storage", "inbound": "Inbound staging", "outbound": "Outbound staging",
              "unassigned": "Unassigned"}
# Every warehouse has one of each, made when its ledger starts.
SYSTEM_LOCATIONS = {"inbound": ("INBOUND", "Receiving: stock received, waiting to be put away"),
                    "outbound": ("OUTBOUND", "Picked stock waiting to go out"),
                    "unassigned": ("UNASSIGNED", "Stock whose place isn't known yet: locate it")}
LOCATION_FIELDS = ("code", "barcode", "description", "zone", "aisle", "rack", "level", "bin", "kind", "condition",
                   "pick_sequence", "active")


class WmsError(Exception):
    """Why something can't be done, in words for the person doing it."""


def fmt(x):
    return f"{x:g}" if x is not None else ""


class Ledger:
    def __init__(self, db):
        self.db = db

    # ------------------------------------------------------------ warehouses

    def started(self):
        """{warehouse: {"started_at", "started_by", "reconciled_at", "result"}}."""
        return {r["warehouse"]: dict(r, result=json.loads(r["reconcile_result"] or "null"))
                for r in self.db.query("SELECT * FROM wms_warehouses")}

    def is_started(self, warehouse):
        return bool(warehouse) and bool(self.db.query("SELECT 1 FROM wms_warehouses WHERE warehouse = ?", (warehouse,)))

    def reconciled(self, warehouse, result):
        self.db.execute("UPDATE wms_warehouses SET reconciled_at = ?, reconcile_result = ? WHERE warehouse = ?",
                        (utc_now(), json.dumps(result), warehouse))

    # ------------------------------------------------------------ locations

    def locations(self, warehouse=None, kind=None, active_only=False):
        sql, args = "SELECT * FROM wms_locations WHERE 1 = 1", []
        if warehouse:
            sql += " AND warehouse = ?"
            args.append(warehouse)
        if kind:
            sql += " AND kind = ?"
            args.append(kind)
        if active_only:
            sql += " AND active = 1"
        rows = self.db.query(sql, args)
        return sorted(rows, key=lambda r: (r["warehouse"], KINDS.index(r["kind"]) if r["kind"] in KINDS else 9,
                                           r["pick_sequence"], r["code"].lower()))

    def location(self, location_id):
        rows = self.db.query("SELECT * FROM wms_locations WHERE id = ?", (location_id,))
        return rows[0] if rows else None

    def system_location(self, warehouse, kind, conn=None):
        """The warehouse's INBOUND, OUTBOUND or UNASSIGNED location (made if it isn't there)."""
        code, description = SYSTEM_LOCATIONS[kind]
        run = conn.query if conn else self.db.query
        rows = run("SELECT * FROM wms_locations WHERE warehouse = ? AND kind = ? ORDER BY id", (warehouse, kind))
        if rows:
            return rows[0]
        now = utc_now()
        sequence = {"inbound": 0, "outbound": 99999, "unassigned": 99998}[kind]
        execute = conn.execute if conn else self.db.execute
        execute("INSERT INTO wms_locations (warehouse, code, barcode, description, kind, pick_sequence, active,"
                " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)",
                (warehouse, code, f"{warehouse}-{code}", description, kind, sequence, now, now))
        return run("SELECT * FROM wms_locations WHERE warehouse = ? AND kind = ? ORDER BY id", (warehouse, kind))[0]

    def find_location(self, warehouse, scanned):
        """The location a scan (its barcode) or typed code names in `warehouse`, or None."""
        text = (scanned or "").strip().lower()
        if not text:
            return None
        return next((l for l in self.locations(warehouse)
                     if text in (l["barcode"].lower(), l["code"].lower())), None)

    def save_location(self, location_id, warehouse, fields):
        """Make (`location_id` None) or change a location; returns its id."""
        code = " ".join((fields.get("code") or "").split()).upper()
        if not code:
            raise WmsError("Give the location a code, e.g. A-01-02.")
        if len(code) > 40:
            raise WmsError("A location code can be 40 characters at most.")
        if any(not 32 <= ord(c) <= 126 for c in code):
            raise WmsError("A location code can only have letters, digits and punctuation, so its barcode prints.")
        barcode = " ".join((fields.get("barcode") or "").split()) or f"{warehouse}-{code}"
        if any(not 32 <= ord(c) <= 126 for c in barcode) or len(barcode) > 60:
            raise WmsError("A barcode can only have letters, digits and punctuation (60 at most).")
        kind = fields.get("kind") or "storage"
        if kind not in KINDS:
            raise WmsError("Choose what kind of location it is.")
        current = self.location(location_id) if location_id else None
        if location_id and current is None:
            raise WmsError("That location isn't there any more.")
        if current and kind != current["kind"]:
            raise WmsError("A location's kind can't change: INBOUND, OUTBOUND and UNASSIGNED stay what they are.")
        if not current and kind != "storage":
            raise WmsError("New locations are storage; INBOUND, OUTBOUND and UNASSIGNED are made with the ledger.")
        for other in self.locations(warehouse):
            if other["id"] == location_id:
                continue
            if other["code"].lower() == code.lower():
                raise WmsError(f"{warehouse} already has a location {other['code']}.")
            if other["barcode"].lower() == barcode.lower():
                raise WmsError(f"Location {other['code']} already has the barcode {barcode}.")
        try:
            sequence = int(fields.get("pick_sequence") or 0)
        except (TypeError, ValueError):
            raise WmsError("The pick sequence is a whole number: the order locations are walked in when picking.")
        active = bool(fields.get("active", True))
        if current and not active and self.db.query(
                "SELECT 1 FROM wms_balances WHERE location_id = ? AND (qty > ? OR allocated > ?)", (location_id, EPS, EPS)):
            raise WmsError(f"{current['code']} still holds stock: move it out before making it inactive.")
        if current and current["kind"] != "storage" and not active:
            raise WmsError(f"{current['code']} is a system location and stays active.")
        values = {"code": code, "barcode": barcode, "description": (fields.get("description") or "").strip()[:200] or None,
                  **{k: (fields.get(k) or "").strip()[:30] or None for k in ("zone", "aisle", "rack", "level", "bin")},
                  "condition": (fields.get("condition") or "").strip()[:30] or None,
                  "kind": kind, "pick_sequence": sequence, "active": 1 if active else 0}
        now = utc_now()
        if current:
            sets = ", ".join(f"{k} = ?" for k in values)
            self.db.execute(f"UPDATE wms_locations SET {sets}, updated_at = ? WHERE id = ?",
                            (*values.values(), now, location_id))
            return location_id
        cols = ", ".join(values)
        return self.db.query(
            f"INSERT INTO wms_locations (warehouse, {cols}, created_at, updated_at) VALUES (?, {', '.join('?' * len(values))},"
            " ?, ?) RETURNING id", (warehouse, *values.values(), now, now))[0]["id"]

    # ------------------------------------------------------------ balances

    def balances(self, warehouse=None, product=None, batch=None, location_id=None, status=None, kind=None):
        """Balance rows with their location's code, kind and pick sequence; empty ones left out."""
        sql = ("SELECT b.*, l.warehouse, l.code AS location, l.kind, l.pick_sequence, l.barcode"
               " FROM wms_balances b JOIN wms_locations l ON l.id = b.location_id WHERE (b.qty > ? OR b.allocated > ?)")
        args = [EPS, EPS]
        for column, value in (("l.warehouse", warehouse), ("b.product_code", product), ("b.batch", batch),
                              ("b.location_id", location_id), ("b.status", status), ("l.kind", kind)):
            if value is not None and value != "":
                sql += f" AND {column} = ?"
                args.append(value)
        rows = self.db.query(sql, args)
        return sorted(rows, key=lambda r: (r["warehouse"], r["pick_sequence"], r["location"], r["product_code"],
                                           r["expiry"] or "9999", r["batch"]))

    def totals(self, warehouse):
        """{(product code, batch): quantity in the warehouse, every status}."""
        out = {}
        for r in self.balances(warehouse=warehouse):
            key = (r["product_code"], r["batch"])
            out[key] = out.get(key, 0.0) + r["qty"]
        return out

    # ------------------------------------------------------------ posting

    def post(self, moves, by, submission=None, conn=None):
        """Post `moves` in one transaction; returns their transaction ids, or None when
        `submission` was posted already. A move: {"kind", "warehouse", "product_code", "batch",
        "qty", "from": (location id, status) or None, "to": (location id, status) or None,
        "unallocate": how much of the qty was allocated at "from" (default 0), "allocate": how
        much arrives allocated at "to" (default 0), "expiry", "received_at", "ref_type",
        "ref_number", "note", "reverses"}. Raises WmsError, changing nothing, if a "from" hasn't
        the stock."""
        if conn is None:
            with self.db.connect() as conn:
                return self.post(moves, by, submission, conn)
        now = utc_now()
        if submission and not conn.execute("INSERT INTO wms_submissions (key, at) VALUES (?, ?) ON CONFLICT (key) DO NOTHING",
                                           (submission, now)):
            return None
        ids = []
        for m in moves:
            qty = round(float(m["qty"]), 6)
            if qty <= EPS:
                raise WmsError(f"Enter how much {m['product_code']} moves.")
            batch = m.get("batch") or ""
            expiry, received = m.get("expiry"), m.get("received_at")
            if m.get("from"):
                location_id, status = m["from"]
                unallocate = round(float(m.get("unallocate") or 0), 6)
                found = conn.query("SELECT * FROM wms_balances WHERE location_id = ? AND product_code = ? AND batch = ?"
                                   " AND status = ?", (location_id, m["product_code"], batch, status))
                taken = conn.execute(
                    "UPDATE wms_balances SET qty = qty - ?, allocated = allocated - ?, updated_at = ? WHERE location_id = ?"
                    " AND product_code = ? AND batch = ? AND status = ? AND qty >= ? AND allocated >= ?"
                    " AND (qty - ?) - (allocated - ?) >= ?",
                    (qty, unallocate, now, location_id, m["product_code"], batch, status, qty - EPS, unallocate - EPS,
                     qty, unallocate, -EPS))
                if not taken:
                    have = found[0] if found else None
                    where = self._name(conn, location_id)
                    free = (have["qty"] - have["allocated"] + unallocate) if have else 0
                    raise WmsError(f"{where} has only {fmt(max(free, 0))} of {m['product_code']}"
                                   f"{' batch ' + batch if batch else ''} {STATUS_NAMES.get(status, status).lower()}"
                                   f"{' free to move' if have and have['allocated'] > EPS else ''}, not {fmt(qty)}.")
                if found:
                    expiry, received = expiry or found[0]["expiry"], received or found[0]["received_at"]
                conn.execute("DELETE FROM wms_balances WHERE location_id = ? AND product_code = ? AND batch = ?"
                             " AND status = ? AND qty <= ? AND allocated <= ?",
                             (location_id, m["product_code"], batch, status, EPS, EPS))
            if m.get("to"):
                location_id, status = m["to"]
                if status not in STATUSES:
                    raise WmsError(f"{status} isn't a stock status.")
                conn.execute(
                    "INSERT INTO wms_balances (location_id, product_code, batch, status, qty, allocated, expiry, received_at,"
                    " updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (location_id, product_code, batch, status)"
                    " DO UPDATE SET qty = wms_balances.qty + excluded.qty, allocated = wms_balances.allocated + excluded.allocated,"
                    " expiry = COALESCE(wms_balances.expiry, excluded.expiry),"
                    " received_at = COALESCE(wms_balances.received_at, excluded.received_at), updated_at = excluded.updated_at",
                    (location_id, m["product_code"], batch, status, qty, round(float(m.get("allocate") or 0), 6),
                     expiry, received or now, now))
            ids.append(conn.query(
                "INSERT INTO wms_transactions (at, kind, warehouse, product_code, batch, qty, from_location, to_location,"
                " status_from, status_to, ref_type, ref_number, note, by_whom, submission, reverses)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                (now, m["kind"], m["warehouse"], m["product_code"], batch, qty,
                 m["from"][0] if m.get("from") else None, m["to"][0] if m.get("to") else None,
                 m["from"][1] if m.get("from") else None, m["to"][1] if m.get("to") else None,
                 m.get("ref_type"), m.get("ref_number"), (m.get("note") or None) and m["note"][:500], by, submission,
                 m.get("reverses")))[0]["id"])
        return ids

    @staticmethod
    def _name(conn, location_id):
        rows = conn.query("SELECT code FROM wms_locations WHERE id = ?", (location_id,))
        return rows[0]["code"] if rows else "That location"

    def transactions(self, warehouse=None, product=None, batch=None, location_id=None, kind=None, ref=None,
                     start=None, end=None, limit=500):
        sql, args = "SELECT * FROM wms_transactions WHERE 1 = 1", []
        for column, value in (("warehouse", warehouse), ("product_code", product), ("batch", batch), ("kind", kind)):
            if value:
                sql += f" AND {column} = ?"
                args.append(value)
        if location_id:
            sql += " AND (from_location = ? OR to_location = ?)"
            args += [location_id, location_id]
        if ref:
            sql += " AND ref_number = ?"
            args.append(ref)
        if start:
            sql += " AND at >= ?"
            args.append(start.isoformat())
        if end:
            sql += " AND at < ?"
            args.append((end + dt.timedelta(days=1)).isoformat())
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(int(limit))
        return self.db.query(sql, args)

    def location_codes(self):
        return {l["id"]: l["code"] for l in self.db.query("SELECT id, code FROM wms_locations")}

    # ------------------------------------------------------------ put-away

    def add_putaway(self, conn, warehouse, product, batch, qty, from_location, ref_type, ref_number, by):
        conn.execute("INSERT INTO wms_tasks (warehouse, product_code, batch, qty, from_location, status, ref_type, ref_number,"
                     " created_at, created_by) VALUES (?, ?, ?, ?, ?, 'open', ?, ?, ?, ?)",
                     (warehouse, product, batch or "", qty, from_location, ref_type, ref_number, utc_now(), by))

    def tasks(self, warehouse=None, status="open"):
        sql, args = "SELECT * FROM wms_tasks WHERE 1 = 1", []
        if warehouse:
            sql += " AND warehouse = ?"
            args.append(warehouse)
        if status:
            sql += " AND status = ?"
            args.append(status)
        return self.db.query(sql + " ORDER BY id", args)

    def task(self, task_id):
        rows = self.db.query("SELECT * FROM wms_tasks WHERE id = ?", (task_id,))
        return rows[0] if rows else None

    def put_away(self, task_id, location, qty, by, submission=None):
        """Move `qty` of a put-away task from inbound staging into storage `location`: available
        there (or still on hold, if it was held). Returns the task as it is now."""
        task = self.task(task_id)
        if task is None or task["status"] != "open":
            raise WmsError("That put-away is done already.")
        if location["warehouse"] != task["warehouse"] or location["kind"] != "storage" or not location["active"]:
            raise WmsError(f"{location['code']} isn't an active storage location in {task['warehouse']}.")
        left = task["qty"] - task["done_qty"]
        if qty <= EPS or qty > left + EPS:
            raise WmsError(f"Put away between 0 and the {fmt(left)} left.")
        with self.db.connect() as conn:
            have = {r["status"]: r["qty"] for r in conn.query(
                "SELECT status, qty FROM wms_balances WHERE location_id = ? AND product_code = ? AND batch = ?",
                (task["from_location"], task["product_code"], task["batch"]))}
            # Stock on quality hold goes into storage still on hold; it's released from there.
            status_from = "inbound" if have.get("inbound", 0) >= qty - EPS or not have.get("hold") else "hold"
            done = self.post([{"kind": "putaway", "warehouse": task["warehouse"], "product_code": task["product_code"],
                               "batch": task["batch"], "qty": qty, "from": (task["from_location"], status_from),
                               "to": (location["id"], "available" if status_from == "inbound" else "hold"),
                               "ref_type": task["ref_type"], "ref_number": task["ref_number"],
                               "note": f"Put-away task {task_id}"}], by, submission, conn)
            if done is None:
                return self.task(task_id)
            finished = task["done_qty"] + qty >= task["qty"] - EPS
            conn.execute("UPDATE wms_tasks SET done_qty = done_qty + ?, status = ?, done_at = ?, done_by = ? WHERE id = ?",
                         (qty, "done" if finished else "open", utc_now() if finished else None, by if finished else None,
                          task_id))
        return self.task(task_id)

    def suggest(self, warehouse, product):
        """Where to put `product` away: a storage location already holding it (fewest steps
        first), else the first empty one."""
        holding = [b for b in self.balances(warehouse=warehouse, product=product, kind="storage")]
        if holding:
            best = min(holding, key=lambda b: b["pick_sequence"])
            return self.location(best["location_id"])
        used = {b["location_id"] for b in self.balances(warehouse=warehouse, kind="storage")}
        return next((l for l in self.locations(warehouse, kind="storage", active_only=True) if l["id"] not in used), None)

    # ------------------------------------------------------------ sales orders, allocations, picks

    def order(self, number):
        rows = self.db.query("SELECT * FROM wms_orders WHERE order_number = ?", (number,))
        return dict(rows[0], shortages=json.loads(rows[0]["shortages"] or "[]")) if rows else None

    def orders(self, warehouse=None, statuses=None):
        sql, args = "SELECT * FROM wms_orders WHERE 1 = 1", []
        if warehouse:
            sql += " AND warehouse = ?"
            args.append(warehouse)
        rows = [dict(r, shortages=json.loads(r["shortages"] or "[]")) for r in self.db.query(sql + " ORDER BY released_at", args)]
        return [r for r in rows if not statuses or r["status"] in statuses]

    def allocations(self, order_number=None, pick_list_id=None, statuses=None):
        sql = ("SELECT a.*, l.code AS location, l.barcode, l.pick_sequence FROM wms_allocations a"
               " JOIN wms_locations l ON l.id = a.location_id WHERE 1 = 1")
        args = []
        if order_number:
            sql += " AND a.order_number = ?"
            args.append(order_number)
        if pick_list_id:
            sql += " AND a.pick_list_id = ?"
            args.append(pick_list_id)
        rows = self.db.query(sql, args)
        rows = [r for r in rows if not statuses or r["status"] in statuses]
        return sorted(rows, key=lambda r: (r["pick_sequence"], r["location"], r["product_code"], r["batch"], r["id"]))

    def allocation(self, allocation_id):
        rows = self.allocations()
        return next((r for r in rows if r["id"] == allocation_id), None)

    def changes(self, order_number):
        return self.db.query("SELECT * FROM wms_allocation_changes WHERE order_number = ? ORDER BY id DESC", (order_number,))

    def _change(self, conn, order_number, allocation_id, change, detail, by):
        conn.execute("INSERT INTO wms_allocation_changes (order_number, allocation_id, change, detail, by_whom, at)"
                     " VALUES (?, ?, ?, ?, ?, ?)", (order_number, allocation_id, change, detail, by, utc_now()))

    def allocate(self, order, plan, shortages, by, conn=None):
        """Promise stock to a sales order: `order` {"number", "guid", "warehouse"}, `plan`
        [{"line_guid", "line_no", "product_code", "batch", "location_id", "qty"}] from available
        balances, `shortages` [{"product_code", "line_no", "short", "note"}]. One transaction;
        raises WmsError if the stock went in the meantime."""
        if conn is None:
            with self.db.connect() as conn:
                return self.allocate(order, plan, shortages, by, conn)
        now = utc_now()
        for p in plan:
            ok = conn.execute(
                "UPDATE wms_balances SET allocated = allocated + ?, updated_at = ? WHERE location_id = ? AND product_code = ?"
                " AND batch = ? AND status = 'available' AND qty - allocated >= ?",
                (p["qty"], now, p["location_id"], p["product_code"], p["batch"] or "", p["qty"] - EPS))
            if not ok:
                raise WmsError(f"{p['product_code']} at {self._name(conn, p['location_id'])} was taken in the meantime. "
                               "Release it again.")
            new_id = conn.query(
                "INSERT INTO wms_allocations (order_number, line_guid, line_no, warehouse, product_code, batch, location_id,"
                " qty, picked, status, created_at, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 'allocated', ?, ?)"
                " RETURNING id", (order["number"], p["line_guid"], p.get("line_no"), order["warehouse"], p["product_code"],
                                  p["batch"] or "", p["location_id"], p["qty"], now, by))[0]["id"]
            self._change(conn, order["number"], new_id, "allocated",
                         f"{fmt(p['qty'])} {p['product_code']}{' batch ' + p['batch'] if p['batch'] else ''} from "
                         f"{self._name(conn, p['location_id'])}", by)
        existing = conn.query("SELECT * FROM wms_orders WHERE order_number = ?", (order["number"],))
        if existing:
            conn.execute("UPDATE wms_orders SET status = 'released', shortages = ?, warehouse = ? WHERE order_number = ?",
                         (json.dumps(shortages), order["warehouse"], order["number"]))
        else:
            conn.execute("INSERT INTO wms_orders (order_number, order_guid, warehouse, status, shortages, released_at,"
                         " released_by) VALUES (?, ?, ?, 'released', ?, ?, ?)",
                         (order["number"], order["guid"], order["warehouse"], json.dumps(shortages), now, by))
        for s in shortages:
            conn.execute("INSERT INTO wms_exceptions (kind, warehouse, product_code, qty, ref_type, ref_number, note, status,"
                         " at, by_whom) VALUES ('shortage', ?, ?, ?, 'sale', ?, ?, 'open', ?, ?)",
                         (order["warehouse"], s["product_code"], s["short"], order["number"], s.get("note"), now, by))

    def unallocate(self, allocation_ids, by, why, conn=None):
        """Give back what isn't picked of these allocations (picked stock stays staged)."""
        if conn is None:
            with self.db.connect() as conn:
                return self.unallocate(allocation_ids, by, why, conn)
        now = utc_now()
        for a_id in allocation_ids:
            rows = conn.query("SELECT * FROM wms_allocations WHERE id = ?", (a_id,))
            if not rows or rows[0]["status"] not in ("allocated",):
                continue
            a = rows[0]
            rest = a["qty"] - a["picked"]
            if rest > EPS:
                conn.execute("UPDATE wms_balances SET allocated = MAX(allocated - ?, 0), updated_at = ? WHERE location_id = ?"
                             " AND product_code = ? AND batch = ? AND status = 'available'"
                             if conn.dialect == "sqlite" else
                             "UPDATE wms_balances SET allocated = GREATEST(allocated - ?, 0), updated_at = ? WHERE location_id = ?"
                             " AND product_code = ? AND batch = ? AND status = 'available'",
                             (rest, now, a["location_id"], a["product_code"], a["batch"]))
                conn.execute("DELETE FROM wms_balances WHERE location_id = ? AND product_code = ? AND batch = ?"
                             " AND status = 'available' AND qty <= ? AND allocated <= ?",
                             (a["location_id"], a["product_code"], a["batch"], EPS, EPS))
            if a["picked"] > EPS:
                conn.execute("UPDATE wms_allocations SET qty = picked, status = 'picked' WHERE id = ?", (a_id,))
            else:
                conn.execute("UPDATE wms_allocations SET status = 'released' WHERE id = ?", (a_id,))
            self._change(conn, a["order_number"], a_id, "released",
                         f"{fmt(rest)} {a['product_code']}{' batch ' + a['batch'] if a['batch'] else ''}: {why}", by)

    def pick(self, allocation_id, qty, by, submission=None, short_note=None):
        """Confirm `qty` picked of an allocation: from its location into OUTBOUND, staged. With
        `short_note`, what's left of it couldn't be found: it's given back and reported."""
        with self.db.connect() as conn:
            rows = conn.query("SELECT * FROM wms_allocations WHERE id = ?", (allocation_id,))
            if not rows or rows[0]["status"] != "allocated":
                raise WmsError("That pick is done already.")
            a = rows[0]
            left = a["qty"] - a["picked"]
            if qty < -EPS or qty > left + EPS:
                raise WmsError(f"Pick between 0 and the {fmt(left)} asked for.")
            if qty > EPS:
                outbound = self.system_location(a["warehouse"], "outbound", conn)
                done = self.post([{"kind": "pick", "warehouse": a["warehouse"], "product_code": a["product_code"],
                                   "batch": a["batch"], "qty": qty, "from": (a["location_id"], "available"),
                                   "unallocate": qty, "to": (outbound["id"], "staged"), "ref_type": "sale",
                                   "ref_number": a["order_number"], "note": f"Allocation {allocation_id}"}],
                                 by, submission, conn)
                if done is None:
                    return
                conn.execute("UPDATE wms_allocations SET picked = picked + ? WHERE id = ?", (qty, allocation_id))
                a = dict(a, picked=a["picked"] + qty)
            if a["picked"] >= a["qty"] - EPS:
                conn.execute("UPDATE wms_allocations SET status = 'picked' WHERE id = ?", (allocation_id,))
            elif short_note is not None:
                short = a["qty"] - a["picked"]
                self.unallocate([allocation_id], by, f"short pick: {short_note or 'not found'}", conn)
                conn.execute("INSERT INTO wms_exceptions (kind, warehouse, product_code, batch, location_id, qty, ref_type,"
                             " ref_number, note, status, at, by_whom) VALUES ('short pick', ?, ?, ?, ?, ?, 'sale', ?, ?,"
                             " 'open', ?, ?)", (a["warehouse"], a["product_code"], a["batch"], a["location_id"], short,
                                                a["order_number"], short_note or "Not found where it should be", utc_now(), by))
            self._order_progress(conn, a["order_number"])

    def unpick(self, order_number, by, submission=None):
        """Put an order's picked stock back where it came from, still allocated to it."""
        with self.db.connect() as conn:
            picked = [a for a in conn.query("SELECT * FROM wms_allocations WHERE order_number = ?", (order_number,))
                      if a["status"] in ("allocated", "picked") and a["picked"] > EPS]
            if not picked:
                raise WmsError(f"Nothing of {order_number} is picked.")
            moves = []
            for a in picked:
                outbound = self.system_location(a["warehouse"], "outbound", conn)
                moves.append({"kind": "unpick", "warehouse": a["warehouse"], "product_code": a["product_code"],
                              "batch": a["batch"], "qty": a["picked"], "from": (outbound["id"], "staged"),
                              "to": (a["location_id"], "available"), "allocate": a["picked"], "ref_type": "sale",
                              "ref_number": order_number, "note": f"Allocation {a['id']} put back"})
            if self.post(moves, by, submission, conn) is None:
                return
            for a in picked:
                conn.execute("UPDATE wms_allocations SET picked = 0, status = 'allocated' WHERE id = ?", (a["id"],))
                self._change(conn, order_number, a["id"], "unpicked", f"{fmt(a['picked'])} {a['product_code']} put back", by)
            self._order_progress(conn, order_number)

    def _order_progress(self, conn, order_number):
        rows = conn.query("SELECT status, picked FROM wms_allocations WHERE order_number = ?", (order_number,))
        live = [r for r in rows if r["status"] in ("allocated", "picked")]
        if not live:
            status = "released"
        elif all(r["status"] == "picked" for r in live):
            status = "staged"
        elif any(r["picked"] > EPS or r["status"] == "picked" for r in live):
            status = "picking"
        else:
            status = "released"
        conn.execute("UPDATE wms_orders SET status = ? WHERE order_number = ? AND status IN ('released', 'picking', 'staged')",
                     (status, order_number))

    def cancel_order(self, order_number, by, why):
        """Give back an order's allocations (nothing may be picked: unpick first)."""
        with self.db.connect() as conn:
            rows = conn.query("SELECT * FROM wms_allocations WHERE order_number = ?", (order_number,))
            if any(r["status"] in ("allocated", "picked") and r["picked"] > EPS for r in rows):
                raise WmsError(f"Some of {order_number} is picked: put it back first.")
            self.unallocate([r["id"] for r in rows if r["status"] == "allocated"], by, why, conn)
            conn.execute("UPDATE wms_orders SET status = 'cancelled' WHERE order_number = ?", (order_number,))

    def issued(self, order_number, by, backorder=None, conn=None):
        """The order went out: its staged stock leaves the ledger (Unleashed has taken it)."""
        if conn is None:
            with self.db.connect() as conn:
                return self.issued(order_number, by, backorder, conn)
        picked = [a for a in conn.query("SELECT * FROM wms_allocations WHERE order_number = ?", (order_number,))
                  if a["status"] in ("allocated", "picked") and a["picked"] > EPS]
        moves = []
        for a in picked:
            outbound = self.system_location(a["warehouse"], "outbound", conn)
            moves.append({"kind": "issue", "warehouse": a["warehouse"], "product_code": a["product_code"],
                          "batch": a["batch"], "qty": a["picked"], "from": (outbound["id"], "staged"),
                          "ref_type": "sale", "ref_number": order_number, "note": "Goods issued: completed in Unleashed"})
        if moves:
            self.post(moves, by, None, conn)
        self.unallocate([a["id"] for a in conn.query("SELECT id, status FROM wms_allocations WHERE order_number = ?",
                                                     (order_number,)) if a["status"] == "allocated"],
                        by, "not picked: went to the backorder" if backorder else "the order went out without it", conn)
        conn.execute("UPDATE wms_allocations SET status = 'issued' WHERE order_number = ? AND status = 'picked'",
                     (order_number,))
        conn.execute("UPDATE wms_orders SET status = 'issued', issued_at = ?, issued_by = ?, backorder = ? WHERE order_number = ?",
                     (utc_now(), by, backorder, order_number))

    def change_allocation(self, allocation_id, location_id, batch, by, why):
        """Move an unpicked allocation to another location (and batch) holding the stock."""
        with self.db.connect() as conn:
            rows = conn.query("SELECT * FROM wms_allocations WHERE id = ?", (allocation_id,))
            if not rows or rows[0]["status"] != "allocated" or rows[0]["picked"] > EPS:
                raise WmsError("Only an allocation nothing's been picked of can be moved.")
            a = rows[0]
            batch = a["batch"] if batch is None else batch
            if (location_id, batch) == (a["location_id"], a["batch"]):
                return
            ok = conn.execute(
                "UPDATE wms_balances SET allocated = allocated + ?, updated_at = ? WHERE location_id = ? AND product_code = ?"
                " AND batch = ? AND status = 'available' AND qty - allocated >= ?",
                (a["qty"], utc_now(), location_id, a["product_code"], batch, a["qty"] - EPS))
            if not ok:
                raise WmsError(f"{self._name(conn, location_id)} hasn't {fmt(a['qty'])} of {a['product_code']}"
                               f"{' batch ' + batch if batch else ''} free.")
            self.unallocate([allocation_id], by, f"moved: {why}", conn)
            new_id = conn.query(
                "INSERT INTO wms_allocations (order_number, line_guid, line_no, warehouse, product_code, batch, location_id,"
                " qty, picked, status, created_at, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 'allocated', ?, ?)"
                " RETURNING id", (a["order_number"], a["line_guid"], a["line_no"], a["warehouse"], a["product_code"], batch,
                                  location_id, a["qty"], utc_now(), by))[0]["id"]
            self._change(conn, a["order_number"], new_id, "changed",
                         f"{fmt(a['qty'])} {a['product_code']} now from {self._name(conn, location_id)}"
                         f"{' batch ' + batch if batch else ''} (was {self._name(conn, a['location_id'])}"
                         f"{' batch ' + a['batch'] if a['batch'] else ''}): {why}", by)

    def make_pick_list(self, warehouse, order_numbers, by):
        """A pick list of what's allocated and not on one yet for these orders; returns its id."""
        with self.db.connect() as conn:
            rows = [r for r in conn.query("SELECT id, order_number, status, pick_list_id FROM wms_allocations"
                                          " WHERE warehouse = ?", (warehouse,))
                    if r["order_number"] in order_numbers and r["status"] == "allocated" and not r["pick_list_id"]]
            if not rows:
                raise WmsError("Nothing's waiting to be picked on those orders.")
            list_id = conn.query("INSERT INTO wms_pick_lists (warehouse, status, created_at, created_by) VALUES (?, 'open', ?, ?)"
                                 " RETURNING id", (warehouse, utc_now(), by))[0]["id"]
            for r in rows:
                conn.execute("UPDATE wms_allocations SET pick_list_id = ? WHERE id = ?", (list_id, r["id"]))
        return list_id

    def pick_lists(self, warehouse=None, status=None):
        sql, args = "SELECT * FROM wms_pick_lists WHERE 1 = 1", []
        if warehouse:
            sql += " AND warehouse = ?"
            args.append(warehouse)
        if status:
            sql += " AND status = ?"
            args.append(status)
        return self.db.query(sql + " ORDER BY id DESC", args)

    def pick_list(self, list_id):
        rows = self.db.query("SELECT * FROM wms_pick_lists WHERE id = ?", (list_id,))
        return rows[0] if rows else None

    def close_pick_list_if_done(self, list_id):
        lines = self.allocations(pick_list_id=list_id)
        if lines and all(l["status"] != "allocated" for l in lines):
            self.db.execute("UPDATE wms_pick_lists SET status = 'done', done_at = ? WHERE id = ? AND status = 'open'",
                            (utc_now(), list_id))

    # ------------------------------------------------------------ exceptions

    def add_exception(self, kind, warehouse, note, by, product=None, batch=None, location_id=None, qty=None,
                      ref_type=None, ref_number=None, conn=None):
        execute = conn.execute if conn else self.db.execute
        execute("INSERT INTO wms_exceptions (kind, warehouse, product_code, batch, location_id, qty, ref_type, ref_number,"
                " note, status, at, by_whom) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)",
                (kind, warehouse, product, batch, location_id, qty, ref_type, ref_number, (note or "")[:1000], utc_now(), by))

    def exceptions(self, warehouse=None, status="open"):
        sql, args = "SELECT * FROM wms_exceptions WHERE 1 = 1", []
        if warehouse:
            sql += " AND warehouse = ?"
            args.append(warehouse)
        if status:
            sql += " AND status = ?"
            args.append(status)
        return self.db.query(sql + " ORDER BY id DESC LIMIT 500", args)

    def resolve(self, exception_id, by, resolution):
        self.db.execute("UPDATE wms_exceptions SET status = 'resolved', resolved_at = ?, resolved_by = ?, resolution = ?"
                        " WHERE id = ? AND status = 'open'", (utc_now(), by, (resolution or "")[:500] or None, exception_id))
