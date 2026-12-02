#!/usr/bin/env bash
set -eu

CONFIG_PATH="${OLLEBO_CONFIG_PATH:-/data/ollebo.json}"
mkdir -p "$(dirname "$CONFIG_PATH")"

MODDIR="$(python3 -c 'import MAVProxy, os; print(os.path.join(os.path.dirname(MAVProxy.__file__), "modules"))')"
python3 "$MODDIR/config_server.py" &
CONFIG_PID=$!

shutdown() {
  kill "$CONFIG_PID" 2>/dev/null || true
  wait "$CONFIG_PID" 2>/dev/null || true
}
trap shutdown TERM INT

# MAVProxy writes its logs to the working directory; keep them out of the bind mount.
cd /tmp
exec mavproxy.py --master="udpin:0.0.0.0:${MAVLINK_PORT:-14570}" \
  --load-module ollebo --daemon --non-interactive
