# WMS: storage locations and sales order picking

Status: built (all eight phases); see "WMS" in the README for how it works. Partial shipments split the
order until the Sales Shipments API is proven in the sandbox.

## The design

Unleashed stays the system of record for stock by warehouse, product and batch (with costs and
COGS). Core keeps a location ledger underneath it: where in each warehouse the stock is, and in
what status. The ledger always adds up to Unleashed's numbers; a nightly reconciliation parks any
difference in an UNASSIGNED location and flags it.

## Decisions

| # | Question | Decision |
|---|---|---|
| 1 | Quality hold | Core only. Held stock is a status in Core's ledger: Core never allocates or picks it. Unleashed still counts it as available, so a sale made directly in Unleashed can take it; the nightly reconciliation flags that. |
| 2 | Partial shipments | Test Unleashed's Sales Shipments API in the sandbox first (`tools/try_sales_shipments.py`). If it doesn't do partial dispatch cleanly, the fallback is splitting the order: complete what's picked, back-order the rest. |
| 3 | Lot numbers | Ignored for now: no supplier lot field. Batch-tracked products keep the batch number entered on receipt, because Unleashed requires it on receipts and sales; when a delivery has none, New batch number on the receive page makes one (product code and date). |
| 4 | Inbound staging | Stock received but not put away is a separate status in Core, never allocated. Unleashed counts it as available. No override. |
| 5 | Scanner | Standard Zebra scanner, used as keyboard input (it types the barcode and presses Enter). Scan screens have a focused field that acts on Enter; location labels print as Code 128. |
| 6 | Where to start | All phases, in order. |

## Built since the review

- Warehouse transfers choose batches like sales orders do. Unleashed requires batches to complete
  one but documents no field for them; Core sends them as BatchNumbers on the lines and checks
  what moved afterwards.
- Receiving shows the batches already there and makes a batch number when a delivery has none.

## Phases

1. Foundation: ledger tables, the posting service (atomic, locked, double-submit safe), roles,
   UNASSIGNED opening balances, reconciliation report.
2. Locations: location master, label printing, location and stock inquiry.
3. Inbound: goods receipt into inbound staging, quality hold, putaway queue, internal transfers.
4. Keeping the ledger in step: location rules for waste, counts, warehouse transfers, production
   and returns; nightly reconciliation with exceptions.
5. Allocation: release for fulfillment, first-expiring-first allocation, edits with an audit trail.
6. Picking: pick lists by location sequence, printable and on the scanner, exceptions.
7. Outbound: staging, goods issue through Unleashed, partial shipments, reversals.
8. Dashboard and traceability.

## Running the Sales Shipments test

In the sandbox account only. Its keys go in variables the live app never reads, and the company
name has to match the account the keys are for:

    UNLEASHED_SANDBOX_API_ID=... UNLEASHED_SANDBOX_API_KEY=... \
        python tools/try_sales_shipments.py --company "<sandbox company name>"

It makes one sales order with up to two products (one batch-tracked if there is one), places
it, ships half, then the rest, and after each step reads back the order status, the shipments,
stock and invoices. It writes `sales_shipments_report.json`. Options: `--customer`,
`--warehouse`, `--products CODE,CODE`, `--qty`, `--status`, `--first-only`.
