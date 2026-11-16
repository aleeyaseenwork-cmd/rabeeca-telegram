"""
MongoDB backend. Implements the same function interface as database/db.py
so database/dal.py can switch between them with one .env setting.

One subscriber document per Telegram user (not one per purchase). Buying
again while already active extends the existing expiry date (stacking);
buying again after expiry starts a fresh period from now. Lifetime
purchases always win outright.

Requires MONGODB_URI (and optionally MONGODB_DB_NAME) in .env.
"""
import os
from datetime import datetime, timedelta
from bson import ObjectId
from bson.errors import InvalidId
from pymongo import MongoClient, ReturnDocument

from database import slot as _slot

_client = None
_db = None

DURATION_DAYS = {"weekly": 7, "monthly": 30, "quarterly": 90, "semiannual": 180, "yearly": 365, "onetime": 36500}
LIFETIME_EXPIRY = (datetime(2126, 1, 1)).isoformat()


def _get_db():
    global _client, _db
    if _db is None:
        uri = os.environ.get("MONGODB_URI", "mongodb://localhost:27017")
        db_name = os.environ.get("MONGODB_DB_NAME", "telegram_sub_bot")
        _client = MongoClient(uri)
        _db = _client[db_name]
    return _db


def _bot_q(query=None):
    """Adds the current bot to a query (nothing added in the dashboard's all-bots view)."""
    q = dict(query or {})
    n = _slot.get()
    if n:
        q["bot_slot"] = n
    return q


def _oid(id_str):
    try:
        return ObjectId(id_str)
    except (InvalidId, TypeError):
        return id_str


def _dedupe_subscribers(db):
    """
    One-time cleanup for databases created before telegram_user_id was
    unique. Merges duplicate rows for the same user into one (keeping the
    most recent, summing purchase_count) so the unique index below can
    actually build.
    """
    pipeline = [
        {"$group": {"_id": {"u": "$telegram_user_id", "b": {"$ifNull": ["$bot_slot", 1]}},
                    "ids": {"$push": "$_id"}, "count": {"$sum": 1}}},
        {"$match": {"count": {"$gt": 1}}},
    ]
    for group in db.subscribers.aggregate(pipeline):
        docs = list(db.subscribers.find({"_id": {"$in": group["ids"]}}).sort("created_at", -1))
        keep = docs[0]
        total_purchases = sum(d.get("purchase_count", 0) or 0 for d in docs)
        db.subscribers.update_one({"_id": keep["_id"]}, {"$set": {"purchase_count": total_purchases}})
        db.subscribers.delete_many({"_id": {"$in": [d["_id"] for d in docs[1:]]}})


def init_db():
    db = _get_db()

    db.panels.create_index("active")
    db.subscribers.create_index("status")
    db.payments.create_index("subscriber_id")
    db.payments.create_index("status")
    db.settings.create_index("key", unique=True)
    db.admins.create_index("telegram_admin_id", unique=True)
    db.bans.create_index("telegram_user_id", unique=True)
    db.broadcasts.create_index("status")
    db.processed_events.create_index("event_id", unique=True)
    db.processed_events.delete_many({"created_at": {"$lt": (datetime.utcnow() - timedelta(days=45)).isoformat()}})

    # everything that existed before multi-bot belongs to bot 1
    for coll in ("subscribers", "payments", "panels", "broadcasts"):
        db[coll].update_many({"bot_slot": {"$exists": False}}, {"$set": {"bot_slot": 1}})

    try:
        _dedupe_subscribers(db)
        # the old index made telegram_user_id unique on its own, which would stop one person
        # from joining two bots: replace it with "unique per person PER BOT"
        existing = db.subscribers.index_information()
        if "telegram_user_id_1" in existing:
            db.subscribers.drop_index("telegram_user_id_1")
        db.subscribers.create_index([("telegram_user_id", 1), ("bot_slot", 1)], unique=True)
    except Exception as e:
        # Never let index maintenance crash the app on boot — worst case
        # the unique constraint just isn't enforced yet.
        import logging
        logging.getLogger(__name__).warning("Could not enforce unique (telegram_user_id, bot_slot) index: %s", e)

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
        db.settings.update_one({"key": k}, {"$setOnInsert": {"value": v}}, upsert=True)

    if db.panels.count_documents({}) == 0:
        default_buttons = [
            {"text": "1 Week - $9", "price": 9, "duration_type": "weekly"},
            {"text": "1 Month - $25", "price": 25, "duration_type": "monthly"},
            {"text": "Lifetime - $79", "price": 79, "duration_type": "onetime"},
        ]
        db.panels.insert_one({
            "name": "Default Panel",
            "message_text": "Welcome! Choose a plan below to get access.",
            "buttons": default_buttons,
            "active": 1,
            "created_at": datetime.utcnow().isoformat(),
        })


# ------------------------------------------------------------- settings --

def get_setting(key, default=None):
    db = _get_db()
    doc = db.settings.find_one({"key": key})
    return doc["value"] if doc else default


def set_setting(key, value):
    db = _get_db()
    db.settings.update_one({"key": key}, {"$set": {"value": str(value)}}, upsert=True)


def get_all_settings():
    db = _get_db()
    return {d["key"]: d["value"] for d in db.settings.find({})}


def get_admin_ids():
    db = _get_db()
    return [d["telegram_admin_id"] for d in db.admins.find({})]


def set_admin_ids(ids_list):
    db = _get_db()
    db.admins.delete_many({})
    for aid in ids_list:
        aid = str(aid).strip()
        if aid:
            db.admins.update_one({"telegram_admin_id": aid}, {"$set": {"telegram_admin_id": aid}}, upsert=True)


# --------------------------------------------------------------- stats ---

def get_stats():
    db = _get_db()
    total_revenue = sum(
        p.get("amount") or 0 for p in db.payments.find(_bot_q({"status": "successful"}), {"amount": 1})
    )
    month_start = datetime.utcnow().replace(day=1).isoformat()
    month_revenue = sum(
        p.get("amount") or 0 for p in db.payments.find(
            _bot_q({"status": "successful", "created_at": {"$gte": month_start}}), {"amount": 1}
        )
    )
    active_subs = db.subscribers.count_documents(_bot_q({"status": "active"}))
    soon = (datetime.utcnow() + timedelta(days=3)).isoformat()
    expiring_soon = db.subscribers.count_documents(_bot_q({
        "status": "active",
        "expiry_date": {"$lte": soon, "$ne": None},
    }))
    return {
        "total_revenue": total_revenue,
        "month_revenue": month_revenue,
        "active_subs": active_subs,
        "expiring_soon": expiring_soon,
    }


# ---------------------------------------------------------- subscribers --

def _serialize_subscriber(db, doc):
    d = dict(doc)
    d["id"] = str(d.pop("_id"))
    d.setdefault("cancelled", 0)  # documents created before this field existed
    d.setdefault("bot_slot", 1)
    last_payment = db.payments.find_one(
        {"subscriber_id": d["id"]}, sort=[("created_at", -1)]
    )
    d["last_payment_status"] = last_payment["status"] if last_payment else None
    d["last_failure_reason"] = last_payment.get("failure_reason") if last_payment else None
    return d


def get_subscribers(status="", pay_status="", search="", page=1, page_size=30):
    db = _get_db()
    query = _bot_q()
    if status:
        query["status"] = status
    if search:
        query["$or"] = [
            {"telegram_username": {"$regex": search, "$options": "i"}},
            {"telegram_user_id": {"$regex": search, "$options": "i"}},
        ]

    rows = [_serialize_subscriber(db, d) for d in db.subscribers.find(query)]

    if pay_status:
        rows = [r for r in rows if r.get("last_payment_status") == pay_status]

    total = len(rows)
    start = (page - 1) * page_size
    return {"rows": rows[start:start + page_size], "total": total}


def get_subscriber(sub_id):
    db = _get_db()
    doc = db.subscribers.find_one({"_id": _oid(sub_id)})
    return _serialize_subscriber(db, doc) if doc else None


def get_subscriber_by_telegram_id(telegram_user_id):
    """This person's membership in the current bot (in the all-bots view: their first one)."""
    db = _get_db()
    doc = db.subscribers.find_one(_bot_q({"telegram_user_id": str(telegram_user_id)}), sort=[("_id", 1)])
    return _serialize_subscriber(db, doc) if doc else None


def get_subscribers_by_telegram_id(telegram_user_id):
    """Every membership this person has (one per bot) within the current scope."""
    db = _get_db()
    return [_serialize_subscriber(db, d)
            for d in db.subscribers.find(_bot_q({"telegram_user_id": str(telegram_user_id)})).sort("_id", 1)]


def get_subscriber_by_provider_subscription_id(provider_subscription_id):
    db = _get_db()
    doc = db.subscribers.find_one({"provider_subscription_id": str(provider_subscription_id)})
    return _serialize_subscriber(db, doc) if doc else None


def get_latest_pending_subscriber(telegram_user_id):
    return get_subscriber_by_telegram_id(telegram_user_id)


def update_subscriber(sub_id, fields):
    allowed = ["status", "auto_renew", "expiry_date", "telegram_username", "link_sent",
               "button_text", "duration_type", "price", "purchase_count", "custom_days", "cancelled"]
    fields = {k: v for k, v in fields.items() if k in allowed}
    if not fields:
        return False
    db = _get_db()
    db.subscribers.update_one({"_id": _oid(sub_id)}, {"$set": fields})
    return True


def set_all_auto_renew(value):
    db = _get_db()
    db.subscribers.update_many({}, {"$set": {"auto_renew": 1 if value else 0}})


def delete_subscriber(sub_id):
    db = _get_db()
    db.payments.delete_many({"subscriber_id": str(sub_id)})
    db.subscribers.delete_one({"_id": _oid(sub_id)})


def export_subscribers(status="", pay_status="", search=""):
    result = get_subscribers(status, pay_status, search, page=1, page_size=10**9)
    return result["rows"]


def apply_purchase(telegram_user_id, telegram_username, button_text, duration_type, price, provider, custom_days=None, provider_subscription_id=None):
    """
    The one place purchase logic happens. Creates the subscriber document on
    a first-ever purchase, or extends/stacks the existing one on a renewal:
    - lifetime (onetime) always wins outright, regardless of prior state
    - buying again while still active extends the current expiry forward
    - buying again after expiry (or first time) starts fresh from now
    - duration_type "custom" uses custom_days instead of the fixed table
    Returns the subscriber's id (str).
    """
    db = _get_db()
    days = custom_days if (duration_type == "custom" and custom_days) else DURATION_DAYS.get(duration_type, 30)
    now = datetime.utcnow()
    bot = _slot.get() or 1      # the same person can be a member of several bots: one document per bot
    with _slot.use(bot):
        existing = get_subscriber_by_telegram_id(telegram_user_id)

    if duration_type == "onetime":
        new_expiry = LIFETIME_EXPIRY
    elif existing and existing.get("expiry_date") and existing["expiry_date"] > now.isoformat() and existing["status"] == "active":
        base = datetime.fromisoformat(existing["expiry_date"])
        new_expiry = (base + timedelta(days=days)).isoformat()
    else:
        new_expiry = (now + timedelta(days=days)).isoformat()

    if existing:
        db.subscribers.update_one(
            {"telegram_user_id": str(telegram_user_id), "bot_slot": bot},
            {
                "$set": {
                    "telegram_username": telegram_username or "",
                    "button_text": button_text,
                    "duration_type": duration_type,
                    "custom_days": custom_days,
                    "price": price,
                    "status": "active",
                    "expiry_date": new_expiry,
                    "provider": provider,
                    "link_sent": 0,
                    **({"provider_subscription_id": provider_subscription_id, "auto_renew": 1, "cancelled": 0} if provider_subscription_id else {}),
                },
                "$inc": {"purchase_count": 1},
            },
        )
        return existing["id"]
    else:
        res = db.subscribers.insert_one({
            "telegram_user_id": str(telegram_user_id), "telegram_username": telegram_username or "",
            "panel_id": None, "button_text": button_text, "duration_type": duration_type,
            "custom_days": custom_days,
            "price": price, "currency": "USD", "status": "active", "auto_renew": 1 if provider_subscription_id else 0, "cancelled": 0,
            "provider_subscription_id": provider_subscription_id,
            "start_date": now.isoformat(), "expiry_date": new_expiry, "provider": provider,
            "purchase_count": 1, "link_sent": 0, "created_at": now.isoformat(), "bot_slot": bot,
        })
        return str(res.inserted_id)


# kept for compatibility; no longer used by bot.py (see apply_purchase)
def create_pending_subscriber(telegram_user_id, telegram_username, panel_id, button_text, duration_type, price, provider):
    return apply_purchase(telegram_user_id, telegram_username, button_text, duration_type, price, provider)


# ---------------------------------------------------------------- panels --

def _serialize_panel(doc):
    d = dict(doc)
    d["id"] = str(d.pop("_id"))
    return d


def get_panels():
    db = _get_db()
    return [_serialize_panel(d) for d in db.panels.find(_bot_q()).sort("created_at", -1)]


def get_active_panel():
    """The plans this bot shows (each bot has its own active panel)."""
    db = _get_db()
    doc = db.panels.find_one(_bot_q({"active": 1}), sort=[("created_at", -1)])
    return _serialize_panel(doc) if doc else None


def create_panel(name, message_text, buttons, bot_slot=None):
    db = _get_db()
    db.panels.insert_one({
        "name": name, "message_text": message_text, "buttons": buttons,
        "active": 1, "created_at": datetime.utcnow().isoformat(),
        "bot_slot": int(bot_slot or _slot.get() or 1),
    })


def update_panel(panel_id, name, message_text, buttons, active=1, bot_slot=None):
    db = _get_db()
    fields = {"name": name, "message_text": message_text, "buttons": buttons, "active": active}
    if bot_slot:
        fields["bot_slot"] = int(bot_slot)
    db.panels.update_one({"_id": _oid(panel_id)}, {"$set": fields})


def delete_panel(panel_id):
    db = _get_db()
    db.panels.delete_one({"_id": _oid(panel_id)})


# -------------------------------------------------------------- payments --

def _payment_bot(db, subscriber_id):
    """A payment belongs to its member's bot (falling back to the current bot)."""
    if subscriber_id:
        doc = db.subscribers.find_one({"_id": _oid(subscriber_id)}, {"bot_slot": 1})
        if doc:
            return doc.get("bot_slot", 1)
    return _slot.get() or 1


def record_payment_success(telegram_user_id, amount, provider, provider_ref, subscriber_id=None):
    db = _get_db()
    db.payments.insert_one({
        "subscriber_id": subscriber_id, "telegram_user_id": telegram_user_id, "amount": amount,
        "status": "successful", "provider": provider, "provider_ref": provider_ref,
        "created_at": datetime.utcnow().isoformat(), "bot_slot": _payment_bot(db, subscriber_id),
    })


def record_payment_failed(telegram_user_id, provider, failure_reason, subscriber_id=None):
    db = _get_db()
    db.payments.insert_one({
        "subscriber_id": subscriber_id, "telegram_user_id": telegram_user_id,
        "status": "failed", "failure_reason": failure_reason, "provider": provider,
        "created_at": datetime.utcnow().isoformat(), "bot_slot": _payment_bot(db, subscriber_id),
    })


# --------------------------------------------------------- bot-side ops --

def get_expiring_subscribers(reminder_days):
    db = _get_db()
    soon = (datetime.utcnow() + timedelta(days=reminder_days)).isoformat()
    now = datetime.utcnow().isoformat()
    docs = db.subscribers.find(_bot_q({
        "status": "active",
        # remind everyone EXCEPT live auto-renewers (auto_renew == 1 and not cancelled)
        "$or": [{"auto_renew": {"$ne": 1}}, {"cancelled": 1}],
        "expiry_date": {"$lte": soon, "$gt": now},
    }))
    return [{**d, "id": str(d["_id"])} for d in docs]


def get_expired_subscribers():
    db = _get_db()
    now = datetime.utcnow().isoformat()
    docs = db.subscribers.find(_bot_q({"status": "active", "expiry_date": {"$lte": now}}))
    return [{**d, "id": str(d["_id"])} for d in docs]


# ------------------------------------------------------------ dev view ---

# ------------------------------------------------------------- bans -----

def get_bans():
    db = _get_db()
    rows = []
    for d in db.bans.find({}).sort("banned_at", -1):
        d = dict(d)
        d["id"] = str(d.pop("_id"))
        rows.append(d)
    return rows


def is_banned(telegram_user_id):
    db = _get_db()
    return db.bans.find_one({"telegram_user_id": str(telegram_user_id)}) is not None


def ban_user(telegram_user_id, reason=""):
    db = _get_db()
    db.bans.update_one(
        {"telegram_user_id": str(telegram_user_id)},
        {"$setOnInsert": {"reason": reason or "", "banned_at": datetime.utcnow().isoformat()}},
        upsert=True,
    )


def unban_user(telegram_user_id):
    db = _get_db()
    db.bans.delete_one({"telegram_user_id": str(telegram_user_id)})


# ----------------------------------------------------------- revenue ----

def get_revenue_for_range(start_date, end_date):
    """start_date/end_date are ISO date strings (YYYY-MM-DD); end is exclusive here, callers add a day."""
    db = _get_db()
    docs = list(db.payments.find(_bot_q({
        "status": "successful",
        "created_at": {"$gte": start_date, "$lt": end_date},
    }), {"amount": 1}))
    return {"revenue": sum(d.get("amount") or 0 for d in docs), "count": len(docs)}


def get_payments_for_range(start_date, end_date):
    """Every successful payment in [start_date, end_date), newest first, with the
    subscriber's username/plan joined in where it can be found (by subscriber_id,
    falling back to the Telegram ID). Same date semantics as get_revenue_for_range."""
    db = _get_db()
    pays = list(db.payments.find(_bot_q({
        "status": "successful",
        "created_at": {"$gte": start_date, "$lt": end_date},
    })).sort("created_at", -1))

    sub_oids = {_oid(p["subscriber_id"]) for p in pays if p.get("subscriber_id")}
    tg_ids = {str(p["telegram_user_id"]) for p in pays if p.get("telegram_user_id") is not None}
    by_id, by_tg = {}, {}
    if sub_oids:
        for sdoc in db.subscribers.find({"_id": {"$in": list(sub_oids)}}):
            by_id[str(sdoc["_id"])] = sdoc
    if tg_ids:
        for sdoc in db.subscribers.find({"telegram_user_id": {"$in": list(tg_ids)}}):
            by_tg[(str(sdoc["telegram_user_id"]), sdoc.get("bot_slot", 1))] = sdoc

    out = []
    for p in pays:
        sdoc = (by_id.get(str(p.get("subscriber_id")))
                or by_tg.get((str(p.get("telegram_user_id")), p.get("bot_slot", 1))) or {})
        out.append({
            "id": str(p["_id"]),
            "created_at": p.get("created_at"),
            "telegram_user_id": p.get("telegram_user_id"),
            "telegram_username": sdoc.get("telegram_username") or "",
            "plan": sdoc.get("button_text") or "",
            "amount": p.get("amount") or 0,
            "currency": p.get("currency") or sdoc.get("currency") or "USD",
            "provider": p.get("provider") or "",
            "bot_slot": p.get("bot_slot", 1),
        })
    return out


# ------------------------------------------------------------ broadcasts --

def _now_iso():
    return datetime.utcnow().isoformat()


def _broadcast_dict(doc):
    d = dict(doc)
    d["id"] = str(d.pop("_id"))
    return d


def get_broadcast_recipients(audience):
    """Telegram IDs a broadcast to `audience` would reach right now. Banned users are
    ALWAYS excluded. active = status 'active' and not past its expiry; expired =
    everyone who isn't active (status expired/cancelled, or past expiry); all = both."""
    db = _get_db()
    now = _now_iso()
    banned = [b["telegram_user_id"] for b in db.bans.find({}, {"telegram_user_id": 1})]
    active_q = {"status": "active", "$or": [{"expiry_date": None}, {"expiry_date": {"$gt": now}}]}
    query = _bot_q({"telegram_user_id": {"$nin": banned}})
    if audience == "active":
        query.update(active_q)
    elif audience == "expired":
        query["$nor"] = [active_q]
    ids = {d["telegram_user_id"] for d in db.subscribers.find(query, {"telegram_user_id": 1})}
    # skip placeholder ids (e.g. "unknown") that can never be messaged
    return sorted(i for i in ids if str(i).lstrip("-").isdigit())


def create_broadcast(message_text, media_type, media_file, media_name, audience, scheduled_at, bot_slot=None):
    """scheduled_at: naive-UTC ISO string. The broadcast is sent by (and to the members of)
    one bot. Returns the new broadcast id (str)."""
    db = _get_db()
    res = db.broadcasts.insert_one({
        "message_text": message_text or "", "media_type": media_type, "media_file": media_file,
        "media_name": media_name, "audience": audience, "status": "scheduled",
        "scheduled_at": scheduled_at, "started_at": None, "finished_at": None,
        "total": 0, "sent_count": 0, "failed_count": 0, "error": None,
        "created_at": _now_iso(), "bot_slot": int(bot_slot or _slot.get() or 1),
    })
    return str(res.inserted_id)


def get_broadcast(broadcast_id):
    db = _get_db()
    doc = db.broadcasts.find_one({"_id": _oid(broadcast_id)})
    return _broadcast_dict(doc) if doc else None


def get_broadcasts(limit=30):
    """Newest first."""
    db = _get_db()
    return [_broadcast_dict(d) for d in db.broadcasts.find(_bot_q()).sort("_id", -1).limit(int(limit))]


def cancel_broadcast(broadcast_id):
    """Cancels ONLY a still-scheduled broadcast. Atomic, so it can't race the bot
    picking it up: exactly one of cancel / claim wins. Returns True if cancelled."""
    db = _get_db()
    res = db.broadcasts.update_one(
        {"_id": _oid(broadcast_id), "status": "scheduled"},
        {"$set": {"status": "cancelled", "finished_at": _now_iso()}},
    )
    return res.modified_count == 1


def claim_due_broadcast():
    """Bot-side: atomically takes the oldest due scheduled broadcast and flips it to
    'sending', so the same broadcast can never be picked up twice. None if nothing is due."""
    db = _get_db()
    now = _now_iso()
    doc = db.broadcasts.find_one_and_update(
        _bot_q({"status": "scheduled", "scheduled_at": {"$lte": now}}),
        {"$set": {"status": "sending", "started_at": now}},
        sort=[("scheduled_at", 1), ("_id", 1)],
        return_document=ReturnDocument.AFTER,
    )
    return _broadcast_dict(doc) if doc else None


def update_broadcast_progress(broadcast_id, sent, failed, total=None):
    db = _get_db()
    fields = {"sent_count": sent, "failed_count": failed}
    if total is not None:
        fields["total"] = total
    db.broadcasts.update_one({"_id": _oid(broadcast_id)}, {"$set": fields})


def finish_broadcast(broadcast_id, status, sent, failed, error=None):
    db = _get_db()
    db.broadcasts.update_one(
        {"_id": _oid(broadcast_id)},
        {"$set": {"status": status, "sent_count": sent, "failed_count": failed,
                  "error": error, "finished_at": _now_iso()}},
    )


def interrupt_stuck_broadcasts():
    """Bot startup: anything still 'sending' belongs to a run that died. Mark it
    'interrupted' instead of resuming, so it can never go out a second time."""
    db = _get_db()
    res = db.broadcasts.update_many(
        _bot_q({"status": "sending"}),
        {"$set": {"status": "interrupted", "finished_at": _now_iso(),
                  "error": "Bot restarted while this was sending; it was not resumed."}},
    )
    return res.modified_count


def claim_event(event_id):
    """True the first time a payment-provider event id is seen, False for every retry/replay."""
    from pymongo.errors import DuplicateKeyError
    try:
        _get_db().processed_events.insert_one({"event_id": str(event_id), "created_at": _now_iso()})
        return True
    except DuplicateKeyError:
        return False


def release_event(event_id):
    """Forget an event (used when handling it failed, so the provider's retry is accepted)."""
    _get_db().processed_events.delete_one({"event_id": str(event_id)})


def get_dev_table(table_name):
    if table_name not in ("panels", "subscribers", "payments", "settings", "admins", "bans"):
        raise ValueError("invalid table")
    db = _get_db()
    rows = []
    for d in db[table_name].find({}):
        d = dict(d)
        d["id"] = str(d.pop("_id"))
        rows.append(d)
    return rows


if __name__ == "__main__":
    init_db()
    print("MongoDB database initialized:", os.environ.get("MONGODB_URI", "mongodb://localhost:27017"))
