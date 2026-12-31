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
Your call and grid for the CQ text: `--call AC9HP --grid EM69` (those are the defaults).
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
python3 app/rigdeck_web.py --selftest        # web/Pi selftest + 24-QSO two-unit sim
python3 app/sim_test.py --seed 7 --count 100 # two-unit FT8 sim: AC9HP vs a new
                                             # random DX call every QSO (prefix/
                                             # suffix forms), CQ<->hunt, virtual
                                             # audio loopback, both logs/ADIF/
                                             # worked-before/PSK/WSJT-X UDP checked
python3 app/rigdeck_surface.py --port /dev/ttyACM0
python3 app/rigdeck_surface.py --decoder-cmd "your-decoder-command"
```

## Safety
Live USB does not modify the internal drive. The only destructive step is
writing the ISO to a USB stick — verify the target device before flashing.
TX/PTT only operates when a real radio is connected and you press Enable TX/CQ.

## Image notes (2026-12-26 rebuild: upstream a509466/0b546eb + Pi headless AP)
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
  SHA256: 5e06c0cbd3c316f3b0d2ebaeb5c13476ae0f28c9374c8b29e33cc58a01c18878
- `rigdeck-pi.img` (3.0 GB) / `rigdeck-pi.img.xz`: Raspberry Pi OS Lite ARM64,
  **fully headless, no display/keyboard/Ethernet needed**:
  1. Flash `.img.xz` to SD, boot the Pi. With no saved Wi-Fi and no
     Ethernet it broadcasts AP **RigDeck-Setup** (password `rigdeck-setup`).
  2. Join that AP from a phone/PC, open **http://10.42.0.1/**, pick your
     home Wi-Fi + password, and optionally a second network (phone
     hotspot). Both are saved: home priority 100 beats phone hotspot 50
     when both are in range, and away from home the Pi joins the phone
     hotspot by itself (a second network not in range during setup is
     still saved). The AP drops, the Pi joins the best saved Wi-Fi, and
     the first-boot GUI/VNC package install runs over that Wi-Fi.
     **No Wi-Fi at all:** tap **Skip Wi-Fi — stay on this hotspot**; the
     RigDeck-Setup AP stays up (also on later boots) and RigDeck radio
     control opens at **http://10.42.0.1/** offline. No internet means
     no Update/PSK Reporter/QRZ, and first-boot packages (jt9/GUI) are
     deferred until a Wi-Fi/Ethernet boot — do one Wi-Fi boot first if
     you want FT8 decode in the field.
  3. Then: SSH `pi@rigdeck.local` (password `rigdeck`), VNC
     `rigdeck.local:5900` (password `rigdeck`) shows the RigDeck GUI
     (Xvfb virtual display). **Change both passwords after first login**
     (`passwd`; `x11vnc -storepasswd`).
  Re-enter Wi-Fi setup: create an empty file `rigdeck-wifi-reset` on the
  boot/FAT partition (forgets saved Wi-Fi and hotspot mode) and reboot,
  or `rigdeck-wifi-add` to add/replace networks keeping the saved ones
  (e.g. add a phone hotspot later: re-enter home as network 1 and the
  phone as network 2). Later boots with saved Wi-Fi (or Ethernet) skip
  the AP; hotspot-mode boots bring the AP up for control at 10.42.0.1.
- Images are too large for GitHub repo; they live in the workspace, repo has
  app + build scripts to reproduce them.

## RigDeck Web (HTML, Pi image v5)

`app/rigdeck_web.py` — stdlib-only Python HTTP server, no pip deps.
On the Pi image it runs as `rigdeck-web.service`: **http://rigdeck.local/** (port 80 like other RigDecks; :8080 fallback)
(VNC GUI on :5900 stays). Run anywhere: `python3 app/rigdeck_web.py --demo`
then http://127.0.0.1/ (or :8080 fallback) . Selftest: `python3 app/rigdeck_web.py --selftest`.

**The page at `/` is the RigDeck board's own web page** (`app/board.html`, a copy of the firmware's
`main/web/index.html`), answered by `app/rigdeck_board.py` in the board's format (`/api/state?since=`,
`/api/spec?b=1`, `POST /api/cmd` with `c=`). Working there: Operate (decodes, waterfall, click to work, CQ,
Manual / Auto CQ / Auto answer, Enable / Halt TX, Tune, TX Hz, bands, FT8 / FT4 / FT-CW, dial), the Log tab
(list, search, delete, Send unsent), Log QSO, PSK31 (receive text, send), APRS (stations heard with distance and
direction, beacon, messages), Packet (monitor) and the BBS (list, read, post, kill), and Settings (call, grid,
unit name, network log, QRZ, TX level, watchdog, worked-before list, DX hours, the do-not-work list and answer
priority; the rest is kept but not used).

**Do-not-work list and answer priority** work as on the board: a listed station (the call, a part of a portable
call such as VE3/W1ABC, or a prefix ending in `*`) is never answered or hunted automatically; with answer priority
on, Auto answer and the stations calling our CQ are taken by the rules in order (POTA/WWFF, SOTA, DX beyond the
set distance, 1x1 special event calls, weakest, strongest), off: the strongest. APRS messages sent from the board
page are not resent until acknowledged (the board does), and incoming connections on packet are not answered. Board features the Pi does not have yet say so in
the page's banner. The earlier page is at **`/classic`** (`"web_page": "classic"` in `~/.rigdeck-web.json` puts it back at `/`).
To refresh the board page, copy `main/web/index.html` from the RigDeck repo over `app/board.html`.

Compatibility with RigDeck / RigDeck-Surface:
- Same SQLite log file as the tkinter GUI (`/home/pi/rigdeck-log.db` on Pi),
  same `qso` schema (web adds nullable columns the GUI ignores) — logs are
  interchangeable. Same ADIF fields/format, band/mode/frequency conventions,
  call/grid defaults (AC9HP/EM69), demo decode line format labelled `[DEMO]`.
- CAT families from RigDeck's radio list: Icom CI-V (IC-7100/705/7300/7610/
  9700/905), Yaesu (FTX-1/FTDX10/FT-991A/FT-710/FTDX101), QRP Labs QMX/QMX+
  (Kenwood-style, MD6, TQ1/TQ0, KY macros), Kenwood/Elecraft (TS-2000 with RTS
  handshake, TS-480/590, K2/K3/KX2/KX3), FX-4CR, Xiegu X5105 (CI-V via Digirig),
  No CAT (SignaLink/VOX, RTS/DTR PTT options). Auto-detect probes serial ports
  with query-only commands. **None of these drivers is hardware-tested in the
  web port yet** — Kenwood/QMX, Yaesu and CI-V are pty-tested against fake
  radios in `--selftest`. RigDeck firmware status (tested on air vs untested)
  is shown next to each radio in the selector.
- Ported: FT8/FT4 operate screen (waterfall tap = TX df, decode list,
  Enable/HALT TX, CQ, Manual/Auto CQ/Auto hunt, Log QSO, Tune, TX watchdog),
  FT-CW mode/frequencies/messages, PSK31 tab, SSB/CW logger + CW macros
  (radio keyer where supported), logbook (view/delete/clear-current/archive
  ADIF download/import, dupe check, network ADIF UDP/TCP send + test),
  packet/APRS (AX.25/APRS frame codec, position beacon, messages, KISS codec
  + optional KISS TCP server), CW trainer (browser audio), radio control head
  (freq/mode/band), settings persisted to `~/.rigdeck-web.json`, GPS NMEA
  parse, space-weather fetch, directed CQ, operator/MY_SIG_INFO ADIF fields.
- **Update button** (Operate + Settings): downloads `app/rigdeck_surface.py`,
  `app/rigdeck_web.py`, `image/pi/firstboot.sh`, `image/pi/rigdeck-gui.sh`,
  `image/pi/rigdeck-wifi-setup.py`, the web systemd unit/sudoers/installer
  (self-installs port-80 unit via sudo helper, daemon-reload) from github.com/wrmichael/RigDeck-Surface
  `main`, validates (compile/shebang/size), backs up current files to
  `/opt/rigdeck/.backup-<timestamp>/`, replaces atomically, records commit,
  restarts rigdeck-web + rigdeck-gui via a narrow sudoers rule. Any failure
  keeps the current version. Note: the HTML code reaches GitHub only when
  pushed there; until then Update pulls the older upstream files.
- Pi firstboot deadlock fixed: `systemctl start --no-block rigdeck-gui`
  (GUI is `After=rigdeck-firstboot`, a blocking start deadlocked; hardware-
  proved on Pi 400 with v3 + manual stop/start).

Ported in v5 (aligned to RigDeck 1.1.81 stable release / main c405f7d,
checked 2026-12-28; tkinter/VNC GUI aligned too, shared DB + settings):
- **Logs tab**: view/download rigdeck-setup.log (boot partition), journal for
  rigdeck-web/gui/firstboot/wifi-setup + combined, sysinfo, activity,
  decodes, settings (passwords redacted), logbook ADIF, all-in-one bundle.
  Endpoints `/api/logs`, `/logs/<name>.txt[?download=1]`, `/api/sysinfo`.
  SSH/SCP: `ssh pi@rigdeck.local`,
  `scp pi@rigdeck.local:/boot/firmware/rigdeck-setup.log .`,
  `scp pi@rigdeck.local:/home/pi/rigdeck-log.db .`,
  `scp pi@rigdeck.local:/home/pi/.rigdeck-web.json .`,
  `ssh pi@rigdeck.local journalctl -u rigdeck-web -n 500 --no-pager`.
- **FT8/FT4 decode**: firstboot installs `wsjtx` (jt9/ft8code); with a real
  radio the web worker captures ALSA audio and runs `jt9 -8/-5`
  (-4 is JT4; FT4 is -5).
- **FT2** (experimental, IU8LMC/Decodium + WSJT-X Improved): FT4 coding
  at double symbol rate — 105 tones, 24 ms symbol, 2.52 s TX in 3.75 s
  slots, same sequencer/hunt/CQ/logging as FT8 (ADIF MFSK/FT2, PSK
  Reporter mode FT2). TX tones from `ft4code`; RX time-stretches the
  capture 2x into an FT4 waveform for stock `jt9 -5` (loopback-verified
  against real jt9). Dials: 20m 14.084, 40m 7.062, 80m 3.578, etc.
  Clock must be tight (NTP); decode must finish inside the 3.75 s slot,
  so keep decode depth 1-2 on the Pi. Not yet on-air verified.
- **JTTY** (WSJT-X 3.2 keyboard mode, experimental): JTTY tab with
  continuous RX near your df, free-text send (80 chars), CQ/exchange/TU
  macros, manual QSO log (ADIF MFSK/JTTY). 4-GFSK 31.25 baud, 1.888 s
  frames; source grammar per `jtty_source_encoding.txt` (golden
  vectors verified), structured atoms packed minimum-frame with TEXT5
  fallback, all families rendered on RX. Dials preliminary: 20m
  14.090 USB meeting place, 40m 7.090, 80m 3.575. CRC/FEC conventions
  follow the published spec; not yet verified against a WSJT-X 3.2
  reference waveform or on air — test against WSJT-X 3.2 before
  relying on it.
- **No demo mode**: no fake decodes/signals; header shows NO RADIO + CAT
  error, real audio decodes still run if a codec is present.
- **Band/freq/mode persist**: every band/mode/freq/df change (and knob tuning
  seen via CAT poll) is saved; on reboot the saved state is restored and, if
  CAT answers, the radio's actual freq wins and band is derived from it —
  no reset to 20m.
- **Settings menus**: General / Radio / Audio / TX / FT8 / Logbook /
  Network-Multi / Logs-Diag / Power — every setting is editable there
  (incl. CI-V address, lat/lon, macros, saved band/mode/freq/df), enums
  as dropdowns.
- **Worked-before sync** (Settings>Network/Multi): role dropdown
  standalone/master/copy + master IP field + sync status (entries, this Pi
  IP, last sync/result, raw master reply snippet in Logs/Diag). Copy syncs
  from the master every 30s (Sync now for immediate) using the exact
  RigDeck protocol (`POST /api/wl?call=..&op=add` -> `OK <new> <total>`,
  `GET op=since` -> `OK <epoch> <lastSeq>` + numbered lines, paged;
  `ERR ...` for not-master/call-mismatch is shown, not swallowed);
  master serves the same `/api/wl` for other RigDecks; standalone local only.
- **Waterfall** matched to RigDeck: 256 bins 0-3000 Hz (11.7 Hz/bin,
  1024-pt FFT @12kHz), 4 rows/s, newest row on top scrolling down,
  quartile noise floor with 35 dB range (floor near black), colors
  black->blue->cyan->yellow->white, red TX bar at top (50/83 Hz wide),
  frequency axis labels; click sets TX df (10 Hz steps, 200-2900 Hz).
- **Multi-station** `/multi`: no login needed (like RigDeck);
  `/api/peers` + `/api/health` + `/api/wl` are unauthenticated, this Pi's
  tile loads same-origin so no password prompt appears in tiles. Enumerated Settings/Radio fields (radio model,
  port, baud, PTT, audio in/out, log protocol, directed CQ, watchdog, TX
  level, WPM, APRS freq, GPS port, ALC target, band/mode defaults) are
  dropdowns with the current value selected.
- **PSK Reporter spotting** (default on, Settings>FT8 checkbox): FT8/FT4/FT2 decodes
  uploaded as IPFIX UDP datagrams to report.pskreporter.info:4739, receiver =
  Settings call/grid, software `RigDeck Pi <version>`. First datagram ~20s after first
  spots, then every ~5 min (or when full); each callsign at most once/5 min.
  Upload status in Logs/Diag diagnostics and Settings.
- **Decode timing**: capture starts 2s before slot boundary and trims lead-in
  (sample 0 = boundary), DT median logged; DEMO decodes suppressed/purged
  once real audio decode is available. TS-2000 CAT tries RTS/DTR combos and
  FA;/IF; (CT-63 check in diagnostics).
- **Time sync**: systemd-timesyncd enabled in image/firstboot/Update install
  (pool.ntp.org), header/Settings/Logs show sync + offset, ⚠ warning if not
  synced. FT8/FT4 capture is aligned to slot boundaries (:00/:15/:30/:45).
- **USB audio auto-detect**: capture/playback never use the Pi ALSA default
  (HDMI/headphones, no capture). `arecord -l`/`aplay -l` (fallback
  `/proc/asound/cards`) finds USB codecs (SignaLink/QMX/IC-705/Digirig) and
  uses `plughw:CARD,DEV` for jt9, waterfall, PSK/AFSK capture and TX playback.
  Radio tab has Audio In/Out selectors (blank = auto), serial port selector,
  baud (blank = default; TS-2000 default 9600 8N1, RTS handshake, other menu
  bauds tried if no answer), PTT CAT/VOX/RTS/DTR, and CAT/audio diagnostics
  (also Logs → radio). Demo mode
  stays labelled DEMO. **TX encoding**: proper message encoding via WSJT-X
  `ft8code`, tones synthesized (FT8 79 tones/6.25 Hz, FT4 105/20.833 Hz),
  PTT around playback. Host-tested with mock ft8code; real jt9/ft8code and
  on-air timing need hardware test.
- **PSK31 RX decode** (BPSK31 phase-diff demod + varicode, capture button)
  and real PSK31 TX waveform; **AFSK1200 RX decode** (Bell202 Goertzel,
  NRZI, HDLC destuff, FCS check, AX.25 parse) + proper HDLC/AFSK TX.
  Both host roundtrip-tested.
- **APRS + contacts map** (canvas, OSM tile if online, grid/dots offline,
  home gold cross), **packet BBS mailbox** (L/R/S/K, persisted JSON) and
  **connected packet mode** (SABM/UA/I-frame/DISC state machine over AFSK).
- **QRZ lookup**: user-supplied username/password in Settings only, never
  hardcoded; XML session + callsign lookup. Mock-server tested.
- **ALC auto-level**: reads ALC where CAT supports it (Icom CI-V meter,
  Yaesu RM4, Kenwood RM), nudges TX level/amixer toward target; other
  families report unavailable honestly.
- **GPS clock**: NMEA date/time -> validated sudo helper
  `/opt/rigdeck/rigdeck-setclock.sh` (narrow sudoers) sets Pi UTC clock.
- **Web login**: off by default like RigDeck — while the password is the
  factory `rigdeck` no login is required anywhere (incl. /multi tiles).
  Set a different password in Settings (`web_password`; only hash stored)
  to turn login on; session cookie plus RigDeck-style `k=`/`X-RD-Auth`
  token so tiles still work. LAN HTTP, not HTTPS.
- ESP32-only equivalents: SD log = ADIF/log download + SCP, OTA = Update
  button, touch UI = tkinter GUI over VNC (Logbook/Map/Logger/Logs/Settings
  windows, Manual/Auto CQ/Auto hunt/Tune, shared DB/settings with web).

Still not ported / impossible here:
- RigDeck 1.1.81 extras not in Pi port: Share QR/secure HTTPS page, Talk
  (phone mic), DX badge/cty.dat, APRS mailbox email/share, map tracking
  trails/Track call persistence, FTX-1 SUB-receiver APRS, screenshot PNG,
  stall detector, multi-station/peers/worked-before sync, repeater/parks DBs.
- FT8/FT4/PSK/APRS on-air performance, ALC values, QRZ live, GPS clock and
  all radio drivers are host/mock/pty-tested only until Wayne hardware-tests.
- No HTTPS on Pi web (login cookie over LAN HTTP); no speaker audio stream.


## Two RigDeck Pis
Each Pi renames factory hostname `rigdeck` to `rigdeck-xxxx` (serial suffix) on Update/first boot, so mDNS is `rigdeck-xxxx.local` and /multi shows both. Rename anytime in Settings > Network-Multi > Rig name.
