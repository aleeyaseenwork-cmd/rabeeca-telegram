#!/usr/bin/env python3
"""
Starts everything the app needs inside ONE container (or on one server):

  * the dashboard (gunicorn), and
  * one Telegram bot process for every BOT_TOKEN_<n> that is set, and for every bot created from
    the dashboard (new ones start within a few seconds, no restart), and
  * the "manager" process (only when MANAGER_BOT_TOKEN is set) that notices newly created bots.

Add a token to the environment, restart, and that bot is running: nothing else to configure.
If a bot crashes it is restarted automatically. If the dashboard stops, everything stops so
the hosting platform restarts the whole container.
"""
import os
import signal
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from dotenv import load_dotenv

load_dotenv(os.path.join(ROOT, ".env"))     # optional: hosting platforms usually inject the variables

from database import slot  # noqa: E402


def plan():
    """The processes to run: [(name, command, extra_env)]."""
    port = os.environ.get("PORT", "5000")
    processes = [(
        "dashboard",
        [sys.executable, "-m", "gunicorn", "--chdir", os.path.join(ROOT, "app"),
         "--bind", f"0.0.0.0:{port}", "--workers", "1", "--threads", "8", "--timeout", "120",
         "--access-logfile", "-", "app:app"],
        {},
    )]
    for n in slot.configured_slots():
        if slot.has_token(n):
            processes.append((f"bot-{n}", [sys.executable, os.path.join(ROOT, "bot", "bot.py")], {"BOT_SLOT": str(n)}))
    if (os.environ.get("MANAGER_BOT_TOKEN") or "").strip():
        processes.append(("manager", [sys.executable, os.path.join(ROOT, "bot", "manager.py")], {}))
    return processes


def prepare_database():
    """Create/upgrade the database ONCE, before anything else starts."""
    from database import dal
    dal.init_db()


def main():
    prepare_database()
    specs = plan()
    running = {}      # name -> {"proc", "spec", "started", "delay", "restart_at"}
    stopping = False

    def start(name, cmd, extra_env):
        env = dict(os.environ, **extra_env)
        return subprocess.Popen(cmd, env=env, cwd=ROOT)

    def stop_all(signum=None, frame=None):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop_all)
    signal.signal(signal.SIGINT, stop_all)

    for name, cmd, extra in specs:
        running[name] = {"proc": start(name, cmd, extra), "spec": (cmd, extra), "started": time.time(),
                         "delay": 2, "restart_at": None}
        print(f"[supervisor] started {name}", flush=True)

    exit_code = 0
    last_scan = time.time()
    while not stopping:
        time.sleep(1)
        if time.time() - last_scan >= 5:                 # a bot created from the dashboard starts here
            last_scan = time.time()
            try:
                for name, cmd, extra in plan():
                    if name not in running:
                        running[name] = {"proc": start(name, cmd, extra), "spec": (cmd, extra), "started": time.time(),
                                         "delay": 2, "restart_at": None}
                        print(f"[supervisor] started {name}", flush=True)
            except Exception as e:
                print(f"[supervisor] could not check for new bots: {e}", flush=True)
        for name, info in list(running.items()):
            proc = info["proc"]
            if proc is not None and proc.poll() is not None:
                if name == "dashboard":
                    print(f"[supervisor] dashboard exited ({proc.returncode}); stopping everything", flush=True)
                    exit_code = proc.returncode or 1
                    stopping = True
                    break
                ran_for = time.time() - info["started"]
                info["delay"] = 2 if ran_for > 60 else min(info["delay"] * 2, 60)   # back off while it keeps crashing
                info["restart_at"] = time.time() + info["delay"]
                info["proc"] = None
                print(f"[supervisor] {name} exited ({proc.returncode}); restarting in {info['delay']}s", flush=True)
            elif proc is None and info["restart_at"] and time.time() >= info["restart_at"]:
                cmd, extra = info["spec"]
                info["proc"], info["started"], info["restart_at"] = start(name, cmd, extra), time.time(), None
                print(f"[supervisor] restarted {name}", flush=True)

    for info in running.values():
        if info["proc"] is not None and info["proc"].poll() is None:
            info["proc"].terminate()
    deadline = time.time() + 10
    for info in running.values():
        if info["proc"] is not None:
            try:
                info["proc"].wait(timeout=max(0.1, deadline - time.time()))
            except subprocess.TimeoutExpired:
                info["proc"].kill()
    print("[supervisor] stopped", flush=True)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
