# Unleashed Access

A finance and inventory dashboard where **Unleashed is the engine**: every
number comes from your Unleashed account through its REST API.

To keep pages fast, the app keeps a **copy** of your Unleashed data in a
database and pages read from that copy (about 0.1 s per page instead of seconds
of API calls). The database is either a SQLite file on your computer (the
default) or a **shared PostgreSQL database**, so several people can use the same
data (see [Sharing with others](#sharing-with-others)). A background sync keeps the copy current:

```
                       background sync (every 15 min: only what changed; weekly: everything)
Unleashed API ──────────────────────────────────────────────► database copy ──────► Reports ──► Dashboard pages
(api.unleashedsoftware.com, or the mock server)                (SQLite or PostgreSQL)  (reports.py)
```

- **First start:** the app copies 13 months of purchase orders, sales
  orders, stock adjustments, products, suppliers and customers, every assembly
  and bill of materials, plus the stock snapshots the COGS reports need. This takes a minute or two; the dashboard
  shows progress meanwhile.
- **Every 15 minutes:** it fetches documents modified since the last sync
  (Unleashed `modifiedSince`) and current stock, and re-checks the last 7
  days of stock snapshots, plus any earlier day an edited document touched,
  so backdated changes are caught.
- **Weekly:** a full re-copy, which also drops documents deleted in Unleashed.
- **Sync now** (header) and **Full re-copy** (Settings → Connection) run one on demand.
- Date ranges older than the copy fall back to the live API automatically.

It includes a **mock Unleashed server**, so the whole dashboard works before
it's connected to a live account.

## Running it

```bash
pip install -r requirements.txt
cp .env.example .env          # optional: add API credentials
python run.py                 # http://localhost:8000
```

Tests: `python -m pytest tests/ -q` (SQLite). To run them against PostgreSQL,
set `TEST_DATABASE_URL` to an **empty, throwaway** database; the tests drop the
app's tables in it.

## Pages

The tabs are Finance, Warehouse, Production and Maintenance, plus Settings for
admins. Which tabs each person opens depends on their access profile (below).

| Tab → page | What it shows |
|------------|---------------|
| Finance → Overview | Running month-to-date COGS, sales, gross margin, inventory value, open purchase orders, latest transactions |
| Finance → COGS | Formula breakdown, daily running COGS chart and table, purchases counted, cross-check, 12-month history |
| Warehouse → Stock on hand | Stock On Hand enquiry, now or as at any date: value by product group (with each group's share), then the products, filterable by group, with each one's par levels and how much to order |
| Warehouse → Purchases | Purchase enquiry by status, supplier and date; totals by supplier and product; purchase order detail; make, change, receive (with batches and expiry), complete and delete purchase orders |
| Warehouse → Sales | Sales enquiry with cost and margin; totals by product and customer; sales order detail; make, change, complete (picking batches) and delete sales orders |
| Warehouse → Transactions | Today's and yesterday's stock transactions, with **+ Adjustment**, **+ Stock count** and **+ Transfer**, and what's waiting to finish (open transfers, counts in progress). Under it: **History** (every receipt, production, sale, credit, supplier return, adjustment and transfer, loaded for the dates, type and product you choose), **Stock movement** (per product, with running balance, reconciled to stock on hand), **Adjustments**, **Transfers** and **Stock counts** |
| Production → Overview | This month's production value, wastage, open orders and their material status, what was made and its unit cost against the recipe |
| Production → Production orders | Assemblies by date, status and product; each order's components, recipe against actually used, and material variance. Start new orders (no quantity up front); on open ones, record each step's weights and checks, then complete them in Unleashed with how much was made, with yield |
| Production → Material requirements | Open orders' component needs against available stock and incoming purchases; which orders are short |
| Production → Bills of materials | Recipes with cost per unit at today's costs, how many stock can make now, last made, where a component is used |
| Production → Component usage | Components used and wasted, and products made, over any period |
| Maintenance → Overview | Machines down, new requests, open work orders, overdue tasks, tasks due in the next 7 days, what's assigned to you, parts to order; Workload (tasks and work orders for each person) |
| Maintenance → Requests | Problems reported (a machine down, a leak), with priority and status; each request's details, files, and the work order made from it |
| Maintenance → Work orders | Work to do, by priority: assigned, started, completed with findings or cancelled; labor, parts and service costs; files |
| Maintenance → Tasks | Tasks by functional location (a location includes the ones under it) or equipment, filtered by status or person, or found by name; each task's details, checklist, recording work, files and history |
| Maintenance → Equipment | Machines with make, model, serial number and warranty, where each is installed, its moves, counters and readings, tasks, files and maintenance cost |
| Maintenance → Locations | The functional location tree with codes: find, add, change, copy (templates), delete (with everything under it), collapse and expand; each location's master data, what's under it, equipment, open work, tasks and work done |
| Maintenance → Calendar | A month of due dates, the dates each task's schedule brings, open work orders, and work done. Click a day to add a task due then; drag a task's due date to another day to move it (with a mouse or a finger) |
| Maintenance → History | Tasks and work orders done over any dates, at a location or on equipment, by person; labor hours and cost by cost center and by equipment |
| Settings → Connection | Data source, credential status, sync history, "Test live connection" and "Check live data" |
| Settings → Team | Team accounts: add people, give each an access profile (or Admin), reset passwords, deactivate |
| Settings → Access profiles | The kinds of account and the tabs each opens |
| Settings → COGS | The locations COGS counts as inventory, and the customers that are stores (for everyone) |
| Settings → API log | Every API call made: endpoint, query, status, timing, item count |

**Settings** is only shown to admins (with team accounts on). Every report has
**Export CSV**.

## Orders made in Core

Sales and purchase orders are made and worked in Core, so people don't need an Unleashed
login. Unleashed stays the system of record: Core writes to it through the API (as the API
user; Core's message says who did it) and keeps the shared copy up to date straight away.

- **Sales orders** (Warehouse → Sales → + New sales order): customer (stores first), the
  warehouse it ships from, dates, reference, comments and products. A product's default sell
  price fills in and can be changed; tax comes from the customer's tax in Unleashed. It's made
  parked. On its page: **Edit** (lines added, changed or removed; the customer can't change),
  **Complete…** (the stock goes out; batch-tracked products' batches are filled in first
  expiring first from what's in stock, and can be changed) and **Delete** (parked only).
- **Purchase orders** (Warehouse → Purchases → + New purchase order): supplier, the
  warehouse it's delivered to, dates, reference, products at their default purchase price,
  placed or parked. **Receive…** enters how much of each product arrived, with batch numbers
  and expiry dates for batch-tracked products, and can complete the order when everything
  arrived; a part delivery is received and the order completed later. The batch field lists
  the product's batches already in stock: one picked adds to that batch (its expiry filled
  in), and a number not in Unleashed yet is made as a new batch when it's received (said on
  the page, and after). **New batch number** makes one when the delivery has none: the
  product code and the date, e.g. `CRM-HVY-HG-261208` (`-2`, `-3` on if that's taken).
- Unleashed leaves the arithmetic to the caller: line totals and tax are rounded to the cent
  as it checks them. Every change is read back before the next step: an order is completed
  or received only once Unleashed has kept its lines (and batches), and if it didn't, the
  page says so and nothing moves. Orders in a currency other than the account's are left to
  Unleashed (they need an exchange rate).
- **Credits and returns from customers** (a completed sales order → **Credit / return…**):
  how much of each product is credited, at what price, why, and whether it goes back into
  stock (with its batch for batch-tracked products). It's made as a free-entry credit note
  (the only kind Unleashed's API makes; the order's number goes in its reference) and
  completed straight away or left parked. Sales → **Credit notes** lists them.
- **Returns to suppliers** (a completed purchase order → **Return to supplier…**): how much
  of each product goes back, the price they refund, and a reason from Unleashed's list, with
  the batches for batch-tracked products. Unleashed makes the return from the order; Core sets
  the lines, removes the ones not going back, and completes it. Purchases → **Supplier
  returns** lists them.
- **Purchasing units.** Each purchase order line has a **Unit**, chosen from the units the product
  can be bought in: the unit it's stocked in, its purchasing unit
  (`DefaultPurchasesUnitOfMeasure`: oat milk stocked by the carton, bought by the case of 12) and
  any other unit Unleashed lists for buying it (`AlternateUnitsOfMeasure`). Unleashed's
  purchasing unit comes chosen; pick another to order in that, e.g. cartons when the supplier
  is short of cases. Core sends a line in anything but the stock unit with its `UnitOfMeasure`
  (left out, Unleashed takes the quantity as stock units), so the quantity is cases and the
  price is per case: the supplier's price for one in Unleashed, or what was last paid for one;
  with neither, the price is left for you to type. Changing a line's unit on an open order takes
  it off and puts it on again in the new unit. A unit Unleashed doesn't list for the product is
  refused before anything is sent. The order
  page shows both ("3 Case, 36 into stock"), receiving asks for cases, and the stock history
  and COGS stay in stock units. Core never converts with Unleashed's conversion rate (its
  reference doesn't say which way it runs): it reads how many stock units are in one from the
  order line itself. Two things the reference leaves open are handled by checking: a changed
  line in a purchasing unit is taken off and put on again in that unit, and when receiving,
  Core sets the quantity, reads the line back, and sends it the other way if Unleashed read it
  as stock units, before anything goes into stock.
- **Products are typed**, not scrolled for: type part of a code or name and pick from the list
  that narrows as you type (or type the whole code). The product's name shows under it, and
  anything that isn't a product in Unleashed is flagged before the order is saved.
- **The order number** a new order will get shows beside the page title: the next in
  Unleashed's sequence after the highest SO-/PO- number in the copy. Unleashed gives the
  final number when the order's made, so an order made in Unleashed in the meantime takes it
  and Core's gets the one after.
- **Freight and fuel surcharges on purchase orders** go in the form's **Charges** section:
  the charge, the amount and a note (e.g. "Fuel surcharge Nov"). Unleashed's API can't write
  cost lines, so each charge goes on the order as a line on a charge product: a product made
  in Unleashed for it (e.g. FREIGHT, FUEL-SURCHARGE; not stock-tracked), quantity 1, the note
  in the line's comments. Pick those products in Settings → COGS → **Charges on purchase
  orders** (FREIGHT, SHIPPING, DELIVERY, FUEL, FUEL-SURCHARGE and SURCHARGE count without
  being picked); COGS counts them with shipping, not as stock bought, and receiving the order
  receives them in full.
- Cost lines added in Unleashed (its additional costs) still show on each purchase order and
  count in COGS: Unleashed keeps them apart from the order (GET
  /PurchaseOrders/{guid}/Costs), and the sync fetches them for received orders (again only
  when an order changes).

## Par levels and what to order

Warehouse → **Stock on hand** shows, beside each product's stock now, its **par levels** and how
much to **order**.

- **Par min** and **Par max** are the product's minimum and maximum stock levels in Unleashed
  (`MinStockAlertLevel`, `MaxStockAlertLevel`). A product whose levels are set per warehouse
  (Unleashed's Per Warehouse Controls: `InventoryDetails`) shows them added up, with each
  warehouse's on hover. They're changed on the product in Unleashed and read at each sync.
- **Order** is nothing until the product's stock position (on hand + on purchase orders −
  allocated to sales) is down to its minimum; then it's enough to bring the position up to the
  maximum (to the minimum, when no maximum is set), rounded up to a whole unit, and at least the
  supplier's minimum order quantity. It's in the unit the product is stocked in. A product with no par levels is never
  recommended.
- **To order only** lists just those products, with their supplier; the CSV has the same columns.
- **Draft an order**: a button for each supplier with something to order (and **Order →** on
  each row) opens a new purchase order for that supplier with every product it needs already
  on it. Each line is in the unit the product is bought in when Core knows how many stock units
  are in one (from an earlier order in that unit), rounded up to whole ones; otherwise in the
  unit it's stocked in, and the line says why. Each line shows what was recommended and the
  stock and par levels behind it. Nothing is sent until the order is checked and made.
- A past date (As at) has no par columns: the levels and what's on order are today's.

A product with a purchase order in for it isn't counted as low: it isn't highlighted, isn't in
"Show only what to order", the draft purchase orders, Needs attention or the morning email, and
its Order column says **On order** (with how many more it would take to reach its levels, if the
order isn't enough). The banner says how many low products are on order.

## Needs attention

**Needs attention** (in the header, for everyone signed in) lists what needs doing today, in the
tabs the person opens:

- **Warehouse**: products at or below their minimum (with what to order), orders to place today
  (by each vendor's delivery schedule: the reorder plan), purchase orders overdue
  for delivery (placed, past their delivery date), batches expired or expiring within 3 days, and
  store requests waiting for the warehouse.
- **Maintenance**: machines down, tasks overdue, **tasks due in the next 7 days** (with who
  they're assigned to; your own first, marked *assigned to you*), **parts to order** for upcoming
  tasks (a part with a lead time is due to be ordered that many days before the task), and new
  requests.
- **Production**: production orders due today or earlier and not completed.
- **Finance**: yesterday's COGS that no document explains, when it's $25 or more.

Each item links to where it's dealt with. **The morning email**: each person can tick *Email me
what needs attention each morning* on their Account page. It goes once a day after
`DAILY_EMAIL_HOUR` (7 am in the business's time zone unless set), only on days there's something,
through the same email as purchase orders (Microsoft 365 sends it from the person's own mailbox to
themselves). Its links need `PUBLIC_URL` (e.g. `https://dashboard.yeemscoffee.com`). **Email this
to me now** on the page sends today's straight away, to check it.

## Reorder plan: when and how much to order

Warehouse → Purchases → **Reorder plan**. Par levels say "order when it's down to the minimum";
this says *when* the order has to go in and *how much*, from each vendor's delivery schedule and
how fast each product is used.

- **Delivery schedules** (Purchases → Reorder plan → *Delivery schedules*, set by anyone in
  Warehouse): for each vendor, a line for each day it can be ordered from: "ordered by Monday
  2:00 pm → delivered Wednesday" (the same weekday means a week later; *weeks later* adds more).
  A vendor that ships any day has "delivered N days after ordering" instead, and how many days an
  order should last (7 unless set). **Safety days** is the cushion: how many days' usage should
  still be on the shelf when the next delivery arrives (2 unless set). A vendor with nothing set
  here uses the lead time Unleashed holds for it, if any; otherwise only its par levels.
- **Usage**: what left stock each day over the last 8 weeks: sold (sales orders completed), used
  in production, and changed by stock adjustments, waste and stock counts (a count that found
  less is usage nobody recorded). It's averaged by day of the week, the last 4 weeks counting for
  more (65%), and shows ↑ or ↓ when it has moved 15% or more.
- **The working**: the next order (by its cutoff) arrives on a known day, and the one after that
  on another, so this order has to last from its delivery to the next, plus the cushion:
  *usage from this delivery to the next + cushion − what will be on the shelf when it arrives*
  (on hand, less what's used until then, plus what's already on order). Nothing is ordered while
  what's there lasts past the next delivery with the cushion to spare. It's rounded up to a whole
  unit and to the fewest the vendor sells. A product that runs out before the order can arrive
  is flagged in red. A product with no usage lately is ordered by its par level.
- **Draft this order** opens a new purchase order for that vendor with those quantities (in the
  unit each is bought in), each line saying how it was worked out, and the delivery date filled
  in. Nothing is sent until it's made.
- **Needs attention** (and the morning email) lists **Orders to place today**: the vendors with
  something to order whose cutoff is today, with the time.

## Store forecast (admins only)

Warehouse → Store orders → **Forecast**: what each store is expected to order next, learned from
the sales orders made to it (the last 26 weeks, as soon as they're in Unleashed). **Only admins
see it**: the button isn't shown to anyone else, the page refuses them, and a draft made from it
is empty for them. **Three forecasts run side by side** and are checked against the same orders,
so it shows which to trust for each store: **the rules** (below; fixed arithmetic on each store by
itself, nothing stored) and two **trained models** fitted to every store's orders together
(further down): the **simple** one and the **boosted** one.

- **When**: the days of the week a store's orders are usually made on (those with at least half
  as many orders as its busiest day, over 12 weeks) and how far apart they are give the day the
  next is expected; one that hasn't come by then is marked late.
- **What, by the rules**: for each product, its usual size on an order made that day of the week
  (recent orders counting for more), and how often it's on an order at all. A product on most
  orders is expected on the next; one ordered every third order is expected when it's about due;
  one ordered once isn't expected. It also shows the average a week lately and whether that's
  rising or falling.
- **How right they've been**: each forecast is run as it would have been before each of the
  store's last 8 orders and set against what was ordered. The score is how much of the order
  matched (a product missed, or one expected that wasn't ordered, counts wholly against it).
  The one most right for a store is in bold, and its draft button is the highlighted one. When
  one stays high, the store's orders can be drafted from it instead of waiting for its request.
- **Draft from the rules / the simple model / the boosted model** opens a new sales order to the
  store with that forecast's products and quantities, each line saying what it's from. Nothing
  is made until it's saved.

It needs at least 4 orders to a store before it says anything of that store's own. A store is an
Unleashed customer ticked as a store under Settings → COGS.

**The trained models** (`forecast_ml.py`) are fitted to the data rather than fixed, on **all the
stores at once** (up to 78 weeks back), so what one store's orders show helps read another's.
That's what makes them worth more as stores are added: ten stores are ten times the examples of
how a store orders. Each is two models, trained on one row for each product on each past order:
*whether* the product is on the order (a chance; the page shows how sure it is), and *how much*
when it is (as where the size falls in the product's own range, so a product always ordered in
5s stays at 5). What they're given:

- **The store's own record of the product**: how often it's been on the last 5, 10 and 20 orders
  and on orders made that weekday, how many orders since it last was against how far apart it
  usually comes, whether the rules call it due, its last sizes, its trend, and how much of its
  last order should be left at the rate the store goes through it.
- **The gap** since the store's last order against its usual gap, and what this product has done
  with long gaps before (milk follows the gap, cups don't).
- **The chain**: how often the *other* stores have had the product on their orders lately,
  whether they're ordering more or less of it than a month ago (a season or a promotion shows
  there before one store's own record does), and what size it would be here if this store took
  it like they do, for its size.
- **The store's sales**, when Square is connected (see *Square* below): whether it has sold more
  than usual since its last order and this week, and what this product does after strong sales.
- How many orders the store has made (a new store's own record counts for less), the day of the
  week and the time of year.

The two kinds:

- **Simple**: a logistic regression and a ridge regression (numpy). Steady on little data, and
  the page lists what weighs most in it (*What the simple model goes by*). **Each store has its
  own**, fitted to every store's orders with that store's own counting 4 times the others' (once
  it has 150 product lines of its own).
- **Boosted**: gradient-boosted trees (scikit-learn's HistGradientBoosting: 150 small trees for
  each of the two questions). They find what the simple one can't say ("this matters only for
  big stores, only on Fridays"; they're told each store's orders a week and how big its orders
  are), and need more data to be worth it: they're trained once there
  are 2,000 product lines on past orders. The trees are kept as plain numbers and read back with
  numpy (and checked against scikit-learn's own answers when they're made), so only training
  loads scikit-learn: the pages never do.

**No store is given another's order.** Every quantity starts from the store's own usual size for
the product, and the models only say where in that store's own range the next order falls; what
the stores share is *how* ordering behaves (what a long gap does, what a rising trend does), not
how much. So a store selling three times another's volume is still forecast at its own sizes.

**They learn clean data, at night.** Only **completed** sales orders are learned from (by the
rules too): one still parked or placed may yet be changed, so it's shown on the page as *Open now*
and counts from the moment it's completed. And the trained models train **after
`FORECAST_TRAIN_HOUR`** (10 pm, business time; set `TIMEZONE`): at the first sync past it, when
the stores have closed and the day's orders are completed, they're trained again in the
background if there's anything they haven't seen (about 20 seconds for ten stores), and again at
any later sync that night that brings more. They're kept in the database (`forecast_models`, as
JSON) for every instance. Through the day the pages use last night's models (on the store's
orders as they are now) and say when there's something they'll learn tonight; **Train now** has
them learn it at once. Their scores are honest: the orders they're checked on are taken in up to
6 batches, oldest first, each read by models trained only on orders from before the batch.

**A store that has just opened** has no orders to learn from. Under its name on the forecast
page: *Forecast it like* another store, *at* a percent of its size ("like Torrance at 80%").
That gives the other store's next order (by whichever forecast is most right for it) at the new
store's size, and a **Draft a sales order from this** button. Once the new store has made an
order or two, the page says what size its orders have actually been against the other's, to set
the percent by. From its 4th order it has its own forecast, and the trained models read it with
what the others have taught them.

On a made-up chain of ten stores (`tools/simulate_stores.py`: different sizes, order days,
seasons, growth, missed orders and two new openings, with a lot of chance in it), over each
store's last 20 orders: the rules got 49% of an order right, the simple model 52%, the boosted
53%. Real stores will differ; the page shows what each is getting on yours.

Needs `numpy`, and `scikit-learn` for the boosted kind (both in requirements.txt). Without
scikit-learn the boosted column says so and the rest carries on; without numpy, the rules alone.

## Square: the stores' sales, for the forecast

Settings → **Square** (admins). A store orders from the warehouse what it has sold, a few days
later. Its sales orders only show that after the fact; Square shows it the day it happens. So
Core reads each store's Square location and gives the store forecast's trained models what the
tills took.

- **Connecting**: in the Square Developer Dashboard, make an application and copy its production
  **access token** (it needs ORDERS_READ, ITEMS_READ and MERCHANT_PROFILE_READ). Set it as
  `SQUARE_ACCESS_TOKEN` in Core's environment, where the Unleashed keys are (never in a file in
  the repository). `SQUARE_ENVIRONMENT` is `production` unless set to `sandbox`. Core only ever
  reads from Square.
- **Which location is which store**: on the page, *Read the locations from Square*, then choose
  each location's store (the customers ticked as stores under Settings → COGS) and Save. Only a
  location that's a store is read.
- **What's kept**: for each location and day, the sales taken, the net sales (after discounts,
  before tax and tips) and how many of each item sold, with its category in Square's catalogue
  (its reporting category when it has one). Daily totals only: no order, payment or customer.
  A day is the location's own day (its time zone in Square); a sale counts on the day its order
  closed, a refund on the day it was made.
- **Syncing**: after each Unleashed sync the last 3 days are read again (late orders, refunds)
  and the history is carried further back, two weeks at a time for a couple of minutes, until it
  reaches 80 weeks. A busy chain's history takes a day or so of syncs to arrive; the page shows
  how far it's got. **Sync now** does a round straight away.
- **What the forecast does with it** (`forecast_ml.py`): for each product on each order, whether
  the store has sold more or less than its usual since its last order, and this week. An order is
  made after the store has closed, so the sales it answers run from the day after the last order
  **through the order's own day**; today's count as a whole day 45 minutes after
  `STORES_CLOSE_HOUR` (5 pm), so a forecast looked at after closing has the day's sales in it.
  Also: what *this
  product* has done after strong sales before; and whether the kind of item it goes into (the
  Square category its order sizes have followed most closely) is selling more than usual. No
  recipes are needed: which sales move which product is learned from the store's own orders.
  The models train again when there's another day of sales. A store without Square is forecast
  as before.

On the made-up chain (see above) with the stores ordering after they close: the boosted model
got 57% of an order right with each store's sales and 56% without (the simple one 54% and 53%;
the rules 52%).

It reads Square's Orders API (`POST /v2/orders/search`, COMPLETED orders by when they closed),
`GET /v2/locations` and `GET /v2/catalog/list`, as Square documents them; it has been tried
against a made-up Square (`square.MockSquare`, the same pages, cursors and filters), not yet
against a live account. The first *Read the locations* on yours is the check.

## Batches: expiry and trace

Warehouse → **Batches**, for batch-tracked products:

- **Expired or expiring** within 3 to 60 days (14 to start with): each batch in stock, where it
  is, how many, when it expires and what it's worth at average cost, from Unleashed's batch list.
  The CSV has every batch in stock.
- **Trace a batch** (a product and a batch number, any case): from the last 12 months'
  documents, where it came from (the purchase order it was received on, or the production order
  that made it), what it went into (production orders, with the batches they made and the
  customers and stores those went to), which sales orders sent it out (stores marked), what came
  back on credit notes, stock adjustments to it, and what's left in stock. For a recall.
- A production order is only listed under "went into" when Unleashed says which batch of the
  component it used. One that used the product without saying (as older ones may) is listed
  separately under **May have gone into**, since any of its batches might be the one.

## Waste log

Warehouse → **Waste**: staff record what was thrown out, from a phone. For each product: how much
(in the unit it's stocked in), why (spoiled, expired, damaged, spilled or dropped, made wrong,
tasting or samples, other) and an optional note.

- **Record it** takes it out of stock in Unleashed straight away as one completed stock
  adjustment, at average cost, each line's comment saying why ("Waste: Spoiled - fridge left
  open"). A batch-tracked product is taken from its soonest-expiring batches. It's refused if
  Unleashed has less than that in stock. The adjustment goes under an Unleashed adjustment reason
  named for waste, wastage, spoilage or write-offs if the account has one, else its first reason.
- The page shows this month's waste **by reason** and **by product**, and every line recorded
  with who recorded it and the adjustment. The COGS page says how much of the month's write-offs
  was logged as waste, by reason.
- **Access**: the **Waste log** area opens only this page (for kitchen or store staff); Warehouse
  includes it.

## Production plan

Production → **Plan**: what to make now, from the par levels of the products made here (their
minimum and maximum stock levels in Unleashed, as on Stock on hand).

- A product is due once its stock (on hand − allocated + open production orders) is down to its
  minimum; **Make** is enough to get back to its maximum, rounded up. An open order opened without
  a quantity isn't counted as coming (its 1 is a placeholder), and the page says so.
- **Can make** is what the components on hand allow, after the open production orders and the
  products above it in the list (the most urgent first), and **Short** names each component there
  isn't enough of. **Start →** opens a new production order for it.
- On Stock on hand, a product made here that's at or below its minimum has **Make →** (to this
  page) instead of Order. Products made here without par levels are listed so they can be set.

## Supplier prices

- **On a purchase order's form**, each line shows the last price paid for that product in that
  unit (when, on which order, from whom); when the price on the line is 2% or more away from it,
  the note turns red with the change.
- **On a purchase order's page**, a line priced differently from the order before it (same
  product and unit) says what it was and the change.
- **Purchases → Price history**: every product whose latest price moved 2% or more in the last 6
  months, biggest change first; pick a product for every order of it in the last 12 months, with
  the change at each. Both have a CSV.

## Products: added, copied, changed and removed

Warehouse → **Products** lists the products in Unleashed (find by code, name or the supplier's
code; filter by group), and adds and changes them in Unleashed from Core, with the details its own
Add Product screen sets a product up with:

- **Details**: product group, product code, description and notes (e.g. the vendor's own name for
  it). A new product's code is suggested from its group when the group's codes are numbers: one
  more than the highest, as long (30000055 → 30000056); it can be typed over.
- **Units**: the unit it's *kept in* (stock is counted in it), other units it's bought in with how
  many of the kept unit are in one (a case of 6 bottles: 6), and which unit it's *bought in*. A
  unit has to exist in Unleashed first: its API can list units, not add them.
- **Supplier and prices**: the supplier, their product code and price (per unit bought), lead
  time, minimum order; the default purchase price (per unit kept) and sell price.
- **Type**: tracked by batch, component, made here, sold, bought.
- **Stock levels and barcode**: minimum and maximum stock (the par levels Stock on hand and the
  reorder plan use), barcode.

**Copy** (on the list, or on a product's page) starts a new product set up like another: the same
group, units, supplier, prices, type, stock levels and notes; only its code, description, barcode
and the supplier's code are new. **Edit** changes one: Unleashed replaces the whole product on a
change, so Core reads it first and sends everything it doesn't show (sell price tiers, accounts,
dimensions...) back as it was. Unleashed's own rules hold: a code can't change; the unit it's kept
in can't change while it has other units; batch tracking can't change while it has stock or open
orders (the form says so). Everything is checked before it's sent, and read back after.

**Remove** makes a product obsolete in Unleashed: it's taken off the lists and order forms and its
history stays. Unleashed refuses while it has stock on hand or is on an open order (Core says so).
**Removed products** lists them, with **Bring back**. Anyone with Warehouse access can do this.

## Sales orders: batches and the packing slip

**On the sales order form** (new or changing one): as soon as a product tracked by batch is
picked, a *Batches* box opens under it, and when its quantity is entered the first expiring of
what's in stock where the order ships from is filled in. The batches can be changed (each one's
list says how many it has left and when it expires), split with **+ Another batch**, or removed;
once one's been changed by hand it stays as typed, and a note says whether they add up to the
line, or if a batch is asked for more than it has. Changing *Ship from* fills them in again from
that warehouse. They're saved on the order in Unleashed with it (read back; nothing leaves
stock), and the order is refused, with what was typed kept, when a line's batches don't add up to
its quantity. Changing an order shows the batches it has.

On an open sales order (Warehouse → Sales → the order):

- **Assign batches…** (for an order made without them: from a store request, a forecast draft,
  or in Unleashed; shown when something on it is tracked by batch): choose the batches to pick
  for each such product, with how many of each; they start as the first expiring of what's in
  stock in the order's warehouse. They have to add up to the line's quantity. They're saved on the
  order in Unleashed (nothing leaves stock yet) and read back. Until they are, the order says
  *Batch not assigned* against the product. **Change batches…** changes them while it's open.
- **Print packing slip** opens the slip in a new tab, with a **Print** button: the order number,
  customer and where it goes (the order's delivery address in Unleashed, else the customer's),
  the dates, their reference and the order's note, then each product with a box to tick, its code,
  quantity and unit, and the batches to pick with their expiry (or *Batch not assigned* in red),
  and lines for who packed, checked and received it. No prices. It prints on one clean page
  (the browser's own header and buttons left off); a completed order's slip can still be printed.
- **Complete…** starts from the batches assigned on the order, so they don't have to be entered
  twice.

## Store ordering

Warehouse → **Store orders**: stores ask the warehouse for stock, and the warehouse turns the
request into a sales order. A store is an Unleashed customer ticked as a store under
Settings → COGS.

- **Par levels** (set by someone in Warehouse, per store): for each product the store carries,
  how many it should have after a delivery, in the unit it's stocked in. They're kept in Core.
- **New request**: the store's products with their pars. Store staff type what's **on hand**,
  and **Ask for** fills in with what's needed to get back to par (rounded up); it can be changed,
  and 0 or empty asks for none. A needed-by date and a note are optional.
- **The warehouse** opens the request, changes what's sent if it can't send it all, picks the
  warehouse it's sent from, and presses **Make the sales order**: a parked sales order to the
  store in Unleashed, at each product's sell price, referenced "Store request N". From there it's
  an ordinary sales order: picked, completed, and counted in that store's COGS. A request can also
  be cancelled, with a reason.
- **Access**: the **Store ordering** area (Settings → Access profiles) opens only these pages: a
  store's staff ask for stock and see the requests, nothing else in Warehouse. Setting par levels
  and making the sales order need Warehouse, which includes Store ordering.

## Emailing purchase orders to vendors

Unleashed's API has no "email this supplier their orders" setting and sends no email, so Core
keeps the choice and sends the email itself.

- **Purchases → Vendor emails**: tick the vendors that take purchase orders by email, with the
  address their orders go to (it starts as the vendor's email in Unleashed) and, optionally,
  who gets a copy. Several addresses are separated by commas.
- A **placed** order to one of those vendors shows **Email to vendor…** on its page, and says
  it hasn't been emailed yet. The button opens the message exactly as it will go (who to, the
  subject, each line in the unit and at the price it was ordered at, charges, total, where to
  deliver), with room for a note; **Send** sends it. Nothing is ever sent without that click.
- The order's page then shows who it was emailed to, by whom and when; **Email again…** sends
  it as it is now (after a change, say). A parked order (a draft) isn't sent.
- The email goes only to the addresses saved for the vendor, never to one typed on the send
  page.
- **The order is attached as a PDF** (`PO-….pdf`), as well as being in the email itself. The
  order's page has **Open as a PDF** and **Download** for the same file, and the send page links
  to it, so you can see what the vendor gets. The PDF is Core's own layout: Unleashed's API
  doesn't give its purchase order template. It's made by Core itself (`simple_pdf.py`), with
  nothing extra to install.
- **Send a test email to myself** on the Vendor emails page checks that sending works before
  a vendor is sent anything. While email isn't set up, that page lists each setting by name and
  whether Core can see it (never its value), so a misspelled name in the environment
  properties shows as missing.
- Until email is set up (one of the two ways below), the pages show what would be sent and say
  that email isn't set up.

**Through Microsoft 365, from each person's own mailbox** (used when its three settings are
there). Core is registered once as an app in your Microsoft organisation; after that an order
is sent from the mailbox of whoever is signed in to Core and pressed Send. It comes from their
address, is kept in their Outlook Sent Items, and the vendor's reply goes back to them. Each
person's Core sign-in email must be their Microsoft 365 address. A Microsoft 365 Global
Administrator sets it up, once:

1. **entra.microsoft.com** → Identity → Applications → **App registrations** → **New
   registration**. Name `Yeems Core`; *Accounts in this organizational directory only*; no
   redirect URI → **Register**. Copy the **Application (client) ID** and **Directory (tenant) ID**.
2. **API permissions** → Add a permission → Microsoft Graph → **Application permissions** (not
   Delegated) → `Mail.Send` → Add → **Grant admin consent**.
3. **Certificates & secrets** → New client secret → copy its **Value** (shown once). Note when it
   expires: sending stops then until a new one is made and put in step 4.
4. Elastic Beanstalk → Configuration → Updates, monitoring, and logging → Edit → Environment
   properties: `MS_TENANT_ID`, `MS_CLIENT_ID`, `MS_CLIENT_SECRET` → Apply.
5. In Core: Purchases → Vendor emails → **Send a test email to myself**.

With that permission the app's secret can send mail as anyone in the organisation, so it's
kept only in the environment properties. Microsoft can limit the app to the members of one
mail-enabled security group (`New-ApplicationAccessPolicy -AppId <client id> -PolicyScopeGroupId
<group address> -AccessRight RestrictAccess` in Exchange Online PowerShell); Core works either
way, and says so when Microsoft refuses a sender. If the secret may have leaked, delete it in
Entra (sending stops at once) and make another. Core itself only sends as the person signed
in, only to a vendor's saved addresses, and only after the Send click.

**Through a mail server, from one mailbox**: set `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`,
`SMTP_PASSWORD` and `MAIL_FROM` (see Configuration). Any SMTP service works (Amazon SES, Google
Workspace). Every order is from `MAIL_FROM`, with replies going to the person who sent it.
`MAIL_FROM` must be an address that service lets you send as, and the domain should have
SPF/DKIM set up there, or vendors' mail servers may mark the orders as spam.

## Stock adjustments, transfers and counts

Warehouse → Transactions makes them in Core, written to Unleashed through its API
(StockAdjustments, WarehouseStockTransfers) and kept in the shared copy straight away. What
each warehouse holds is read from Unleashed itself when one is made, not from the copy.

- **Adjustments** (+ Adjustment): the warehouse, a reason from Unleashed's list, and for each
  product the change (−3 gone, 5 found) or the quantity there should be; the other fills in
  from what's there now. Stock taken out goes at its average cost; stock added at the unit
  cost entered (its average cost, or default purchase price, when blank). A batch-tracked
  product then asks how much of each batch there should be, or a new batch with its expiry.
  Unleashed's API only creates adjustments (no edit, complete or delete), so Core makes them
  completed: the stock changes straight away, and a mistake is undone with another one.
  Unleashed's `NewQuantity` and `NewActualValue` are, despite their names, the signed change
  in quantity and value (its reference's "Lost 2 somewhere" line is −2 and −18.884), and
  that is what Core sends and reads: adjustments count in COGS (write-offs), transactions
  and the day-by-day check by those. Core reads the stock on hand before and after sending
  one, refuses one that would go below zero, and says if the stock didn't move as asked.
- **Transfers** (+ Transfer): from one warehouse to another, products and quantities (with
  what the "from" warehouse holds beside each), saved parked (a draft), placed (on its way)
  or completed now. An open transfer can be edited, completed (the stock moves, at average
  cost) or deleted. The sync copies transfers too (all of them the first time, then what
  changed, as their API only filters by change date).
- **Batches have to be in stock**: wherever batches go out (sales orders, assigning batches,
  completing, transfers, supplier returns, and adjustments taking stock out) each batch has
  to be in Unleashed, in that warehouse, with that much in stock (the same batch on several
  lines counted together). The forms say so as it's typed, and Core checks again with
  Unleashed before sending anything, because Unleashed itself accepts a batch it doesn't
  have without a word and allocates nothing. Receiving, and adjustments or counts putting
  stock in, can still make a new batch.
- **Batches on transfers**: a product tracked by batch shows its batches under its line as
  soon as it's picked, first expiring first from the "from" warehouse, to change or split,
  as on a sales order; it can't be completed without them. Unleashed won't complete such a
  transfer without batches adding up to it ("The batch number quantity and the transfer
  quantity must match"), though its reference has listed no batch field on transfers since
  2024. Core keeps the batches chosen (`transfer_batches`) and tries, in turn, the ways
  Unleashed takes batches elsewhere (`TRANSFER_BATCH_WAYS` in unleashed/stock_writes.py: each
  line changed with `BatchNumbers`, `ProductTracking`, `BatchNumber` and `ExpiryDate` on each
  line, and two more), completing it after each: a way it ignores moves nothing, since it then
  refuses to complete, so the first that completes is the one it reads, and the transfer's
  page says which. (Sending `BatchNumbers` on the whole transfer was tried on the live account:
  Unleashed kept the transfer but not the batches.) Core reads the batches in both warehouses
  before and after: if Unleashed moved
  others, it swaps them back with a stock adjustment in each warehouse ("Transfer batches")
  that changes no quantity or value; if Unleashed refuses the batches, nothing moves and Core
  says to complete it in Unleashed with the batches listed.
- **Stock counts** (+ Stock count): Unleashed's API only lists the counts made in Unleashed,
  so counts are kept in Core. Pick the warehouse and, if you like, one product group: each
  product gets a line (each batch, for a batch-tracked one) with what Unleashed says is
  there. Count over as many saves as it takes; several people can count at once, as a save
  only changes the lines typed in. "Hide what Unleashed says" makes it a blind count.
  **Post the differences** sends one completed adjustment (reason "Stock count", or another
  chosen): each counted line moves the stock there now by counted − expected, so sales and
  receipts during the count stand. A count that matches needs no adjustment.
- **COGS**: when it counts only some warehouses, stock transferred in from the others counts
  like a purchase ("transferred in", on the COGS page and its breakdown); stock transferred
  out counts as used, as stock leaving them always has.

## WMS: storage locations, put-away and picking

The WMS tab keeps where in each warehouse the stock is, and in what state, under Unleashed's
numbers. Unleashed stays the system of record by warehouse, product and batch (with the costs and
COGS); Core's ledger (`wms.py`, with `wms_ops.py` for what touches Unleashed) always adds up to it.
The decisions behind it are in `docs/WMS_PLAN.md`.

- **Starting** (WMS → Overview, per warehouse): what Unleashed holds there now goes into the
  warehouse's **UNASSIGNED** location, by batch for products tracked by batch. Every warehouse gets
  **INBOUND** (received, not put away), **OUTBOUND** (picked, waiting to go) and UNASSIGNED.
- **Locations** (WMS → Locations): code, barcode (made from the code), zone, aisle, rack, level,
  bin, storage condition and pick order (the order they're walked in when picking). **Labels**
  print from the browser as Code 128 barcodes (`barcode128.py`), for the Zebra scanner.
- **Statuses**: available, inbound, quality hold and staged. Inbound and held stock are never
  allocated or picked; they're kept in Core only, so Unleashed still counts them as available.
- **Receiving**: a purchase order received in Core goes into INBOUND (each line can be put on
  quality hold on the receive page), with a put-away task per product and batch. A transfer
  completed in Core into a warehouse with a ledger does the same; one out of it takes the stock
  out of its locations.
- **Put away** and **Move**: scan screens. The scanner types the barcode and presses Enter: Enter
  moves to the next empty field and sends the form only when it's full. The product is the
  product code or its barcode in Unleashed; the batch is typed or scanned as it's labelled. A put-
  away suggests a location already holding the product, else an empty one.
- **Stock by location**: find by product, location, barcode, batch, status or expiry; put stock
  on quality hold and release it.
- **Orders**: an open sales order is **released**: placed in Unleashed and its stock allocated in
  the WMS, first expiring first (then first received, then pick order), keeping any batches
  already on the order, never expired, held, inbound or unassigned stock. What can't be allocated
  is a shortage, said on the order and under Exceptions. An allocation can be moved to other
  stock, with a reason; every change is kept with the order. Released orders are picked and
  issued in the WMS: Core's own Complete and Edit send them there.
- **Picking**: pick lists of the released orders, in location order, printable; each line scanned
  (location, product, batch, quantity). One that can't be picked in full is reported short: what
  was there goes to OUTBOUND, the rest comes off the allocation and is listed under Exceptions.
- **Outbound**: an order picked in full is **issued**: completed in Unleashed with the batches
  picked, and its stock leaves OUTBOUND. Picked in part, it's split: the order is cut to what was
  picked and completed, and the rest made a new parked order (a backorder). Picked stock can be
  put back where it came from before it's issued.
- **Reconciliation**: after every sync (and on demand), each warehouse's ledger is compared with
  Unleashed by product and batch. More in Unleashed goes into UNASSIGNED; less is taken out of
  UNASSIGNED first, then OUTBOUND, then storage (first expiring first). Stock taken from a real
  location, or from quality hold, is reported under Exceptions. An order released in the WMS but
  completed or deleted another way has its allocations given back.
- **Every movement** is kept in `wms_transactions`, never changed or deleted, with who did it and
  why (WMS → History); a form sent twice (a double tap) posts once. **Trace** follows a batch
  from its receipt through every location to the orders it went out on.
- **Access**: two areas for profiles. *WMS floor work* opens the overview, put away, picking, move
  and stock lookup. *WMS* opens all of it: starting and reconciling, orders and allocations,
  quality hold, goods issue, locations, exceptions and history.

## Access profiles

With team accounts on, every person is either an **Admin**, who opens every tab
and Settings, or has an **access profile**: a kind of account and the tabs it
opens (Finance, Warehouse, Production, Maintenance). Admins create and change
profiles under Settings → Access profiles and give each person one on the Team
page. A page in a tab someone's profile doesn't open isn't shown to them; the home
page opens the first tab they have. Someone with no Finance, Warehouse or
Production doesn't see the Unleashed sync status either.

**Maintenance requests** is a narrower choice than Maintenance: it opens only the
Requests page, so baristas and store staff can report a problem (with a photo) and
follow what happens to it, without seeing or changing the rest. Maintenance
includes it.

The first time this version runs it creates two profiles: **Standard** (Finance,
Warehouse, Production: what every member could see before) for everyone already
on the team, and **Maintenance technician** (Maintenance only). Without team
accounts (a shared password, or none) everyone opens every tab.

## Sign-in and security

- **Passwords** are stored only as salted hashes. Five wrong tries lock sign-in with that
  email **from that device** (network address) for 15 minutes. It's counted per email and
  device, so someone guessing at an account locks themselves out, not its owner, and an
  email with no account is treated the same, so the message doesn't say which emails have
  one. A password reset (Team page, or `ADMIN_RESET`) lifts the lock.
- **Signing out** ends that person's sessions everywhere, as a password change, a reset or
  deactivation do; a copied sign-in cookie stops working.
- **Changes only from Core's own pages.** Anything but a read is refused (403) when the
  browser says it comes from another website, including another site under the same domain
  (`Sec-Fetch-Site`, `Origin`, or the `Referer`); the sign-in cookie is also `SameSite=Lax`.
- **Pages** can't be shown inside another site's frame, aren't kept by the browser after
  sign-out (`Cache-Control: no-store`), and send `X-Content-Type-Options`, `Referrer-Policy`
  and a `Content-Security-Policy`; over HTTPS (`SECURE_COOKIES=1`) also
  `Strict-Transport-Security`. After signing in, Core only ever redirects to its own pages.
- **The "can't start" page** says what to fix in plain words; the technical details (which
  can name the database) are only in the server's log.
- **CSV exports** put an apostrophe before text that starts like a formula, so a spreadsheet
  shows it, not runs it.
- `python tools/route_audit.py` walks every page as a visitor who isn't signed in and as
  someone with the narrowest access, and reports anything they can reach (see Working on Core
  with Claude Code).

## Maintenance

The maintenance scheduler, brought into Core and kept in its database (the
`maint_*` tables). It follows SAP Plant Maintenance's model, kept simple:

- **Functional locations** form a tree (a store, its kitchen, the espresso
  station in it), each with a **code** that nests: `GAR`, `GAR-KIT`,
  `GAR-KIT-ESP`. A child's code starts with its parent's; changing a code renames
  the codes under it. Find one by code or name. A location's tasks include the
  ones in the locations under it.
- **Master data** on each location: site, cost center, work center (who looks
  after it) and criticality (**A** stops the business, **B** slows it down, **C**
  can wait). Left blank, each comes from the location above, so setting the cost
  center on a store covers everything in it; the page says where a value came
  from.
- **Templates** are reference structures (a standard store: bar, kitchen,
  espresso station, with their tasks). Their tasks never come due. **Copy this
  structure** on any location copies it and everything under it to a new place,
  renaming the codes (`TPL-KIT` becomes `TOR-KIT`), optionally with its tasks.
- **Equipment** is separate from where it is: a machine has its own number
  (`EQ-00001`), make, model, serial number, tag, purchase date and cost, and
  warranty. It's installed at a location, taken to storage or retired, and every
  move is kept with its date and note. Its tasks go with it when it moves. It takes
  its cost center and criticality from where it's installed, unless it has its own.
- **Counters** on equipment (shots, hours, gallons) take readings that only go up;
  the usage rate per day comes from the last 180 days of readings.
- **Tasks** repeat by time (every so many days) or by usage (every so much on one of
  its equipment's counters: every 10,000 shots), one or the other, chosen on the
  task's form. A usage task's due date is estimated from the usage rate. (A task
  from before that choice may be due by both, whichever comes first; it stays so
  until it's edited and saved as one.) Dates are in the business's time zone (`TIMEZONE`). A task is
  overdue once its date has passed; one being worked on can be marked in progress.
  Each can be assigned to someone who can open Maintenance, have **steps**,
  and have a part with its vendor, part number and lead time: the part shows under
  **Parts to order** from the date it should be ordered (due date less the lead
  time), a week ahead.
- **Active, inactive or obsolete**: a task can be made **inactive** (paused: it never
  comes due or shows as overdue, and can be switched back on) or **obsolete** (retired,
  kept for its history), with a note, from its page, or for several at once with the
  tick boxes and the bar on the Tasks list (Show → State, or the "inactive or obsolete"
  link, finds them). Making one active again moves a time-based task whose date has
  passed on to the next date on its schedule, and a usage-based one counts from the
  counter's reading then, so it doesn't come back overdue. Work can only be recorded on
  an active task. Retiring equipment needs its active tasks made obsolete (or inactive)
  or moved first; location templates copy only active tasks.
- **The same task on several pieces of equipment**: when adding a task, tick every
  piece of equipment it is for and each gets its own task, due date and history (a
  usage-based task uses each one's counter of the same name; pictures are copied).
  On an existing task, **Copy to other equipment** does the same.
- **Steps** are written on the task itself when adding or editing it (a burr clean:
  unplug, remove the burrs, vacuum, reassemble), each with optional minutes; rows
  are added with **+ Add a step**, and a new task can start from another task's
  steps. Recording the work ticks them off.
- **SIMPTWW**: each task's form and page are its job plan, in seven parts:
  **S**afety (a list: each hazard, with what's done about it beside it), **I**nformation
  (the steps and instructions), **M**aterial (the part to order, consumables, chemicals),
  **P**eople (how many it takes), **T**ools, **W**here (the location or equipment and
  how to get to it) and **W**hen (by time or by usage, and the best time to do it).
  Who it's assigned to is beside the task's name, not part of the plan.
  Each part can have pictures (the lockout point, the part, the tools laid out),
  added or removed when adding or editing the task; other files stay under Files.
  The hazards show again where the work is recorded. Safety notes written before
  hazards were a list are kept and shown under it until they're removed on the form. Tasks made before SIMPTWW
  keep what they had and are filled in by editing them: the letters under each task
  in the lists are solid for the parts filled in, and Tasks → Show → **SIMPTWW not
  filled in** lists the ones with gaps. The CSV has the SIMPTWW columns.
- **Recording work** (completed, or skipped with a reason) keeps who did it, when,
  how long, labor hours, parts used and their cost, the steps done, the counter
  reading and notes. A time-based task moves on by whole intervals from the date
  it was due to the first one after today, so it keeps its schedule however late
  it was done; a usage-based one counts its next interval from the reading.
- **Requests** (SAP's notifications) are problems reported: what's wrong, which
  equipment or where, whether the machine is down, details and photos. Priority is
  very high for a machine down, otherwise from the criticality of the equipment or
  place. A request becomes a **work order**, or is closed or rejected with a
  reason.
- **Where** a request or work order is, is picked a level at a time: the store,
  then what's under it, and so on, stopping at any level. The equipment list then
  shows only what's installed there or under it; picking equipment first fills in
  where it's installed.
- **Work orders** (`WO-00001`) have pictures added when they're made (more files
  later on the work order, where pictures show as thumbnails), are needed by a date, started and
  completed with findings (which closes their request) or cancelled (which opens
  it again). Labor (hours × rate), parts, services and other costs are added as
  lines while the work order is open.
- **History** shows tasks and work orders done at a location (and under it) or on
  a piece of equipment, with labor hours and cost by cost center and by
  equipment. Each location and piece of equipment shows its own.
- **Files** (PDF, Word, Excel, pictures, text; up to 16 MB) go with tasks,
  equipment, requests and work orders, stored in the database so every server has
  them.
- Anyone who can open Maintenance does all of this. Deleting a task (with its
  history and files), a location, a piece of equipment or a counter is for admins.
  Someone with only Maintenance requests reports problems and adds files to their
  own requests.

## COGS (running, month to date)

```
COGS = last month's ending inventory value   (StockOnHand?asAtDate=<last day of prior month>)
     + purchases received this month          (purchase orders by ReceivedDate: goods + shipping)
     − current inventory value                (StockOnHand now)
```

The COGS page also cross-checks the result against cost of sales (average
landed cost × quantity on completed sales orders) plus stock write-offs, and
flags any gap.

**Stock counts done in Unleashed.** A count completed in Unleashed's own Stock Count
screen moves stock without a stock adjustment, so Core reads the counts too
(`GET /StockCounts`, synced with the other documents). Each product counted differently
from what was on hand is a change of counted − on hand (`CountQuantity` −
`OnHandQuantity`), valued at the count's average landed price
(`AverageLandPriceAtTimeOfStockTake`), on the day it was completed. It counts with
write-offs, and shows as **Stock count** (its ST- number) in the day-by-day working, the
products' check and Transactions → History, instead of as "not on an order or write-off".
A change Unleashed also posted as a stock adjustment (same day, warehouse, product and
quantity) is counted once. The COGS total never depended on it (it comes from the stock
on hand); only the working that names what moved did. Unleashed's reference doesn't say
how a count's variance is valued, so Settings → Connection → **Check live data** lists the
counts of the last 90 days and what COGS makes of them, to compare with Unleashed's stock
movement report. Counts made in Core (Transactions → Stock counts) are posted as stock
adjustments and were always counted.

**Locations counted as inventory.** Under **Settings → COGS**, an admin ticks
the locations (Unleashed warehouses) whose stock on hand is inventory, for
example Warehouse, Cold Storage and Gardena; none ticked counts every warehouse.
This applies to everyone's COGS. Stock that leaves those locations counts as
used, wherever it goes. The sync keeps each location's stock history too, and
COGS switches to a new choice once a sync has downloaded it (until then it
counts every warehouse, and the page says so). The COGS page shows each
location's inventory at the start of the month and now.

**By store.** Stores are Unleashed customers that stock is sent to on sales
orders; an admin ticks which customers are stores under Settings → COGS. A store's
COGS is what was sent to it on completed sales orders that month, at
Unleashed's average landed cost when it went out (not the price on the order).
What wasn't sent to a store is shown underneath, so the rows add up to COGS:

```
COGS = sent to each store (cost of completed sales orders to it)
     + other customers (cost of their completed sales orders)
     + stock written off (adjustments in the COGS warehouse)
     + not on an order or write-off (usage not recorded, production losses, …)
```

**Day by day.** The "Not on an order or write-off" page (COGS → What's in this / Day by day)
checks each day of this month and last on its own: the stock at the end of the day against
the day before, less what that day's documents moved. What's left is what that day added to
the month's figure, with the products it's on, so drift shows the day it starts and a
difference on one day doesn't carry into the next. The days add up to the month's figure
(the page says whether they match); days over $25 are highlighted; CSV export.

A product's figure for a day isn't a transaction's amount: it's its stock at the start of
the day, plus what that day's documents moved, less its stock at the end. Open it for the
working: the stock at the start (quantity and value), each document with its number,
quantity and value (a purchase's goods and its share of the order's shipping, and the
warehouse it went into), what it should end at, Unleashed's stock at the end, and the gap
in quantity and value, with what kind of gap it is. Unleashed records every change to
stock on a document, so a gap is a document Core dates or values differently, or one it
doesn't read:
- the quantity adds up but the value doesn't: Unleashed valued it differently;
- the documents moved it but Unleashed's stock didn't: it moved on another day (look either
  side for the opposite amount). A whole order on one day and its opposite the next is the
  sign of Core reading Unleashed's daily stock as the wrong end of the day (Settings → COGS),
  or of an order whose received date isn't when it was receipted;
- a purchase into a warehouse COGS doesn't count: bought, but never in the stock counted;
- the stock that stayed revalued: when stock comes in at a different price, Unleashed's
  average cost moves, and what was already there changes value with no document. A gap a
  little bigger than an order is often this, and the working says how much.

**Returns.** Stock sent back to suppliers comes off purchases (it wasn't used), and what
customers send back into stock comes off cost of sales, and off the store's share when a
store sends it back. Credits that don't go back into stock (thrown away) don't change COGS:
the stock already left. The sync copies credit notes and supplier returns with the orders.

**Timing.** Opening and closing inventory are the stock at midnight (in
`TIMEZONE`). Unleashed gives stock "as at" a date, and when in the day that is
depends on the account: the end or start of the day here, in UTC or in New
Zealand time. Settings → COGS checks each reading against every day of last
month and this month, product by product (each day's change in stock against the
sales completed, purchases received, write-offs and production orders between,
using their times of day), and says which matches. COGS reads it that way
automatically, checked again whenever the copy changes (**Automatic**, the default; an
admin can fix one reading instead, and the page says if a fixed one explains clearly less).
COGS then takes the date nearest midnight and adds or takes away the documents in between, so every sale
lands in the month it was completed. The current stock is read at the start of
each sync, before the documents, and what they moved after it is added. Sales and
production orders count in the month they're completed, however long before
they were placed. Day-to-day stock changes no document explains are listed by
day and product (a transfer to a location COGS doesn't count, a credit note, a
stock count): they're what remains in "not on an order or write-off".

**Store** at the top of the COGS page picks one store (any customer until stores
are chosen in Settings) and shows what was sent to it that month: the total at
cost, its share of COGS, each product's quantity and cost (with CSV), and the
orders. The last 12 months table gets a column per store, and **Export CSV** in the By
store section downloads the split.

## Production

Production reads Unleashed **assemblies** (production orders) and **bills of
materials** (recipes), organised like an ERP's production module:

| ERP idea | Here | From Unleashed |
|----------|------|----------------|
| Production order | Production orders | Assemblies: Parked = open, Completed = made |
| Recipe / bill of materials | Bills of materials | Bills of materials, costed at today's average costs |
| Material availability check (MRP) | Material requirements | Open assemblies' components against stock on hand, sales allocations and open purchase orders |
| Goods issue / goods receipt | Warehouse → Transactions → History (type Production) | Completed assemblies: components out, product in |
| Order costing and variances | Production order detail, Component usage | Components used against the recipe × the order quantity |

- **Components used** = each assembly line's quantity plus its wastage.
- **Cost**: from the assembly line's cost when Unleashed gives one; otherwise
  estimated at today's average cost and marked with *. **Check live data**
  reports which cost field your account returns.
- **Material requirements** gives stock to open orders in due-date (Assemble
  by) order, so an order is Ready only if what's left after earlier orders
  covers it. Unleashed allocates a parked assembly's components, so its
  Available figure has already taken them out; that's added back first (never
  more than Unleashed has allocated), so an order isn't short of stock set
  aside for it. A production order's page shows the same figures.
- Assemblies only move value between products, so COGS is unchanged by them.
- If the API user can't read assemblies or bills of materials, everything else
  still syncs, and the Production pages say why they're empty.

### Starting, recording and closing out a production order

Production orders can be started here or in Unleashed. **New production
order** (Production overview, Production orders, or **Make it** on a bill of
materials) takes the product, assemble-by date, the **From** warehouse
(components are taken from it) and the **To** warehouse (what's made goes into
it), and comments. It doesn't ask how much to make: that's entered at the end,
when the order is completed. Unleashed needs a quantity to open an assembly
(`POST /Assemblies`, with `SourceWarehouse` and `DestinationWarehouse`), so Core
sends **1** as a stand-in and replaces it at close-out. Until then Unleashed
sets aside components for 1 and Material requirements counts the order as 1; the
order and the lists show "entered when it's completed" in place of the 1. The
form shows the recipe for 1 against available stock.

Closing the order out sends Unleashed the quantity made and what was used of
each component, in place of what Unleashed worked out from the bill of
materials.

1. **Operating procedure** (admins, once per product): Bills of materials → a
   bill → **Write the procedure**. Add notes shown at the top of every order
   (equipment, safety, hygiene), then the steps in order. Each step has
   instructions, the components it uses (shown at the step with the recipe for
   1), and fields the tech fills in: a **number** with a unit and an acceptable
   range (a weight, a temperature), **text** (a lot code), or **yes / no** (a
   check). Fields can be required. **A weight tells Unleashed how much was
   used**: for a number, choose the component it **counts as used of**, and what
   to multiply it by to get the component's unit in Unleashed (1 when the scale
   and Unleashed use the same unit; 0.001 for grams when Unleashed counts
   kilograms; 0.2 for pounds when Unleashed counts 5 lb bags). Several weights
   can count for one component (they add up), and a weight that counts always has
   to be entered. A step's number sets its order. **+ Add a step** and **+ Add a
   field** add more as you write; empty ones are left out when you save. Each
   step can show **pictures** (PNG, JPEG, GIF or WebP, up to 10): the browser
   makes phone photos smaller (1600 px) before sending them, and they're kept in
   the database. An order keeps the pictures its procedure had when it started;
   a picture removed from the procedure is deleted once no order being recorded
   shows it.
   Without a procedure, an order has a single step with nothing to record.
2. **Record** (anyone, e.g. production techs): open a parked order under
   Production orders. The procedure is there: notes, then each step's
   instructions. At each step, fill in the step's fields (there's no separate
   "used at this step" to type: the weights are the usage) and **Save step**. A
   number outside its range is flagged. A saved step shows who saved it and when,
   and can be updated until the order is completed. **What's been used** lists
   each component with what's been weighed so far, or that it follows the recipe.
   An order keeps the procedure it started with, so editing the procedure
   doesn't change orders already underway.
3. **Complete** (anyone): **Complete order** appears at the top and bottom of
   the procedure once every step with a required field or a weight that counts
   is saved (steps with nothing to record don't hold it up; until then it lists
   the steps still to save). Enter **how much was made** and the date. The page
   shows what will be sent for each component: what was weighed (times its
   conversion), or for a component nothing weighs (jugs, labels), the recipe's
   amount for the quantity made, worked out as you type it, with each weighed
   material's yield. Anything recorded outside its range is listed there first.
   **Complete in Unleashed** sends each component's amount as the quantity used
   (wastage 0), sets the quantity made and the assembly date, and completes the
   assembly, which moves the stock. The product's own yield (made ÷ planned) is
   only worked out for orders that had a planned quantity (those started in
   Unleashed).

**Batch-tracked products** (`IsBatchTracked` on the product in Unleashed): the
Complete page also asks for the batches made, one row per batch with its number
(up to 50 characters), quantity and expiry date, adding up to the quantity made.
They go in the same update as the quantities, as the assembly's
`PendingBatchNumbers` (`Number`, `Quantity`, `ExpiryDate`), which Unleashed turns
into batches when the assembly is completed. Core reads them back before
completing; if Unleashed didn't keep them exactly as sent, the quantities stay in
Unleashed but the order is left parked, and its page says to check the batches
in Unleashed and complete it there. The order page always compares the batches
recorded here with the ones Unleashed holds (pending or created), marking any
that are missing or differ.

Unleashed doesn't allow a completed assembly to be edited, so completing reads
the quantities back first. If Unleashed didn't keep them, or refuses to complete
(e.g. not enough stock), or anything else goes wrong, the order stays parked,
the reason shows on the order, and it can be completed again. A completion cut
off part-way (the app restarted) can be retried after 10 minutes.

**Orders finished in Unleashed.** An order completed or deleted in Unleashed
shows that in Core after the next sync. Each sync asks Unleashed for what
changed, which can't include an order deleted there (and may miss one completed
there), so every sync also re-reads, one by one, each order Core still shows as
open: a completed one gets its new status, and one Unleashed no longer has is
removed. To see it straight away, use **Check with Unleashed** on the order, or
**Check open orders with Unleashed** on Production orders. When that finds an
order completed on an earlier day, the next sync fetches that day's stock on
hand again, so stock and COGS for it are right too.

**Yield** is two separate measures:

- **Material yield**, for each material: what the bill of materials calls for to
  make the quantity actually made (its wastage allowance included) ÷ what was
  used of that material. Under 100% means more was used than the recipe allows.
  It shows per material on the order and on the completion page (as the quantity
  made is typed), and per material over any period in Component usage. It works
  for every completed order with a bill of materials, including ones completed
  in Unleashed.
- **Product yield**, for the finished product: quantity made ÷ quantity
  planned. Unleashed only keeps the quantity made, so the plan is recorded when
  an order is completed here; product yield shows on the order, in Production
  orders (and its CSV), on the Production overview and in Component usage, by
  product and overall.

Both are flagged under 95%. Procedures, step quantities and field entries live in
this app's database (`prod_steps`, `prod_runs`, `prod_step_records`,
`prod_step_entries`); Unleashed only receives the totals. A completed order's
page keeps everything recorded, read-only, as its batch record. Starting and closing out orders needs the instance with the Unleashed API key
(a view-only instance can record steps but not start or complete orders), and
an API key allowed to create and change assemblies.

## The mock Unleashed server

`unleashed/mock_server.py` implements the endpoints the dashboard uses, with
the same request signing (`api-auth-id` / `api-auth-signature`), paging and
JSON shapes as the real API: `/Products`, `/ProductGroups`, `/Warehouses`,
`/Suppliers`, `/Customers`, `/StockOnHand` (including `asAtDate`),
`/PurchaseOrders`, `/SalesOrders`, `/StockAdjustments`, `/Assemblies`,
`/BillOfMaterials`, plus updating and completing a parked assembly (`PUT /Assemblies/{guid}`, `POST /Assemblies/{guid}/Complete`).

Its data (`unleashed/mock_data.py`) is about 13 months of simulated café
history: dairy, coffee, syrup and packaging purchase orders with freight,
daily point-of-sale sales orders, wholesale and catering orders, month-end
spoilage write-offs, and house-made cold brew, sweet cream and matcha
assembled from bills of materials (with some batches wasting more than the
recipe, and open orders that are short of matcha). A small weighted-average-cost inventory engine drives it,
so the books reconcile exactly.

In mock mode the server is also reachable at `/mock-unleashed/...`, or run it
on its own with `python mock_unleashed.py` (port 8100).

## Going live

1. In `.env`, set `UNLEASHED_API_ID` and `UNLEASHED_API_KEY` (Unleashed →
   Integration → Unleashed API Access). `.env` is gitignored, so keys are
   never committed.
2. Restart, open **Settings** → **Connection**, and click **Check live data**. This works
   even while the dashboard still shows mock data. It confirms against your
   real account that:
   - historical stock (`asAtDate`) works, which opening inventory depends on;
   - received purchase orders carry a received date;
   - shipping is found in each purchase order's **cost lines** (additional
     costs), with a spot-check PO to compare against Unleashed. Lines coded
     `FREIGHT`, `SHIPPING` or `DELIVERY` also count. If the PO list leaves
     cost lines out, the dashboard fetches each PO's detail instead;
   - sales order lines carry their cost (`AverageLandedPriceAtTimeOfSale`);
   - stock adjustment lines carry quantity and value changes, broken down by
     adjustment status. Deleted and parked adjustments never moved stock and
     are left out of every report;
   - this month's COGS formula agrees with cost of sales plus write-offs;
   - bills of materials and assemblies can be read, assembly lines list their
     components, and which cost field they carry.

   It also lists the field names your account returns (names only, no
   values) so a mismatch can be fixed quickly.
3. Set `UNLEASHED_MODE=live` in `.env` and restart. The header badge changes
   to "Live Unleashed API".

On first start in live mode the dashboard copies your Unleashed data (a minute
or two; progress is shown), then pages load instantly. The sync fetches stock
snapshots four at a time and retries rate-limited responses (HTTP 429/503) with
backoff. With a local SQLite file, switching accounts (or between mock and
live) starts a fresh copy automatically, so data from different sources never
mixes. A shared database is never replaced automatically (see below).

## Sharing with others

Put the data in a hosted **PostgreSQL** database and point the app at it with
`DATABASE_URL`. Any provider works: AWS RDS (see [Deploying on AWS](#deploying-on-aws)),
Supabase, Neon, Render, Railway and others. Use the connection string they give you, e.g.
`postgresql://user:password@host:5432/dbname?sslmode=require`.

There are two ways to share. In both, **only one instance has the Unleashed API
key and syncs**; everyone else just reads.

### Option A (recommended): host the dashboard, share a link

Run one copy of the app on a hosting service next to the database. People
open a web address and sign in with their own account. Nobody else installs anything,
and the API key and database password stay on the server.

1. Create the PostgreSQL database and copy its connection string.
2. Deploy this repository as a web service. Elastic Beanstalk, Render, Railway,
   Heroku and similar read the `Procfile` (`gunicorn run:app`, configured by
   `gunicorn.conf.py`).
3. Set these environment variables on the service:

   | Variable | Value |
   |----------|-------|
   | `DATABASE_URL` | the PostgreSQL connection string |
   | `UNLEASHED_API_ID`, `UNLEASHED_API_KEY` | your Unleashed API credentials |
   | `ADMIN_EMAIL`, `ADMIN_NAME`, `ADMIN_PASSWORD` | your email, name and a temporary password: you sign in as the first admin, choose your own password, then add your team under **Settings** → **Team** |
   | `TIMEZONE` | `America/Los_Angeles` (servers run on UTC; this sets "today" and month boundaries) |

4. Open the service's address, sign in, choose your password, and wait for the
   first copy to finish. Then add your team under **Settings** → **Team**: each person gets their
   own sign-in.

Run one worker (the default in `gunicorn.conf.py`): the background sync runs
inside the web process. Several workers or servers are still safe, because a
lock in the database lets only one of them sync at a time; they would just repeat
the startup work. Health checks should use `/healthz`, which answers without
signing in.

### Option B: everyone runs the app, sharing the database

1. On **one** machine, the one that syncs, put `DATABASE_URL` and the Unleashed
   API ID and key in `.env`, then run `python run.py`. It creates the tables and
   keeps the shared copy current.
2. Everyone else clones the repository and puts **only** `DATABASE_URL` in their
   `.env` (no API key). Their app starts in **view-only** mode and reads the
   shared copy.

For view-only people, create a read-only database login rather than sharing the
main password (run once, as the database owner):

```sql
CREATE ROLE dashboard_viewer LOGIN PASSWORD 'choose-a-password';
GRANT USAGE ON SCHEMA public TO dashboard_viewer;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO dashboard_viewer;
```

Start the syncing instance at least once **before** running that `GRANT`, so the
tables exist.

### Safety rules for a shared database

- Only one instance syncs at a time, coordinated through the database. A
  crashed sync's lock expires after 15 minutes.
- An instance configured for a different Unleashed account (or mock data) will
  **not** overwrite a shared database. It shows a warning and stays read-only. To
  deliberately replace the data, start it once with `ALLOW_DATABASE_RESET=1`.
- View-only instances never write to the database and don't need the API key.
- Times are stored in UTC and shown in `TIMEZONE` (or the computer's own time zone).

## Deploying on AWS

**Click-by-click walkthrough: [docs/aws-setup.md](docs/aws-setup.md).** The
summary below covers the same ground.

The recommended setup keeps everything in your AWS account:

```
Your team ──HTTPS──► Load balancer ──► Elastic Beanstalk (Python): the app + background sync
                                              │                           │
                                              ▼                           ▼
                                  Amazon RDS for PostgreSQL     api.unleashedsoftware.com
```

The database only holds a **copy** of your Unleashed data. If it's ever lost, a
full sync rebuilds it, so RDS defaults (automated backups) are plenty.

### 1. Create the database (Amazon RDS for PostgreSQL)

1. RDS console → **Create database** → **PostgreSQL** (16, 17 or 18; tested on 16 and 18.3).
2. A small instance is plenty: `db.t4g.micro`, 20 GB storage.
3. Set a master username and password. Letting RDS manage it in Secrets
   Manager also works; see `DB_SECRET` below.
4. Under **Additional configuration**, set **Initial database name** to
   `unleashedaccess`.
5. **Public access: No.** Put it in the same VPC as the app (the default VPC is fine).
6. Note the **endpoint** (e.g. `unleashedaccess.abc123.us-west-2.rds.amazonaws.com`).

Create the database separately rather than with Elastic Beanstalk's "add
database" option; that one is deleted along with the environment. (The app
still reads that option's `RDS_*` settings if you use it.)

### 2. Create the app (Elastic Beanstalk, Python platform)

1. Make a zip of the code: `git archive -o unleashedaccess.zip HEAD`. Your
   `.env` isn't included.
2. Elastic Beanstalk console → **Create application** → web server environment,
   platform **Python 3.12** (Amazon Linux 2023), upload the zip. The `Procfile`,
   `gunicorn.conf.py` and `.ebextensions/` in the zip configure the rest,
   including the `/healthz` health check and `TIMEZONE=America/Los_Angeles`.
3. Choose a **load balanced** environment with **1 instance** (`t4g.small` or
   `t3.small`). The load balancer is what serves HTTPS.
4. Add these **environment properties**:

   | Property | Value |
   |----------|-------|
   | `DB_HOST` | the RDS endpoint |
   | `DB_NAME` | `unleashedaccess` |
   | `DB_USER`, `DB_PASSWORD` | the RDS master username and password (no URL-encoding needed) |
   | `UNLEASHED_API_ID`, `UNLEASHED_API_KEY` | your Unleashed API credentials |
   | `ADMIN_EMAIL`, `ADMIN_NAME`, `ADMIN_PASSWORD` | your email, name and a temporary password for the first admin account |
   | `SECURE_COOKIES` | `1` once HTTPS is set up (step 3) |

5. Let the app reach the database: in the RDS instance's **security group**,
   add an inbound rule for **PostgreSQL (5432)** whose source is the Elastic
   Beanstalk instances' security group.
6. The instances also need outbound internet access to reach Unleashed. That's
   automatic in the default VPC; in private subnets it needs a NAT gateway.

### 3. HTTPS

Request a certificate in **AWS Certificate Manager** for a name like
`dashboard.yourdomain.com`, add an **HTTPS (443) listener** with it to the
environment's load balancer (Configuration → Load balancer), and point that name
at the environment (Route 53 alias or CNAME). Then set `SECURE_COOKIES=1`.
Don't share the dashboard over plain HTTP: passwords would travel unencrypted.

### 4. Open it

Go to the address, sign in, and wait a minute or two for the first copy. Deploy
updates with a new zip.

### Other AWS options

- **App Runner:** works for serving pages, but App Runner limits CPU for idle
  instances, which can stall the background sync. If you use it, also run
  `python sync_once.py` on a schedule (e.g. every 15 minutes).
- **EC2 or Lightsail:** run `gunicorn run:app` behind a reverse proxy with HTTPS.

Rough monthly cost for the recommended setup (`db.t4g.micro`, one small
instance, a load balancer) is in the tens of dollars; check the AWS Pricing
Calculator for your region.

## Configuration

| Variable | Default | Purpose |
|----------|---------|---------|
| `UNLEASHED_MODE` | `live` with credentials; `viewer` with a PostgreSQL `DATABASE_URL` and no credentials; else `mock` | `live`, `viewer` (read a shared copy, no syncing) or `mock` |
| `UNLEASHED_API_ID` / `UNLEASHED_API_KEY` | — | Unleashed API credentials |
| `UNLEASHED_BASE_URL` | `https://api.unleashedsoftware.com` | API host |
| `SYNC_INTERVAL_MINUTES` | `15` | How often the local copy updates (0 = only on "Sync now") |
| `SYNC_HISTORY_MONTHS` | `13` | How far back the local copy goes |
| `SYNC_ON_STARTUP` | `background` | `background`, `blocking` (finish first sync before serving) or `off` |
| `UNLEASHED_CACHE_SECONDS` | `120` | In-memory API response cache, used by the sync and live lookups |
| `DATABASE_URL` | — | PostgreSQL connection string for a shared database |
| `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD` | port `5432` | The same as separate settings (no URL-encoding); Elastic Beanstalk's `RDS_*` names also work |
| `DB_SECRET` | — | JSON of an RDS secret from Secrets Manager (username, password, and optionally host, port, dbname) |
| `DB_SSLMODE` | `require` | SSL mode when the URL is built from the settings above |
| `DATABASE_PATH` | `unleashedaccess.db` | SQLite file used when `DATABASE_URL` isn't set |
| `ALLOW_DATABASE_RESET` | — | `1` lets this instance replace a shared database holding another account's data |
| `ADMIN_EMAIL`, `ADMIN_PASSWORD`, `ADMIN_NAME` | — | Creates the first admin account (it must choose a new password at first sign-in); turns on team accounts |
| `ADMIN_RESET` | — | `1` restores admin access for `ADMIN_EMAIL` with `ADMIN_PASSWORD` (for when you're locked out). It applies once per password, so a restart while it's still set doesn't undo the password chosen afterwards |
| `DASHBOARD_PASSWORD` | — | Simpler alternative to accounts: one shared password (ignored once accounts exist) |
| `ALLOW_NO_SIGN_IN` | — | Real Unleashed data is only shown after sign-in; `1` lifts that on a private computer |
| `SECRET_KEY` | generated and stored in the database | Signs the sign-in cookie |
| `TIMEZONE` | the computer's time zone | Business time zone for "today", month boundaries and displayed times |
| `SECURE_COOKIES` | — | `1` when served over HTTPS: the sign-in cookie is only sent over HTTPS, and `http://` visits through the load balancer are redirected to `https://` |
| `MS_TENANT_ID`, `MS_CLIENT_ID`, `MS_CLIENT_SECRET` | — | Core's app registration in Microsoft Entra (with the `Mail.Send` application permission): purchase orders are emailed through Microsoft 365 from the mailbox of the person signed in. Used in preference to the mail server |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD` | port `587` | Or the mail server purchase orders are emailed through, from `MAIL_FROM`. With neither this nor Microsoft 365, nothing is sent |
| `SMTP_SECURITY` | `starttls` | `starttls` (port 587), `ssl` (port 465) or `none` |
| `MAIL_FROM` | — | Who emails to vendors are from, e.g. `Yeems Coffee Purchasing <purchasing@yourdomain.com>` (an address the mail server lets you send as) |
| `COMPANY_NAME` | `Yeems Coffee` | The business's name on emails to vendors |
| `DAILY_EMAIL_HOUR` | `7` | The morning "needs attention" email goes after this hour, business time |
| `SQUARE_ACCESS_TOKEN` | *(none)* | A Square access token (orders, items and locations, read only): the stores' sales, for the store forecast |
| `SQUARE_ENVIRONMENT` | `production` | `production` or `sandbox` |
| `STORES_CLOSE_HOUR` | `17` | When the stores' tills close (business time): a day's Square sales count as whole 45 minutes after |
| `FORECAST_TRAIN_HOUR` | `22` | The store forecast's trained models learn the day's completed orders after this hour |
| `PUBLIC_URL` | — | Core's address, e.g. `https://dashboard.yeemscoffee.com`, for the links in emails |
| `WEB_CONCURRENCY`, `GUNICORN_THREADS` | `1`, `8` | gunicorn workers and threads (`gunicorn.conf.py`) |
| `ENV_FILE` | `.env` | Settings file to load instead of `.env` |
| `PORT` | `8000` | Web server port |

## Project structure

```
unleashedaccess/
├── app.py              # Flask app factory
├── dashboard.py        # dashboard pages, sign-in and wiring (mock, live or viewer)
├── accounts.py         # team accounts
├── access.py           # access profiles: the tabs each kind of account opens
├── production_runs.py  # operating procedures (with step pictures) and what's recorded at each step
├── maintenance.py      # the Maintenance tab: overview, tasks, locations, calendar, history
├── order_pages.py      # Making, changing, completing and receiving sales and purchase orders
├── stock_pages.py      # the Transactions tab: recent, history, adjustments, transfers, stock counts
├── wms.py              # the WMS ledger: locations, balances by status, movements, allocations, picks
├── wms_ops.py          # the WMS against Unleashed: opening balances, reconciliation, release, goods issue
├── wms_pages.py        # the WMS tab (put away, picking, move, stock, orders, outbound, locations...)
├── barcode128.py       # Code 128 barcodes as SVG, for location labels
├── stock_counts.py     # stock counts kept in Core, posted to Unleashed as an adjustment
├── store_orders.py     # store par levels and requests; store_order_pages.py: their pages
├── product_pages.py    # Products: added, copied, changed and removed in Unleashed (unleashed/product_writes.py)
├── attention.py        # what needs attention, by role: the page and the morning email
├── reorder.py          # vendor delivery schedules and the reorder plan (when and how much to order)
├── forecast.py         # what each store will order next, from its sales orders (admins only): the rules
├── forecast_ml.py      # ... and the trained models beside them, fitted across all stores (regressions; boosted trees)
├── reorder_pages.py    # their pages: reorder plan, delivery schedules, store forecast, Settings → Square
├── square.py           # the stores' sales from Square, kept by day (for the store forecast)
├── waste.py            # the waste log kept beside the adjustments it posts
├── vendor_email.py     # vendors that take purchase orders by email; the email and its PDF; sending (Microsoft 365 or SMTP)
├── simple_pdf.py       # a small PDF writer (text, lines, boxes) with nothing to install
├── maintenance_views.py # Maintenance pages: equipment, counters, files, requests, work orders
├── maintenance_store.py # maintenance locations, tasks, usage schedules, work recorded; new columns
├── maintenance_assets.py # equipment, its moves, counters and readings, files
├── maintenance_work.py # requests, work orders and their costs
├── maintenance_common.py # maintenance form parsing, codes, priorities, file types
├── run.py              # entry point (loads .env)
├── envfile.py          # minimal .env loader
├── sync_once.py        # run one sync and exit (scheduled jobs)
├── mock_unleashed.py   # run the mock Unleashed API standalone
├── Procfile            # start command for hosting services: gunicorn run:app
├── gunicorn.conf.py    # port (PORT, default 8000), workers, threads
├── .ebextensions/      # Elastic Beanstalk settings (/healthz health check, TIMEZONE)
├── .platform/          # Elastic Beanstalk nginx: uploads up to 20 MB (maintenance files)
├── schema.sql          # data copy, sync history and lock, API log, accounts, profiles, production, maintenance and stock count tables
├── unleashed/
│   ├── client.py       # Unleashed REST client: signing, paging, dates, logging
│   ├── reports.py      # report enquiries + COGS (read through a client: API or store)
│   ├── order_writes.py # sales and purchase orders written to Unleashed, each change read back
│   ├── mock_orders.py  # the mock server's order writes (as Unleashed's API reference describes)
│   ├── mock_returns.py # the mock server's credit notes and supplier returns
│   ├── stock_writes.py # stock adjustments and warehouse transfers written to Unleashed, read back
│   ├── mock_stock.py   # the mock server's adjustments and transfers (and its second warehouse)
│   ├── production.py   # production orders, BOM costing, material requirements, usage
│   ├── assembly_writes.py # create production orders in Unleashed; close them out
│   ├── db.py           # SQLite or PostgreSQL access (same SQL for both)
│   ├── store.py        # the data copy + a client that answers queries from it
│   ├── sync.py         # full/incremental sync from the API + background scheduler
│   ├── mock_server.py  # mock Unleashed API
│   ├── mock_data.py    # simulated dataset + inventory engine
│   └── charts.py       # server-side SVG charts
├── templates/dash/     # page templates
├── templates/maint/    # Maintenance page templates
├── templates/brand/    # Yeems logo and home icon (SVG, from the brand manual)
├── static/             # dash.css (the Yeems look), dash.js, favicon.svg, fonts/ (Inter, Montserrat Alternates; SIL OFL)
├── tests/test_unleashed.py
├── .claude/agents/     # Claude Code agents for this project (see below); not in the deploy zip
├── .mcp.json           # connects Claude Code to the security checks; not in the deploy zip
└── tools/              # security_mcp.py (the checks, as an MCP server), route_audit.py; not in the deploy zip
```

## Working on Core with Claude Code

The repository carries its own agents and security checks, picked up by Claude Code when it's
opened in this folder. None of it is part of the app or of the deploy zip (`.gitattributes`).

**Security checks** (`tools/security_mcp.py`, an MCP server named `core-security`). It needs
nothing installed beyond the app's own requirements; Claude Code asks to approve the server
the first time, and `/mcp` shows whether it's connected. The dependency audit and static scan
use two scanners, added with `pip install -r tools/requirements.txt`. Everything is read-only
and runs on the mock Unleashed server and a throwaway database:

| Tool | What it checks |
|---|---|
| `route_access_audit` | Every route as an anonymous visitor (all should go to sign-in) and as someone who can only report maintenance problems (should reach nothing else); whether a cross-site form post is accepted; which security headers are missing; the sign-in cookie's settings. Also `python tools/route_audit.py` |
| `scan_secrets` | Credentials in tracked files, and that `.env` isn't tracked. File and line only, never the value |
| `git_history_secrets` | `.env` or key files ever committed, and credential-looking strings in history |
| `audit_dependencies` | Known vulnerabilities in `requirements.txt` (pip-audit) |
| `static_scan` | Python static analysis (Bandit), medium severity and up |

**Agents** (`.claude/agents/`), asked for by name ("have the security-auditor review this"):

| Agent | For |
|---|---|
| `security-auditor` | A security review of the app or of a change: SQL, pages, uploads, redirects, what reaches Unleashed. Reports only |
| `access-control-reviewer` | Who can reach what: sign-in, sessions, profiles and tabs, admin-only actions, opening someone else's record by its number. Reports only |
| `secrets-and-deploy-reviewer` | `.env` and settings, cookies and HTTPS, headers, what's logged, the AWS config, dependencies. Reports only |
| `security-fixer` | Fixes one confirmed finding, with a test that fails before and passes after |
| `unleashed-integration` | The API client, sync, mock server and everything Core writes to Unleashed |
| `finance-warehouse-dev` | COGS, orders, returns, stock on hand, adjustments, transfers and counts |
| `production-dev` | Bills of materials, production orders, procedures and close-out |
| `maintenance-dev` | Locations, equipment, tasks, requests, work orders, calendar and history |
| `qa-tester` | Runs the tests and clicks through a change in a browser, desktop and phone. Changes tests only |

All of them work on mock data only: none writes to the live Unleashed account or reads `.env` aloud.
