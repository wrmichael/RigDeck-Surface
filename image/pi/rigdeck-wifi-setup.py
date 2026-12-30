#!/usr/bin/env python3
"""RigDeck headless Wi-Fi setup v3.

On boot: if Ethernet is up, or a saved Wi-Fi network connects, do nothing.
Otherwise broadcast AP "RigDeck-Setup" (WPA2 password "rigdeck-setup",
2.4GHz band bg channel 6) and serve a setup page at http://10.42.0.1/ .
Picking a network + password saves it in NetworkManager, drops the AP and
connects. Re-enter setup by creating an empty file "rigdeck-wifi-reset" on
the boot (FAT) partition, or deleting the saved connection over SSH.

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

def try_connect(ssid, password):
    """Drop AP, connect to chosen network. True on success (AP stays off)."""
    stop_ap()
    time.sleep(2)
    args = ["device", "wifi", "connect", ssid, "ifname", IFACE]
    if password:
        args += ["password", password]
    rc, out = nmcli(*args, timeout=90)
    log("connect", ssid, "rc", rc, out.strip()[-300:])
    if rc == 0 and wait_connected(45):
        nmcli("connection", "delete", AP_SSID)
        os.makedirs("/etc/rigdeck", exist_ok=True)
        open("/etc/rigdeck/wifi-configured", "w").write(ssid + "\n")
        log("connected to", ssid)
        return True
    nmcli("connection", "delete", ssid)
    STATE["error"] = f"Could not connect to {ssid}. Check the password and try again."
    STATE["networks"] = scan()
    start_ap()
    return False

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
<button>Connect</button></form>
<p>After Connect, this RigDeck-Setup network will disappear and the Pi will
join your Wi-Fi. Then reach it at <b>rigdeck.local</b> (SSH + VNC).</p>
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
        if self.path != "/connect":
            self.send_response(404); self.end_headers(); return
        length = int(self.headers.get("Content-Length", 0))
        form = parse_qs(self.rfile.read(length).decode(errors="ignore"))
        ssid = (form.get("ssid_manual", [""])[0].strip()
                or form.get("ssid", [""])[0].strip())
        password = form.get("password", [""])[0]
        station = re.sub(r"[^a-z0-9-]", "-", form.get("station", [""])[0].strip().lower()).strip("-")[:32]
        if station:
            open("/etc/rigdeck/station-name", "w").write(station + "\n")
        body = (f"<html><body style='font-family:sans-serif'>"
                f"<h1>Connecting to {html.escape(ssid)}...</h1>"
                f"<p>The RigDeck-Setup network will now disappear. Rejoin your "
                f"home Wi-Fi and open rigdeck.local. If it fails, RigDeck-Setup "
                f"will come back - reconnect and retry.</p></body></html>").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        if ssid:
            threading.Thread(target=self._connect, args=(ssid, password),
                             daemon=True).start()

    def _connect(self, ssid, password):
        time.sleep(1)
        if try_connect(ssid, password):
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

    reset = any(os.path.exists(p) for p in
                ("/boot/firmware/rigdeck-wifi-reset", "/boot/rigdeck-wifi-reset"))
    if reset:
        log("reset flag found; forgetting saved Wi-Fi")
        for name in saved_wifi():
            nmcli("connection", "delete", name)
        for p in ("/boot/firmware/rigdeck-wifi-reset", "/boot/rigdeck-wifi-reset"):
            try:
                os.remove(p)
            except OSError:
                pass
    else:
        if has_ipv4("eth0") and has_default_route():
            log("Ethernet up; no setup AP needed")
            return 0
        if saved_wifi():
            log("saved Wi-Fi present; waiting for it to connect")
            if wait_connected(60):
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
    log("Wi-Fi configured; setup done")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
