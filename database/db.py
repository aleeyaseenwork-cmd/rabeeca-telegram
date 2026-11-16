"""
SQLite backend (default). Implements the same function interface as
database/db_mongo.py so database/dal.py can switch between them.

One subscriber row per Telegram user (not one row per purchase). Buying
again while already active extends the existing expiry date (stacking);
buying again after expiry starts a fresh period from now. Lifetime
purchases always win outright.
"""
import sqlite3
import json
import os
from datetime import datetime, timedelta

from database import slot as _slot

# One database for every bot. DATA_DIR (set in the Docker image) moves it onto the persistent volume;
# without it the file stays exactly where it always was, next to this module.
DB_PATH = os.path.join(os.environ.get("DATA_DIR") or os.path.dirname(__file__), "data.db")

DURATION_DAYS = {"weekly": 7, "monthly": 30, "quarterly": 90, "semiannual": 180, "yearly": 365, "onetime": 36500}  # ~100yr for lifetime
LIFETIME_EXPIRY = (datetime(2126, 1, 1)).isoformat()


def get_conn():
    conn = sqlite3.connect(DB_PATH, timeout=15)   # the dashboard and the bots share this file: wait, don't fail
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


def _bot_filter(prefix=""):
    """(" AND bot_slot = ?", [n]) when working for one bot, ("", []) for the dashboard's all-bots view."""
    n = _slot.get()
    return (f" AND {prefix}bot_slot = ?", [n]) if n else ("", [])


def _add_column_if_missing(conn, table, col_def):
    col_name = col_def.split()[0]
    existing = [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    if col_name not in existing:
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_def}")
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e).lower():   # another process added it a moment ago: fine
                raise


_SUBSCRIBER_COLUMNS = [
    "id", "telegram_user_id", "telegram_username", "panel_id", "button_text", "duration_type", "price",
    "currency", "status", "auto_renew", "start_date", "expiry_date", "provider", "purchase_count",
    "link_sent", "created_at", "custom_days", "provider_subscription_id", "cancelled", "bot_slot",
]


def _subscribers_ddl(name):
    """One row per person PER BOT: the same Telegram user can hold a membership in each bot."""
    return f"""
    CREATE TABLE {name} (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        telegram_user_id TEXT NOT NULL,
        telegram_username TEXT,
        panel_id INTEGER,
        button_text TEXT,
        duration_type TEXT,
        price REAL,
        currency TEXT DEFAULT 'USD',
        status TEXT DEFAULT 'active',
        auto_renew INTEGER DEFAULT 0,
        start_date TEXT,
        expiry_date TEXT,
        provider TEXT DEFAULT 'stripe',
        purchase_count INTEGER DEFAULT 0,
        link_sent INTEGER DEFAULT 0,
        created_at TEXT NOT NULL,
        custom_days INTEGER,
        provider_subscription_id TEXT,
        cancelled INTEGER DEFAULT 0,
        bot_slot INTEGER NOT NULL DEFAULT 1,
        FOREIGN KEY (panel_id) REFERENCES panels(id),
        UNIQUE (telegram_user_id, bot_slot)
    )"""


def _subscribers_need_rebuild(conn):
    """(needs_rebuild, existing_column_names) for the subscribers table as it is right now."""
    existing = [r[1] for r in conn.execute("PRAGMA table_info(subscribers)").fetchall()]
    single_unique = False
    for idx in conn.execute("PRAGMA index_list(subscribers)").fetchall():
        if idx["unique"]:
            cols = [r["name"] for r in conn.execute(f"PRAGMA index_info({idx['name']})").fetchall()]
            if cols == ["telegram_user_id"]:
                single_unique = True
    return (single_unique or "bot_slot" not in existing), existing


def _migrate_subscribers_multibot(conn):
    """Older databases declared telegram_user_id UNIQUE on its own, which would stop the same
    person from joining two bots. SQLite can only change that by rebuilding the table, so this:
    backs the database file up first, copies every row (ids kept, so payments still link),
    tags them all as bot 1, checks the row count, and rolls back on any mismatch.
    The dashboard and the bots all start up together, so the decision is re-checked while
    holding the write lock: whoever gets there second finds it already done and does nothing."""
    needed, existing = _subscribers_need_rebuild(conn)
    if not needed:
        return False                                  # already on the new layout

    conn.commit()
    backup = DB_PATH + ".before-multibot.bak"
    if not os.path.exists(backup):
        src = sqlite3.connect(DB_PATH)
        dst = sqlite3.connect(backup)
        src.backup(dst)
        dst.close()
        src.close()

    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        needed, existing = _subscribers_need_rebuild(conn)   # re-check now that we hold the lock
        if not needed:
            conn.rollback()
            return False
        before = conn.execute("SELECT COUNT(*) FROM subscribers").fetchone()[0]
        conn.execute("DROP TABLE IF EXISTS subscribers_new")
        conn.execute(_subscribers_ddl("subscribers_new"))
        copy = [c for c in _SUBSCRIBER_COLUMNS if c in existing and c != "bot_slot"]
        cols_sql = ", ".join(copy)
        bot_expr = "COALESCE(bot_slot, 1)" if "bot_slot" in existing else "1"
        conn.execute(f"INSERT INTO subscribers_new ({cols_sql}, bot_slot) SELECT {cols_sql}, {bot_expr} FROM subscribers")
        after = conn.execute("SELECT COUNT(*) FROM subscribers_new").fetchone()[0]
        if after != before:
            raise RuntimeError(f"multi-bot migration copied {after} of {before} members; rolled back")
        conn.execute("DROP TABLE subscribers")
        conn.execute("ALTER TABLE subscribers_new RENAME TO subscribers")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
    return True


def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = get_conn()
    conn.execute("PRAGMA journal_mode = WAL")        # lets the dashboard and the bots write at the same time
    c = conn.cursor()

    c.execute("""
    CREATE TABLE IF NOT EXISTS panels (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        message_text TEXT NOT NULL,
        buttons_json TEXT NOT NULL,
        active INTEGER DEFAULT 1,
        created_at TEXT NOT NULL,
        bot_slot INTEGER NOT NULL DEFAULT 1
    )
    """)
    _add_column_if_missing(conn, "panels", "bot_slot INTEGER NOT NULL DEFAULT 1")

    c.execute(_subscribers_ddl("subscribers").replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS", 1))
    # migration for databases created before these columns existed
    _add_column_if_missing(conn, "subscribers", "purchase_count INTEGER DEFAULT 0")
    _add_column_if_missing(conn, "subscribers", "link_sent INTEGER DEFAULT 0")
    _add_column_if_missing(conn, "subscribers", "custom_days INTEGER")
    _add_column_if_missing(conn, "subscribers", "provider_subscription_id TEXT")
    _add_column_if_missing(conn, "subscribers", "cancelled INTEGER DEFAULT 0")
    _migrate_subscribers_multibot(conn)
    c.execute("CREATE INDEX IF NOT EXISTS idx_subscribers_bot ON subscribers (bot_slot)")

    c.execute("""
    CREATE TABLE IF NOT EXISTS bans (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        telegram_user_id TEXT UNIQUE NOT NULL,
        reason TEXT,
        banned_at TEXT NOT NULL
    )
    """)

    c.execute("""
    CREATE TABLE IF NOT EXISTS payments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        subscriber_id INTEGER,
        telegram_user_id TEXT,
        amount REAL,
        currency TEXT DEFAULT 'USD',
        status TEXT NOT NULL,
        failure_reason TEXT,
        provider TEXT DEFAULT 'stripe',
        provider_ref TEXT,
        created_at TEXT NOT NULL,
        bot_slot INTEGER NOT NULL DEFAULT 1,
        FOREIGN KEY (subscriber_id) REFERENCES subscribers(id)
    )
    """)
    _add_column_if_missing(conn, "payments", "bot_slot INTEGER NOT NULL DEFAULT 1")

    # payment-provider events we already acted on, so a retried webhook can never grant twice
    c.execute("""
    CREATE TABLE IF NOT EXISTS processed_events (
        event_id TEXT PRIMARY KEY,
        created_at TEXT NOT NULL
    )
    """)
    c.execute("DELETE FROM processed_events WHERE created_at < ?",
              ((datetime.utcnow() - timedelta(days=45)).isoformat(),))

    c.execute("""
    CREATE TABLE IF NOT EXISTS broadcasts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        message_text TEXT,
        media_type TEXT,
        media_file TEXT,
        media_name TEXT,
        audience TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'scheduled',
        scheduled_at TEXT NOT NULL,
        started_at TEXT,
        finished_at TEXT,
        total INTEGER DEFAULT 0,
        sent_count INTEGER DEFAULT 0,
        failed_count INTEGER DEFAULT 0,
        error TEXT,
        created_at TEXT NOT NULL,
        bot_slot INTEGER NOT NULL DEFAULT 1
    )
    """)
    _add_column_if_missing(conn, "broadcasts", "bot_slot INTEGER NOT NULL DEFAULT 1")

    c.execute("""
    CREATE TABLE IF NOT EXISTS admins (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        telegram_admin_id TEXT UNIQUE NOT NULL
    )
    """)

    c.execute("""
    CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value TEXT
    )
    """)

    defaults = {
        "dashboard_title": "Subscription Dashboard",
        "currency_symbol": "$",
        "active_providers": "stripe",
        "reminder_days_before": "3",
        "auto_kick_on_expiry": "0",
        "auto_billing_enabled": "1",
        "group_chat_id": "",
    }
    for k, v in defaults.items():
        c.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))
    conn.commit()

    c.execute("SELECT COUNT(*) as n FROM panels")
    if c.fetchone()["n"] == 0:
        default_buttons = [
            {"text": "1 Week - $9", "price": 9, "duration_type": "weekly"},
            {"text": "1 Month - $25", "price": 25, "duration_type": "monthly"},
            {"text": "Lifetime - $79", "price": 79, "duration_type": "onetime"},
        ]
        c.execute(
            "INSERT INTO panels (name, message_text, buttons_json, active, created_at) VALUES (?, ?, ?, 1, ?)",
            ("Default Panel", "Welcome! Choose a plan below to get access.",
             json.dumps(default_buttons), datetime.utcnow().isoformat()),
        )
        conn.commit()

    conn.close()


# ------------------------------------------------------------- settings --

def get_setting(key, default=None):
    conn = get_conn()
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    conn.close()
    return row["value"] if row else default


def set_setting(key, value):
    conn = get_conn()
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    conn.commit()
    conn.close()


def get_all_settings():
    conn = get_conn()
    rows = conn.execute("SELECT key, value FROM settings").fetchall()
    conn.close()
    return {r["key"]: r["value"] for r in rows}


def get_admin_ids():
    conn = get_conn()
    rows = conn.execute("SELECT telegram_admin_id FROM admins").fetchall()
    conn.close()
    return [r["telegram_admin_id"] for r in rows]


def set_admin_ids(ids_list):
    conn = get_conn()
    conn.execute("DELETE FROM admins")
    for aid in ids_list:
        aid = str(aid).strip()
        if aid:
            conn.execute("INSERT OR IGNORE INTO admins (telegram_admin_id) VALUES (?)", (aid,))
    conn.commit()
    conn.close()


# --------------------------------------------------------------- stats ---

def get_stats():
    cond, params = _bot_filter()
    conn = get_conn()
    total_revenue = conn.execute(
        "SELECT COALESCE(SUM(amount),0) as total FROM payments WHERE status='successful'" + cond, params
    ).fetchone()["total"]
    month_start = datetime.utcnow().replace(day=1).isoformat()
    month_revenue = conn.execute(
        "SELECT COALESCE(SUM(amount),0) as total FROM payments WHERE status='successful' AND created_at >= ?" + cond,
        [month_start] + params,
    ).fetchone()["total"]
    active_subs = conn.execute(
        "SELECT COUNT(*) as n FROM subscribers WHERE status='active'" + cond, params).fetchone()["n"]
    soon = (datetime.utcnow() + timedelta(days=3)).isoformat()
    expiring_soon = conn.execute(
        "SELECT COUNT(*) as n FROM subscribers WHERE status='active' AND expiry_date <= ? AND expiry_date IS NOT NULL" + cond,
        [soon] + params,
    ).fetchone()["n"]
    conn.close()
    return {
        "total_revenue": total_revenue,
        "month_revenue": month_revenue,
        "active_subs": active_subs,
        "expiring_soon": expiring_soon,
    }


# ---------------------------------------------------------- subscribers --

def _row_with_last_payment(conn, row):
    d = dict(row)
    p = conn.execute(
        "SELECT status, failure_reason FROM payments WHERE subscriber_id = ? ORDER BY created_at DESC LIMIT 1",
        (d["id"],),
    ).fetchone()
    d["last_payment_status"] = p["status"] if p else None
    d["last_failure_reason"] = p["failure_reason"] if p else None
    d["id"] = str(d["id"])
    return d


def get_subscriber(sub_id):
    conn = get_conn()
    row = conn.execute("SELECT * FROM subscribers WHERE id = ?", (int(sub_id),)).fetchone()
    if not row:
        conn.close()
        return None
    d = _row_with_last_payment(conn, row)
    conn.close()
    return d


def get_subscriber_by_telegram_id(telegram_user_id):
    """This person's membership in the current bot (in the all-bots view: their first one)."""
    cond, params = _bot_filter()
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM subscribers WHERE telegram_user_id = ?" + cond + " ORDER BY id LIMIT 1",
        [str(telegram_user_id)] + params,
    ).fetchone()
    if not row:
        conn.close()
        return None
    d = _row_with_last_payment(conn, row)
    conn.close()
    return d


def get_subscribers_by_telegram_id(telegram_user_id):
    """Every membership this person has (one per bot) within the current scope."""
    cond, params = _bot_filter()
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM subscribers WHERE telegram_user_id = ?" + cond + " ORDER BY id",
        [str(telegram_user_id)] + params,
    ).fetchall()
    out = [_row_with_last_payment(conn, r) for r in rows]
    conn.close()
    return out


# kept for backward compatibility with any code still calling it; now just
# an alias since there is at most one (pending-or-not) row per user
def get_subscriber_by_provider_subscription_id(provider_subscription_id):
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM subscribers WHERE provider_subscription_id = ?", (str(provider_subscription_id),)
    ).fetchone()
    if not row:
        conn.close()
        return None
    d = _row_with_last_payment(conn, row)
    conn.close()
    return d


def get_latest_pending_subscriber(telegram_user_id):
    return get_subscriber_by_telegram_id(telegram_user_id)


def get_subscribers(status="", pay_status="", search="", page=1, page_size=30):
    cond, params = _bot_filter()
    query = "SELECT * FROM subscribers WHERE 1=1" + cond
    if status:
        query += " AND status = ?"
        params.append(status)
    if search:
        query += " AND (telegram_username LIKE ? OR telegram_user_id LIKE ?)"
        params += [f"%{search}%", f"%{search}%"]

    conn = get_conn()
    rows = [_row_with_last_payment(conn, r) for r in conn.execute(query, params).fetchall()]
    conn.close()

    if pay_status:
        rows = [r for r in rows if r.get("last_payment_status") == pay_status]

    total = len(rows)
    start = (page - 1) * page_size
    return {"rows": rows[start:start + page_size], "total": total}


def update_subscriber(sub_id, fields):
    allowed = ["status", "auto_renew", "expiry_date", "telegram_username", "link_sent",
               "button_text", "duration_type", "price", "purchase_count", "custom_days", "cancelled"]
    fields = {k: v for k, v in fields.items() if k in allowed}
    if not fields:
        return False
    set_clause = ", ".join(f"{k} = ?" for k in fields)
    conn = get_conn()
    conn.execute(f"UPDATE subscribers SET {set_clause} WHERE id = ?", list(fields.values()) + [int(sub_id)])
    conn.commit()
    conn.close()
    return True


def set_all_auto_renew(value):
    conn = get_conn()
    conn.execute("UPDATE subscribers SET auto_renew = ?", (1 if value else 0,))
    conn.commit()
    conn.close()


def delete_subscriber(sub_id):
    conn = get_conn()
    conn.execute("DELETE FROM payments WHERE subscriber_id = ?", (int(sub_id),))
    conn.execute("DELETE FROM subscribers WHERE id = ?", (int(sub_id),))
    conn.commit()
    conn.close()


def export_subscribers(status="", pay_status="", search=""):
    result = get_subscribers(status, pay_status, search, page=1, page_size=10**9)
    return result["rows"]


def apply_purchase(telegram_user_id, telegram_username, button_text, duration_type, price, provider, custom_days=None, provider_subscription_id=None):
    """
    The one place purchase logic happens. Creates the member's row (for the current bot) on a
    first-ever purchase, or extends/stacks the existing one on a renewal:
    - lifetime (onetime) always wins outright, regardless of prior state
    - buying again while still active extends the current expiry forward
    - buying again after expiry (or first time) starts fresh from now
    - duration_type "custom" uses custom_days instead of the fixed table
    The same person can be a member of several bots: each bot has its own row.
    Returns the subscriber's id (str).
    """
    days = custom_days if (duration_type == "custom" and custom_days) else DURATION_DAYS.get(duration_type, 30)
    now = datetime.utcnow()
    bot = _slot.get() or 1
    with _slot.use(bot):
        existing = get_subscriber_by_telegram_id(telegram_user_id)

    if duration_type == "onetime":
        new_expiry = LIFETIME_EXPIRY
    elif existing and existing.get("expiry_date") and existing["expiry_date"] > now.isoformat() and existing["status"] == "active":
        base = datetime.fromisoformat(existing["expiry_date"])
        new_expiry = (base + timedelta(days=days)).isoformat()
    else:
        new_expiry = (now + timedelta(days=days)).isoformat()

    conn = get_conn()
    if existing:
        conn.execute(
            "UPDATE subscribers SET telegram_username=?, button_text=?, duration_type=?, custom_days=?, price=?, "
            "status='active', expiry_date=?, provider=?, provider_subscription_id=COALESCE(?, provider_subscription_id), "
            "auto_renew=CASE WHEN ? IS NOT NULL THEN 1 ELSE auto_renew END, "
            "cancelled=CASE WHEN ? IS NOT NULL THEN 0 ELSE cancelled END, "
            "purchase_count=purchase_count+1, link_sent=0 "
            "WHERE telegram_user_id=? AND bot_slot=?",
            (telegram_username or "", button_text, duration_type, custom_days, price, new_expiry, provider,
             provider_subscription_id, provider_subscription_id, provider_subscription_id, str(telegram_user_id), bot),
        )
        sub_id = existing["id"]
    else:
        cur = conn.execute(
            "INSERT INTO subscribers (telegram_user_id, telegram_username, panel_id, button_text, "
            "duration_type, custom_days, price, status, auto_renew, start_date, expiry_date, provider, "
            "provider_subscription_id, purchase_count, link_sent, created_at, bot_slot) "
            "VALUES (?, ?, NULL, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, 1, 0, ?, ?)",
            (str(telegram_user_id), telegram_username or "", button_text, duration_type, custom_days, price,
             1 if provider_subscription_id else 0,
             now.isoformat(), new_expiry, provider, provider_subscription_id, now.isoformat(), bot),
        )
        sub_id = str(cur.lastrowid)
    conn.commit()
    conn.close()
    return sub_id


# kept for compatibility; no longer used by bot.py (see apply_purchase)
def create_pending_subscriber(telegram_user_id, telegram_username, panel_id, button_text, duration_type, price, provider):
    return apply_purchase(telegram_user_id, telegram_username, button_text, duration_type, price, provider)


# ---------------------------------------------------------------- panels --

def get_panels():
    cond, params = _bot_filter()
    conn = get_conn()
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM panels WHERE 1=1" + cond + " ORDER BY created_at DESC", params).fetchall()]
    conn.close()
    for r in rows:
        r["buttons"] = json.loads(r["buttons_json"])
        r["id"] = str(r["id"])
    return rows


def get_active_panel():
    """The plans this bot shows (each bot has its own active panel)."""
    cond, params = _bot_filter()
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM panels WHERE active = 1" + cond + " ORDER BY created_at DESC LIMIT 1", params).fetchone()
    conn.close()
    if not row:
        return None
    d = dict(row)
    d["buttons"] = json.loads(d["buttons_json"])
    d["id"] = str(d["id"])
    return d


def create_panel(name, message_text, buttons, bot_slot=None):
    conn = get_conn()
    conn.execute(
        "INSERT INTO panels (name, message_text, buttons_json, active, created_at, bot_slot) VALUES (?, ?, ?, 1, ?, ?)",
        (name, message_text, json.dumps(buttons), datetime.utcnow().isoformat(), int(bot_slot or _slot.get() or 1)),
    )
    conn.commit()
    conn.close()


def update_panel(panel_id, name, message_text, buttons, active=1, bot_slot=None):
    conn = get_conn()
    conn.execute(
        "UPDATE panels SET name=?, message_text=?, buttons_json=?, active=? WHERE id=?",
        (name, message_text, json.dumps(buttons), active, int(panel_id)),
    )
    if bot_slot:
        conn.execute("UPDATE panels SET bot_slot=? WHERE id=?", (int(bot_slot), int(panel_id)))
    conn.commit()
    conn.close()


def delete_panel(panel_id):
    conn = get_conn()
    conn.execute("DELETE FROM panels WHERE id=?", (int(panel_id),))
    conn.commit()
    conn.close()


# -------------------------------------------------------------- payments --

def _payment_bot(conn, subscriber_id):
    """A payment belongs to its member's bot (falling back to the current bot)."""
    if subscriber_id:
        row = conn.execute("SELECT bot_slot FROM subscribers WHERE id = ?", (int(subscriber_id),)).fetchone()
        if row:
            return row["bot_slot"]
    return _slot.get() or 1


def record_payment_success(telegram_user_id, amount, provider, provider_ref, subscriber_id=None):
    conn = get_conn()
    conn.execute(
        "INSERT INTO payments (subscriber_id, telegram_user_id, amount, status, provider, provider_ref, created_at, bot_slot) "
        "VALUES (?, ?, ?, 'successful', ?, ?, ?, ?)",
        (subscriber_id, telegram_user_id, amount, provider, provider_ref, datetime.utcnow().isoformat(),
         _payment_bot(conn, subscriber_id)),
    )
    conn.commit()
    conn.close()


def record_payment_failed(telegram_user_id, provider, failure_reason, subscriber_id=None):
    conn = get_conn()
    conn.execute(
        "INSERT INTO payments (subscriber_id, telegram_user_id, status, failure_reason, provider, created_at, bot_slot) "
        "VALUES (?, ?, 'failed', ?, ?, ?, ?)",
        (subscriber_id, telegram_user_id, failure_reason, provider, datetime.utcnow().isoformat(),
         _payment_bot(conn, subscriber_id)),
    )
    conn.commit()
    conn.close()


# --------------------------------------------------------- bot-side ops --

def get_expiring_subscribers(reminder_days):
    soon = (datetime.utcnow() + timedelta(days=reminder_days)).isoformat()
    cond, params = _bot_filter()
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM subscribers WHERE status='active' "
        "AND (auto_renew=0 OR COALESCE(cancelled,0)=1) "
        "AND expiry_date <= ? AND expiry_date > ?" + cond,
        [soon, datetime.utcnow().isoformat()] + params,
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_expired_subscribers():
    cond, params = _bot_filter()
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM subscribers WHERE status='active' AND expiry_date <= ?" + cond,
        [datetime.utcnow().isoformat()] + params,
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ------------------------------------------------------------ dev view ---

# ------------------------------------------------------------- bans -----

def get_bans():
    conn = get_conn()
    rows = [dict(r) for r in conn.execute("SELECT * FROM bans ORDER BY banned_at DESC").fetchall()]
    conn.close()
    for r in rows:
        r["id"] = str(r["id"])
    return rows


def is_banned(telegram_user_id):
    conn = get_conn()
    row = conn.execute("SELECT 1 FROM bans WHERE telegram_user_id = ?", (str(telegram_user_id),)).fetchone()
    conn.close()
    return row is not None


def ban_user(telegram_user_id, reason=""):
    conn = get_conn()
    conn.execute(
        "INSERT OR IGNORE INTO bans (telegram_user_id, reason, banned_at) VALUES (?, ?, ?)",
        (str(telegram_user_id), reason or "", datetime.utcnow().isoformat()),
    )
    conn.commit()
    conn.close()


def unban_user(telegram_user_id):
    conn = get_conn()
    conn.execute("DELETE FROM bans WHERE telegram_user_id = ?", (str(telegram_user_id),))
    conn.commit()
    conn.close()


# ----------------------------------------------------------- revenue ----

def get_revenue_for_range(start_date, end_date):
    """start_date/end_date are ISO date strings (YYYY-MM-DD); end is inclusive."""
    cond, params = _bot_filter()
    conn = get_conn()
    row = conn.execute(
        "SELECT COALESCE(SUM(amount),0) as total, COUNT(*) as n FROM payments "
        "WHERE status='successful' AND created_at >= ? AND created_at < ?" + cond,
        [start_date, end_date] + params,
    ).fetchone()
    conn.close()
    return {"revenue": row["total"], "count": row["n"]}


def get_payments_for_range(start_date, end_date):
    """Every successful payment in [start_date, end_date), newest first, with the
    subscriber's username/plan joined in where it can be found (by subscriber_id,
    falling back to the Telegram ID within the same bot). Same date semantics as
    get_revenue_for_range."""
    cond, params = _bot_filter("p.")
    conn = get_conn()
    rows = conn.execute(
        "SELECT p.id, p.created_at, p.telegram_user_id, p.amount, p.currency, p.provider, p.bot_slot, "
        "       s.telegram_username, s.button_text "
        "FROM payments p "
        "LEFT JOIN subscribers s ON s.id = COALESCE(p.subscriber_id, "
        "    (SELECT id FROM subscribers WHERE telegram_user_id = p.telegram_user_id AND bot_slot = p.bot_slot)) "
        "WHERE p.status='successful' AND p.created_at >= ? AND p.created_at < ?" + cond + " "
        "ORDER BY p.created_at DESC, p.id DESC",
        [start_date, end_date] + params,
    ).fetchall()
    conn.close()
    return [
        {
            "id": str(r["id"]),
            "created_at": r["created_at"],
            "telegram_user_id": r["telegram_user_id"],
            "telegram_username": r["telegram_username"] or "",
            "plan": r["button_text"] or "",
            "amount": r["amount"] or 0,
            "currency": r["currency"] or "USD",
            "provider": r["provider"] or "",
            "bot_slot": r["bot_slot"],
        }
        for r in rows
    ]


# ------------------------------------------------------------ broadcasts --

def _now_iso():
    return datetime.utcnow().isoformat()


def _broadcast_dict(row):
    d = dict(row)
    d["id"] = str(d["id"])
    return d


def get_broadcast_recipients(audience):
    """Telegram IDs a broadcast to `audience` would reach right now, within the current bot.
    Banned users are ALWAYS excluded. active = status 'active' and not past its expiry;
    expired = everyone who isn't active (status expired/cancelled, or past expiry); all = both."""
    now = _now_iso()
    active_sql = "(COALESCE(status,'') = 'active' AND (expiry_date IS NULL OR expiry_date > ?))"
    cond, params = _bot_filter()
    query = ("SELECT DISTINCT telegram_user_id FROM subscribers "
             "WHERE telegram_user_id NOT IN (SELECT telegram_user_id FROM bans)" + cond)
    if audience == "active":
        query += f" AND {active_sql}"; params.append(now)
    elif audience == "expired":
        query += f" AND NOT {active_sql}"; params.append(now)
    conn = get_conn()
    rows = conn.execute(query, params).fetchall()
    conn.close()
    # skip placeholder ids (e.g. "unknown") that can never be messaged
    return sorted(r["telegram_user_id"] for r in rows if str(r["telegram_user_id"]).lstrip("-").isdigit())


def create_broadcast(message_text, media_type, media_file, media_name, audience, scheduled_at, bot_slot=None):
    """scheduled_at: naive-UTC ISO string. The broadcast is sent by (and to the members of)
    one bot. Returns the new broadcast id (str)."""
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO broadcasts (message_text, media_type, media_file, media_name, audience, status, "
        "scheduled_at, created_at, bot_slot) VALUES (?, ?, ?, ?, ?, 'scheduled', ?, ?, ?)",
        (message_text or "", media_type, media_file, media_name, audience, scheduled_at, _now_iso(),
         int(bot_slot or _slot.get() or 1)),
    )
    conn.commit()
    new_id = str(cur.lastrowid)
    conn.close()
    return new_id


def get_broadcast(broadcast_id):
    conn = get_conn()
    row = conn.execute("SELECT * FROM broadcasts WHERE id = ?", (int(broadcast_id),)).fetchone()
    conn.close()
    return _broadcast_dict(row) if row else None


def get_broadcasts(limit=30):
    """Newest first."""
    cond, params = _bot_filter()
    conn = get_conn()
    rows = conn.execute("SELECT * FROM broadcasts WHERE 1=1" + cond + " ORDER BY id DESC LIMIT ?",
                        params + [int(limit)]).fetchall()
    conn.close()
    return [_broadcast_dict(r) for r in rows]


def cancel_broadcast(broadcast_id):
    """Cancels ONLY a still-scheduled broadcast. Atomic, so it can't race the bot
    picking it up: exactly one of cancel / claim wins. Returns True if cancelled."""
    conn = get_conn()
    cur = conn.execute(
        "UPDATE broadcasts SET status='cancelled', finished_at=? WHERE id=? AND status='scheduled'",
        (_now_iso(), int(broadcast_id)),
    )
    conn.commit()
    ok = cur.rowcount == 1
    conn.close()
    return ok


def claim_due_broadcast():
    """Bot-side: atomically takes the oldest due scheduled broadcast OF THIS BOT and flips it to
    'sending', so the same broadcast can never be picked up twice (nor by another bot).
    None if nothing is due."""
    now = _now_iso()
    cond, params = _bot_filter()
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM broadcasts WHERE status='scheduled' AND scheduled_at <= ?" + cond + " "
            "ORDER BY scheduled_at, id LIMIT 1", [now] + params,
        ).fetchone()
        if not row:
            conn.rollback()
            return None
        cur = conn.execute(
            "UPDATE broadcasts SET status='sending', started_at=? WHERE id=? AND status='scheduled'",
            (now, row["id"]),
        )
        conn.commit()
        if cur.rowcount != 1:
            return None
        d = _broadcast_dict(row)
        d["status"] = "sending"
        d["started_at"] = now
        return d
    finally:
        conn.close()


def update_broadcast_progress(broadcast_id, sent, failed, total=None):
    conn = get_conn()
    if total is None:
        conn.execute("UPDATE broadcasts SET sent_count=?, failed_count=? WHERE id=?", (sent, failed, int(broadcast_id)))
    else:
        conn.execute("UPDATE broadcasts SET sent_count=?, failed_count=?, total=? WHERE id=?",
                     (sent, failed, total, int(broadcast_id)))
    conn.commit()
    conn.close()


def finish_broadcast(broadcast_id, status, sent, failed, error=None):
    conn = get_conn()
    conn.execute(
        "UPDATE broadcasts SET status=?, sent_count=?, failed_count=?, error=?, finished_at=? WHERE id=?",
        (status, sent, failed, error, _now_iso(), int(broadcast_id)),
    )
    conn.commit()
    conn.close()


def interrupt_stuck_broadcasts():
    """Bot startup: anything of THIS BOT still 'sending' belongs to a run that died. Mark it
    'interrupted' instead of resuming, so it can never go out a second time. (Other bots'
    broadcasts are left alone: they may be running right now.)"""
    cond, params = _bot_filter()
    conn = get_conn()
    cur = conn.execute(
        "UPDATE broadcasts SET status='interrupted', finished_at=?, "
        "error='Bot restarted while this was sending; it was not resumed.' WHERE status='sending'" + cond,
        [_now_iso()] + params,
    )
    conn.commit()
    n = cur.rowcount
    conn.close()
    return n


def claim_event(event_id):
    """True the first time a payment-provider event id is seen, False for every retry/replay."""
    conn = get_conn()
    cur = conn.execute("INSERT OR IGNORE INTO processed_events (event_id, created_at) VALUES (?, ?)",
                       (str(event_id), _now_iso()))
    conn.commit()
    first = cur.rowcount == 1
    conn.close()
    return first


def release_event(event_id):
    """Forget an event (used when handling it failed, so the provider's retry is accepted)."""
    conn = get_conn()
    conn.execute("DELETE FROM processed_events WHERE event_id = ?", (str(event_id),))
    conn.commit()
    conn.close()


def get_dev_table(table_name):
    if table_name not in ("panels", "subscribers", "payments", "settings", "admins", "bans"):
        raise ValueError("invalid table")
    conn = get_conn()
    rows = [dict(r) for r in conn.execute(f"SELECT * FROM {table_name}").fetchall()]
    conn.close()
    return rows


if __name__ == "__main__":
    init_db()
    print("SQLite database initialized at", DB_PATH)
