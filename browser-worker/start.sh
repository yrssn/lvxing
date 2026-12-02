#!/bin/bash
set -euo pipefail
: "${BROWSER_WORKER_TOKEN:?Set BROWSER_WORKER_TOKEN}"
: "${BROWSER_VNC_PASSWORD:?Set BROWSER_VNC_PASSWORD (8 characters)}"
if [ "${#BROWSER_VNC_PASSWORD}" -ne 8 ]; then
  echo 'BROWSER_VNC_PASSWORD must be exactly 8 characters (VNC protocol limit)' >&2; exit 1
fi
umask 077
mkdir -p /data/profile /tmp/vnc
x11vnc -storepasswd "$BROWSER_VNC_PASSWORD" /tmp/vnc/passwd >/dev/null
unset BROWSER_VNC_PASSWORD
Xvfb :99 -screen 0 1440x1000x24 -nolisten tcp &
for attempt in $(seq 1 50); do [ -S /tmp/.X11-unix/X99 ] && break; sleep .1; done
fluxbox >/tmp/fluxbox.log 2>&1 &
x11vnc -display :99 -rfbauth /tmp/vnc/passwd -localhost -forever -shared -rfbport 5900 >/tmp/vnc.log 2>&1 &
websockify --web /usr/share/novnc 6080 localhost:5900 >/tmp/novnc.log 2>&1 &
python -m uvicorn app:app --host 0.0.0.0 --port 8090 --workers 1 --no-access-log &
trap 'kill $(jobs -pr) 2>/dev/null || true; wait || true' EXIT
# Restart the whole container if any critical child exits.
wait -n
exit 1
