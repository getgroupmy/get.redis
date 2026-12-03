#!/bin/bash
# Run get.redis (the console, every Redis instance and optionally a Cloudflare tunnel) as macOS
# startup services.
#
#   ./scripts/install_service.sh              install / reinstall
#   ./scripts/install_service.sh --uninstall  remove the services (data/ is kept)
#
# Everything starts at boot, before anyone logs in, runs as you (not root), and is restarted by
# macOS if it ever stops. Asks for your Mac password once (sudo).
set -euo pipefail

[ "$(uname)" = Darwin ] || { echo "This is for macOS (the Mac mini)."; exit 1; }
[ "$(id -u)" != 0 ] || { echo "Run it as yourself, not with sudo: it asks for the password itself."; exit 1; }

REPO="$(cd "$(dirname "$0")/.." && pwd)"
ME="$(id -un)"
HOMEDIR="$HOME"
APP=my.getride.redis
TUN=my.getride.redis-tunnel
DIR=/Library/LaunchDaemons
HELPER=/usr/local/libexec/get-redis-launchd
SUDOERS=/etc/sudoers.d/get-redis
TOKEN="$HOMEDIR/.cloudflared/redis.token"
BREW="$(/opt/homebrew/bin/brew --prefix 2>/dev/null || /usr/local/bin/brew --prefix 2>/dev/null || echo /opt/homebrew)"
PATHS="$BREW/bin:$BREW/sbin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

envval() {  # value of a GETREDIS_* setting in .env, or the default
  local v; v="$(grep -E "^$1=" "$REPO/.env" 2>/dev/null | tail -1 | cut -d= -f2- | sed -e 's/^"//' -e 's/"$//')"
  printf '%s' "${v:-$2}"
}

stop() {  # $1 label
  sudo launchctl bootout "system/$1" 2>/dev/null || true
  for _ in $(seq 1 20); do sudo launchctl print "system/$1" >/dev/null 2>&1 || break; sleep 0.5; done
  sudo rm -f "$DIR/$1.plist"
}

if [ "${1:-}" = "--uninstall" ]; then
  sudo -v
  stop "$APP"; stop "$TUN"
  for p in "$DIR"/my.getride.redis.*.plist; do
    [ -e "$p" ] || continue
    l="$(basename "$p" .plist)"; stop "$l"; echo "• stopped $l"
  done
  sudo rm -f "$HELPER" "$SUDOERS"
  echo "Removed. Your data is still in $REPO/data (instances, passwords' hashes, Redis data)."
  exit 0
fi

[ -x "$REPO/.venv/bin/uvicorn" ] || { echo "No $REPO/.venv/bin/uvicorn: set up the virtualenv first (README, Quick start)."; exit 1; }
[ -f "$REPO/.env" ] || { echo "No $REPO/.env: create it first (README, Quick start)."; exit 1; }
REDIS="$(envval GETREDIS_REDIS_SERVER "$BREW/bin/redis-server")"
[ -x "$REDIS" ] || { echo "No redis-server at $REDIS: brew install redis && brew pin redis"; exit 1; }
DATA="$(envval GETREDIS_DATA_DIR "$REPO/data")"
case "$DATA" in /*) ;; *) DATA="$REPO/${DATA#./}" ;; esac
case "$DATA$ME$REDIS" in *[\&\<\>\"\']*) echo "Paths with & < > or quotes are not supported: $DATA"; exit 1 ;; esac
PORT="$(envval GETREDIS_CONSOLE_PORT 8095)"
mkdir -p "$DATA/logs"

if "$BREW/bin/brew" services list 2>/dev/null | grep -E '^redis\s+started' >/dev/null; then
  echo "! Homebrew's own Redis service is running (brew services). It holds port 6379 with no password."
  echo "  Stop it so get.redis can manage Redis: brew services stop redis"
fi

echo "Asking for your Mac password to install the startup services…"
sudo -v

# 1. The helper the console uses to start and stop instances, and the sudo rule for it alone.
tmp="$(mktemp)"
sed -e "s|@USER@|$ME|" -e "s|@DATA@|$DATA|" -e "s|@REDIS@|$REDIS|" "$REPO/scripts/launchd-helper.sh" > "$tmp"
sudo mkdir -p "$(dirname "$HELPER")"
sudo install -o root -g wheel -m 755 "$tmp" "$HELPER"
printf '%s ALL=(root) NOPASSWD: %s\n' "$ME" "$HELPER" > "$tmp"
sudo visudo -cf "$tmp" >/dev/null
sudo install -o root -g wheel -m 440 "$tmp" "$SUDOERS"
rm -f "$tmp"
echo "✓ Instance helper installed ($HELPER; your user may run it without a password)"

# Free the port of an earlier get.redis console: the service, or one started by hand from this
# folder's virtualenv. Never a bare "uvicorn app.main:app": get.ekyc and get.ocr run under that too.
stop "$APP"
pkill -f "$REPO/.venv/bin/" 2>/dev/null || true
sleep 1
# Anything still listening on the port belongs to another service: refuse instead of taking turns with it.
if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "✗ Port $PORT is already used by another program:"
  lsof -nP -iTCP:"$PORT" -sTCP:LISTEN | sed 's/^/    /'
  echo "  (8080 is get.ekyc and 8090 is get.ocr on the Mac mini.) Pick a free port and run this again, e.g.:"
  echo "    echo \"GETREDIS_CONSOLE_PORT=8095\" >> $REPO/.env && $0"
  exit 1
fi

install_plist() {  # $1 label, $2 plist body
  local t; t="$(mktemp)"
  printf '%s\n' "$2" > "$t"
  plutil -lint "$t" >/dev/null
  stop "$1"
  sudo install -o root -g wheel -m 644 "$t" "$DIR/$1.plist"
  rm -f "$t"
  for _ in 1 2 3 4 5; do
    sudo launchctl bootstrap system "$DIR/$1.plist" 2>/dev/null && return 0
    sleep 2
  done
  sudo launchctl bootstrap system "$DIR/$1.plist"  # last try, shows the error
}

# 2. The console. It starts every enabled instance through the helper when it starts.
install_plist "$APP" "<?xml version=\"1.0\" encoding=\"UTF-8\"?>
<!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" \"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">
<plist version=\"1.0\"><dict>
  <key>Label</key><string>$APP</string>
  <key>UserName</key><string>$ME</string>
  <key>WorkingDirectory</key><string>$REPO</string>
  <key>ProgramArguments</key><array>
    <string>$REPO/.venv/bin/uvicorn</string><string>app.main:app</string>
    <string>--host</string><string>127.0.0.1</string><string>--port</string><string>$PORT</string>
    <string>--proxy-headers</string>
  </array>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>$PATHS</string>
    <key>HOME</key><string>$HOMEDIR</string>
    <key>GETREDIS_SUPERVISOR</key><string>launchd</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>$REPO/server.log</string>
  <key>StandardErrorPath</key><string>$REPO/server.log</string>
</dict></plist>"
echo "✓ get.redis console installed as a startup service ($APP, http://127.0.0.1:$PORT)"

# 3. Cloudflare tunnel for redis.getcdn.link (optional; only the console goes through it, never Redis).
if [ ! -f "$DIR/com.cloudflare.cloudflared.plist" ] && [ ! -s "$TOKEN" ] && [ -x "$BREW/bin/cloudflared" ]; then
  echo
  echo "Cloudflare tunnel for the console (redis.getcdn.link)."
  echo "Simplest: add a public hostname redis.getcdn.link -> http://localhost:$PORT to the tunnel you"
  echo "already run for get.ekyc (Zero Trust > Networks > Tunnels > it > Public hostnames) and press Enter here."
  echo "Or, for a separate tunnel, copy its install command (it contains a long text starting with eyJ)."
  printf "Paste it here and press Enter (nothing will show; Enter alone skips): "
  IFS= read -rs PASTED || PASTED=""
  echo
  T="$(printf '%s' "$PASTED" | tr ' \t' '\n\n' | grep -E '^eyJ[A-Za-z0-9_=-]{40,}' | tail -1 || true)"
  GAVE="${PASTED:+yes}"; unset PASTED
  if [ -n "$T" ]; then
    mkdir -p "$HOMEDIR/.cloudflared" && chmod 700 "$HOMEDIR/.cloudflared"
    ( umask 077; printf '%s' "$T" > "$TOKEN" )
    echo "✓ Token saved to $TOKEN (only you can read it)"
  elif [ -n "$GAVE" ]; then
    echo "• No token found in what was pasted (it starts with eyJ). Skipping the tunnel."
  fi
  unset T
fi

if [ -f "$DIR/com.cloudflare.cloudflared.plist" ]; then
  echo "• Tunnel: a cloudflared service already runs; add redis.getcdn.link -> http://localhost:$PORT to it in Cloudflare."
elif [ -s "$TOKEN" ] && [ -x "$BREW/bin/cloudflared" ]; then
  install_plist "$TUN" "<?xml version=\"1.0\" encoding=\"UTF-8\"?>
<!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" \"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">
<plist version=\"1.0\"><dict>
  <key>Label</key><string>$TUN</string>
  <key>UserName</key><string>$ME</string>
  <key>ProgramArguments</key><array>
    <string>/bin/sh</string><string>-c</string>
    <string>TUNNEL_TOKEN=\"\$(cat '$TOKEN')\" exec '$BREW/bin/cloudflared' tunnel run</string>
  </array>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>$PATHS</string>
    <key>HOME</key><string>$HOMEDIR</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>$HOMEDIR/.cloudflared/redis-tunnel.log</string>
  <key>StandardErrorPath</key><string>$HOMEDIR/.cloudflared/redis-tunnel.log</string>
</dict></plist>"
  echo "✓ Cloudflare tunnel installed as a startup service ($TUN)"
else
  [ -x "$BREW/bin/cloudflared" ] || echo "• Tunnel: cloudflared is not installed (brew install cloudflared)."
  echo "• Tunnel: none of its own. If the get.ekyc tunnel serves redis.getcdn.link, nothing more is needed."
fi

# A server should come back after a power cut and not go to sleep.
sudo pmset -a autorestart 1 sleep 0 >/dev/null && echo "✓ Mac set to restart after a power failure and never sleep (display sleep unchanged)"
if fdesetup isactive >/dev/null 2>&1; then
  echo "! FileVault is on: after a reboot the Mac waits for your password at the login screen before anything starts."
  echo "  To let it start unattended, turn FileVault off (System Settings > Privacy & Security), or log in after each reboot."
fi

printf "Waiting for the console"
for _ in $(seq 1 30); do
  # Only get.redis's own answer counts, never just any service answering on the port.
  if H="$(curl -fs "localhost:$PORT/health")" && printf '%s' "$H" | grep -q '"service":"get.redis"'; then
    echo; echo "$H"
    echo "✓ Running. Open http://localhost:$PORT/admin (or your public address). Instances start with it at boot."
    exit 0
  fi
  printf "."; sleep 2
done
echo; echo "✗ The console has not answered after 60 s. Last lines of $REPO/server.log:"; tail -20 "$REPO/server.log"
exit 1
