#!/bin/bash
# Build RigDeck Surface live ISO (Debian trixie, UEFI x86_64, live-boot).
# Run as root on Debian/Ubuntu with: debootstrap squashfs-tools xorriso grub-efi-amd64-bin dosfstools mtools
# Output: rigdeck-surface.iso  (live only, NO installer, internal drive untouched)
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"; APP="$HERE/../app/rigdeck_surface.py"
WORK="${WORK:-$HERE/work}"; ROOTFS="$WORK/rootfs"; ISO_DIR="$WORK/iso"
mkdir -p "$ROOTFS" "$ISO_DIR/live" "$ISO_DIR/boot/grub" "$ISO_DIR/EFI/BOOT"
if [ ! -e "$ROOTFS/etc/debian_version" ]; then
  debootstrap --arch=amd64 --components=main,contrib,non-free,non-free-firmware \
    --include=ca-certificates trixie "$ROOTFS" https://deb.debian.org/debian
fi
cp /etc/resolv.conf "$ROOTFS/etc/resolv.conf" || true
cat > "$ROOTFS/etc/apt/sources.list" <<'EOF'
deb https://deb.debian.org/debian trixie main contrib non-free non-free-firmware
deb https://deb.debian.org/debian-security trixie-security main contrib non-free non-free-firmware
EOF
mount --bind /dev "$ROOTFS/dev" 2>/dev/null || true
mount -t proc proc "$ROOTFS/proc" 2>/dev/null || true
mount -t sysfs sys "$ROOTFS/sys" 2>/dev/null || true
chroot "$ROOTFS" /bin/bash -e <<'EOF'
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends \
  linux-image-amd64 live-boot systemd-sysv udev dbus \
  xserver-xorg-core xserver-xorg-video-intel xserver-xorg-input-libinput xinit x11-xserver-utils \
  python3 python3-tk alsa-utils firmware-linux-free firmware-misc-nonfree firmware-libertas \
  network-manager wpasupplicant iwd locales tzdata sudo less nano
apt-get clean; rm -rf /var/lib/apt/lists/*
echo "rigdeck" > /etc/hostname
id rigdeck || useradd -m -s /bin/bash -G audio,video,dialout,plugdev,sudo rigdeck
echo "rigdeck:rigdeck" | chpasswd
# Autostart: tty1 autologin -> startx -> app fullscreen. No installer anywhere.
mkdir -p /etc/systemd/system/getty@tty1.service.d
cat > /etc/systemd/system/getty@tty1.service.d/autologin.conf <<'EOC'
[Service]
ExecStart=
ExecStart=-/sbin/agetty --autologin rigdeck --noclear %I $TERM
EOC
cat > /home/rigdeck/.bash_profile <<'EOC'
if [ -z "$DISPLAY" ] && [ "$(tty)" = "/dev/tty1" ]; then exec startx -- -nocursor; fi
EOC
cat > /home/rigdeck/.xinitrc <<'EOC'
#!/bin/sh
xset s off -dpms
exec python3 /opt/rigdeck/rigdeck_surface.py --fullscreen --log /home/rigdeck/rigdeck-log.db
EOC
chmod +x /home/rigdeck/.xinitrc
chown -R rigdeck:rigdeck /home/rigdeck
systemctl enable NetworkManager || true
EOF
mkdir -p "$ROOTFS/opt/rigdeck"; cp "$APP" "$ROOTFS/opt/rigdeck/"
cp "$ROOTFS"/boot/vmlinuz-* "$ISO_DIR/live/vmlinuz"
cp "$ROOTFS"/boot/initrd.img-* "$ISO_DIR/live/initrd.img"
umount "$ROOTFS/dev" "$ROOTFS/proc" "$ROOTFS/sys" 2>/dev/null || true
rm -f "$ISO_DIR/live/filesystem.squashfs"
mksquashfs "$ROOTFS" "$ISO_DIR/live/filesystem.squashfs" -comp xz -e boot
cat > "$ISO_DIR/boot/grub/grub.cfg" <<'EOF'
set timeout=5
menuentry "RigDeck Surface (live, internal drive untouched)" {
  linux /live/vmlinuz boot=live components quiet splash persistence-label=persistence
  initrd /live/initrd.img
}
menuentry "RigDeck Surface (live, no persistence)" {
  linux /live/vmlinuz boot=live components quiet splash
  initrd /live/initrd.img
}
EOF
# UEFI standalone GRUB (unsigned: disable Secure Boot on Surface Pro 2, see README)
grub-mkstandalone -O x86_64-efi -o "$ISO_DIR/EFI/BOOT/BOOTX64.EFI" \
  "boot/grub/grub.cfg=$ISO_DIR/boot/grub/grub.cfg" 2>/dev/null || \
  cp /usr/lib/grub/x86_64-efi/monolithic/grubx64.efi "$ISO_DIR/EFI/BOOT/BOOTX64.EFI"
# EFI system partition image for El Torito UEFI boot
dd if=/dev/zero of="$ISO_DIR/boot/efi.img" bs=1M count=16 status=none
mkfs.vfat "$ISO_DIR/boot/efi.img" >/dev/null
mmd -i "$ISO_DIR/boot/efi.img" ::/EFI ::/EFI/BOOT
mcopy -i "$ISO_DIR/boot/efi.img" "$ISO_DIR/EFI/BOOT/BOOTX64.EFI" ::/EFI/BOOT/
xorriso -as mkisofs -iso-level 3 -full-iso9660-filenames -volid RIGDECK \
  -eltorito-alt-boot -e boot/efi.img -no-emul-boot \
  -isohybrid-gpt-basdat -append_partition 2 0xef "$ISO_DIR/boot/efi.img" \
  -o "$HERE/../rigdeck-surface.iso" "$ISO_DIR"
echo "Built $HERE/../rigdeck-surface.iso"; sha256sum "$HERE/../rigdeck-surface.iso"

# NOTE (2026-12-19): in restricted containers debootstrap may fail on chown.
# Alternative rootfs build that worked here:
#   mmdebstrap --mode=chrootless --variant=apt \
#     --components=main,contrib,non-free,non-free-firmware \
#     --include=linux-image-amd64,live-boot,systemd-sysv,udev,dbus,xserver-xorg-core,\
# xserver-xorg-video-intel,xserver-xorg-input-libinput,xinit,x11-xserver-utils,python3,\
# python3-tk,alsa-utils,firmware-linux-free,firmware-misc-nonfree,firmware-libertas,\
# network-manager,wpasupplicant,sudo,locales \
#     bookworm rootfs.tar http://deb.debian.org/debian
# then extract tar, inject app/autologin (see README), mksquashfs, GRUB EFI ISO as above.
