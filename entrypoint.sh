#!/bin/sh
# Start the loopback-only PO-token provider, then Svidious.
# Set POT_PROVIDER=0 to run Svidious alone.
set -eu

pot_pid=""
app_pid=""

stop_all() {
    [ -n "$app_pid" ] && kill "$app_pid" 2>/dev/null || true
    [ -n "$pot_pid" ] && kill "$pot_pid" 2>/dev/null || true
}
trap 'stop_all; exit 143' TERM
trap 'stop_all; exit 130' INT

if [ "${POT_PROVIDER:-1}" != "0" ] && [ -f /opt/bgutil-pot-provider/build/main.js ]; then
    node /opt/bgutil-pot-provider/build/main.js \
        --host 127.0.0.1 --port 4416 &
    pot_pid=$!
    # Wait briefly for the provider so the first watch request does not
    # race it. If it never comes up, start Svidious anyway; extraction
    # then simply runs without PO tokens.
    i=0
    while [ "$i" -lt 50 ]; do
        if python3 -c 'import urllib.request; urllib.request.urlopen("http://127.0.0.1:4416/ping", timeout=1)' >/dev/null 2>&1; then
            break
        fi
        kill -0 "$pot_pid" 2>/dev/null || break
        i=$((i + 1))
        sleep 0.2
    done
else
    # Do not let yt-dlp chase a provider that is not running.
    POT_PROVIDER_URL=""
    export POT_PROVIDER_URL
fi

python3 app.py &
app_pid=$!

set +e
wait "$app_pid"
status=$?
set -e
[ -n "$pot_pid" ] && kill "$pot_pid" 2>/dev/null || true
exit "$status"
