#!/usr/bin/env bash
# Names this machine on the page and runs publish.sh every day: a systemd user timer on Linux, a
# launchd agent on macOS. A machine that is off at that time catches up when it next wakes.
#
#   ./install.sh <name> [HH:MM]     # e.g. ./install.sh laptop 04:00
#
# <name> is public: it labels this machine's usage on the page. The time is local, default 04:00.
set -euo pipefail
cd "$(dirname "$0")"
repo=$(pwd)
name=${1:?usage: ./install.sh <name> [HH:MM]}
at=${2:-04:00}
hour=$((10#${at%%:*}))
minute=$((10#${at##*:}))

python3 collect.py --alias "$name"
chmod +x publish.sh

case "$(uname)" in
  Linux)
    units=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user
    mkdir -p "$units"
    cat > "$units/ai-usage.service" <<EOF
[Unit]
Description=Count coding-agent usage and push it to zedongpeng.com/ai-usage
After=network-online.target

[Service]
Type=oneshot
WorkingDirectory=$repo
Environment=PATH=/usr/local/bin:/usr/bin:/bin
ExecStart=$repo/publish.sh
EOF
    cat > "$units/ai-usage.timer" <<EOF
[Unit]
Description=Count coding-agent usage once a day

[Timer]
OnCalendar=*-*-* $(printf '%02d:%02d' "$hour" "$minute"):00
RandomizedDelaySec=15min
Persistent=true

[Install]
WantedBy=timers.target
EOF
    systemctl --user daemon-reload
    systemctl --user enable --now ai-usage.timer
    systemctl --user list-timers ai-usage.timer --no-pager
    ;;
  Darwin)
    label=com.zedongpeng.ai-usage
    plist=$HOME/Library/LaunchAgents/$label.plist
    mkdir -p "$(dirname "$plist")" "$HOME/Library/Logs"
    cat > "$plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key><array><string>$repo/publish.sh</string></array>
  <key>WorkingDirectory</key><string>$repo</string>
  <key>EnvironmentVariables</key><dict><key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string></dict>
  <key>StartCalendarInterval</key><dict><key>Hour</key><integer>$hour</integer><key>Minute</key><integer>$minute</integer></dict>
  <key>StandardOutPath</key><string>$HOME/Library/Logs/ai-usage.log</string>
  <key>StandardErrorPath</key><string>$HOME/Library/Logs/ai-usage.log</string>
</dict>
</plist>
EOF
    launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
    launchctl bootstrap "gui/$(id -u)" "$plist"
    echo "launchd agent $label runs daily at $(printf '%02d:%02d' "$hour" "$minute")"
    echo "Remove any older ai-usage agent listed here: $(launchctl list | grep -i ai-usage | grep -v "$label" || echo none)"
    ;;
  *)
    echo "No timer for $(uname); run $repo/publish.sh once a day yourself." >&2
    exit 1
    ;;
esac
