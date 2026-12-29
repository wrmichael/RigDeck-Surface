#!/bin/sh
# Reboot or shut down the Pi. Run as root via narrow sudoers (Settings
# Reboot/Shutdown buttons), or delegated from rigdeck-setclock.sh on Pis
# flashed before this helper existed.
case "$1" in
  reboot)   exec /usr/bin/systemctl reboot ;;
  shutdown|poweroff) exec /usr/bin/systemctl poweroff ;;
  *) echo "usage: $0 reboot|shutdown" >&2; exit 2 ;;
esac
