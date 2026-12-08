-- Unleashed Access database (SQLite or PostgreSQL). Business data lives in Unleashed;
-- this holds a copy of it, the API call log, team accounts and production records.

CREATE TABLE IF NOT EXISTS unleashed_api_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp   TEXT NOT NULL,
    mode        TEXT NOT NULL,
    method      TEXT NOT NULL,
    endpoint    TEXT NOT NULL,
    query       TEXT,
    status_code INTEGER,
    duration_ms INTEGER,
    item_count  INTEGER,
    error       TEXT
);

-- Local copy of Unleashed data (filled by unleashed/sync.py; raw API JSON).
CREATE TABLE IF NOT EXISTS ul_records (
    kind TEXT NOT NULL,
    key  TEXT NOT NULL,
    data TEXT NOT NULL,
    PRIMARY KEY (kind, key)
);

CREATE TABLE IF NOT EXISTS ul_documents (
    kind           TEXT NOT NULL,   -- PurchaseOrders | SalesOrders | StockAdjustments
    guid           TEXT NOT NULL,
    number         TEXT,
    status         TEXT,
    doc_date       TEXT,            -- order/adjustment date (ISO)
    party_code     TEXT,            -- supplier or customer code
    effective_date TEXT,            -- when it moved stock (received/completed date)
    data           TEXT NOT NULL,
    synced_at      TEXT NOT NULL,
    PRIMARY KEY (kind, guid)
);
CREATE INDEX IF NOT EXISTS idx_ul_documents_date ON ul_documents(kind, doc_date);
CREATE INDEX IF NOT EXISTS idx_ul_documents_number ON ul_documents(kind, number);

CREATE TABLE IF NOT EXISTS ul_stock_snapshots (
    as_at      TEXT PRIMARY KEY,    -- ISO date (end of day), or 'current'
    data       TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ul_sync_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,      -- full | incremental
    status      TEXT NOT NULL,      -- running | ok | failed
    step        TEXT,
    detail      TEXT,
    error       TEXT,
    started_at  TEXT NOT NULL,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS ul_sync_state (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- One row: which app instance is syncing, so instances sharing a database
-- never sync at the same time. Times are UTC.
CREATE TABLE IF NOT EXISTS ul_sync_lock (
    id         INTEGER PRIMARY KEY,
    owner      TEXT,
    expires_at TEXT
);
INSERT INTO ul_sync_lock (id, owner, expires_at) VALUES (1, NULL, NULL) ON CONFLICT (id) DO NOTHING;

-- Team accounts (accounts.py). Times are UTC.
CREATE TABLE IF NOT EXISTS app_users (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    email                TEXT NOT NULL UNIQUE,   -- lowercase
    name                 TEXT NOT NULL,
    password_hash        TEXT NOT NULL,
    role                 TEXT NOT NULL,          -- admin | member
    active               INTEGER NOT NULL,
    must_change_password INTEGER NOT NULL,
    session_version      INTEGER NOT NULL,       -- bumped to sign the person out everywhere
    failed_sign_ins      INTEGER NOT NULL,
    locked_until         TEXT,
    last_sign_in_at      TEXT,
    created_at           TEXT NOT NULL
);

-- Wrong sign-in tries, by the email tried and where the try came from (a network address):
-- after too many, sign-in with that email from there is refused for a while.
CREATE TABLE IF NOT EXISTS sign_in_attempts (
    email        TEXT NOT NULL,              -- as typed, lowercase (it may have no account)
    client       TEXT NOT NULL,
    failed       INTEGER NOT NULL,
    locked_until TEXT,
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (email, client)
);

-- App-wide settings, e.g. the generated key that signs sign-in cookies.
CREATE TABLE IF NOT EXISTS app_settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- Production (production_runs.py). Procedures are kept here, not in Unleashed, which has none.
-- The operating procedure for making a product: JSON {"notes", "steps": [{"name",
-- "instructions", "components": [codes], "fields": [...]}]} (older rows: just the steps).
CREATE TABLE IF NOT EXISTS prod_steps (
    product_code TEXT PRIMARY KEY,
    steps        TEXT NOT NULL,
    updated_by   TEXT,
    updated_at   TEXT NOT NULL
);

-- A production order (Unleashed assembly) the team is recording, with the steps it
-- started with, and how its close-out to Unleashed went.
CREATE TABLE IF NOT EXISTS prod_runs (
    assembly_guid   TEXT PRIMARY KEY,
    assembly_number TEXT NOT NULL,
    steps           TEXT NOT NULL,
    status          TEXT NOT NULL,      -- recording | closing | closed | failed | sent
    error           TEXT,
    sent            TEXT,               -- JSON: what close-out sent to Unleashed
    closed_by       TEXT,
    closed_at       TEXT,
    updated_at      TEXT NOT NULL,
    no_quantity     INTEGER             -- 1: opened without a quantity (Unleashed holds a placeholder of 1)
);

-- Quantities typed against components at each step, before usage came from the weights
-- recorded (prod_step_entries): JSON {component code: quantity}. Kept for those orders.
CREATE TABLE IF NOT EXISTS prod_step_records (
    assembly_guid TEXT NOT NULL,
    step_index    INTEGER NOT NULL,
    quantities    TEXT NOT NULL,
    recorded_by   TEXT,
    recorded_at   TEXT NOT NULL,
    PRIMARY KEY (assembly_guid, step_index)
);

-- What was entered in the procedure's fields at each step: JSON {field id: value}.
CREATE TABLE IF NOT EXISTS prod_step_entries (
    assembly_guid TEXT NOT NULL,
    step_index    INTEGER NOT NULL,
    entries       TEXT NOT NULL,
    PRIMARY KEY (assembly_guid, step_index)
);

-- Pictures shown at a step of a product's operating procedure; each step lists its
-- pictures' ids. Orders keep the procedure they started with, pictures included.
CREATE TABLE IF NOT EXISTS prod_step_pictures (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    product_code TEXT NOT NULL,
    filename     TEXT NOT NULL,
    content_type TEXT NOT NULL,
    size         INTEGER NOT NULL,
    data         BLOB NOT NULL,
    uploaded_by  TEXT,
    uploaded_at  TEXT NOT NULL
);

-- Access profiles (access.py): the tabs each kind of account opens. Admins open everything.
-- areas: JSON list of finance | warehouse | production | maintenance.
CREATE TABLE IF NOT EXISTS access_profiles (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL UNIQUE,
    areas      TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- The profile each (non-admin) account has.
CREATE TABLE IF NOT EXISTS app_user_profiles (
    user_id    INTEGER PRIMARY KEY,
    profile_id INTEGER NOT NULL
);

-- Maintenance (maintenance.py). Dates are the business's calendar dates (YYYY-MM-DD);
-- times are UTC.
-- Functional locations: a tree (parent_id) of the places maintenance is done. A code
-- under a coded parent starts with the parent's code (GAR, GAR-KIT, GAR-KIT-ESP). Site,
-- cost center, work center and criticality left blank come from the location above. A
-- template (and everything under it) is a reference structure to copy: its tasks never
-- come due. Columns added after the first version are also added by maintenance_store.migrate.
CREATE TABLE IF NOT EXISTS maint_locations (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    description TEXT,
    parent_id   INTEGER,
    created_at  TEXT NOT NULL,
    code        TEXT,
    site        TEXT,
    cost_center TEXT,
    work_center TEXT,
    criticality TEXT,                  -- A | B | C
    is_template INTEGER
);

-- Recurring maintenance tasks (maintenance plans): due every frequency_days (0: not by
-- time), next on next_due, and/or every usage_interval on an equipment counter, counted
-- from last_reading. A task on a piece of equipment follows it when it moves.
CREATE TABLE IF NOT EXISTS maint_tasks (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    name               TEXT NOT NULL,
    location_id        INTEGER,
    frequency_days     INTEGER NOT NULL,
    next_due           TEXT NOT NULL,
    assigned_to        INTEGER,            -- app_users.id
    in_progress        INTEGER NOT NULL,
    part_name          TEXT,
    vendor             TEXT,
    vendor_part_number TEXT,
    lead_time_days     INTEGER NOT NULL,
    instructions       TEXT,
    last_completed     TEXT,
    created_by         TEXT,
    created_at         TEXT NOT NULL,
    equipment_id       INTEGER,
    tasklist_id        INTEGER,
    counter_id         INTEGER,
    usage_interval     REAL,
    last_reading       REAL,
    state              TEXT,               -- active (none) | inactive | obsolete
    state_note         TEXT,
    state_by           TEXT,
    state_at           TEXT
);

-- Each time a task was done (or skipped), which moved it on to its next due date.
CREATE TABLE IF NOT EXISTS maint_completions (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id          INTEGER NOT NULL,
    status           TEXT NOT NULL,        -- completed | skipped
    scheduled_date   TEXT NOT NULL,
    completed_at     TEXT NOT NULL,
    completed_by     TEXT NOT NULL,
    completed_by_id  INTEGER,
    notes            TEXT,
    duration_minutes INTEGER,
    labor_hours      REAL,
    parts_used       TEXT,
    parts_cost       REAL,
    reading          REAL,                 -- the counter reading when it was done
    checklist        TEXT                  -- JSON [{"text", "done"}]: its task list's steps
);

-- Files kept with a task (SOPs, job aids, photos), stored here so every server has them.
CREATE TABLE IF NOT EXISTS maint_attachments (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id      INTEGER NOT NULL,
    filename     TEXT NOT NULL,
    content_type TEXT NOT NULL,
    size         INTEGER NOT NULL,
    data         BLOB NOT NULL,
    uploaded_by  TEXT,
    uploaded_at  TEXT NOT NULL
);

-- Equipment: individual machines (make, model, serial), installed at a functional
-- location, in storage, or retired; maint_equipment_moves is where each has been.
CREATE TABLE IF NOT EXISTS maint_equipment (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    name           TEXT NOT NULL,
    category       TEXT,
    tag            TEXT,                -- the asset tag on the machine
    manufacturer   TEXT,
    model          TEXT,
    serial_number  TEXT,
    purchase_date  TEXT,
    purchase_cost  REAL,
    warranty_until TEXT,
    criticality    TEXT,
    status         TEXT NOT NULL,       -- installed | storage | retired
    location_id    INTEGER,
    notes          TEXT,
    created_by     TEXT,
    created_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS maint_equipment_moves (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    equipment_id INTEGER NOT NULL,
    action       TEXT NOT NULL,         -- installed | dismantled | retired
    location_id  INTEGER,
    on_date      TEXT NOT NULL,
    note         TEXT,
    by_name      TEXT,
    recorded_at  TEXT NOT NULL
);

-- Counters (measuring points) on equipment, e.g. shots pulled, and their readings, for
-- tasks done by usage.
CREATE TABLE IF NOT EXISTS maint_counters (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    equipment_id INTEGER NOT NULL,
    name         TEXT NOT NULL,
    unit         TEXT,
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS maint_readings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    counter_id  INTEGER NOT NULL,
    value       REAL NOT NULL,
    read_on     TEXT NOT NULL,
    note        TEXT,
    by_name     TEXT,
    recorded_at TEXT NOT NULL
);

-- Task lists: reusable steps (operations) for doing a task, JSON [{"text", "minutes"}].
CREATE TABLE IF NOT EXISTS maint_tasklists (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    description TEXT,
    operations  TEXT NOT NULL,
    updated_by  TEXT,
    updated_at  TEXT NOT NULL
);

-- Requests (SAP notifications): a problem reported, e.g. a machine down.
CREATE TABLE IF NOT EXISTS maint_requests (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    title          TEXT NOT NULL,
    description    TEXT,
    location_id    INTEGER,
    equipment_id   INTEGER,
    priority       INTEGER NOT NULL,    -- 1 very high .. 4 low
    breakdown      INTEGER NOT NULL,    -- 1: not working at all
    status         TEXT NOT NULL,       -- open | ordered | closed | rejected
    order_id       INTEGER,
    reported_by    TEXT,
    reported_by_id INTEGER,
    reported_at    TEXT NOT NULL,
    closed_by      TEXT,
    closed_at      TEXT,
    resolution     TEXT
);

-- Work orders: the job of fixing something, with its costs in maint_order_costs.
CREATE TABLE IF NOT EXISTS maint_orders (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    title        TEXT NOT NULL,
    description  TEXT,
    request_id   INTEGER,
    location_id  INTEGER,
    equipment_id INTEGER,
    assigned_to  INTEGER,
    priority     INTEGER NOT NULL,
    status       TEXT NOT NULL,         -- open | in_progress | completed | cancelled
    due_date     TEXT,
    created_by   TEXT,
    created_at   TEXT NOT NULL,
    started_at   TEXT,
    completed_at TEXT,
    completed_by TEXT,
    findings     TEXT
);

CREATE TABLE IF NOT EXISTS maint_order_costs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    INTEGER NOT NULL,
    kind        TEXT NOT NULL,          -- labor | part | service | other
    description TEXT NOT NULL,
    quantity    REAL NOT NULL,          -- hours for labor
    unit_cost   REAL NOT NULL,
    added_by    TEXT,
    added_at    TEXT NOT NULL
);

-- Files kept with equipment (manuals), requests and work orders (photos).
CREATE TABLE IF NOT EXISTS maint_files (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    object_type  TEXT NOT NULL,         -- equipment | request | order
    object_id    INTEGER NOT NULL,
    filename     TEXT NOT NULL,
    content_type TEXT NOT NULL,
    size         INTEGER NOT NULL,
    data         BLOB NOT NULL,
    uploaded_by  TEXT,
    uploaded_at  TEXT NOT NULL
);

-- Stock counts, kept in Core (Unleashed's API only lists its own): what each product in a
-- warehouse should be when the count started, what was counted, and when it was posted to
-- Unleashed as a stock adjustment of the differences.
CREATE TABLE IF NOT EXISTS stock_counts (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    name              TEXT NOT NULL,
    warehouse         TEXT NOT NULL,         -- Unleashed warehouse code
    product_group     TEXT,                  -- counted only this group (none: every product)
    status            TEXT NOT NULL,         -- counting | posted | cancelled
    created_by        TEXT,
    created_at        TEXT NOT NULL,
    posted_by         TEXT,
    posted_at         TEXT,
    reason            TEXT,                  -- the adjustment reason it was posted with
    adjustment_number TEXT                   -- the adjustment it was posted as
);

-- One line per product (per batch, for a batch-tracked product) being counted.
CREATE TABLE IF NOT EXISTS stock_count_lines (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    count_id     INTEGER NOT NULL,
    product_code TEXT NOT NULL,
    description  TEXT,
    product_group TEXT,
    batch_number TEXT,
    expiry_date  TEXT,
    expected_qty REAL NOT NULL,              -- in the warehouse when the count started
    avg_cost     REAL,                       -- then
    counted_qty  REAL,                       -- none: not counted yet
    counted_by   TEXT,
    counted_at   TEXT
);

-- Vendors that take purchase orders by email, and at which address. Unleashed has no such
-- setting its API gives, so it's kept here (supplier_code is Unleashed's SupplierCode).
CREATE TABLE IF NOT EXISTS vendor_email_settings (
    supplier_code TEXT PRIMARY KEY,
    send_po       INTEGER NOT NULL DEFAULT 0,   -- 1: their orders can be emailed from Core
    email         TEXT,                         -- where orders go (one or more, comma-separated)
    cc            TEXT,                         -- copies
    updated_by    TEXT,
    updated_at    TEXT NOT NULL
);

-- Every purchase order emailed to a vendor from Core: to whom, by whom, when.
CREATE TABLE IF NOT EXISTS po_emails (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    order_number  TEXT NOT NULL,
    order_guid    TEXT,
    supplier_code TEXT,
    sent_to       TEXT NOT NULL,
    cc            TEXT,
    subject       TEXT,
    sent_by       TEXT,
    sent_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS po_emails_order ON po_emails (order_number);

-- Store ordering (store_orders.py). A store is an Unleashed customer ticked as a store. Its par
-- levels: how many of each product it should have after a delivery.
CREATE TABLE IF NOT EXISTS store_pars (
    store_code   TEXT NOT NULL,               -- Unleashed CustomerCode
    product_code TEXT NOT NULL,
    par          REAL NOT NULL,
    position     INTEGER NOT NULL,
    updated_by   TEXT,
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (store_code, product_code)
);

-- A store's request for stock, and what the warehouse did with it.
CREATE TABLE IF NOT EXISTS store_requests (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    store_code    TEXT NOT NULL,
    status        TEXT NOT NULL,               -- submitted | ordered | cancelled
    notes         TEXT,
    needed_by     TEXT,                        -- a date, or none
    requested_by  TEXT,
    requested_at  TEXT NOT NULL,
    sales_order   TEXT,                        -- the Unleashed sales order made from it
    cancel_reason TEXT,
    handled_by    TEXT,
    handled_at    TEXT
);

CREATE TABLE IF NOT EXISTS store_request_lines (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id   INTEGER NOT NULL,
    product_code TEXT NOT NULL,
    on_hand      REAL,                         -- what the store counted
    qty          REAL NOT NULL,                -- what it asked for
    position     INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS store_request_lines_request ON store_request_lines (request_id);

-- Each person's choices: whether they get the morning "needs attention" email.
CREATE TABLE IF NOT EXISTS user_prefs (
    user_id     INTEGER PRIMARY KEY,
    daily_email INTEGER NOT NULL DEFAULT 0
);

-- The waste log (waste.py): what was thrown out and why, each line posted to Unleashed in a
-- stock adjustment (adjustment_number).
CREATE TABLE IF NOT EXISTS waste_entries (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    day               TEXT NOT NULL,
    warehouse         TEXT NOT NULL,
    product_code      TEXT NOT NULL,
    description       TEXT,
    qty               REAL NOT NULL,              -- what was lost (positive)
    value             REAL NOT NULL,              -- at average cost (positive)
    reason            TEXT NOT NULL,
    note              TEXT,
    adjustment_number TEXT,
    recorded_by       TEXT,
    recorded_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS waste_entries_day ON waste_entries (day);

-- Reordering (reorder.py). Each vendor's delivery schedule: "ordered by Monday 14:00, delivered
-- Wednesday", as many as the vendor has.
CREATE TABLE IF NOT EXISTS vendor_delivery_rules (
    supplier_code TEXT NOT NULL,               -- Unleashed SupplierCode
    position      INTEGER NOT NULL,
    order_day     INTEGER NOT NULL,            -- 0 Monday .. 6 Sunday: ordered by this day
    order_time    TEXT NOT NULL,               -- HH:MM, the cutoff that day (business time)
    deliver_day   INTEGER NOT NULL,            -- delivered on this weekday, the next one after
    extra_weeks   INTEGER NOT NULL DEFAULT 0,  -- ... this many weeks later still
    PRIMARY KEY (supplier_code, position)
);

-- A vendor's other reorder settings. lead_days: delivered this many days after ordering, any day
-- (used when it has no rules above). safety_days: days of usage kept as a cushion. cover_days: how
-- long an order should last, for a vendor without rules. None: the default.
CREATE TABLE IF NOT EXISTS vendor_reorder (
    supplier_code TEXT PRIMARY KEY,
    lead_days     INTEGER,
    safety_days   REAL,
    cover_days    INTEGER,
    updated_by    TEXT,
    updated_at    TEXT NOT NULL
);

-- The batches chosen for a warehouse transfer's lines. Unleashed's API takes none on a transfer
-- (it dropped them in 2024), so Core keeps them, completes the transfer, and then puts right any
-- batch Unleashed moved instead (transfer_batch_results: what moved, and any adjustment made).
CREATE TABLE IF NOT EXISTS transfer_batches (
    transfer_guid TEXT NOT NULL,
    line_guid     TEXT NOT NULL,
    product_code  TEXT NOT NULL,
    batches       TEXT NOT NULL,
    updated_by    TEXT,
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (transfer_guid, line_guid)
);

CREATE TABLE IF NOT EXISTS transfer_batch_results (
    transfer_guid TEXT PRIMARY KEY,
    outcome       TEXT NOT NULL,
    moved         TEXT,
    adjustments   TEXT,
    note          TEXT,
    by_whom       TEXT,
    at            TEXT NOT NULL
);

-- The trained store-order model (forecast_ml.py): its weights and its check against past orders,
-- as JSON, with a mark of the orders it was trained on (it's trained again when there are more).
CREATE TABLE IF NOT EXISTS forecast_models (
    name        TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    trained_at  TEXT NOT NULL,
    payload     TEXT NOT NULL
);

-- Square (square.py): the Square locations, and which store (Unleashed CustomerCode) each one is.
CREATE TABLE IF NOT EXISTS square_locations (
    location_id TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    timezone    TEXT,
    active      INTEGER NOT NULL DEFAULT 1,
    store_code  TEXT,                          -- none: not one of the stores
    updated_by  TEXT,
    updated_at  TEXT NOT NULL
);

-- Each location's days as read from Square: the sales taken and the net sales. A day that's
-- here has been read, with or without sales.
CREATE TABLE IF NOT EXISTS square_days (
    location_id TEXT NOT NULL,
    day         TEXT NOT NULL,
    orders      INTEGER NOT NULL,
    net         REAL NOT NULL,                 -- after discounts, before tax and tips
    synced_at   TEXT NOT NULL,
    PRIMARY KEY (location_id, day)
);

-- ... and how many of each item sold that day. Daily totals only: no orders, payments or customers.
CREATE TABLE IF NOT EXISTS square_sales (
    location_id TEXT NOT NULL,
    day         TEXT NOT NULL,
    item_key    TEXT NOT NULL,                 -- the item variation's id in Square's catalogue, or its name
    name        TEXT NOT NULL,
    category    TEXT NOT NULL,
    qty         REAL NOT NULL,
    net         REAL NOT NULL,
    PRIMARY KEY (location_id, day, item_key)
);
CREATE INDEX IF NOT EXISTS square_sales_day ON square_sales (day);

-- ---------------------------------------------------------------- WMS (wms.py, wms_ops.py)
-- Where in each warehouse the stock is, and in what state, under Unleashed's numbers (warehouse,
-- product, batch), which it always adds up to: a reconciliation parks a difference in UNASSIGNED.

-- The ledger started in a warehouse (its opening balances loaded), and its last reconciliation.
CREATE TABLE IF NOT EXISTS wms_warehouses (
    warehouse        TEXT PRIMARY KEY,
    started_at       TEXT NOT NULL,
    started_by       TEXT,
    reconciled_at    TEXT,
    reconcile_result TEXT                    -- JSON: what the last reconciliation found
);

-- Storage locations. kind: storage | inbound (receiving staging) | outbound (picked, waiting to
-- go) | unassigned (stock whose place isn't known yet). code and barcode unique in a warehouse.
CREATE TABLE IF NOT EXISTS wms_locations (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    warehouse     TEXT NOT NULL,
    code          TEXT NOT NULL,
    barcode       TEXT NOT NULL,
    description   TEXT,
    zone          TEXT,
    aisle         TEXT,
    rack          TEXT,
    level         TEXT,
    bin           TEXT,
    kind          TEXT NOT NULL,
    condition     TEXT,                     -- storage condition: ambient, chilled, frozen...
    pick_sequence INTEGER NOT NULL DEFAULT 0,
    active        INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    UNIQUE (warehouse, code),
    UNIQUE (warehouse, barcode)
);

-- What's in each location: by product, batch ('' when not tracked by batch) and status
-- (available | inbound | hold | staged). allocated: the part promised to sales orders.
CREATE TABLE IF NOT EXISTS wms_balances (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    location_id  INTEGER NOT NULL,
    product_code TEXT NOT NULL,
    batch        TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL,
    qty          REAL NOT NULL DEFAULT 0,
    allocated    REAL NOT NULL DEFAULT 0,
    expiry       TEXT,
    received_at  TEXT,
    updated_at   TEXT NOT NULL,
    UNIQUE (location_id, product_code, batch, status)
);
CREATE INDEX IF NOT EXISTS wms_balances_product ON wms_balances (product_code, batch);

-- Every movement, never changed or deleted (a mistake is undone by another, which says so).
CREATE TABLE IF NOT EXISTS wms_transactions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    at            TEXT NOT NULL,
    kind          TEXT NOT NULL,            -- opening | receipt | putaway | move | hold | release | pick | unpick | issue | transfer_out | transfer_in | reconcile
    warehouse     TEXT NOT NULL,
    product_code  TEXT NOT NULL,
    batch         TEXT NOT NULL DEFAULT '',
    qty           REAL NOT NULL,
    from_location INTEGER,
    to_location   INTEGER,
    status_from   TEXT,
    status_to     TEXT,
    ref_type      TEXT,                     -- purchase | sale | transfer | pick | reconcile ...
    ref_number    TEXT,
    note          TEXT,
    by_whom       TEXT,
    submission    TEXT,
    reverses      INTEGER
);
CREATE INDEX IF NOT EXISTS wms_transactions_product ON wms_transactions (product_code, batch);
CREATE INDEX IF NOT EXISTS wms_transactions_ref ON wms_transactions (ref_type, ref_number);

-- A form sent twice (a double tap, a resend) posts once.
CREATE TABLE IF NOT EXISTS wms_submissions (
    key TEXT PRIMARY KEY,
    at  TEXT NOT NULL
);

-- Put-away work: stock received into inbound staging, to go to a storage location.
CREATE TABLE IF NOT EXISTS wms_tasks (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    warehouse    TEXT NOT NULL,
    product_code TEXT NOT NULL,
    batch        TEXT NOT NULL DEFAULT '',
    qty          REAL NOT NULL,
    done_qty     REAL NOT NULL DEFAULT 0,
    from_location INTEGER NOT NULL,
    status       TEXT NOT NULL,             -- open | done | cancelled
    ref_type     TEXT,
    ref_number   TEXT,
    created_at   TEXT NOT NULL,
    created_by   TEXT,
    done_at      TEXT,
    done_by      TEXT
);

-- Sales orders released for picking, and where they are in it.
CREATE TABLE IF NOT EXISTS wms_orders (
    order_number TEXT PRIMARY KEY,
    order_guid   TEXT NOT NULL,
    warehouse    TEXT NOT NULL,
    status       TEXT NOT NULL,             -- released | picking | staged | issued | cancelled
    shortages    TEXT,                      -- JSON: what couldn't be allocated
    released_at  TEXT NOT NULL,
    released_by  TEXT,
    issued_at    TEXT,
    issued_by    TEXT,
    backorder    TEXT                       -- the order made for what wasn't picked
);

-- Stock promised to a sales order line: from which location and batch, and how much is picked.
CREATE TABLE IF NOT EXISTS wms_allocations (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    order_number TEXT NOT NULL,
    line_guid    TEXT NOT NULL,
    line_no      INTEGER,
    warehouse    TEXT NOT NULL,
    product_code TEXT NOT NULL,
    batch        TEXT NOT NULL DEFAULT '',
    location_id  INTEGER NOT NULL,
    qty          REAL NOT NULL,
    picked       REAL NOT NULL DEFAULT 0,
    status       TEXT NOT NULL,             -- allocated | picked | short | issued | released
    pick_list_id INTEGER,
    created_at   TEXT NOT NULL,
    created_by   TEXT
);
CREATE INDEX IF NOT EXISTS wms_allocations_order ON wms_allocations (order_number);

-- Every change to an allocation: who, when, and what.
CREATE TABLE IF NOT EXISTS wms_allocation_changes (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    order_number  TEXT NOT NULL,
    allocation_id INTEGER,
    change        TEXT NOT NULL,
    detail        TEXT,
    by_whom       TEXT,
    at            TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS wms_pick_lists (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    warehouse  TEXT NOT NULL,
    status     TEXT NOT NULL,               -- open | done
    created_at TEXT NOT NULL,
    created_by TEXT,
    done_at    TEXT
);

-- Something that needs a person: a short pick, damage, stock found missing, a reconciliation
-- that took stock from a real location.
CREATE TABLE IF NOT EXISTS wms_exceptions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    kind         TEXT NOT NULL,
    warehouse    TEXT NOT NULL,
    product_code TEXT,
    batch        TEXT,
    location_id  INTEGER,
    qty          REAL,
    ref_type     TEXT,
    ref_number   TEXT,
    note         TEXT,
    status       TEXT NOT NULL,             -- open | resolved
    at           TEXT NOT NULL,
    by_whom      TEXT,
    resolved_at  TEXT,
    resolved_by  TEXT,
    resolution   TEXT
);
