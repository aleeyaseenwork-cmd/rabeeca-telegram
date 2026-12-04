"""
Create bots from the dashboard (Telegram "Managed Bots").

How it works
------------
* You make ONE "manager bot" in @BotFather once, switch on "Bot Management Mode" for it in
  BotFather's Mini App, and put its token in the server's env as MANAGER_BOT_TOKEN.
* In the dashboard you press "Create a bot", type the name and username. The dashboard gives a
  Telegram link; you open it and press confirm once. Telegram then creates the bot.
* Telegram tells the manager bot about the new bot, and this module registers it in the next free
  slot (1..5). The bot's own token is NEVER stored: it is fetched from Telegram with the manager
  token whenever it is needed and kept only in memory. So the only secret on the server is
  MANAGER_BOT_TOKEN (plus any BOT_TOKEN_<n> you still choose to set by hand).
* Only bots whose username was requested from the dashboard (in the last 30 minutes) are accepted.
  A stranger who builds a creation link for your manager bot is ignored.

What is stored (not secret) is only a list of bot ids/usernames in the settings table, under
"managed_bots" (written by the manager process) and "managed_pending" (written by the dashboard).
"""
import json
import logging
import os
import re
import threading
import time
from urllib.parse import quote

from database import slot

log = logging.getLogger("managed")

PENDING_SECONDS = 30 * 60           # how long a "create this bot" request stays valid
TOKEN_CACHE_SECONDS = 60 * 60       # in-memory only
REGISTRY_CACHE_SECONDS = 3

_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{2,30}[Bb][Oo][Tt]$")     # 5-32 chars, ends with "bot"


class ManagedError(Exception):
    pass


# ----------------------------------------------------------------- config --

def manager_token():
    return (os.environ.get("MANAGER_BOT_TOKEN") or "").strip()


def enabled():
    return bool(manager_token())


def _env_tokens():
    return {slot.env_token(n) for n in range(1, slot.MAX_SLOTS + 1) if slot.env_token(n)}


# --------------------------------------------------------------- telegram --

def _api(method, params=None, token=None, timeout=20):
    """One Bot API call. Raises ManagedError(description) on any failure."""
    import httpx
    token = token or manager_token()
    if not token:
        raise ManagedError("MANAGER_BOT_TOKEN is not set")
    try:
        r = httpx.post(f"https://api.telegram.org/bot{token}/{method}", json=params or {}, timeout=timeout)
        data = r.json()
    except Exception as e:                      # network error, bad JSON ...
        raise ManagedError(f"Could not reach Telegram ({type(e).__name__})")
    if not data.get("ok"):
        raise ManagedError(str(data.get("description") or "Telegram refused the request"))
    return data["result"]


_manager_me = {"at": 0, "username": ""}


def manager_username():
    """The manager bot's @username (asked from Telegram, remembered for 10 minutes)."""
    if _manager_me["username"] and time.time() - _manager_me["at"] < 600:
        return _manager_me["username"]
    me = _api("getMe")
    _manager_me.update(at=time.time(), username=me.get("username") or "")
    return _manager_me["username"]


# --------------------------------------------------------------- registry --

_cache = {"at": 0, "registry": {}}
_cache_lock = threading.Lock()


def _dal():
    from database import dal
    return dal


def _load(key):
    try:
        raw = _dal().get_setting(key, "") or ""
        data = json.loads(raw) if raw else {}
        return data if isinstance(data, dict) else {}
    except Exception as e:
        log.warning("Could not read %s: %s", key, e)
        return {}


def registry():
    """{slot (int): {"bot_id", "username", "name", "owner_id", "created"}} of bots made from the dashboard."""
    with _cache_lock:
        if time.time() - _cache["at"] > REGISTRY_CACHE_SECONDS:
            raw = _load("managed_bots")
            _cache["registry"] = {int(k): v for k, v in raw.items() if str(k).isdigit() and isinstance(v, dict)}
            _cache["at"] = time.time()
        return dict(_cache["registry"])


def _save_registry(reg):
    _dal().set_setting("managed_bots", json.dumps({str(k): v for k, v in reg.items()}))
    with _cache_lock:
        _cache["at"] = 0


def managed_slots():
    return sorted(n for n in registry() if 1 <= n <= slot.MAX_SLOTS)


def pending():
    """Active "create this bot" requests: {username_lower: {"slot","name","username","expires"}}."""
    now = time.time()
    reg_names = {(m.get("username") or "").lower() for m in registry().values()}
    out = {}
    for k, v in _load("managed_pending").items():
        if isinstance(v, dict) and v.get("expires", 0) > now and k not in reg_names:
            out[k] = v
    return out


def used_slots():
    used = {n for n in range(1, slot.MAX_SLOTS + 1) if slot.env_token(n)}
    used |= set(managed_slots())
    return used


def free_slot(extra_taken=()):
    taken = used_slots() | {int(p["slot"]) for p in pending().values()} | set(extra_taken)
    for n in range(1, slot.MAX_SLOTS + 1):
        if n not in taken:
            return n
    return None


# ------------------------------------------------- manager health, approval --

def _beat(ok, err=""):
    """The manager process writes a heartbeat so the dashboard can say whether it is alive."""
    try:
        _dal().set_setting("managed_heartbeat", json.dumps({"at": int(time.time()), "ok": bool(ok), "err": str(err)[:200]}))
    except Exception as e:
        log.warning("Could not write the heartbeat: %s", e)


def status():
    """{"alive": it reported in the last 3 minutes, "ok": its last check worked, "err": last problem}."""
    hb = _load("managed_heartbeat")
    alive = bool(hb) and time.time() - hb.get("at", 0) < 180
    return {"alive": alive, "ok": bool(hb.get("ok")) and alive, "err": hb.get("err", "") if hb else ""}


def unclaimed():
    """Bots created from the manager bot while a creation was pending, but with a username nobody
    requested (the owner typed another one in Telegram). They wait for the owner's approval."""
    now = time.time()
    return {k: v for k, v in _load("managed_unclaimed").items() if isinstance(v, dict) and v.get("expires", 0) > now}


def claim(bot_id):
    """The dashboard owner approves a waiting bot as theirs. Returns the slot it got."""
    book = unclaimed()
    meta = book.get(str(bot_id))
    if not meta:
        raise ManagedError("That bot is no longer waiting. Create it again if you still need it.")
    reg = registry()
    if any(int(m.get("bot_id") or 0) == int(bot_id) for m in reg.values()):
        raise ManagedError("That bot is already added.")
    pend = pending()
    chosen = min(pend.values(), key=lambda v: v["expires"]) if pend else None
    n = int(chosen["slot"]) if chosen and int(chosen["slot"]) not in used_slots() else free_slot()
    if not n:
        raise ManagedError(f"You already have the maximum of {slot.MAX_SLOTS} bots.")
    reg[n] = {"bot_id": int(meta["bot_id"]), "username": meta["username"], "name": meta.get("name") or "",
              "owner_id": meta.get("owner_id"), "created": int(time.time())}
    _save_registry(reg)
    if chosen:
        left = {k: v for k, v in _load("managed_pending").items() if k != (chosen["username"] or "").lower()}
        _dal().set_setting("managed_pending", json.dumps(left))
    book.pop(str(bot_id), None)
    _dal().set_setting("managed_unclaimed", json.dumps(book))
    forget_token(n)
    return n


# ---------------------------------------------------------------- request --

def clean_name(name):
    name = " ".join(str(name or "").split())
    if not 1 <= len(name) <= 64:
        raise ManagedError("The bot name must be 1 to 64 characters.")
    return name


def clean_username(username):
    username = str(username or "").strip().lstrip("@")
    if not _USERNAME_RE.match(username):
        raise ManagedError("The username must be 5 to 32 characters, use only letters, numbers and _, "
                           "start with a letter and end with \"bot\" (for example vip_signals_bot).")
    return username


def request_bot(name, username):
    """Reserves the next free slot for a bot the dashboard user is about to create in Telegram.
    Returns {"slot", "username", "name", "link", "expires"}."""
    if not enabled():
        raise ManagedError("Creating bots needs MANAGER_BOT_TOKEN in the server's .env file.")
    name, username = clean_name(name), clean_username(username)
    key = username.lower()
    if any((m.get("username") or "").lower() == key for m in registry().values()):
        raise ManagedError("That bot was already created.")
    old = pending().get(key)
    n = int(old["slot"]) if old else free_slot()
    if not n:
        raise ManagedError(f"You already have the maximum of {slot.MAX_SLOTS} bots.")
    manager = manager_username()
    if not manager:
        raise ManagedError("Could not read the manager bot's username. Check MANAGER_BOT_TOKEN.")
    entry = {"slot": n, "name": name, "username": username, "expires": int(time.time()) + PENDING_SECONDS}
    book = {k: v for k, v in _load("managed_pending").items() if isinstance(v, dict) and v.get("expires", 0) > time.time()}
    book[key] = entry
    _dal().set_setting("managed_pending", json.dumps(book))
    link = f"https://t.me/newbot/{manager}/{quote(username, safe='')}?name={quote(name, safe='')}"
    return dict(entry, link=link)


# -------------------------------------------------------------- the token --

_tokens = {}          # slot -> (token, fetched_at), memory only
_tokens_lock = threading.Lock()


def forget_token(n=None):
    with _tokens_lock:
        if n is None:
            _tokens.clear()
        else:
            _tokens.pop(int(n), None)


def token_for(n):
    """The token of the bot in slot `n`, fetched from Telegram with the manager token ('' if unavailable)."""
    n = int(n or 0)
    meta = registry().get(n)
    if not meta or not enabled():
        return ""
    with _tokens_lock:
        hit = _tokens.get(n)
    if hit and time.time() - hit[1] < TOKEN_CACHE_SECONDS:
        return hit[0]
    try:
        token = _api("getManagedBotToken", {"user_id": int(meta["bot_id"])})
        if not isinstance(token, str) or ":" not in token:
            raise ManagedError("Unexpected answer from Telegram")
    except ManagedError as e:
        log.warning("Could not fetch the token of managed bot %s: %s", n, e)
        return hit[0] if hit else ""            # keep using the last good one if Telegram hiccups
    with _tokens_lock:
        _tokens[n] = (token, time.time())
    return token


# ---------------------------------------------------- the manager process --

def handle_update(update):
    """Processes one Telegram update for the manager bot. Returns a short text of what happened."""
    m = update.get("managed_bot")
    if not m:
        return None
    bot = m.get("bot") or {}
    bot_id, username = bot.get("id"), (bot.get("username") or "")
    if not bot_id or not username:
        return "ignored: incomplete update"
    reg = registry()
    for n, meta in reg.items():
        if int(meta.get("bot_id") or 0) == int(bot_id):          # token or owner changed: drop the cached token
            forget_token(n)
            return f"known bot @{username} updated"
    req = pending().get(username.lower())
    if not req:
        if pending():     # the owner is creating a bot right now, maybe with another username: ask them to approve it
            book = unclaimed()
            book[str(bot_id)] = {"bot_id": int(bot_id), "username": username, "name": bot.get("first_name") or "",
                                 "owner_id": (m.get("user") or {}).get("id"), "expires": int(time.time()) + 3600}
            for k in sorted(book, key=lambda k: book[k]["expires"])[:-10]:      # keep the newest 10
                book.pop(k)
            _dal().set_setting("managed_unclaimed", json.dumps(book))
            log.info("Bot @%s is waiting for the owner's approval in the dashboard", username)
            return f"waiting for approval: @{username}"
        log.warning("Ignored managed bot @%s: it was not requested from the dashboard", username)
        return f"ignored @{username}: not requested from the dashboard"
    n = int(req["slot"])
    if n in used_slots():
        n = free_slot()
        if not n:
            log.warning("No free slot for @%s", username)
            return f"ignored @{username}: no free slot"
    reg[n] = {"bot_id": int(bot_id), "username": username, "name": bot.get("first_name") or req.get("name") or "",
              "owner_id": (m.get("user") or {}).get("id"), "created": int(time.time())}
    _save_registry(reg)
    log.info("Registered managed bot @%s as bot %s", username, n)
    return f"registered @{username} as bot {n}"


def poll_forever():
    """Long-polls the manager bot for 'a bot was created' updates. Run as its own process."""
    token = manager_token()
    if not token:
        log.error("MANAGER_BOT_TOKEN is not set; nothing to do")
        return
    if token in _env_tokens():
        log.error("MANAGER_BOT_TOKEN must be a DIFFERENT bot from BOT_TOKEN_<n> (two programs cannot read "
                  "the same bot's messages). Create a separate manager bot in @BotFather.")
        time.sleep(60)
        return
    offset, delay = None, 2
    try:
        me = _api("getMe")
        log.info("Manager bot is @%s", me.get("username"))
        _beat(True)
    except ManagedError as e:
        log.error("MANAGER_BOT_TOKEN was rejected by Telegram: %s", e)
        _beat(False, f"Telegram rejected MANAGER_BOT_TOKEN ({e})")
    try:
        _api("deleteWebhook", {"drop_pending_updates": False})
    except ManagedError:
        pass
    log.info("Waiting for newly created bots...")
    while True:
        try:
            params = {"timeout": 50, "allowed_updates": ["managed_bot"]}
            if offset is not None:
                params["offset"] = offset
            batch = _api("getUpdates", params, timeout=70)
            _beat(True)
            for upd in batch:
                offset = upd["update_id"] + 1
                log.info("Update received: %s", [k for k in upd if k != "update_id"])
                try:
                    result = handle_update(upd)
                    if result:
                        log.info(result)
                except Exception as e:
                    log.exception("Could not process an update: %s", e)
            delay = 2
        except ManagedError as e:
            log.warning("Manager bot polling problem: %s (retrying in %ss)", e, delay)
            _beat(False, str(e))
            time.sleep(delay)
            delay = min(delay * 2, 60)
