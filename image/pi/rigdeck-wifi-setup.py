#!/usr/bin/env python3
"""RigDeck headless Wi-Fi setup v3.

On boot: if Ethernet is up, or a saved Wi-Fi network connects, do nothing.
Otherwise broadcast AP "RigDeck-Setup" (WPA2 password "rigdeck-setup",
2.4GHz band bg channel 6) and serve a setup page at http://10.42.0.1/ .
Picking networks + passwords saves them in NetworkManager with priority
(home 100, phone hotspot 50), drops the AP and connects to the best
available; later boots autoconnect in that priority order, so the phone
hotspot is used away from home and home wins when both are present.
"Skip Wi-Fi" instead keeps this hotspot up permanently (marker
/etc/rigdeck/hotspot-mode): setup page exits, RigDeck Web starts on the
same AP, radio control at http://10.42.0.1/ with no Wi-Fi/internet.
Re-enter setup by creating an empty file "rigdeck-wifi-reset" on the boot
(FAT) partition (forgets saved Wi-Fi + hotspot mode), or
"rigdeck-wifi-add" to add/replace networks keeping the saved ones.

v2 robustness (v1 AP never appeared on a Pi 400): the base Pi OS image
ships NetworkManager.state WirelessEnabled=false and Wi-Fi rfkill-blocked
until a country is set (normally done by the first-boot wizard, which this
image removes), and `nmcli device wifi hotspot` defaults to 5GHz/auto
channel, which regulatory domain 00 forbids for AP mode. So: set US country
persistently (raspi-config + crda + iw), unblock rfkill, force radio on,
wait for wlan0 to exist and become available, create the hotspot connection
manually (band bg, channel 6, ipv4.method shared, WPA2), and retry for
several minutes. Every step is logged to rigdeck-setup.log on the boot FAT
partition (readable in Windows) as well as the journal.
"""
import re, html, os, subprocess, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

AP_SSID = "RigDeck-Setup"
AP_PASS = "rigdeck-setup"
IFACE = "wlan0"
STATE = {"error": "", "networks": []}
HOTSPOT_MARKER = "/etc/rigdeck/hotspot-mode"
RESET_FLAGS = ("/boot/firmware/rigdeck-wifi-reset", "/boot/rigdeck-wifi-reset")
ADD_FLAGS = ("/boot/firmware/rigdeck-wifi-add", "/boot/rigdeck-wifi-add")
LOG_PATHS = ("/boot/firmware/rigdeck-setup.log", "/boot/rigdeck-setup.log")

def run(*args, timeout=30):
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except Exception as e:
        return 1, str(e)

def nmcli(*args, timeout=30):
    return run("nmcli", *args, timeout=timeout)

def log(*a):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + " ".join(str(x) for x in a)
    print("rigdeck-wifi-setup:", line, flush=True)
    # Write to every path whose parent is a real mount (FAT boot) or /boot;
    # v2 broke after first success, which could be the unmounted ext4 dir
    # /boot/firmware, invisible on the Windows-readable FAT partition.
    try:
        mounts = {ln.split()[1] for ln in open("/proc/mounts")}
    except OSError:
        mounts = set()
    for p in LOG_PATHS:
        d = os.path.dirname(p)
        if d != "/boot" and d not in mounts:
            continue
        try:
            with open(p, "a") as f:
                f.write(line + "\n")
                f.flush()
                os.fsync(f.fileno())
        except OSError:
            continue

def dump(label):
    log(f"--- diagnostics: {label} ---")
    for args in (("rfkill", "list"), ("iw", "reg", "get"), ("iw", "dev"),
                 ("nmcli", "general", "status"), ("nmcli", "device", "status"),
                 ("nmcli", "radio"), ("ip", "-br", "addr")):
        rc, out = run(*args, timeout=15)
        log("$", " ".join(args), "rc", rc)
        for ln in out.strip().splitlines()[:25]:
            log("   ", ln)
    try:
        log("net ifaces:", sorted(os.listdir("/sys/class/net")))
    except OSError as e:
        log("net ifaces: ?", e)

def saved_wifi():
    rc, out = nmcli("-t", "-f", "NAME,TYPE", "connection", "show")
    names = []
    for line in out.splitlines():
        if ":" not in line:
            continue
        name, typ = line.rsplit(":", 1)
        if typ == "802-11-wireless" and name != AP_SSID:
            names.append(name)
    return names

def has_ipv4(iface):
    rc, out = run("ip", "-4", "-o", "addr", "show", "dev", iface)
    return rc == 0 and " inet " in out

def has_default_route():
    rc, out = run("ip", "route", "show", "default")
    return rc == 0 and bool(out.strip())

def wait_connected(seconds, iface=IFACE):
    end = time.time() + seconds
    while time.time() < end:
        if has_ipv4(iface) and has_default_route():
            return True
        time.sleep(2)
    return has_ipv4(iface) and has_default_route()

def scan():
    nmcli("device", "wifi", "rescan", timeout=15)
    time.sleep(3)
    rc, out = nmcli("-t", "-f", "SSID,SIGNAL,SECURITY", "device", "wifi", "list")
    best = {}
    for line in out.splitlines():
        parts = line.rsplit(":", 2)
        if len(parts) != 3:
            continue
        ssid, signal, security = parts
        ssid = ssid.replace("\\:", ":")
        if not ssid or ssid == AP_SSID:
            continue
        try:
            sig = int(signal)
        except ValueError:
            sig = 0
        if ssid not in best or sig > best[ssid][0]:
            best[ssid] = (sig, security)
    return sorted(best.items(), key=lambda kv: -kv[1][0])

def unblock_wifi():
    """Country + rfkill + NM radio. All idempotent; log each result."""
    for args in (("raspi-config", "nonint", "do_wifi_country", "US"),
                 ("rfkill", "unblock", "wifi"),
                 ("rfkill", "unblock", "all"),
                 ("iw", "reg", "set", "US")):
        rc, out = run(*args, timeout=30)
        log("$", " ".join(args), "rc", rc, out.strip()[-200:])
    try:
        os.makedirs("/etc/default", exist_ok=True)
        with open("/etc/default/crda", "w") as f:
            f.write("REGDOMAIN=US\n")
    except OSError as e:
        log("crda write failed", e)
    for args in (("radio", "wifi", "on"), ("radio", "all", "on")):
        rc, out = nmcli(*args, timeout=15)
        log("$ nmcli", " ".join(args), "rc", rc, out.strip()[-200:])

def wlan_state():
    rc, out = nmcli("-t", "-f", "DEVICE,STATE", "device", "status", timeout=15)
    for line in out.splitlines():
        if line.startswith(IFACE + ":"):
            return line.split(":", 1)[1]
    return ""

def wait_wlan(seconds=180):
    """Wait for wlan0 to exist and leave 'unavailable', unblocking as we go."""
    end = time.time() + seconds
    attempt = 0
    while time.time() < end:
        attempt += 1
        exists = os.path.exists(f"/sys/class/net/{IFACE}")
        state = wlan_state()
        log(f"wait_wlan try {attempt}: exists={exists} nm_state={state!r}")
        if exists and state not in ("", "unavailable", "unmanaged"):
            return True
        unblock_wifi()
        time.sleep(5)
    return os.path.exists(f"/sys/class/net/{IFACE}")

def start_ap_once():
    """Create hotspot connection manually: 2.4GHz bg ch6, shared IPv4, WPA2."""
    nmcli("connection", "down", AP_SSID, timeout=20)
    nmcli("connection", "delete", AP_SSID)
    steps = [
        ("connection", "add", "type", "wifi", "ifname", IFACE,
         "con-name", AP_SSID, "autoconnect", "no", "ssid", AP_SSID),
        ("connection", "modify", AP_SSID,
         "802-11-wireless.mode", "ap",
         "802-11-wireless.band", "bg",
         "802-11-wireless.channel", "6",
         "802-11-wireless.powersave", "2",
         "ipv4.method", "shared",
         "ipv4.addresses", "10.42.0.1/24",
         "ipv6.method", "disabled",
         "wifi-sec.key-mgmt", "wpa-psk",
         "wifi-sec.psk", AP_PASS),
        ("connection", "up", AP_SSID),
    ]
    for args in steps:
        rc, out = nmcli(*args, timeout=60)
        log("$ nmcli", " ".join(args[:4]), "... rc", rc, out.strip()[-300:])
        if rc != 0:
            return False
    for _ in range(15):
        if has_ipv4(IFACE):
            rc, out = nmcli("-t", "-f", "GENERAL.STATE", "connection",
                            "show", AP_SSID, timeout=15)
            log("AP verify: ipv4 yes,", out.strip())
            return True
        time.sleep(2)
    log("AP verify: no IPv4 on", IFACE)
    return False

def start_ap(minutes=5):
    end = time.time() + minutes * 60
    delay, attempt = 5, 0
    while True:
        attempt += 1
        log(f"start_ap attempt {attempt}")
        unblock_wifi()
        if start_ap_once():
            log(f"setup AP {AP_SSID} up (attempt {attempt}); page http://10.42.0.1/")
            return True
        dump(f"AP attempt {attempt} failed")
        if time.time() + delay >= end:
            log("ERROR: could not start setup AP after", attempt, "attempts")
            return False
        log(f"retrying AP in {delay}s")
        time.sleep(delay)
        delay = min(delay * 2, 60)

def stop_ap():
    nmcli("connection", "down", AP_SSID, timeout=20)

def save_network(ssid, password, priority):
    """Save (or replace) one autoconnect Wi-Fi network at a priority.
    Higher priority wins when several saved networks are in range:
    home=100, phone hotspot=50. NetworkManager does the choosing on
    every boot and whenever the current network drops."""
    nmcli("connection", "delete", ssid)
    rc, out = nmcli("connection", "add", "type", "wifi", "ifname", IFACE,
                    "con-name", ssid, "autoconnect", "yes", "ssid", ssid)
    if rc != 0:
        log("save network", ssid, "add rc", rc, out.strip()[-200:])
        return False
    args = ["connection", "modify", ssid,
            "connection.autoconnect", "yes",
            "connection.autoconnect-priority", str(priority),
            "802-11-wireless.powersave", "2"]
    if password:
        args += ["wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password]
    rc, out = nmcli(*args)
    log("saved network", ssid, "priority", priority, "rc", rc)
    return rc == 0

def connect_saved(ssid):
    rc, out = nmcli("connection", "up", ssid, timeout=90)
    log("connect", ssid, "rc", rc, out.strip()[-300:])
    if rc == 0 and wait_connected(30):
        return True
    nmcli("connection", "down", ssid, timeout=20)
    return False

def try_connect_many(networks):
    """networks: [(ssid, password, priority), ...] best first. Save all,
    connect to the best one actually in range. A network not in range
    (phone hotspot while at home) stays saved untested for later; a
    visible one that fails (wrong password) is removed so it cannot
    wedge later boots. AP stays off only on a real connection."""
    visible = {ssid for ssid, _ in STATE["networks"]}
    stop_ap()
    time.sleep(2)
    saved = [(ssid, pri) for ssid, pw, pri in networks
             if save_network(ssid, pw, pri)]
    failed_visible = []
    for ssid, pri in saved:
        if visible and ssid not in visible:
            log(ssid, "not in range; kept saved at priority", pri)
            continue
        if connect_saved(ssid):
            nmcli("connection", "delete", AP_SSID)
            try:
                os.remove(HOTSPOT_MARKER)
            except OSError:
                pass
            os.makedirs("/etc/rigdeck", exist_ok=True)
            open("/etc/rigdeck/wifi-configured", "w").write(
                "\n".join(f"{n} priority {p}" for n, p in saved) + "\n")
            log("connected to", ssid, "; saved:", saved)
            return True
        failed_visible.append(ssid)
        nmcli("connection", "delete", ssid)
    kept = [n for n, _ in saved if n not in failed_visible]
    STATE["error"] = ("Could not connect to " +
                      ", ".join(failed_visible or [n for n, _ in saved]) +
                      ". Check the password and try again." +
                      (f" Kept saved for later: {', '.join(kept)}." if kept else ""))
    STATE["networks"] = scan()
    start_ap()
    return False

def try_connect(ssid, password):
    return try_connect_many([(ssid, password, 100)])

def enter_hotspot_mode(station=""):
    """Skip Wi-Fi: keep the AP up, exit setup so RigDeck Web binds
    port 80 on it -- radio control at http://10.42.0.1/ offline."""
    os.makedirs(os.path.dirname(HOTSPOT_MARKER), exist_ok=True)
    if station:
        open(os.path.join(os.path.dirname(HOTSPOT_MARKER),
                          "station-name"), "w").write(station + "\n")
    open(HOTSPOT_MARKER, "w").write(
        "Skip Wi-Fi chosen: stay on RigDeck-Setup hotspot, "
        "control at http://10.42.0.1/\n")
    log("hotspot mode: skipping Wi-Fi, AP stays up, "
        "RigDeck Web control at http://10.42.0.1/")

PAGE = """<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>RigDeck Wi-Fi Setup</title>
<style>body{{font-family:sans-serif;background:#101820;color:#e8f2ff;margin:2em}}
select,input,button{{font-size:1.1em;padding:.5em;width:100%;margin:.4em 0}}
button{{background:#1d6fb8;color:#fff;border:0}} .err{{color:#ff9a9a}}</style></head>
<body><h1>RigDeck Wi-Fi Setup</h1>{error}
<form method=post action=/connect>
<label>Network</label><select name=ssid>{options}</select>
<label>Or type SSID (overrides list)</label><input name=ssid_manual>
<label>Wi-Fi password</label><input name=password type=password>
<label>Station name (blank = rigdeck-xxxx unique)</label><input name=station placeholder="rigdeck-shack">
<h2>Second network (optional, e.g. phone hotspot)</h2>
<label>Network</label><select name=ssid2>{options}</select>
<label>Or type SSID (overrides list)</label><input name=ssid2_manual>
<label>Wi-Fi password</label><input name=password2 type=password>
<button>Connect</button></form>
<p>After Connect, this RigDeck-Setup network will disappear and the Pi will
join the best saved Wi-Fi: first network (home, priority 100) wins over
the second (phone hotspot, priority 50) when both are in range; away
from home it joins the phone hotspot by itself. Then reach it at
<b>rigdeck.local</b> (SSH + VNC). A second network that is not in range
now is still saved for later.</p>
<hr><h2>No Wi-Fi? Control the radio on this hotspot</h2>
<form method=post action=/skip>
<label>Station name (blank = rigdeck-xxxx unique)</label><input name=station placeholder="rigdeck-field">
<button>Skip Wi-Fi — stay on this hotspot</button></form>
<p>The RigDeck-Setup hotspot stays up and RigDeck opens here at
<b>http://10.42.0.1/</b> for radio control, no internet needed. It stays
in hotspot mode on later boots. To set up Wi-Fi later, create an empty
file <b>rigdeck-wifi-reset</b> on the boot partition and reboot.</p>
</body></html>"""

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path not in ("/", "/index.html"):
            self.send_response(302)
            self.send_header("Location", "/")
            self.end_headers()
            return
        options = "".join(
            f'<option value="{html.escape(ssid, quote=True)}">'
            f'{html.escape(ssid)} ({sig}%{" " + html.escape(sec) if sec else " open"})</option>'
            for ssid, (sig, sec) in STATE["networks"]) or \
            '<option value="">(no networks seen - type SSID below)</option>'
        error = f'<p class=err>{html.escape(STATE["error"])}</p>' if STATE["error"] else ""
        body = PAGE.format(error=error, options=options).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path not in ("/connect", "/skip"):
            self.send_response(404); self.end_headers(); return
        length = int(self.headers.get("Content-Length", 0))
        form = parse_qs(self.rfile.read(length).decode(errors="ignore"))
        station = re.sub(r"[^a-z0-9-]", "-", form.get("station", [""])[0].strip().lower()).strip("-")[:32]
        if self.path == "/skip":
            enter_hotspot_mode(station)
            body = ("<html><head><meta http-equiv=refresh "
                    "content='6;url=http://10.42.0.1/'></head>"
                    "<body style='font-family:sans-serif'>"
                    "<h1>Hotspot mode — no Wi-Fi</h1>"
                    "<p>Stay joined to <b>RigDeck-Setup</b>. RigDeck radio "
                    "control is starting on this hotspot; this page reloads "
                    "to <b>http://10.42.0.1/</b> in a few seconds. "
                    "No internet: updates, PSK Reporter and QRZ will not "
                    "work until Wi-Fi is set up.</p></body></html>").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            threading.Thread(target=self._shutdown, daemon=True).start()
            return
        networks = []
        for slot, priority in (("", 100), ("2", 50)):
            ssid = (form.get(f"ssid{slot}_manual", [""])[0].strip()
                    or form.get(f"ssid{slot}", [""])[0].strip())
            if ssid and ssid not in [n[0] for n in networks]:
                networks.append((ssid, form.get(f"password{slot}", [""])[0],
                                 priority))
        if station:
            os.makedirs("/etc/rigdeck", exist_ok=True)
            open("/etc/rigdeck/station-name", "w").write(station + "\n")
        names = ", ".join(n[0] for n in networks)
        body = (f"<html><body style='font-family:sans-serif'>"
                f"<h1>Connecting to {html.escape(names)}...</h1>"
                f"<p>The RigDeck-Setup network will now disappear. Rejoin your "
                f"home Wi-Fi (or phone hotspot) and open rigdeck.local. "
                f"If it fails, RigDeck-Setup will come back - reconnect "
                f"and retry.</p></body></html>").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        if networks:
            threading.Thread(target=self._connect, args=(networks,),
                             daemon=True).start()

    def _shutdown(self):
        time.sleep(1)
        self.server.shutdown()

    def _connect(self, networks):
        time.sleep(1)
        if try_connect_many(networks):
            threading.Thread(target=self.server.shutdown, daemon=True).start()

def sync_service_files():
    """Root boot-sync of staged web unit/sudoers (Update button stages them in
    /opt/rigdeck). Needed because old unit CapabilityBoundingSet broke sudo,
    so Update could not self-install; this service runs as root every boot,
    before rigdeck-web (After=rigdeck-wifi-setup). Idempotent."""
    import shutil
    pairs=[("/opt/rigdeck/rigdeck-web.service","/etc/systemd/system/rigdeck-web.service",0o644),
           ("/opt/rigdeck/rigdeck-sudoers","/etc/sudoers.d/rigdeck-update",0o440)]
    changed=False
    for src,dst,mode in pairs:
        try:
            data=open(src,"rb").read()
            if dst.endswith(".service") and b"CAP_NET_BIND_SERVICE" not in data: continue
            try: cur=open(dst,"rb").read()
            except OSError: cur=b""
            if data!=cur:
                if dst.endswith("rigdeck-update"):
                    rc,out=run("visudo","-cf",src,timeout=10)
                    if rc!=0: log("sudoers staged invalid, not installing:",out.strip()[:200]); continue
                tmp=dst+".new"
                with open(tmp,"wb") as f: f.write(data)
                os.chmod(tmp,mode); os.replace(tmp,dst); changed=True
                log("installed staged",dst)
        except Exception as e:
            log("service sync",src,"failed:",e)
    if changed:
        # Full installer too: unique hostname, NTP, enable. Root here,
        # so no sudo/bounding-set problem. Idempotent.
        rc,out=run("/bin/sh","/opt/rigdeck/rigdeck-install-service.sh",timeout=30)
        log("install-service rc",rc,out.strip()[-200:])
        run("systemctl","daemon-reload",timeout=20)
        log("daemon-reload after service sync")
        # The web job may already be queued/running with the OLD unit
        # (ExecStart --port 8080); daemon-reload alone does not re-exec
        # it, so port 80 never appeared after reboot. Restart no-block
        # so the new unit (port 80 + capability) is what runs.
        run("systemctl","restart","--no-block","rigdeck-web.service",timeout=20)
        log("rigdeck-web restart queued with new unit")

def main():
    log("=== rigdeck-wifi-setup v3 starting ===")
    sync_service_files()
    for i in range(60):
        rc, _out = nmcli("general", "status", timeout=10)
        if rc == 0:
            log("NetworkManager ready after", i * 2, "s")
            break
        time.sleep(2)
    else:
        log("WARNING: NetworkManager not ready after 120s; continuing anyway")
    dump("startup")
    unblock_wifi()
    if not wait_wlan(180):
        log("ERROR: wlan0 never appeared")
        dump("no wlan0")
        return 1
    dump("wlan ready")

    reset = any(os.path.exists(p) for p in RESET_FLAGS)
    add = any(os.path.exists(p) for p in ADD_FLAGS)
    if reset:
        log("reset flag found; forgetting saved Wi-Fi + hotspot mode")
        for name in saved_wifi():
            nmcli("connection", "delete", name)
        for p in RESET_FLAGS + ADD_FLAGS + (HOTSPOT_MARKER,):
            try:
                os.remove(p)
            except OSError:
                pass
    elif add:
        log("add flag found; setup AP to add networks, saved ones kept:",
            saved_wifi())
        for p in ADD_FLAGS:
            try:
                os.remove(p)
            except OSError:
                pass
    elif os.path.exists(HOTSPOT_MARKER):
        # Skip-Wi-Fi field mode: AP up, no setup page; exiting here lets
        # rigdeck-web bind port 80 on 10.42.0.1 for radio control.
        log("hotspot mode marker; staying on RigDeck-Setup, "
            "control at http://10.42.0.1/ (rigdeck-wifi-reset to undo)")
        if not start_ap(minutes=5):
            dump("hotspot AP failed permanently")
            return 1
        dump("hotspot AP up")
        return 0
    else:
        if has_ipv4("eth0") and has_default_route():
            log("Ethernet up; no setup AP needed")
            return 0
        if saved_wifi():
            # NM autoconnect picks highest priority in range
            # (home 100 > phone hotspot 50); make sure it is enabled.
            for name in saved_wifi():
                nmcli("connection", "modify", name,
                      "connection.autoconnect", "yes")
            log("saved Wi-Fi present", saved_wifi(),
                "; waiting for best-priority to connect")
            if wait_connected(90):
                log("saved Wi-Fi connected")
                return 0
            log("saved Wi-Fi did not connect; entering setup AP")

    STATE["networks"] = scan()
    log("networks seen:", [s for s, _ in STATE["networks"]])
    if not start_ap(minutes=5):
        dump("AP failed permanently")
        return 1
    dump("AP up")
    server = ThreadingHTTPServer(("0.0.0.0", 80), Handler)
    server.serve_forever()
    log("setup done (Wi-Fi configured or hotspot mode)")
    return 0

def selftest():
    """Offline: priority save args, best-available connect, skip marker,
    page fields. nmcli/start_ap/scan are faked; no radio touched."""
    import tempfile
    global HOTSPOT_MARKER
    calls = []
    real = globals()
    saved_globals = {k: real[k] for k in
                     ("nmcli", "start_ap", "stop_ap", "scan",
                      "wait_connected", "HOTSPOT_MARKER")}
    try:
        with tempfile.TemporaryDirectory() as td:
            HOTSPOT_MARKER = os.path.join(td, "hotspot-mode")
            real["stop_ap"] = lambda: calls.append(("stop_ap",))
            real["start_ap"] = lambda minutes=5: calls.append(("start_ap",)) or True
            real["scan"] = lambda: STATE["networks"]
            real["wait_connected"] = lambda seconds, iface=IFACE: True
            def fake_nmcli(*args, timeout=30):
                calls.append(args)
                if args[:2] == ("connection", "up") and args[2] == "BadNet":
                    return 1, "secrets were required, but not provided"
                return 0, ""
            real["nmcli"] = fake_nmcli
            # home visible+good, phone not in range: both saved 100/50,
            # home connects, phone kept untested
            STATE["networks"] = [("HomeNet", (90, "WPA2"))]
            assert try_connect_many([("HomeNet", "pw1", 100),
                                     ("PhoneHot", "pw2", 50)])
            pri = {a[2]: a[a.index("connection.autoconnect-priority") + 1]
                   for a in calls if a[:2] == ("connection", "modify")}
            assert pri == {"HomeNet": "100", "PhoneHot": "50"}, pri
            assert ("connection", "up", "HomeNet") in calls
            assert ("connection", "up", "PhoneHot") not in calls
            # only the replace-before-save delete; not removed as failed
            assert calls.count(("connection", "delete", "PhoneHot")) == 1
            # home absent, phone visible: phone connects (field use)
            calls.clear()
            STATE["networks"] = [("PhoneHot", (80, "WPA2"))]
            assert try_connect_many([("HomeNet", "pw1", 100),
                                     ("PhoneHot", "pw2", 50)])
            assert ("connection", "up", "PhoneHot") in calls
            # visible bad password: removed, AP back, error shown
            calls.clear()
            STATE["networks"] = [("BadNet", (70, "WPA2"))]
            assert not try_connect_many([("BadNet", "wrong", 100)])
            assert ("connection", "delete", "BadNet") in calls
            assert ("start_ap",) in calls and "BadNet" in STATE["error"]
            # skip: marker written, station saved
            enter_hotspot_mode("rigdeck-field")
            assert os.path.exists(HOTSPOT_MARKER)
            # page: second network + skip form present
            for pat in ("ssid2", "password2", "action=/skip",
                        "Skip Wi-Fi", "priority 100", "priority 50",
                        "10.42.0.1"):
                assert pat in PAGE, pat
    finally:
        real.update(saved_globals)
    print("wifi-setup selftest OK: priorities 100/50, best-available, "
          "not-in-range kept, bad-password removed, skip marker, page")
    return 0

if __name__ == "__main__":
    import sys
    if "--selftest" in sys.argv:
        raise SystemExit(selftest())
    raise SystemExit(main())
