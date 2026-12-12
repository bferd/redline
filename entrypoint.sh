#!/bin/bash
# Starts the queue runner and the web server. If either stops, the container stops so Docker can restart it.
set -u
APP_DIR="${APP_DIR:-/app}"
export REDLINE_HOME="${REDLINE_HOME:-/config}"
mkdir -p "$REDLINE_HOME"

# the web server reads index.html from the data folder, so refresh it on every start
cp "$APP_DIR/index.html" "$REDLINE_HOME/index.html"

# first start only: point the media folder at /media (change it later in Settings)
if [ ! -f "$REDLINE_HOME/settings.json" ]; then
  printf '{\n "media_root": "%s"\n}\n' "${REDLINE_MEDIA_ROOT:-/media}" > "$REDLINE_HOME/settings.json"
fi

cd "$APP_DIR"
python3 runner.py &
RUNNER=$!
python3 server.py &
SERVER=$!

stop() { kill "$RUNNER" "$SERVER" 2>/dev/null; wait; }
trap 'stop; exit 0' TERM INT

wait -n "$RUNNER" "$SERVER"
CODE=$?
echo "Redline: a process stopped (exit $CODE), stopping the container" >&2
stop
exit "$CODE"
