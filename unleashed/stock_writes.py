"""Stock adjustments and warehouse stock transfers made from Core.

Unleashed stays the system of record; these write to it through the API, as documented at
apidocs.unleashedsoftware.com:

  StockAdjustments:        POST /StockAdjustments/{guid} only. There is no update, complete
                           or delete, so Core makes adjustments completed: the stock moves
                           straight away, and one made by mistake is undone with another.
                           Each line gives the signed change in the product's quantity and
                           value (NewQuantity, NewActualValue: despite their names, the
                           change, as the reference's "Lost 2 somewhere" line shows: -2 and
                           -18.884); a batch-tracked product's batches each give their own
                           change, adding up to the line's. The stock on hand is read before
                           and after, to check it moved by what was asked.
  WarehouseStockTransfers: POST (parked or placed; Unleashed takes no Guid of ours), PUT
                           /{guid} (header and existing lines), POST/PUT/DELETE
                           /{guid}/Lines[/{lineGuid}], POST /{guid}/Complete (the stock
                           moves), DELETE /{guid} (parked or placed).
  StockCounts:             read only through the API, so stock counts are kept in Core
                           (stock_counts.py) and their differences posted as an adjustment.

Every write is read back: if Unleashed didn't keep it, StockWriteError says so and nothing
further is sent.
"""
import datetime as dt
import uuid

from .client import UnleashedError, body_date, parse_date
from .order_writes import TOLERANCE, OrderError, _get, batch_levels, batch_shortfall, money

OPEN_TRANSFERS = ("Parked", "Placed")


class StockWriteError(OrderError):
    """Why an adjustment or transfer stopped, in words for the person making it."""


def adjustment_reasons(client):
    """The reasons Unleashed takes, as listed there (none if it won't say)."""
    try:
        return sorted({r.get("Reason") for r in client.get_all("AdjustmentReasons") if r.get("Reason")},
                      key=str.lower)
    except UnleashedError:
        return []


# ---------------------------------------------------------------- adjustments

def create_adjustment(client, adjustment, stock_fn=None):
    """Make a completed stock adjustment. `adjustment`: {"warehouse", "reason", "date"
    (default today), "lines": [{"product_code", "change" (signed: -3 gone, 5 found),
    "value_change" (signed the same way), "comments", "batches": [{"number", "change",
    "expiry"}] for a batch-tracked product}]}. `stock_fn(warehouse)` -> {product code:
    quantity on hand now}, read from Unleashed: with it, nothing is sent that would take a
    product below zero, and the stock is read again afterwards to check it moved by what was
    asked. Returns the adjustment as Unleashed holds it."""
    lines = adjustment.get("lines") or []
    if not adjustment.get("warehouse"):
        raise StockWriteError("Choose the warehouse.")
    if not (adjustment.get("reason") or "").strip():
        raise StockWriteError("Choose why the stock changed.")
    if not lines:
        raise StockWriteError("Add at least one product.")
    seen = set()
    for l in lines:
        if not l.get("product_code"):
            raise StockWriteError("Choose a product for each line.")
        if l["product_code"] in seen:
            raise StockWriteError(f"{l['product_code']} is on two lines: put it on one.")
        seen.add(l["product_code"])
        if l.get("change") is None:
            raise StockWriteError(f"Enter how much {l['product_code']} changes by.")
        if l.get("batches") is not None and abs(sum(b["change"] for b in l["batches"]) - l["change"]) > TOLERANCE:
            raise StockWriteError(f"{l['product_code']}'s batches should add up to {l['change']:+g}.")
        if not l["change"] and not l.get("batches"):
            raise StockWriteError(f"{l['product_code']} doesn't change.")
        if (l.get("value_change") or 0) * l["change"] < 0:
            raise StockWriteError(f"{l['product_code']}: the value should go the same way as the quantity.")
    # A batch taken out has to be there, with that much (one put in can be new).
    problem = batch_shortfall(client, adjustment["warehouse"], [(l["product_code"], b["number"], -b["change"])
                                                                for l in lines for b in l.get("batches") or []
                                                                if b["change"] < 0])
    if problem:
        raise StockWriteError(problem)
    before = stock_fn(adjustment["warehouse"]) if stock_fn else None
    if before is not None:
        for l in lines:
            if before.get(l["product_code"], 0.0) + l["change"] < -TOLERANCE:
                raise StockWriteError(f"There's only {before.get(l['product_code'], 0.0):g} of {l['product_code']} in "
                                      f"{adjustment['warehouse']}: it can't go down by {-l['change']:g}.")
    guid = str(uuid.uuid4())
    # NewQuantity and NewActualValue are the signed change, as Unleashed's own adjustments show
    # ("Lost 2 somewhere": -2 and -18.884), not the totals after it.
    body = {
        "Guid": guid,
        "Warehouse": {"WarehouseCode": adjustment["warehouse"]},
        "AdjustmentDate": body_date(adjustment.get("date") or dt.date.today()),
        "AdjustmentReason": adjustment["reason"].strip()[:20],
        "Status": "Completed",
        "StockAdjustmentLines": [{
            "Product": {"ProductCode": l["product_code"]},
            "NewQuantity": l["change"],
            "NewActualValue": money(l.get("value_change") or 0),
            "Comments": (l.get("comments") or "").strip()[:200] or None,
            **({"BatchNumbers": [{"Number": b["number"], "Quantity": b["change"],
                                  **({"ExpiryDate": body_date(b["expiry"])} if b.get("expiry") else {})}
                                 for b in l["batches"] if b["change"]]} if l.get("batches") is not None else {}),
        } for l in lines],
    }
    try:
        client.post(f"StockAdjustments/{guid}", body)
    except UnleashedError:
        # It may have been made all the same (a timeout after Unleashed kept it): look before saying no.
        if _get(client, "StockAdjustments", guid) is None:
            raise
    made = _get(client, "StockAdjustments", guid)
    if made is None:
        raise StockWriteError("Unleashed didn't keep the adjustment.")
    number = made.get("AdjustmentNumber")
    if (made.get("Status") or "") != "Completed":
        raise StockWriteError(f"Unleashed kept {number} as {(made.get('Status') or 'no status').lower()}, "
                              "not completed: finish it in Unleashed.")
    have = {(l.get("Product") or {}).get("ProductCode"): l for l in made.get("StockAdjustmentLines") or []}
    missing = [l["product_code"] for l in lines if l["product_code"] not in have]
    if missing:
        raise StockWriteError(f"{number} was made, but without {', '.join(missing)}: check it in Unleashed.")
    if before is not None:  # the check that counts: did the stock on hand move by what was asked?
        after = stock_fn(adjustment["warehouse"])
        wrong = []
        for l in lines:
            had, now = before.get(l["product_code"], 0.0), after.get(l["product_code"], 0.0)
            if abs(now - (had + l["change"])) > TOLERANCE:
                wrong.append(f"{l['product_code']} went from {had:g} to {now:g}, not to {had + l['change']:g}")
        if wrong:
            raise StockWriteError(f"{number} was made, but the stock didn't move as asked: {'; '.join(wrong)}. Check it in "
                                  "Unleashed, and put it right with another adjustment if nothing else moved that stock "
                                  "in the last minute.")
    return made


# ---------------------------------------------------------------- transfers

def _transfer_status(doc):
    return doc.get("TransferStatus") or ""


def _check_transfer(transfer):
    if not transfer.get("source") or not transfer.get("destination"):
        raise StockWriteError("Choose the warehouse it comes from and the one it goes to.")
    if transfer["source"] == transfer["destination"]:
        raise StockWriteError("It has to go to a different warehouse.")
    lines = transfer.get("lines") or []
    if not lines:
        raise StockWriteError("Add at least one product.")
    for l in lines:
        if not l.get("product_code"):
            raise StockWriteError("Choose a product for each line.")
        if not l.get("qty") or l["qty"] <= 0:
            raise StockWriteError(f"Enter how much {l['product_code']} to move.")


def _same_transfer_lines(doc, wanted):
    def key(code, qty):
        return code, round(float(qty or 0), 3)
    have = sorted(key((l.get("Product") or {}).get("ProductCode"), l.get("TransferQuantity"))
                  for l in doc.get("TransferDetails") or [])
    want = sorted(key(l["product_code"], l["qty"]) for l in wanted)
    return len(have) == len(want) and all(h[0] == w[0] and abs(h[1] - w[1]) <= TOLERANCE for h, w in zip(have, want))


def _warehouses(transfer):
    return {"SourceWarehouse": {"WarehouseCode": transfer["source"]},
            "DestinationWarehouse": {"WarehouseCode": transfer["destination"]}}


def create_transfer(client, transfer, place=False):
    """Make a transfer, parked (or placed). `transfer`: {"source", "destination", "comments",
    "lines": [{"product_code", "qty", "comments"}]}. Returns it as Unleashed holds it."""
    _check_transfer(transfer)
    body = {**_warehouses(transfer), "Comments": (transfer.get("comments") or "").strip()[:1024] or None,
            "TransferStatus": "Placed" if place else "Parked",
            "TransferDetails": [{"Product": {"ProductCode": l["product_code"]}, "TransferQuantity": l["qty"],
                                 "Comments": (l.get("comments") or "").strip()[:1024] or None}
                                for l in transfer["lines"]]}
    made = client.post("WarehouseStockTransfers", body)
    guid = made.get("Guid") if isinstance(made, dict) else None
    done = _get(client, "WarehouseStockTransfers", guid) if guid else None
    if done is None:
        raise StockWriteError("Unleashed didn't say it kept the transfer: look for it in Unleashed before trying again.")
    if not _same_transfer_lines(done, transfer["lines"]):
        raise StockWriteError(f"{done.get('TransferOrderNumber')} was made, but its lines aren't the ones sent: "
                              "check it in Unleashed.")
    return done


def update_transfer(client, guid, transfer, place=None):
    """Change an open transfer: its warehouses, comments, status (placed when `place`) and
    lines (`transfer["lines"]` with "guid" for the ones it has: those left out are removed,
    those without one added). Returns it as Unleashed holds it."""
    _check_transfer(transfer)
    current = _get(client, "WarehouseStockTransfers", guid)
    if current is None:
        raise StockWriteError("That transfer isn't in Unleashed any more.")
    if _transfer_status(current) not in OPEN_TRANSFERS:
        raise StockWriteError(f"{current.get('TransferOrderNumber')} is {_transfer_status(current).lower()}, "
                              "so it can't be changed.")
    existing = {l.get("Guid"): l for l in current.get("TransferDetails") or []}
    kept, added = [], []
    for l in transfer["lines"]:
        old = existing.get(l.get("guid"))
        if old is not None and (old.get("Product") or {}).get("ProductCode") == l["product_code"]:
            kept.append((old, l))
        else:
            added.append(l)
    kept_guids = {old.get("Guid") for old, _ in kept}
    status = "Placed" if place else _transfer_status(current) if place is None else "Parked"
    client.put(f"WarehouseStockTransfers/{guid}", {
        "Guid": guid, **_warehouses(transfer), "TransferStatus": status,
        "Comments": (transfer.get("comments") or "").strip()[:1024] or None,
        "TransferDetails": [{"Guid": old.get("Guid"), "TransferQuantity": l["qty"],
                             "Comments": (l.get("comments") or "").strip()[:1024] or None} for old, l in kept]})
    for line_guid in [g for g in existing if g not in kept_guids]:
        client.delete(f"WarehouseStockTransfers/{guid}/Lines/{line_guid}")
    for l in added:
        client.post(f"WarehouseStockTransfers/{guid}/Lines", {
            "Product": {"ProductCode": l["product_code"]}, "TransferQuantity": l["qty"],
            "Comments": (l.get("comments") or "").strip()[:1024] or None})
    done = _get(client, "WarehouseStockTransfers", guid) or {}
    if not _same_transfer_lines(done, transfer["lines"]):
        raise StockWriteError(f"Unleashed didn't keep all the changes to {current.get('TransferOrderNumber')}: "
                              "check it in Unleashed.")
    want_source, want_destination = transfer["source"], transfer["destination"]
    if ((done.get("SourceWarehouse") or {}).get("WarehouseCode"), (done.get("DestinationWarehouse") or {}).get(
            "WarehouseCode")) != (want_source, want_destination):
        raise StockWriteError(f"Unleashed didn't change {current.get('TransferOrderNumber')}'s warehouses.")
    return done


def complete_transfer(client, guid):
    """Complete an open transfer: the stock moves. Returns it as Unleashed holds it."""
    current = _get(client, "WarehouseStockTransfers", guid)
    if current is None:
        raise StockWriteError("That transfer isn't in Unleashed any more.")
    if _transfer_status(current) == "Completed":
        return current
    if _transfer_status(current) not in OPEN_TRANSFERS:
        raise StockWriteError(f"{current.get('TransferOrderNumber')} is {_transfer_status(current).lower()}, "
                              "so it can't be completed.")
    client.post(f"WarehouseStockTransfers/{guid}/Complete", {})
    done = _get(client, "WarehouseStockTransfers", guid) or {}
    if _transfer_status(done) != "Completed":
        raise StockWriteError(f"Unleashed didn't complete {current.get('TransferOrderNumber')} "
                              f"(it's {_transfer_status(done).lower() or 'without a status'}).")
    return done


TRANSFER_BATCH_REASON = "Transfer batches"


def put_transfer_batches(client, current, batches):
    """Put the batches chosen ({line guid: [{"number", "qty"}]}) on an open transfer's lines in
    Unleashed: the transfer sent back as it is (a field left out of a PUT is blanked), each line
    with its batches."""
    guid = current.get("Guid")
    client.put(f"WarehouseStockTransfers/{guid}", {
        "Guid": guid,
        "SourceWarehouse": {"WarehouseCode": (current.get("SourceWarehouse") or {}).get("WarehouseCode")},
        "DestinationWarehouse": {"WarehouseCode": (current.get("DestinationWarehouse") or {}).get("WarehouseCode")},
        "TransferStatus": _transfer_status(current), "Comments": current.get("Comments"),
        "TransferDetails": [
            {"Guid": l.get("Guid"), "TransferQuantity": l.get("TransferQuantity"), "Comments": l.get("Comments"),
             **({"BatchNumbers": [{"Number": b["number"], "Quantity": b["qty"]} for b in batches[l.get("Guid")]]}
                if (batches or {}).get(l.get("Guid")) else {})}
            for l in current.get("TransferDetails") or []]}, {"serialBatch": "true"})


def complete_transfer_with_batches(client, guid, batches, tracked, adjust=None):
    """Complete an open transfer moving the batches chosen in Core: `batches` {line guid:
    [{"number", "qty"}]}, every line of a product in `tracked` (codes tracked by batch) given
    batches adding up to its quantity, each with that much in the source warehouse.

    The batches are put on the transfer's lines (put_transfer_batches) and it's completed. Its
    reference documents no batch field on a transfer, so what moved isn't taken on trust: the
    batches in both warehouses are read before and after, and any it moved other than those chosen
    are put right with a stock adjustment in each warehouse that changes no quantity or value, only
    which batch it's in (`adjust`, default create_adjustment). Returns (the transfer as Unleashed holds it,
    report {"outcome": "as chosen" | "corrected" | "differs" | "none", "moved": {code: [{"number",
    "qty"}]} into the destination, "adjustments": [numbers], "note"})."""
    adjust = adjust or create_adjustment
    current = _get(client, "WarehouseStockTransfers", guid)
    if current is None:
        raise StockWriteError("That transfer isn't in Unleashed any more.")
    number = current.get("TransferOrderNumber")
    if _transfer_status(current) == "Completed":
        return current, None
    source = (current.get("SourceWarehouse") or {}).get("WarehouseCode")
    destination = (current.get("DestinationWarehouse") or {}).get("WarehouseCode")
    lines = [l for l in current.get("TransferDetails") or [] if (l.get("Product") or {}).get("ProductCode") in tracked]
    if not lines:
        return complete_transfer(client, guid), {"outcome": "none"}

    wanted = {}  # product code -> {batch number: quantity}
    for l in lines:
        code, qty = (l.get("Product") or {}).get("ProductCode"), float(l.get("TransferQuantity") or 0)
        chosen = (batches or {}).get(l.get("Guid")) or []
        if not chosen:
            raise StockWriteError(f"{code} is tracked by batch: choose the batches it moves (Edit) before completing "
                                  f"{number}.")
        if abs(sum(b["qty"] for b in chosen) - qty) > TOLERANCE:
            raise StockWriteError(f"The batches chosen for {code} add up to {sum(b['qty'] for b in chosen):g}, not the "
                                  f"{qty:g} it moves. Change them (Edit) before completing {number}.")
        for b in chosen:
            wanted.setdefault(code, {})
            wanted[code][b["number"]] = wanted[code].get(b["number"], 0.0) + b["qty"]

    codes = set(wanted)
    before = batch_levels(client, codes)
    problem = batch_shortfall(client, source, [(code, n, q) for code, chosen in wanted.items() for n, q in chosen.items()],
                              before)
    if problem:
        raise StockWriteError(f"{problem} {number} wasn't completed: change its batches (Edit).")

    # Unleashed won't complete a transfer of a product tracked by batch without batches adding up
    # to its quantity ("The batch number quantity and the transfer quantity must match"), though its
    # reference lists no batch field on a transfer's lines. They're sent as Unleashed takes them on
    # every other line that has batches (BatchNumbers: [{Number, Quantity}]); what moved is read
    # back from the batches in stock either way, below.
    put_transfer_batches(client, current, batches)
    try:
        done = complete_transfer(client, guid)
    except UnleashedError as e:
        if "batch" in str(e).lower():
            raise StockWriteError(
                f"Unleashed wouldn't take the batches for {number} through its API ({e}). Complete {number} in "
                "Unleashed itself, choosing these batches there: "
                + "; ".join(f"{code}: " + ", ".join(f"{n} × {q:g}" for n, q in chosen.items())
                            for code, chosen in wanted.items()) + ".") from e
        raise
    after = batch_levels(client, codes)
    report = {"outcome": "as chosen", "moved": {}, "adjustments": [], "note": None}

    def moved_in(levels_after):
        return {code: [{"number": n, "qty": round(levels_after.get((destination, code, n), (0.0,))[0]
                                                  - before.get((destination, code, n), (0.0,))[0], 6)}
                       for n in sorted({k[2] for k in set(before) | set(levels_after)
                                        if k[0] == destination and k[1] == code})
                       if abs(levels_after.get((destination, code, n), (0.0,))[0]
                              - before.get((destination, code, n), (0.0,))[0]) > TOLERANCE]
                for code in codes}

    # What each warehouse's batches should have done, less what they did: the correction.
    fixes = {}  # (warehouse, code) -> {batch number: change}
    for code, chosen in wanted.items():
        for warehouse, sign in ((source, -1), (destination, 1)):
            keys = {k[2] for k in set(before) | set(after) if k[0] == warehouse and k[1] == code} | set(chosen)
            for n in keys:
                did = after.get((warehouse, code, n), (0.0,))[0] - before.get((warehouse, code, n), (0.0,))[0]
                change = sign * chosen.get(n, 0.0) - did
                if abs(change) > TOLERANCE:
                    fixes.setdefault((warehouse, code), {})[n] = round(change, 6)
    if not fixes:
        report["moved"] = moved_in(after)
        return done, report

    off = [f"{code} in {w}" for (w, code), changes in fixes.items() if abs(sum(changes.values())) > TOLERANCE]
    if off:
        report.update(outcome="differs", moved=moved_in(after),
                      note=f"Unleashed moved a different quantity of batches than the transfer ({', '.join(off)}), so "
                           "they weren't put right automatically. Check the batches in Unleashed.")
        return done, report

    expiry = {(code, n): e for (w, code, n), (_, e) in list(before.items()) + list(after.items()) if e}
    made = []
    try:
        for warehouse in (source, destination):
            ours = {code: changes for (w, code), changes in fixes.items() if w == warehouse}
            if not ours:
                continue
            adjustment = adjust(client, {
                "warehouse": warehouse, "reason": TRANSFER_BATCH_REASON,
                "lines": [{"product_code": code, "change": 0, "value_change": 0,
                           "comments": f"{number}: the batches chosen in Core",
                           "batches": [{"number": n, "change": c,
                                        "expiry": parse_date(expiry.get((code, n))) if expiry.get((code, n)) else None}
                                       for n, c in sorted(changes.items(), key=lambda x: x[1])]}
                          for code, changes in ours.items()]})
            made.append(adjustment.get("AdjustmentNumber"))
            report.setdefault("made", []).append(adjustment)
    except (StockWriteError, UnleashedError) as e:
        report.update(outcome="differs", adjustments=made, moved=moved_in(batch_levels(client, codes)),
                      note=f"Unleashed moved other batches than those chosen, and putting them right failed: {e}")
        return done, report
    report.update(outcome="corrected", adjustments=made, moved=moved_in(batch_levels(client, codes)),
                  note="Unleashed moved other batches than those chosen; "
                       f"{' and '.join(n for n in made if n)} swapped them back, changing no quantity or value.")
    return done, report


def delete_transfer(client, guid):
    current = _get(client, "WarehouseStockTransfers", guid)
    if current is None or _transfer_status(current) == "Deleted":
        return current
    if _transfer_status(current) not in OPEN_TRANSFERS:
        raise StockWriteError(f"{current.get('TransferOrderNumber')} is {_transfer_status(current).lower()}, "
                              "so it can't be deleted.")
    client.delete(f"WarehouseStockTransfers/{guid}")
    after = _get(client, "WarehouseStockTransfers", guid)
    if after is not None and _transfer_status(after) != "Deleted":
        raise StockWriteError(f"Unleashed didn't delete {current.get('TransferOrderNumber')}.")
    return after
