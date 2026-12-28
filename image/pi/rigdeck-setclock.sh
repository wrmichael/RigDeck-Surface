#!/bin/sh
# Set system clock from GPS UTC stamp "YYYY-MM-DD HH:MM:SS" (validated).
case "$1" in
  [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]\ [0-9][0-9]:[0-9][0-9]:[0-9][0-9])
    exec /usr/bin/date -u -s "$1" ;;
  *) echo "bad timestamp" >&2; exit 2 ;;
esac
