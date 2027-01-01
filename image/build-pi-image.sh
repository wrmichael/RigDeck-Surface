#!/bin/bash
# Build Raspberry Pi ARM64 SD image: Raspberry Pi OS Lite + RigDeck,
# fully headless:
#  - No configured Wi-Fi (and no Ethernet): broadcasts AP "RigDeck-Setup"
#    (password rigdeck-setup), setup page http://10.42.0.1/ to save home
#    Wi-Fi (priority 100) + phone hotspot (50), or Skip Wi-Fi to stay on
#    the hotspot and control the radio at http://10.42.0.1/ offline;
#    first-boot package install then runs over Wi-Fi/Ethernet.
#  - Hostname rigdeck (rigdeck.local via avahi), SSH on (pi / rigdeck),
#    RigDeck GUI on Xvfb + VNC rigdeck.local:5900 (password rigdeck).
# Change those passwords after first login (passwd; x11vnc -storepasswd).
# Re-enter Wi-Fi setup: create empty file "rigdeck-wifi-reset" on the
# boot/FAT partition (forgets saved Wi-Fi + hotspot mode), or
# "rigdeck-wifi-add" to add networks keeping saved ones.
#
# No loop mount needed: files are injected into the ext4 partition with
# debugfs, so this runs in VMs/containers without loop devices.
# Needs: curl, xz-utils, e2fsprogs (debugfs), openssl, python3.
# Output: rigdeck-pi.img + rigdeck-pi.img.xz
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"; APP="$HERE/../app/rigdeck_surface.py"
WORK="${WORK:-$HERE/work-pi}"; mkdir -p "$WORK"; cd "$WORK"
IMG_URL="${IMG_URL:-https://downloads.raspberrypi.com/raspios_lite_arm64/images/raspios_lite_arm64-2026-12-18/2026-12-18-raspios-trixie-arm64-lite.img.xz}"
if [ ! -f base.img ]; then
  curl -L -o base.img.xz "$IMG_URL"; xz -dk base.img.xz
  for f in *.img; do [ "$f" = base.img ] || mv "$f" base.img; done
fi
cp base.img rigdeck-pi.img

# Partition 2 offset from the MBR (no parted/loop needed)
OFFSET=$(python3 - <<'PY'
import struct
with open("rigdeck-pi.img","rb") as f:
    mbr = f.read(512)
entry = mbr[446+16:446+32]
start_lba = struct.unpack("<I", entry[8:12])[0]
print(start_lba * 512)
PY
)
echo "ext4 partition offset: $OFFSET"
IMG="rigdeck-pi.img?offset=$OFFSET"

# --- stage edited account/host files -------------------------------------
mkdir -p stage
debugfs -R "cat /etc/passwd" "$IMG" 2>/dev/null > stage/passwd
debugfs -R "cat /etc/shadow" "$IMG" 2>/dev/null > stage/shadow
debugfs -R "cat /etc/hosts"  "$IMG" 2>/dev/null > stage/hosts
# pi: real shell (was nologin) + documented password "rigdeck"
sed -i 's|^pi:\([^:]*\):1000:1000::/home/pi:/usr/sbin/nologin$|pi:\1:1000:1000::/home/pi:/bin/bash|' stage/passwd
HASH=$(openssl passwd -6 rigdeck)
python3 - "$HASH" <<'PY'
import sys
lines = open("stage/shadow").read().splitlines()
out = []
for line in lines:
    if line.startswith("pi:"):
        parts = line.split(":"); parts[1] = sys.argv[1]; line = ":".join(parts)
    out.append(line)
open("stage/shadow","w").write("\n".join(out) + "\n")
PY
# Wi-Fi country/radio pre-seed: base image ships WirelessEnabled=false and
# rfkill-blocked Wi-Fi until a country is set by the (removed) first-boot
# wizard, which kept the setup AP from ever appearing. Bake in US + on.
printf 'REGDOMAIN=US\n' > stage/crda
printf '[main]\nWirelessEnabled=true\n' > stage/NetworkManager.state
mkdir -p stage/timesyncd.conf.d
printf '[Time]\nNTP=0.pool.ntp.org 1.pool.ntp.org 2.pool.ntp.org 3.pool.ntp.org\nFallbackNTP=time.cloudflare.com time.google.com\n' > stage/timesyncd.conf.d/rigdeck.conf
printf 'country=US\nctrl_interface=DIR=/var/run/wpa_supplicant GROUP=netdev\nupdate_config=1\n' > stage/wpa_supplicant.conf
echo rigdeck > stage/hostname
sed -i 's/raspberrypi/rigdeck/g' stage/hosts
grep -q rigdeck stage/hosts || echo "127.0.1.1 rigdeck" >> stage/hosts

# --- debugfs injection ----------------------------------------------------
# write creates a new file; rm first where replacing. Units MUST be symlinks
# in multi-user.target.wants: systemd ignores regular files there (v2 bug:
# hardlink copies meant rigdeck services never ran, no AP, no log).
# debugfs symlink <linkname> <target>. userconfig wizard removed.
cat > stage/debugfs.cmds <<EOF
mkdir /opt/rigdeck
mkdir /etc/rigdeck
mkdir /home/pi/.vnc
rm /opt/rigdeck/rigdeck_surface.py
write $APP /opt/rigdeck/rigdeck_surface.py
sif /opt/rigdeck/rigdeck_surface.py mode 0100755
sif /opt/rigdeck/rigdeck_surface.py uid 1000
sif /opt/rigdeck/rigdeck_surface.py gid 1000
rm /opt/rigdeck/rigdeck_web.py
write $HERE/../app/rigdeck_web.py /opt/rigdeck/rigdeck_web.py
sif /opt/rigdeck/rigdeck_web.py mode 0100755
sif /opt/rigdeck/rigdeck_web.py uid 1000
sif /opt/rigdeck/rigdeck_web.py gid 1000
rm /opt/rigdeck/rigdeck_board.py
write $HERE/../app/rigdeck_board.py /opt/rigdeck/rigdeck_board.py
sif /opt/rigdeck/rigdeck_board.py mode 0100755
sif /opt/rigdeck/rigdeck_board.py uid 1000
sif /opt/rigdeck/rigdeck_board.py gid 1000
rm /opt/rigdeck/board.html
write $HERE/../app/board.html /opt/rigdeck/board.html
sif /opt/rigdeck/board.html mode 0100644
sif /opt/rigdeck/board.html uid 1000
sif /opt/rigdeck/board.html gid 1000
rm /opt/rigdeck/sim_test.py
write $HERE/../app/sim_test.py /opt/rigdeck/sim_test.py
sif /opt/rigdeck/sim_test.py mode 0100755
sif /opt/rigdeck/sim_test.py uid 1000
sif /opt/rigdeck/sim_test.py gid 1000
sif /opt/rigdeck uid 1000
sif /opt/rigdeck gid 1000
rm /opt/rigdeck/rigdeck-wifi-setup.py
write $HERE/pi/rigdeck-wifi-setup.py /opt/rigdeck/rigdeck-wifi-setup.py
sif /opt/rigdeck/rigdeck-wifi-setup.py mode 0100755
sif /opt/rigdeck/rigdeck-wifi-setup.py uid 1000
sif /opt/rigdeck/rigdeck-wifi-setup.py gid 1000
rm /opt/rigdeck/firstboot.sh
write $HERE/pi/firstboot.sh /opt/rigdeck/firstboot.sh
sif /opt/rigdeck/firstboot.sh mode 0100755
sif /opt/rigdeck/firstboot.sh uid 1000
sif /opt/rigdeck/firstboot.sh gid 1000
rm /opt/rigdeck/rigdeck-gui.sh
write $HERE/pi/rigdeck-gui.sh /opt/rigdeck/rigdeck-gui.sh
sif /opt/rigdeck/rigdeck-gui.sh mode 0100755
sif /opt/rigdeck/rigdeck-gui.sh uid 1000
sif /opt/rigdeck/rigdeck-gui.sh gid 1000
rm /etc/systemd/system/rigdeck-wifi-setup.service
write $HERE/pi/rigdeck-wifi-setup.service /etc/systemd/system/rigdeck-wifi-setup.service
sif /etc/systemd/system/rigdeck-wifi-setup.service mode 0100644
rm /etc/systemd/system/rigdeck-firstboot.service
write $HERE/pi/rigdeck-firstboot.service /etc/systemd/system/rigdeck-firstboot.service
sif /etc/systemd/system/rigdeck-firstboot.service mode 0100644
rm /etc/systemd/system/rigdeck-gui.service
write $HERE/pi/rigdeck-gui.service /etc/systemd/system/rigdeck-gui.service
sif /etc/systemd/system/rigdeck-gui.service mode 0100644
rm /etc/systemd/system/multi-user.target.wants/rigdeck-wifi-setup.service
symlink /etc/systemd/system/multi-user.target.wants/rigdeck-wifi-setup.service /etc/systemd/system/rigdeck-wifi-setup.service
rm /etc/systemd/system/multi-user.target.wants/rigdeck-firstboot.service
symlink /etc/systemd/system/multi-user.target.wants/rigdeck-firstboot.service /etc/systemd/system/rigdeck-firstboot.service
rm /etc/systemd/system/multi-user.target.wants/rigdeck-gui.service
symlink /etc/systemd/system/multi-user.target.wants/rigdeck-gui.service /etc/systemd/system/rigdeck-gui.service
rm /etc/systemd/system/rigdeck-web.service
write $HERE/pi/rigdeck-web.service /etc/systemd/system/rigdeck-web.service
sif /etc/systemd/system/rigdeck-web.service mode 0100644
rm /etc/systemd/system/multi-user.target.wants/rigdeck-web.service
symlink /etc/systemd/system/multi-user.target.wants/rigdeck-web.service /etc/systemd/system/rigdeck-web.service
rm /opt/rigdeck/rigdeck-install-service.sh
write $HERE/pi/rigdeck-install-service.sh /opt/rigdeck/rigdeck-install-service.sh
sif /opt/rigdeck/rigdeck-install-service.sh mode 0100755
rm /opt/rigdeck/rigdeck-web.service
write $HERE/pi/rigdeck-web.service /opt/rigdeck/rigdeck-web.service
sif /opt/rigdeck/rigdeck-web.service mode 0100644
rm /opt/rigdeck/rigdeck-sudoers
write $HERE/pi/rigdeck-sudoers /opt/rigdeck/rigdeck-sudoers
sif /opt/rigdeck/rigdeck-sudoers mode 0100644
rm /opt/rigdeck/rigdeck-setclock.sh
write $HERE/pi/rigdeck-setclock.sh /opt/rigdeck/rigdeck-setclock.sh
sif /opt/rigdeck/rigdeck-setclock.sh mode 0100755
rm /opt/rigdeck/rigdeck-power.sh
write $HERE/pi/rigdeck-power.sh /opt/rigdeck/rigdeck-power.sh
sif /opt/rigdeck/rigdeck-power.sh mode 0100755
rm /etc/sudoers.d/rigdeck-update
write $HERE/pi/rigdeck-sudoers /etc/sudoers.d/rigdeck-update
sif /etc/sudoers.d/rigdeck-update mode 0100440
mkdir /etc/systemd/system/sysinit.target.wants
rm /etc/systemd/system/sysinit.target.wants/systemd-timesyncd.service
symlink /etc/systemd/system/sysinit.target.wants/systemd-timesyncd.service /lib/systemd/system/systemd-timesyncd.service
mkdir /etc/systemd/timesyncd.conf.d
rm /etc/systemd/timesyncd.conf.d/rigdeck.conf
write $WORK/stage/timesyncd.conf.d/rigdeck.conf /etc/systemd/timesyncd.conf.d/rigdeck.conf
sif /etc/systemd/timesyncd.conf.d/rigdeck.conf mode 0100644
rm /etc/systemd/system/multi-user.target.wants/ssh.service
symlink /etc/systemd/system/multi-user.target.wants/ssh.service /lib/systemd/system/ssh.service
rm /etc/systemd/system/multi-user.target.wants/userconfig.service
mkdir /etc/systemd/system/getty@tty1.service.d
rm /etc/systemd/system/getty@tty1.service.d/autologin.conf
write $WORK/stage/autologin.conf /etc/systemd/system/getty@tty1.service.d/autologin.conf
sif /etc/systemd/system/getty@tty1.service.d/autologin.conf mode 0100644
rm /etc/passwd
write $WORK/stage/passwd /etc/passwd
sif /etc/passwd mode 0100644
rm /etc/shadow
write $WORK/stage/shadow /etc/shadow
sif /etc/shadow mode 0100640
sif /etc/shadow gid 42
rm /etc/hostname
write $WORK/stage/hostname /etc/hostname
sif /etc/hostname mode 0100644
rm /etc/hosts
write $WORK/stage/hosts /etc/hosts
sif /etc/hosts mode 0100644
rm /etc/default/crda
write $WORK/stage/crda /etc/default/crda
sif /etc/default/crda mode 0100644
rm /var/lib/NetworkManager/NetworkManager.state
write $WORK/stage/NetworkManager.state /var/lib/NetworkManager/NetworkManager.state
sif /var/lib/NetworkManager/NetworkManager.state mode 0100644
mkdir /etc/wpa_supplicant
rm /etc/wpa_supplicant/wpa_supplicant.conf
write $WORK/stage/wpa_supplicant.conf /etc/wpa_supplicant/wpa_supplicant.conf
sif /etc/wpa_supplicant/wpa_supplicant.conf mode 0100600
sif /home/pi/.vnc uid 1000
sif /home/pi/.vnc gid 1000
sif /home/pi/.vnc mode 040755
EOF
cat > stage/autologin.conf <<'EOF'
[Service]
ExecStart=
ExecStart=-/sbin/agetty --autologin pi --noclear %I $TERM
EOF
debugfs -w -f stage/debugfs.cmds "$IMG" > stage/debugfs.log 2>&1 || true
grep -v -E 'debugfs [0-9]|File not found|already exists' stage/debugfs.log || true

# --- verify injection ------------------------------------------------------
for p in /opt/rigdeck/rigdeck_surface.py /opt/rigdeck/rigdeck-wifi-setup.py \
         /opt/rigdeck/firstboot.sh /opt/rigdeck/rigdeck-gui.sh \
         /etc/systemd/system/rigdeck-wifi-setup.service \
         /etc/systemd/system/multi-user.target.wants/rigdeck-wifi-setup.service \
         /etc/systemd/system/multi-user.target.wants/ssh.service; do
  debugfs -R "stat $p" "$IMG" 2>/dev/null | grep -q '^Inode:' \
    || { echo "MISSING in image: $p"; exit 1; }
done
debugfs -R "cat /opt/rigdeck/rigdeck_surface.py" "$IMG" 2>/dev/null > stage/verify-app.py
grep -q -- '--call' stage/verify-app.py \
  || { echo "new app code (--call) not in image"; exit 1; }
# dump to files first: grep -q + pipefail + debugfs SIGPIPE = false failure
debugfs -R "cat /opt/rigdeck/rigdeck-wifi-setup.py" "$IMG" 2>/dev/null > stage/verify-setup.py
for pat in 'RigDeck-Setup' 'rigdeck-setup.log' 'do_wifi_country' '"bg"' 'ipv4.method.*shared' 'Skip Wi-Fi' 'hotspot-mode' 'autoconnect-priority' 'rigdeck-wifi-add'; do
  grep -q "$pat" stage/verify-setup.py \
    || { echo "Wi-Fi setup v2 marker missing in image: $pat"; exit 1; }
done
cmp stage/verify-setup.py "$HERE/pi/rigdeck-wifi-setup.py" \
  || { echo "setup script in image differs from source"; exit 1; }
debugfs -R "cat /opt/rigdeck/firstboot.sh" "$IMG" 2>/dev/null > stage/verify-firstboot.sh
cmp stage/verify-firstboot.sh "$HERE/pi/firstboot.sh" \
  || { echo "firstboot script in image differs from source"; exit 1; }
grep -q 'systemctl start --no-block rigdeck-gui' stage/verify-firstboot.sh \
  || { echo "firstboot --no-block deadlock fix missing in image"; exit 1; }
debugfs -R "cat /opt/rigdeck/rigdeck_web.py" "$IMG" 2>/dev/null > stage/verify-web.py
cmp stage/verify-web.py "$HERE/../app/rigdeck_web.py" \
  || { echo "web app in image differs from source"; exit 1; }
for pat in 'RigDeck Web' 'do_update' 'bind_servers' 'CAP_NET_BIND_SERVICE' 'UPDATE_FILES' 'IC-7100' 'FTX-1' 'Xiegu X5105' 'aprs_beacon' 'collect_log' 'ft8_tones' 'psk31_decode_wav' 'afsk1200_decode_wav' 'qrz_lookup' 'LOGIN_HTML' 'rigdeck-setclock'; do
  grep -q "$pat" stage/verify-web.py || { echo "web marker missing in image: $pat"; exit 1; }
done
debugfs -R "cat /var/lib/NetworkManager/NetworkManager.state" "$IMG" 2>/dev/null > stage/verify-nm.state
grep -q 'WirelessEnabled=true' stage/verify-nm.state \
  || { echo "WirelessEnabled=true not in image"; exit 1; }
debugfs -R "cat /etc/default/crda" "$IMG" 2>/dev/null > stage/verify-crda
grep -q 'REGDOMAIN=US' stage/verify-crda \
  || { echo "REGDOMAIN=US not in image"; exit 1; }
debugfs -R "cat /etc/wpa_supplicant/wpa_supplicant.conf" "$IMG" 2>/dev/null > stage/verify-wpa.conf
grep -q 'country=US' stage/verify-wpa.conf \
  || { echo "country=US not in image"; exit 1; }
for u in rigdeck-wifi-setup rigdeck-firstboot rigdeck-gui rigdeck-web ssh; do
  debugfs -R "stat /etc/systemd/system/multi-user.target.wants/$u.service" "$IMG" 2>/dev/null > stage/verify-link.txt
  grep -q 'Type: symlink' stage/verify-link.txt || { echo "wants entry not a symlink: $u"; exit 1; }
done
debugfs -R "cat /etc/systemd/system/rigdeck-web.service" "$IMG" 2>/dev/null > stage/verify-web.service
grep -q 'AmbientCapabilities=CAP_NET_BIND_SERVICE' stage/verify-web.service \
  || { echo "rigdeck-web.service lacks AmbientCapabilities in image"; exit 1; }
grep -q -- '--port 80' stage/verify-web.service \
  || { echo "rigdeck-web.service not port 80 in image"; exit 1; }
echo "verified: app (--call), web UI+login+logs+FT8/PSK/AFSK/QRZ/BBS/map, Wi-Fi AP, preseed, symlink units, ssh"

mv rigdeck-pi.img "$HERE/../rigdeck-pi.img"
xz -k -f -T0 "$HERE/../rigdeck-pi.img"
sha256sum "$HERE/../rigdeck-pi.img" "$HERE/../rigdeck-pi.img.xz"
ls -lh "$HERE/../rigdeck-pi.img" "$HERE/../rigdeck-pi.img.xz"
echo "Flash rigdeck-pi.img.xz to SD. Headless: join AP RigDeck-Setup"
echo "(password rigdeck-setup), open http://10.42.0.1/ , save home +"
echo "phone-hotspot Wi-Fi, or Skip Wi-Fi to control at 10.42.0.1."
echo "Then SSH pi@rigdeck.local (password rigdeck), VNC rigdeck.local:5900"
echo "(password rigdeck). Change passwords after first login."
