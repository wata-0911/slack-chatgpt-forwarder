#!/bin/bash
# Install the watcher as a launchd daemon (macOS).
# Usage: export SLACK_BOT_TOKEN in your terminal, then run ./setup_launchd.sh
# The token is stored only in ~/.config/slack-chatgpt-forwarder/env (mode 600),
# never in git.
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
LABEL="com.slack-chatgpt-forwarder"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
ENV_DIR="$HOME/.config/slack-chatgpt-forwarder"
ENV_FILE="$ENV_DIR/env"
LOG_FILE="$HOME/Library/Logs/slack-chatgpt-forwarder.log"
PYTHON="$PROJECT_DIR/.venv/bin/python"

if [ -z "${SLACK_BOT_TOKEN:-}" ]; then
  echo "SLACK_BOT_TOKEN is not set. Export it first, then re-run." >&2
  exit 1
fi
if [ ! -x "$PYTHON" ]; then
  echo "$PYTHON not found. Create the venv first:" >&2
  echo "  python3 -m venv .venv && .venv/bin/pip install -r requirements.txt" >&2
  exit 1
fi

mkdir -p "$ENV_DIR" "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
printf 'SLACK_BOT_TOKEN=%s\n' "$SLACK_BOT_TOKEN" > "$ENV_FILE"
chmod 600 "$ENV_FILE"

cat > "$PLIST" <<PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/zsh</string>
    <string>-lc</string>
    <string>set -a; source "$ENV_FILE"; exec "$PYTHON" "$PROJECT_DIR/watch_slack.py" --daemon</string>
  </array>
  <key>WorkingDirectory</key>
  <string>$PROJECT_DIR</string>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>$LOG_FILE</string>
  <key>StandardErrorPath</key>
  <string>$LOG_FILE</string>
</dict>
</plist>
PLISTEOF

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "daemon started: $LABEL"
echo "log: $LOG_FILE"
echo "stop: launchctl bootout gui/$(id -u)/$LABEL"
echo "restart: launchctl kickstart -k gui/$(id -u)/$LABEL"
