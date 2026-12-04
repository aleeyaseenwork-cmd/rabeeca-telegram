"""
Dashboard backend.
Serves the password-protected dashboard UI and its JSON API.
Data access goes through database/dal.py, which picks SQLite or MongoDB
based on DB_BACKEND in .env - nothing in this file needs to change either way.
Run in production with gunicorn (see Dockerfile); `python app.py` is for local testing only.
"""
import os
import sys
import csv
import io
import hashlib
import hmac
import json
import secrets
import threading
import time
from datetime import timedelta
from functools import wraps
from urllib.parse import urlparse

from flask import (
    Flask, request, jsonify, render_template, redirect,
    url_for, session, Response
)
from dotenv import load_dotenv
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import generate_password_hash, check_password_hash

sys.path.append(os.path.join(os.path.dirname(__file__), ".."))
load_dotenv()

from database import dal
from database import slot
from database import managed
from database import logsafe

logsafe.install()           # no bot tokens / API keys in the logs, ever
slot.set_default(slot.ALL)  # the dashboard sees every bot; a bot process narrows itself to one

app = Flask(__name__)

_DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "database")
_PUBLIC_URL = (os.environ.get("DASHBOARD_URL") or "").strip().rstrip("/")
_HTTPS = _PUBLIC_URL.lower().startswith("https://")
_PUBLIC_HOST = urlparse(_PUBLIC_URL).netloc.lower()


def _load_secret_key():
    """The key that signs login cookies. Nobody has to set one: a strong random key is created
    on first start and kept in the data folder. SECRET_KEY still works if you prefer to set it."""
    configured = (os.environ.get("SECRET_KEY") or "").strip()
    if len(configured) >= 24 and configured != "change-me-in-env":
        return configured
    path = os.path.join(_DATA_DIR, ".secret_key")
    try:
        with open(path, encoding="utf-8") as f:
            existing = f.read().strip()
        if len(existing) >= 32:
            return existing
    except OSError:
        pass
    os.makedirs(_DATA_DIR, exist_ok=True)
    key = secrets.token_hex(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(key)
    return key


app.secret_key = _load_secret_key()
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,          # JavaScript can't read the login cookie
    SESSION_COOKIE_SAMESITE="Lax",         # not sent on cross-site POSTs
    SESSION_COOKIE_SECURE=_HTTPS,          # HTTPS-only cookie when the dashboard URL is https
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    MAX_CONTENT_LENGTH=60 * 1024 * 1024,   # nothing bigger than a broadcast file is ever accepted
)
if os.environ.get("TRUST_PROXY", "1") != "0":
    # hosting platforms put a proxy in front: take the real client IP / scheme / host from it
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

DASHBOARD_PASSWORD_ENV = os.environ.get("DASHBOARD_PASSWORD", "")
VEROTEL_SIGNATURE_KEY = os.environ.get("VEROTEL_SIGNATURE_KEY", "")

_WEAK_PASSWORDS = {"changeme", "change-me", "password", "password1", "admin", "admin123", "12345678",
                   "123456789", "1234567890", "qwertyuiop", "letmein123", "your-password-here"}


def _password_problem(password):
    """Why a password is too weak to protect a dashboard that holds payments, or None."""
    if len(password or "") < 10:
        return "it must be at least 10 characters long"
    if password.lower() in _WEAK_PASSWORDS or len(set(password)) < 4:
        return "it is too easy to guess"
    return None


# Create / upgrade the (single, shared) database, then pick up a channel from an old install.
dal.init_db()
dal.import_legacy_channel_env()


def _current_password_hash():
    return dal.get_setting("dashboard_password_hash", "")


if not _current_password_hash():
    _problem = _password_problem(DASHBOARD_PASSWORD_ENV)
    if _problem:
        # Fail closed: never start a payments dashboard behind a missing/default password.
        raise SystemExit(
            "\nREFUSING TO START: DASHBOARD_PASSWORD is not set or is too weak (" + _problem + ").\n"
            "Set a strong DASHBOARD_PASSWORD (10+ characters) in your environment / .env file and start again.\n"
        )


# ---------------------------------------------------------------- security --

@app.teardown_request
def _reset_bot(exc=None):
    """Don't let one request's bot (a webhook's) leak into the next request on the same thread."""
    slot.set_for_request(slot.ALL)


@app.before_request
def _block_cross_site_writes():
    """Browser requests that change anything must come from this dashboard itself (blocks CSRF:
    another website making your logged-in browser POST here). Webhooks carry no cookie and are
    authenticated by their own signature instead."""
    if request.method in ("GET", "HEAD", "OPTIONS") or request.path.startswith("/webhook/"):
        return None
    if request.headers.get("Sec-Fetch-Site") in ("same-origin", "none"):
        return None
    source = request.headers.get("Origin") or request.headers.get("Referer") or ""
    if not source:
        return None            # not a browser (a script has no cookie of yours to abuse)
    host = urlparse(source).netloc.lower()
    if host and host in {request.host.lower(), _PUBLIC_HOST}:
        return None
    return jsonify({"error": "Cross-site request blocked"}), 403


@app.after_request
def _security_headers(resp):
    h = resp.headers
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("X-Frame-Options", "DENY")
    h.setdefault("Referrer-Policy", "same-origin")
    h.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=(), usb=()")
    h.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    h.setdefault("Content-Security-Policy",
                 "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                 "img-src 'self' data:; connect-src 'self'; object-src 'none'; frame-ancestors 'none'; "
                 "base-uri 'self'; form-action 'self'")
    if _HTTPS:
        h.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    if not request.path.startswith("/static/"):
        h["Cache-Control"] = "no-store"     # never let a browser/proxy keep dashboard data around
    return resp


@app.errorhandler(Exception)
def _unhandled(e):
    """Never show a stack trace or internal detail to the outside."""
    if isinstance(e, HTTPException):
        if request.path.startswith("/api/"):
            return jsonify({"error": e.description or e.name}), e.code
        return e
    app.logger.exception("Unhandled error on %s %s", request.method, request.path)
    if request.path.startswith("/api/") or request.path.startswith("/webhook/"):
        return jsonify({"error": "Something went wrong on the server"}), 500
    return "Something went wrong on the server.", 500


_login_failures = {}          # ip -> {"count": n, "locked_until": ts, "last": ts}
_login_lock = threading.Lock()
_MAX_LOGIN_FAILURES = 5
_LOCKOUT_SECONDS = 15 * 60


def _client_ip():
    return request.remote_addr or "unknown"


def _login_wait_seconds(ip):
    with _login_lock:
        entry = _login_failures.get(ip)
        if entry and entry["locked_until"] > time.time():
            return int(entry["locked_until"] - time.time()) + 1
    return 0


def _login_failed(ip):
    with _login_lock:
        now = time.time()
        if len(_login_failures) > 2000:        # keep memory bounded
            for k in [k for k, v in _login_failures.items() if v["locked_until"] < now and now - v["last"] > _LOCKOUT_SECONDS]:
                del _login_failures[k]
        entry = _login_failures.setdefault(ip, {"count": 0, "locked_until": 0, "last": now})
        if now - entry["last"] > _LOCKOUT_SECONDS:
            entry["count"] = 0                  # old failures don't count forever
        entry["count"] += 1
        entry["last"] = now
        if entry["count"] >= _MAX_LOGIN_FAILURES:
            entry["locked_until"] = now + _LOCKOUT_SECONDS
            entry["count"] = 0


def _login_succeeded(ip):
    with _login_lock:
        _login_failures.pop(ip, None)


def _bot_token(n=None):
    """Token of bot `n` (default: the bot we're currently working for). It comes from the server's
    environment (BOT_TOKEN_1 ... BOT_TOKEN_5) or, for a bot made from the dashboard, from Telegram
    through MANAGER_BOT_TOKEN. It is never stored in the dashboard/database."""
    return slot.bot_token(n if n is not None else slot.get())


def _group_chat_id(n=None):
    """The channel bot `n` manages (connected from the dashboard with "Connect a channel")."""
    return dal.get_channel(n if n is not None else slot.get())["id"]


CSV_FIELDS = [
    "id", "telegram_user_id", "telegram_username", "button_text", "duration_type",
    "custom_days", "price", "currency", "status", "auto_renew", "purchase_count", "link_sent",
    "start_date", "expiry_date", "provider", "last_payment_status", "cancelled", "bot_slot",
]


def _csv_safe(value):
    """A spreadsheet runs text starting with = + @ as a formula. Defuse that in exported files
    (plain negative numbers such as ids are left alone)."""
    if isinstance(value, str) and value[:1] in ("=", "+", "@", "-", "\t", "\r"):
        try:
            float(value)
            return value
        except ValueError:
            return "'" + value
    return value


# ---------------------------------------------------------------- auth ----

def _check_password(pw):
    """A password set from the dashboard (Settings > Change password) always wins over the
    .env value, so the change actually sticks between deploys. Comparisons are constant-time."""
    stored_hash = _current_password_hash()
    if stored_hash:
        return check_password_hash(stored_hash, pw)
    return hmac.compare_digest(pw.encode("utf-8"), DASHBOARD_PASSWORD_ENV.encode("utf-8"))


def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not session.get("logged_in"):
            if request.path.startswith("/api/"):
                return jsonify({"error": "unauthorized"}), 401
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return wrapper


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        ip = _client_ip()
        wait = _login_wait_seconds(ip)
        if wait:
            minutes = max(1, (wait + 59) // 60)
            return render_template("login.html", error=f"Too many wrong attempts. Try again in {minutes} minute(s)."), 429
        if _check_password(request.form.get("password", "")):
            _login_succeeded(ip)
            session.clear()                      # a fresh session for every login
            session["logged_in"] = True
            session.permanent = True             # expires after 12 hours
            return redirect(url_for("dashboard"))
        _login_failed(ip)
        app.logger.warning("Failed dashboard login from %s", ip)
        return render_template("login.html", error="Wrong password"), 401
    return render_template("login.html", error=None)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/healthz")
def healthz():
    """For the hosting platform's health check: says nothing about your data."""
    try:
        dal.get_setting("dashboard_title", "")
    except Exception:
        return "database unavailable", 503
    return "ok", 200


@app.route("/api/change-password", methods=["POST"])
@login_required
def api_change_password():
    data = request.get_json(force=True, silent=True) or {}
    current = data.get("current_password", "")
    new = data.get("new_password", "")
    if not _check_password(current):
        return jsonify({"error": "Current password is incorrect"}), 400
    problem = _password_problem(new)
    if problem:
        return jsonify({"error": f"New password rejected: {problem}"}), 400
    dal.set_setting("dashboard_password_hash", generate_password_hash(new))
    return jsonify({"ok": True})


# ------------------------------------------------------------- pages ------

@app.route("/")
@login_required
def dashboard():
    return render_template("dashboard.html", title=dal.get_setting("dashboard_title", "Dashboard"))


@app.route("/revenue")
@login_required
def revenue_page():
    return render_template("revenue.html", title=dal.get_setting("dashboard_title", "Dashboard"))


# --------------------------------------------------------- api: stats -----

def _bot_arg():
    """The dashboard's bot filter: ?bot=2 narrows to that bot, nothing (or 0) means all bots."""
    try:
        n = int(request.args.get("bot", 0))
    except (TypeError, ValueError):
        n = 0
    return n if 0 <= n <= slot.MAX_SLOTS else slot.ALL


@app.route("/api/stats")
@login_required
def api_stats():
    with slot.use(_bot_arg()):
        stats = dal.get_stats()
    stats["currency_symbol"] = dal.get_setting("currency_symbol", "$")
    return jsonify(stats)


# ----------------------------------------------------- api: subscribers ---

@app.route("/api/subscribers")
@login_required
def api_subscribers():
    status = request.args.get("status", "")
    pay_status = request.args.get("pay_status", "")
    search = request.args.get("search", "").strip()
    try:
        page = max(1, int(request.args.get("page", 1)))
        page_size = min(500, max(1, int(request.args.get("page_size", 30))))
    except ValueError:
        return jsonify({"error": "page and page_size must be numbers"}), 400

    with slot.use(_bot_arg()):
        result = dal.get_subscribers(status, pay_status, search, page, page_size)
    banned_ids = {str(b["telegram_user_id"]) for b in dal.get_bans()}
    for row in result["rows"]:
        row["banned"] = str(row.get("telegram_user_id")) in banned_ids
    return jsonify({
        "rows": result["rows"],
        "total": result["total"],
        "page": page,
        "page_size": page_size,
    })


@app.route("/api/subscribers/<sub_id>", methods=["PATCH"])
@login_required
def api_update_subscriber(sub_id):
    data = request.get_json(force=True)
    kick_now = bool(data.pop("kick_now", False))

    ok = dal.update_subscriber(sub_id, data)
    if not ok:
        return jsonify({"error": "nothing to update"}), 400

    if kick_now and data.get("status") == "expired":
        _kick_member(sub_id)

    return jsonify({"ok": True})


@app.route("/api/subscribers/<sub_id>", methods=["DELETE"])
@login_required
def api_delete_subscriber(sub_id):
    dal.delete_subscriber(sub_id)
    return jsonify({"ok": True})


@app.route("/api/subscribers/auto-renew-all", methods=["POST"])
@login_required
def api_set_all_auto_renew():
    data = request.get_json(force=True)
    dal.set_all_auto_renew(bool(data.get("value")))
    return jsonify({"ok": True})


@app.route("/api/subscribers/export.csv")
@login_required
def export_csv():
    status = request.args.get("status", "")
    pay_status = request.args.get("pay_status", "")
    search = request.args.get("search", "").strip()

    with slot.use(_bot_arg()):
        rows = dal.export_subscribers(status, pay_status, search)

    output = io.StringIO()
    if rows:
        writer = csv.DictWriter(output, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows([{k: _csv_safe(v) for k, v in row.items()} for row in rows])
    else:
        output.write("no data\n")

    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=subscribers_export.csv"},
    )


@app.route("/api/subscribers/import.csv", methods=["POST"])
@login_required
def import_csv():
    """
    Bulk-restore subscribers from a CSV in the same shape as the export
    (telegram_user_id is required, everything else optional). Existing rows
    for the same telegram_user_id are updated in place, new ones are created.
    """
    file = request.files.get("file")
    if not file:
        return jsonify({"error": "no file uploaded"}), 400

    try:
        text = file.stream.read().decode("utf-8-sig")
    except Exception:
        return jsonify({"error": "could not read file as UTF-8 CSV"}), 400

    # rows go to the bot named in the file's bot_slot column, else to bot 1 (where old exports belong)
    reader = csv.DictReader(io.StringIO(text))
    imported = 0
    skipped = 0
    for row in reader:
        telegram_user_id = (row.get("telegram_user_id") or "").strip()
        if not telegram_user_id.lstrip("-").isdigit():     # only real Telegram ids
            skipped += 1
            continue
        try:
            bot = int((row.get("bot_slot") or "1").strip() or 1)
            price = float(row.get("price") or 0)
        except ValueError:
            skipped += 1
            continue
        if not 1 <= bot <= slot.MAX_SLOTS:
            skipped += 1
            continue
        duration = row.get("duration_type", "monthly")
        if duration not in _DURATIONS:
            duration = "monthly"
        with slot.use(bot):
            dal.apply_purchase(
                telegram_user_id,
                (row.get("telegram_username", "") or "")[:64],
                (row.get("button_text", "Imported plan") or "Imported plan")[:64],
                duration,
                price,
                row.get("provider", "stripe") if row.get("provider") in _PROVIDERS else "stripe",
            )
        imported += 1

    return jsonify({"ok": True, "imported": imported, "skipped": skipped})


# ----------------------------------------------------------- api: panels --

_DURATIONS = ("weekly", "monthly", "quarterly", "semiannual", "yearly", "onetime", "custom")


def _clean_panel(data):
    """Validates a plan panel coming from the editor. Returns (clean_dict, error_message)."""
    name = str(data.get("name") or "Untitled Panel").strip()[:80] or "Untitled Panel"
    message_text = str(data.get("message_text") or "Choose a plan below.")[:1000]
    raw_buttons = data.get("buttons")
    if not isinstance(raw_buttons, list) or len(raw_buttons) > 20:
        return None, "A panel needs a list of at most 20 plan buttons"
    buttons = []
    for b in raw_buttons:
        if not isinstance(b, dict):
            return None, "Every plan button must be an object"
        text = str(b.get("text") or "").strip()[:64]
        duration = b.get("duration_type", "monthly")
        try:
            price = float(b.get("price", 0))
        except (TypeError, ValueError):
            return None, f'The price of "{text or "a plan"}" is not a number'
        if not text:
            return None, "Every plan needs a name"
        if not 0 <= price <= 100000:
            return None, f'The price of "{text}" must be between 0 and 100000'
        if duration not in _DURATIONS:
            return None, f'"{text}" has an unknown duration'
        clean = {"text": text, "price": price, "duration_type": duration}
        if duration == "custom":
            try:
                days = int(b.get("custom_days"))
            except (TypeError, ValueError):
                return None, f'"{text}" needs a number of days'
            if not 1 <= days <= 3650:
                return None, f'"{text}": days must be between 1 and 3650'
            clean["custom_days"] = days
        if "auto_renew" in b:
            clean["auto_renew"] = bool(b["auto_renew"])
        buttons.append(clean)
    bot = data.get("bot_slot")
    if bot in (None, ""):
        bot = None
    else:
        try:
            bot = int(bot)
        except (TypeError, ValueError):
            return None, "Unknown bot"
        if not 1 <= bot <= slot.MAX_SLOTS:
            return None, "Unknown bot"
    return {"name": name, "message_text": message_text, "buttons": buttons, "bot_slot": bot}, None


@app.route("/api/panels", methods=["GET"])
@login_required
def api_panels():
    return jsonify(dal.get_panels())


@app.route("/api/panels", methods=["POST"])
@login_required
def api_create_panel():
    clean, error = _clean_panel(request.get_json(force=True, silent=True) or {})
    if error:
        return jsonify({"error": error}), 400
    dal.create_panel(clean["name"], clean["message_text"], clean["buttons"], clean["bot_slot"] or 1)
    return jsonify({"ok": True})


@app.route("/api/panels/<panel_id>", methods=["PUT"])
@login_required
def api_update_panel(panel_id):
    data = request.get_json(force=True, silent=True) or {}
    clean, error = _clean_panel(data)
    if error:
        return jsonify({"error": error}), 400
    dal.update_panel(panel_id, clean["name"], clean["message_text"], clean["buttons"],
                     1 if data.get("active", 1) in (1, True, "1") else 0, clean["bot_slot"])
    return jsonify({"ok": True})


@app.route("/api/panels/<panel_id>", methods=["DELETE"])
@login_required
def api_delete_panel(panel_id):
    dal.delete_panel(panel_id)
    return jsonify({"ok": True})


# --------------------------------------------------------- api: settings --

@app.route("/api/settings", methods=["GET"])
@login_required
def api_get_settings():
    d = dal.get_all_settings()
    d.pop("dashboard_password_hash", None)  # never leak the hash to the frontend
    d["admin_ids"] = dal.get_admin_ids()
    return jsonify(d)


def _rule_text(max_len, min_len=0):
    def check(v):
        v = str(v).strip()
        return (True, v) if min_len <= len(v) <= max_len else (False, f"Must be {min_len}-{max_len} characters")
    return check


def _rule_flag(v):
    return (True, "1" if str(v).strip() in ("1", "true", "True") else "0") if str(v).strip() in ("0", "1", "true", "false", "True", "False") else (False, "Must be on or off")


_PROVIDERS = ("stripe", "ccbill", "verotel", "paypal")


def _rule_providers(v):
    parts = [p.strip() for p in str(v).split(",") if p.strip()]
    if parts and all(p in _PROVIDERS for p in parts):
        return True, ",".join(dict.fromkeys(parts))
    return False, "Pick at least one payment provider"


def _rule_days(v):
    try:
        n = int(str(v).strip())
    except ValueError:
        return False, "Reminder days must be a number"
    return (True, str(n)) if 1 <= n <= 30 else (False, "Reminder days must be between 1 and 30")


_SETTING_RULES = {                      # the ONLY settings the dashboard may write
    "dashboard_title": _rule_text(80, 1),
    "currency_symbol": _rule_text(8, 1),
    "active_providers": _rule_providers,
    "reminder_days_before": _rule_days,
    "auto_kick_on_expiry": _rule_flag,
    "auto_billing_enabled": _rule_flag,
}


@app.route("/api/settings", methods=["POST"])
@login_required
def api_set_settings():
    data = request.get_json(force=True, silent=True) or {}

    clean = {}
    for key, value in data.items():
        if key not in _SETTING_RULES:
            continue                      # anything not in the allow-list is ignored (e.g. a stale field)
        ok, result = _SETTING_RULES[key](value)
        if not ok:
            return jsonify({"error": result}), 400
        clean[key] = result

    admin_ids = None
    if "admin_ids" in data:
        raw = data["admin_ids"]
        if not isinstance(raw, list) or len(raw) > 50 or not all(str(i).strip().lstrip("-").isdigit() for i in raw):
            return jsonify({"error": "Admin IDs must be a list of numeric Telegram IDs"}), 400
        admin_ids = [int(str(i).strip()) for i in raw]

    # Plan button labels are free text ("1 Month - $25"), so when the currency
    # symbol changes, carry the new symbol into them — otherwise prices on the
    # buttons would keep showing the old currency.
    old_symbol = dal.get_setting("currency_symbol", "$")
    new_symbol = clean.get("currency_symbol")
    if new_symbol and new_symbol != old_symbol and old_symbol:
        for panel in dal.get_panels():
            buttons = panel.get("buttons", [])
            for b in buttons:
                b["text"] = b["text"].replace(old_symbol, new_symbol)
            dal.update_panel(panel["id"], panel["name"], panel["message_text"].replace(old_symbol, new_symbol),
                             buttons, panel.get("active", 1))

    for k, v in clean.items():
        dal.set_setting(k, v)
    if admin_ids is not None:
        dal.set_admin_ids(admin_ids)
    return jsonify({"ok": True})


# ------------------------------------------------------------ api: bans --

@app.route("/api/bans", methods=["GET"])
@login_required
def api_get_bans():
    return jsonify(dal.get_bans())


@app.route("/api/bans", methods=["POST"])
@login_required
def api_ban_user():
    """Ban by Telegram ID (usernames can be changed, IDs can't). The ban holds in EVERY bot:
    it also cancels the person's membership in each bot they're in and, if kick_now is set,
    removes them from each of those channels right away."""
    data = request.get_json(force=True, silent=True) or {}
    tg_id = str(data.get("telegram_user_id", "")).strip()
    if not tg_id.lstrip("-").isdigit():
        return jsonify({"error": "Telegram ID must be a number"}), 400

    already_banned = dal.is_banned(tg_id)
    dal.ban_user(tg_id, str(data.get("reason", ""))[:200])
    memberships = dal.get_subscribers_by_telegram_id(tg_id)

    # Tell them BEFORE any kick, from each bot they know. If a DM fails (bot blocked, never
    # started, ...) we just carry on: the ban always completes. Re-banning someone who is
    # already banned doesn't message them again.
    if not already_banned:
        bots = sorted({int(m.get("bot_slot") or 1) for m in memberships}) or [slot.configured_slots()[0]]
        for n in bots:
            _send_dm(tg_id, "🚫 You have been banned and your access has been removed.", n)

    for m in memberships:
        dal.update_subscriber(m["id"], {"status": "cancelled", "auto_renew": 0})
        if data.get("kick_now"):
            _kick_member(m["id"])
    return jsonify({"ok": True})


@app.route("/api/bans/<telegram_user_id>", methods=["DELETE"])
@login_required
def api_unban_user(telegram_user_id):
    """Unbans. For each bot where the member still has time left on their plan (or lifetime), their
    status goes back to 'active' and they get a Telegram message from that bot with their expiry
    date and a fresh invite link. An already-expired plan is just unbanned.
    auto_renew is deliberately left alone."""
    was_banned = dal.is_banned(telegram_user_id)
    dal.unban_user(telegram_user_id)

    restored = False
    notified = True
    for sub in (dal.get_subscribers_by_telegram_id(telegram_user_id) if was_banned else []):
        if not _has_time_left(sub):
            continue
        dal.update_subscriber(sub["id"], {"status": "active"})
        restored = True
        delivered, link_sent = _notify_unbanned(sub)
        notified = notified and delivered
        dal.update_subscriber(sub["id"], {"link_sent": 1 if link_sent else 0})
    return jsonify({"ok": True, "restored": restored, "notified": restored and notified})


# --------------------------------------------------- api: revenue range --

@app.route("/api/stats/revenue-range")
@login_required
def api_revenue_range():
    """Revenue between two dates, both inclusive (YYYY-MM-DD)."""
    from datetime import datetime, timedelta
    start = request.args.get("start", "")
    end = request.args.get("end", "")
    try:
        start_dt = datetime.strptime(start, "%Y-%m-%d")
        end_dt = datetime.strptime(end, "%Y-%m-%d") + timedelta(days=1)  # make end inclusive
    except ValueError:
        return jsonify({"error": "Use YYYY-MM-DD for both dates"}), 400
    if end_dt <= start_dt:
        return jsonify({"error": "End date must be on or after the start date"}), 400

    with slot.use(_bot_arg()):
        result = dal.get_revenue_for_range(start_dt.isoformat(), end_dt.isoformat())
        result["payments"] = dal.get_payments_for_range(start_dt.isoformat(), end_dt.isoformat())
    result["currency_symbol"] = dal.get_setting("currency_symbol", "$")
    return jsonify(result)


# ---------------------------------------------------- api: send reminders --

def _send_reminder_message(sub):
    """Sends one expiry reminder through the member's own bot. True if Telegram accepted it."""
    token = _bot_token(int(sub.get("bot_slot") or 1))
    if not token:
        return False
    try:
        import asyncio
        from telegram import Bot

        expiry = (sub.get("expiry_date") or "")[:10]
        text = (
            f"⏰ *Reminder:* your *{sub.get('button_text', 'subscription')}* plan "
            f"ends on *{expiry}*.\n\nSend /start to renew and keep your access."
        )

        async def _send():
            await Bot(token=token).send_message(
                chat_id=int(sub["telegram_user_id"]), text=text, parse_mode="Markdown",
            )

        asyncio.run(_send())
        return True
    except Exception as e:
        app.logger.warning("Could not send reminder to %s: %s", sub.get("telegram_user_id"), e)
        return False


@app.route("/api/subscribers/<sub_id>/remind", methods=["POST"])
@login_required
def api_remind_one(sub_id):
    sub = dal.get_subscriber(sub_id)
    if not sub:
        return jsonify({"error": "not found"}), 404
    ok = _send_reminder_message(sub)
    return jsonify({"ok": ok}), (200 if ok else 502)


@app.route("/api/subscribers/remind-expiring", methods=["POST"])
@login_required
def api_remind_expiring():
    """One-time reminder to everyone whose plan ends within the configured
    'reminder days' window (same group the Expiring stat card counts)."""
    days = int(dal.get_setting("reminder_days_before", "3") or 3)
    sent = failed = 0
    for sub in dal.get_expiring_subscribers(days):
        if _send_reminder_message(sub):
            sent += 1
        else:
            failed += 1
    return jsonify({"ok": True, "sent": sent, "failed": failed})


# ------------------------------------------------------ api: bot web link --

_bot_info_cache = {}       # slot -> {"username": ..., "name": ...} fetched from Telegram with the bot's token
_bot_lookup_failed = {}    # slot -> when a lookup last failed (don't hammer Telegram with a bad token)


def _bot_info(n):
    """The real @username and display name of bot `n`, asked from Telegram once and remembered."""
    if n in _bot_info_cache:
        return _bot_info_cache[n]
    token = slot.bot_token(n)
    if not token or time.time() - _bot_lookup_failed.get(n, 0) < 60:
        return None
    try:
        import asyncio
        from telegram import Bot

        async def _me():
            me = await Bot(token=token).get_me()
            return {"username": me.username or "", "name": me.first_name or ""}

        _bot_info_cache[n] = asyncio.run(_me())
        return _bot_info_cache[n]
    except Exception as e:
        _bot_lookup_failed[n] = time.time()
        app.logger.warning("Could not look up the name of bot %s: %s", n, e)
        return None


def _lookup_bot_username(n):
    info = _bot_info(n)
    return info["username"] if info else None


def _bot_label(n):
    """How a bot is shown to people: 'VIP Signals (@vip_signals_bot)'; 'Bot 2' if Telegram can't be asked."""
    info = _bot_info(n)
    if not info or not info["username"]:
        return f"Bot {n}"
    return f"{info['name']} (@{info['username']})" if info["name"] else f"@{info['username']}"


@app.route("/api/bot-link")
@login_required
def api_bot_link():
    """https://t.me/<bot> — drop this on the website: tapping it opens Telegram
    and starts the bot. The username is looked up from the bot's token once.
    ?bot=2 picks the second bot (default: the first)."""
    try:
        n = int(request.args.get("bot", 1))
    except ValueError:
        n = 1
    if n not in slot.configured_slots():
        return jsonify({"error": "Unknown bot"}), 400
    if not _bot_token(n):
        return jsonify({"error": f"{slot.token_env_name(n)} is not set"}), 400
    name = _lookup_bot_username(n)
    if not name:
        return jsonify({"error": "Could not reach Telegram"}), 502
    return jsonify({"username": name, "link": f"https://t.me/{name}"})


# ------------------------------------------------------- api: dev / json --

@app.route("/api/dev/table/<table>")
@login_required
def api_dev_table(table):
    try:
        rows = dal.get_dev_table(table)
    except ValueError:
        return jsonify({"error": "invalid table"}), 400
    for row in rows:                     # the password hash must never leave the server
        if isinstance(row, dict) and row.get("key") == "dashboard_password_hash":
            row["value"] = "<hidden>"
    return jsonify(rows)


@app.route("/checkout/success")
def checkout_success():
    return "<html><body style='font-family:sans-serif;text-align:center;padding:60px'>" \
           "<h2>Payment received</h2><p>You can close this tab and return to Telegram.</p></body></html>"


@app.route("/checkout/cancel")
def checkout_cancel():
    return "<html><body style='font-family:sans-serif;text-align:center;padding:60px'>" \
           "<h2>Payment cancelled</h2><p>No charge was made. Go back to Telegram and /start again to retry.</p></body></html>"


# -------------------------------------------------- stripe webhook (stub) -

@app.route("/webhook/stripe", methods=["POST"])
def stripe_webhook():
    """
    Receives Stripe events. Nothing is trusted until Stripe's signature is verified with
    STRIPE_WEBHOOK_SECRET (otherwise anyone could post a fake "payment" and get free access):
      - no secret configured          -> every request is refused
      - missing / wrong / stale (>5 min) signature -> refused
      - an event we already handled   -> acknowledged, never applied twice
      - a failure while handling it   -> the event is released so Stripe's retry is accepted

    All the purchase logic (new subscriber vs. renewal stacking vs. lifetime) lives in
    dal.apply_purchase; this only reads the plan back out of Stripe metadata and applies it.
    """
    secret = (os.environ.get("STRIPE_WEBHOOK_SECRET") or "").strip()
    if not secret:
        app.logger.error("STRIPE_WEBHOOK_SECRET is not set: refusing every Stripe webhook until it is")
        return jsonify({"error": "webhook not configured"}), 503
    raw = request.get_data()
    try:
        import stripe
        stripe.WebhookSignature.verify_header(
            raw.decode("utf-8"), request.headers.get("Stripe-Signature", ""), secret, tolerance=300)
        payload = json.loads(raw)
    except Exception as e:
        app.logger.warning("Rejected a Stripe webhook (%s)", type(e).__name__)
        return jsonify({"error": "invalid signature"}), 400

    event_id = payload.get("id")
    key = f"stripe:{event_id}" if event_id else None
    if key and not dal.claim_event(key):
        return jsonify({"received": True, "duplicate": True})
    try:
        _handle_stripe_event(payload)
    except Exception:
        if key:
            dal.release_event(key)
        raise
    return jsonify({"received": True})


def _valid_telegram_id(value):
    return str(value or "").strip().lstrip("-").isdigit()


def _stripe_grant_access(session_obj):
    """A paid checkout: create/extend the member in the right bot, record the payment, send the invite."""
    telegram_user_id = str(session_obj.get("client_reference_id") or "").strip()
    if not _valid_telegram_id(telegram_user_id):
        app.logger.warning("Stripe checkout without a valid Telegram id was ignored")
        return
    amount = (session_obj.get("amount_total", 0) or 0) / 100
    metadata = session_obj.get("metadata", {}) or {}
    _use_bot_from_payment(metadata.get("bot_slot"))   # which bot this purchase belongs to

    button_text = str(metadata.get("button_text", "Unknown plan"))[:64]
    duration_type = metadata.get("duration_type", "monthly")
    if duration_type not in _DURATIONS:
        duration_type = "monthly"
    price = float(metadata.get("price", amount) or amount)
    telegram_username = str(metadata.get("telegram_username", ""))[:64]
    custom_days = int(metadata["custom_days"]) if metadata.get("custom_days") else None

    sub_id = dal.apply_purchase(
        telegram_user_id, telegram_username, button_text, duration_type, price, "stripe", custom_days,
        session_obj.get("subscription") or None,
    )
    dal.record_payment_success(telegram_user_id, amount, "stripe", session_obj.get("id", ""), subscriber_id=sub_id)

    sent = _notify_and_invite(telegram_user_id)
    dal.update_subscriber(sub_id, {"link_sent": 1 if sent else 0})


def _handle_stripe_event(payload):
    event_type = payload.get("type", "")
    obj = payload.get("data", {}).get("object", {}) or {}

    if event_type in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
        # slow payment methods complete the checkout BEFORE the money arrives: only grant access
        # once Stripe says it is paid (async_payment_succeeded follows for the slow ones)
        if obj.get("payment_status") in ("paid", "no_payment_required"):
            _stripe_grant_access(obj)
        else:
            app.logger.info("Checkout %s not paid yet, waiting for confirmation", obj.get("id"))

    elif event_type == "invoice.paid":
        # A recurring Stripe subscription charging again. (The very first invoice
        # is already handled by checkout.session.completed above, so skip it.)
        if obj.get("billing_reason") == "subscription_cycle":
            member = _find_member_by_stripe_subscription(obj.get("subscription"))
            if member:
                _apply_renewal(member, (obj.get("amount_paid", 0) or 0) / 100, "stripe", obj.get("id", ""))

    elif event_type == "invoice.payment_failed":
        member = _find_member_by_stripe_subscription(obj.get("subscription"))
        if member:
            dal.record_payment_failed(member["telegram_user_id"], "stripe", "renewal payment failed", subscriber_id=member["id"])

    elif event_type == "checkout.session.async_payment_failed":
        telegram_user_id = str(obj.get("client_reference_id") or "").strip()
        if _valid_telegram_id(telegram_user_id):
            _use_bot_from_payment((obj.get("metadata") or {}).get("bot_slot"))
            existing = dal.get_subscriber_by_telegram_id(telegram_user_id)
            dal.record_payment_failed(telegram_user_id, "stripe", "payment declined",
                                      subscriber_id=existing["id"] if existing else None)


def _use_bot_from_payment(raw_slot):
    """Payment webhooks aren't logged-in dashboard requests: the checkout carries which
    bot it was for (Stripe metadata "bot_slot"; Verotel custom1 "<slot>:<telegram id>").
    Older checkouts have no slot and belong to bot 1."""
    try:
        n = int(raw_slot) if raw_slot not in (None, "") else 1
    except (TypeError, ValueError):
        n = 1
    slot.set_for_request(n if n in slot.configured_slots() else 1)


def _find_member_by_stripe_subscription(subscription_id):
    """Stripe's recurring-invoice events don't say which bot they belong to. A subscription id is
    unique across all bots, so look it up and continue in the bot that owns it."""
    if not subscription_id:
        return None
    member = dal.get_subscriber_by_provider_subscription_id(subscription_id)
    if member:
        slot.set_for_request(int(member.get("bot_slot") or 1))
    return member


def _apply_renewal(member, amount, provider, ref):
    """A recurring charge succeeded: extend their period using the plan they're
    already on. They're already in the group, so no new invite goes out and the
    'link sent' flag stays exactly as it was."""
    keep_link_flag = member.get("link_sent", 0)
    sub_id = dal.apply_purchase(
        member["telegram_user_id"], member.get("telegram_username", ""), member.get("button_text", "Renewal"),
        member.get("duration_type", "monthly"), member.get("price", amount), provider, member.get("custom_days"),
    )
    dal.update_subscriber(sub_id, {"link_sent": keep_link_flag})
    dal.record_payment_success(member["telegram_user_id"], amount, provider, ref, subscriber_id=sub_id)
    return sub_id


def _verotel_signature(params):
    """Same algorithm as bot/bot.py's verotel_signature — duplicated here
    (rather than imported) so the dashboard process and the bot process
    stay independent of each other."""
    parts = [f"{k}={v}" for k, v in sorted(params.items()) if k != "signature"]
    base = VEROTEL_SIGNATURE_KEY + ":" + ":".join(parts)
    return hashlib.sha1(base.encode()).hexdigest()


@app.route("/webhook/verotel", methods=["GET", "POST"])
def verotel_webhook():
    """
    Receives Verotel/CardBilling (FlexPay) postbacks. Verotel sends these
    as a GET (or sometimes POST) request to the Postback URL configured in
    their Control Center for your shop — set it to:
        https://your-domain.com/webhook/verotel

    Every postback carries the same custom1/2/3 fields the checkout link
    was built with (telegram user id, duration type, custom days), plus a
    signature we verify before trusting anything in the request.
    """
    data = request.values.to_dict()
    received_sig = data.pop("signature", "")

    if not VEROTEL_SIGNATURE_KEY or not hmac.compare_digest(_verotel_signature(data), str(received_sig)):
        app.logger.warning("Verotel postback with invalid/missing signature")
        return "invalid signature", 400

    sale_type = data.get("type", "")
    telegram_user_id = data.get("custom1", "unknown")
    if ":" in telegram_user_id:   # "<bot slot>:<telegram id>" (bot 1 sends the plain id, as before)
        slot_part, telegram_user_id = telegram_user_id.split(":", 1)
        _use_bot_from_payment(slot_part)
    else:
        _use_bot_from_payment(1)
    if not _valid_telegram_id(telegram_user_id):
        app.logger.warning("Verotel postback without a valid Telegram id was ignored")
        return "OK"

    # the same sale can be posted more than once: act on each (sale, type) only once
    event_key = f"verotel:{data.get('saleID')}:{sale_type}" if data.get("saleID") else None
    if event_key and not dal.claim_event(event_key):
        return "OK"
    try:
        return _handle_verotel_sale(data, sale_type, telegram_user_id)
    except Exception:
        if event_key:
            dal.release_event(event_key)
        raise


def _handle_verotel_sale(data, sale_type, telegram_user_id):
    telegram_username = ""  # Verotel doesn't carry this back; already on file from the first purchase
    duration_type = data.get("custom2", "monthly")
    custom_days = int(data["custom3"]) if data.get("custom3") else None
    amount = float(data.get("priceAmount", 0) or 0)
    sale_id = data.get("saleID", "")

    # "purchase"/"subscription" = first charge, "rebill" = a recurring
    # subscription auto-charging again — both activate/extend the user
    if sale_type in ("purchase", "subscription", "rebill", "sale"):
        existing = dal.get_subscriber_by_telegram_id(telegram_user_id)
        if sale_type == "rebill" and existing:
            _apply_renewal(existing, amount, "verotel", sale_id)   # already in the group: just extend
        else:
            sub_id = dal.apply_purchase(
                telegram_user_id, telegram_username, data.get("description", "CardBilling plan"),
                duration_type, amount, "verotel", custom_days,
            )
            dal.record_payment_success(telegram_user_id, amount, "verotel", sale_id, subscriber_id=sub_id)
            sent = _notify_and_invite(telegram_user_id)
            dal.update_subscriber(sub_id, {"link_sent": 1 if sent else 0})

    # "cancel"/"stop" = subscription cancelled, "chargeback"/"decline"/"expiry" = failed/ended
    elif sale_type in ("cancel", "stop", "chargeback", "decline", "expiry"):
        existing = dal.get_subscriber_by_telegram_id(telegram_user_id)
        sub_id = existing["id"] if existing else None
        dal.record_payment_failed(telegram_user_id, "verotel", sale_type, subscriber_id=sub_id)

    return "OK"


def _kick_member(sub_id):
    """Removes a member from THEIR bot's group/channel right away (used when an
    admin manually marks someone expired and ticks 'remove now', and on bans)."""
    sub = dal.get_subscriber(sub_id)
    if not sub:
        return
    n = int(sub.get("bot_slot") or 1)
    token, chat_id = _bot_token(n), _group_chat_id(n)
    if not token or not chat_id:
        return
    try:
        import asyncio
        from telegram import Bot

        async def _kick():
            bot = Bot(token=token)
            await bot.ban_chat_member(chat_id=chat_id, user_id=int(sub["telegram_user_id"]))
            await bot.unban_chat_member(chat_id=chat_id, user_id=int(sub["telegram_user_id"]))

        asyncio.run(_kick())
    except Exception as e:
        app.logger.warning("Could not remove %s from group: %s", sub["telegram_user_id"], e)


def _notify_and_invite(telegram_user_id):
    """Sends the user a one-time group invite link once payment is confirmed.
    Returns True if it was actually delivered, False otherwise (this is
    exactly what the dashboard's Link Sent column reflects)."""
    if not _bot_token() or not _group_chat_id():
        return False
    try:
        import asyncio
        from telegram import Bot

        async def _send():
            bot = Bot(token=_bot_token())
            invite = await bot.create_chat_invite_link(chat_id=_group_chat_id(), member_limit=1)
            await bot.send_message(
                chat_id=int(telegram_user_id),
                text=f"✅ *Payment confirmed!*\n\n🎉 Welcome aboard — tap below to join:\n{invite.invite_link}",
                parse_mode="Markdown",
            )

        asyncio.run(_send())
        return True
    except Exception as e:
        app.logger.warning("Could not send invite to %s: %s", telegram_user_id, e)
        return False


# ------------------------------------------------------- api: which bot ----

@app.route("/api/bots")
@login_required
def api_bots():
    """The bots that exist (BOT_TOKEN_1 ... BOT_TOKEN_5 in the environment, plus bots created from the
    dashboard) with their real names (fetched from Telegram) and the channel each one is connected to.
    Also says whether bots can be created from the dashboard and lists requests waiting for the
    owner's confirmation in Telegram."""
    can_create = managed.enabled()
    slots = slot.configured_slots()
    if can_create:                     # with dashboard bot creation, show only bots that actually exist
        slots = [n for n in slots if slot.has_token(n)]
    bots = []
    reg = managed.registry()
    for n in slots:
        info = _bot_info(n) or {"username": "", "name": ""}
        channel = dal.get_channel(n)
        bots.append({
            "slot": n, "username": info["username"], "name": info["name"], "label": _bot_label(n),
            "has_token": slot.has_token(n), "token_env": slot.token_env_name(n),
            "managed": n in reg,
            "channel_id": channel["id"], "channel_name": channel["title"],
        })
    waiting = []
    if can_create:
        waiting = [{"username": v["username"], "name": v["name"], "slot": v["slot"]} for v in managed.pending().values()]
    waiting_approval = []
    if can_create:
        waiting_approval = [{"bot_id": v["bot_id"], "username": v["username"], "name": v["name"]} for v in managed.unclaimed().values()]
    return jsonify({"bots": bots, "can_create": can_create, "pending": waiting,
                    "unclaimed": waiting_approval, "manager": managed.status() if can_create else None,
                    "free_slots": max(0, slot.MAX_SLOTS - len(managed.used_slots())) if can_create else 0})


@app.route("/api/bots/claim", methods=["POST"])
@login_required
def api_bots_claim():
    """The owner approves a bot that was created with another username than the one typed in the
    dashboard (it was changed on Telegram's confirm screen)."""
    data = request.get_json(force=True, silent=True) or {}
    if not managed.enabled():
        return jsonify({"ok": False, "message": "Creating bots from the dashboard is not switched on."})
    try:
        n = managed.claim(int(data.get("bot_id")))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "message": "Pick a bot first."})
    except managed.ManagedError as e:
        return jsonify({"ok": False, "message": str(e)})
    return jsonify({"ok": True, "slot": n, "message": "Bot added. Now press Connect a channel and pick it."})


@app.route("/api/bots/create", methods=["POST"])
@login_required
def api_bots_create():
    """Step 1 of creating a bot from the dashboard: checks the name/username and returns the Telegram
    link the owner opens to confirm. Telegram then creates the bot and the manager process registers it."""
    data = request.get_json(force=True, silent=True) or {}
    if not managed.enabled():
        return jsonify({"ok": False, "status": "manager_disabled",
                        "message": "Creating bots from the dashboard is not switched on. The developer adds "
                                   "MANAGER_BOT_TOKEN to the server's .env file (see the README), then restarts."})
    try:
        req = managed.request_bot(data.get("name"), data.get("username"))
    except managed.ManagedError as e:
        return jsonify({"ok": False, "status": "invalid", "message": str(e)})
    return jsonify({"ok": True, "status": "waiting", "slot": req["slot"], "username": req["username"],
                    "name": req["name"], "link": req["link"],
                    "message": "Open the link and press confirm in Telegram. This page updates by itself."})


# ---------------------------------------------------- api: connect channel --

def _channel_candidates(raw):
    """Turns whatever the admin pasted into the chat ids to try, best guess first.
    Returns (candidates, problem). Accepts -1001234567890, 1001234567890, 1234567890,
    @channelusername and t.me links. A private invite link can't be resolved by a bot."""
    import re
    text = (raw or "").strip()
    m = re.match(r"^(?:https?://)?(?:www\.)?(?:t|telegram)\.me/(.+)$", text, re.I)
    if m:
        path = m.group(1).split("?")[0].strip("/")
        if path.startswith("+") or path.lower().startswith("joinchat"):
            return None, "invite_link"
        parts = path.split("/")
        if parts[0] == "c" and len(parts) > 1 and parts[1].isdigit():
            return ["-100" + parts[1]], None          # t.me/c/<id>/<post> links
        text = "@" + parts[0]
    if text.startswith("@"):
        if re.fullmatch(r"@[A-Za-z][A-Za-z0-9_]{3,31}", text):
            return [text], None
        return None, "invalid"
    if re.fullmatch(r"-?\d{5,}", text):
        digits = text.lstrip("-")
        if text.startswith("-100"):
            return [text], None
        if digits.startswith("100") and len(digits) >= 13:
            return ["-" + digits, "-100" + digits], None   # the minus sign got lost
        return ["-100" + digits, "-" + digits], None       # channel/supergroup first, then an old-style group
    return None, "invalid"


async def _inspect_channel(token, candidates):
    """Asks Telegram, as the bot, what it can see. Returns a dict with a 'status':
    connected | not_admin | not_joined | bad_token (plus channel details)."""
    from telegram import Bot
    from telegram.error import BadRequest, Forbidden, InvalidToken

    bot = Bot(token=token)
    try:
        me = await bot.get_me()
    except InvalidToken:
        return {"status": "bad_token"}

    chat = None
    for candidate in candidates:
        try:
            chat = await bot.get_chat(candidate)
            break
        except (BadRequest, Forbidden):
            continue                      # not found / bot not in it: try the next guess
    if chat is None:
        return {"status": "not_joined"}

    try:
        member = await bot.get_chat_member(chat.id, me.id)
    except (BadRequest, Forbidden):
        return {"status": "not_joined"}

    info = {"channel_id": str(chat.id), "channel_name": chat.title or chat.username or str(chat.id)}
    if member.status in ("administrator", "creator"):
        missing = []
        if member.status == "administrator":
            if not getattr(member, "can_invite_users", False):
                missing.append("Invite users")
            if not getattr(member, "can_restrict_members", False):
                missing.append("Ban users")
        return {"status": "connected", "missing": missing, **info}
    if member.status in ("member", "restricted"):
        return {"status": "not_admin", **info}
    return {"status": "not_joined"}           # left / kicked


@app.route("/api/channel/connect", methods=["POST"])
@login_required
def api_channel_connect():
    """Checks a channel with the chosen bot and, only if that bot is an admin there, saves it as
    that bot's channel. The bot token is read from the server's .env, never from the dashboard."""
    data = request.get_json(force=True, silent=True) or {}
    try:
        n = int(data.get("bot"))
    except (TypeError, ValueError):
        n = 0
    if n not in slot.configured_slots():
        if managed.enabled() and not any(slot.has_token(k) for k in slot.configured_slots()):
            return jsonify({"ok": False, "status": "no_bot", "message": "First create at least one bot to do that.",
                            "hint": "Press \"Create a bot\" at the top of the dashboard."})
        return jsonify({"ok": False, "status": "invalid_bot", "message": "Pick a bot first."})

    env_name = slot.token_env_name(n)
    token = _bot_token(n)
    if not token and managed.enabled() and not any(slot.has_token(k) for k in slot.configured_slots()):
        return jsonify({"ok": False, "status": "no_bot", "message": "First create at least one bot to do that.",
                        "hint": "Press \"Create a bot\" at the top of the dashboard."})
    if not token:
        return jsonify({
            "ok": False, "status": "no_token",
            "message": f"No bot token found. Ask the developer to add {env_name}=<the token from @BotFather> "
                       f"to the server's .env file, then restart the app.",
            "hint": "The token must go in the .env file, never in the dashboard, for security.",
        })

    candidates, problem = _channel_candidates(data.get("channel_id", ""))
    if not candidates:
        message = ("That's a private invite link, and Telegram doesn't let a bot find a channel from it."
                   if problem == "invite_link" else "That doesn't look like a channel ID.")
        return jsonify({"ok": False, "status": "invalid_id", "message": message,
                        "hint": "Paste the numeric channel ID (like -1001234567890, with or without the -100) or the @channelusername."})

    import asyncio
    try:
        result = asyncio.run(_inspect_channel(token, candidates))
    except Exception as e:
        app.logger.warning("Channel check failed: %s", e)
        return jsonify({"ok": False, "status": "error", "message": "Could not reach Telegram. Please try again in a moment."})

    status = result["status"]
    if status == "bad_token":
        return jsonify({"ok": False, "status": "bad_token",
                        "message": f"Telegram rejected the bot token. Ask the developer to check {env_name} in the server's .env file.",
                        "hint": "The token must go in the .env file, never in the dashboard, for security."})
    if status == "not_joined":
        return jsonify({"ok": False, "status": "not_joined", "message": "Bot is not joined and not an admin",
                        "hint": "Add the bot to your channel as an administrator, then press Connect again. Also double-check the channel ID."})
    if status == "not_admin":
        return jsonify({"ok": False, "status": "not_admin", "message": "Bot is joined but not an admin",
                        "channel_name": result["channel_name"],
                        "hint": "Make the bot an administrator of the channel (with the 'Invite users' and 'Ban users' permissions), then press Connect again."})

    for other in slot.configured_slots():     # one channel belongs to one bot
        if other != n and dal.get_channel(other)["id"] == result["channel_id"]:
            return jsonify({"ok": False, "status": "already_used",
                            "message": f"This channel is already connected to {_bot_label(other)}.",
                            "hint": "Each channel can belong to one bot only. Connect a different channel, or connect this one to the other bot."})

    dal.set_channel(n, result["channel_id"], result["channel_name"])
    out = {"ok": True, "status": "connected", "bot": n, "channel_id": result["channel_id"],
           "channel_name": result["channel_name"],
           "message": f"Successfully connected with the channel: {result['channel_name']}"}
    if result["missing"]:
        out["warning"] = ("The bot is an admin but is missing the permission(s): " + ", ".join(result["missing"]) +
                          ". Without them it can't create invite links or remove expired members.")
    return jsonify(out)


# ------------------------------------------------- api: revenue export ------

def _revenue_xlsx(payments, total, count, start, end, symbol, bot_label, bot_names=None):
    import io
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment

    def text(cell, value):
        cell.value = "" if value is None else str(value)
        if cell.data_type == "f":          # never let a value like "=1+1" become a formula
            cell.data_type = "s"

    wb = Workbook()
    ws = wb.active
    ws.title = "Revenue"
    ws["A1"] = "Revenue report" + (f" - {bot_label}" if bot_label else "")
    ws["A1"].font = Font(bold=True, size=14)
    ws["A2"], ws["B2"] = "Period (UTC)", f"{start} to {end}"
    ws["A3"], ws["B3"] = "Payments", count
    ws["A4"], ws["B4"] = "Total", float(total)
    ws["B4"].number_format = '"' + symbol.replace('"', "") + '"#,##0.00'
    for ref in ("A2", "A3", "A4"):
        ws[ref].font = Font(bold=True)
    ws["B2"].alignment = ws["B3"].alignment = ws["B4"].alignment = Alignment(horizontal="left")

    headers = ["Date (UTC)", "Telegram ID", "Username", "Plan", "Amount", "Currency", "Provider"]
    if bot_names:
        headers.append("Bot")
    header_row = 6
    for i, h in enumerate(headers, 1):
        c = ws.cell(row=header_row, column=i, value=h)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="3B3F5C")
    for r, pay in enumerate(payments, header_row + 1):
        text(ws.cell(row=r, column=1), (pay.get("created_at") or "").replace("T", " ")[:16])
        text(ws.cell(row=r, column=2), pay.get("telegram_user_id"))
        text(ws.cell(row=r, column=3), ("@" + pay["telegram_username"]) if pay.get("telegram_username") else "")
        text(ws.cell(row=r, column=4), pay.get("plan"))
        amt = ws.cell(row=r, column=5, value=float(pay.get("amount") or 0))
        amt.number_format = "0.00"
        text(ws.cell(row=r, column=6), pay.get("currency"))
        text(ws.cell(row=r, column=7), pay.get("provider"))
        if bot_names:
            text(ws.cell(row=r, column=8), bot_names.get(pay.get("bot_slot"), f"Bot {pay.get('bot_slot')}"))
    for col, width in zip("ABCDEFGH", (18, 16, 22, 30, 12, 10, 12, 30)):
        ws.column_dimensions[col].width = width
    ws.freeze_panes = ws.cell(row=header_row + 1, column=1)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _revenue_pdf(payments, total, count, start, end, symbol, bot_label, bot_names=None):
    import io
    from datetime import datetime
    from xml.sax.saxutils import escape
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle

    def clean(value):
        # the built-in PDF font is Latin-only: anything else becomes "?" instead of a broken box
        return escape(str("" if value is None else value).encode("cp1252", "replace").decode("cp1252"))

    styles = getSampleStyleSheet()
    cell = ParagraphStyle("cell", parent=styles["Normal"], fontSize=8.5, leading=10.5)
    head = ParagraphStyle("head", parent=cell, textColor=colors.white, fontName="Helvetica-Bold")
    right = ParagraphStyle("right", parent=cell, alignment=2)
    right_head = ParagraphStyle("righthead", parent=head, alignment=2)

    title = "Revenue report" + (f" - {bot_label}" if bot_label else "")
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4), leftMargin=14 * mm, rightMargin=14 * mm,
                            topMargin=14 * mm, bottomMargin=14 * mm, title=title)
    story = [
        Paragraph(clean(title), styles["Title"]),
        Paragraph(f"Period (UTC): {clean(start)} to {clean(end)}", styles["Normal"]),
        Paragraph(f"<b>Total: {clean(symbol)}{total:,.2f}</b> from {count} payment{'s' if count != 1 else ''}", styles["Normal"]),
        Paragraph(f"Generated {datetime.utcnow():%Y-%m-%d %H:%M} UTC", styles["Normal"]),
        Spacer(1, 6 * mm),
    ]
    rows = [[Paragraph(h, right_head if h == "Amount" else head)
             for h in (("Date (UTC)", "Telegram ID", "Username", "Plan", "Amount", "Currency", "Provider")
                       + (("Bot",) if bot_names else ()))]]
    for pay in payments:
        rows.append([
            Paragraph(clean((pay.get("created_at") or "").replace("T", " ")[:16]), cell),
            Paragraph(clean(pay.get("telegram_user_id")), cell),
            Paragraph(clean(("@" + pay["telegram_username"]) if pay.get("telegram_username") else "-"), cell),
            Paragraph(clean(pay.get("plan") or "-"), cell),
            Paragraph(f"{float(pay.get('amount') or 0):,.2f}", right),
            Paragraph(clean(pay.get("currency")), cell),
            Paragraph(clean(pay.get("provider")), cell),
        ] + ([Paragraph(clean(bot_names.get(pay.get("bot_slot"), f"Bot {pay.get('bot_slot')}")), cell)] if bot_names else []))
    if not payments:
        rows.append([Paragraph("No successful payments in this range", cell)] + [""] * (len(rows[0]) - 1))
    widths = [34 * mm, 32 * mm, 40 * mm, 70 * mm, 24 * mm, 20 * mm, 22 * mm]
    if bot_names:
        widths = [32 * mm, 28 * mm, 36 * mm, 52 * mm, 22 * mm, 18 * mm, 20 * mm, 56 * mm]
    table = Table(rows, colWidths=widths, repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#3B3F5C")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F2F3F8")]),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#D0D3E0")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    if not payments:
        table.setStyle(TableStyle([("SPAN", (0, 1), (-1, 1))]))   # one wide "nothing here" row
    story.append(table)

    def footer(canvas, d):
        canvas.setFont("Helvetica", 8)
        canvas.drawRightString(landscape(A4)[0] - 14 * mm, 8 * mm, f"Page {d.page}")

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()


@app.route("/api/revenue/export")
@login_required
def api_revenue_export():
    """The revenue page's table as an Excel or PDF file. Same dates, same rows, same
    total as /api/stats/revenue-range, for the currently selected bot."""
    from datetime import datetime, timedelta
    from flask import Response
    start = request.args.get("start", "")
    end = request.args.get("end", "")
    fmt = request.args.get("format", "xlsx").lower()
    try:
        start_dt = datetime.strptime(start, "%Y-%m-%d")
        end_dt = datetime.strptime(end, "%Y-%m-%d") + timedelta(days=1)  # make end inclusive
    except ValueError:
        return jsonify({"error": "Use YYYY-MM-DD for both dates"}), 400
    if end_dt <= start_dt:
        return jsonify({"error": "End date must be on or after the start date"}), 400
    if fmt not in ("xlsx", "pdf"):
        return jsonify({"error": "format must be xlsx or pdf"}), 400

    bot = _bot_arg()
    with slot.use(bot):
        summary = dal.get_revenue_for_range(start_dt.isoformat(), end_dt.isoformat())
        payments = dal.get_payments_for_range(start_dt.isoformat(), end_dt.isoformat())
    symbol = dal.get_setting("currency_symbol", "$")
    multi = len(slot.configured_slots()) > 1
    bot_names = {n: _bot_label(n) for n in slot.configured_slots()} if (multi and not bot) else None
    build = _revenue_xlsx if fmt == "xlsx" else _revenue_pdf
    try:
        body = build(payments, summary["revenue"], summary["count"], start, end, symbol,
                     _bot_label(bot) if (multi and bot) else "", bot_names)
    except ImportError:
        return jsonify({"error": "Exporting needs two extra packages (openpyxl and reportlab). "
                                 "Ask the developer to run: pip install -r requirements.txt, then restart the dashboard."}), 500
    name = f"revenue_{'bot' + str(bot) + '_' if (multi and bot) else ''}{start}_to_{end}.{fmt}"
    mime = ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if fmt == "xlsx"
            else "application/pdf")
    return Response(body, mimetype=mime, headers={"Content-Disposition": f'attachment; filename="{name}"'})


def _send_dm(telegram_user_id, text, n):
    """Best-effort plain-text DM through bot `n`. Never raises; True if Telegram accepted it."""
    token = _bot_token(n)
    if not token:
        return False
    try:
        import asyncio
        from telegram import Bot

        async def _send():
            await Bot(token=token).send_message(chat_id=int(telegram_user_id), text=text)

        asyncio.run(_send())
        return True
    except Exception as e:
        app.logger.warning("Could not DM %s: %s", telegram_user_id, e)
        return False


def _has_time_left(sub):
    """True if the plan hasn't expired yet. Lifetime plans expire in 2126, so they count."""
    from datetime import datetime
    return bool(sub.get("expiry_date")) and sub["expiry_date"] > datetime.utcnow().isoformat()


def _expiry_label(sub):
    expiry = sub.get("expiry_date") or ""
    return "lifetime" if expiry[:4] >= "2100" else expiry[:10]


def _notify_unbanned(sub):
    """DMs an unbanned member their expiry date plus a fresh one-time invite link, through the
    bot (and to the channel) their membership belongs to. Returns (message_delivered,
    invite_link_included). If the invite link can't be created (no channel connected / bot not
    admin) the message still goes out without it."""
    n = int(sub.get("bot_slot") or 1)
    token, chat_id = _bot_token(n), _group_chat_id(n)
    if not token:
        return False, False
    plan = sub.get("button_text") or "subscription"
    if _expiry_label(sub) == "lifetime":
        status_line = f"Your {plan} plan is active (lifetime access)."
    else:
        status_line = f"Your {plan} plan is active until {_expiry_label(sub)}."
    try:
        import asyncio
        from telegram import Bot

        async def _send():
            bot = Bot(token=token)
            link = None
            if chat_id:
                try:
                    invite = await bot.create_chat_invite_link(chat_id=chat_id, member_limit=1)
                    link = invite.invite_link
                except Exception as e:
                    app.logger.warning("Could not create invite for unbanned %s: %s", sub["telegram_user_id"], e)
            text = f"✅ You have been unbanned.\n\n{status_line}"
            if link:
                text += f"\n\n🎉 Tap below to rejoin:\n{link}"
            await bot.send_message(chat_id=int(sub["telegram_user_id"]), text=text)
            return link is not None

        return True, asyncio.run(_send())
    except Exception as e:
        app.logger.warning("Could not notify unbanned %s: %s", sub.get("telegram_user_id"), e)
        return False, False


# ---------------------------------------------------------- api: broadcast --
# The dashboard only QUEUES broadcasts here. The bot's job queue (bot/bot.py,
# process_broadcasts, every 60 s) does the actual sending, never this web request.

BROADCAST_AUDIENCES = ("active", "expired", "all")
BROADCAST_MEDIA_TYPES = ("photo", "video", "document")
BROADCAST_MAX_BYTES = 50 * 1024 * 1024          # Telegram bot upload limit
BROADCAST_PHOTO_MAX_BYTES = 10 * 1024 * 1024    # Telegram limit for sendPhoto
BROADCAST_TEXT_MAX = 4096
BROADCAST_CAPTION_MAX = 1024                    # caption limit when media is attached


def _broadcast_media_path(media_file):
    return os.path.join(dal.BROADCAST_MEDIA_DIR, os.path.basename(media_file or ""))


def _delete_broadcast_media(broadcast):
    if broadcast and broadcast.get("media_file"):
        try:
            os.remove(_broadcast_media_path(broadcast["media_file"]))
        except OSError:
            pass


@app.route("/api/broadcasts/audience-count")
@login_required
def api_broadcast_audience_count():
    audience = request.args.get("audience", "")
    if audience not in BROADCAST_AUDIENCES:
        return jsonify({"error": "Pick an audience"}), 400
    bot = _bot_arg() or 1
    with slot.use(bot):
        return jsonify({"count": len(dal.get_broadcast_recipients(audience))})


@app.route("/api/broadcasts", methods=["GET"])
@login_required
def api_list_broadcasts():
    rows = dal.get_broadcasts(30)
    for r in rows:
        r.pop("media_file", None)   # internal storage name, not for the browser
    return jsonify(rows)


@app.route("/api/broadcasts", methods=["POST"])
@login_required
def api_create_broadcast():
    from datetime import datetime, timezone
    import uuid
    from werkzeug.utils import secure_filename

    # refuse obviously oversized uploads before reading the body
    if (request.content_length or 0) > BROADCAST_MAX_BYTES + 2 * 1024 * 1024:
        return jsonify({"error": "File is too large (max 50 MB)"}), 413

    message = (request.form.get("message") or "").strip()
    audience = request.form.get("audience", "")
    mode = request.form.get("mode", "now")
    media_type = request.form.get("media_type", "")
    upload = request.files.get("file")
    has_media = bool(upload and upload.filename)
    try:
        bot = int(request.form.get("bot") or 1)
    except ValueError:
        bot = 0
    if bot not in slot.configured_slots():
        return jsonify({"error": "Pick which bot sends this"}), 400

    if audience not in BROADCAST_AUDIENCES:
        return jsonify({"error": "Pick an audience"}), 400
    if mode not in ("now", "schedule"):
        return jsonify({"error": "Invalid send mode"}), 400
    if not message and not has_media:
        return jsonify({"error": "Write a message or attach a file"}), 400
    if has_media and media_type not in BROADCAST_MEDIA_TYPES:
        return jsonify({"error": "Pick how to send the file (photo, video or document)"}), 400
    if has_media and len(message) > BROADCAST_CAPTION_MAX:
        return jsonify({"error": f"With a file attached the message is its caption: max {BROADCAST_CAPTION_MAX} characters"}), 400
    if len(message) > BROADCAST_TEXT_MAX:
        return jsonify({"error": f"Message is too long (max {BROADCAST_TEXT_MAX} characters)"}), 400

    now = datetime.utcnow()
    if mode == "schedule":
        raw = (request.form.get("scheduled_at") or "").strip()
        try:
            when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return jsonify({"error": "Pick a valid date and time"}), 400
        if when.tzinfo:
            when = when.astimezone(timezone.utc).replace(tzinfo=None)
        if (now - when).total_seconds() > 60:
            return jsonify({"error": "Pick a time in the future"}), 400
        scheduled_at = when.isoformat()
    else:
        with slot.use(bot):
            nobody = not dal.get_broadcast_recipients(audience)
        if nobody:
            return jsonify({"error": "There is nobody in that audience to send to"}), 400
        scheduled_at = now.isoformat()

    media_file = media_name = None
    if has_media:
        os.makedirs(dal.BROADCAST_MEDIA_DIR, exist_ok=True)
        media_name = secure_filename(upload.filename) or "file"
        media_file = uuid.uuid4().hex + os.path.splitext(media_name)[1].lower()[:10]
        path = _broadcast_media_path(media_file)
        size = 0
        with open(path, "wb") as out:
            while True:
                chunk = upload.stream.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > BROADCAST_MAX_BYTES:
                    break
                out.write(chunk)
        problem = None
        if size > BROADCAST_MAX_BYTES:
            problem = ("File is too large (max 50 MB)", 413)
        elif size == 0:
            problem = ("The file is empty", 400)
        elif media_type == "photo" and size > BROADCAST_PHOTO_MAX_BYTES:
            problem = ("Photos can be 10 MB at most. Send it as a document instead", 400)
        if problem:
            os.remove(path)
            return jsonify({"error": problem[0]}), problem[1]

    try:
        new_id = dal.create_broadcast(message, media_type if has_media else None,
                                      media_file, media_name, audience, scheduled_at, bot)
    except Exception:
        if media_file:
            try:
                os.remove(_broadcast_media_path(media_file))
            except OSError:
                pass
        raise
    return jsonify({"ok": True, "id": new_id, "scheduled_at": scheduled_at})


@app.route("/api/broadcasts/<broadcast_id>/cancel", methods=["POST"])
@login_required
def api_cancel_broadcast(broadcast_id):
    try:
        broadcast = dal.get_broadcast(broadcast_id)
    except ValueError:
        broadcast = None
    if not broadcast:
        return jsonify({"error": "not found"}), 404
    if not dal.cancel_broadcast(broadcast_id):
        return jsonify({"error": "It has already started or finished, so it can't be cancelled"}), 409
    _delete_broadcast_media(broadcast)
    return jsonify({"ok": True})


if __name__ == "__main__":
    # Local testing only (loopback, never debug mode). Production runs under gunicorn: see the Dockerfile.
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", 5000)), debug=False)
