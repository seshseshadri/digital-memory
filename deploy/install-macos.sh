#!/bin/sh
# Run the remote memory server and its Cloudflare tunnel in the background on macOS.
# Both start when you log in and restart if they crash (launchd user agents).
#
# Before running this:
#   1. uv sync                                   (creates .venv/bin/dm-server)
#   2. uv run dm-server set-passphrase
#   3. cloudflared tunnel login
#      cloudflared tunnel create digital-memory
#      cloudflared tunnel route dns digital-memory <your hostname>
#
# Usage: deploy/install-macos.sh memory.example.com
# Undo:  deploy/install-macos.sh --uninstall
set -eu

AGENTS="$HOME/Library/LaunchAgents"
LOGS="$HOME/Library/Logs/digital-memory"
SERVER_LABEL="com.digital-memory.server"
TUNNEL_LABEL="com.digital-memory.tunnel"

if [ "${1:-}" = "--uninstall" ]; then
  for label in "$SERVER_LABEL" "$TUNNEL_LABEL"; do
    launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
    rm -f "$AGENTS/$label.plist"
  done
  echo "Removed both background services."
  exit 0
fi

HOST="${1:?Give the public hostname, e.g. memory.example.com}"
REPO="$(cd "$(dirname "$0")/.." && pwd)"
DM_SERVER="$REPO/.venv/bin/dm-server"
CLOUDFLARED="$(command -v cloudflared)"
TUNNEL_ID="$(cloudflared tunnel list --output json | /usr/bin/python3 -c 'import json,sys; print(next(t["id"] for t in json.load(sys.stdin) if t["name"]=="digital-memory"))')"

[ -x "$DM_SERVER" ] || { echo "Missing $DM_SERVER: run 'uv sync' first."; exit 1; }
mkdir -p "$AGENTS" "$LOGS"

# Tunnel config: only this hostname, only to the local server.
cat > "$HOME/.cloudflared/config.yml" <<EOF
tunnel: $TUNNEL_ID
credentials-file: $HOME/.cloudflared/$TUNNEL_ID.json
ingress:
  - hostname: $HOST
    service: http://127.0.0.1:8765
  - service: http_status:404
EOF

write_agent() {  # label, then the program and its arguments
  label="$1"; shift
  args=""
  for a in "$@"; do args="$args    <string>$a</string>
"; done
  cat > "$AGENTS/$label.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key>
  <array>
$args  </array>
  <key>WorkingDirectory</key><string>$REPO</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>$LOGS/$label.log</string>
  <key>StandardErrorPath</key><string>$LOGS/$label.log</string>
</dict>
</plist>
EOF
  launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$AGENTS/$label.plist"
}

write_agent "$SERVER_LABEL" "$DM_SERVER" http --public-url "https://$HOST"
write_agent "$TUNNEL_LABEL" "$CLOUDFLARED" tunnel --no-autoupdate run digital-memory

echo "Started. MCP URL: https://$HOST/mcp"
echo "Logs: $LOGS"
