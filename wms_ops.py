"""The WMS against Unleashed: starting a warehouse's ledger, keeping it in step, and the sales
order flow (release and allocate, then goods issue), on top of the ledger in wms.py.

  start          the opening balances: what Unleashed holds now, into UNASSIGNED, to be located
  reconcile      the ledger against Unleashed (warehouse, product, batch), after every sync: more in
                 Unleashed goes to UNASSIGNED; less is taken from UNASSIGNED first, then staged stock,
                 then storage (first expiring first), and any taken from a real location or from
                 quality hold is reported as an exception
  received       a purchase order received in Core: into INBOUND (or on hold), with put-away tasks
  transferred    a warehouse transfer completed in Core: out of the source's locations, into the
                 destination's INBOUND with put-away tasks
  release        a sales order placed in Unleashed and its stock allocated, first expiring first
  issue          a picked order completed in Unleashed with the batches picked; one picked in part
                 is split first (what was picked goes, the rest becomes a backorder)

Decisions behind it (docs/WMS_PLAN.md): quality hold and inbound staging live in Core only, so
Unleashed still counts that stock as available; partial shipments split the order until the
Sales Shipments API is proven in the sandbox.
"""
import datetime as dt

from unleashed.client import UnleashedError, parse_date, writable
from unleashed.order_writes import (OPEN_SALES, OrderError, _get, batch_levels, complete_sales_order, create_sales_order,
                                    set_sales_batches, update_sales_order)
from wms import EPS, WmsError, fmt

SYSTEM_BY = "Reconciliation"


def _ext(app):
    return app.extensions["unleashed"]


def ledger(app):
    return app.extensions["wms"]


def _stock_codes(app):
    """{product code: product} of the products that hold stock (not charges, not non-diminishing)."""
    r = _ext(app)["reports"]
    charges = r.charge_codes()
    return {p["ProductCode"]: p for p in r.products() if p.get("ProductCode") and not p.get("NeverDiminishing")
            and p["ProductCode"].upper() not in charges}


def unleashed_stock(app, warehouse):
    """{(product code, batch): (quantity, expiry date or None)} Unleashed holds in `warehouse` now,
    by batch for a product tracked by batch (any part not in a batch under '')."""
    from unleashed.reports import Reports
    ext = _ext(app)
    client = ext["client"]
    if client is None:
        raise WmsError("Core isn't connected to Unleashed, so it can't read the stock.")
    client.clear_cache()
    products = _stock_codes(app)
    rows = Reports(client, today_fn=ext["today_fn"]).stock_on_hand(warehouse=warehouse)["rows"]
    qty = {}
    for r in rows:
        if r["product_code"] in products:  # asked for this warehouse only
            qty[r["product_code"]] = qty.get(r["product_code"], 0.0) + float(r["qty"] or 0)
    tracked = {c for c, p in products.items() if p.get("IsBatchTracked")}
    levels = batch_levels(client, tracked) if tracked else {}
    out = {}
    for (w, code, number), (q, expiry) in levels.items():
        if w == warehouse and q > EPS and number:
            d = parse_date(expiry) if expiry else None
            out[(code, number)] = (round(q, 6), d.isoformat() if d else None)
    for code, q in qty.items():
        in_batches = sum(v[0] for (c, _), v in out.items() if c == code) if code in tracked else 0.0
        rest = round(q - in_batches, 6)
        if abs(rest) > EPS:
            out[(code, "")] = (rest, None)
    return out


# ---------------------------------------------------------------- starting and reconciling

def start(app, warehouse, by):
    """Start the ledger in `warehouse`: its INBOUND, OUTBOUND and UNASSIGNED locations, and what
    Unleashed holds there now as opening balances in UNASSIGNED. Returns how many lines."""
    led = ledger(app)
    if led.is_started(warehouse):
        raise WmsError(f"{warehouse} has its ledger already.")
    stock = unleashed_stock(app, warehouse)
    with led.db.connect() as conn:
        for kind in ("inbound", "outbound", "unassigned"):
            led.system_location(warehouse, kind, conn)
        unassigned = led.system_location(warehouse, "unassigned", conn)
        moves = [{"kind": "opening", "warehouse": warehouse, "product_code": code, "batch": batch, "qty": q,
                  "to": (unassigned["id"], "available"), "expiry": expiry, "ref_type": "opening",
                  "note": "What Unleashed held when the ledger started"}
                 for (code, batch), (q, expiry) in sorted(stock.items()) if q > EPS]
        if moves:
            led.post(moves, by, None, conn)
        conn.execute("INSERT INTO wms_warehouses (warehouse, started_at, started_by) VALUES (?, ?, ?)",
                     (warehouse, dt.datetime.utcnow().isoformat(timespec="seconds"), by))
    return len(moves)


TAKE_ORDER = (("unassigned", "available"), ("outbound", "staged"), ("storage", "available"), ("inbound", "inbound"),
              ("storage", "hold"), ("inbound", "hold"))


def _takeable(led, warehouse, code, batch, order=TAKE_ORDER, today=None):
    """Balances stock can be taken from when it left without the WMS: in `order`, each first
    expiring first; only what isn't allocated."""
    rows = led.balances(warehouse=warehouse, product=code, batch=batch)
    out = []
    for kind, status in order:
        here = [r for r in rows if r["kind"] == kind and r["status"] == status and r["qty"] - r["allocated"] > EPS]
        out += sorted(here, key=lambda r: (r["expiry"] or "9999", r["received_at"] or "", r["pick_sequence"]))
    return out


def _take(led, warehouse, code, batch, qty, kind, by, ref_type, ref_number, note, order=TAKE_ORDER):
    """Take `qty` out of the ledger from wherever it can be found (see _takeable). Returns
    (taken [(balance, qty)], what couldn't be found)."""
    need, taken = qty, []
    for b in _takeable(led, warehouse, code, batch, order):
        if need <= EPS:
            break
        q = round(min(need, b["qty"] - b["allocated"]), 6)
        if q <= EPS:
            continue
        led.post([{"kind": kind, "warehouse": warehouse, "product_code": code, "batch": batch, "qty": q,
                   "from": (b["location_id"], b["status"]), "ref_type": ref_type, "ref_number": ref_number,
                   "note": note}], by)
        taken.append((b, q))
        need = round(need - q, 6)
    return taken, max(need, 0.0)


def _settle_orders(app, warehouse):
    """Orders released in the WMS that went out (or went) another way: their allocations given back,
    so the stock they held can be reconciled."""
    led, r = ledger(app), _ext(app)["reports"]
    for o in led.orders(warehouse, statuses=("released", "picking", "staged")):
        so = r.sales_order(o["order_number"])
        status = (so or {}).get("status")
        if so is not None and status in OPEN_SALES:
            continue
        with led.db.connect() as conn:
            rows = conn.query("SELECT id, status FROM wms_allocations WHERE order_number = ?", (o["order_number"],))
            led.unallocate([x["id"] for x in rows if x["status"] == "allocated"], SYSTEM_BY,
                           f"the order is {(status or 'gone').lower()} in Unleashed", conn)
            conn.execute("UPDATE wms_orders SET status = 'cancelled' WHERE order_number = ?", (o["order_number"],))
            if any(x["status"] == "picked" for x in rows):
                led.add_exception("order went out elsewhere", warehouse, f"{o['order_number']} was {status or 'removed'} in "
                                  "Unleashed while its stock was picked in OUTBOUND: the reconciliation took the stock "
                                  "from there.", SYSTEM_BY, ref_type="sale", ref_number=o["order_number"], conn=conn)


def reconcile(app, warehouse, by=SYSTEM_BY):
    """Bring the ledger of `warehouse` in step with Unleashed. Returns what it did."""
    led = ledger(app)
    if not led.is_started(warehouse):
        raise WmsError(f"{warehouse} hasn't a ledger yet.")
    _settle_orders(app, warehouse)
    theirs = unleashed_stock(app, warehouse)
    ours = led.totals(warehouse)
    unassigned = led.system_location(warehouse, "unassigned")
    added, removed, unresolved = [], [], []
    for key in sorted(set(theirs) | set(ours)):
        code, batch = key
        diff = round((theirs.get(key, (0.0, None))[0]) - ours.get(key, 0.0), 6)
        if abs(diff) <= 1e-4:
            continue
        label = f"{code}{' batch ' + batch if batch else ''}"
        if diff > 0:
            led.post([{"kind": "reconcile", "warehouse": warehouse, "product_code": code, "batch": batch, "qty": diff,
                       "to": (unassigned["id"], "available"), "expiry": theirs[key][1], "ref_type": "reconcile",
                       "note": "In Unleashed, not in the ledger: locate it"}], by)
            added.append({"product": code, "batch": batch, "qty": diff})
            continue
        taken, short = _take(led, warehouse, code, batch, -diff, "reconcile", by, "reconcile", None,
                             "Left Unleashed without the WMS (a sale, waste, a count, production...)")
        for b, q in taken:
            removed.append({"product": code, "batch": batch, "qty": q, "location": b["location"], "status": b["status"]})
            if b["status"] == "hold":
                led.add_exception("held stock went out", warehouse,
                                  f"{fmt(q)} {label} on quality hold at {b['location']} left Unleashed (sold or used "
                                  "there, where it shows as available). Check it.", by, product=code, batch=batch,
                                  location_id=b["location_id"], qty=q, ref_type="reconcile")
            elif b["kind"] in ("storage", "inbound"):
                led.add_exception("stock left a location", warehouse,
                                  f"{fmt(q)} {label} left Unleashed without the WMS; it was taken from {b['location']} "
                                  "(first expiring). Check it's gone from there.", by, product=code, batch=batch,
                                  location_id=b["location_id"], qty=q, ref_type="reconcile")
        if short > EPS:
            unresolved.append({"product": code, "batch": batch, "qty": short})
            led.add_exception("ledger over Unleashed", warehouse,
                              f"The ledger has {fmt(short)} more {label} than Unleashed, all of it allocated to orders. "
                              "Check those orders' allocations.", by, product=code, batch=batch, qty=short,
                              ref_type="reconcile")
    result = {"added": added, "removed": removed, "unresolved": unresolved,
              "at": dt.datetime.utcnow().isoformat(timespec="seconds")}
    led.reconciled(warehouse, result)
    return result


def reconcile_all(app):
    """After a sync: every warehouse with a ledger, each on its own (one failing doesn't stop the rest)."""
    led = app.extensions.get("wms")
    if led is None or _ext(app)["client"] is None:
        return
    for warehouse in led.started():
        try:
            with app.app_context():
                reconcile(app, warehouse)
        except Exception as e:  # noqa: BLE001 - logged, and tried again after the next sync
            app.logger.warning("WMS reconciliation of %s failed: %s", warehouse, e)


# ---------------------------------------------------------------- receiving and transfers

def received(app, po, receipts, holds, by):
    """A purchase order just received in Core: what arrived into the warehouse's INBOUND, inbound
    (or on quality hold for the lines in `holds`), with a put-away task each. `receipts` as given
    to receive_purchase_order: {line guid: {"qty", "batches": [{"number", "qty", "expiry"}]}} in
    the order's units. Returns how many put-aways, or None when the warehouse has no ledger."""
    led = ledger(app)
    warehouse = po.get("warehouse")
    if not led.is_started(warehouse):
        return None
    lines = {l["guid"]: l for l in po["lines"]}
    tasks = 0
    with led.db.connect() as conn:
        inbound = led.system_location(warehouse, "inbound", conn)
        for guid, r in receipts.items():
            line = lines.get(guid)
            if line is None or not r.get("qty"):
                continue
            per = float(line.get("stock_per_unit") or 1)
            status = "hold" if guid in holds else "inbound"
            parts = [(b["number"], b["qty"] * per, b.get("expiry")) for b in r.get("batches") or []] or \
                [("", r["qty"] * per, None)]
            for number, q, expiry in parts:
                q = round(q, 6)
                if q <= EPS:
                    continue
                led.post([{"kind": "receipt", "warehouse": warehouse, "product_code": line["product_code"], "batch": number,
                           "qty": q, "to": (inbound["id"], status),
                           "expiry": expiry.isoformat() if hasattr(expiry, "isoformat") else expiry,
                           "ref_type": "purchase", "ref_number": po["number"],
                           "note": "Received on quality hold" if status == "hold" else "Received"}], by, None, conn)
                led.add_putaway(conn, warehouse, line["product_code"], number, q, inbound["id"], "purchase", po["number"], by)
                tasks += 1
    return tasks


def transferred(app, transfer, report, by):
    """A warehouse transfer just completed in Core: out of the source's ledger (the batches that
    moved, from wherever they are, storage first) and into the destination's INBOUND with
    put-away tasks. Each side only if it has a ledger."""
    led = ledger(app)
    source = (transfer.get("SourceWarehouse") or {}).get("WarehouseCode")
    destination = (transfer.get("DestinationWarehouse") or {}).get("WarehouseCode")
    number = transfer.get("TransferOrderNumber")
    moved = (report or {}).get("moved") or {}
    parts = []
    for l in transfer.get("TransferDetails") or []:
        code, qty = (l.get("Product") or {}).get("ProductCode"), float(l.get("TransferQuantity") or 0)
        if code in moved and moved[code]:
            continue
        parts.append((code, "", qty))
    for code, batches in moved.items():
        parts += [(code, b["number"], b["qty"]) for b in batches if b["qty"] > EPS]
    order = (("storage", "available"), ("unassigned", "available"), ("inbound", "inbound"), ("storage", "hold"),
             ("inbound", "hold"))
    if led.is_started(source):
        for code, batch, qty in parts:
            _, short = _take(led, source, code, batch, qty, "transfer_out", by, "transfer", number,
                             f"Transferred to {destination}", order)
            if short > EPS:
                led.add_exception("transfer not in the ledger", source,
                                  f"{number} moved {fmt(short)} {code}{' batch ' + batch if batch else ''} the ledger didn't "
                                  "have free (the reconciliation will settle it).", by, product=code, batch=batch,
                                  qty=short, ref_type="transfer", ref_number=number)
    if led.is_started(destination):
        with led.db.connect() as conn:
            inbound = led.system_location(destination, "inbound", conn)
            for code, batch, qty in parts:
                led.post([{"kind": "transfer_in", "warehouse": destination, "product_code": code, "batch": batch,
                           "qty": qty, "to": (inbound["id"], "inbound"), "ref_type": "transfer", "ref_number": number,
                           "note": f"Transferred from {source}"}], by, None, conn)
                led.add_putaway(conn, destination, code, batch, qty, inbound["id"], "transfer", number, by)


# ---------------------------------------------------------------- sales orders

def _live_order(app, number):
    so = _ext(app)["reports"].sales_order(number)
    if so is None:
        raise WmsError(f"{number} isn't in Unleashed.")
    current = _get(_ext(app)["client"], "SalesOrders", so["guid"])
    if current is None:
        raise WmsError(f"{number} isn't in Unleashed any more.")
    return current


def _place(client, current):
    """A parked sales order placed in Unleashed (it reserves the stock there too)."""
    if current.get("OrderStatus") != "Parked":
        return current
    body = writable(current)
    body["OrderStatus"] = "Placed"
    client.put(f"SalesOrders/{current['Guid']}", body)
    placed = _get(client, "SalesOrders", current["Guid"]) or {}
    if placed.get("OrderStatus") != "Placed":
        raise WmsError(f"Unleashed didn't place {current.get('OrderNumber')}.")
    return placed


def release(app, number, by, today):
    """Release a sales order for picking: placed in Unleashed and its stock allocated, first
    expiring first (the batches already on a line, if it has them), never expired, held,
    inbound or unassigned stock. What can't be allocated is a shortage. Returns (order, plan,
    shortages, note) where note says if the batches couldn't be put on the order in Unleashed."""
    led, client = ledger(app), _ext(app)["client"]
    current = _live_order(app, number)
    warehouse = (current.get("Warehouse") or {}).get("WarehouseCode")
    if not led.is_started(warehouse):
        raise WmsError(f"{warehouse} has no WMS ledger yet: start it on the WMS page first.")
    if current.get("OrderStatus") not in OPEN_SALES:
        raise WmsError(f"{number} is {(current.get('OrderStatus') or '').lower()}, so it can't be released.")
    existing = led.order(number)
    if existing and existing["status"] in ("released", "picking", "staged"):
        raise WmsError(f"{number} is released already.")
    products = _stock_codes(app)
    plan, shortages, used = [], [], {}
    for i, l in enumerate(sorted(current.get("SalesOrderLines") or [], key=lambda x: x.get("LineNumber") or 0), 1):
        code = (l.get("Product") or {}).get("ProductCode")
        if code not in products:
            continue
        need = round(float(l.get("OrderQuantity") or 0), 6)
        wanted = {b.get("Number"): float(b.get("Quantity") or 0) for b in l.get("BatchNumbers") or [] if b.get("Number")}
        candidates = []
        for b in led.balances(warehouse=warehouse, product=code, status="available", kind="storage"):
            if b["expiry"] and b["expiry"] < today.isoformat():
                continue
            if wanted and b["batch"] not in wanted:
                continue
            candidates.append(b)
        candidates.sort(key=lambda b: (b["expiry"] or "9999", b["received_at"] or "", b["pick_sequence"]))
        for b in candidates:
            if need <= EPS:
                break
            free = b["qty"] - b["allocated"] - used.get(b["id"], 0.0)
            if wanted:
                free = min(free, wanted[b["batch"]])
            q = round(min(need, free), 6)
            if q <= EPS:
                continue
            if wanted:
                wanted[b["batch"]] -= q
            used[b["id"]] = used.get(b["id"], 0.0) + q
            plan.append({"line_guid": l.get("Guid"), "line_no": i, "product_code": code, "batch": b["batch"],
                         "location_id": b["location_id"], "qty": q, "location": b["location"]})
            need = round(need - q, 6)
        if need > EPS:
            elsewhere = {}
            for b in led.balances(warehouse=warehouse, product=code):
                if b["kind"] != "storage" or b["status"] != "available":
                    elsewhere[b["kind"] if b["kind"] != "storage" else b["status"]] = \
                        elsewhere.get(b["kind"] if b["kind"] != "storage" else b["status"], 0) + b["qty"]
            where = ", ".join(f"{fmt(q)} {k}" for k, q in elsewhere.items() if q > EPS)
            shortages.append({"product_code": code, "line_no": i, "short": need,
                              "note": f"Line {i}: {fmt(need)} {code} not in storage to allocate"
                                      + (f" ({where})" if where else "") + (" of the batches on the line" if wanted else "")})
    if not plan:
        raise WmsError(f"Nothing on {number} can be allocated: "
                       + ("; ".join(s["note"] for s in shortages) or "no products that hold stock") + ".")
    placed = _place(client, current)
    led.allocate({"number": number, "guid": current["Guid"], "warehouse": warehouse}, plan, shortages, by)
    # The batches allocated on the order in Unleashed, for lines allocated in full that had none.
    note = None
    lines = {l.get("Guid"): l for l in placed.get("SalesOrderLines") or []}
    batches = {}
    for p in plan:
        line = lines.get(p["line_guid"])
        if line is None or not products[p["product_code"]].get("IsBatchTracked") or line.get("BatchNumbers"):
            continue
        batches.setdefault(p["line_guid"], []).append({"number": p["batch"], "qty": p["qty"]})
    batches = {g: b for g, b in batches.items()
               if abs(sum(x["qty"] for x in b) - float(lines[g].get("OrderQuantity") or 0)) <= EPS and all(x["number"] for x in b)}
    if batches:
        try:
            set_sales_batches(client, current["Guid"], batches)
        except (OrderError, UnleashedError) as e:
            note = f"The batches allocated weren't put on the order in Unleashed ({e}); they go on when it's issued."
    return current, plan, shortages, note


def issue(app, number, by, today, split=False):
    """Goods issue: complete a picked order in Unleashed with the batches picked, and take its
    staged stock out of the ledger. Picked in part: only with `split`, the order is cut to what
    was picked (completed) and the rest made a new parked order. Returns the backorder number."""
    led, ext = ledger(app), _ext(app)
    client, reports = ext["client"], ext["reports"]
    order = led.order(number)
    if order is None or order["status"] not in ("picking", "staged", "released"):
        raise WmsError(f"{number} isn't waiting to go out.")
    allocations = [a for a in led.allocations(order_number=number) if a["status"] in ("allocated", "picked")]
    picked = {}
    for a in allocations:
        if a["picked"] > EPS:
            line = picked.setdefault(a["line_guid"], {"qty": 0.0, "batches": {}})
            line["qty"] += a["picked"]
            if a["batch"]:
                line["batches"][a["batch"]] = line["batches"].get(a["batch"], 0.0) + a["picked"]
    if not picked:
        raise WmsError(f"Nothing of {number} is picked.")
    current = _live_order(app, number)
    if current.get("OrderStatus") not in OPEN_SALES:
        raise WmsError(f"{number} is {(current.get('OrderStatus') or '').lower()} in Unleashed already.")
    products = _stock_codes(app)
    lines = sorted(current.get("SalesOrderLines") or [], key=lambda x: x.get("LineNumber") or 0)
    stock_lines = [l for l in lines if (l.get("Product") or {}).get("ProductCode") in products]
    full = all(abs(picked.get(l.get("Guid"), {"qty": 0.0})["qty"] - float(l.get("OrderQuantity") or 0)) <= EPS
               for l in stock_lines)
    backorder = None
    if not full:
        if not split:
            raise WmsError(f"Not all of {number} is picked. Issue what's picked and make a backorder of the rest, "
                           "or pick the rest first.")
        kept, rest = [], []
        for l in lines:
            code = (l.get("Product") or {}).get("ProductCode")
            price = float(l.get("UnitPrice") or 0)
            qty = float(l.get("OrderQuantity") or 0)
            got = picked.get(l.get("Guid"), {"qty": 0.0})["qty"] if code in products else qty
            if got > EPS:
                kept.append({"guid": l.get("Guid"), "product_code": code, "qty": round(got, 6), "unit_price": price,
                             "comments": l.get("Comments")})
            if qty - got > EPS:
                rest.append({"product_code": code, "qty": round(qty - got, 6), "unit_price": price,
                             "comments": l.get("Comments")})
        so = reports.sales_order(number)
        raw = reports.products()
        common = {"warehouse": (current.get("Warehouse") or {}).get("WarehouseCode"),
                  "required_date": parse_date(current.get("RequiredDate")) if current.get("RequiredDate") else None,
                  "comments": current.get("Comments")}
        try:
            made = create_sales_order(client, dict(common, customer=so["customer_code"], order_date=today,
                                                   reference=f"Backorder of {number}"[:500], lines=rest), raw)
            backorder = made.get("OrderNumber")
            update_sales_order(client, current["Guid"], dict(common, customer=so["customer_code"],
                                                             order_date=parse_date(current.get("OrderDate")) or today,
                                                             reference=current.get("CustomerRef"), lines=kept), raw)
        except (OrderError, UnleashedError) as e:
            raise WmsError(f"{number} couldn't be split{' (backorder ' + backorder + ' was made)' if backorder else ''}: "
                           f"{e} Nothing was issued.") from e
    batches = {g: [{"number": n, "qty": round(q, 6)} for n, q in p["batches"].items()]
               for g, p in picked.items() if p["batches"]}
    try:
        complete_sales_order(client, current["Guid"], batches or None)
    except (OrderError, UnleashedError) as e:
        raise WmsError(f"{number} wasn't completed in Unleashed: {e}"
                       + (f" Backorder {backorder} was made for the rest." if backorder else "")) from e
    led.issued(number, by, backorder)
    return backorder
