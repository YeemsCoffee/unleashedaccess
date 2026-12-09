"""Unleashed dashboard. Pages read a local copy of Unleashed data (unleashed/store.py),
kept current by a background sync from the Unleashed API (unleashed/sync.py)."""
import csv
import datetime as dt
import hmac
import io
import json
import math
import re
import traceback
from functools import wraps

from flask import (Blueprint, Response, abort, current_app, flash, g, redirect, render_template,
                   request, session, url_for)

from access import AREA_KEYS, AREAS, UNLEASHED_AREAS
from accounts import AccountError, check_new_password, temporary_password
from production_runs import (FIELD_TYPES, MAX_FIELDS, MAX_PICTURES, MAX_STEPS, PLACEHOLDER_QUANTITY, SENT,
                             ProductionRuns, RunError,
                             check_batches, parse_batches)
from unleashed import charts
from unleashed.client import HttpTransport, UnleashedClient, UnleashedError, set_business_timezone
from unleashed.assembly_writes import CloseOutError, close_out, create_assembly, is_completed, sent_summary
from unleashed.reports import (OPEN_PO_STATUSES, PO_STATUSES, SO_STATUSES, STOCK_CUTOFFS, add_months,
                               month_end, month_start)
from unleashed.store import COGS_CHARGES, COGS_STOCK_AS_AT, COGS_STORES, COGS_WAREHOUSE

bp = Blueprint("dash", __name__)


def _ext():
    return current_app.extensions["unleashed"]


def reports():
    return _ext()["reports"]


# ---------------------------------------------------------------- filters

@bp.app_template_filter("money")
def money(v, cents=True):
    if v is None:
        return "—"
    s = f"${abs(v):,.2f}" if cents else f"${abs(v):,.0f}"
    return f"-{s}" if v < -0.005 else s


@bp.app_template_filter("qty")
def qty(v):
    """Whole numbers as is; fractions to 3 places without trailing zeros (0.126 kg, 2.75)."""
    if v is None:
        return "—"
    if abs(v) < 0.0005:
        return "0"
    return f"{v:,.0f}" if float(v).is_integer() else f"{v:,.3f}".rstrip("0").rstrip(".")


@bp.app_template_filter("plain")
def plain_number(v):
    """A number for a form field's value: no thousands separators or trailing zeros."""
    return "" if v is None else f"{v:.6f}".rstrip("0").rstrip(".")


@bp.app_template_filter("pct")
def pct(v):
    return "—" if v is None else f"{v * 100:.1f}%"


@bp.app_template_filter("d")
def fmt_date(v):
    if isinstance(v, str) and v:  # "2026-11-12", as dates are kept in JSON
        v = dt.date.fromisoformat(v)
    return f"{v:%b} {v.day}, {v:%Y}" if v else "—"


@bp.app_template_filter("month_name")
def month_name(v):
    return v.strftime("%B %Y")


def _parse_utc(timestamp):
    return dt.datetime.fromisoformat(timestamp).replace(tzinfo=dt.timezone.utc)


def ago(timestamp):
    """'4 min ago' for a UTC timestamp from the store."""
    if not timestamp:
        return "never"
    secs = (dt.datetime.now(dt.timezone.utc) - _parse_utc(timestamp)).total_seconds()
    if secs < 90:
        return "just now"
    if secs < 3600:
        return f"{int(secs // 60)} min ago"
    if secs < 86400 * 2:
        return f"{int(secs // 3600)} h ago"
    return f"{int(secs // 86400)} days ago"


@bp.app_template_filter("local")
def local_time(timestamp):
    """A UTC store timestamp shown in the business's time zone."""
    if not timestamp:
        return "—"
    tz = _ext()["display_tz"]
    t = _parse_utc(timestamp)
    return (t.astimezone(tz) if tz else t.astimezone()).strftime("%Y-%m-%d %H:%M")


def _sync_status():
    """(last run, last successful run), read once per request."""
    if "sync_status" not in g:
        store = _ext()["store"]
        last = store.last_run()
        ok = last if last and last["status"] == "ok" else store.last_success()
        g.sync_status = (last, ok)
    return g.sync_status


def _sync_running():
    ext = _ext()
    return bool(ext["syncer"] and ext["syncer"].running) or ext["store"].sync_in_progress()


@bp.app_context_processor
def _ctx():
    ext = _ext()
    last, ok = _sync_status()
    mode = current_app.config["AUTH_MODE"]
    user = current_user()
    shows_unleashed = bool(user_areas() & set(UNLEASHED_AREAS))
    return {"unleashed_mode": ext["mode"], "money_short": charts.money_short,
            "sync_last": last, "sync_ok": ok, "ago": ago, "shows_unleashed": shows_unleashed,
            "can_sync": ext["syncer"] is not None and shows_unleashed,
            "source_error": ext["source_error"] if shows_unleashed else None,
            "login_enabled": mode != "open", "auth_mode": mode,
            "signed_in": user is not None if mode == "accounts" else bool(session.get("signed_in")),
            "current_user": user, "is_admin": is_admin(), **_nav()}


# The tabs, each an area an account's profile may open (access.py), and the pages under
# each. A tab with several pages opens the first and lists them in a second row while one
# is open. Settings is only shown to admins.
_TABS = [
    ("finance", [("dash.overview", "Overview"), ("dash.cogs_page", "COGS")]),
    ("warehouse", [("dash.stock_on_hand", "Stock on hand"), ("dash.products", "Products"),
                   ("dash.purchases", "Purchases"), ("dash.sales", "Sales"),
                   ("dash.store_orders", "Store orders", "store_orders"),
                   ("dash.transactions", "Transactions"), ("dash.batches", "Batches"),
                   ("dash.waste", "Waste", "waste")]),
    ("production", [("dash.production", "Overview"), ("dash.production_plan", "Plan"),
                    ("dash.production_orders", "Production orders"),
                    ("dash.production_requirements", "Material requirements"),
                    ("dash.production_boms", "Bills of materials"),
                    ("dash.production_usage", "Component usage")]),
    # A page can need a narrower area than its tab: requests are open to people who only
    # report problems.
    # The WMS: floor work (put away, pick, move, look up) is open to the narrower area.
    ("wms", [("dash.wms", "Overview", "wms_floor"), ("dash.wms_putaway", "Put away", "wms_floor"),
             ("dash.wms_picks", "Picking", "wms_floor"), ("dash.wms_move", "Move", "wms_floor"),
             ("dash.wms_stock", "Stock by location", "wms_floor"), ("dash.wms_orders", "Orders"),
             ("dash.wms_outbound", "Outbound"), ("dash.wms_locations", "Locations"),
             ("dash.wms_exceptions", "Exceptions"), ("dash.wms_transactions", "History")]),
    ("maintenance", [("maint.overview", "Overview"), ("maint.requests", "Requests", "maint_requests"),
                     ("maint.orders", "Work orders"), ("maint.tasks", "Tasks"),
                     ("maint.equipment_list", "Equipment"), ("maint.locations", "Locations"),
                     ("maint.calendar", "Calendar"), ("maint.history", "History")]),
]
_AREA_LABELS = dict(AREAS)
_SETTINGS_TAB = ("Settings", [("dash.connection", "Connection"), ("dash.team", "Team"),
                              ("dash.profiles", "Access profiles"), ("dash.cogs_setup", "COGS"),
                              ("dash.square_setup", "Square"),
                              ("dash.api_log", "API log")])
# Pages (and form posts) that belong to another page's tab.
_PAGE_OF = {"dash.stock_valuation": "dash.stock_on_hand",
            # Transactions: the history, stock movement, adjustments, transfers and stock counts
            **{f"dash.{p}": "dash.transactions" for p in (
                "transactions_history", "stock_movement", "adjustments", "adjustment_new", "adjustment_detail",
                "transfers", "transfer_new", "transfer_detail", "transfer_edit", "transfer_complete",
                "transfer_delete", "stock_counts", "stock_count_new", "stock_count", "stock_count_post",
                "stock_count_cancel")}, "dash.purchase_detail": "dash.purchases", "dash.sales_detail": "dash.sales",
            "dash.production_order": "dash.production_orders",
            "dash.production_close": "dash.production_orders",
            "dash.production_new": "dash.production_orders",
            "dash.production_step": "dash.production_orders",
            "dash.production_bom": "dash.production_boms",
            "dash.production_procedure": "dash.production_boms",
            "dash.production_picture": "dash.production_orders",
            "dash.production_check": "dash.production_orders",
            "dash.cogs_unaccounted": "dash.cogs_page",
            "dash.sales_order_new": "dash.sales", "dash.sales_order_edit": "dash.sales",
            "dash.sales_order_complete": "dash.sales", "dash.sales_order_delete": "dash.sales",
            "dash.sales_order_batches": "dash.sales", "dash.sales_order_slip": "dash.sales",
            **{f"dash.{p}": "dash.products" for p in ("product_new", "product_edit", "product_remove", "product_restore")},
            "dash.purchase_order_new": "dash.purchases", "dash.purchase_order_edit": "dash.purchases",
            "dash.purchase_order_receive": "dash.purchases", "dash.purchase_order_complete": "dash.purchases",
            "dash.purchase_order_delete": "dash.purchases", "dash.purchase_order_email": "dash.purchases",
            "dash.purchase_vendors": "dash.purchases", "dash.purchase_vendors_test": "dash.purchases",
            "dash.purchase_order_pdf": "dash.purchases", "dash.purchase_prices": "dash.purchases",
            "dash.reorder_plan": "dash.purchases", "dash.vendor_schedules": "dash.purchases",
            "dash.vendor_schedule": "dash.purchases",
            # Admins only (the page checks), under Store orders.
            "dash.store_forecast": "dash.store_orders", "dash.store_forecast_like": "dash.store_orders",
            "dash.store_forecast_train": "dash.store_orders",
            **{f"dash.{p}": "dash.store_orders" for p in ("store_order_new", "store_order", "store_order_make",
                                                          "store_order_cancel", "store_pars")},
            "dash.credit_notes": "dash.sales", "dash.credit_detail": "dash.sales", "dash.sales_order_credit": "dash.sales",
            "dash.credit_complete": "dash.sales", "dash.credit_delete": "dash.sales",
            "dash.supplier_returns": "dash.purchases", "dash.supplier_return_detail": "dash.purchases",
            "dash.purchase_order_return": "dash.purchases", "dash.supplier_return_complete": "dash.purchases",
            "dash.supplier_return_delete": "dash.purchases",
            "dash.team_add": "dash.team", "dash.team_update": "dash.team",
            "dash.profiles_save": "dash.profiles", "dash.profiles_delete": "dash.profiles",
            # WMS: floor pages under the floor pages, the rest under Orders, Locations, History.
            "dash.wms_putaway_task": "dash.wms_putaway", "dash.wms_pick_list": "dash.wms_picks",
            "dash.wms_pick_line": "dash.wms_picks", "dash.wms_location": "dash.wms_stock",
            "dash.wms_start": "dash.wms_orders", "dash.wms_reconcile": "dash.wms_orders",
            "dash.wms_release": "dash.wms_orders", "dash.wms_order": "dash.wms_orders",
            "dash.wms_order_cancel": "dash.wms_orders", "dash.wms_unpick": "dash.wms_orders",
            "dash.wms_allocation_change": "dash.wms_orders", "dash.wms_pick_new": "dash.wms_orders",
            "dash.wms_issue": "dash.wms_outbound", "dash.wms_hold": "dash.wms_orders",
            "dash.wms_location_new": "dash.wms_locations", "dash.wms_location_edit": "dash.wms_locations",
            "dash.wms_labels": "dash.wms_locations", "dash.wms_exception_resolve": "dash.wms_exceptions",
            "dash.wms_trace": "dash.wms_transactions",
            "maint.task": "maint.tasks", "maint.task_new": "maint.tasks", "maint.task_edit": "maint.tasks",
            "maint.task_complete": "maint.tasks", "maint.task_state": "maint.tasks", "maint.tasks_state": "maint.tasks",
            "maint.task_copy": "maint.tasks", "maint.task_delete": "maint.tasks",
            "maint.task_reschedule": "maint.calendar",
            "maint.attachment_add": "maint.tasks", "maint.attachment": "maint.tasks",
            "maint.attachment_delete": "maint.tasks",
            "maint.location_save": "maint.locations", "maint.location_delete": "maint.locations",
            "maint.location": "maint.locations", "maint.location_copy": "maint.locations",
            "maint.workload": "maint.overview",
            "maint.equipment": "maint.equipment_list", "maint.equipment_new": "maint.equipment_list",
            "maint.equipment_edit": "maint.equipment_list", "maint.equipment_move": "maint.equipment_list",
            "maint.equipment_delete": "maint.equipment_list", "maint.counter_add": "maint.equipment_list",
            "maint.reading_add": "maint.equipment_list", "maint.counter_delete": "maint.equipment_list",
            "maint.tasklists": "maint.tasks",
            # Requesters add photos to their requests and see them; the pages check other files.
            "maint.request": "maint.requests", "maint.request_new": "maint.requests",
            "maint.file_add": "maint.requests", "maint.file": "maint.requests", "maint.file_delete": "maint.requests",
            "maint.request_close": "maint.orders",
            "maint.order": "maint.orders", "maint.order_new": "maint.orders", "maint.order_edit": "maint.orders",
            "maint.order_status": "maint.orders", "maint.order_cost_add": "maint.orders",
            "maint.order_cost_delete": "maint.orders"}
_AREA_OF_PAGE = {page[0]: (page[2] if len(page) > 2 else area) for area, pages in _TABS for page in pages}
# Pages anyone signed in can open; Settings pages check for admins themselves.
_GENERAL_ENDPOINTS = {"dash.login", "dash.logout", "dash.healthz", "dash.account", "dash.sync_now",
                      "dash.no_access", "dash.attention", "dash.attention_email", "dash.account_prefs"}


def area_of(endpoint):
    """The tab (area) a page belongs to, or None for general and Settings pages."""
    return _AREA_OF_PAGE.get(_PAGE_OF.get(endpoint, endpoint))


def user_areas():
    """The tabs the signed-in person opens. Without team accounts, everyone opens all."""
    if current_app.config["AUTH_MODE"] != "accounts":
        return set(AREA_KEYS)
    if "user_areas" not in g:
        user = current_user()
        g.user_areas = current_app.extensions["profiles"].areas_of(user) if user else set()
    return g.user_areas


def _visible_tabs():
    """[(label, [(endpoint, name)])]: the tabs, and pages in each, the signed-in person opens."""
    areas = user_areas()
    tabs = []
    for area, pages in _TABS:
        shown = [(p[0], p[1]) for p in pages if (p[2] if len(p) > 2 else area) in areas]
        if shown:
            tabs.append((_AREA_LABELS[area], shown))
    return tabs


def _first_page():
    """The first page the signed-in person can open, or None."""
    return next((url_for(pages[0][0]) for _, pages in _visible_tabs()), None)


def _nav():
    """The header's tabs, and the open tab's pages when it has several."""
    page = _PAGE_OF.get(request.endpoint, request.endpoint)
    tabs = _visible_tabs()
    if is_admin():
        accounts = current_app.config["AUTH_MODE"] == "accounts"
        label, pages = _SETTINGS_TAB
        tabs.append((label, [p for p in pages if accounts or p[0] not in ("dash.team", "dash.profiles")]))
    nav, subnav = [], None
    for label, pages in tabs:
        active = any(ep == page for ep, _ in pages)
        nav.append({"label": label, "url": url_for(pages[0][0]), "active": active,
                    "settings": label == _SETTINGS_TAB[0]})
        if active and len(pages) > 1:
            subnav = {"label": label, "pages": [
                {"label": name, "url": url_for(ep), "active": ep == page} for ep, name in pages]}
    return {"nav": nav, "subnav": subnav}


# Pages that work before the first sync has finished.
_OPEN_ENDPOINTS = {"dash.connection", "dash.api_log", "dash.sync_now", "dash.login",
                   "dash.logout", "dash.healthz", "dash.account", "dash.team",
                   "dash.team_add", "dash.team_update", "dash.profiles", "dash.profiles_save",
                   "dash.profiles_delete", "dash.no_access"}
# Pages that work without signing in.
_PUBLIC_ENDPOINTS = {"dash.login", "dash.logout", "dash.healthz"}


def current_user():
    """The signed-in team member (accounts mode), checked against the database once per request.

    A deactivated account, or a password changed or reset since this sign-in,
    ends the session.
    """
    if current_app.config["AUTH_MODE"] != "accounts":
        return None
    if "current_user" not in g:
        user = None
        user_id = session.get("user_id")
        if user_id is not None:
            user = current_app.extensions["users"].get(user_id)
            if not user or not user["active"] or user["session_version"] != session.get("v"):
                user = None
        g.current_user = user
    return g.current_user


def is_admin():
    """Admins manage the team and the Unleashed connection. Without accounts, everyone can."""
    if current_app.config["AUTH_MODE"] != "accounts":
        return True
    user = current_user()
    return bool(user and user["role"] == "admin")


def admin_only(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not is_admin():
            return render_template("dash/error.html", heading="Admins only",
                                   error="Only admins can open Settings or make these changes. "
                                   "Ask an admin on your team if you need something.", status=403), 403
        return view(*args, **kwargs)
    return wrapper


def _safe_next(target, default=None):
    """`target` when it's a path on this site, else the overview (or `default`). A backslash or a
    control character is refused: browsers and the redirect drop or turn them, which can make
    "/\t/other.site" leave this site."""
    if target and target.startswith("/") and not target.startswith("//") \
            and not any(c == "\\" or ord(c) < 32 or ord(c) == 127 for c in target):
        return target
    return default or url_for("dash.overview")


def _back(default):
    """The page the person came from, when it's on this site (the Referer's path); else `default`."""
    from urllib.parse import urlsplit
    came = urlsplit(request.referrer or "")
    if came.netloc.lower() != (request.host or "").lower():
        return default
    return _safe_next(came.path + (f"?{came.query}" if came.query else ""), default)


def _client_address():
    """Where a request comes from, for counting wrong sign-ins. Behind the load balancer (served
    over HTTPS: SECURE_COOKIES) that's the last address in X-Forwarded-For, which the balancer
    adds itself; otherwise the connection's own address, as the header could say anything."""
    forwarded = request.headers.get("X-Forwarded-For", "")
    if current_app.config.get("SESSION_COOKIE_SECURE") and forwarded:
        return forwarded.split(",")[-1].strip()
    return request.remote_addr or ""


@bp.before_request
def _require_sign_in_for_real_data():
    cfg = current_app.config
    if cfg["AUTH_MODE"] == "open" and _ext()["mode"] in ("live", "viewer") \
            and not cfg["ALLOW_NO_SIGN_IN"] and request.endpoint != "dash.healthz":
        return render_template("dash/sign_in_required.html"), 403
    return None


@bp.before_request
def _require_login():
    mode = current_app.config["AUTH_MODE"]
    if mode == "open" or request.endpoint in _PUBLIC_ENDPOINTS:
        return None
    if mode == "password":
        if not session.get("signed_in"):
            return redirect(url_for("dash.login", next=request.full_path))
        return None
    user = current_user()
    if user is None:
        session.clear()
        return redirect(url_for("dash.login", next=request.full_path))
    if user["must_change_password"] and request.endpoint != "dash.account":
        return redirect(url_for("dash.account"))
    return None


def require_access():
    """A page in a tab the signed-in person's profile doesn't open isn't shown. The home
    page sends them to the first tab they do open."""
    area = area_of(request.endpoint)
    if area is None or area in user_areas():
        return None
    home_of = {pages[0][0]: tab for tab, pages in _TABS}
    if request.endpoint in home_of:
        # A tab's first page, when they open other pages in the tab (Maintenance requests only).
        label = _AREA_LABELS[home_of[request.endpoint]]
        pages = next((pages for name, pages in _visible_tabs() if name == label), None)
        if pages:
            return redirect(url_for(pages[0][0]))
    if request.endpoint == "dash.overview":
        return redirect(_first_page() or url_for("dash.no_access"))
    return render_template("dash/error.html", heading=f"No access to {_AREA_LABELS[area]}",
                           error=f"Your account doesn't open {_AREA_LABELS[area]}. Ask an admin if you "
                           "need it.", status=403), 403


bp.before_request(require_access)


@bp.before_request
def _require_synced_data():
    if request.endpoint in _OPEN_ENDPOINTS:
        return None
    last, ok = _sync_status()
    if ok is None:
        return render_template("dash/first_sync.html", run=last, running=_sync_running())
    return None


@bp.get("/healthz")
def healthz():
    """For load balancer / container health checks: the web process is up.

    Deliberately doesn't touch Unleashed or the database, so an outage there
    doesn't make AWS replace healthy servers in a loop.
    """
    return {"status": "ok"}


@bp.route("/login", methods=["GET", "POST"])
def login():
    mode = current_app.config["AUTH_MODE"]
    if mode == "open":
        return redirect(url_for("dash.overview"))
    error, email = None, ""
    if request.method == "POST":
        if mode == "accounts":
            email = request.form.get("email", "")
            user, error = current_app.extensions["users"].authenticate(
                email, request.form.get("password", ""), client=_client_address())
            if user:
                session.clear()
                session.permanent = True
                session["user_id"], session["v"] = user["id"], user["session_version"]
                if user["must_change_password"]:
                    return redirect(url_for("dash.account"))
                return redirect(_safe_next(request.args.get("next")))
        else:
            given = request.form.get("password", "").encode()
            if hmac.compare_digest(given, current_app.config["DASHBOARD_PASSWORD"].encode()):
                session.clear()
                session.permanent = True
                session["signed_in"] = True
                return redirect(_safe_next(request.args.get("next")))
            error = "That password isn't right."
    return render_template("dash/login.html", error=error, email=email)


@bp.post("/logout")
def logout():
    # Signing out ends the person's sessions everywhere, so a copied cookie stops working too.
    if current_app.config["AUTH_MODE"] == "accounts" and session.get("user_id"):
        current_app.extensions["users"].sign_out_everywhere(session["user_id"])
    session.clear()
    return redirect(url_for("dash.login"))


@bp.route("/account", methods=["GET", "POST"])
def account():
    if current_app.config["AUTH_MODE"] != "accounts":
        return redirect(url_for("dash.overview"))
    users = current_app.extensions["users"]
    user = current_user()
    error = None
    if request.method == "POST":
        from werkzeug.security import check_password_hash
        new, confirm = request.form.get("new_password", ""), request.form.get("confirm_password", "")
        try:
            if not check_password_hash(user["password_hash"], request.form.get("current_password", "")):
                raise AccountError("Your current password isn't right.")
            if new == request.form.get("current_password", ""):
                raise AccountError("Choose a password different from the current one.")
            check_new_password(new, confirm)
            updated = users.set_password(user["id"], new)
            session["v"] = updated["session_version"]  # stay signed in here, out everywhere else
            g.pop("current_user", None)
            return redirect(url_for("dash.overview"))
        except AccountError as e:
            error = str(e)
    import attention
    return render_template("dash/account.html", user=user, error=error,
                           daily_email=attention.wants_email(current_app.extensions["db"], user["id"]),
                           can_email=_can_email())


def _can_email():
    from vendor_email import can_send
    return can_send(current_app.config)


@bp.post("/account/prefs")
def account_prefs():
    import attention
    user = current_user()
    if current_app.config["AUTH_MODE"] != "accounts" or user is None:
        return redirect(url_for("dash.overview"))
    on = bool(request.form.get("daily_email"))
    attention.set_wants_email(current_app.extensions["db"], user["id"], on)
    flash("You'll get what needs attention by email each morning." if on else "No more morning emails.", "ok")
    return redirect(url_for("dash.account"))


@bp.get("/attention", endpoint="attention")
def attention_page():
    """What needs attention today, in the tabs the person opens."""
    import attention
    areas = user_areas()
    user = current_user()
    sections = attention.gather(current_app._get_current_object(), areas, _ext()["today_fn"](), user)
    return render_template("dash/attention.html", sections=sections, user=user, can_email=_can_email(),
                           daily_email=bool(user) and attention.wants_email(current_app.extensions["db"], user["id"]))


@bp.post("/attention/email")
def attention_email():
    """Send the person today's email now (to check it)."""
    import attention
    from vendor_email import MailError
    user = current_user()
    if user is None:
        flash("Sign in with your own account to get it by email.", "warn")
        return redirect(url_for("dash.attention"))
    try:
        attention.send_daily(current_app._get_current_object(), force_user=user)
    except MailError as e:
        flash(str(e), "warn")
    else:
        flash(f"Sent it to {user['email']}.", "ok")
    return redirect(url_for("dash.attention"))


@bp.get("/no-access")
def no_access():
    first = _first_page()
    if first:
        return redirect(first)
    return render_template("dash/error.html", heading="No tabs yet",
                           error="Your account doesn't open any tabs yet. Ask an admin to give you an "
                           "access profile.", status=403), 403


def _team_page(**context):
    profiles = current_app.extensions["profiles"]
    return render_template("dash/team.html", accounts=True, members=current_app.extensions["users"].all(),
                           profiles=profiles.all(), profile_of=profiles.of_users(),
                           area_labels=_AREA_LABELS, **context)


def _access_choice(form):
    """("admin", None) or ("member", profile id) from the Team page's Access choice."""
    choice = form.get("access", "")
    if choice == "admin":
        return "admin", None
    try:
        profile_id = int(choice)
    except ValueError:
        raise AccountError("Choose what they can open: an access profile, or Admin.") from None
    if current_app.extensions["profiles"].get(profile_id) is None:
        raise AccountError("That access profile doesn't exist any more.")
    return "member", profile_id


@bp.get("/team")
@admin_only
def team():
    if current_app.config["AUTH_MODE"] != "accounts":
        return render_template("dash/team.html", accounts=False)
    return _team_page()


@bp.post("/team/add")
@admin_only
def team_add():
    users = current_app.extensions["users"]
    form = request.form
    password = temporary_password()
    try:
        role, profile_id = _access_choice(form)
        added = users.create(form.get("email"), form.get("name"), password, role=role, must_change=True)
        if profile_id is not None:
            current_app.extensions["profiles"].assign(added["id"], profile_id)
        notice = {"ok": True, "person": added, "password": password,
                  "message": f"Added {added['name']}."}
    except AccountError as e:
        notice = {"ok": False, "message": str(e)}
    return _team_page(notice=notice, form=form if not notice["ok"] else None)


@bp.post("/team/<int:user_id>")
@admin_only
def team_update(user_id):
    users = current_app.extensions["users"]
    person = users.get(user_id)
    if person is None:
        abort(404)
    action, me = request.form.get("action"), current_user()
    notice = {"ok": True}
    try:
        if action == "reset":
            notice.update(person=person, password=users.reset_password(user_id),
                          message=f"New temporary password for {person['name']}. Their other "
                                  "sessions are signed out.")
        elif action in ("deactivate", "activate"):
            if action == "deactivate" and me and me["id"] == user_id:
                raise AccountError("You can't deactivate your own account.")
            users.set_active(user_id, action == "activate")
            notice["message"] = f"{person['name']} is now {'active' if action == 'activate' else 'deactivated and signed out'}."
        elif action == "access":
            role, profile_id = _access_choice(request.form)
            if me and me["id"] == user_id and role != "admin":
                raise AccountError("Ask another admin to change your own access.")
            users.set_role(user_id, role)
            if profile_id is not None:
                current_app.extensions["profiles"].assign(user_id, profile_id)
            name = "Admin" if role == "admin" else current_app.extensions["profiles"].get(profile_id)["name"]
            notice["message"] = f"{person['name']} now has {name} access."
        else:
            abort(400)
    except AccountError as e:
        notice = {"ok": False, "message": str(e)}
    return _team_page(notice=notice)


@bp.get("/settings/profiles")
@admin_only
def profiles():
    if current_app.config["AUTH_MODE"] != "accounts":
        return redirect(url_for("dash.team"))
    return _profiles_page()


def _profiles_page(notice=None, form=None):
    return render_template("dash/profiles.html", profiles=current_app.extensions["profiles"].all(),
                           areas=AREAS, notice=notice, form=form)


@bp.post("/settings/profiles")
@admin_only
def profiles_save():
    form = request.form
    profile_id = form.get("id", type=int)
    try:
        current_app.extensions["profiles"].save(profile_id, form.get("name"), form.getlist("areas"))
        flash(f"Saved {' '.join(form.get('name', '').split())}.", "ok")
    except AccountError as e:
        return _profiles_page(notice={"ok": False, "message": str(e)}, form=form if profile_id is None else None)
    return redirect(url_for("dash.profiles"))


@bp.post("/settings/profiles/<int:profile_id>/delete")
@admin_only
def profiles_delete(profile_id):
    try:
        current_app.extensions["profiles"].delete(profile_id)
        flash("Deleted the profile.", "ok")
    except AccountError as e:
        flash(str(e), "warn")
    return redirect(url_for("dash.profiles"))


@bp.errorhandler(UnleashedError)
def _api_error(e):
    return render_template("dash/error.html", error=str(e), status=e.status_code), 502


@bp.app_errorhandler(404)
def _not_found(e):
    if request.path.startswith("/static/"):
        return e
    return render_template("dash/error.html", heading="Page not found",
                           error="There's nothing here. It may have been deleted, in Unleashed or in Core, "
                                 "or the link is out of date."), 404


# ---------------------------------------------------------------- helpers

def _date_arg(name, default):
    v = request.args.get(name)
    try:
        return dt.date.fromisoformat(v) if v else default
    except ValueError:
        return default


def _month_arg(default):
    v = request.args.get("month")
    try:
        return dt.date.fromisoformat(v + "-01") if v else default
    except ValueError:
        return default


def _range_args():
    today = reports().today
    return _date_arg("start", month_start(today)), _date_arg("end", today)


def _wants_csv():
    return request.args.get("format") == "csv"


def _round(v, places=2):
    return "" if v is None else round(v, places)


def _csv_cell(value):
    """A cell as a spreadsheet should take it: text that starts like a formula (= + - @, a tab or
    a return) gets an apostrophe in front, so it's shown, not run. Numbers are left alone."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        try:
            float(value.replace(",", ""))
        except ValueError:
            return "'" + value
    return value


def _csv(filename, columns, rows):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([c[0] for c in columns])
    for r in rows:
        w.writerow([_csv_cell(c[1](r) if callable(c[1]) else r.get(c[1])) for c in columns])
    filename = re.sub(r"[^A-Za-z0-9._-]", "-", str(filename))[:120] or "export"
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{filename}.csv"'})


def _csv_url():
    args = request.args.to_dict()
    args["format"] = "csv"
    return url_for(request.endpoint, **request.view_args, **args)


def _cogs_chart(daily, month):
    pts = [(f'{r["date"]:%b} {r["date"].day}', r["cogs_to_date"],
            f'{r["date"]:%a %b} {r["date"].day} · COGS to date {money(r["cogs_to_date"])} '
            f'(day {money(r["cogs_day"])})') for r in daily]
    return charts.line_chart(pts, f"Cumulative COGS, {month_name(month)}")


# ---------------------------------------------------------------- pages

@bp.get("/")
def overview():
    r = reports()
    today = r.today
    cogs = r.cogs(today, daily=True)
    last = r.cogs(add_months(month_start(today), -1),
                  through=add_months(month_start(today), -1).replace(
                      day=min(today.day, month_end(add_months(month_start(today), -1)).day)))
    sales = r.sales_enquiry(month_start(today), today, status="Completed")
    open_pos = r.purchase_orders(today - dt.timedelta(days=60), today + dt.timedelta(days=30),
                                 status=",".join(OPEN_PO_STATUSES))
    recent = r.transactions(today - dt.timedelta(days=2), today)[-12:][::-1]
    return render_template(
        "dash/overview.html", cogs=cogs, last=last, sales=sales, open_pos=open_pos,
        open_po_value=sum(o["total"] for o in open_pos), recent=recent,
        chart=_cogs_chart(cogs["daily"], cogs["month"]), today=today,
        gross_margin=(sales["revenue"] - cogs["cogs"]) if sales["revenue"] else None,
    )


@bp.get("/cogs")
def cogs_page():
    r = reports()
    month = _month_arg(month_start(r.today))
    if month > r.today:
        month = month_start(r.today)
    settings = r.cogs_settings()
    view = settings["warehouses"]
    c = r.cogs(month, daily=not (_wants_csv() and request.args.get("by") in ("store", "sent", "unexplained")),
               warehouses=view)
    split = r.cogs_by_store(c)
    # The store picker: the stores Settings → COGS names, or every customer until it names some.
    customers = {x.get("CustomerCode"): x.get("CustomerName") or x.get("CustomerCode") for x in r.customers()}
    store_options = [(code, customers.get(code, code)) for code in settings["stores"]] or \
        sorted(customers.items(), key=lambda x: (x[1] or "").lower())
    store = request.args.get("store") if request.args.get("store") in dict(store_options) else None
    sent = r.sent_to(c, store) if store else None
    if _wants_csv():
        if request.args.get("by") == "unexplained":  # moved to its own page
            return redirect(url_for("dash.cogs_unaccounted", month=f"{month:%Y-%m}", format="csv"))
        if request.args.get("by") == "sent" and sent:
            return _csv(f"sent-to-{store}-{month:%Y-%m}", [
                ("Product Code", "product_code"), ("Description", "description"),
                ("Qty", lambda x: round(x["qty"], 4)), ("Cost", lambda x: round(x["cost"], 2)),
            ], sent["products"])
        if request.args.get("by") == "store":
            rest = [{"name": "Other customers", "code": "", "orders": split["other_orders"],
                     "cost": split["other_customers"], "share": split["other_share"]},
                    {"name": "Stock written off", "code": "", "orders": "", "cost": split["written_off"],
                     "share": split["written_off_share"]},
                    {"name": "Not on an order or write-off", "code": "", "orders": "", "cost": split["rest"],
                     "share": split["rest_share"]},
                    {"name": "COGS", "code": "", "orders": "", "cost": split["cogs"], "share": 1 if split["cogs"] > 0 else None}]
            return _csv(f"cogs-by-store-{month:%Y-%m}", [
                ("Store", "name"), ("Customer code", "code"), ("Orders", "orders"),
                ("Cost of what was sent", lambda x: round(x["cost"], 2)),
                ("Share of COGS", lambda x: "" if x["share"] is None else round(x["share"], 4)),
            ], split["stores"] + rest)
        return _csv(f"cogs-{month:%Y-%m}", [
            ("Date", lambda x: x["date"].isoformat()),
            ("Purchases to date", lambda x: round(x["purchases_to_date"], 2)),
            ("Inventory value", lambda x: round(x["inventory"], 2)),
            ("COGS for day", lambda x: round(x["cogs_day"], 2)),
            ("COGS to date", lambda x: round(x["cogs_to_date"], 2)),
        ], c.get("daily", []))
    history = r.cogs_history(12, by_store=bool(settings["stores"]), warehouses=view)
    bars = [(h["month"].strftime("%b"), h["cogs"],
             f'{month_name(h["month"])} · COGS {money(h["cogs"])}'
             + (" (month to date)" if h["is_current"] else "")) for h in history]
    names = {w.get("WarehouseCode"): w.get("WarehouseName") or w.get("WarehouseCode") for w in r.warehouses()}
    return render_template(
        "dash/cogs.html", c=c, recon=r.cogs_reconciliation(month, warehouses=view), history=history, split=split,
        waste=current_app.extensions["waste"].summary(c["month"], c["through"]) if c["through"] >= c["month"] else None,
        settings=settings, names=names, store_options=store_options, store=store, sent=sent,
        store_name=dict(store_options).get(store),
        warehouse_name=r.warehouse_names(c["warehouses"]) if c["warehouses"] else None,
        pending_name=r.warehouse_names(settings["pending"]) if settings["pending"] else None,
        chart=_cogs_chart(c.get("daily", []), month),
        history_chart=charts.bar_chart(bars, "COGS by month, last 12 months"),
        month=month, csv_url=_csv_url(),
    )


@bp.get("/cogs/not-on-an-order")
def cogs_unaccounted():
    """What's in COGS that no completed sales order or write-off explains, for a month: what
    Core found that puts value there, each product's gap, and the purchases counted."""
    r = reports()
    month = _month_arg(month_start(r.today))
    if month > r.today:
        month = month_start(r.today)
    settings = r.cogs_settings()
    view = settings["warehouses"]
    c = r.cogs(month, warehouses=view)
    if _wants_csv() and request.args.get("by") == "daily":
        daily = r.daily_unexplained(c) or {"days": []}
        return _csv(f"cogs-not-explained-by-day-{month:%Y-%m}", [
            ("Date", lambda x: x["date"].isoformat()), ("Stock at end of day", lambda x: round(x["stock"], 2)),
            ("Change", lambda x: round(x["change"], 2)), ("Documents explain", lambda x: round(x["explained"], 2)),
            ("Not explained", lambda x: round(x["value"], 2)), ("Month to date", lambda x: round(x["running"], 2)),
            ("Products", lambda x: "; ".join(f"{p['product_code']} {p['value']:.2f}" for p in x["products"])),
        ], daily["days"])
    why = r.unexplained(c)
    if _wants_csv():
        return _csv(f"cogs-not-on-an-order-{month:%Y-%m}", [
            ("Product Code", "product_code"), ("Description", "description"),
            ("Opening", lambda x: round(x["opening"], 2)), ("Received", lambda x: round(x["received"], 2)),
            ("Production", lambda x: round(x["production"], 2)), ("Sent or sold", lambda x: round(x["sold"], 2)),
            ("Written off", lambda x: round(x["written_off"], 2)), ("Should be", lambda x: round(x["expected"], 2)),
            ("Is", lambda x: round(x["closing"], 2)), ("Difference", lambda x: round(x["gap"], 2)),
        ], why["products"])
    names = {w.get("WarehouseCode"): w.get("WarehouseName") or w.get("WarehouseCode") for w in r.warehouses()}
    return render_template(
        "dash/cogs_unaccounted.html", c=c, split=r.cogs_by_store(c), why=why, timing=r.stock_timing(view),
        daily=r.daily_unexplained(c),
        cutoffs=STOCK_CUTOFFS, settings=settings, names=names, month=month,
        warehouse_name=r.warehouse_names(c["warehouses"]) if c["warehouses"] else None)


@bp.route("/settings/cogs", methods=["GET", "POST"])
@admin_only
def cogs_setup():
    """For everyone's COGS: the locations (warehouses) whose stock on hand is inventory, and
    the customers that are stores."""
    r = reports()
    store = _ext()["store"]
    warehouses, customers = r.warehouses(), r.customers()
    if request.method == "POST":
        codes = {w.get("WarehouseCode") for w in warehouses}
        locations = [w for w in dict.fromkeys(request.form.getlist("location")) if w in codes]
        known = {c.get("CustomerCode") for c in customers}
        stores = [code for code in dict.fromkeys(request.form.getlist("store")) if code in known]
        store.set_state(COGS_WAREHOUSE, json.dumps(locations) if locations else "")
        store.set_state(COGS_STORES, json.dumps(stores))
        if request.form.get("stock_as_at") in STOCK_CUTOFFS:
            store.set_state(COGS_STOCK_AS_AT, request.form["stock_as_at"])
        elif request.form.get("stock_as_at") == "auto":
            store.set_state(COGS_STOCK_AS_AT, "")
        if request.form.get("charges_shown"):
            product_codes = {p.get("ProductCode") for p in r.products()}
            store.set_state(COGS_CHARGES, json.dumps([c for c in dict.fromkeys(request.form.getlist("charge"))
                                                      if c in product_codes]))
        _ext()["store_client"].clear_cache()
        flash(f"Saved. COGS counts stock in {r.warehouse_names(locations) if locations else 'every warehouse'}, "
              f"with {len(stores)} store{'s' if len(stores) != 1 else ''}.", "ok")
        pending = r.cogs_settings()["pending"]
        if pending:
            syncing = _ext()["syncer"] is not None
            flash(f"COGS switches to those locations once their stock history has downloaded"
                  f"{', with the sync starting now' if syncing else ' with the next sync'}. Until then it counts "
                  "every warehouse.", "ok")
            _sync_soon()
        return redirect(url_for("dash.cogs_setup"))
    settings = r.cogs_settings()
    chosen = settings["pending"] or settings["warehouses"] or []
    return render_template(
        "dash/cogs_setup.html", settings=settings, chosen=chosen, warehouses=warehouses,
        timing=r.stock_timing(settings["warehouses"]), cutoffs=STOCK_CUTOFFS,
        products=sorted((p for p in r.products() if not p.get("Obsolete")),
                        key=lambda p: ((p.get("ProductCode") or "").upper() not in r.charge_codes(),
                                       (p.get("ProductCode") or "").lower())),
        charge_codes=r.charge_codes(),
        customers=sorted(customers, key=lambda x: (x.get("CustomerCode") not in settings["stores"],
                                                   (x.get("CustomerName") or "").lower())))


@bp.get("/stock-on-hand")
def stock_on_hand():
    r = reports()
    as_at = _date_arg("as_at", None)
    group = request.args.get("group") or None
    soh = r.stock_on_hand(as_at=as_at, group=group)
    # Only what's at or below its minimum: what to order now (not for a past date).
    to_order = bool(request.args.get("to_order")) and not as_at
    needed = [x for x in soh["rows"] if x.get("recommended")]
    # Low, but a purchase order is in for it: not counted as low.
    coming = [x for x in soh["rows"] if x.get("on_order") and (x.get("still_short") or (x["qty"] or 0) <= 0 or (
        x.get("par_min") is not None and (x["qty"] or 0) <= x["par_min"]))]
    if to_order:
        soh = dict(soh, rows=needed, total_qty=sum(x["qty"] for x in needed),
                   total_value=sum(x["value"] for x in needed))
    val = r.stock_valuation(as_at=as_at)  # every group's value, whichever one is shown
    if _wants_csv() and request.args.get("by") == "group":
        return _csv("stock-value-by-group", [
            ("Product Group", "group"), ("Products", "products"), ("Qty", "qty"),
            ("Value", lambda x: round(x["value"], 2)), ("Share", lambda x: round(x["share"], 4)),
        ], val["rows"])
    if _wants_csv():
        return _csv("stock-on-hand", [
            ("Product Code", "product_code"), ("Description", "description"),
            ("Group", "group"), ("Warehouse", "warehouse"), ("Qty On Hand", "qty"),
            ("Allocated", "allocated"), ("Available", "available"), ("On Purchase", "on_purchase"),
            ("Avg Cost", "avg_cost"), ("Total Value", "value"),
            ("Days Since Last Sale", "days_since_sale"),
        ] + ([] if as_at else [
            ("Par Min", lambda x: x.get("par_min") if x.get("par_min") is not None else ""),
            ("Par Max", lambda x: x.get("par_max") if x.get("par_max") is not None else ""),
            ("Recommended Order", lambda x: round(x["recommended"], 4) if x.get("recommended") else ""),
            ("Supplier", lambda x: x.get("supplier_name") or ""),
        ]), soh["rows"])
    return render_template("dash/stock_on_hand.html", soh=soh, val=val, groups=r.product_groups(),
                           group=group, as_at=as_at, csv_url=_csv_url(), to_order=to_order,
                           order_from=_order_from(needed),
                           needed=len(needed), coming=len(coming), has_par=any(x.get("par_min") is not None or x.get("par_max") is not None
                                                           for x in soh["rows"]) or bool(needed))


def _order_from(needed):
    """The suppliers of the products to order: [{"code", "name", "products"}], the most first."""
    found = {}
    for row in needed:
        if row.get("supplier_code"):
            entry = found.setdefault(row["supplier_code"], {"code": row["supplier_code"],
                                                            "name": row.get("supplier_name") or row["supplier_code"],
                                                            "products": 0})
            entry["products"] += 1
    return sorted(found.values(), key=lambda e: (-e["products"], e["name"].lower()))


@bp.get("/stock-valuation")
def stock_valuation():
    """The valuation by product group is on Stock on hand now; old links land there."""
    args = {k: v for k, v in request.args.items() if k in ("as_at", "format")}
    if args.get("format") == "csv":
        args["by"] = "group"
    return redirect(url_for("dash.stock_on_hand", **args), 301)


@bp.get("/stock-movement")
def stock_movement():
    r = reports()
    products = r.products()
    product = request.args.get("product") or (products[0]["ProductCode"] if products else None)
    start, end = _range_args()
    mv = r.stock_movement(product, start, end) if product else None
    if _wants_csv() and mv:
        return _csv(f"stock-movement-{product}", [
            ("Date", lambda x: x["date"].isoformat()), ("Type", "type"), ("Number", "number"),
            ("Party", "party"), ("Qty", "qty"), ("Value", lambda x: _round(x["value"], 4)),
            ("Balance Qty", "balance_qty"), ("Balance Value", lambda x: round(x["balance_value"], 4)),
        ], mv["rows"])
    return render_template("dash/movement.html", mv=mv, products=products, product=product,
                           start=start, end=end, csv_url=_csv_url())


@bp.get("/purchases")
def purchases():
    r = reports()
    start, end = _range_args()
    status = request.args.get("status") or None
    supplier = request.args.get("supplier") or None
    pe = r.purchase_enquiry(start, end, status, supplier)
    if _wants_csv():
        return _csv("purchase-enquiry", [
            ("Order Number", "number"), ("Order Date", lambda x: x["order_date"].isoformat()),
            ("Received Date", lambda x: x["received_date"].isoformat() if x["received_date"] else ""),
            ("Supplier", "supplier_name"), ("Status", "status"),
            ("Goods", lambda x: round(x["goods"], 2)), ("Shipping", lambda x: round(x["shipping"], 2)),
            ("Total", lambda x: round(x["total"], 2)),
        ], pe["orders"])
    return render_template("dash/purchases.html", pe=pe, start=start, end=end, status=status,
                           supplier=supplier, statuses=PO_STATUSES, suppliers=r.suppliers(),
                           csv_url=_csv_url())


@bp.get("/purchases/<number>")
def purchase_detail(number):
    po = reports().purchase_order(number)
    if po is None:
        abort(404)
    emails = current_app.extensions["vendor_emails"]
    # Each line's price against the order before this one (same product and unit).
    was = {}
    try:
        for row in reports().purchase_prices(12):
            if row["number"] == number and row["previous"] is not None:
                was[row["product_code"]] = row
    except UnleashedError:
        pass
    return render_template("dash/purchase_detail.html", po=po, vendor_email=emails.setting(po["supplier_code"]),
                           emailed=emails.sent(number), was=was)


@bp.get("/purchases/prices")
def purchase_prices():
    """What's been paid for each product: the latest changes, and one product's history."""
    r = reports()
    product = (request.args.get("product") or "").strip()
    codes = {p.get("ProductCode", "").lower(): p.get("ProductCode") for p in r.products()}
    product = codes.get(product.lower(), product)
    history = list(reversed(r.purchase_prices(12, product=product))) if product else None
    changes = r.price_changes(6)
    if _wants_csv():
        return _csv("price-history" if product else "price-changes", [
            ("Date", lambda x: x["date"].isoformat() if x["date"] else ""), ("Order", "number"), ("Supplier", "supplier"),
            ("Product Code", "product_code"), ("Description", "description"), ("Unit", "unit"), ("Qty", "qty"),
            ("Price", "price"), ("Previous", "previous"), ("Change", lambda x: _round(x["change"], 4))],
            history if product else changes)
    return render_template("dash/purchase_prices.html", product=product, history=history, changes=changes,
                           names={p.get("ProductCode"): p.get("ProductDescription") for p in r.products()},
                           csv_url=_csv_url())


@bp.get("/sales")
def sales():
    r = reports()
    start, end = _range_args()
    status = request.args.get("status") or None
    customer = request.args.get("customer") or None
    se = r.sales_enquiry(start, end, status, customer)
    if _wants_csv():
        return _csv("sales-enquiry", [
            ("Order Number", "number"), ("Order Date", lambda x: x["order_date"].isoformat()),
            ("Customer", "customer_name"), ("Status", "status"),
            ("Sub Total", lambda x: round(x["subtotal"], 2)), ("Cost", lambda x: round(x["cost"], 2)),
            ("Margin", lambda x: round(x["margin"], 2)),
        ], se["orders"])
    return render_template("dash/sales.html", se=se, start=start, end=end, status=status,
                           customer=customer, statuses=SO_STATUSES, customers=r.customers(),
                           csv_url=_csv_url())


@bp.get("/sales/<number>")
def sales_detail(number):
    r = reports()
    so = r.sales_order(number)
    if so is None:
        abort(404)
    from order_pages import batch_state
    tracked = {l["product_code"] for l in so["lines"] if r.batch_tracked(l["product_code"])}
    state = batch_state(so)
    needs = [l["product_code"] for l in so["lines"] if l["product_code"] in tracked and state.get(l["guid"]) != "assigned"]
    led = current_app.extensions["wms"]
    wms_order = led.order(number)
    return render_template("dash/sales_detail.html", so=so, tracked=tracked, needs_batches=needs,
                           part={g for g, v in state.items() if v == "part"},
                           wms_started=led.is_started(so["warehouse"]),
                           wms_order=wms_order if wms_order and wms_order["status"] in ("released", "picking", "staged") else None)


@bp.get("/adjustments")
def adjustments():
    start, end = _range_args()
    adj = reports().stock_adjustments(start, end)
    if _wants_csv():
        return _csv("stock-adjustments", [
            ("Number", "number"), ("Date", lambda x: x["date"].isoformat()), ("Reason", "reason"),
            ("Product Code", "product_code"), ("Qty Change", "qty_change"),
            ("Value Change", lambda x: _round(x["value_change"], 4)), ("Comments", "comments"),
        ], adj["rows"])
    return render_template("dash/adjustments.html", adj=adj, start=start, end=end,
                           csv_url=_csv_url())


# ---------------------------------------------------------------- production

def _production():
    return _ext()["production"]


def _production_problem():
    """Why Unleashed returned no production data, when it refused the request."""
    store = _ext()["store"]
    return store.get_state("unavailable:Assemblies") or store.get_state("unavailable:BillOfMaterials")


def _render_production(template, **context):
    # Orders opened without a quantity: Unleashed's 1 for them is a placeholder, not a plan.
    return render_template(f"dash/{template}.html", problem=_production_problem(),
                           can_check=_ext()["syncer"] is not None,
                           no_qty=current_app.extensions["production_runs"].no_quantity_guids(), **context)


@bp.post("/production/orders/check")
def production_check():
    """Re-read open production orders from Unleashed now (or just "number"), to pick up any
    completed or deleted there since the last sync."""
    ext = _ext()
    number = request.form.get("number") or None
    if ext["syncer"] is None:
        flash("This copy of Core doesn't sync with Unleashed, so it can't check. The server that syncs "
              "does on its next sync.", "warn")
        return redirect(url_for("dash.production_order", number=number) if number else url_for("dash.production_orders"))
    checked = ext["syncer"].refresh_open_assemblies({number} if number else None)
    ext["store_client"].clear_cache()
    removed = [c["number"] for c in checked["changes"] if c["now"] is None]
    for c in checked["changes"]:
        if c["now"] is None:
            flash(f"{c['number']} isn't in Unleashed any more (deleted there), so it's gone from Core too.", "ok")
        else:
            flash(f"{c['number']} is {c['now'].lower()} in Unleashed (it was {(c['was'] or 'open').lower()} here). "
                  "Updated.", "ok")
    if checked["failed"]:
        flash(f"Couldn't read {', '.join(checked['failed'])} from Unleashed. Try again in a minute.", "warn")
    n = checked["checked"]
    if not checked["changes"] and not checked["failed"]:
        flash("Checked with Unleashed: nothing has changed." if number else "There are no open orders to check."
              if not n else f"Checked {n} open order{'s' if n != 1 else ''} with Unleashed: "
              f"{'it is' if n == 1 else 'they are all'} still open there.", "ok")
    if checked["dates"]:
        _sync_soon()  # stock on hand on the days those orders moved stock
    if number and number not in removed:
        return redirect(url_for("dash.production_order", number=number))
    return redirect(url_for("dash.production_orders"))


@bp.get("/production")
def production():
    p = _production()
    month = _month_arg(month_start(p.today))
    if month > p.today:
        month = month_start(p.today)
    ov = p.overview(month, planned=_planned())
    u = ov["usage"]
    days = [month + dt.timedelta(days=i) for i in range((ov["through"] - month).days + 1)]
    bars = [(str(d.day), u["by_day"].get(d, 0),
             f'{d:%a %b} {d.day} · {money(u["by_day"].get(d, 0))} made') for d in days]
    chart = charts.bar_chart(bars, f"Production value by day, {month_name(month)}",
                             highlight_last=False)
    return _render_production("production", ov=ov, u=u, req=ov["requirements"], month=month,
                              chart=chart)


@bp.get("/production/orders")
def production_orders():
    p = _production()
    start, end = _range_args()
    status = request.args.get("status") or None
    product = request.args.get("product") or None
    po = p.orders(start, end, status, product, planned=_planned())
    if _wants_csv():
        return _csv("production-orders", [
            ("Order", "number"), ("Assembly date", lambda x: _iso(x["date"])),
            ("Assemble by", lambda x: _iso(x["due"])), ("Status", "status"),
            ("Product Code", "product_code"), ("Description", "description"), ("Qty", "qty"),
            ("Planned qty", lambda x: _round(x["planned_qty"], 4)),
            ("Yield (made / planned)", lambda x: _round(x["yield"], 4)),
            ("Component cost", lambda x: round(x["cost"], 2)),
            ("Unit cost", lambda x: round(x["unit_cost"], 4)),
            ("Cost estimated", lambda x: "yes" if x["estimated"] else ""),
        ], po["orders"])
    return _render_production("production_orders", po=po, start=start, end=end, status=status,
                              product=product, made=_made_products(), csv_url=_csv_url())


@bp.route("/production/orders/new", methods=["GET", "POST"])
def production_new():
    """Start a production order: created in Unleashed as a parked assembly, which Unleashed
    numbers and fills with components from the bill of materials."""
    p = _production()
    products = dict(sorted({b["product_code"]: b["description"] for b in p.reports.bills_of_materials()
                            if not b["obsolete"]}.items(), key=lambda x: x[1] or x[0]))
    warehouses = p.reports.warehouses()
    default_wh = next((w for w in warehouses if w.get("IsDefault")), warehouses[0] if warehouses else {})
    form = request.form if request.method == "POST" else request.args
    product = form.get("product") or None
    try:
        due = dt.date.fromisoformat(form.get("assemble_by", ""))
    except ValueError:
        due = p.today
    from_wh = form.get("from_warehouse") or default_wh.get("WarehouseCode")
    to_wh = form.get("to_warehouse") or default_wh.get("WarehouseCode")
    comments = form.get("comments", "").strip()[:500]

    error = None
    if request.method == "POST" and product not in products:
        error = "Choose a product that has a bill of materials."
    elif request.method == "POST" and warehouses and {from_wh, to_wh} - {w.get("WarehouseCode") for w in warehouses}:
        error = "Choose the warehouses from the list."
    # The recipe for one, to see what it takes: how much is made is entered when it's completed.
    preview = p.preview(product, 1) if product in products else None

    if request.method == "POST" and not error:
        if _write_problem():
            error = _write_problem()
        else:
            ext = _ext()
            try:
                # Unleashed needs a quantity to open an assembly: 1 stands in until it's completed.
                order = create_assembly(ext["client"], product, PLACEHOLDER_QUANTITY, due, from_wh, to_wh,
                                        comments or None)
            except (CloseOutError, UnleashedError) as e:
                error = f"Unleashed didn't start the order: {e}"
            else:
                ext["store"].upsert_documents("Assemblies", [order])  # shows straight away
                ext["store_client"].clear_cache()
                current_app.extensions["production_runs"].open_order(order["Guid"], order["AssemblyNumber"], product)
                flash(f"Started {order['AssemblyNumber']} in Unleashed. Record each step as it's done; how much "
                      "was made is entered when you complete it.", "ok")
                return redirect(url_for("dash.production_order", number=order["AssemblyNumber"]))
    return _render_production("production_new", products=products, warehouses=warehouses,
                              product=product, due=due, from_wh=from_wh, to_wh=to_wh,
                              comments=comments, preview=preview, error=error,
                              write_problem=_write_problem())


@bp.get("/production/orders/<number>")
def production_order(number):
    order = _production().order(number, planned=_planned())
    if order is None:
        abort(404)
    runs = current_app.extensions["production_runs"]
    run = runs.view(order) if order["open"] or runs.run(order["guid"]) else None
    recorded = (run["sent"] or {}).get("batches") if run else None
    batch_check = check_batches(recorded, order["batches"]) if recorded else None
    return _render_production("production_order", o=order, run=run, batch_check=batch_check,
                              close_problem=_write_problem())


@bp.post("/production/orders/<number>/steps/<int:index>")
def production_step(number, index):
    """Record what one step of an open production order asks for (weights, checks)."""
    order = _open_order(number)
    back = redirect(url_for("dash.production_order", number=number) + f"#step-{index}")
    if order is None:
        return back
    entries = {key[6:]: value for key, value in request.form.items() if key.startswith("field:")}
    try:
        current_app.extensions["production_runs"].save_step(order, index, entries, _person())
    except RunError as e:
        flash(str(e), "warn")
        return back
    flash(f"Saved step {index + 1}.", "ok")
    return back


@bp.route("/production/orders/<number>/close", methods=["GET", "POST"])
def production_close(number):
    """Confirm, then send the recorded totals to Unleashed and complete the assembly. A
    batch-tracked product's batches made go with them; if Unleashed doesn't keep them as
    sent, the order is left parked for them to be checked and it completed in Unleashed."""
    order = _open_order(number)
    back = redirect(url_for("dash.production_order", number=number))
    if order is None:
        return back
    if _write_problem():
        flash(_write_problem(), "warn")
        return back
    runs = current_app.extensions["production_runs"]
    run = runs.view(order)
    if not run["can_complete"]:
        flash("To complete the order, first save " + ", ".join(
            f"step {s['index'] + 1} ({s['name']})" for s in run["blocking"]) + ".", "warn")
        return back
    today = reports().today
    batch_tracked = reports().batch_tracked(order["product_code"])
    form = request.form
    typed = list(zip(form.getlist("batch_number"), form.getlist("batch_qty"), form.getlist("batch_expiry")))

    def page(error=None):
        # Each material's yield, worked out as the quantity made is typed: recipe per unit x made ÷ used.
        per_unit = {l["product_code"]: l["per_unit"] for l in order["bom"]["lines"]} if order["bom"] else {}
        for t in run["totals"]:  # an order without a bill of materials: Unleashed's own lines
            per_unit.setdefault(t["product_code"], t["per_unit"])
        rows = [{"number": n, "qty": q, "expiry": e} for n, q, e in typed if n or q or e]
        rows += [{"number": "", "qty": "", "expiry": ""}] * max(3 - len(rows), 1)
        html = _render_production("production_close", o=order, run=run, today=today, per_unit=per_unit,
                                  batch_tracked=batch_tracked, batches=rows, error=error,
                                  made=form.get("made"), date=form.get("date"))
        return (html, 400) if error else html

    if request.method == "GET":
        return page()
    try:
        made = float(form.get("made", ""))
        on_date = dt.date.fromisoformat(form.get("date", ""))
    except ValueError:
        made, on_date = math.nan, None
    if not math.isfinite(made) or made <= 0 or on_date is None or on_date > today:
        return page("Enter how much was made (more than 0) and a date that isn't in the future.")
    batches = None
    if batch_tracked:
        try:
            batches = parse_batches(typed, made, on_date)
        except RunError as e:
            return page(str(e))
    if not runs.begin_close(order, run):
        flash("Someone is completing this order right now, or it's already completed.", "warn")
        return back
    quantities = runs.quantities(run, made)
    ext = _ext()
    try:
        done = close_out(ext["client"], order["guid"], quantities, made, on_date, batches=batches)
    except (CloseOutError, UnleashedError) as e:
        runs.close_failed(order["guid"], str(e))
        flash(f"Not completed: {e}", "warn")
        return back
    except Exception as e:  # noqa: BLE001 - never leave the order stuck half-completed
        traceback.print_exc()
        runs.close_failed(order["guid"], f"Something unexpected went wrong ({e.__class__.__name__}: {e}). "
                          "Check the order in Unleashed before trying again.")
        flash("Not completed: something unexpected went wrong. The order page says what.", "warn")
        return back
    # Opened without a quantity, there's no planned quantity to measure the product's yield against.
    planned = None if run["no_quantity"] else order["qty"]
    sent = dict(sent_summary(done), planned=planned, **({"batches": batches} if batches else {}))
    ext["store"].upsert_documents("Assemblies", [done])  # shows straight away
    ext["store_client"].clear_cache()
    if not is_completed(done):  # Unleashed took the quantities but not the batches as sent
        runs.closed(order["guid"], sent, _person(), status=SENT)
        flash(f"Sent what was used and made to {order['number']}, but Unleashed didn't keep the batches as "
              "entered, so it's still parked. Check its batches in Unleashed against the ones below, "
              "then complete it there.", "warn")
        return back
    runs.closed(order["guid"], sent, _person())
    _sync_soon()  # stock on hand
    made_now = done.get("Quantity") or made
    flash(f"{order['number']} is completed in Unleashed: made {qty(made_now)}"
          + (f" of {qty(planned)} planned, a yield of {pct(made_now / planned)}" if planned else "")
          + (f", in {len(batches)} batch{'es' if len(batches) > 1 else ''}" if batches else "")
          + ". Each material's yield is on the order.", "ok")
    return back


def _open_order(number):
    """The production order if it's still open in Unleashed; None (with a message) if not."""
    order = _production().order(number)
    if order is None:
        abort(404)
    if not order["open"]:
        flash(f"{number} isn't open in Unleashed any more ({order['status']}).", "warn")
        return None
    return order


def _write_problem():
    """Why this instance can't start or close out production orders in Unleashed, or None."""
    ext = _ext()
    if ext["client"] is not None:
        return None
    if ext["source_error"]:
        return ("Production orders can't be started or closed out while the shared database "
                "holds another account's data.")
    return ("Production orders are started and closed out by the instance with the Unleashed "
            "API key; this one only reads the shared copy.")


def _person():
    """Who did something, for the records: the signed-in person, or "Team" without accounts."""
    user = current_user()
    return user["name"] if user else "Team"


@bp.route("/production/boms/<number>/procedure", methods=["GET", "POST"])
@admin_only
def production_procedure(number):
    """The operating procedure for making a bill of materials' product: notes, then steps
    with instructions, the components each uses, the fields techs fill in, and pictures."""
    bom = _production().bom(number)
    if bom is None:
        abort(404)
    runs = current_app.extensions["production_runs"]
    if request.method == "POST":
        form = request.form
        removed = set(form.getlist("remove_picture"))
        steps, left_out = [], []
        for i in range(min(form.get("rows", 0, type=int), MAX_STEPS)):
            fields = [{"id": form.get(f"f-{i}-{j}-id"), "label": form.get(f"f-{i}-{j}-label", ""),
                       "type": form.get(f"f-{i}-{j}-type"), "unit": form.get(f"f-{i}-{j}-unit"),
                       "min": form.get(f"f-{i}-{j}-min"), "max": form.get(f"f-{i}-{j}-max"),
                       "required": form.get(f"f-{i}-{j}-required"),
                       "component": form.get(f"f-{i}-{j}-component", "") if form.get(f"f-{i}-{j}-component", "")
                       in {l["product_code"] for l in bom["lines"]} else "",
                       "factor": form.get(f"f-{i}-{j}-factor")}
                      for j in range(min(form.get(f"fields-{i}", 0, type=int), MAX_FIELDS))]
            pictures = [p for p in form.getlist(f"pictures-{i}") if p not in removed]
            for upload in request.files.getlist(f"picture-{i}"):
                if not upload.filename:
                    continue
                if len(pictures) >= MAX_PICTURES:
                    left_out.append(f"{upload.filename} (a step has at most {MAX_PICTURES} pictures)")
                    continue
                try:
                    pictures.append(runs.add_picture(bom["product_code"], upload.filename, upload.read(), _person()))
                except RunError as e:
                    left_out.append(str(e))
            steps.append((form.get(f"pos-{i}", i + 1, type=float), i, {
                "name": form.get(f"name-{i}", ""), "instructions": form.get(f"instructions-{i}", ""),
                "components": form.getlist(f"components-{i}"), "fields": fields, "pictures": pictures}))
        runs.set_procedure(bom["product_code"], form.get("notes", ""),
                           [s for _, _, s in sorted(steps, key=lambda x: x[:2])], _person())
        flash("Saved the procedure. Orders already being recorded keep the one they started with.", "ok")
        if left_out:
            flash("Left out: " + "; ".join(left_out), "warn")
        return redirect(url_for("dash.production_bom", number=number))
    procedure = runs.procedure_for(bom["product_code"])
    blank_field = {"id": "", "label": "", "type": "number", "unit": "", "min": None, "max": None,
                   "required": False, "component": "", "factor": 1.0}
    blank_step = {"name": "", "instructions": "", "components": [], "fields": [blank_field] * 3, "pictures": []}
    steps = [dict(s, fields=s["fields"] + [blank_field] * 2) for s in procedure["steps"]]
    steps += [blank_step] * 2
    units = {x.get("ProductCode"): (x.get("UnitOfMeasure") or {}).get("Name") for x in reports().products()}
    bom = dict(bom, lines=[dict(l, unit=units.get(l["product_code"])) for l in bom["lines"]])
    return _render_production("production_procedure", b=bom, notes=procedure["notes"], steps=steps,
                              field_types=FIELD_TYPES, blank_step=blank_step, blank_field=blank_field,
                              max_steps=MAX_STEPS, max_fields=MAX_FIELDS, max_pictures=MAX_PICTURES)


@bp.get("/production/pictures/<int:picture_id>")
def production_picture(picture_id):
    """A picture from a procedure step. It never changes, so browsers keep it."""
    found = current_app.extensions["production_runs"].picture(picture_id)
    if found is None:
        abort(404)
    return Response(found["data"], mimetype=found["content_type"], headers={
        "Cache-Control": "private, max-age=31536000, immutable", "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'"})


@bp.get("/production/requirements")
def production_requirements():
    through = _date_arg("through", None)
    req = _production().requirements(through)
    if _wants_csv():
        return _csv("material-requirements", [
            ("Component", "product_code"), ("Description", "description"),
            ("Open orders", "orders"), ("Required", lambda x: round(x["required"], 4)),
            ("On hand", "on_hand"), ("Available", "available"), ("On purchase", "on_purchase"),
            ("Short now", lambda x: round(x["shortage"], 4)),
            ("Short after purchases", lambda x: round(x["shortage_after_po"], 4)),
            ("Source", lambda x: "Make" if x["made_here"] else "Buy"),
        ], req["components"])
    return _render_production("production_requirements", req=req, through=through, csv_url=_csv_url())


@bp.get("/production/plan")
def production_plan():
    """What to make now, from the par levels of products made here."""
    plan = _production().plan(no_quantity=current_app.extensions["production_runs"].no_quantity_guids())
    if _wants_csv():
        return _csv("production-plan", [
            ("Product", "product_code"), ("Description", "description"), ("On hand", "on_hand"),
            ("Open orders", "open_qty"), ("Min", "min"), ("Max", "max"), ("Make", "make"), ("Can make", "can_make"),
            ("Short", lambda x: "; ".join(f"{s['product_code']} {round(s['need'] - s['available'], 4)}" for s in x["short"])),
        ], plan["rows"])
    return _render_production("production_plan", plan=plan, csv_url=_csv_url())


@bp.get("/production/boms")
def production_boms():
    component = request.args.get("component") or None
    boms = _production().boms(component=component)
    if _wants_csv():
        return _csv("bills-of-materials", [
            ("Bill", lambda x: x[0]["number"]), ("Product Code", lambda x: x[0]["product_code"]),
            ("Obsolete", lambda x: "yes" if x[0]["obsolete"] else ""),
            ("Component", lambda x: x[1]["product_code"]), ("Description", lambda x: x[1]["description"]),
            ("Qty per unit", lambda x: x[1]["qty"]), ("Wastage per unit", lambda x: x[1]["wastage"]),
            ("Unit cost", lambda x: round(x[1]["unit_cost"], 4)),
            ("Cost per unit made", lambda x: round(x[1]["cost"], 4)),
        ], [(b, l) for b in boms for l in b["lines"]])
    components = sorted({(l["product_code"], l["description"]) for b in _production().reports.bills_of_materials()
                         for l in b["lines"]}, key=lambda c: c[0] or "")
    return _render_production("production_boms", boms=boms, component=component,
                              components=components, csv_url=_csv_url())


@bp.get("/production/boms/<number>")
def production_bom(number):
    bom = _production().bom(number, planned=_planned())
    if bom is None:
        abort(404)
    procedure = current_app.extensions["production_runs"].procedure_for(bom["product_code"])
    return _render_production("production_bom", b=bom, procedure=procedure)


@bp.get("/production/usage")
def production_usage():
    start, end = _range_args()
    u = _production().usage(start, end, planned=_planned())
    if _wants_csv():
        return _csv("component-usage", [
            ("Component", "product_code"), ("Description", "description"), ("Orders", "orders"),
            ("Used", lambda x: round(x["qty"], 4)), ("Wastage", lambda x: round(x["wastage"], 4)),
            ("Total", lambda x: round(x["consumed"], 4)),
            ("Recipe for what was made", lambda x: round(x["recipe"], 4)),
            ("Yield (recipe / used)", lambda x: _round(x["yield"], 4)), ("Cost", lambda x: round(x["cost"], 2)),
            ("Wastage cost", lambda x: round(x["wastage_cost"], 2)),
        ], u["components"])
    return _render_production("production_usage", u=u, start=start, end=end, csv_url=_csv_url())


def _planned():
    """{assembly guid: quantity planned} for orders completed here, for yield."""
    return current_app.extensions["production_runs"].planned_quantities()


def _made_products():
    """(code, description) of every product with a bill of materials, for filters."""
    return sorted({(b["product_code"], b["description"])
                   for b in _production().reports.bills_of_materials()}, key=lambda p: p[0] or "")


def _iso(d):
    return d.isoformat() if d else ""


@bp.get("/api-log")
@admin_only
def api_log():
    rows = _ext()["db"].query("SELECT * FROM unleashed_api_log ORDER BY id DESC LIMIT 300")
    return render_template("dash/api_log.html", rows=rows)


@bp.route("/connection", methods=["GET", "POST"])
@admin_only
def connection():
    from unleashed.diagnostics import run_checks
    from unleashed.reports import Reports

    ext = _ext()
    result, checks, fields = None, None, None
    if request.method == "POST" and ext["has_credentials"]:
        client = ext["live_client"]
        client.clear_cache()
        if request.form.get("action") == "check":
            checks, fields = run_checks(Reports(client, today_fn=ext["reports"].today_fn,
                                                max_workers=4))
        else:
            try:
                whs = client.get_all("Warehouses")
                result = {"ok": True, "message": f"Connected to Unleashed. {len(whs)} warehouse(s): "
                          + ", ".join(w.get("WarehouseName", "?") for w in whs)}
            except UnleashedError as e:
                result = {"ok": False, "message": str(e)}
    store = ext["store"]
    # (label, how many stored, from which date, why Unleashed refused it)
    stored = [(label, store.document_count(ep), store.get_state(f"window:{ep}"),
               store.get_state(f"unavailable:{ep}"))
              for ep, label in (("PurchaseOrders", "Purchase orders"), ("SalesOrders", "Sales orders"),
                                ("StockAdjustments", "Stock adjustments"),
                                ("Assemblies", "Assemblies (production)"))]
    stored.append(("Bills of materials", len(store.records("BillOfMaterials")), None,
                   store.get_state("unavailable:BillOfMaterials")))
    return render_template("dash/connection.html", result=result, checks=checks,
                           fields=fields, ext=ext, runs=store.runs(10), stored=stored,
                           running=_sync_running())


@bp.post("/sync")
def sync_now():
    _sync_soon(full=request.form.get("full") == "1" and is_admin())
    return redirect(_back(url_for("dash.overview")))


def _sync_soon(full=False):
    """Run a sync: in the background when the scheduler runs, else right away."""
    ext = _ext()
    if ext["scheduler"] and ext["scheduler"].started:
        ext["scheduler"].trigger(full=full)
    elif ext["syncer"]:
        ext["syncer"].sync(full=full or None)


# ---------------------------------------------------------------- wiring

def init_app(app):
    """Build the API client, the data store and its sync, and register the pages."""
    import hashlib

    from werkzeug.middleware.dispatcher import DispatcherMiddleware

    from unleashed.client import WsgiTransport
    from unleashed.mock_server import MOCK_API_ID, MOCK_API_KEY, create_mock_app
    from unleashed.production import Production
    from unleashed.reports import Reports
    from unleashed.store import LocalStore, LocalStoreClient, SourceMismatch, cogs_settings, utc_now
    from unleashed.sync import Syncer, SyncScheduler

    cfg = app.config
    db = app.extensions["db"]
    app.permanent_session_lifetime = dt.timedelta(days=30)

    def log_call(entry):
        db.execute(
            "INSERT INTO unleashed_api_log (timestamp, mode, method, endpoint, query,"
            " status_code, duration_ms, item_count, error) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (utc_now(), entry["mode"], entry["method"], entry["endpoint"], entry["query"],
             entry["status_code"], entry["duration_ms"], entry["item_count"], entry["error"]))

    live_client = UnleashedClient(cfg["UNLEASHED_API_ID"], cfg["UNLEASHED_API_KEY"],
                                  cfg.get("UNLEASHED_TRANSPORT") or HttpTransport(cfg["UNLEASHED_BASE_URL"]),
                                  log_fn=log_call, cache_seconds=cfg["UNLEASHED_CACHE_SECONDS"],
                                  mode="live")
    mode = cfg["UNLEASHED_MODE"] if cfg["UNLEASHED_MODE"] in ("live", "mock", "viewer") else "mock"
    client = None
    if mode == "live":
        client = live_client
    elif mode == "mock":
        # The simulated account runs to the same day Core counts as today (TODAY, in tests).
        mock_app = create_mock_app(MOCK_API_ID, MOCK_API_KEY, today=cfg.get("TODAY"))
        client = UnleashedClient(MOCK_API_ID, MOCK_API_KEY, WsgiTransport(mock_app),
                                 log_fn=log_call, cache_seconds=cfg["UNLEASHED_CACHE_SECONDS"],
                                 mode="mock")
        # Also expose the mock over HTTP at /mock-unleashed for curl/Postman.
        app.wsgi_app = DispatcherMiddleware(app.wsgi_app, {"/mock-unleashed": mock_app})

    display_tz = None
    if cfg["TIMEZONE"]:
        from zoneinfo import ZoneInfo
        display_tz = ZoneInfo(cfg["TIMEZONE"])
    set_business_timezone(display_tz)  # a moment Unleashed gives counts on its day here
    if cfg.get("TODAY"):
        today_fn = lambda: cfg["TODAY"]  # noqa: E731
    elif display_tz:
        today_fn = lambda: dt.datetime.now(display_tz).date()  # noqa: E731
    else:
        today_fn = dt.date.today

    store = LocalStore(db)
    source_error = None
    if client is not None:
        if mode == "live":
            account = hashlib.sha256(cfg["UNLEASHED_API_ID"].encode()).hexdigest()[:16]
            source = f"live:{cfg['UNLEASHED_BASE_URL']}:{account}"
        else:
            source = "mock"
        try:
            store.ensure_source(source, mode, allow_reset=cfg["ALLOW_DATABASE_RESET"])
        except SourceMismatch as e:
            source_error, client = str(e), None  # read what's there, but never sync into it
    store.recompute_dates(cfg["TIMEZONE"] or "UTC")

    syncer = scheduler = None
    if client is not None:
        syncer = Syncer(client, store, today_fn=today_fn,
                        history_months=cfg["SYNC_HISTORY_MONTHS"],
                        max_workers=4 if mode == "live" else 1)
        def morning_email():
            import attention
            with app.app_context():
                attention.send_daily(app)

        def after_sync():
            morning_email()
            import reorder_pages
            reorder_pages.sync_square(app)       # the stores' sales, for the forecast
            reorder_pages.refresh_forecast(app)  # the store forecast learns the orders just synced
            import wms_ops
            wms_ops.reconcile_all(app)           # the WMS ledger in step with what Unleashed now holds
        scheduler = SyncScheduler(syncer, cfg["SYNC_INTERVAL_MINUTES"], after=after_sync)
        store.mark_interrupted()
    store_client = LocalStoreClient(store, live=client, today_fn=today_fn,
                                    fetch_snapshot=syncer.fetch_snapshot if syncer else None)
    if syncer is not None:
        syncer.on_complete.append(store_client.clear_cache)

    reports = Reports(store_client, today_fn=today_fn, cogs_settings_fn=lambda: cogs_settings(store))
    app.extensions["unleashed"] = {
        "mode": mode, "client": client, "live_client": live_client, "db": db,
        "store": store, "syncer": syncer, "scheduler": scheduler,
        "reports": reports, "production": Production(reports), "store_client": store_client,
        "base_url": cfg["UNLEASHED_BASE_URL"], "display_tz": display_tz, "today_fn": today_fn,
        "has_credentials": bool(cfg["UNLEASHED_API_ID"] and cfg["UNLEASHED_API_KEY"]),
        "source_error": source_error,
    }
    app.extensions["production_runs"] = ProductionRuns(db)
    from stock_counts import StockCounts
    app.extensions["stock_counts"] = StockCounts(db)
    from transfer_batches import TransferBatches
    app.extensions["transfer_batches"] = TransferBatches(db)
    from wms import Ledger
    app.extensions["wms"] = Ledger(db)
    from vendor_email import VendorEmails
    app.extensions["vendor_emails"] = VendorEmails(db)
    import order_pages  # noqa: F401 (adds making, changing, completing and receiving orders)
    import store_order_pages  # noqa: F401 (adds store ordering)
    import product_pages  # noqa: F401 (adds Products: added, copied, changed and removed in Unleashed)
    import wms_pages  # noqa: F401 (adds the WMS: locations, put-away, picking and goods issue)
    from reorder import VendorSchedules
    app.extensions["vendor_schedules"] = VendorSchedules(db)
    from square import SquareSales
    app.extensions["square"] = SquareSales(db)
    from forecast_ml import ForecastModels
    app.extensions["forecast_models"] = ForecastModels(db)
    import reorder_pages  # noqa: F401 (adds the reorder plan, delivery schedules and the store forecast)
    from store_orders import StoreOrders
    app.extensions["store_orders"] = StoreOrders(db)
    from waste import WasteLog
    app.extensions["waste"] = WasteLog(db)
    import stock_pages  # noqa: F401 (adds the Transactions pages: adjustments, transfers, stock counts)
    app.register_blueprint(bp)

    if syncer is not None:
        startup = cfg["SYNC_ON_STARTUP"]
        if startup == "blocking":
            syncer.sync()
        if startup == "background":
            scheduler.start()
