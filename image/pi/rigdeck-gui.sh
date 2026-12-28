#!/bin/sh
# Headless RigDeck: virtual X display + VNC so it can be seen/tested with
# no monitor attached. Connect a VNC viewer to rigdeck.local:5900.
export DISPLAY=:0 HOME=/home/pi
rm -f /tmp/.X0-lock
Xvfb :0 -screen 0 1280x800x24 &
XVFB=$!
i=0
while [ ! -e /tmp/.X11-unix/X0 ] && [ $i -lt 50 ]; do sleep 0.2; i=$((i+1)); done
x11vnc -display :0 -rfbauth /home/pi/.vnc/passwd -forever -shared -bg -quiet
exec python3 /opt/rigdeck/rigdeck_surface.py --fullscreen --log /home/pi/rigdeck-log.db
