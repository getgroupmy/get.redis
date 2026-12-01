#!/bin/bash
# get.redis launchd helper: loads and unloads one Redis instance as a macOS LaunchDaemon.
#
# install_service.sh copies this file to /usr/local/libexec/get-redis-launchd (owned by root,
# not writable by you) with the @…@ values filled in, and lets your user run it with sudo
# without a password, so the console can start and stop instances. It accepts only an
# instance name; the program, config path and user it runs are fixed here at install time.
# Each instance runs as you, never as root.
#
#   get-redis-launchd start|stop|restart|status <name>
set -euo pipefail

RUN_AS="@USER@"
DATA="@DATA@"
REDIS="@REDIS@"
DIR=/Library/LaunchDaemons

cmd="${1:-}"
name="${2:-}"
[[ "$name" =~ ^[a-z][a-z0-9_-]{1,30}$ ]] || { echo "invalid instance name" >&2; exit 2; }
LABEL="my.getride.redis.$name"
PLIST="$DIR/$LABEL.plist"
CONF="$DATA/instances/$name/redis.conf"

loaded() { launchctl print "system/$LABEL" >/dev/null 2>&1; }
wait_gone() {  # bootout returns before the job is gone; bootstrapping too soon fails with error 5
  for _ in $(seq 1 40); do loaded || return 0; sleep 0.5; done
  echo "$LABEL did not unload" >&2; return 1
}

case "$cmd" in
  status)
    loaded && launchctl print "system/$LABEL" | grep -q "state = running"
    ;;
  start)
    [ -f "$CONF" ] || { echo "no config at $CONF" >&2; exit 1; }
    loaded && exit 0
    tmp="$(mktemp)"
    cat > "$tmp" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>UserName</key><string>$RUN_AS</string>
  <key>ProgramArguments</key><array>
    <string>$REDIS</string><string>$CONF</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>SoftResourceLimits</key><dict><key>NumberOfFiles</key><integer>10240</integer></dict>
  <key>HardResourceLimits</key><dict><key>NumberOfFiles</key><integer>10240</integer></dict>
  <key>StandardOutPath</key><string>$DATA/logs/$name.launchd.log</string>
  <key>StandardErrorPath</key><string>$DATA/logs/$name.launchd.log</string>
</dict></plist>
EOF
    plutil -lint "$tmp" >/dev/null
    install -o root -g wheel -m 644 "$tmp" "$PLIST"
    rm -f "$tmp"
    for _ in 1 2 3 4 5; do
      launchctl bootstrap system "$PLIST" 2>/dev/null && exit 0
      sleep 2
    done
    launchctl bootstrap system "$PLIST"  # last try, shows the error
    ;;
  stop)
    launchctl bootout "system/$LABEL" 2>/dev/null || true
    wait_gone
    rm -f "$PLIST"
    ;;
  restart)
    if loaded; then launchctl kickstart -k "system/$LABEL"; else exec "$0" start "$name"; fi
    ;;
  *)
    echo "usage: $0 start|stop|restart|status <name>" >&2; exit 2
    ;;
esac
