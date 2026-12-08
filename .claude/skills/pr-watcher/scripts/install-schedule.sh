#!/bin/bash
# Install, remove or check the PR Watcher's launchd job (every 5 minutes; scheduled.py
# itself skips anything outside working hours).
#
#   install-schedule.sh            install or reinstall, and start it
#   install-schedule.sh uninstall  stop it and remove it
#   install-schedule.sh status     is it loaded, and the last lines of its log
set -euo pipefail

LABEL="com.adamp.pr-watcher"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
HERE="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="$HERE/scheduled.py"
PYTHON="$(command -v python3)"
DATA_DIR="$("$PYTHON" -c 'import json,os;print(os.path.expanduser(json.load(open(os.path.expanduser("~/.claude/pr-watcher.json")))["dataDir"]))')"
DOMAIN="gui/$(id -u)"

# launchd starts with a bare PATH; give it the one that finds python3, gh, yard and claude.
JOB_PATH=""
for cmd in python3 gh yard claude; do
  dir="$(dirname "$(command -v "$cmd")")"
  case ":$JOB_PATH:" in *":$dir:"*) ;; *) JOB_PATH="${JOB_PATH:+$JOB_PATH:}$dir" ;; esac
done
JOB_PATH="$JOB_PATH:/usr/bin:/bin:/usr/sbin:/sbin"

case "${1:-install}" in
  install)
    mkdir -p "$HOME/Library/LaunchAgents" "$DATA_DIR/logs"
    cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>$PYTHON</string><string>$SCRIPT</string></array>
  <key>StartInterval</key><integer>300</integer>
  <key>RunAtLoad</key><true/>
  <key>ProcessType</key><string>Background</string>
  <key>WorkingDirectory</key><string>$DATA_DIR</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>$JOB_PATH</string>
    <key>HOME</key><string>$HOME</string>
  </dict>
  <key>StandardOutPath</key><string>$DATA_DIR/logs/launchd.out.log</string>
  <key>StandardErrorPath</key><string>$DATA_DIR/logs/launchd.err.log</string>
</dict>
</plist>
PLIST
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    launchctl bootstrap "$DOMAIN" "$PLIST"
    echo "installed $PLIST; runs every 5 minutes, Mon-Fri 9-6 in your timeZone"
    ;;
  uninstall)
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    rm -f "$PLIST"
    echo "removed $LABEL"
    ;;
  status)
    launchctl print "$DOMAIN/$LABEL" 2>/dev/null | grep -E "state|last exit|runs" || echo "not loaded"
    tail -n 10 "$DATA_DIR/logs/scheduled.log" 2>/dev/null || echo "no log yet"
    ;;
  *)
    echo "usage: $0 [install|uninstall|status]" >&2
    exit 2
    ;;
esac
