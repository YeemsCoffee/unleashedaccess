"""The batches chosen for warehouse transfers, kept in Core.

Unleashed's API dropped batch numbers from transfers in March 2024 (its change log: "Transfer
Details fields deprecated - BatchNumber and ExpiryDate"), so a transfer is sent without them and
Unleashed picks the batches itself when it's completed. Core keeps what was chosen here, and
after completing it (unleashed/stock_writes.complete_transfer_with_batches) records what moved
and any adjustment made to put the batches right.
"""
import json

from unleashed.store import utc_now


class TransferBatches:
    def __init__(self, db):
        self.db = db

    def chosen(self, transfer_guid):
        """{line guid: [{"number", "qty"}]} for the transfer."""
        rows = self.db.query("SELECT line_guid, batches FROM transfer_batches WHERE transfer_guid = ?", (transfer_guid,))
        return {r["line_guid"]: json.loads(r["batches"]) for r in rows}

    def choose(self, transfer_guid, lines, by):
        """Keep `lines` {line guid: (product code, [{"number", "qty"}])} as the transfer's batches
        (replacing what it had)."""
        with self.db.connect() as conn:
            conn.execute("DELETE FROM transfer_batches WHERE transfer_guid = ?", (transfer_guid,))
            for line_guid, (code, batches) in lines.items():
                if batches:
                    conn.execute(
                        "INSERT INTO transfer_batches (transfer_guid, line_guid, product_code, batches, updated_by, updated_at)"
                        " VALUES (?, ?, ?, ?, ?, ?)",
                        (transfer_guid, line_guid, code, json.dumps([{"number": b["number"], "qty": b["qty"]} for b in batches]),
                         by, utc_now()))

    def forget(self, transfer_guid):
        self.db.execute("DELETE FROM transfer_batches WHERE transfer_guid = ?", (transfer_guid,))

    def result(self, transfer_guid):
        """What completing it did: {"outcome", "moved": {product code: [{"number", "qty"}]},
        "adjustments": [numbers], "note", "by", "at"}, or None."""
        r = self.db.query("SELECT * FROM transfer_batch_results WHERE transfer_guid = ?", (transfer_guid,))
        if not r:
            return None
        r = r[0]
        return {"outcome": r["outcome"], "moved": json.loads(r["moved"] or "{}"),
                "adjustments": json.loads(r["adjustments"] or "[]"), "note": r["note"], "by": r["by_whom"], "at": r["at"]}

    def record(self, transfer_guid, report, by):
        with self.db.connect() as conn:
            conn.execute("DELETE FROM transfer_batch_results WHERE transfer_guid = ?", (transfer_guid,))
            conn.execute(
                "INSERT INTO transfer_batch_results (transfer_guid, outcome, moved, adjustments, note, by_whom, at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (transfer_guid, report["outcome"], json.dumps(report.get("moved") or {}),
                 json.dumps(report.get("adjustments") or []), report.get("note"), by, utc_now()))
