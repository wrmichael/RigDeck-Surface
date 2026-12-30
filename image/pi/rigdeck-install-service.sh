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
# Unique hostname: two Pis both "rigdeck" collide in mDNS/multi.
# Only rename the factory default; a name Wayne set stays.
if [ -f /etc/rigdeck/station-name ]; then
  NEW=$(tr -cd 'a-z0-9-' < /etc/rigdeck/station-name)
  [ -n "$NEW" ] && [ "$NEW" != "$(hostname)" ] && { hostnamectl set-hostname "$NEW" || echo "$NEW" > /etc/hostname; sed -i "s/127.0.1.1.*/127.0.1.1 $NEW/" /etc/hosts || true; systemctl restart avahi-daemon >/dev/null 2>&1 || true; }
elif [ "$(hostname)" = "rigdeck" ]; then
  SUF=$(awk '/^Serial/{print substr($3,length($3)-3)}' /proc/cpuinfo)
  [ -n "$SUF" ] || SUF=$(cat /sys/class/net/wlan0/address 2>/dev/null | tr -d : | tail -c 5)
  if [ -n "$SUF" ]; then
    hostnamectl set-hostname "rigdeck-$SUF" || echo "rigdeck-$SUF" > /etc/hostname
    sed -i "s/127.0.1.1.*/127.0.1.1 rigdeck-$SUF/" /etc/hosts || true
    systemctl restart avahi-daemon >/dev/null 2>&1 || true
    echo "hostname set to rigdeck-$SUF (reboot if mDNS still shows rigdeck)"
  fi
fi
# FT8 needs NTP-synced clock: enable systemd-timesyncd over internet
timedatectl set-ntp true >/dev/null 2>&1 || true
systemctl enable --now systemd-timesyncd >/dev/null 2>&1 || true
systemctl enable rigdeck-web.service >/dev/null 2>&1 || true
echo "rigdeck-web.service installed (port 80, CAP_NET_BIND_SERVICE)"
