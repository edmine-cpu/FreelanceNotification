#!/bin/sh
# Start a virtual screen, share it over noVNC on :6080 and open Google Chrome Stable with
# the persistent profile in /profile using the same browser as the bot.
set -e

export DISPLAY=:99
Xvfb :99 -screen 0 1280x900x24 -nolisten tcp >/dev/null 2>&1 &
sleep 1
x11vnc -display :99 -forever -shared -nopw -localhost -quiet >/dev/null 2>&1 &
websockify --web /usr/share/novnc 0.0.0.0:6080 localhost:5900 >/dev/null 2>&1 &

rm -f /profile/SingletonLock /profile/SingletonSocket /profile/SingletonCookie

exec google-chrome-stable --no-sandbox --user-data-dir=/profile --password-store=basic \
    --no-first-run --no-default-browser-check --window-position=0,0 --window-size=1280,900 \
    "${START_URL:-https://freelancehunt.com/}"
