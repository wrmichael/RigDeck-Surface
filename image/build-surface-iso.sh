#!/bin/bash
# Build rigdeck-surface.iso: Alpine 3.22 live (diskless), RigDeck OFFLINE.
#
# How it works: Alpine's initramfs installs /etc/apk/world from the boot
# media's local apk repositories (dirs containing .boot_repository) with
# --no-network. So we bake every needed .apk into a second local repo
# (apks-rigdeck/x86_64) on the ISO, signed with a throwaway RigDeck key
# whose public half is in the overlay (etc/apk/keys/) AND embedded in a
# repacked initramfs (so the plain-Alpine entry trusts it too; the stock
# initramfs is kept as a fallback boot entry). First boot needs NO network
# and runs NO apk. The internal drive is never touched (live RAM root).
#
# Build machine needs: xorriso, openssl, python3, cpio, gzip, and apk
# (apk.static from Alpine's apk-tools-static, or run on Alpine) with
# network access to dl-cdn.alpinelinux.org at BUILD time only.
# Input: a stock alpine-standard-3.22.x-x86_64.iso (its apks/, boot/,
# efi/ are reused untouched except grub/syslinux cfg + initramfs key).
#
# Usage: APK=/path/to/apk.static bash image/build-surface-iso.sh alpine-standard.iso
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
STOCK_ISO="${1:?usage: build-surface-iso.sh alpine-standard-3.22.x-x86_64.iso}"
APK="${APK:-apk}"
WORK="${WORK:-$HERE/work-surface}"
PKGS="alpine-base python3 python3-tkinter tk xorg-server xinit xset \
xf86-input-libinput mesa-dri-gallium alsa-utils linux-firmware-mrvl \
eudev dbus font-dejavu wpa_supplicant iw dhcpcd"
# NOTE: xf86-video-modesetting is provided by xorg-server (not a package);
# startx is in xinit; tkinter is python3-tkinter. All three were missing/
# wrong in the first build, which also tried to apk-add over the network
# on first boot (no Wi-Fi config, one USB port) -- hence this script.

mkdir -p "$WORK/iso" "$WORK/fetch" "$WORK/keys"
xorriso -osirrox on -indev "$STOCK_ISO" -extract / "$WORK/iso"
chmod -R u+w "$WORK/iso"
cp "$WORK/iso/boot/initramfs-lts" "$WORK/iso/boot/initramfs-lts-stock"

# Alpine signing keys (from the stock initramfs) to verify fetched pkgs
rm -rf "$WORK/initrd" && mkdir "$WORK/initrd"
(cd "$WORK/initrd" && gzip -dc "$WORK/iso/boot/initramfs-lts-stock" | cpio -idm --quiet)
cp "$WORK/initrd/etc/apk/keys/"*.pub "$WORK/keys/"

# Fetch the full dependency closure at build time
"$APK" fetch --recursive --no-cache --keys-dir "$WORK/keys" --arch x86_64 \
  -X https://dl-cdn.alpinelinux.org/alpine/v3.22/main \
  -X https://dl-cdn.alpinelinux.org/alpine/v3.22/community \
  -o "$WORK/fetch" $PKGS

# Throwaway signing key for the local repo (private half never shipped)
openssl genrsa -out "$WORK/rigdeck-surface.rsa" 2048
openssl rsa -in "$WORK/rigdeck-surface.rsa" -pubout \
  -out "$WORK/rigdeck-surface.rsa.pub"

# Local repo on the ISO + signed index (abuild-sign RSA256 format:
# prepend a cut tar.gz stream holding .SIGN.RSA256.<pubkey> over the index)
mkdir -p "$WORK/iso/apks-rigdeck/x86_64"
touch "$WORK/iso/apks-rigdeck/.boot_repository"
cp "$WORK/fetch/"*.apk "$WORK/iso/apks-rigdeck/x86_64/"
(cd "$WORK/iso/apks-rigdeck/x86_64" && \
  "$APK" index --keys-dir "$WORK/keys" --rewrite-arch x86_64 \
    -o APKINDEX.tar.gz *.apk)
python3 - "$WORK/iso/apks-rigdeck/x86_64/APKINDEX.tar.gz" \
  "$WORK/rigdeck-surface.rsa" rigdeck-surface.rsa.pub <<'PY'
import tarfile, io, gzip, subprocess, sys, zlib
index, priv, pubname = sys.argv[1], sys.argv[2], sys.argv[3]
data = open(index, 'rb').read(); rest = data; members = []
while rest:
    d = zlib.decompressobj(31); d.decompress(rest)
    members.append(rest[:len(rest)-len(d.unused_data)]); rest = d.unused_data
unsigned = members[-1]; open(index, 'wb').write(unsigned)
signame = f".SIGN.RSA256.{pubname}"
subprocess.run(["openssl", "dgst", "-sha256", "-sign", priv,
                "-out", "/tmp/rigdeck-sig.bin", index], check=True)
sig = open("/tmp/rigdeck-sig.bin", 'rb').read()
buf = io.BytesIO()
with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as t:
    info = tarfile.TarInfo(signame)
    info.size = len(sig); info.mode = 0o644; info.mtime = 0
    t.addfile(info, io.BytesIO(sig))
raw = buf.getvalue().rstrip(b"\0")
raw = raw.ljust(((len(raw)+511)//512)*512, b"\0")
open(index, 'wb').write(gzip.compress(raw, 9, mtime=0) + unsigned)
print("signed", index)
PY

# Overlay: world list + pubkey must match the signed repo above
rm -rf "$WORK/overlay" && cp -r "$HERE/overlay" "$WORK/overlay"
cp "$HERE/../app/rigdeck_surface.py" "$WORK/overlay/opt/rigdeck/"
mkdir -p "$WORK/overlay/etc/apk/keys"
cp "$WORK/rigdeck-surface.rsa.pub" "$WORK/overlay/etc/apk/keys/"
# keep the repo copy of the pubkey in sync with the ISO just built
cp "$WORK/rigdeck-surface.rsa.pub" "$HERE/overlay/etc/apk/keys/"
# OpenRC runlevel links (symlinks can't be stored via the GitHub push, so
# recreate them here; local.d/rigdeck.start also starts dbus as a backstop)
mkdir -p "$WORK/overlay/etc/runlevels/default"
ln -sf /etc/init.d/dbus  "$WORK/overlay/etc/runlevels/default/dbus"
ln -sf /etc/init.d/local "$WORK/overlay/etc/runlevels/default/local"
tar --owner=0 --group=0 --numeric-owner -czf "$WORK/iso/rigdeck.apkovl.tar.gz" \
  -C "$WORK/overlay" .

# Repack initramfs with the pubkey embedded (only change vs stock)
cp "$WORK/rigdeck-surface.rsa.pub" "$WORK/initrd/etc/apk/keys/"
(cd "$WORK/initrd" && find . -print0 | cpio --null -o -H newc --quiet \
  | gzip -9 > "$WORK/iso/boot/initramfs-lts")

cat > "$WORK/iso/boot/grub/grub.cfg" <<'EOF'
set timeout=5
set default=0
menuentry "RigDeck Surface (live OFFLINE, internal drive untouched)" {
  linux /boot/vmlinuz-lts modules=loop,squashfs,sd-mod,usb-storage quiet apkovl=/rigdeck.apkovl.tar.gz
  initrd /boot/initramfs-lts
}
menuentry "RigDeck Surface (fallback: stock Alpine initramfs + overlay)" {
  linux /boot/vmlinuz-lts modules=loop,squashfs,sd-mod,usb-storage quiet apkovl=/rigdeck.apkovl.tar.gz
  initrd /boot/initramfs-lts-stock
}
menuentry "Alpine Linux 3.22 (plain live, no RigDeck)" {
  linux /boot/vmlinuz-lts modules=loop,squashfs,sd-mod,usb-storage quiet
  initrd /boot/initramfs-lts
}
EOF
cat > "$WORK/iso/boot/syslinux/syslinux.cfg" <<'EOF'
DEFAULT rigdeck
TIMEOUT 50
PROMPT 1
LABEL rigdeck
  MENU LABEL RigDeck Surface (live OFFLINE, internal drive untouched)
  LINUX /boot/vmlinuz-lts
  INITRD /boot/initramfs-lts
  APPEND modules=loop,squashfs,sd-mod,usb-storage quiet apkovl=/rigdeck.apkovl.tar.gz
LABEL alpine
  MENU LABEL Alpine Linux 3.22 (plain live, no RigDeck)
  LINUX /boot/vmlinuz-lts
  INITRD /boot/initramfs-lts
  APPEND modules=loop,squashfs,sd-mod,usb-storage quiet
EOF

xorriso -as mkisofs -iso-level 3 -full-iso9660-filenames -volid RIGDECK -r -J \
  -eltorito-boot boot/syslinux/isolinux.bin \
  -eltorito-catalog boot/syslinux/boot.cat \
  -no-emul-boot -boot-load-size 4 -boot-info-table \
  -isohybrid-mbr "$WORK/iso/boot/syslinux/isohdpfx.bin" \
  -eltorito-alt-boot -e boot/grub/efi.img -no-emul-boot \
  -isohybrid-gpt-basdat -append_partition 2 0xef "$WORK/iso/boot/grub/efi.img" \
  -o "$HERE/../rigdeck-surface.iso" "$WORK/iso"
rm -f "$WORK/rigdeck-surface.rsa"   # private key is not kept or shipped
echo "Built $HERE/../rigdeck-surface.iso"
ls -lh "$HERE/../rigdeck-surface.iso"; sha256sum "$HERE/../rigdeck-surface.iso"
