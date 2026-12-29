#!/bin/sh
# Installs or updates the host side of the bot's Claude Code calls. Run as root.
set -eu

if [ "$(id -u)" != 0 ]; then
    echo "Run this installer as root." >&2
    exit 1
fi
owner=codex-video
script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
test -x "/home/$owner/.local/bin/claude"

install -d -m 755 /usr/local/lib/freelancenotify-claude
install -m 644 "$script_dir/runner.py" /usr/local/lib/freelancenotify-claude/
install -m 644 "$script_dir/freelancenotify-claude.socket" "$script_dir/freelancenotify-claude@.service" \
    /etc/systemd/system/
systemctl daemon-reload
systemctl enable freelancenotify-claude.socket
systemctl restart freelancenotify-claude.socket
echo "Claude Code socket installed. Logs: journalctl -u 'freelancenotify-claude@*'"
