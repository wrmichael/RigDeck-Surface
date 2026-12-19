#!/bin/bash
# Build Raspberry Pi ARM64 SD image: Raspberry Pi OS Lite + RigDeck autostart.
# Run as root on Linux. Needs: curl, xz-utils, kpartx or loop mount, e2fsprogs.
# Output: rigdeck-pi.img  (flash with Raspberry Pi Imager / balenaEtcher / dd)
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"; APP="$HERE/../app/rigdeck_surface.py"
WORK="${WORK:-$HERE/work-pi}"; mkdir -p "$WORK"; cd "$WORK"
IMG_URL="${IMG_URL:-https://downloads.raspberrypi.com/raspios_lite_arm64/images/raspios_lite_arm64-2026-12-18/2026-12-18-raspios-trixie-arm64-lite.img.xz}"
if [ ! -f base.img ]; then
  curl -L -o base.img.xz "$IMG_URL"; xz -dk base.img.xz; mv base.img base.img.tmp 2>/dev/null || true
  ls *.img >/dev/null 2>&1 && mv "$(ls *.img | head -1)" base.img || mv base.img.tmp base.img
fi
cp base.img rigdeck-pi.img
# Grow image by 1GB for app/packages headroom
truncate -s +1G rigdeck-pi.img
LOOP=$(losetup -fP --show rigdeck-pi.img)
trap 'umount mnt/boot mnt 2>/dev/null || true; losetup -d "$LOOP" || true' EXIT
parted -s "$LOOP" resizepart 2 100% || true
e2fsck -fy "${LOOP}p2" || true; resize2fs "${LOOP}p2" || true
mkdir -p mnt; mount "${LOOP}p2" mnt; mkdir -p mnt/boot/firmware
mount "${LOOP}p1" mnt/boot/firmware 2>/dev/null || mount "${LOOP}p1" mnt/boot || true
# Inject app (pure Python, ARM64-safe) + first-boot installer for python3-tk/X
mkdir -p mnt/opt/rigdeck; cp "$APP" mnt/opt/rigdeck/
cat > mnt/opt/rigdeck/firstboot.sh <<'EOF'
#!/bin/bash
# Runs once on the Pi (needs network): install GUI deps, set autostart.
set -e
apt-get update
apt-get install -y --no-install-recommends python3-tk alsa-utils xserver-xorg-core \
  xserver-xorg-input-libinput xinit x11-xserver-utils
usermod -aG dialout,audio,video pi || true
chsh -s /bin/bash pi || true
cat > /home/pi/.bash_profile <<'EOC'
if [ -z "$DISPLAY" ] && [ "$(tty)" = "/dev/tty1" ]; then exec startx -- -nocursor; fi
EOC
cat > /home/pi/.xinitrc <<'EOC'
#!/bin/sh
xset s off -dpms
exec python3 /opt/rigdeck/rigdeck_surface.py --fullscreen --log /home/pi/rigdeck-log.db
EOC
chmod +x /home/pi/.xinitrc; chown -R pi:pi /home/pi
systemctl disable rigdeck-firstboot.service || true
systemctl restart getty@tty1.service || true
EOF
chmod +x mnt/opt/rigdeck/firstboot.sh
cat > mnt/etc/systemd/system/rigdeck-firstboot.service <<'EOF'
[Unit]
Description=RigDeck first-boot setup
After=network-online.target
Wants=network-online.target
[Service]
Type=oneshot
ExecStart=/opt/rigdeck/firstboot.sh
[Install]
WantedBy=multi-user.target
EOF
mkdir -p mnt/etc/systemd/system/multi-user.target.wants
ln -sf /etc/systemd/system/rigdeck-firstboot.service \
  mnt/etc/systemd/system/multi-user.target.wants/rigdeck-firstboot.service
# Autologin pi on tty1. Stock Pi OS Lite ships pi with a nologin shell and
# userconfig.service enabled; autologin would fail and the user wizard would
# rename pi, so give pi a real shell and disable the wizard.
sed -i 's|^pi:\([^:]*\):1000:1000::/home/pi:/usr/sbin/nologin$|pi:\1:1000:1000::/home/pi:/bin/bash|' mnt/etc/passwd
rm -f mnt/etc/systemd/system/multi-user.target.wants/userconfig.service
mkdir -p mnt/etc/systemd/system/getty@tty1.service.d
cat > mnt/etc/systemd/system/getty@tty1.service.d/autologin.conf <<'EOF'
[Service]
ExecStart=
ExecStart=-/sbin/agetty --autologin pi --noclear %I $TERM
EOF
sync; umount mnt/boot/firmware mnt/boot mnt 2>/dev/null || umount mnt
losetup -d "$LOOP"; trap - EXIT
mv rigdeck-pi.img "$HERE/../rigdeck-pi.img"
sha256sum "$HERE/../rigdeck-pi.img"; ls -lh "$HERE/../rigdeck-pi.img"
echo "Flash rigdeck-pi.img to SD with Raspberry Pi Imager. First boot needs network once (installs GUI deps), then RigDeck autostarts."
