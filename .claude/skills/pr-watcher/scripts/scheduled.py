#!/usr/bin/env python3
"""The PR Watcher's scheduled run. launchd starts it every 5 minutes.

Outside working hours it exits at once. Inside them it runs `watcher.py sync`,
which needs no Claude: pins and hides from the site, discovery, status events,
CI, AI verdicts. Then:

- if the to-do list has writing in it (nicknames, change logs, requests not
  already held for an interactive run) and
  Claude hasn't run in the last 30 minutes, it runs `claude -p "/pr-watcher"`
  headless, which writes the words and publishes;
- otherwise it publishes, so the site's status stays current.

Logs go to <dataDir>/logs/. Install or remove the job with install-schedule.sh.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
WATCHER = HERE / "watcher.py"
CONFIG_FILE = Path(os.environ.get("PR_WATCHER_CONFIG", Path.home() / ".claude" / "pr-watcher.json"))

WORK_DAYS = range(0, 5)            # Monday to Friday
WORK_HOURS = (9, 18)               # 9:00 to 18:00, in the config's timeZone
SCAN_EVERY = timedelta(minutes=15)
CLAUDE_EVERY = timedelta(minutes=30)
CLAUDE_TIMEOUT = 20 * 60           # seconds
KEEP_CLAUDE_LOGS = 30

CONFIG = json.loads(CONFIG_FILE.read_text())
DATA_DIR = Path(os.environ.get("PR_WATCHER_DIR") or os.path.expanduser(CONFIG["dataDir"]))
LOG_DIR = DATA_DIR / "logs"
TMP_DIR = DATA_DIR / "tmp"
STAMP = DATA_DIR / ".last-claude-run"
HEALTH = DATA_DIR / "schedule.json"   # published in the site footer: no error text, only outcomes


def save_health(**changes) -> None:
    try:
        health = json.loads(HEALTH.read_text())
    except (OSError, json.JSONDecodeError):
        health = {}
    health.update(changes, everyMinutes=5, days="Mon-Fri",
                  hours=f"{WORK_HOURS[0]}-{WORK_HOURS[1]}")
    HEALTH.write_text(json.dumps(health, indent=1))


def log(msg: str) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    path = LOG_DIR / "scheduled.log"
    if path.exists() and path.stat().st_size > 1_000_000:
        path.replace(LOG_DIR / "scheduled.log.1")
    line = f"{datetime.now().astimezone().isoformat(timespec='seconds')} {msg}"
    with path.open("a") as f:
        f.write(line + "\n")
    print(line)


def in_working_hours(now: datetime) -> bool:
    local = now.astimezone(ZoneInfo(CONFIG.get("timeZone") or "America/New_York"))
    return local.weekday() in WORK_DAYS and WORK_HOURS[0] <= local.hour < WORK_HOURS[1]


def watcher(*args: str, timeout: int = 600) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(WATCHER), *args], capture_output=True, text=True,
                          timeout=timeout)


def scan_due(now: datetime) -> bool:
    try:
        last = json.loads((DATA_DIR / "watcher.json").read_text()).get("lastScan")
    except (OSError, json.JSONDecodeError):
        return True
    return not last or now - datetime.fromisoformat(last.replace("Z", "+00:00")) >= SCAN_EVERY


def claude_due(now: datetime) -> bool:
    try:
        last = datetime.fromisoformat(STAMP.read_text().strip())
    except (OSError, ValueError):
        return True
    return now - last >= CLAUDE_EVERY


def run_claude(now: datetime) -> None:
    """Headless /pr-watcher with only the tools a run needs; anything else is refused."""
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    STAMP.write_text(now.isoformat())
    watcher_cmd = f"python3 {WATCHER}"
    skill_cmd = "python3 ~/.claude/skills/pr-watcher/scripts/watcher.py"
    allowed = [
        f"Bash({watcher_cmd}:*)", f"Bash({skill_cmd}:*)",
        "Bash(gh pr view:*)", "Bash(gh pr diff:*)",
        "Read", f"Edit({TMP_DIR}/**)", f"Edit({CONFIG_FILE})",  # Edit rules also cover Write
    ]
    note = (
        "This is an unattended scheduled run of /pr-watcher; nobody is watching, so never ask "
        "a question. Do a normal run. Write entry JSON files to " + str(TMP_DIR) + ", not the "
        "scratchpad. Handle data and settings requests. Skip requests that already have a `held` "
        "field. For each new site or skill change request, leave it in the box and run "
        "`watcher.py request-hold <id> --note \"Held for an interactive run\"` (add a few words "
        "on why if it isn't obvious). If something fails, say so in "
        "the final report and stop. End with the usual few-line report."
    )
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    out = LOG_DIR / f"claude-{now.astimezone().strftime('%Y%m%d-%H%M')}.log"
    log(f"claude: starting, log {out.name}")
    save_health(claude={"at": now.isoformat(), "result": "running"})
    env = dict(os.environ, PR_WATCHER_SCHEDULED="1")
    with out.open("w") as f:
        try:
            proc = subprocess.run(
                ["claude", "-p", "/pr-watcher", "--append-system-prompt", note,
                 "--allowedTools", *allowed],
                cwd=DATA_DIR, env=env, stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                timeout=CLAUDE_TIMEOUT)
            log(f"claude: exit {proc.returncode}")
            result = "ok" if proc.returncode == 0 else "failed"
        except subprocess.TimeoutExpired:
            log(f"claude: stopped after {CLAUDE_TIMEOUT // 60} minutes")
            result = "timed out"
    save_health(claude={"at": now.isoformat(), "result": result})
    for old in sorted(LOG_DIR.glob("claude-*.log"))[:-KEEP_CLAUDE_LOGS]:
        old.unlink()


def main() -> int:
    now = datetime.now(timezone.utc)
    force = "--now" in sys.argv          # run even outside working hours (testing)
    if not force and not in_working_hours(now):
        return 0
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with (DATA_DIR / ".scheduled.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("skip: the previous run is still going")
            return 0

        run_at = now.isoformat()
        sync = watcher("sync", *(["--scan"] if scan_due(now) else []))
        todo = None
        if sync.returncode != 0:
            log(f"sync failed ({sync.returncode}): {(sync.stderr or sync.stdout).strip()[-500:]}")
        else:
            try:
                todo = json.loads(sync.stdout)
            except json.JSONDecodeError:
                log(f"sync printed no JSON: {sync.stdout.strip()[-500:]}")
        if todo is None:
            # Publish anyway, so the footer shows the failure instead of going quiet.
            save_health(lastRun=run_at, result="sync failed")
            watcher("publish")
            return 1

        writing = {k: len(todo.get(k) or []) for k in ("needsNickname", "needsChangelog")}
        # A request a headless run already held waits for an interactive run, so it
        # doesn't count: otherwise it would start Claude every 30 minutes for nothing.
        requests = todo.get("requests") or []
        writing["requests"] = sum(1 for r in requests if not r.get("held"))
        held = len(requests) - writing["requests"]
        summary = ", ".join(f"{k} {v}" for k, v in writing.items() if v) or "nothing to write"
        if held:
            summary += f" (held {held})"
        log(f"sync ok: {summary}; new {len(todo.get('newPrs') or [])}, "
            f"status {sum((todo.get('statusAdded') or {}).values())}, kv {todo.get('kv')}, "
            f"scanned {todo.get('scanned')}")
        save_health(lastRun=run_at, result="ok")

        if any(writing.values()) and claude_due(now):
            run_claude(now)          # Claude's run ends with publish
            return 0
        pub = watcher("publish")
        if pub.returncode != 0:
            log(f"publish failed ({pub.returncode}): {(pub.stderr or pub.stdout).strip()[-500:]}")
            return 1
        return 0

if __name__ == "__main__":
    sys.exit(main())
