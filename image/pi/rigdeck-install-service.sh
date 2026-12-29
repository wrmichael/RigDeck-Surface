#!/bin/sh
# Install RigDeck web systemd unit + sudoers from /opt/rigdeck (staged by the
# Update button), then daemon-reload. Run as root via sudoers. Idempotent.
set -e
SRC=/opt/rigdeck
[ -f "$SRC/rigdeck-web.service" ] || { echo "no $SRC/rigdeck-web.service" >&2; exit 1; }
grep -q CAP_NET_BIND_SERVICE "$SRC/rigdeck-web.service" || { echo "unit lacks CAP_NET_BIND_SERVICE" >&2; exit 1; }
install -m 0644 "$SRC/rigdeck-web.service" /etc/systemd/system/rigdeck-web.service
if [ -f "$SRC/rigdeck-sudoers" ]; then
  visudo -cf "$SRC/rigdeck-sudoers" >/dev/null
  install -m 0440 "$SRC/rigdeck-sudoers" /etc/sudoers.d/rigdeck-update
fi
systemctl daemon-reload
# FT8 needs NTP-synced clock: enable systemd-timesyncd over internet
timedatectl set-ntp true >/dev/null 2>&1 || true
systemctl enable --now systemd-timesyncd >/dev/null 2>&1 || true
systemctl enable rigdeck-web.service >/dev/null 2>&1 || true
echo "rigdeck-web.service installed (port 80, CAP_NET_BIND_SERVICE)"
