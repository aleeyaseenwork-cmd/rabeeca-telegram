"""
Keeps secrets out of the logs.

python-telegram-bot's HTTP library logs every request URL at INFO level, and a Telegram bot
token is part of that URL, so a plain log file ends up containing the token in clear text.
install() (1) turns that noisy logger down to warnings and (2) masks anything that looks like
a bot token or a Stripe key in EVERY log line, whichever library wrote it.
"""
import logging
import re

_PATTERNS = [
    (re.compile(r"(bot)?\d{6,12}:[A-Za-z0-9_-]{30,}"), lambda m: (m.group(1) or "") + "<redacted-token>"),
    (re.compile(r"\b(sk|rk|pk|whsec)_(live|test)?_?[A-Za-z0-9]{12,}"), lambda m: m.group(1) + "_<redacted>"),
]

_installed = False


def redact(text):
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    return text


def install():
    global _installed
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    if _installed:
        return
    _installed = True
    original = logging.Formatter.format

    def format(self, record):          # masks the FINAL text, so tracebacks are covered too
        return redact(original(self, record))

    logging.Formatter.format = format
