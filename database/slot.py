"""
Which Telegram bot ("slot") the running code is working for.

One dashboard and one database serve up to MAX_SLOTS bots. Every member, plan, payment
and broadcast is tagged with the bot it belongs to. Your existing data is bot 1.

- A bot process works for ONE bot (BOT_SLOT=2): everything it reads is that bot's only.
- The dashboard works for ALL bots (slot ALL = 0): it sees every bot's data together and
  narrows to one bot only when you pick a bot in a filter, or when it acts for a member
  (a reminder or a channel invite always goes out through that member's own bot).
- Payment webhooks switch to the bot the checkout was created for.
- Bot tokens live ONLY in the server's environment: BOT_TOKEN_1 ... BOT_TOKEN_5 set by hand, or
  MANAGER_BOT_TOKEN for bots created from the dashboard (see managed.py). Never in the dashboard
  or the database.
"""
import os
import contextvars
from contextlib import contextmanager

ALL = 0          # "no bot filter": every bot's data
MAX_SLOTS = 5

_current = contextvars.ContextVar("bot_slot", default=None)
_default = ALL


def set_default(n):
    """Process-wide default: the dashboard uses ALL, a bot process uses its own slot."""
    global _default
    _default = int(n)


def get():
    v = _current.get()
    return v if v is not None else _default


def set_for_request(n):
    _current.set(int(n))


@contextmanager
def use(n):
    """Temporarily work on bot `n` (or ALL): `with slot.use(2): dal.get_stats()`."""
    token = _current.set(int(n))
    try:
        yield
    finally:
        _current.reset(token)


def token_env_name(n):
    return f"BOT_TOKEN_{n}"


def env_token(n):
    """The token set by hand in the environment (BOT_TOKEN_<n>), '' if none."""
    n = int(n or 0)
    if n < 1 or n > MAX_SLOTS:
        return ""
    token = (os.environ.get(f"BOT_TOKEN_{n}") or "").strip()
    if not token and n == 1:
        token = (os.environ.get("BOT_TOKEN") or "").strip()   # the original variable name
    return token


def _managed():
    from database import managed       # imported late: managed.py itself imports this module
    return managed


def bot_token(n):
    """The token of bot `n`: the environment value if set, otherwise (for a bot created from the
    dashboard) fetched from Telegram with MANAGER_BOT_TOKEN and kept only in memory. '' if none."""
    n = int(n or 0)
    if n < 1 or n > MAX_SLOTS:
        return ""
    return env_token(n) or _managed().token_for(n)


def has_token(n):
    """Does bot `n` have a token available? (No network call.)"""
    n = int(n or 0)
    if n < 1 or n > MAX_SLOTS:
        return False
    return bool(env_token(n)) or n in _managed().managed_slots()


def configured_slots():
    """Bot 1 always exists; bots 2..5 exist once BOT_TOKEN_<n> is set in the environment or the bot
    was created from the dashboard."""
    return [1] + [n for n in range(2, MAX_SLOTS + 1) if has_token(n)]
