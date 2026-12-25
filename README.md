# RigDeck Surface (+ Raspberry Pi)

RigDeck-style FT8 station / logger / control head as a Linux touchscreen app.
Pure Python 3 standard library (tkinter, sqlite3, termios serial) — **no x86-only
dependencies, runs on x86_64 and ARM64 (Raspberry Pi)**.

Features: band/mode/frequency controls, waterfall (tap to set TX audio freq),
band-activity list (tap a line, Work/Log), Enable/HALT TX, CQ, UTC clock,
SQLite QSO log with ADIF export, Kenwood-style CAT over USB serial
(QMX/QMX+ subset: FA/MD/TX/RX), demo mode with clearly-labelled `[DEMO]` decodes
when no radio is attached, real-audio waterfall plumbing via ALSA `arecord`,
and a `--decoder-cmd` hook to plug in a real FT8 decoder (e.g. WSJT-X `jt9`).

> Honest status: FT8 *decoding* is demo/mock unless you wire `--decoder-cmd`.
> CAT, logging, ADIF, UI and demo mode are real and tested headless.
> Not yet tested on real Surface Pro 2 / Pi hardware.

## 1) Surface Pro 2 — boot from thumb drive (internal drive untouched)

The ISO is a **live Alpine Linux 3.22** system (diskless: root filesystem in
RAM): no installer, nothing writes to the internal SSD. Remove the thumb
drive and Windows boots as before.

**It boots fully OFFLINE.** Every package RigDeck needs (Python 3, Tk, Xorg,
libinput touch, Mesa, ALSA, Marvell Wi-Fi firmware, …) is baked into the ISO
as a local apk repository (`apks-rigdeck/`) and installed by the initramfs
from the stick itself — first boot needs no network, no Wi-Fi setup, and
runs no `apk` downloads.

### The one-USB-port problem (read this first)
The Surface Pro 2 has **one** USB 3.0 port. The boot stick occupies it, so:

- **Demo mode:** just the boot stick — works, decodes marked `[DEMO]`.
- **With the QMX+ (or any USB radio/Ethernet):** you need a **powered USB
  hub** so the boot stick and the radio can both be plugged in at once.
  Boot through the hub (stick + radio in the hub before power-on). Booting
  through a hub is untested on the Pro 2 — if UEFI won't boot from the hub,
  demo mode from the stick alone still works, but radio use will need
  another arrangement.

### Write the USB stick (8 GB+; this erases the stick)
- **Windows:** balenaEtcher or Rufus (DD image mode) → select
  `rigdeck-surface.iso` → select the USB stick → Flash. See `write-usb.bat`
  (prints instructions, does not write anything itself).
- **Linux:** `sudo dd if=rigdeck-surface.iso of=/dev/sdX bs=4M status=progress conv=fsync`
  (replace sdX with the stick — double-check with `lsblk`).

### Boot the Surface Pro 2
1. Shut down fully. Insert the USB stick (via powered hub if using a radio).
2. Hold **Volume Down**, press and release **Power**, keep holding Volume Down
   until the Surface logo / boot starts.
3. If it boots Windows instead: shut down, hold **Volume Up + Power** to enter
   UEFI, set **Secure Boot = Disabled** (this GRUB is unsigned), set boot order
   USB first, save, retry step 2.
4. Pick the default GRUB entry, "RigDeck Surface (live OFFLINE…)". RigDeck
   starts fullscreen automatically on tty1 — no login needed. (Fallback
   entry uses the stock Alpine initramfs; third entry is plain Alpine live.
   For a shell: Alt+F2, log in as `root`, no password — it is a live system.)

### Radio / demo / Wi-Fi
- No radio: demo mode, decodes marked `[DEMO]`.
- QMX/QMX+ (or Kenwood-style CAT): plug radio USB in (via hub, see above)
  before boot; the app auto-picks the first `/dev/ttyACM*`/`ttyUSB*`.
  Header shows the port.
- Wi-Fi is **not** needed and not configured by default. The Marvell
  AVASTAR firmware (`linux-firmware-mrvl`), `wpa_supplicant`, `iw` and
  `dhcpcd` are baked in if you want it later, e.g. from a tty2 shell:
  `wpa_passphrase YourSSID YourPass > /etc/wpa_supplicant/wpa_supplicant.conf`,
  `wpa_supplicant -B -i wlan0 -c /etc/wpa_supplicant/wpa_supplicant.conf`,
  `dhcpcd wlan0` (untested on Pro 2 hardware). Offline, the clock may drift
  without NTP.
- Touch: libinput driver included; pen/touch should work as pointer
  (untested on Pro 2 hardware).

### Persistence
None by default: the live system forgets everything on reboot, including
the QSO log (`/root/rigdeck-log.db` in RAM). Export ADIF before shutdown —
with a hub you can save to a second stick; the file dialog will see it
once mounted (mount it from a tty2 shell if needed).

### Rebuild the ISO
`image/build-surface-iso.sh` remasters a stock Alpine standard ISO:
fetches the package closure at build time (build machine online, target
offline), signs a local repo, builds the overlay from `image/overlay/`,
embeds the repo pubkey in the initramfs, and writes the ISO with xorriso.
See the script header for requirements and how the offline boot works.
(`image/build-image.sh` is an older, unused Debian route — it did not
produce this ISO.)

## 2) Raspberry Pi (ARM64) — SD card

The app is architecture-independent Python. Two routes:

### A. Install on Raspberry Pi OS (simplest, recommended)
```
sudo apt update && sudo apt install -y python3-tk alsa-utils
git clone https://github.com/wrmichael/RigDeck-Surface.git
cd RigDeck-Surface
python3 app/rigdeck_surface.py --fullscreen
```
Your call and grid for the CQ text: `--call AC9HP --grid EM78` (those are the defaults).
Autostart on boot (desktop): add to `~/.config/autostart/rigdeck.desktop`:
```
[Desktop Entry]
Type=Application
Exec=python3 /home/pi/RigDeck-Surface/app/rigdeck_surface.py --fullscreen
X-GNOME-Autostart-enabled=true
```
Radio CAT: same USB serial auto-detect (`/dev/ttyACM0` for QMX+).
Add your user to `dialout`: `sudo usermod -aG dialout $USER` (re-login).

### B. Build a Pi SD image
`image/build-pi-image.sh` downloads Raspberry Pi OS Lite (ARM64), injects the
app + autostart into the rootfs, and writes `rigdeck-pi.img` to flash with
Raspberry Pi Imager / balenaEtcher / dd. See script header for requirements
(loop-mount, root). If the download/mount is impractical in your environment,
route A gives the identical app.

## Run anywhere / test
```
python3 app/rigdeck_surface.py --demo        # demo, no radio
python3 app/rigdeck_surface.py --selftest    # headless smoke test
python3 app/rigdeck_surface.py --port /dev/ttyACM0
python3 app/rigdeck_surface.py --decoder-cmd "your-decoder-command"
```

## Safety
Live USB does not modify the internal drive. The only destructive step is
writing the ISO to a USB stick — verify the target device before flashing.
TX/PTT only operates when a real radio is connected and you press Enable TX/CQ.

## Image notes (2026-12-19 build, offline rebuild)
- `rigdeck-surface.iso` (511 MB, 535539712 bytes): Alpine Linux 3.22.8 live
  (diskless) remaster. All RigDeck packages baked in as a signed local apk
  repo (`apks-rigdeck/x86_64`, 144 packages) installed by the initramfs
  from the stick — **boots fully offline, no first-boot network/apk**.
  Overlay `rigdeck.apkovl.tar.gz` carries the app, `/etc/apk/world`, the
  repo pubkey and the startup script; the pubkey is also embedded in
  `boot/initramfs-lts` (stock initramfs kept as `boot/initramfs-lts-stock`
  fallback entry). Live only, no installer, internal drive untouched.
  Secure Boot must be off. Verified by simulating the initramfs diskless
  install offline from the final ISO (144 packages, app selftest + tkinter
  import OK in chroot); not yet boot-tested on Surface Pro 2 hardware.
  SHA256: a414cf45ab1f25547d7bc01bf46869d01f75d198d8f7b49fba2475e7a3894a0b
- `rigdeck-pi.img` (3.0 GB) / `rigdeck-pi.img.xz` (597 MB): Raspberry Pi OS Lite
  ARM64 with RigDeck + first-boot service injected. **First boot needs
  Ethernet once** (no Wi-Fi is baked in) to install the GUI packages, then
  RigDeck autostarts; later boots need no network. Autologin fix
  (2026-12-19): stock Pi OS Lite ships `pi` with a nologin shell and
  `userconfig.service` enabled, which would have broken autologin/autostart —
  the image now gives `pi` a bash shell, disables userconfig, and restarts
  getty after the first-boot install. Verified in the image (passwd,
  service links, e2fsck clean, xz test OK); not yet boot-tested on Pi
  hardware. img SHA256:
  22615150e031b8dc744d5617bff200e5b136cd7e0b71bce09dcf413ac4be60cc
  xz SHA256: 499b2d660a910294a9f58150d9cc5ba09196702b7011eab6be681ebf1d0ec773
- Images are too large for GitHub repo; they live in the workspace, repo has
  app + build scripts to reproduce them.
