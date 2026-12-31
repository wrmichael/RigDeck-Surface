#!/bin/bash
# Runs once on the Pi, after Wi-Fi setup (or Ethernet): install GUI/VNC
# packages, then start RigDeck headless (Xvfb + VNC). Needs network, which
# the setup AP flow provides over home Wi-Fi - Ethernet not required.
set -e
# Hotspot (skip-Wi-Fi) field mode with no Ethernet: no internet for apt.
# Defer firstboot (do not mark done) so web radio control starts now;
# it runs on a later boot once Wi-Fi/Ethernet is set up.
if [ -f /etc/rigdeck/hotspot-mode ] && ! ip route show default dev eth0 | grep -q .; then
  echo "hotspot mode, no Ethernet: deferring first-boot package install"
  exit 0
fi
for i in $(seq 1 30); do
  apt-get update && break
  echo "apt-get update failed (try $i); retrying in 10s"
  sleep 10
done
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
  python3-tk alsa-utils xvfb x11vnc wsjtx
timedatectl set-ntp true || true
systemctl enable --now systemd-timesyncd || true
usermod -aG dialout,audio,video,adm,systemd-journal pi || true
mkdir -p /home/pi/.vnc /etc/rigdeck
# VNC password "rigdeck" (documented; change with: x11vnc -storepasswd)
x11vnc -storepasswd rigdeck /home/pi/.vnc/passwd
chown -R pi:pi /home/pi
# Port 80 unit (AmbientCapabilities) + sudoers, if staged in /opt/rigdeck
[ -f /opt/rigdeck/rigdeck-install-service.sh ] && sh /opt/rigdeck/rigdeck-install-service.sh || true
touch /etc/rigdeck/firstboot-done
# --no-block: rigdeck-gui is After=rigdeck-firstboot, so a blocking start
# here deadlocks (GUI job waits for this oneshot, this waits for GUI).
# Hardware-proved on Pi 400 v3 (manual stop/start worked around it).
systemctl start --no-block rigdeck-gui.service || true
