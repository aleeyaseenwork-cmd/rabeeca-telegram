"""
The "manager" process: waits for Telegram to announce that a bot was created from the dashboard
("Create a bot") and registers it. Started automatically by docker/start.py when MANAGER_BOT_TOKEN
is set. Run by hand with:  python bot/manager.py
"""
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))

from database import logsafe  # noqa: E402

logsafe.install()
logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)

from database import managed  # noqa: E402

if __name__ == "__main__":
    managed.poll_forever()
