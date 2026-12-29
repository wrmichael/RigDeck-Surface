#!/bin/sh
# Set system clock from GPS UTC stamp "YYYY-MM-DD HH:MM:SS" (validated), or
# "install-service": install web unit/sudoers. The delegate exists because
# Pis flashed before the installer existed only sudo-allow this script;
# Update stages new files in /opt/rigdeck then calls this to self-install.
case "$1" in
  install-service)
    exec /bin/sh /opt/rigdeck/rigdeck-install-service.sh ;;
  [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]\ [0-9][0-9]:[0-9][0-9]:[0-9][0-9])
    exec /usr/bin/date -u -s "$1" ;;
  *) echo "bad timestamp" >&2; exit 2 ;;
esac
