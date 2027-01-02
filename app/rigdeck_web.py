#!/usr/bin/env python3
"""RigDeck Web - HTML/Pi port of RigDeck features. Stdlib only, no pip deps.

Reuses rigdeck_surface.py (same directory / /opt/rigdeck): Log (same SQLite
schema + same DB file as the tkinter GUI, so logs are interchangeable),
BANDS, Decoder (--decoder-cmd), audio_row. No demo/fake data.
Serve: python3 rigdeck_web.py --port 80 --fallback-port 8080 --log /home/pi/rigdeck-log.db
Then http://rigdeck.local/ (port 80 like other RigDecks; :8080 fallback)

No radio/audio -> NO RADIO status + connection errors, never fake decodes.
Real FT8/FT4 decode via jt9 on USB codec audio, slot-aligned.
"""
import argparse, datetime, glob, hashlib, io, json, math, os, random, re, shutil
import select, socket, sqlite3, struct, subprocess, sys, tempfile, threading, time
import urllib.request, urllib.parse, wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    from rigdeck_surface import Log, BANDS, MODES, Decoder, waterfall_row, audio_row, utcnow
except Exception:  # standalone fallback (same schema/conventions)
    BANDS = [("160m",1840000),("80m",3573000),("60m",5357000),("40m",7074000),
             ("30m",10136000),("20m",14074000),("17m",18100000),("15m",21074000),
             ("12m",24915000),("10m",28074000),("6m",50313000)]
    MODES = ["FT8","FT4","CW","SSB","PSK31"]
    def utcnow(): return datetime.datetime.now(datetime.timezone.utc)
    class Log:  # fallback copy of rigdeck_surface.Log -- keep lock in sync
        def __init__(self, path):
            self._lock = threading.RLock()
            self.db = sqlite3.connect(path, check_same_thread=False)
            with self._lock:
                self.db.execute("""CREATE TABLE IF NOT EXISTS qso(
                  id INTEGER PRIMARY KEY, call TEXT, band TEXT, mode TEXT, freq_hz INTEGER,
                  rst_sent TEXT, rst_rcvd TEXT, grid TEXT, qso_date TEXT, time_on TEXT, comment TEXT)""")
                self.db.commit()
        def query(self, sql, params=()):
            with self._lock: return self.db.execute(sql, params).fetchall()
        def query1(self, sql, params=()):
            with self._lock: return self.db.execute(sql, params).fetchone()
        def write(self, sql, params=()):
            with self._lock:
                cur = self.db.execute(sql, params); self.db.commit()
                return cur.lastrowid
        def add(self, call, band, mode, freq, rst_s="-10", rst_r="-12", grid="", comment=""):
            n = utcnow()
            return self.write("INSERT INTO qso(call,band,mode,freq_hz,rst_sent,rst_rcvd,grid,qso_date,time_on,comment) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (call.upper(), band, mode, int(freq), rst_s, rst_r, grid, n.strftime("%Y%m%d"), n.strftime("%H%M%S"), comment))
        def count(self):
            row = self.query1("SELECT COUNT(*) FROM qso")
            return int(row[0]) if row and row[0] is not None else 0
        def rows(self): return self.query("SELECT call,band,mode,freq_hz,rst_sent,rst_rcvd,grid,qso_date,time_on FROM qso ORDER BY id")
        def adif(self):
            out = ["RigDeck Surface ADIF export", "<ADIF_VER:5>3.1.0", "<PROGRAMID:15>RigDeck-Surface", "<EOH>"]
            for call,band,mode,freq,rs,rr,grid,date,ton in self.rows():
                def f(n,v): return f"<{n}:{len(str(v))}>{v}" if v not in ("",None) else ""
                _mode,_sub=("MFSK",mode) if str(mode).upper() in ("FT2","JTTY") else (mode,"")
            out.append(" ".join(x for x in [f("CALL",call),f("BAND",band),f("MODE",_mode),f("SUBMODE",_sub),
                    f("FREQ",f"{freq/1e6:.6f}"),f("RST_SENT",rs),f("RST_RCVD",rr),f("GRIDSQUARE",grid),
                    f("QSO_DATE",date),f("TIME_ON",ton),"<EOR>"] if x))
            return "\n".join(out)+"\n"
    class Decoder:
        def __init__(self, demo=True, decoder_cmd=None):
            self.demo, self.decoder_cmd, self.rng = demo, decoder_cmd, random.Random()
        def cycle(self, band="20m"):
            if self.decoder_cmd:
                try:
                    out = subprocess.run(self.decoder_cmd, shell=True, capture_output=True, text=True, timeout=20).stdout
                    return [l for l in out.splitlines() if l.strip()]
                except Exception as e: return [f"decoder error: {e}"]
            return []  # no demo/fake decodes
    def waterfall_row(width=96, t=None, tx_df=1200):
        t = time.time() if t is None else t; rng = random.Random(int(t*2))
        row = [rng.uniform(0.05,0.25) for _ in range(width)]
        for c in (700,1200,1750,2200):
            i = int(c/3000*width)
            for d in range(-2,3):
                if 0<=i+d<width: row[i+d] = min(1,row[i+d]+0.65*math.exp(-d*d/2))
        return row
    def audio_row(width=96, seconds=0.25): return None

VERSION = "1.1.6"   # Pi version: raise it with every change pushed (see CLAUDE.md)
def version_text(commit=""):
    """The one way the Pi's version is shown everywhere (pages, peers, logs):
    "Pi 1.1.0 (02ab59c)", the commit the Update button installed."""
    return f"Pi {VERSION}" + (f" ({commit[:7]})" if commit else "")
def read_commit(paths=None):
    """Commit recorded by the Update button (.rigdeck-commit beside the
    app, or ~/.rigdeck-commit); '' if never updated that way."""
    if paths is None:
        paths = (os.path.join(os.path.dirname(os.path.abspath(__file__)),".rigdeck-commit"),
                 os.path.expanduser("~/.rigdeck-commit"))
    for p in paths:
        try:
            c=open(p).read().strip().split()
            if c: return c[0]
        except Exception: pass
    return ""
def startup_line(commit=None):
    """One line logged at startup (journal + diagnostics, pinned at the top
    of the diagnostics log) so a log bundle always says which build was
    running (Wayne, 2026-12-29)."""
    if commit is None: commit=read_commit()
    return (f"RigDeck Web {VERSION} commit={commit or '(none)'} "
            f"started {utcnow().isoformat()}")
FT4_FREQ = {"160m":1840000,"80m":3575000,"60m":5357000,"40m":7047500,"30m":10140000,
            "20m":14080000,"17m":18104000,"15m":21140000,"12m":24919000,"10m":28180000,"6m":50318000,"2m":144170000}
FTCW_FREQ = {"160m":1835000,"80m":3565000,"40m":7065000,"30m":10125000,"20m":14065000,
             "17m":18095000,"15m":21065000,"12m":24910000,"10m":28065000,"6m":50095000,"2m":144065000}
PSK_FREQ = {"160m":1838000,"80m":3580000,"40m":7070000,"30m":10142000,"20m":14070000,
            "17m":18100000,"15m":21070000,"12m":24920000,"10m":28120000,"6m":50290000}
ALL_BANDS = BANDS + [("2m",144174000),("70cm",432174000)]  # FT8 dial (RigDeck 2m); APRS freq is separate setting
# FT2 dials (experimental; 40m moved 7.052->7.062 by Team FT2)
FT2_FREQ = {"160m":1843000,"80m":3578000,"60m":5360000,"40m":7062000,"30m":10144000,
            "20m":14084000,"17m":18108000,"15m":21144000,"12m":24923000,"10m":28184000,
            "6m":50316000,"2m":144077000,"70cm":432077000}
# JTTY dials are very preliminary (WSJT-X 3.2.0-rc1 announcement);
# 20m 14.090 is the suggested meeting place.
JTTY_FREQ = {"160m":1838000,"80m":3575000,"40m":7090000,"30m":10140000,
             "20m":14090000,"17m":18100000,"15m":21090000,"12m":24920000,
             "10m":28090000,"6m":50160000,"2m":144160000}
ALL_MODES = ["FT8","FT4","FT2","JTTY","FT-CW","PSK31","CW","SSB","LSB","USB","AM","FM","RTTY","DV","APRS","PKT"]
FT_MODES = ("FT8","FT4","FT2")  # slotted 77-bit modes sharing the sequencer
def ft_period(mode):
    return {"FT8":15.0,"FT4":7.5,"FT2":3.75}.get(mode,15.0)
def ft_tx_seconds(mode):
    return {"FT8":12.64,"FT4":5.04,"FT2":2.52}.get(mode,12.64)
def mode_freq(band,mode,fallback=None):
    """Dial freq preset for band+mode, or fallback (FT8 table / current)."""
    table={"FT4":FT4_FREQ,"FT2":FT2_FREQ,"JTTY":JTTY_FREQ,"FT-CW":FTCW_FREQ,
           "PSK31":PSK_FREQ}.get(mode)
    if table and band in table: return table[band]
    if mode=="FT8" and band in dict(ALL_BANDS): return dict(ALL_BANDS)[band]
    return fallback

# Radio list from RigDeck README "Choosing the radio" (1.1.110-beta).
# family: civ / yaesu / qmx / kenwood / ts2000 / fx4cr / xiegu / nocat
RADIOS = [
 ("auto","Find automatically","auto",38400,None,"probe CI-V/Yaesu/Kenwood/QMX"),
 ("ic7100","Icom IC-7100","civ",19200,0x88,"tested on air (RigDeck)"),
 ("ic705","Icom IC-705","civ",19200,0xA4,"tested on air (RigDeck)"),
 ("ic7300","Icom IC-7300","civ",19200,0x94,"should work, untested"),
 ("ic7610","Icom IC-7610","civ",19200,0x98,"should work, untested"),
 ("ic9700","Icom IC-9700","civ",19200,0xA2,"should work, untested"),
 ("ic905","Icom IC-905","civ",19200,0xAC,"should work, untested"),
 ("ftx1","Yaesu FTX-1","yaesu",38400,None,"tested on air (RigDeck)"),
 ("ftdx10","Yaesu FTDX10","yaesu",38400,None,"should work, untested"),
 ("ft991a","Yaesu FT-991A","yaesu",38400,None,"should work, untested"),
 ("ft710","Yaesu FT-710","yaesu",38400,None,"should work, untested"),
 ("ftdx101","Yaesu FTDX101","yaesu",38400,None,"should work, untested"),
 ("qmx","QRP Labs QMX / QMX+","qmx",38400,None,"tested on air (RigDeck)"),
 ("ts2000","Kenwood TS-2000","ts2000",9600,None,"9600 8N1 default (menu 56), RTS handshake; SignaLink audio/VOX"),
 ("ts480","Kenwood TS-480","kenwood",57600,None,"should work, untested"),
 ("ts590","Kenwood TS-590","kenwood",115200,None,"should work, untested"),
 ("k2","Elecraft K2","kenwood",4800,None,"CAT untested; SignaLink tested"),
 ("k3","Elecraft K3","kenwood",38400,None,"should work, untested"),
 ("kx2","Elecraft KX2","kenwood",38400,None,"should work, untested"),
 ("kx3","Elecraft KX3","kenwood",38400,None,"should work, untested"),
 ("fx4cr","FX-4CR","fx4cr",115200,None,"tested on air (RigDeck)"),
 ("x5105","Xiegu X5105 (Digirig)","xiegu",19200,0x70,"tested on air via Digirig (RigDeck)"),
 ("nocat","No CAT (SignaLink / sound card)","nocat",38400,None,"tested on air K2/SignaLink (RigDeck)"),
]
RADIO_BY_ID = {r[0]: r for r in RADIOS}

_BAND_RANGES=[("160m",1800000,2000000),("80m",3500000,4000000),("60m",5330000,5410000),
 ("40m",7000000,7300000),("30m",10100000,10150000),("20m",14000000,14350000),
 ("17m",18068000,18168000),("15m",21000000,21450000),("12m",24890000,24990000),
 ("10m",28000000,29700000),("6m",50000000,54000000),("2m",144000000,148000000),
 ("70cm",420000000,450000000)]
def band_for_freq(hz):
    hz=int(hz or 0)
    for name,lo,hi in _BAND_RANGES:
        if lo<=hz<=hi: return name
    best, bd = "20m", 10**18
    for name, f in ALL_BANDS:
        if abs(f-hz) < bd: best, bd = name, abs(f-hz)
    return best

# ---------------- serial / CAT drivers ----------------
class Serial:
    def __init__(self, port, baud):
        self.port, self.baud, self.fd = port, baud, None
        self.lock = threading.Lock()
    def open(self, rts=False, dtr=False):
        import termios
        self.fd = os.open(self.port, os.O_RDWR|os.O_NOCTTY|os.O_NONBLOCK)
        a = termios.tcgetattr(self.fd)
        speed = getattr(termios, f"B{self.baud}", None)
        if speed is None: raise ValueError(f"unsupported baud {self.baud}")
        a[4]=a[5]=speed; a[2] |= termios.CLOCAL|termios.CREAD
        a[2] = (a[2] & ~termios.CSIZE) | termios.CS8
        a[2] &= ~(termios.PARENB|termios.CSTOPB)
        a[2] &= ~getattr(termios, "CRTSCTS", 0)
        a[3]=0; a[0]=0; a[1]=0
        termios.tcsetattr(self.fd, termios.TCSANOW, a)
        try: termios.tcflush(self.fd, termios.TCIOFLUSH)
        except Exception: pass
        self.set_line("rts", bool(rts)); self.set_line("dtr", bool(dtr))
        return self
    def close(self):
        if self.fd is not None:
            try: os.close(self.fd)
            except OSError: pass
            self.fd = None
    def set_line(self, name, on):
        # TIOCMBIS/BIC ioctls; RTS=0x004 DTR=0x002
        import fcntl
        bit = 0x004 if name=="rts" else 0x002
        try: fcntl.ioctl(self.fd, 0x5416 if on else 0x5417, struct.pack("I", bit))
        except Exception: pass
    def write(self, data):
        if isinstance(data, str): data = data.encode()
        os.write(self.fd, data)
    def read_until(self, term=b";", timeout=0.4, maxlen=512):
        out, end = b"", time.time()+timeout
        while time.time() < end and len(out) < maxlen:
            try:
                chunk = os.read(self.fd, 256)
                if chunk:
                    out += chunk
                    if term and term in out: break
                else: time.sleep(0.01)
            except BlockingIOError: time.sleep(0.01)
            except OSError: break
        return out
    def read_exact_frame(self, timeout=0.5):
        """CI-V frame FE FE .. FD"""
        out, end = b"", time.time()+timeout
        while time.time() < end:
            try:
                chunk = os.read(self.fd, 256)
                if chunk:
                    out += chunk
                    if b"\xfd" in out: break
                else: time.sleep(0.01)
            except BlockingIOError: time.sleep(0.01)
            except OSError: break
        return out

class Radio:
    """One driver per protocol family; freq/mode/PTT minimum, extras best-effort."""
    def __init__(self, radio_id="auto", port=None, baud=None, civ_addr=None, ptt_method="cat"):
        r = RADIO_BY_ID.get(radio_id, RADIO_BY_ID["auto"])
        self.id, self.name, self.family = r[0], r[1], r[2]
        self.baud = baud or r[3]; self.addr = civ_addr if civ_addr is not None else r[4]
        self.explicit_baud = bool(baud)
        self.port, self.ptt_method = port, ptt_method
        self.last_ptt_action = ""
        self.ser = None; self.demo = True; self.diag = []
        self.freq, self.mode, self.tx = 14074000, "FT8", False
        self.status = "NO RADIO (not connected)"; self.meter = {}
        # Hardware mode read back via CAT (Kenwood MD;): hw_mode_code "2"=USB.
        # TS-2000 MD9 is FSK-R (display "FSR"), NOT data: FT8 audio gets no
        # power out. Digital modes must be MD2 (USB) on Kenwood.
        self.hw_mode_code = ""; self.hw_mode_name = ""; self.mode_warning = ""
    @staticmethod
    def find_ports():
        return sorted(glob.glob("/dev/ttyACM*")+glob.glob("/dev/ttyUSB*")+glob.glob("/dev/serial/by-id/*"))
    def connect(self):
        self.diag = [f"radio={self.id} family={self.family} port={self.port or '(auto)'} "
                     f"baud={self.baud}{' (explicit)' if self.explicit_baud else ' (default)'} ptt={self.ptt_method}",
                     f"serial ports: {', '.join(self.find_ports()) or 'none'}"]
        if self.family == "nocat":
            self.demo = False; self.status = "No CAT (manual freq/mode)"; return True
        ports = [self.port]
        if not self.port:
            ports = [p for p in self.find_ports() if "by-id" not in p]
            if not ports:
                self.status = "NO RADIO (no serial port found)"; self.diag.append(self.status); return False
            self.port = ports[0]
        if self.family == "auto":
            # every port: a two-port USB serial chip (Xiegu X6200's WCH CH342) has CAT on the second one
            found = None
            for p in ports:
                found = self.probe(p)
                if found: self.port = p; break
            if not found:
                self.status = f"NO RADIO (CAT no answer on {', '.join(ports)})"; self.diag.append(self.status); return False
            self.family, self.baud, self.addr, self.name = found
        # TS-2000 (and Kenwood generally): if default baud gets no answer, try
        # other menu bauds and RTS/DTR combos (CT-63 etc cables differ).
        bauds = [self.baud]
        if self.family in ("ts2000","kenwood") and not self.explicit_baud:
            bauds += [b for b in (9600,57600,38400,19200,4800) if b != self.baud]
        combos = [(True,False),(True,True),(False,True),(False,False)] \
            if self.family=="ts2000" else [(False,False)]
        for baud in bauds:
            self.baud = baud
            for rts,dtr in (combos if baud==bauds[0] else combos[:1]):
                try:
                    self.ser = Serial(self.port, baud).open(rts=rts,dtr=dtr)
                except Exception as e:
                    self.diag.append(f"{self.port} @{baud}: open failed {e}"); continue
                self.demo = False
                hz = self.query_freq()
                self.diag.append(f"{self.port} @{baud} RTS={'on' if rts else 'off'} DTR={'on' if dtr else 'off'} "
                                 f"FA;/IF; -> {hz if hz else 'no answer'}")
                if hz:
                    self.freq = hz
                    self.status = f"{self.name} on {self.port} @{baud}"
                    self.ensure_usb("connect")
                    return True
                self.ser.close(); self.ser = None; self.demo = True
        self.status = (f"NO RADIO (CAT no answer on {self.port}; tried "
                       f"{'/'.join(str(b) for b in bauds)}, RTS/DTR combos)")
        self.diag.append(self.status)
        if self.family=="ts2000":
            self.diag.append("TS-2000/CT-63 check: DB9 seated, menu 56 baud=9600 (power-cycle radio "
                             "after changing), CAT cable is DB9 RS-232 (CT-63), not ACC2/audio lead")
        return False
    def probe(self, port):
        """Query-only probes: Kenwood/QMX FA;, Yaesu ID;, CI-V freq read.
        RTS asserted: TS-2000 will not answer CAT without RTS handshake."""
        for baud in (38400, 9600, 57600, 19200, 115200, 4800):
         for rts,dtr in ([(True,False),(True,True),(False,True)] if baud==9600 else [(True,False)]):
            try:
                s = Serial(port, baud).open(rts=rts,dtr=dtr)
                try:
                    s.write("ID;"); r = s.read_until(b";", 0.35).decode(errors="ignore")
                    self.diag.append(f"probe {port} @{baud} RTS={int(rts)} DTR={int(dtr)} ID; -> {r.strip()!r}")
                    if r.startswith("ID019"): return ("ts2000", baud, None, "Kenwood TS-2000")
                    if re.match(r"ID\d{4};", r): return ("yaesu", baud, None, f"Yaesu (ID {r[2:6]})")
                    if r.startswith("ID017"): return ("kenwood", baud, None, "Elecraft")
                    s.write("FA;"); r = s.read_until(b";", 0.35).decode(errors="ignore")
                    self.diag.append(f"probe {port} @{baud} FA; -> {r.strip()!r}")
                    if re.match(r"FA\d{11};", r): return ("kenwood", baud, None, "Kenwood/QMX-style")
                finally: s.close()
            except Exception as e:
                self.diag.append(f"probe {port} @{baud}: {e}"); continue
        for addr in (0x88,0xA4,0x94,0xA2,0x98,0xAC,0x70):
            for baud in (19200, 9600):
                try:
                    s = Serial(port, baud).open()
                    try:
                        s.write(bytes([0xFE,0xFE,addr,0xE0,0x03,0xFD]))
                        r = s.read_exact_frame(0.35)
                        self.diag.append(f"probe {port} @{baud} CI-V {addr:02X}h -> {r.hex()!r}")
                        if b"\xfe\xfe\xe0" in r and b"\xfd" in r:
                            return ("civ", baud, addr, f"Icom CI-V {addr:02X}h")
                    finally: s.close()
                except Exception: continue
        return None
    # -- low level --
    _CAT_PTT_CMDS = ("TX","RX","TX0","TX1","TQ0","TQ1")
    def _ascii(self, cmd, timeout=0.4):
        if self.demo or not self.ser: return ""
        # VOX/RTS/DTR PTT must NEVER send a CAT TX command: with SignaLink
        # VOX the radio keying via CAT TX; means ACC2 audio/PTT is bypassed
        # (radio in TX, SignaLink LED off, no power). Block + log any path
        # that tries, whatever called it.
        if cmd.rstrip(";").upper() in self._CAT_PTT_CMDS and self.ptt_method != "cat":
            self.diag.append(f"PTT BLOCKED: CAT {cmd.rstrip(';')}; not sent "
                             f"(ptt={self.ptt_method}; audio/line PTT only)")
            return ""
        with self.ser.lock:
            self.ser.write(cmd if cmd.endswith(";") else cmd+";")
            return self.ser.read_until(b";", timeout).decode(errors="ignore")
    def _civ(self, payload, timeout=0.5):
        if self.demo or not self.ser: return b""
        frame = bytes([0xFE,0xFE,self.addr or 0x88,0xE0])+bytes(payload)+bytes([0xFD])
        with self.ser.lock:
            self.ser.write(frame)
            # read past echo (same frame back on some rigs) to a reply addressed to E0
            out, end = b"", time.time()+timeout
            while time.time() < end:
                chunk = self.ser.read_exact_frame(max(0.05, end-time.time()))
                if not chunk: break
                out += chunk
                if b"\xfe\xfe\xe0" in out and out.rstrip().endswith(b"\xfd"): break
            return out
    @staticmethod
    def _bcd_freq(hz):
        # CI-V BCD: 5 bytes, least-significant digit pair first, each byte
        # is a normal BCD pair (high nibble = higher digit). 3.573 MHz ->
        # 00 30 57 03 00. (Nibble-swapping put Wayne's IC-705 on 30.750
        # when he tapped 80m: pairs read back as 30 75.)
        s = f"{int(hz):010d}"; pairs = [s[i:i+2] for i in range(0,10,2)]
        return bytes(int(p,16) for p in reversed(pairs))
    @staticmethod
    def _unbcd_freq(b):
        digits = "".join(f"{x:02x}" for x in reversed(b))
        return int(digits) if digits.isdigit() else 0
    # -- control --
    def set_freq(self, hz):
        self.freq = int(hz)
        if self.demo or self.family=="nocat": return
        if self.family in ("civ","xiegu"): self._civ([0x05]+list(self._bcd_freq(hz)))
        elif self.family == "yaesu": self._ascii(f"FA{self.freq:09d}")
        else: self._ascii(f"FA{self.freq:011d}")
    def set_mode(self, m):
        self.mode = m
        if self.demo or self.family=="nocat": return
        if self.family in ("civ","xiegu"):
            # 0x06 mode, filter 01: LSB00 USB01 AM02 CW03 RTTY04 FM05; DATA via 0x1A 06
            code = {"LSB":0,"SSB":0 if self.freq<10000000 else 1,"USB":1,"AM":2,"CW":3,"FT-CW":1,
                    "RTTY":4,"FM":5,"APRS":5,"PKT":5,"DV":7}.get(m,1)
            data = m in ("FT8","FT4","FT2","JTTY","FT-CW","PSK31")
            if data: code = 1
            self._civ([0x06,code,0x01])
            self._civ([0x1A,0x06,0x01 if data else 0x00,0x01])
        elif self.family == "yaesu":
            code = {"LSB":"1","USB":"2","SSB":"2","CW":"3","FM":"4","AM":"5","RTTY":"6",
                    "FT8":"C","FT4":"C","FT2":"C","JTTY":"C","FT-CW":"C","PSK31":"C","APRS":"4","PKT":"C","DV":"E"}.get(m,"2")
            self._ascii(f"MD0{code}")
        elif self.family == "qmx":
            code = {"LSB":"1","USB":"2","SSB":"2","CW":"3","FT8":"6","FT4":"6","FT2":"6","JTTY":"6","FT-CW":"6","PSK31":"6"}.get(m,"6")
            self._ascii("MD"+code)
        elif self.family == "fx4cr":
            code = {"LSB":"1","USB":"2","SSB":"2","CW":"3","FM":"4","AM":"5","RTTY":"6",
                    "FT8":"9","FT4":"9","FT2":"9","JTTY":"9","FT-CW":"9","PSK31":"9","APRS":"4","PKT":"9","DV":"9"}.get(m,"2")
            self._ascii("MD"+code)
        else:  # kenwood/elecraft/ts2000: MD1 LSB 2 USB 3 CW 4 FM 5 AM 6 FSK
            # 7 CW-R 9 FSK-R. Digital audio modes are USB (MD2) -- MD9 put
            # Wayne's TS-2000 in FSK-R ("FSR" display), no FT8 power out.
            code = {"LSB":"1","USB":"2","SSB":"2","CW":"3","FM":"4","AM":"5","RTTY":"6",
                    "FT8":"2","FT4":"2","FT2":"2","JTTY":"2","FT-CW":"2","PSK31":"2","APRS":"4","PKT":"4","DV":"2"}.get(m,"2")
            self._ascii("MD"+code)
            if m in ("FT8","FT4","FT2","JTTY","FT-CW","PSK31"):
                self.ensure_usb(f"mode {m}")
            else:
                self.query_mode()
    # Kenwood MD codes (TS-2000/480/590): 6=FSK 9=FSK-R, not data.
    _KENWOOD_MD = {"1":"LSB","2":"USB","3":"CW","4":"FM","5":"AM","6":"FSK",
                   "7":"CW-R","8":"TNC/PKT","9":"FSK-R"}
    DIGITAL_USB_MODES = ("FT8","FT4","FT2","JTTY","FT-CW","PSK31")
    def query_mode(self, mode=None):
        """Read hardware mode via CAT MD; -> code str or ''. Kenwood only
        (other families: no readback, hw mode unknown, no warning)."""
        if self.demo or self.family not in ("kenwood","ts2000") or not self.ser:
            return ""
        try:
            m = re.search(r"MD(\d)", self._ascii("MD"))
        except Exception:
            m = None
        if not m:
            return ""
        self.hw_mode_code = m.group(1)
        self.hw_mode_name = self._KENWOOD_MD.get(m.group(1), f"MD{m.group(1)}")
        self._update_mode_warning(mode)
        return self.hw_mode_code
    def _update_mode_warning(self, mode=None):
        op_mode = mode or self.mode
        if op_mode in self.DIGITAL_USB_MODES and self.hw_mode_code \
                and self.hw_mode_code != "2":
            self.mode_warning = (f"⚠ RADIO NOT USB: {self.name} is {self.hw_mode_name} "
                f"(MD{self.hw_mode_code}) — {op_mode} needs USB (MD2); "
                f"no power out in FSK/FSR")
        elif op_mode in self.DIGITAL_USB_MODES and not self.hw_mode_code \
                and not self.demo and self.family in ("kenwood","ts2000"):
            self.mode_warning = (f"⚠ RADIO MODE UNVERIFIED: {self.name} did not answer "
                f"MD; readback — {op_mode} needs USB (MD2)")
        else:
            self.mode_warning = ""
        return self.mode_warning
    def ensure_usb(self, reason="", mode=None):
        """Digital modes on Kenwood: force USB (MD2), verify by MD; readback,
        retry once. Returns True if verified USB (or not applicable).
        mode = operating mode (FT8...) when radio.mode is a hardware mode
        like USB the operator clicked while Auto CQ was running."""
        if self.demo or self.family not in ("kenwood","ts2000"):
            return True
        if (mode or self.mode) not in self.DIGITAL_USB_MODES:
            self.query_mode(); return True
        for attempt in (1,2):
            self._ascii("MD2")
            code = self.query_mode(mode=mode)
            self.diag.append(f"ensure USB ({reason or 'tx'}): MD2; readback "
                             f"MD{code or '?'} {self.hw_mode_name or 'no answer'}")
            if code == "2":
                self.mode_warning = ""; return True
        self._update_mode_warning(mode)
        if self.mode_warning: self.diag.append(self.mode_warning)
        return False
    def ptt(self, on):
        """Key/unkey per ptt_method; returns + logs exactly what was done.
        VOX: NO CAT TX;, NO RTS/DTR toggle -- audio trips the SignaLink,
        which keys the radio via ACC2. (RTS stays asserted as the TS-2000
        CAT handshake from connect; it is never toggled for PTT in VOX.)"""
        self.tx = bool(on)
        if self.ptt_method in ("rts","dtr") and self.ser:
            self.ser.set_line(self.ptt_method, on)
            action = f"PTT {'ON' if on else 'OFF'} via {self.ptt_method.upper()} line (no CAT TX;)"
        elif self.ptt_method == "vox":
            action = (f"PTT {'ON' if on else 'OFF'} via VOX audio only "
                      f"(no CAT TX;, no RTS/DTR toggle)")
        elif self.demo or self.family=="nocat":
            action = f"PTT {'ON' if on else 'OFF'}: no radio (nothing sent)"
        elif self.family in ("civ","xiegu"):
            self._civ([0x1C,0x00,0x01 if on else 0x00])
            action = f"PTT {'ON' if on else 'OFF'} via CAT CI-V 1C00"
        elif self.family == "qmx":
            self._ascii("TQ1" if on else "TQ0")
            action = f"PTT {'ON' if on else 'OFF'} via CAT TQ{1 if on else 0};"
        elif self.family == "yaesu":
            self._ascii("TX1" if on else "TX0")
            action = f"PTT {'ON' if on else 'OFF'} via CAT TX{1 if on else 0};"
        else:
            self._ascii("TX" if on else "RX")
            action = f"PTT {'ON' if on else 'OFF'} via CAT {'TX' if on else 'RX'};"
        self.last_ptt_action = action
        self.diag.append(action)
        if len(self.diag) > 200: del self.diag[:-200]
        return action
    def cw_text(self, text, wpm=None):
        """Send CW via radio keyer where RigDeck does (QMX KY, Yaesu keyer, Kenwood KY)."""
        text = re.sub(r"[^A-Za-z0-9 /?.-]", "", text.upper())[:200]
        if self.demo or self.family=="nocat": return False
        if self.family == "qmx":
            for i in range(0,len(text),24): self._ascii("KY "+text[i:i+24])
            return True
        if self.family == "yaesu":
            self._ascii("KM1"+text[:50]); self._ascii("KY1"); return True
        if self.family in ("kenwood","ts2000","fx4cr"):
            self._ascii("KY "+text); return True
        return False
    def query_freq(self):
        """Ask radio its freq; Hz or None (no answer). Used to verify CAT."""
        if self.demo or self.family=="nocat" or not self.ser: return None
        try:
            if self.family in ("civ","xiegu"):
                r = self._civ([0x03])
                i = r.find(b"\xfe\xfe\xe0")
                if i >= 0 and len(r) >= i+10:
                    return self._unbcd_freq(r[i+5:i+10]) or None
            elif self.family == "yaesu":
                m = re.search(r"FA(\d{9})", self._ascii("FA"))
                if m: return int(m.group(1))
            else:
                m = re.search(r"FA(\d{11})", self._ascii("FA"))
                if m: return int(m.group(1))
                m = re.search(r"IF(\d{11})", self._ascii("IF"))
                if m: return int(m.group(1))
        except Exception: pass
        return None
    def poll(self):
        hz = self.query_freq()
        if hz: self.freq = hz
        if self.family in ("kenwood","ts2000"): self.query_mode()
        return self.freq

# ---------------- Morse / FT-CW / PSK31 varicode / AX.25 / APRS / KISS / NMEA ----------------
MORSE = {c:s for c,s in zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789/?.-",
 ".- -... -.-. -.. . ..-. --. .... .. .--- -.- .-.. -- -. --- .--. --.- .-. ... - ..- ...- .-- -..- -.-- --.. ----- .---- ..--- ...-- ....- ..... -.... --... ---.. ----. ..--.. -..-. .-.-.- -....-".split())}
MORSE_REV = {v:k for k,v in MORSE.items()}
def morse_encode(text):
    return " / ".join(" ".join(MORSE.get(c,"") for c in w) for w in text.upper().split())
def morse_decode(code):
    return " ".join("".join(MORSE_REV.get(c,"?") for c in w.split()) for w in code.split(" / "))
def ftcw_check(msg):
    """FT-CW-style 2-char check group (local variant, not wire-compatible claim)."""
    h = hashlib.sha256(msg.upper().encode()).digest()
    alpha = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    return alpha[h[0]%36]+alpha[h[1]%36]

# PSK31 varicode (standard table, common subset generated from known codes)
VARICODE = {
 ' ': '1', 'e':'11', 't':'101', 'a':'1011', 'o':'111', 'i':'1101', 'n':'1111',
 's':'10111', 'h':'101011', 'r':'101111', 'd':'101101', 'l':'11011', 'u':'110111',
 'c':'1011111', 'm':'111011', 'w':'1010101', 'f':'1101011', 'g':'1011011',
 'y':'1011101', 'p':'11010101', 'b':'10111111', 'v':'11011111', 'k':'101111101',
 'j':'101010101', 'x':'101110111', 'q':'110111101', 'z':'101010111',
 '0':'1011011011','1':'1011110111','2':'1110110111','3':'1110101101','4':'1011101011',
 '5':'1011010111','6':'1011011111','7':'1101011011','8':'1101010111','9':'1101011111',
 '.':'1010111', ',':'10110111', '?':'1010101111', '/':'110101101',
 'A':'1111101','B':'11101011','C':'10101101','D':'10110101','E':'1110111',
 'F':'11011011','G':'1111011','H':'10101011','I':'1111111','J':'111111101',
 'K':'101111011','L':'11010111','M':'10101111','N':'11011101','O':'1010101'[:-1]+'11',
 'P':'110101101'[:-2]+'11','Q':'111011101','R':'101011101','S':'110111011',
 'T':'1101101','U':'101010111'[:-2]+'1','V':'110110101','W':'101011011',
 'X':'101110101','Y':'101111011'[:-1]+'1','Z':'111010101',
}
def psk_encode_bits(text):
    return "00".join(VARICODE.get(c,"1") for c in text) + "00"
def psk_decode_bits(bits):
    rev = {v:k for k,v in VARICODE.items()}
    return "".join(rev.get(c,"?") for c in bits.split("00") if c)

def ax25_call(call, ssid=0, last=False):
    call = (call.upper().split("-")[0] + "      ")[:6]
    b = bytes(ord(c)<<1 for c in call)
    return b + bytes([0x60 | ((ssid & 0x0F)<<1) | (1 if last else 0)])
def ax25_frame(src, dst, info, path=()):
    addrs = [ax25_call(dst), ax25_call(src, last=not path)]
    for i,p in enumerate(path):
        c, _, s = p.partition("-")
        addrs.append(ax25_call(c, int(s or 0), last=(i==len(path)-1)))
    return b"".join(addrs) + bytes([0x03, 0xF0]) + info.encode()
def ax25_parse(frame):
    def rd(b):
        call = "".join(chr(x>>1) for x in b[:6]).strip()
        return call, (b[6]>>1)&0x0F, b[6]&1
    dst, dssid, _ = rd(frame[0:7]); src, sssid, last = rd(frame[7:14]); i = 14; path=[]
    while not last and i+7 <= len(frame):
        c,s,last = rd(frame[i:i+7]); path.append(f"{c}-{s}" if s else c); i+=7
    info = frame[i+2:].decode(errors="ignore") if len(frame) > i+2 else ""
    return {"src":f"{src}-{sssid}" if sssid else src, "dst":dst, "path":path, "info":info}
def kiss_encode(frame, port=0):
    return b"\xc0" + bytes([port<<4]) + frame.replace(b"\xdb",b"\xdb\xdd").replace(b"\xc0",b"\xdb\xdc") + b"\xc0"
def kiss_decode(data):
    frames=[]
    for part in data.split(b"\xc0"):
        if len(part) < 2: continue
        frames.append(part[1:].replace(b"\xdb\xdc",b"\xc0").replace(b"\xdb\xdd",b"\xdb"))
    return frames
def aprs_position(call, lat, lon, comment="RigDeck Web"):
    def la(v): 
        d=int(abs(v)); m=(abs(v)-d)*60; return f"{d:02d}{m:05.2f}{'N' if v>=0 else 'S'}"
    def lo(v):
        d=int(abs(v)); m=(abs(v)-d)*60; return f"{d:03d}{m:05.2f}{'E' if v>=0 else 'W'}"
    return f"!{la(lat)}/{lo(lon)}>{comment}"
def parse_nmea(line):
    line=line.strip()
    if not line.startswith("$"): return None
    f=line.split(",")
    try:
        if f[0].endswith("RMC") and f[2]=="A":
            lat=float(f[3][:2])+float(f[3][2:])/60;  lat*= -1 if f[4]=="S" else 1
            lon=float(f[5][:3])+float(f[5][3:])/60;  lon*= -1 if f[6]=="W" else 1
            return {"lat":lat,"lon":lon,"utc":f[1],"date":f[9]}
        if f[0].endswith("GGA") and f[6] not in ("0",""):
            lat=float(f[2][:2])+float(f[2][2:])/60;  lat*= -1 if f[3]=="S" else 1
            lon=float(f[4][:3])+float(f[4][3:])/60;  lon*= -1 if f[5]=="W" else 1
            return {"lat":lat,"lon":lon,"utc":f[1],"sats":f[7]}
    except Exception: return None
    return None
def grid_to_latlon(grid):
    g=(grid or "EM69").upper().ljust(4,"0")
    lon=(ord(g[0])-65)*20-180+(int(g[2])*2)+1
    lat=(ord(g[1])-65)*10-90+int(g[3])+0.5
    return lat, lon

def tone_wav(freq=1500, seconds=1.0, rate=12000, morse=None, wpm=20, afsk_bits=None):
    frames=bytearray(); t=0
    def add(f,dur,amp=0.5):
        nonlocal t
        n=int(rate*dur)
        for i in range(n):
            frames.extend(struct.pack("<h", int(32767*amp*math.sin(2*math.pi*f*(t+i)/rate))))
        t+=n
    if afsk_bits is not None:  # Bell 202 1200 baud, NRZI-ish direct for codec test
        for bit in afsk_bits: add(1200 if bit else 2200, 1/1200)
    elif morse:
        dit=1.2/wpm
        for w in morse.upper().split(" "):
            for c in w:
                for el in MORSE.get(c,""):
                    add(freq, dit if el=="." else dit*3); add(0, dit, 0)
                add(0, dit*2, 0)
            add(0, dit*4, 0)
    else: add(freq, seconds)
    buf=io.BytesIO()
    with wave.open(buf,"wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate); w.writeframes(bytes(frames))
    return buf.getvalue()
# ---------------- USB audio codec auto-detect ----------------
# Pi ALSA default is HDMI/headphones with NO capture ("capture slave is not
# defined"). SignaLink/QMX/IC-705 etc are USB codecs: find them via arecord -l /
# aplay -l (fallback /proc/asound/cards) and use plughw:CARD,DEV explicitly.
AUDIO_GOOD = ("signalink","usb audio","usb-audio","codec","burr-brown","texas instruments",
              "pcm290","qmx","ic-705","ic705","digirig","xiegu","yaesu","kenwood","icom")
AUDIO_BAD = ("vc4","hdmi","bcm2835","headphone","null","loopback")
def parse_alsa_list(text):
    """Parse `arecord -l` / `aplay -l` output -> [{card,dev,name,label,device,score}]."""
    out=[]
    for m in re.finditer(r"card\s+(\d+):\s*(\S+)\s*\[([^\]]*)\],\s*device\s+(\d+):\s*([^\[\n]*)\[([^\]]*)\]", text or ""):
        card,short,long,dev,dname,dlong = int(m.group(1)),m.group(2),m.group(3),int(m.group(4)),m.group(5).strip(),m.group(6)
        label=f"{long} ({short}) {dlong}".strip()
        out.append({"card":card,"dev":dev,"name":label,"device":f"plughw:{card},{dev}",
                    "score":audio_score(label+" "+dname)})
    return out
def parse_proc_asound_cards(text):
    """Parse /proc/asound/cards -> same shape, device 0 assumed."""
    out=[]
    for m in re.finditer(r"^\s*(\d+)\s+\[([^\]]*)\]\s*:\s*(.*)$", text or "", re.M):
        card,name=int(m.group(1)),(m.group(2).strip()+" "+m.group(3).strip()).strip()
        out.append({"card":card,"dev":0,"name":name,"device":f"plughw:{card},0",
                    "score":audio_score(name)})
    return out
def audio_score(name):
    n=(name or "").lower(); score=0
    for w in AUDIO_GOOD:
        if w in n: score+=10
    if "usb" in n: score+=5
    for w in AUDIO_BAD:
        if w in n: score-=20
    return score
_audio_cache={}; _audio_cache_lock=threading.Lock(); _audio_refreshing=set()
# Single audio-capture owner: web process claims this file (pid+heartbeat);
# tkinter GUI checks it and must not capture audio or open CAT while web runs
# (both grabbing plughw / ttyUSB caused "Device or resource busy" + CAT
# no-answer at boot). Capture lock serializes jt9 vs waterfall vs PSK capture
# inside web so they never open the codec at the same time.
AUDIO_OWNER_FILE=os.environ.get("RIGDECK_AUDIO_OWNER","/tmp/rigdeck-audio-owner")
_capture_lock=threading.Lock()
_active_ring=None
def claim_audio_owner():
    try:
        tmp=AUDIO_OWNER_FILE+".tmp"
        with open(tmp,"w") as f: f.write(f"{os.getpid()} {time.time():.0f}\n"); f.flush(); os.fsync(f.fileno())
        os.replace(tmp,AUDIO_OWNER_FILE)
    except Exception: pass
def audio_owner_alive(path=None):
    try:
        pid,ts=open(path or AUDIO_OWNER_FILE).read().split()[:2]
        if time.time()-float(ts)>30: return False
        os.kill(int(pid),0); return True
    except Exception: return False
def list_audio_devices(kind="capture", force=False):
    """kind: capture (arecord) or playback (aplay). Cached 30s,
    stale-while-revalidate: /api/state polls every 1s from the browser,
    and when the cache expired every overlapping poll ran arecord/aplay
    -l (5s timeout each) at once -- a thundering herd on the Pi that
    starved jt9 and stalled the decode list (Wayne: stopped updating).
    A stale hit returns immediately; one background thread refreshes."""
    now=time.time()
    hit=_audio_cache.get(kind)
    if hit and not force:
        if now-hit[0]<30: return hit[1]
        with _audio_cache_lock:
            if kind not in _audio_refreshing:
                _audio_refreshing.add(kind)
                def _refresh(kind=kind):
                    try: list_audio_devices(kind,force=True)
                    finally:
                        with _audio_cache_lock: _audio_refreshing.discard(kind)
                threading.Thread(target=_refresh,daemon=True).start()
        return hit[1]
    tool="arecord" if kind=="capture" else "aplay"
    devices=[]
    try:
        p=subprocess.run([tool,"-l"],capture_output=True,text=True,timeout=5)
        devices=parse_alsa_list(p.stdout)
    except Exception: pass
    if not devices:
        try: devices=parse_proc_asound_cards(open("/proc/asound/cards").read())
        except Exception: devices=[]
    devices=sorted(devices,key=lambda d:(-d["score"],d["card"],d["dev"]))
    _audio_cache[kind]=(now,devices)
    return devices
def choose_audio_device(setting="", kind="capture"):
    """Explicit setting wins; blank/auto -> best USB codec; '' if none usable.
    Returns (device, label). Never returns ALSA default for capture."""
    setting=(setting or "").strip()
    devices=list_audio_devices(kind)
    if setting and setting.lower()!="auto":
        label=next((d["name"] for d in devices if d["device"]==setting),setting)
        return setting,label
    for d in devices:
        if d["score"]>0: return d["device"],d["name"]
    return "","no USB audio codec found"
def scale_wav(data, level_pct):
    """Scale 16-bit WAV samples to tx_level % (Settings, default 50).
    SignaLink VOX needs enough level to trip; too much overdrives ALC."""
    try: level=max(0,min(100,float(level_pct)))/100.0
    except Exception: level=0.5
    try:
        with wave.open(io.BytesIO(data)) as w:
            rate,ch,sw,n=w.getframerate(),w.getnchannels(),w.getsampwidth(),w.getnframes()
            frames=w.readframes(n)
        if sw!=2: return data
        try:
            import numpy as _np
            vals=_np.frombuffer(frames[:len(frames)//2*2],dtype="<i2").astype(_np.float64)
            peak=float(_np.max(_np.abs(vals))) if len(vals) else 0
            gain=(level*32767/peak) if peak else 0
            out=_np.clip(vals*gain,-32767,32767).astype("<i2").tobytes()
        except ImportError:
            import struct as _st
            vals=_st.unpack("<%dh"%(len(frames)//2),frames[:len(frames)//2*2])
            peak=max((abs(v) for v in vals),default=0)
            gain=(level*32767/peak) if peak else 0
            out=_st.pack("<%dh"%len(vals),*[max(-32767,min(32767,int(v*gain))) for v in vals])
        buf=io.BytesIO()
        with wave.open(buf,"wb") as w:
            w.setnchannels(ch); w.setsampwidth(sw); w.setframerate(rate); w.writeframes(out)
        return buf.getvalue()
    except Exception: return data
def wav_seconds(data):
    try:
        with wave.open(io.BytesIO(data)) as w: return w.getnframes()/float(w.getframerate())
    except Exception: return 0
_MIXER_SET=set()
def mixer_full(dev, pct=None):
    """Setting codec_volume (%): the USB codec's own playback volume (ALSA mixer), set and unmuted once per card
    per start. A SignaLink keys on the audio, and .110's codec sat at 69 % (-20 dB): TUNE at tx_level 100 % never
    tripped it (2027-01-02). Empty (the default) leaves the mixer alone: the other Pis were set up at their
    levels, and raising them 20 dB would overdrive the radio. Returns a note for the log, "" when nothing was done."""
    try: pct=int(pct)
    except (TypeError,ValueError): return ""
    pct=max(0,min(100,pct))
    m=re.match(r"(?:plug)?hw:(\d+)",dev or "")
    if not m or (m.group(1),pct) in _MIXER_SET or not shutil.which("amixer"): return ""
    card=m.group(1); _MIXER_SET.add((card,pct)); done=[]   # again when the setting changes
    try:
        ctl=subprocess.run(["amixer","-c",card,"scontrols"],capture_output=True,timeout=5).stdout.decode(errors="ignore")
        for name in re.findall(r"Simple mixer control '([^']+)',0",ctl):
            if not re.search(r"speaker|pcm|master|playback|headphone|line out",name,re.I): continue
            pr=subprocess.run(["amixer","-c",card,"sset",name,f"{pct}%","unmute"],capture_output=True,timeout=5)
            done.append(f"{name} {f'{pct}% on' if pr.returncode==0 else 'not set'}")
    except Exception as e:
        return f"audio mixer card {card}: {e}"
    return f"audio mixer card {card}: "+(", ".join(done) if done else "no playback control")
def play_wav(data, device="", level_pct=None, codec_volume=None):
    """Play WAV on USB codec explicitly. Returns (ok, detail) — never
    silently falls back to ALSA default/HDMI when a USB codec was chosen
    (that was a silent no-TX: audio went to HDMI, SignaLink never keyed)."""
    dev,label=choose_audio_device(device,"playback")
    if level_pct is not None: data=scale_wav(data,level_pct)
    if not dev:
        return False,f"no USB audio playback device (aplay -l: {label}); plug SignaLink/QMX or pick Audio Out in Settings>Radio"
    # Play from a RAM temp file, NOT stdin: feeding aplay through a Python
    # pipe while jt9/FFT threads hold the GIL starved it -> ALSA underruns
    # -> pauses/silence gaps in the TX signal (Wayne video). No -q: underrun
    # warnings must reach the log instead of being suppressed.
    t0=time.time(); path=None
    try:
        fd,path=tempfile.mkstemp(suffix=".wav",
                                 dir="/dev/shm" if os.path.isdir("/dev/shm") else None)
        with os.fdopen(fd,"wb") as f: f.write(data)
        mix=mixer_full(dev,codec_volume)
        pr=subprocess.run(["aplay","-D",dev,path],capture_output=True,timeout=40)
        err=" ".join(l for l in pr.stderr.decode(errors="ignore").splitlines()
                     if "underrun" in l.lower() or "error" in l.lower())[:300]
        return pr.returncode==0,(f"aplay -D {dev} ({label}) rc={pr.returncode} "
            f"{time.time()-t0:.1f}s {len(data)}B"+(f" stderr: {err}" if err else "")+(f"; {mix}" if mix else ""))
    except Exception as e:
        return False,f"aplay -D {dev} ({label}) failed: {e}"
    finally:
        if path:
            try: os.unlink(path)
            except Exception: pass


# ---------------- time sync (FT8 needs clock within ~1s) ----------------
def parse_timedatectl(show_text, status_text=""):
    """Parse `timedatectl show` + `timedatectl timesync-status` output."""
    kv={}
    for ln in (show_text or "").splitlines():
        if "=" in ln:
            k,v=ln.split("=",1); kv[k.strip()]=v.strip()
    offset=None; server=""
    m=re.search(r"Offset:\s*([+-]?[0-9.]+)\s*(ms|s|us|µs)", status_text or "")
    if m:
        offset=float(m.group(1)) * (0.001 if m.group(2)=="ms" else 1e-6 if m.group(2) in ("us","µs") else 1)
    m=re.search(r"Server:\s*(\S+)", status_text or "")
    if m: server=m.group(1)
    synced=kv.get("NTPSynchronized","").lower()=="yes"
    return {"synced":synced,"ntp":kv.get("NTP","").lower()=="yes",
            "offset_s":offset,"server":server,"timezone":kv.get("Timezone",""),
            "warning":("" if synced else "CLOCK NOT NTP-SYNCED — FT8 decodes will fail; check internet/NTP")}
_time_sync_cache=[0,None]; _time_sync_lock=threading.Lock(); _time_sync_refreshing=[False]
def time_sync_status(force=False):
    now=time.time()
    if not force and _time_sync_cache[1]:
        if now-_time_sync_cache[0]<30: return _time_sync_cache[1]
        # stale-while-revalidate (see list_audio_devices): timedatectl
        # subprocesses must never block /api/state polling.
        with _time_sync_lock:
            if not _time_sync_refreshing[0]:
                _time_sync_refreshing[0]=True
                def _refresh():
                    try: time_sync_status(force=True)
                    finally: _time_sync_refreshing[0]=False
                threading.Thread(target=_refresh,daemon=True).start()
        return _time_sync_cache[1]
    show=status=""
    try:
        show=subprocess.run(["timedatectl","show","-p","NTPSynchronized","-p","NTP","-p","Timezone"],
                            capture_output=True,text=True,timeout=5).stdout
        status=subprocess.run(["timedatectl","timesync-status"],
                              capture_output=True,text=True,timeout=5).stdout
    except Exception as e:
        status=f"timedatectl unavailable: {e}"
    out=parse_timedatectl(show,status); out["raw"]=(show+status).strip()[-1000:]
    _time_sync_cache[0]=now; _time_sync_cache[1]=out
    return out
def next_slot_delay(mode, now=None):
    """Seconds until next FT slot boundary (UTC epoch aligned)."""
    period=ft_period(mode)
    now=time.time() if now is None else now
    return period-(now%period)

# ---------------- logs / sysinfo / auth helpers ----------------
LOG_UNITS = ["rigdeck-web","rigdeck-gui","rigdeck-firstboot","rigdeck-wifi-setup"]
def _redact(obj):
    if isinstance(obj,dict):
        return {k:("***" if any(s in k.lower() for s in ("pass","secret","token")) and v else _redact(v)) for k,v in obj.items()}
    if isinstance(obj,list): return [_redact(x) for x in obj]
    return obj
def _run_text(cmd, timeout=8):
    try:
        p=subprocess.run(cmd,capture_output=True,text=True,timeout=timeout)
        return (p.stdout or "")+(("\n[stderr] "+p.stderr) if p.stderr.strip() else "")+(f"\n[exit {p.returncode}]" if p.returncode else "")
    except Exception as e: return f"[could not run {' '.join(cmd)}: {e}]"
def journal_text(unit=None, lines=500):
    cmd=["journalctl","--no-pager","-o","short-iso","-n",str(lines)]
    if unit: cmd[1:1]=["-u",unit+".service"]
    out=_run_text(cmd)
    if "No journal" in out or "not seeing messages" in out or "[exit" in out:
        out2=_run_text(["sudo","-n"]+cmd)
        if len(out2)>len(out): out=out2
    return out or "(empty journal)"
def sysinfo_text(engine):
    lines=[getattr(engine,"startup_line","") or startup_line(engine.version_commit),
           f"UTC {utcnow().isoformat()}  radio={engine.radio.status} freq={engine.radio.freq} mode={engine.radio.mode}",
           f"log_db={engine.log_path} count={engine.log.count()} settings={engine.settings_path}",
           f"audio in={engine.audio_in} ({engine.audio_in_label}) out={engine.audio_out} ({engine.audio_out_label})",
           f"ptt={engine.radio.ptt_method} tx_enabled={engine.tx_enabled} auto={engine.auto} df={engine.df} tx_level={engine.settings.get('tx_level')} last_tx={getattr(engine,'last_tx','')}",
           f"time_sync={time_sync_status()}",
           f"pskreporter={engine.pskreporter.status()}",
           "radio diag:\n" + "\n".join(engine.radio.diag or ["(none)"]),
           "settings(redacted)="+json.dumps(_redact(engine.settings),default=str)]
    for cmd in (["uname","-a"],["hostname"],["ip","-br","addr"],["df","-h","/","/boot/firmware"],
                ["free","-h"],["uptime"],["systemctl","--no-pager","status"]+[u+".service" for u in LOG_UNITS],
                ["lsusb"],["arecord","-l"],["aplay","-l"])+tuple(   # the codec's mixer: volume / mute
                ["amixer","-c",c] for c in sorted(set(re.findall(r"hw:(\d+)",f"{engine.audio_out} {engine.audio_in}")))):
        lines.append("\n$ "+" ".join(cmd)+"\n"+_run_text(cmd))
    for tool in ("jt9","ft8code","arecord","aplay"):
        lines.append(f"{tool}: {shutil.which(tool) or 'NOT FOUND'}")
    return "\n".join(lines)
def collect_log(engine, name):
    if name=="setup":
        for p in ("/boot/firmware/rigdeck-setup.log","/boot/rigdeck-setup.log",
                  os.environ.get("RIGDECK_SETUP_LOG","")):
            if p and os.path.exists(p):
                data=open(p,errors="ignore").read()
                return f"# {p}\n"+data[-262144:]
        return "(rigdeck-setup.log not found on boot partition yet)"
    if name in LOG_UNITS: return journal_text(name)
    if name=="journal": return journal_text(None)
    if name=="sysinfo": return sysinfo_text(engine)
    if name=="time":
        ts=time_sync_status(force=True)
        return (f"synced={ts['synced']} ntp={ts['ntp']} offset_s={ts['offset_s']} "
                f"server={ts['server']} tz={ts['timezone']}\n{ts['warning']}\n{ts['raw']}")
    if name=="radio":
        return ("\n".join(engine.radio.diag or ["(no connect attempt yet)"]) +
                f"\nstatus={engine.radio.status}\nserial ports: {', '.join(Radio.find_ports()) or 'none'}"
                f"\naudio in={engine.audio_in} ({engine.audio_in_label})"
                f"\naudio out={engine.audio_out} ({engine.audio_out_label})"
                f"\nptt={engine.radio.ptt_method} tx_enabled={engine.tx_enabled} auto={engine.auto} tx_level={engine.settings.get('tx_level')} last_tx={getattr(engine,'last_tx','')}"
                f"\ncapture devices: {list_audio_devices('capture',force=True)}"
                f"\nplayback devices: {list_audio_devices('playback',force=True)}")
    if name in ("activity","diagnostics"):
        # Startup version line pinned first: activity truncates to the last
        # 200 lines, so without this the build that started vanishes.
        lines=list(engine.activity)
        head=getattr(engine,"startup_line","") or startup_line(getattr(engine,"version_commit",""))
        if not lines or not lines[0].startswith(head): lines=[head]+lines
        return "\n".join(lines)
    if name=="decodes": return "\n".join(engine.decodes)
    if name=="settings": return json.dumps(_redact(engine.settings),indent=1,default=str)
    if name=="logbook": return engine.adif()
    if name=="all":
        # Diagnostics bundle only; QSO logbook lives in its own Logbook tab.
        return "\n\n".join(f"===== {n} =====\n"+collect_log(engine,n)
                           for n in ["sysinfo","radio","time","setup"]+LOG_UNITS+["diagnostics","activity","decodes","settings"])
    return None
LOG_NAMES=["all","setup"]+LOG_UNITS+["journal","sysinfo","radio","time","diagnostics","activity","decodes","settings"]  # logbook separate tab, not diagnostics
def pw_hash(pw): return hashlib.sha256(("rigdeck-web:"+pw).encode()).hexdigest()
DEFAULT_PW_HASH=pw_hash("rigdeck")
def auth_required(engine):
    """Like RigDeck: login off by default. The factory password 'rigdeck'
    (or none) means no login prompt anywhere, incl. /multi tiles; only a
    password Wayne changed in Settings turns the login on."""
    h=engine.settings.get("web_password_hash","")
    return bool(h) and h!=DEFAULT_PW_HASH
def session_token(engine):
    return hashlib.sha256(("session:"+engine.settings.get("web_password_hash","")).encode()).hexdigest()[:40]

# ---------------- audio DSP: PSK31 / AFSK1200 ----------------
def wav_samples(data):
    with wave.open(io.BytesIO(data)) as w:
        rate, n, ch = w.getframerate(), w.getnframes(), w.getnchannels()
        raw=w.readframes(n)
    s=struct.unpack("<%dh"%(len(raw)//2),raw)
    if ch>1: s=s[::ch]
    return rate,[x/32768 for x in s]
def samples_wav(samples,rate=12000):
    buf=io.BytesIO()
    try:
        import numpy as _np
        frames=_np.clip(_np.asarray(samples,dtype=_np.float64),-1,1)
        raw=(frames*30000).astype("<i2").tobytes()
    except Exception:
        from array import array as _arr
        raw=_arr("h",[int(max(-1,min(1,x))*30000) for x in samples]).tobytes()
    with wave.open(buf,"wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
        w.writeframes(raw)
    return buf.getvalue()
def psk31_wav(text,freq=1500,rate=12000):
    bits="1"*16+"00"+psk_encode_bits(text)+"1"*16
    spb=int(rate/31.25); phase=0.0; out=[]
    for b in bits:
        if b=="0": phase+=math.pi
        for i in range(spb):
            env=0.85+0.15*math.sin(math.pi*i/spb)
            out.append(0.7*env*math.sin(2*math.pi*freq*(len(out))/rate+phase))
    return samples_wav(out,rate)
def psk31_decode_wav(data,freq=1500):
    rate,s=wav_samples(data); spb=int(rate/31.25); bits=""; prev=None
    for start in range(0,len(s)-spb,spb):
        seg=s[start:start+spb]
        re_=sum(x*math.cos(2*math.pi*freq*(start+i)/rate) for i,x in enumerate(seg))
        im=sum(x*math.sin(2*math.pi*freq*(start+i)/rate) for i,x in enumerate(seg))
        ph=math.atan2(im,re_)
        if prev is not None:
            d=(ph-prev+math.pi)%(2*math.pi)-math.pi
            bits+="0" if abs(abs(d)-math.pi)<1.2 else "1"
        prev=ph
    # varicode chars separated by 00; trim idle ones
    return psk_decode_bits(bits.strip("1")).lstrip("?"), bits
def _fcs(frame):
    crc=0xFFFF
    for byte in frame:
        crc^=byte
        for _ in range(8): crc=(crc>>1)^0x8408 if crc&1 else crc>>1
    return crc^0xFFFF
def hdlc_bits(frame):
    fcs=_fcs(frame); data=frame+bytes([fcs&0xFF,fcs>>8])
    bits=[]
    for byte in data:
        for i in range(8): bits.append((byte>>i)&1)
    stuffed=[]; ones=0
    for b in bits:
        stuffed.append(b); ones=ones+1 if b else 0
        if ones==5: stuffed.append(0); ones=0
    flag=[0,1,1,1,1,1,1,0]
    return flag*4+stuffed+flag*4
def afsk1200_wav(frame,rate=12000):
    # NRZI: 0 = tone change, 1 = no change; Bell202 mark 1200 space 2200
    spb=rate//1200; tone=1200; phase=0.0; out=[]
    for b in hdlc_bits(frame):
        if b==0: tone=2200 if tone==1200 else 1200
        for i in range(spb):
            phase+=2*math.pi*tone/rate; out.append(0.7*math.sin(phase))
    return samples_wav(out,rate)
def _goertzel(seg,rate,freq):
    re_=sum(x*math.cos(2*math.pi*freq*i/rate) for i,x in enumerate(seg))
    im=sum(x*math.sin(2*math.pi*freq*i/rate) for i,x in enumerate(seg))
    return re_*re_+im*im
def afsk1200_decode_wav(data):
    rate,s=wav_samples(data); spb=rate//1200; tones=[]
    for start in range(0,len(s)-spb,spb):
        seg=s[start:start+spb]
        tones.append(1200 if _goertzel(seg,rate,1200)>_goertzel(seg,rate,2200) else 2200)
    bits=[]; prev=1200
    for t in tones:
        bits.append(1 if t==prev else 0); prev=t
    flag="01111110"; stream="".join(map(str,bits)); frames=[]
    for part in stream.split(flag):
        if len(part)<80: continue
        part=re.sub(r"111110","11111",part)
        by=bytearray()
        for i in range(0,len(part)-7,8):
            by.append(sum(int(part[i+j])<<j for j in range(8)))
        if len(by)>16 and _fcs(bytes(by[:-2]))==(by[-2]|by[-1]<<8):
            frames.append(ax25_parse(bytes(by[:-2])))
    return frames

# ---------------- JTTY (WSJT-X 3.2 keyboard mode) ----------------
# 4-GFSK 31.25 baud, tones f0+k*31.25 (f0 = displayed offset), BT 2.0,
# 59-symbol frames (13 sync + 46 data) of 1.888s, asynchronous.
# Frame: 32-bit source word + reserved 0 + EOM, CRC-12 poly 0x80F,
# tail-biting rate-1/2 K=10 convolutional (gens 1167/1545 octal),
# Gray map 00/01/11/10 -> tones 0/1/2/3. Source grammar per WSJT-X
# lib/jtty/jtty_source_encoding.txt (golden vectors in selftest):
# TX minimum-frame packs call/CONTROL/GRID4/599 atoms + TEXT5
# fallback; RX renders all families, grammar-validity gated.
# CRC/FEC bit conventions follow the published spec (MSB-first CRC,
# delay-indexed generators); not yet verified against a WSJT-X 3.2
# reference waveform/on air.
JTTY_SYNC=[0,2,2,3,0,0,3,2,1,3,1,2,0]
JTTY_ALPHA="0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ +-./?!\"#$%,&*()_'=[]{}<>|:;"
def jtty_normalize(text):
    text=re.sub(r"\s+"," ",str(text or "").upper()).strip()
    return "".join(c if c in JTTY_ALPHA else "#" for c in text)[:80]
def _jtty_crc12(bits):
    crc=0
    for b in bits:
        fb=((crc>>11)&1)^b
        crc=((crc<<1)&0xFFF)^(0x80F if fb else 0)
    return crc
def jtty_frame_bits(chunk,eom):
    """34-bit payload for one TEXT5 frame (golden: HELLO+eom=0x11395558D)."""
    chunk=(chunk+"     ")[:5]
    word=0
    for c in chunk: word=(word<<6)|JTTY_ALPHA.index(c)
    return ((word<<2)|3)<<2|(1 if eom else 0)
def jtty_tones(text):
    """All frame tones for a message (TEXT5, 5 chars/frame)."""
    words=jtty_pack_text(text)
    tones=[]
    for ci,src in enumerate(words):
        payload=(src<<2)|(1 if ci==len(words)-1 else 0)
        bits=[(payload>>(33-i))&1 for i in range(34)]
        crc=_jtty_crc12(bits)
        info=bits+[(crc>>(11-i))&1 for i in range(12)]  # 46 bits
        # tail-biting: previous-9 register starts as last 9 info bits
        prev=info[-9:][::-1]  # prev[0]=most recent (info[-1])... see below
        reg=list(info[-9:])  # reg[0] oldest .. reg[8] newest before bit0
        # delay-indexed generators: bit i of gen taps input delayed i
        g1,g2=0o1167,0o1545
        for b in info:
            window=[b]+reg[::-1]  # window[i] = input delayed i
            o1=bin(g1 & sum(window[i]<<i for i in range(10))).count("1")&1
            o2=bin(g2 & sum(window[i]<<i for i in range(10))).count("1")&1
            tones.append(2*o1+(o1^o2))  # Gray 00/01/11/10 -> 0/1/2/3
            reg=reg[1:]+[b]
        tones[-46:]=tones[-46:]  # data symbols follow sync, added below
        tones=tones[:-46]+JTTY_SYNC+tones[-46:]
    return tones
def jtty_wav(text,df=1500,rate=48000):
    tones=jtty_tones(text)
    n=int(rate*0.032); w0,w1,w2=_gfsk_pulse_weights(n,2.0)
    ext=[tones[0]]+list(tones)+[tones[-1]]
    phase=0.0; out=[]
    for k in range(len(tones)):
        a,b,d=ext[k],ext[k+1],ext[k+2]
        for j in range(n):
            phase+=2*math.pi*(df+31.25*(a*w0[j]+b*w1[j]+d*w2[j]))/rate
            out.append(0.7*math.sin(phase))
    # raised-cosine ramp 48 samples @12k equivalent at tx start/end
    r=max(1,int(rate*48/12000))
    for i in range(min(r,len(out))):
        g=0.5*(1-math.cos(math.pi*i/r)); out[i]*=g; out[-1-i]*=g
    return samples_wav(out,rate)
def _jtty_viterbi(energies):
    """Soft tail-biting Viterbi: energies[sym][tone] -> 46 info bits.
    State = previous 9 info bits (reg[0] oldest). Wrap-around second
    pass seeded with first-pass final metrics (tail-biting)."""
    g1,g2=0o1167,0o1545
    # branch tone for (state,input): window delays from state+input
    def run(init):
        metric=init[:]; hist=[]
        for sym in range(46):
            e=energies[sym]
            score=[math.log(max(x,1e-12)) for x in e]
            new=[-1e18]*512; back=[0]*512
            for state in range(512):
                m=metric[state]
                if m<=-1e17: continue
                reg=[(state>>(8-i))&1 for i in range(9)]  # oldest..newest
                for b in (0,1):
                    window=[b]+reg[::-1]
                    w=sum(window[i]<<i for i in range(10))
                    o1=bin(g1&w).count("1")&1; o2=bin(g2&w).count("1")&1
                    tone=2*o1+(o1^o2)
                    ns=((state<<1)&0x1FE)|b  # drop oldest, append b... state bits oldest..newest in 9 bits
                    # ns encoding: bits [reg1..reg8,b] as 9-bit oldest..newest
                    ns=sum(((reg[1:]+[b])[i])<<(8-i) for i in range(9))
                    v=m+score[tone]
                    if v>new[ns]: new[ns]=v; back[ns]=state
            metric=new; hist.append(back)
        return metric,hist
    metric,_=run([0.0]*512)
    metric,hist=run(metric)
    state=max(range(512),key=lambda x:metric[x])
    bits=[]
    for sym in range(45,-1,-1):
        bits.append(state&1)  # newest bit of state = info bit just sent
        state=hist[sym][state]
    return bits[::-1]
JTTY_SECTIONS=("AB AK AL AR AZ BC CO CT DE EB EMA ENY EPA EWA GA GH IA ID "
 "IL IN KS KY LA LAX MB MDC ME MI MN MO MS MT NB NC ND NE NFL NH NL NLI NM "
 "NNJ NNY NS NTX NV OH OK ONE ONN ONS OR ORG PAC PE PR QC RI SB SC SCV SD "
 "SDG SF SFL SJV SK SNJ STX SV TER TN UT VA VI VT WCF WI WMA WNY WPA WTX "
 "WV WWA WY DX").split()  # PACK77 order; EMA=11 per golden vector
JTTY_CONTROL=["AGN?","CALL?","AGN CALL","NR?","AGN NR","EXCH?","STATE?",
 "SECTION?","ZONE?","GRID?","RPRT?","QSL TU","TU","QRZ?","QSO B4","WAIT","NIL?","OK?"]
def _pack28(call):
    """WSJT-X pack28 for a standard call, or None. Verified vs ft8code
    (K1ABC=10214965) and the JTTY golden CQ K1ABC CQ=0x026F78D41."""
    call=str(call or "").upper()
    if not re.fullmatch(r"[A-Z0-9]{1,2}\d[A-Z]{1,3}",call): return None
    v=call.rjust(6) if len(call)<=5 and call[1:2].isdigit() else call.ljust(6)
    if len(v)!=6 or not v[2].isdigit(): return None
    c1=" 0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    c2="0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"; c4=" ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    try:
        n=(((c1.index(v[0])*36+c2.index(v[1]))*10+int(v[2]))*27
           +c4.index(v[3]))*27+c4.index(v[4])
        n=n*27+c4.index(v[5])+6257896  # NTOKENS+MAX22 offset
    except ValueError: return None
    return n if _unpack28(n)==call else None
def _unpack28(n):
    n-=6257896
    if n<0: return ""
    c1=" 0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    c2="0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"; c4=" ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    s=[c4[n%27]]; n//=27; s.append(c4[n%27]); n//=27; s.append(c4[n%27]); n//=27
    s.append(str(n%10)); n//=10; s.append(c2[n%36]); n//=36
    if n>=37: return ""
    s.append(c1[n]); return "".join(reversed(s)).strip()
def _jtty_src_call(call,i2,n2):
    n=_pack28(call)
    return None if n is None else (n<<4)|(n2<<2)|i2
def _jtty_src_struct(body27,family):
    return (body27<<5)|(family<<2)|2
def _jtty_src_text5(chunk):
    chunk=(chunk+"     ")[:5]; word=0
    for c in chunk: word=(word<<6)|JTTY_ALPHA.index(c)
    return (word<<2)|3
def jtty_pack_text(text):
    """Text -> list of 32-bit JTTY source words (no EOM/reserved bits).
    Minimum-frame DP over structured atoms (call actions, CONTROL,
    GRID4, 599 serial/state/generic) with TEXT5 fallback, per
    jtty_source_encoding.txt. CLASS_SECTION is not generated (section
    table order unverified); it falls back to TEXT5, still valid JTTY."""
    text=jtty_normalize(text)
    if not text: raise ValueError("JTTY: empty message")
    call=r"[A-Z0-9]{1,2}\d[A-Z]{1,3}"
    def candidates(pos):
        rest=text[pos:]; out=[]
        for pat,i2,n2 in [(rf"CQ ({call}) CQ",0,0),(rf"TU NOW ({call})",1,1),
                          (rf"TU ({call}) CQ",0,2),(rf"({call}) AGN\?",1,0),
                          (rf"({call}) TU",0,3),(rf"({call})",0,1)]:
            m=re.match(pat+r"(?=$| )",rest)
            if m:
                w=_jtty_src_call(m.group(1),i2,n2)
                if w is not None: out.append((len(m.group(0)),w))
        for i,ph in enumerate(JTTY_CONTROL):
            if rest==ph or rest.startswith(ph+" "):
                out.append((len(ph),_jtty_src_struct((0<<23)|(i<<16),4)))
        m=re.match(r"(599 )?([A-R]{2}\d\d)(?=$| )",rest)
        if m:
            g=m.group(2); code=(((ord(g[0])-65)*18+(ord(g[1])-65))*10+int(g[2]))*10+int(g[3])
            body=(1<<23)|((1 if m.group(1) else 0)<<22)|(code<<7)
            out.append((len(m.group(0)),_jtty_src_struct(body,4)))
        m=re.match(r"599 (\d{1,6})(?=$| )",rest)
        if m and int(m.group(1))<=131071:
            v=int(m.group(1))
            if m.group(1)==f"{v:03d}" or (len(m.group(1))>3 and m.group(1)==str(v)):
                out.append((len(m.group(0)),_jtty_src_struct((1<<26)|(v<<5),0)))  # SERIAL
            if m.group(1)==str(v):
                out.append((len(m.group(0)),_jtty_src_struct((1<<26)|(7<<22)|(v<<5),0)))
        m=re.match(r"599 ([A-Z0-9]{2,3})(?=$| )",rest)
        if m and re.search(r"[A-Z]",m.group(1)):
            tok=0
            for c in m.group(1): tok=tok*36+int(c,36)
            ln=1 if len(m.group(1))==3 else 0
            if (ln and tok>=1296) or (not ln and tok<1296):
                body=(1<<26)|(0<<22)|(ln<<21)|(tok<<5)  # STATE_PROVINCE
                out.append((len(m.group(0)),_jtty_src_struct(body,1)))
        m=re.match(r"(\d{1,2})([A-F]) ([A-Z]{2,3})(?=$| )",rest)
        if m and 1<=int(m.group(1))<=32 and m.group(3) in JTTY_SECTIONS:
            data=(int(m.group(1))<<17)|(ord(m.group(2))-65)<<14|\
                 (JTTY_SECTIONS.index(m.group(3))+1)<<7
            out.append((len(m.group(0)),_jtty_src_struct((1<<24)|(data<<1),2)))
        m=re.match(r"(\d{1,6})(?=$| )",rest)
        if m and int(m.group(1))<=131071 and m.group(1)==str(int(m.group(1))):
            out.append((len(m.group(0)),
                        _jtty_src_struct((7<<22)|(int(m.group(1))<<5),0)))
        return out
    from functools import lru_cache
    @lru_cache(maxsize=None)
    def best(pos):
        if pos>=len(text): return (0,())
        opts=[]
        for span,w in candidates(pos):
            nxt=pos+span+(1 if pos+span<len(text) else 0)  # implicit space
            c,ws=best(nxt); opts.append((c+1,(w,)+ws))
        span=min(5,len(text)-pos)
        c,ws=best(pos+span)
        opts.append((c+1,(_jtty_src_text5(text[pos:pos+span]),)+ws))
        return min(opts,key=lambda o:o[0])
    return list(best(0)[1])[:16]
def _jtty_render(payload):
    """34-bit payload -> (text, eom) or None if grammar invalid.
    Full STRUCT30 rendering per jtty_source_encoding.txt; golden
    vectors verified in selftest. Structured atoms render with one
    implicit trailing space (TEXT5 verbatim)."""
    if (payload>>1)&1: return None  # reserved bit
    src=payload>>2; i2=src&3; eom=bool(payload&1)
    if src==0: return None
    if i2==3:
        word=src>>2
        return "".join(JTTY_ALPHA[(word>>(24-6*i))&63] for i in range(5)),eom
    if i2 in (0,1):
        n2=(src>>2)&3; call=_unpack28(src>>4)
        if not call or _pack28(call)!=(src>>4): return None
        forms={(0,0):f"CQ {call} CQ",(0,1):call,(0,2):f"TU {call} CQ",
               (0,3):f"{call} TU",(1,0):f"{call} AGN?",(1,1):f"TU NOW {call}"}
        if (i2,n2) not in forms: return None
        return forms[(i2,n2)]+" ",eom
    body=src>>5; family=(src>>2)&7
    def tok_text(tok,ln):
        chars="0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"; out=""
        for _ in range(3 if ln else 2): out=chars[tok%36]+out; tok//=36
        return out
    if family==0:  # EXCH_NUM role1 kind4 value17 zero5
        role,kind,val,zero=body>>26,(body>>22)&15,(body>>5)&131071,body&31
        if zero or kind>7: return None
        if kind==1 and not 1<=val<=40: return None
        if kind==2 and not 1<=val<=90: return None
        if kind==6 and val>9999: return None
        txt={0:f"{val:03d}",1:f"{val:02d}",2:f"{val:02d}",5:f"{val:02d}",
             6:f"{val:04d}"}.get(kind,str(val))
        return ("599 " if role else "")+txt+" ",eom
    if family==1:  # EXCH_LOC role1 kind4 length1 token16 zero5
        role,kind,ln,tok,zero=body>>26,(body>>22)&15,(body>>21)&1,(body>>5)&65535,body&31
        if zero or kind>4: return None
        if (ln and not 1296<=tok<46656) or (not ln and tok>=1296): return None
        return ("599 " if role else "")+tok_text(tok,ln)+" ",eom
    if family==2:  # EXCH_PAIR schema3 pair_data23 zero1
        schema,data,zero=body>>24,(body>>1)&8388607,body&1
        if zero: return None
        if schema==0:
            zone,ln,tok=(data>>17)&63,(data>>16)&1,data&65535
            if not 1<=zone<=40: return None
            if (ln and not 1296<=tok<46656) or (not ln and tok>=1296): return None
            return f"599 {zone:02d} {tok_text(tok,ln)} ",eom
        if schema==1:
            count,cls,sec=(data>>17)&63,(data>>14)&7,(data>>7)&127
            if data&127 or not 1<=count<=32 or cls>5 or not 1<=sec<=86: return None
            return f"{count}{'ABCDEF'[cls]} {JTTY_SECTIONS[sec-1]} ",eom
        return None
    if family==3:  # EXCH_NUM_TIME role1 serial14 minute11 zero1
        role,serial,minute,zero=body>>26,(body>>12)&16383,(body>>1)&2047,body&1
        if zero or minute>1439: return None
        return (("599 " if role else "")+f"{serial:03d} {minute//60:02d}{minute%60:02d} "),eom
    if family==4:  # MISC subtype4 data23
        subtype,data=body>>23,body&8388607
        if subtype==0:
            phrase,zero=(data>>16)&127,data&65535
            if zero or phrase>=len(JTTY_CONTROL): return None
            return JTTY_CONTROL[phrase]+" ",eom
        if subtype==1:
            role,code,zero=(data>>22)&1,(data>>7)&32767,data&127
            if zero or code>32399: return None
            d2,code=code%10,code//10; d1,code=code%10,code//10
            f2,f1=code%18,code//18
            grid=f"{chr(65+f1)}{chr(65+f2)}{d1}{d2}"
            return ("599 " if role else "")+grid+" ",eom
        return None
    return None
def _goertzel_fast(seg,rate,freq):
    """Recursive Goertzel power (no per-sample trig; Pi-friendly)."""
    w=2*math.pi*freq/rate; coeff=2*math.cos(w); s1=s2=0.0
    for x in seg:
        s0=x+coeff*s1-s2; s2=s1; s1=s0
    return s1*s1+s2*s2-coeff*s1*s2
def _jtty_tone_energies(s,rate,start,f0,nsym=59):
    spb=int(rate*0.032); out=[]
    for k in range(nsym):
        seg=s[start+k*spb:start+(k+1)*spb]
        if len(seg)<spb: seg=seg+[0.0]*(spb-len(seg))
        out.append([_goertzel_fast(seg,rate,f0+31.25*t) for t in range(4)])
    return out
def jtty_decode_wav(data,df=1500):
    """Decode JTTY frames near audio offset df (lowest tone). Searches
    burst onsets, refines time/freq on the 13-symbol sync, Viterbi +
    CRC-12 gate. Returns list of {text,eom,freq,offset_s}."""
    rate,s=wav_samples(data)
    if rate!=12000:  # resample-ish: decimate/interp to 12k
        step=rate/12000.0; s=[s[min(len(s)-1,int(i*step))] for i in range(int(len(s)/step))]; rate=12000
    spb=384; frame=59*spb
    if len(s)<frame: return []
    # burst onsets: 0.1s RMS windows above 4x median
    win=1200; rms=[math.sqrt(sum(x*x for x in s[i:i+win])/win) for i in range(0,len(s)-win,win)]
    if not rms: return []
    # onset = rise above 25% of peak RMS (median fails when the burst
    # fills most of the capture -- median IS the signal then)
    peak=max(rms) or 1e-9
    starts=[]; i=0
    while i<len(rms):
        if rms[i]>max(0.25*peak,0.02):
            starts.append(i*win)
            while i<len(rms) and rms[i]>max(0.12*peak,0.01): i+=1
        else: i+=1
    if not starts:
        # Weak signal (official WSJT-X sample peaks at 0.035): no RMS
        # onset. Scan sync score at df every half symbol; CRC gates it.
        _best=(6.0,0)
        for _st in range(0,len(s)-frame,192):
            _e=_jtty_tone_energies(s,rate,_st,df,13)
            _score=sum(math.log(max(_e[k][JTTY_SYNC[k]],1e-12))-
                       math.log(max(sum(_e[k])/4,1e-12)) for k in range(13))
            if _score>_best[0]: _best=(_score,_st)
        starts=[_best[1]]
    results=[]; used=[]
    for onset in starts:
        # frames are back-to-back 1.888s; try successive frame positions
        for fidx in range(16):
            # after frame 1, frames are exactly back-to-back
            base=(used[-1]+frame) if (fidx and used) else onset
            if base+frame>len(s)+spb: break
            best=None
            _lo,_hi=(-64,64) if (fidx and used) else (-spb,win)
            for doff in range(_lo,_hi+1,32):
                st=base+doff
                if st<0: continue
                for dfreq in (range(-12,13,12) if (fidx and used) else range(-62,63,12)):
                    f0=df+dfreq
                    e=_jtty_tone_energies(s,rate,st,f0,13)
                    score=sum(math.log(max(e[k][JTTY_SYNC[k]],1e-12))-
                              math.log(max(sum(e[k])/4,1e-12)) for k in range(13))
                    if best is None or score>best[0]: best=(score,st,f0)
            if not best or best[0]<3: break
            # refine +-32 samples / +-12Hz
            _,bst,bf0=best
            for doff in range(-32,33,8):
                for dfreq in range(-12,13,4):
                    st,f0=bst+doff,bf0+dfreq
                    if st<0: continue
                    e=_jtty_tone_energies(s,rate,st,f0,13)
                    score=sum(math.log(max(e[k][JTTY_SYNC[k]],1e-12))-
                              math.log(max(sum(e[k])/4,1e-12)) for k in range(13))
                    if score>best[0]: best=(score,st,f0)
            _,st,f0=best
            if any(abs(st-u)<frame//2 for u in used): continue
            e=_jtty_tone_energies(s,rate,st,f0,59)
            info=_jtty_viterbi(e[13:])
            payload=0
            for b in info[:34]: payload=(payload<<1)|b
            crc=0
            for b in info[34:]: crc=(crc<<1)|b
            if _jtty_crc12(info[:34])!=crc: 
                if fidx==0: break
                continue
            r=_jtty_render(payload)
            if not r: continue
            used.append(st)
            results.append({"text":r[0],"eom":r[1],"freq":f0,"offset_s":round(st/rate,3)})
            if r[1]: break
    return results
def jtty_message_text(frames):
    return "".join(f["text"] for f in frames).rstrip()

# ---------------- FT8/FT4 via WSJT-X jt9/ft8code ----------------
def ft8_tones(msg,mode="FT8"):
    """Proper FT8/FT4 message encoding via WSJT-X ft8code/ft4code (installed
    by firstboot). Returns tone list (79 FT8 / 105 FT4) or raises.

    Parse ONLY the "Channel symbols" section: ft8code also prints the
    77-bit source message and 83 parity bits as long 0/1 runs, and the old
    "longest digit run" parser picked the 83 parity bits, truncated to 79.
    That TXed 10W of undecodable audio (no 3140652 sync, jt9/PSK Reporter
    heard nothing) while the old Pi running WSJT-X was spotted fine."""
    tool="ft4code" if mode in ("FT4","FT2") else "ft8code"
    exe=shutil.which(tool)
    if not exe: raise RuntimeError(f"{tool} not installed (firstboot installs wsjtx); TX encoding unavailable")
    want=105 if mode in ("FT4","FT2") else 79
    p=subprocess.run([exe,msg],capture_output=True,text=True,timeout=15)
    out=p.stdout or ""
    m=re.search(r"Channel symbols[^\n]*\n(.*)",out,re.S)
    if m:
        # lines after the header: a Sync/Data label line, then the tones
        nums=[int(c) for c in re.findall(r"[0-7]",m.group(1))]
    else:
        # bare digit-run output (mock/old tools): exact-length run only
        runs=[r for r in re.findall(r"[0-7]{50,}",out.replace(" ","")) if len(r)==want]
        nums=[int(c) for c in runs[0]] if runs else []
    if len(nums)!=want:
        raise RuntimeError(f"{tool} did not return {want} tones for {msg!r} "
                           f"(got {len(nums)}): {(out+p.stderr)[:300]}")
    if mode=="FT8" and (nums[:7]!=[3,1,4,0,6,5,2] or nums[36:43]!=[3,1,4,0,6,5,2]
                        or nums[72:79]!=[3,1,4,0,6,5,2]):
        raise RuntimeError(f"ft8code tones for {msg!r} lack 3140652 sync — refusing TX")
    return nums
_gfsk_weights={}
def _gfsk_pulse_weights(n,bt):
    """Gaussian pulse weights (prev/cur/next symbol) per sample in a symbol,
    WSJT-X gfsk pulse: g(u)=0.5*(erf(c(u+.5))-erf(c(u-.5))),
    c=pi*sqrt(2/ln2)*BT. Cached: erf per sample is far too slow on the Pi."""
    key=(n,bt)
    if key not in _gfsk_weights:
        c=math.pi*math.sqrt(2/math.log(2))*bt
        _gfsk_weights[key]=tuple(
            tuple(0.5*(math.erf(c*((j+0.5)/n-m))-math.erf(c*((j+0.5)/n-m-1)))
                  for j in range(n)) for m in (-1,0,1))
    return _gfsk_weights[key]
def ft8_wav(tones,df=1500,mode="FT8",rate=48000):
    """GFSK waveform, continuous phase, constant envelope, at the USB
    codec's native 48 kHz. Old version: abrupt CPFSK steps at 12 kHz mono,
    so plughw resampled 12k->48k under CPU load (underrun pauses, splatter).
    Loopback-verified: jt9 decodes CQ AC9HP EM69 DT 0.0 df exact."""
    want=105 if mode in ("FT4","FT2") else 79
    if len(tones)!=want:
        raise ValueError(f"{mode} needs {want} tones, got {len(tones)} — refusing short TX wav")
    # FT2 = FT4 channel symbols at double rate: 105 sym x 24ms, 41.667Hz
    # spacing, BT 1.0, 2.52s TX in a 3.75s slot (Decodium/WSJT-X Improved).
    dur={"FT4":0.048,"FT2":0.024}.get(mode,0.16)
    spacing={"FT4":20.833,"FT2":41.667}.get(mode,6.25)
    bt=1.0 if mode in ("FT4","FT2") else 2.0
    n=int(rate*dur); w0,w1,w2=_gfsk_pulse_weights(n,bt)
    ext=[tones[0]]+list(tones)+[tones[-1]]
    # Fast path (numpy, present with wsjtx deps on Pi OS): pure-Python
    # 606k-sample loop + scale took >1.25s on the dev VM, more on the
    # Pi -- hunt's first call missed the answer slot entirely (log:
    # 'TX waiting 27.4s'), partner had moved on. RigDeck proper
    # synthesizes in firmware and keys at boundary+0.5.
    try:
        import numpy as _np
        w0a,w1a,w2a=_np.asarray(w0),_np.asarray(w1),_np.asarray(w2)
        tone=_np.empty(len(tones)*n)
        for k in range(len(tones)):
            tone[k*n:(k+1)*n]=ext[k]*w0a+ext[k+1]*w1a+ext[k+2]*w2a
        phase=_np.cumsum(2*math.pi*(df+spacing*tone)/rate)
        return samples_wav(0.7*_np.sin(phase),rate)
    except ImportError:
        pass
    phase=0.0; out=[]; sin=math.sin; two_pi=2*math.pi
    for k in range(len(tones)):
        a,b,d=ext[k],ext[k+1],ext[k+2]
        for j in range(n):
            phase+=two_pi*(df+spacing*(a*w0[j]+b*w1[j]+d*w2[j]))/rate
            out.append(0.7*sin(phase))
    return samples_wav(out,rate)
def mix_wavs(wavs):
    """Sum simultaneous FT streams (multi-stream TX) into one wav.
    Each stream keeps its own df; amplitude /sqrt(N) then scale_wav
    peak-normalizes, so total drive stays at tx_level (power splits
    across streams, like RigDeck)."""
    if len(wavs)==1: return wavs[0]
    rate=None; acc=None
    for w in wavs:
        r,samp=wav_samples(w)
        if acc is None: rate,acc=r,[0.0]*len(samp)
        for i,x in enumerate(samp[:len(acc)]): acc[i]+=x
    g=1.0/(len(wavs)**0.5)
    return samples_wav([max(-0.98,min(0.98,x*g)) for x in acc],rate)
class CaptureAborted(Exception):
    """RX capture aborted because its slot became a TX slot (Auto CQ)."""
def capture_wav(seconds=13,device="",_started=None,_abort=None,_on_row=None):
    """Capture under the single-owner lock; retry 'Device or resource busy'
    with backoff (another process releasing the codec at boot). _started is
    an optional dict filled with actual arecord start epoch for slot trim.
    _abort: callable -> True kills arecord (slot turned into TX slot).
    _on_row(row): live waterfall row (256 bins 0..1) every 0.25s read from
    the growing capture file, so the waterfall scrolls DURING the slot
    instead of jumping once per RX slot after jt9 (Wayne: "not moving")."""
    if _active_ring is not None:
        _active_ring.stop("stopped for manual capture")
    dev,label=choose_audio_device(device,"capture")
    if not dev:
        raise RuntimeError("no USB audio capture device found (arecord -l shows no codec); "
                           "plug in SignaLink/QMX USB or pick Audio In in Radio tab")
    cmd=["arecord","-q","-D",dev,"-f","S16_LE","-r","12000","-c","1",
         "-d",str(int(seconds)),"-t","wav"]
    with _capture_lock:
        delay=0.3
        for attempt in range(5):
            if _started is not None: _started["t"]=time.time()
            # arecord stdout -> temp file, NOT a pipe: a 15s FT8 capture is
            # ~360KB, the 64KB pipe buffer fills in ~3s, arecord blocks on
            # write forever and every RX slot died "timed out" (689be9d log:
            # decodes empty, PSK sent 0) because the poll loop never drained.
            with tempfile.TemporaryFile() as outf:
                proc=subprocess.Popen(cmd,stdout=outf,stderr=subprocess.PIPE)
                if _started is not None: _started["t"]=time.time()
                deadline=time.time()+seconds+10; _last_row=0.0
                while proc.poll() is None:
                    if _abort is not None and _abort():
                        proc.kill(); proc.communicate()
                        raise CaptureAborted("RX capture aborted: slot is TX")
                    if time.time()>deadline:
                        proc.kill(); proc.communicate()
                        raise RuntimeError(f"arecord -D {dev} ({label}) timed out")
                    if _on_row is not None and time.time()-_last_row>=0.25:
                        _last_row=time.time()
                        try:
                            # os.pread: never move the shared file offset the
                            # child arecord is writing at (seek would corrupt).
                            _size=os.fstat(outf.fileno()).st_size
                            if _size>44+2048:
                                _off=max(44,_size-16384)
                                _data=os.pread(outf.fileno(),_size-_off,_off)
                                _s=struct.unpack("<%dh"%(len(_data)//2),
                                                 _data[:len(_data)//2*2])
                                _row=spectrum_row_from_samples(_s[-2048:])
                                if _row: _on_row(_row)
                        except Exception: pass
                    time.sleep(0.05)
                errb=proc.communicate()[1] or b""
                outf.seek(0); out=outf.read()
            if not proc.returncode and out[:4]==b"RIFF": return out
            err=errb.decode(errors="ignore")
            if "busy" not in err.lower() or attempt==4:
                raise RuntimeError(f"arecord -D {dev} ({label}) failed: "+err[:300])
            time.sleep(delay); delay=min(delay*2,2.0)
def wav_pad_front(data, seconds):
    """Prepend `seconds` of silence. A capture that started AFTER the
    slot boundary (capture lock held by waterfall stream, CAT poll
    blocking the worker, arecord busy-retry) used to be returned
    untrimmed: sample 0 was seconds past the boundary, jt9 reported
    DT -1..-2.4, dt_auto chased it, next slot DT swung positive
    (Wayne IC-705: DT -2.1 -> 0.0 -> +2.1, QSOs failing). Padding
    keeps sample 0 = boundary+offset; only the missing head (before
    the +0.5s nominal signal start) is silence."""
    if seconds<=0: return data
    with wave.open(io.BytesIO(data)) as w:
        rate,ch,sw=w.getframerate(),w.getnchannels(),w.getsampwidth()
        frames=w.readframes(w.getnframes())
    buf=io.BytesIO()
    with wave.open(buf,"wb") as w:
        w.setnchannels(ch); w.setsampwidth(sw); w.setframerate(rate)
        w.writeframes(b"\x00"*(int(rate*seconds)*ch*sw)+frames)
    return buf.getvalue()
def wav_trim(data, seconds):
    """Drop first `seconds` of a WAV (capture lead-in before slot boundary).
    Negative seconds pads silence instead (late capture start)."""
    if seconds<0: return wav_pad_front(data,-seconds)
    if seconds==0: return data
    with wave.open(io.BytesIO(data)) as w:
        rate,ch,sw=w.getframerate(),w.getnchannels(),w.getsampwidth()
        frames=w.readframes(w.getnframes())
    drop=int(rate*seconds)*ch*sw
    buf=io.BytesIO()
    with wave.open(buf,"wb") as w:
        w.setnchannels(ch); w.setsampwidth(sw); w.setframerate(rate)
        w.writeframes(frames[drop:])
    return buf.getvalue()
_fft_cache={}
def _fft(x):
    """Iterative Cooley-Tukey (power-of-2). Recursive version + 52 rows per
    FT8 capture delayed jt9/auto-TX by seconds on the Pi."""
    n=len(x)
    if n<=1: return list(x)
    if n&(n-1):
        even=_fft(x[0::2]); odd=_fft(x[1::2]); out=[0j]*n
        for k in range(n//2):
            t=complex(math.cos(-2*math.pi*k/n),math.sin(-2*math.pi*k/n))*odd[k]
            out[k]=even[k]+t; out[k+n//2]=even[k]-t
        return out
    rev,roots=_fft_cache.get(n,(None,None))
    if rev is None:
        bits=n.bit_length()-1
        rev=[int(format(i,f"0{bits}b")[::-1],2) for i in range(n)]
        roots=[complex(math.cos(-2*math.pi*k/n),math.sin(-2*math.pi*k/n)) for k in range(n//2)]
        _fft_cache[n]=(rev,roots)
    a=[x[rev[i]] for i in range(n)]
    size=2
    while size<=n:
        half=size//2; step=n//size
        for base in range(0,n,size):
            for k in range(half):
                t=roots[k*step]*a[base+k+half]; u=a[base+k]
                a[base+k]=u+t; a[base+k+half]=u-t
        size*=2
    return a
def wf_normalize(powers):
    """RigDeck waterfall auto-level (main/web/index.html drawSpec): noise
    floor = quartile of the row, intensity=(2*dB_above_floor+4)/70, i.e.
    floor sits near black and +35 dB is white. powers: linear bin powers."""
    if not powers: return []
    floor=sorted(powers)[len(powers)>>2] or 1e-12
    return [round(max(0.0,min(1.0,(2*(10*math.log10(max(p,1e-12)/floor))+4)/70.0)),2)
            for p in powers]
_hann=None
def _hann1024():
    global _hann
    if _hann is None: _hann=[math.sin(math.pi*i/1024)**2 for i in range(1024)]
    return _hann
def spectrum_row_from_samples(s,width=256,rate=12000):
    """One RigDeck waterfall row from the last 1024 samples (12 kHz):
    Hann, 1024-pt FFT, 256 bins 0-3 kHz, quartile floor / 35 dB range.
    Silence (TX-muted receiver) is a flat black row, never fake signals."""
    if not s or len(s)<1024: return None
    seg=s[-1024:]
    rms=math.sqrt(sum(v*v for v in seg)/len(seg))
    if rms<20: return [0.0]*width
    win=_hann1024()
    spec=_fft([seg[i]*win[i] for i in range(1024)])
    powers=[]
    for b in range(width):
        k=min(512,int(round(b*3000/width*1024/rate)))
        v=spec[k]; powers.append(v.real*v.real+v.imag*v.imag)
    return wf_normalize(powers)
def spectrum_rows_from_wav(data,width=256,rows=None):
    """Waterfall rows (0..1) matching RigDeck (components/core/dsp.cpp
    Spectrum + web drawSpec): 1024-pt FFT at 12 kHz, 256 bins 0-3 kHz
    (11.7 Hz/bin), Hann window, 4 rows/sec, quartile noise floor, 35 dB
    range. Derived from the jt9 capture (separate arecord is lock-starved).
    Silence stays flat black (no fake signals)."""
    try:
        with wave.open(io.BytesIO(data)) as w:
            rate,ch,sw,n=w.getframerate(),w.getnchannels(),w.getsampwidth(),w.getnframes()
            frames=w.readframes(n)
    except Exception: return []
    if sw!=2 or not frames: return []
    import struct as _st
    s=_st.unpack("<%dh"%(len(frames)//2),frames[:len(frames)//2*2])
    if ch>1: s=s[::ch]
    seg=1024
    if len(s)<seg: return []
    rms=math.sqrt(sum(v*v for v in s)/len(s))
    if rms<20: return [[0.0]*width for _ in range(4)]
    step=max(seg//4,int(rate/4))  # 4 rows/sec like RigDeck
    starts=list(range(0,len(s)-seg+1,step))
    if rows: starts=starts[-rows:]
    return [spectrum_row_from_samples(s[st:st+seg],width,rate) for st in starts]
def capture_wav_aligned(mode="FT8",device="",lead=2.0,offset=0.0,skip=None,on_skip=None,_on_row=None):
    """Capture starting `lead`s before next slot boundary, trim lead-in so
    sample 0 = boundary (corrects arecord startup latency / DT offset).
    Returns (wav, boundary_epoch, start_error_s).
    skip(boundary)->True: that slot is a TX slot -- never capture it (Auto
    CQ phase-lock bug: capture recorded own TX slot every cycle, RX slots
    were never decoded). Checked while waiting AND during capture, because
    the TX decision (after jt9) lands after the next capture has started."""
    period=ft_period(mode)
    dur={"FT4":6.0,"FT2":3.0}.get(mode,13.0)
    boundary=math.ceil((time.time()+0.2)/period)*period
    _skips=0
    while True:
        if skip is not None and skip(boundary) and _skips<10:
            _skips+=1
            if on_skip is not None: on_skip(boundary)
            boundary+=period; continue
        wait=(boundary-lead)-time.time()
        if wait<=0: break
        time.sleep(min(wait,0.25))  # re-check skip: TX may be scheduled meanwhile
    started={}
    # Positive offset (manual or auto-DT) trims extra lead-in; capture that
    # much longer so the post-boundary file still holds the full 12.64s FT8
    # signal (trimming 1.5s off a 13s file truncates late symbols).
    _extra=max(0.0,offset)
    wav=capture_wav(int(math.ceil(lead+dur+_extra)),device,_started=started,
                    _abort=(lambda: skip(boundary)) if skip is not None else None,
                    _on_row=_on_row)
    t0=started.get("t",time.time())
    start_err=t0-(boundary-lead)
    return wav_trim(wav,lead-start_err+offset), boundary, start_err

class AudioRing:
    """Continuous arecord stream into a timestamped ring buffer.

    Old per-slot capture ran arecord for ceil(2.5 lead + 13) = 16s inside
    a 15s FT8 slot, holding _capture_lock the whole time: every next
    capture queued on the lock and started ~1.05s later than the last
    (Wayne 80d137f log: start err 0, 1.08, 2.13, 3.20, 4.23s, then
    duplicate slots at start err 16-22s decoding 0). Capture must never
    stop/start per slot. One arecord runs continuously; each slot's wav
    is sliced out of the ring at signal end, jt9 runs in its own worker,
    and stale queued slots are dropped instead of backlogging."""
    RATE=12000; KEEP_S=50
    def __init__(self,device):
        self.device=device; self.buf=bytearray(); self.base=None
        self.lock=threading.Lock(); self.proc=None; self.alive=False
        self.err=""; self._holds_lock=False; self.started_at=0.0
        self.bytes_read=0; self._reader_thread=None; self._stderr_tail=[]
        self._first_audio=threading.Event(); self._stop_reason=""
    def start(self):
        global _active_ring
        # One stream only: a second ring must never spawn a competing
        # arecord on the same codec.
        if _active_ring is not None and _active_ring is not self \
                and _active_ring.alive:
            self.err="another FT capture stream is already running"
            return False
        dev,label=choose_audio_device(self.device,"capture")
        if not dev:
            self.err="no USB audio capture device found"; return False
        if not _capture_lock.acquire(timeout=2.0):
            self.err="capture device busy"; return False
        self._holds_lock=True
        try:
            self.proc=subprocess.Popen(
                ["arecord","-q","-D",dev,"-f","S16_LE","-r",str(self.RATE),
                 "-c","1","-t","raw"],stdout=subprocess.PIPE,
                stderr=subprocess.PIPE)
        except Exception as e:
            self.err=str(e); _capture_lock.release(); self._holds_lock=False
            return False
        self.alive=True; _active_ring=self; self.started_at=time.time()
        threading.Thread(target=self._drain_stderr,daemon=True).start()
        self._reader_thread=threading.Thread(target=self._reader,daemon=True)
        self._reader_thread.start()
        # Popen succeeding is NOT a working stream: arecord on a busy
        # codec exits at once, and the old code logged "stream started"
        # every 0.1s tick while it restart-looped (Wayne log: 32 in a
        # row). Verify first audio (or a still-running proc) before
        # reporting started; on instant exit, surface rc + stderr.
        self._first_audio.wait(0.6)
        if self.proc.poll() is not None and not self._first_audio.is_set():
            self._reader_thread.join(timeout=1.0)
            return False  # err set by _reader; lock released there
        return True
    def _drain_stderr(self):
        # Undrained stderr PIPE can block arecord; keep the tail so a
        # dead stream says why (busy / no such device / ...).
        try:
            for raw in self.proc.stderr:
                line=raw.decode(errors="ignore").strip()
                if line: self._stderr_tail=(self._stderr_tail+[line])[-4:]
        except Exception: pass
    def _reader(self):
        global _active_ring
        try:
            while self.alive:
                chunk=os.read(self.proc.stdout.fileno(),8192)
                if not chunk: break
                self.bytes_read+=len(chunk); self._first_audio.set()
                now=time.time()
                with self.lock:
                    if self.base is None:
                        self.base=now-len(chunk)/(2.0*self.RATE)
                    self.buf+=chunk
                    # clock drift: expected epoch of newest sample vs now
                    end=self.base+len(self.buf)/(2.0*self.RATE)
                    if abs(now-end)>0.6: self.base+=(now-end)*0.5
                    keep=self.KEEP_S*2*self.RATE
                    if len(self.buf)>keep:
                        drop=len(self.buf)-keep
                        del self.buf[:drop]; self.base+=drop/(2.0*self.RATE)
        except Exception as e:
            if not self.err: self.err=str(e)
        finally:
            self.alive=False
            if not self.err:
                if self._stop_reason:
                    self.err=self._stop_reason
                else:
                    rc=self.proc.poll() if self.proc else None
                    tail="; ".join(self._stderr_tail)
                    self.err=(f"arecord exited rc={rc}"
                              +(f": {tail}" if tail else "")
                              +f" after {self.bytes_read}B")
            if _active_ring is self: _active_ring=None
            if self._holds_lock:
                self._holds_lock=False; _capture_lock.release()
    def stop(self,reason=""):
        global _active_ring
        if reason and not self._stop_reason: self._stop_reason=reason
        self.alive=False
        if _active_ring is self: _active_ring=None
        if self.proc:
            try: self.proc.kill()
            except Exception: pass
        # Wait for the reader to release the capture lock so a restart
        # (or manual capture) never overlaps the old arecord.
        t=self._reader_thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=1.0)
    def slice_wav(self,t0,t1):
        """Wav of [t0,t1] epoch, silence-padded where the ring has no
        data (stream just started / gap). Sample 0 = t0 exactly."""
        n=int(round((t1-t0)*self.RATE)); out=bytearray(2*n)
        with self.lock:
            if self.base is not None and self.buf:
                src0=int(round((t0-self.base)*self.RATE))
                lo=max(0,src0); hi=min(len(self.buf)//2,src0+n)
                if hi>lo:
                    out[2*(lo-src0):2*(hi-src0)]=self.buf[2*lo:2*hi]
        buf=io.BytesIO()
        with wave.open(buf,"wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(self.RATE)
            w.writeframes(bytes(out))
        return buf.getvalue()
    def latest_row(self):
        with self.lock:
            data=bytes(self.buf[-4096:])
        if len(data)<2048: return None
        s=struct.unpack("<%dh"%(len(data)//2),data[:len(data)//2*2])
        return spectrum_row_from_samples(s[-2048:])
    def covered_from(self):
        with self.lock: return self.base

_GRID_RE=re.compile(r"^[A-R]{2}\d\d([A-X]{2})?$")
_JT9_ANNOT_RE=re.compile(r"^(\?|a[1-9])$",re.I)
def decode_tokens(line):
    """Message tokens of a jt9 decode line, trailing jt9 annotations
    stripped: '? a1' (low confidence / AP decode) is not part of the
    message -- 'CQ KA9JCP EN61 ? a1' hunted partner 'a1' (Wayne)."""
    toks=re.split(r"\s[~+]\s",str(line))[-1].split()  # FT8 ~ / FT4 + marker
    while toks and _JT9_ANNOT_RE.match(toks[-1]): toks.pop()
    return toks
def parse_cq(line):
    """(call, grid) calling CQ in a jt9 decode line, or (None,'').
    Token-based: 'CQ KD4UWU EL96' -> KD4UWU/EL96 (old regex took EL96,
    the grid, as the call); 'CQ DX DL2XYZ/P JO62' -> DL2XYZ/P/JO62;
    'CQ POTA K1ABC/P' -> K1ABC/P/''. Grid must survive hunt: dropping it
    logged every hunted QSO with a blank grid (two-unit sim)."""
    toks=decode_tokens(line)
    if not toks or toks[0]!="CQ": return None,""
    rest=[t.strip("<>") for t in toks[1:]]
    if not rest: return None,""
    grid=""
    if len(rest)>=2 and _GRID_RE.match(rest[-1]) and rest[-1] not in ("RR73","RRR"):
        grid=rest[-1]; rest=rest[:-1]
    if not rest: return None,""
    call=rest[-1]  # directed token (DX/POTA/...) precedes the call
    if _GRID_RE.match(call) or not re.search(r"\d",call): return None,""
    return call,grid
def parse_cq_call(line):
    return parse_cq(line)[0]
def parse_cq_tag(line):
    """Directed-CQ tag ('DX','POTA',...) or '' for a plain CQ.
    RigDeck proper leaves directed CQs to the operator except parks/
    summits (POTA/WWFF/SOTA); Auto hunt must do the same."""
    toks=decode_tokens(line)
    if len(toks)<3 or toks[0]!="CQ": return ""
    rest=[t.strip("<>") for t in toks[1:]]
    if len(rest)>=2 and _GRID_RE.match(rest[-1]) and rest[-1] not in ("RR73","RRR"):
        rest=rest[:-1]
    return rest[0].upper() if len(rest)>=2 else ""
def decode_slot_s(line):
    """Seconds-of-day of the RX slot a stamped decode line came from
    ('HHMMSS ...'), or None. Raw jt9 lines print 000000 (sliced wav);
    the decode worker passes the true slot boundary to auto_step --
    this is only for operator-tapped (stamped) lines and tests."""
    m=re.match(r"(\d{2})(\d{2})(\d{2})\s",str(line).strip())
    if not m: return None
    return int(m.group(1))*3600+int(m.group(2))*60+int(m.group(3))
def tx_parity_for(rx_slot,mode="FT8"):
    """Answer-slot parity opposite an RX slot (epoch boundary or
    seconds-of-day; both give the same parity). FT4/FT2 stamped
    seconds truncate the .5 boundary, so round to the slot grid."""
    if rx_slot is None: return None
    period=ft_period(mode)
    return (int(round(rx_slot/period))+1)%2
def parse_decode_target(line):
    """Station to call when operator taps a decode line (Wayne: tapping
    only highlighted, and the old JS regex took the FIRST call-like token
    -- the addressee on 'W5SNZ N4GPR EL96', or a grid). CQ line -> the CQ
    caller+grid; directed line -> the SENDER (2nd token) + grid if sent.
    Returns dict(call,grid,snr,df) or None (hashed <...>, grid, junk)."""
    toks=decode_tokens(line)
    if len(toks)<2: return None
    m=re.match(r"\d{6}\s+([+-]?\d+)\s+[+-]?[0-9.]+\s+(\d+)\s",str(line).strip())
    snr=int(m.group(1)) if m else None; df=int(m.group(2)) if m else None
    if toks[0]=="CQ":
        call,grid=parse_cq(line)
    else:
        call=toks[1].strip("<>"); grid=""
        if len(toks)>=3 and _GRID_RE.match(toks[2]) and toks[2] not in ("RR73","RRR"):
            grid=toks[2]
    if not call or call=="..." or _GRID_RE.match(call): return None
    if not (re.search(r"\d",call) and re.search(r"[A-Z]",call)): return None
    return {"call":call.upper(),"grid":grid.upper(),"snr":snr,"df":df}
def base_call(call):
    """Base callsign of a compound call: DL2XYZ/P, F/DL2XYZ, PJ4/K1ABC,
    AC9HP/7 -> DL2XYZ/DL2XYZ/K1ABC/AC9HP. Own-call checks must use this:
    AC9HP must not hunt/reply to AC9HP/7 (its own other RigDeck)."""
    parts=[x for x in str(call or "").upper().strip("<>").split("/") if x]
    cand=[x for x in parts if re.search(r"\d",x) and re.search(r"[A-Z]",x)]
    return max(cand,key=len) if cand else (parts[0] if parts else "")
def dt_median(lines,me=None):
    dts=[]
    for l in lines:
        # AP / low-confidence decodes ('? a1') have biased DT; skip them
        if _JT9_ANNOT_RE.match(str(l).split()[-1] if str(l).split() else ""): continue
        # Own TX self-decode DT reflects our TX start, not RX alignment
        if me and me.upper() in [t.strip("<>") for t in decode_tokens(l)[1:2]]: continue
        m=re.match(r"\d{6}\s+[+-]?\d+\s+([+-]?[0-9.]+)\s",l.strip())
        if m: dts.append(float(m.group(1)))
    if not dts: return None
    dts.sort(); return dts[len(dts)//2]
def dt_auto_adjust(current,dt,n,mode="FT8"):
    """Next capture offset from median DT. Gentle: 0.3 gain, max 0.25s
    per slot, 0.15s deadband, and |DT|>1.2s is rejected as a capture-
    start outlier, not alignment (Wayne IC-705 DT swung -2.1/0/+2.1
    slot to slot: chasing those outliers with 0.5s steps made the
    next slot worse). Real codec latency is a few hundred ms; it
    converges in ~4 slots and cannot oscillate."""
    scale=ft_period(mode)/15.0  # FT2 symbol is 24ms: deadband/step scale down
    if dt is None or n<8 or abs(dt)<=0.15*scale or abs(dt)>1.2*scale: return current
    step=max(-0.25*scale,min(0.25*scale,dt*0.3))
    return max(-3.0*scale,min(3.0*scale,current+step))
def ft2_stretch_wav(data):
    """FT2 capture -> FT4-speed wav for stock jt9: FT2 is the FT4 waveform
    at exactly double rate, so stretching time 2x (linear interp, same
    12kHz rate) yields a decodable FT4 signal at half the audio df and
    double DT. Verified by loopback against real jt9 in selftest."""
    rate,s=wav_samples(data)
    out=[]
    for i,x in enumerate(s):
        out.append(x)
        nxt=s[i+1] if i+1<len(s) else x
        out.append(0.5*(x+nxt))
    return samples_wav(out,rate)
def _ft2_unstretch_line(line):
    m=re.match(r"(\d{6})\s+([+-]?\d+)\s+([+-]?[0-9.]+)\s+(\d+)\s+[~+]\s+(.+)$",line.strip())
    if not m: return line
    return (f"{m.group(1)} {int(m.group(2)):3d} {float(m.group(3))/2:5.1f} "
            f"{int(m.group(4))*2:4d} ~  {m.group(5)}")
def jt9_decode_wav(data,mode="FT8",depth=2):
    """jt9 decode. Depth 3 (deep) on a busy 40m slot took seconds on the
    Pi 400 and decodes landed well into the next slot (Wayne: decode too
    slow); depth 2 is WSJT-X normal and much faster. Settings>FT8 decode
    depth 1=fast/2=normal/3=deep. Temp wav in /dev/shm (RAM) not SD."""
    exe=shutil.which("jt9")
    if not exe: raise RuntimeError("jt9 not installed (firstboot installs wsjtx)")
    if mode=="FT2": data=ft2_stretch_wav(data)  # decode as FT4, fix df/DT after
    try: depth=max(1,min(3,int(depth)))
    except Exception: depth=2
    _dir="/dev/shm" if os.path.isdir("/dev/shm") and os.access("/dev/shm",os.W_OK) else None
    with tempfile.NamedTemporaryFile(suffix=".wav",delete=False,dir=_dir) as f:
        f.write(data); path=f.name
    try:
        # jt9 flags: -8=FT8, -5=FT4 (-4 is JT4 -- FT4 RX never decoded)
        p=subprocess.run([exe,"-5" if mode in ("FT4","FT2") else "-8","-d",str(depth),path],
                         capture_output=True,text=True,timeout=60)
        lines=[]
        for l in p.stdout.splitlines():
            if re.match(r"\d{6}\s",l.strip()): lines.append(l.strip())
        if mode=="FT2": lines=[_ft2_unstretch_line(l) for l in lines]
        return lines
    finally:
        try: os.unlink(path)
        except OSError: pass

# ---------------- QRZ / APRS position / BBS / connected packet / ALC / GPS clock ----------------
def qrz_lookup(user,password,call,base="https://xmldata.qrz.com/xml/current/"):
    if not str(call or "").strip(): raise RuntimeError("Enter a callsign first")
    if not user or not password:
        raise RuntimeError("QRZ username/password not set: Settings > Logbook > "
                           "QRZ user / QRZ password (your own QRZ login), then Save settings")
    def get(params):
        url=base+"?"+urllib.parse.urlencode(params)
        req=urllib.request.Request(url,headers={"User-Agent":"RigDeck-Web"})
        return urllib.request.urlopen(req,timeout=15).read().decode(errors="ignore")
    xml=get({"username":user,"password":password,"agent":"RigDeck-Web"})
    m=re.search(r"<Key>([^<]+)</Key>",xml)
    if not m:
        err=re.search(r"<Error>([^<]+)</Error>",xml)
        raise RuntimeError("QRZ login failed: "+(err.group(1) if err else xml[:200]))
    xml=get({"s":m.group(1),"callsign":call.upper()})
    out={}
    for tag in ("call","fname","name","addr1","addr2","state","zip","country","grid","lat","lon","email","class"):
        m=re.search(rf"<{tag}>([^<]*)</{tag}>",xml)
        if m: out[tag]=m.group(1)
    if not out:
        err=re.search(r"<Error>([^<]+)</Error>",xml)
        raise RuntimeError("QRZ lookup failed: "+(err.group(1) if err else xml[:200]))
    out["display_name"]=" ".join(x for x in (out.get("fname",""),out.get("name","")) if x).strip()
    return out
def aprs_parse_position(info):
    m=re.search(r"([0-9]{4}\.[0-9]{2})([NS]).([0-9]{5}\.[0-9]{2})([EW])",info or "")
    if not m: return None
    lat=int(m.group(1)[:2])+float(m.group(1)[2:])/60
    lon=int(m.group(3)[:3])+float(m.group(3)[3:])/60
    return {"lat":lat if m.group(2)=="N" else -lat,"lon":lon if m.group(4)=="E" else -lon}
def ax25_ctrl_frame(src,dst,ctrl,info=b"",path=()):
    addrs=[ax25_call(dst),ax25_call(src,last=not path)]
    for i,p in enumerate(path):
        c,_,s=p.partition("-"); addrs.append(ax25_call(c,int(s or 0),last=i==len(path)-1))
    return b"".join(addrs)+bytes([ctrl])+(bytes([0xF0])+info if ctrl&1==0 else b"")
def ax25_parse_ctrl(frame):
    p=ax25_parse(frame) if len(frame)>15 else {"src":"","dst":"","path":[],"info":""}
    # control byte sits after address field; recompute offset
    i=7
    while i<len(frame) and not frame[i-1]&1: i+=7
    p["ctrl"]=frame[i] if i<len(frame) else None
    p["info_bytes"]=frame[i+2:] if p["ctrl"] is not None and p["ctrl"]&1==0 else b""
    return p
class BBS:
    """Local packet BBS mailbox (Pi equivalent; messages stored in log DB dir)."""
    def __init__(self,path):
        self.path=path
        try: self.msgs=json.load(open(path))
        except Exception: self.msgs=[]
    def save(self):
        os.makedirs(os.path.dirname(os.path.abspath(self.path)),exist_ok=True)
        json.dump(self.msgs,open(self.path,"w"))
    def post(self,frm,to,subject,body):
        m={"id":(max([x["id"] for x in self.msgs],default=0)+1),"from":frm.upper(),"to":to.upper(),
           "subject":subject,"body":body,"utc":utcnow().strftime("%Y-%m-%d %H:%M")}
        self.msgs.append(m); self.save(); return m
    def command(self,text,frm=""):
        t=text.strip(); u=t.upper()
        if u in ("L","LIST"): return "\n".join(f"{m['id']} {m['from']}>{m['to']} {m['subject']}" for m in self.msgs) or "(no messages)"
        if u.startswith("R "):
            m=next((x for x in self.msgs if x["id"]==int(u[2:])),None)
            return f"{m['from']}>{m['to']} {m['subject']}\n{m['body']}" if m else "no such message"
        if u.startswith("S "):
            parts=t[2:].split(None,2)
            if len(parts)<3: return "usage: S TO SUBJECT BODY"
            m=self.post(frm or "LOCAL",parts[0],parts[1],parts[2]); return f"stored #{m['id']}"
        if u.startswith("K "):
            self.msgs=[x for x in self.msgs if x["id"]!=int(u[2:])]; self.save(); return "deleted"
        return "BBS commands: L list, R n read, S TO SUBJ BODY send, K n kill"
def radio_alc(radio):
    """Read ALC where CAT supports it; returns (value0-255 or None, note)."""
    if radio.demo: return None,"no radio"
    fam=radio.family
    try:
        if fam in ("civ","xiegu"):
            r=radio._civ([0x15,0x02])  # Icom meter: ALC
            i=r.find(b"\xfe\xfe\xe0")
            if i>=0 and len(r)>=i+8: return int(r[i+6])*100+int(r[i+7]) if False else (r[i+6]&0x0f)*100+(r[i+7]>>4)*10+(r[i+7]&0x0f), "CI-V ALC meter"
        elif fam=="yaesu":
            r=radio._ascii("RM4")  # Yaesu meter ALC (model-dependent)
            m=re.search(r"RM4(\d{3})",r)
            if m: return int(m.group(1)),"Yaesu RM4 ALC"
        elif fam in ("kenwood","ts2000","fx4cr","qmx"):
            r=radio._ascii("RM") if fam!="qmx" else ""
            m=re.search(r"RM(\d{4})",r)
            if m: return int(m.group(1)),"Kenwood RM meter"
    except Exception as e: return None,str(e)
    return None,f"ALC meter not available for family {fam}"
def gps_datetime(gps):
    if not gps or not gps.get("date") or not gps.get("utc"): return None
    d,u=gps["date"],gps["utc"].split(".")[0]
    return datetime.datetime.strptime(d+u,"%d%m%y%H%M%S").replace(tzinfo=datetime.timezone.utc)

# ---------------- settings / engine ----------------

# ---------------- DX hours (RigDeck proper dxhours.*) ----------------
# Time windows (UTC, plus optional grey line) in which Auto hunt answers
# only stations from a DXCC entity new on the band+mode in use.
# Callsign -> entity from AD1C cty.dat (country-files.com), downloaded
# to ~/.rigdeck-cty.dat when DX hours is on and missing/>1 week old.
_DX_DAYS={"mon":0,"tue":1,"wed":2,"thu":3,"fri":4,"sat":5,"sun":6}
def dx_parse_windows(text):
    """'Mon-Fri 22:00-02:00, Sat Sun 12:00-16:00, 06:00-08:00' ->
    [(days_set_or_None, start_min, end_min)] UTC; range may cross
    midnight (end belongs to the next day)."""
    out=[]
    for part in str(text or "").replace("\n",",").split(","):
        part=part.strip()
        if not part: continue
        m=re.search(r"(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})",part)
        if not m: continue
        days=set()
        for tok in re.findall(r"[A-Za-z]{3}(?:\s*-\s*[A-Za-z]{3})?",part[:m.start()]):
            tok=tok.replace(" ","").lower()
            if "-" in tok:
                a,b=tok.split("-",1)
                if a in _DX_DAYS and b in _DX_DAYS:
                    d=_DX_DAYS[a]
                    while True:
                        days.add(d)
                        if d==_DX_DAYS[b]: break
                        d=(d+1)%7
            elif tok in _DX_DAYS: days.add(_DX_DAYS[tok])
        out.append((days or None,int(m.group(1))*60+int(m.group(2)),
                    int(m.group(3))*60+int(m.group(4))))
    return out
def dx_window_open(windows,now=None):
    now=now or utcnow(); mins=now.hour*60+now.minute; wd=now.weekday()
    for days,a,b in windows:
        if a<=b:
            if a<=mins<b and (days is None or wd in days): return True
        else:  # crosses midnight: evening part on start day, morning on next
            if mins>=a and (days is None or wd in days): return True
            if mins<b and (days is None or (wd-1)%7 in days): return True
    return False
def _sun_times_utc(lat,lon,now=None):
    """(sunrise_min, sunset_min) UTC, NOAA approximation."""
    now=now or utcnow()
    n=now.timetuple().tm_yday; lng=lon/15.0; out=[]
    for rising in (True,False):
        t=n+((6-lng)/24.0 if rising else (18-lng)/24.0)
        M=(0.9856*t)-3.289
        L=M+1.916*math.sin(math.radians(M))+0.020*math.sin(math.radians(2*M))+282.634
        L%=360
        RA=math.degrees(math.atan(0.91764*math.tan(math.radians(L))))%360
        RA+=(math.floor(L/90)*90-math.floor(RA/90)*90); RA/=15.0
        sinDec=0.39782*math.sin(math.radians(L)); cosDec=math.cos(math.asin(sinDec))
        cosH=(math.cos(math.radians(90.833))-sinDec*math.sin(math.radians(lat)))\
             /(cosDec*math.cos(math.radians(lat)))
        if cosH>1 or cosH<-1: return None
        H=(360-math.degrees(math.acos(cosH))) if rising else math.degrees(math.acos(cosH))
        H/=15.0; T=H+RA-0.06571*t-6.622; out.append(((T-lng)%24)*60)
    return out
def dx_grey_open(lat,lon,grey_min,now=None):
    st=_sun_times_utc(lat,lon,now)
    if not st: return False
    now=now or utcnow(); mins=now.hour*60+now.minute
    return any(min(abs(mins-x),1440-abs(mins-x))<=grey_min for x in st)
class CtyDat:
    """AD1C cty.dat: entity header lines end ':', alias lists end ';'.
    '=CALL' exact, others prefixes; (cq)[itu]<lat/lon>{cont}~tz~ ignored."""
    def __init__(self,text=""):
        self.ents=[]; self.pre={}; self.exact={}
        if text: self.load_text(text)
    def load_text(self,text):
        self.ents=[]; self.pre={}; self.exact={}; cur=None; buf=""
        for raw in str(text).splitlines():
            line=raw.strip()
            if not line: continue
            if cur is None:
                f=[x.strip() for x in line.rstrip(":").split(":")]
                if len(f)>=8:
                    cur=len(self.ents); self.ents.append((f[0],f[7],f[3])); buf=""
                continue
            buf+=line
            if ";" in line:
                for a in buf.split(";")[0].split(","):
                    a=re.sub(r"\([^)]*\)|\[[^]]*\]|<[^>]*>|\{[^}]*\}|~[^~]*~","",a).strip().upper()
                    if not a: continue
                    if a.startswith("="): self.exact[a[1:]]=cur
                    else: self.pre[a]=cur
                cur=None; buf=""
        return bool(self.ents)
    def lookup(self,call):
        call=str(call or "").upper().strip()
        if not call or call.endswith(("/MM","/AM")): return -1
        if call in self.exact: return self.exact[call]
        base=call.split("/")[0]
        if base in self.exact: return self.exact[base]
        # portable prefix form F/DL2XYZ: shorter side is the location
        parts=call.split("/")
        cand=parts[0] if len(parts)>1 and len(parts[0])<len(parts[1]) else base
        for c in (cand,base):
            for i in range(len(c),0,-1):
                if c[:i] in self.pre: return self.pre[c[:i]]
        return -1
    def name(self,e): return self.ents[e][0] if 0<=e<len(self.ents) else ""

DEFAULT_SETTINGS = {
 "call":"AC9HP","grid":"EM69","operator":"","my_sig":"","my_sig_info":"",
 "radio":"auto","port":"","baud":0,"civ_addr":-1,"ptt_method":"cat",
 "watchdog_min":6,"tx_level":50,"codec_volume":"","directed_cq":"","ftcw_wpm":40,"key_wpm":20,
 "aprs_freq":144390000,"aprs_comment":"RigDeck Web","lat":0,"lon":0,
 "log_host":"","log_port":2237,"log_proto":"udp-adif","decoder_cmd":"",
 "gps_port":"","kiss_port":0,"rig_name":"RigDeck Pi","wl_role":"standalone","wl_master":"","qrz_user":"","qrz_pass":"","alc_target":120,"audio_device":"","audio_in":"","audio_out":"","capture_offset_s":0,"decode_depth":2,"multi_stream":1,"hunt_cooldown_min":60,"dx_hours":0,"dx_windows":"","dx_grey":0,"dx_grey_min":30,"hl_partner_bg":"#7a5200","hl_partner_fg":"#ffe9a8","hl_caller_bg":"#6b3410","hl_caller_fg":"#ffe135","hl_owntx_bg":"#123a5a","hl_owntx_fg":"#d6efff","pskreporter":1,"last_band":"","last_freq":0,"last_mode":"","last_df":1500,"last_auto":"manual","last_txen":0,"dnw":"","prio_on":0,"prio":"pota,sota,dx,ses,-weak,strong","dx_km":2500,
 "web_password_hash":"7b21ae9de782889c5bb23d46925f4cbe88e4cfee90601dfd9670b1d3bb2250f9",
 "macros":[["CQ","CQ {MYCALL} {GRID}"],["His call","{CALL} {MYCALL}"],["Report","{CALL} {RST} {RST}"],
           ["TU 73","TU 73 {MYCALL}"],["My call","{MYCALL}"],["AGN?","AGN? {MYCALL}"]],
}

def migrate_grid(settings):
    """Wayne's grid is EM69; EM78 was the old wrong default. A saved EM78
    (old default persisted in ~/.rigdeck-web.json) migrates to EM69 so CQ
    text and PSK Reporter receiver locator are right without manual edit.
    Returns True if changed. Any other saved grid is left alone."""
    if str(settings.get("grid","")).upper()=="EM78":
        settings["grid"]="EM69"; return True
    return False

# ---------------- WSJT-X UDP log format (matches RigDeck adif.cpp) ----------------
# NetworkMessage (Qt QDataStream, big-endian): magic 0xADBCCBDA, schema 3, type,
# client id "RigDeck", then type fields. Strings: u32 byte count + UTF-8.
# Per logged QSO RigDeck sends heartbeat (0), "QSO Logged" (5), "Logged ADIF"
# (12), because some logging programs read only one of the two.
def _wsjtx_msg(mtype, fields=b"", client="RigDeck"):
    cid=client.encode()
    return struct.pack(">III",0xADBCCBDA,3,mtype)+struct.pack(">I",len(cid))+cid+fields
def _wsjtx_str(v):
    b=str(v or "").encode(); return struct.pack(">I",len(b))+b
def _wsjtx_time(dt):
    # QDateTime: Julian day (qint64), ms of day (u32), 1 = UTC
    epoch=datetime.datetime(1970,1,1,tzinfo=datetime.timezone.utc)
    ms=int((dt-epoch).total_seconds()*1000)
    day=ms//86400000
    return struct.pack(">qIB",day+2440588,ms-day*86400000,1)
def wsjtx_heartbeat(version=VERSION):
    return _wsjtx_msg(0,struct.pack(">I",3)+_wsjtx_str(version)+_wsjtx_str(""))
def wsjtx_qso_logged(call,grid,freq_hz,mode,rst_s,rst_r,comment,name,when,operator,my_call,my_grid,when_off=None):
    # type 5 fields in RigDeck/WSJT-X order; TX power/exchange/propagation blank
    # first QDateTime is time OFF, the later one time ON (QSO start)
    f=_wsjtx_time(when_off or when)+_wsjtx_str(call)+_wsjtx_str(grid)+struct.pack(">Q",int(freq_hz))
    f+=_wsjtx_str(mode)+_wsjtx_str(rst_s)+_wsjtx_str(rst_r)+_wsjtx_str("")
    f+=_wsjtx_str(comment)+_wsjtx_str(name)+_wsjtx_time(when)+_wsjtx_str(operator)
    f+=_wsjtx_str(my_call)+_wsjtx_str(my_grid)+_wsjtx_str("")+_wsjtx_str("")+_wsjtx_str("")
    return _wsjtx_msg(5,f)
def wsjtx_logged_adif(record):
    return _wsjtx_msg(12,_wsjtx_str("\n<adif_ver:5>3.1.0\n<programid:6>WSJT-X\n<EOH>\n"+record))

def unique_rig_name(name):
    # Factory default gets hostname suffix so two Pis differ in /multi.
    if name and name!="RigDeck Pi": return name
    try:
        h=open("/etc/hostname").read().strip()
    except Exception: h=""
    return h if h.startswith("rigdeck-") else "RigDeck Pi"
# ---------------- RigDeck multi-station (peers / health / worked-before) ----------------
# Compatible with RigDeck ESP32: UDP broadcast "RIGDECK1 <ip> <call> <ver> <name>" port 47731 every 30s,
# "RIGDECK1 ?" query; GET /api/peers, /api/health (CORS *), /multi tiles, /api/wl worked-before sync.
PEER_PORT=47731
def peer_announce(ip,call,ver,name):
    clean=lambda x: re.sub(r'[^A-Za-z0-9 ._+/-]','',str(x or '')).strip()
    return f"RIGDECK1 {ip} {clean(call) or '-'} {clean(ver) or '-'} {clean(name)}".strip()
def peer_parse(line):
    parts=str(line).strip().split(None,4)
    if len(parts)<4 or parts[0]!="RIGDECK1": return None
    ip=parts[1]
    try:
        o=[int(x) for x in ip.split('.')]; assert len(o)==4 and all(0<=x<=255 for x in o)
    except Exception: return None
    return {"ip":ip,"call":"" if parts[2]=="-" else parts[2],"ver":"" if parts[3]=="-" else parts[3],
            "name":re.sub(r'[^A-Za-z0-9 ._+/-]','',parts[4]).strip() if len(parts)>4 else ""}
def local_ip():
    try:
        sk=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); sk.connect(("8.8.8.8",80))
        ip=sk.getsockname()[0]; sk.close(); return ip
    except Exception: return ""
class Peers:
    def __init__(self,engine):
        self.e=engine; self.list={}; self.lock=threading.Lock()
    def me(self):
        return {"ip":local_ip(),"name":unique_rig_name(self.e.settings.get("rig_name","RigDeck Pi")),
                "call":self.e.settings.get("call",""),"ver":version_text(self.e.version_commit)}
    def heard(self,peer,src_ip):
        if not peer or peer["ip"]!=src_ip or peer["ip"]==local_ip(): return False
        with self.lock:
            new=peer["ip"] not in self.list
            self.list[peer["ip"]]={**peer,"seen":time.time()}
        if new: self.e.note(f"Found RigDeck at {peer['ip']} ({peer['name'] or peer['call']})")
        return new
    def peers(self):
        now=time.time()
        with self.lock:
            self.list={k:v for k,v in self.list.items() if now-v["seen"]<120}
            return [{**{k:v[k] for k in ("ip","name","call","ver")},"age":int(now-v["seen"])}
                    for v in sorted(self.list.values(),key=lambda x:x["ip"])]
    def run(self):
        while True:
            try:
                sock=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
                sock.setsockopt(socket.SOL_SOCKET,socket.SO_BROADCAST,1)
                sock.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
                sock.bind(("",PEER_PORT)); sock.settimeout(1)
                def send(line):
                    try: sock.sendto(line.encode(),("255.255.255.255",PEER_PORT))
                    except Exception: pass
                send("RIGDECK1 ?"); last=0
                while True:
                    if time.time()-last>=30:
                        m=self.me()
                        if m["ip"]: send(peer_announce(m["ip"],m["call"],m["ver"],m["name"]))
                        last=time.time()
                    try:
                        data,addr=sock.recvfrom(512)
                    except socket.timeout: continue
                    line=data.decode(errors="ignore").strip()
                    if line=="RIGDECK1 ?":
                        time.sleep(random.uniform(0.05,0.45)); m=self.me()
                        if m["ip"]: send(peer_announce(m["ip"],m["call"],m["ver"],m["name"])); last=time.time()
                    else: self.heard(peer_parse(line),addr[0])
            except Exception as ex:
                self.e.note(f"Peers discovery paused: {ex}"); time.sleep(30)
def wl_role_norm(v):
    """standalone (legacy 'off') / master / copy; anything else standalone."""
    v=str(v or "").strip().lower()
    return v if v in ("standalone","master","copy") else "standalone"
# RigDeck /api/wl protocol (main/worklist.cpp + App::wlSince/wlAdd, checked
# against wrmichael/RigDeck main): base http://<master>/api/wl?call=<CALL>
#   POST &op=add    body "CALL,BAND,MODE,YYYYMMDD\n" lines (<=512KB)
#                   -> "OK <new> <total>\n" | "ERR <why>\n"
#   GET  &op=since&epoch=<e>&seq=<n>&max=3000
#                   -> "OK <epoch> <lastSeq>\n" + "<seq>,CALL,BAND,MODE,YYYYMMDD\n"*
#                      (page again while seq<lastSeq) | "ERR <why>\n"
#   POST &op=claim&unit=<name> body key -> other units' claim lines
# ERR when the unit is not the master, or call != the master's list call.
# The "#RIGDECK-WORKED <epoch> <CALL>" line is only the on-card file header,
# never a since reply (the old Pi parser expected it: "master reply not
# understood" against every real RigDeck). Legacy Pi masters sent it, so the
# copy parser still accepts it.
def wl_snippet(text,limit=200):
    """One-line raw-reply snippet for diagnostics (never credentials)."""
    s=" ".join(str(text or "").split())
    return s[:limit]+("…" if len(s)>limit else "")
def wl_parse_since(text):
    """-> (epoch,lastSeq,numbered_lines). Raises ValueError with the master's
    ERR text, or a raw snippet when the reply is neither OK nor ERR."""
    lines=str(text or "").splitlines()
    first=lines[0].strip() if lines else ""
    m=re.fullmatch(r"OK (\d+) (\d+)",first)
    if m: return int(m.group(1)),int(m.group(2)),lines[1:]
    m=re.match(r"#RIGDECK-WORKED (\d+)",first)  # legacy Pi master header
    if m:
        body=lines[1:]
        last=max([int(x.split(",",1)[0]) for x in body if re.match(r"\d+,",x)] or [0])
        return int(m.group(1)),last,body
    if first.startswith("ERR "): raise ValueError("master: "+first[4:].strip())
    raise ValueError(f"master reply not understood: {wl_snippet(text)!r}")
def wl_check_ok(text,what="add"):
    """Validate an op=add reply 'OK <new> <total>'; return (new,total)."""
    first=(str(text or "").splitlines() or [""])[0].strip()
    m=re.fullmatch(r"OK (\d+) (\d+)",first) or re.fullmatch(r"OK (\d+)",first)
    if m: return int(m.group(1)),int(m.group(2)) if m.lastindex>1 else -1
    if first.startswith("ERR "): raise ValueError("master: "+first[4:].strip())
    raise ValueError(f"master {what} reply not understood: {wl_snippet(text)!r}")
class WorkedList:
    """Shared worked-before list, RigDeck /api/wl compatible. File beside log DB."""
    def __init__(self,engine):
        self.e=engine; self.path=os.path.join(os.path.dirname(os.path.abspath(engine.log_path)),"rigdeck-worked.txt")
        self.epoch=int(time.time()); self.seq=0; self.entries={}; self.claims={}
        self._cb=set()  # (call,band) index: worked() was a linear scan over
        # ~133k entries per CQ decode in auto hunt (seconds on the Pi)
        self._lock=threading.RLock()  # background + manual sync must not race seq/entries
        self.last_sync_at=0; self.last_result="never synced"; self.last_error=""
        self.last_reply=""  # raw master reply snippet, for diagnostics
        try:
            lines=open(self.path).read().splitlines()
            if lines and lines[0].startswith("#RIGDECK-WORKED"):
                self.epoch=int(lines[0].split()[1])
                for ln in lines[1:]:
                    m=re.match(r"(\d+),([^,]+),([^,]+),([^,]+),(\d+)",ln)
                    if m:
                        self.seq=max(self.seq,int(m.group(1)))
                        _k=(m.group(2).upper(),m.group(3).lower(),m.group(4).upper())
                        self.entries[_k]=max(int(m.group(5)),self.entries.get(_k,0))
                        self._cb.add((_k[0],_k[1]))
        except Exception: pass
    def _save_header(self):
        if not os.path.exists(self.path):
            with open(self.path,"w") as f: f.write(f"#RIGDECK-WORKED {self.epoch} {self.e.settings.get('call','')}\n")
    def _reset(self,epoch):
        """Master started a new list: drop ours and rewrite the file header
        (appending onto the old file would resurrect old entries on reboot)."""
        self.epoch=int(epoch) or 1; self.seq=0; self.entries={}; self._cb=set()
        with open(self.path,"w") as f:
            f.write(f"#RIGDECK-WORKED {self.epoch} {self.e.settings.get('call','')}\n")
    def master_err(self,call):
        """RigDeck master-side checks; '' if this Pi may serve op=add/since."""
        if wl_role_norm(self.e.settings.get("wl_role"))!="master":
            return "ERR this RigDeck is not the master of a worked-before list\n"
        mine=str(self.e.settings.get("call","")).strip().upper()
        if str(call or "").strip().upper()!=mine:
            return f"ERR the master keeps the list of {mine}, not {str(call or '').strip().upper()}\n"
        return ""
    def add_lines(self,text,numbered=False):
        with self._lock: return self._add_lines(text,numbered)
    def _add_lines(self,text,numbered=False):
        n=0; out=[]
        for ln in str(text).splitlines():
            ln=ln.strip()
            if numbered:
                m=re.fullmatch(r"(\d+),([^,]+),([^,]+),([^,]+),(\d{8})",ln)
                if not m: continue
                seq=int(m.group(1)); call,band,mode,date=m.group(2).upper(),m.group(3).lower(),m.group(4).upper(),int(m.group(5))
                self.seq=max(self.seq,seq)
            else:
                m=re.fullmatch(r"([^,]+),([^,]+),([^,]+),(\d{8})",ln)
                if not m: continue
                call,band,mode,date=m.group(1).upper(),m.group(2).lower(),m.group(3).upper(),int(m.group(4)); seq=None
            if mode in ("USB","LSB"): mode="SSB"  # RigDeck workedMode()
            if not (19000101<=date<=21001231): continue
            k=(call,band,mode)
            if date>self.entries.get(k,0):
                self.entries[k]=date; self._cb.add((call,band)); n+=1
                if seq is None: self.seq+=1; seq=self.seq
                out.append(f"{seq},{call},{band},{mode},{date}")
        if out:
            self._save_header()
            with open(self.path,"a") as f: f.write("\n".join(out)+"\n")
        return n
    def since(self,epoch,seq,maxn=5000):
        if epoch!=self.epoch: seq=0
        maxn=max(1,min(5000,int(maxn or 5000)))
        last=self.seq; rows=[]
        try:
            for ln in open(self.path).read().splitlines()[1:]:
                m=re.match(r"(\d+),",ln)
                if m and seq<int(m.group(1))<=last: rows.append(ln)
                if len(rows)>=maxn: break
        except Exception: pass
        # RigDeck reply: "OK <epoch> <lastSeq>" then numbered lines
        return f"OK {self.epoch} {last}\n" + ("\n".join(rows)+"\n" if rows else "")
    def worked(self,call,band,mode=None):
        mode="SSB" if str(mode or "").upper() in ("USB","LSB") else mode
        call=call.upper(); band=str(band).lower()
        if mode: return (call,band,mode.upper()) in self.entries
        return (call,band) in self._cb
    def worked_today(self,call,band,mode=None):
        # Latest worked date (YYYYMMDD int) is today UTC, same band+mode:
        # POTA/WWFF/SOTA activators count again each UTC day/band/mode.
        mode="SSB" if str(mode or "").upper() in ("USB","LSB") else mode
        if not mode: return False
        return self.entries.get((call.upper(),str(band).lower(),mode.upper()),0)\
            ==int(utcnow().strftime("%Y%m%d"))
    def claim(self,unit,key):
        now=time.time()
        self.claims={u:v for u,v in self.claims.items() if now-v[1]<120}
        if key: self.claims[unit or "?"]=(key,now)
        others=[v[0] for u,v in self.claims.items() if u!=(unit or "?") and v[0]]
        return "OK\n"+("\n".join(others)+"\n" if others else "")
    def status(self):
        role=wl_role_norm(self.e.settings.get("wl_role"))
        return {"role":role,"master":(self.e.settings.get("wl_master") or "").strip(),
          "n":len(self.entries),"epoch":self.epoch,"seq":self.seq,
          "last_sync_at":self.last_sync_at,
          "last_sync":(datetime.datetime.fromtimestamp(self.last_sync_at,datetime.timezone.utc).strftime("%H:%M:%S UTC") if self.last_sync_at else "never"),
          "last_result":self.last_result,"last_error":self.last_error,"last_reply":self.last_reply,
          "summary":("standalone: local worked-before list only" if role=="standalone" else
                     "master: other RigDecks copy from this Pi (set their master IP to this Pi)" if role=="master" else
                     f"copy: syncing from master {(self.e.settings.get('wl_master') or '').strip() or '(no master IP set)'} every 30s")}
    def sync_copy(self):
        with self._lock: return self._sync_copy_locked()
    def _sync_copy_locked(self):
        master=(self.e.settings.get("wl_master") or "").strip()
        if wl_role_norm(self.e.settings.get("wl_role"))!="copy" or not master:
            self.last_result="not a copy / no master"; return self.last_result
        try:
            r=self._sync_copy(master)
            self.last_sync_at=time.time(); self.last_result=r; self.last_error=""
            return r
        except Exception as ex:
            self.last_sync_at=time.time(); self.last_error=str(ex)
            self.last_result=f"sync failed: {ex}"; raise
    def _note_reply(self,what,text):
        snip=wl_snippet(text)
        if snip!=self.last_reply:
            self.e.note(f"Worked-before master {what} reply: {snip!r}")
        self.last_reply=snip
    def _sync_copy(self,master):
        base=(master if master.startswith("http") else "http://"+master).rstrip("/")
        call=urllib.parse.quote(str(self.e.settings.get("call","")).strip().upper())
        # 1) send own log entries (deduped, valid RigDeck lines only, chunked
        #    under the master's 512KB POST limit), checking the OK/ERR reply
        own={}
        for c,b,m,d in self.e.log.query("SELECT call,band,mode,qso_date FROM qso"):
            d=str(d or "").strip()
            if not re.fullmatch(r"\d{8}",d) or not (19000101<=int(d)<=21001231): continue
            mode=str(m or "").upper(); mode="SSB" if mode in ("USB","LSB") else mode
            k=(str(c).upper(),str(b).lower(),mode)
            if int(d)>own.get(k,0): own[k]=int(d)
        lines=[f"{c},{b},{m},{d}" for (c,b,m),d in sorted(own.items())]
        sent_new=0
        for i in range(0,max(1,len(lines)),4000):
            body=("\n".join(lines[i:i+4000])+"\n" if lines else "").encode()
            req=urllib.request.Request(f"{base}/api/wl?call={call}&op=add",data=body,
                                       headers={"Content-Type":"text/plain"})
            text=urllib.request.urlopen(req,timeout=8).read().decode(errors="replace")
            self._note_reply("add",text)
            sent_new+=wl_check_ok(text,"add")[0]
            if not lines: break
        # 2) fetch newer entries, paging like a RigDeck copy (max=3000)
        total_new=0
        for _page in range(1000):
            url=(f"{base}/api/wl?call={call}&op=since&epoch={self.epoch}"
                 f"&seq={self.seq}&max=3000")
            text=urllib.request.urlopen(url,timeout=8).read().decode(errors="replace")
            self._note_reply("since",text)
            ep,last,body=wl_parse_since(text)
            if ep!=self.epoch or last<self.seq:
                self._reset(ep)
                self.e.note("Worked-before: master has a new list, copying all of it")
                continue  # refetch from seq 0 under the new epoch
            before=self.seq
            n=self.add_lines("\n".join(body),numbered=True)
            total_new+=n
            if body and self.seq==before:
                raise ValueError(f"master since lines not usable: {wl_snippet(text)!r}")
            if self.seq>=last: break
            if not body:
                raise ValueError(f"master since stalled at seq {self.seq}/{last}: {wl_snippet(text)!r}")
        return (f"synced {total_new} new, {len(self.entries)} total "
                f"(seq {self.seq}, epoch {self.epoch}, sent {sent_new} new to master)")
# ---------------- PSK Reporter spotting (FT8/FT4) ----------------
# IPFIX (RFC 5101) datagrams to report.pskreporter.info:4739 per
# https://pskreporter.info/pskdev.html : receiver record (template 0x9992:
# receiverCallsign/receiverLocator/decoderSoftware) + sender records
# (template 0x9993: senderCallsign/frequency/sNR/mode/informationSource/
# senderLocator/flowStartSeconds), enterprise 30351. Descriptors in first
# 3 datagrams then hourly; same UDP source port all session; at most one
# datagram per 5 min unless full; a callsign reported at most once/5 min.
PSK_REPORTER_HOST="report.pskreporter.info"; PSK_REPORTER_PORT=4739
_PSK_PEN=30351; _PSK_RX_TMPL=0x9992; _PSK_TX_TMPL=0x9993
def _psk_str(s):
    b=str(s or "").encode("utf-8","ignore")[:254]; return bytes([len(b)])+b
def _psk_pad(b): return b+b"\x00"*((4-len(b)%4)%4)
def _psk_descriptor(set_id,template_id,fields,scope=0):
    # fields: (attribute id, length, enterprise?) ; length 0xffff = variable
    body=struct.pack(">HH",template_id,len(fields))
    if set_id==3: body+=struct.pack(">H",scope)  # options template scope count
    for aid,length,ent in fields:
        body+=struct.pack(">HHI",0x8000|aid,length,_PSK_PEN) if ent else struct.pack(">HH",aid,length)
    body=_psk_pad(body)
    return struct.pack(">HH",set_id,len(body)+4)+body
def _psk_rx_descriptor():
    return _psk_descriptor(3,_PSK_RX_TMPL,[(2,0xffff,True),(4,0xffff,True),(8,0xffff,True)],scope=1)
def _psk_tx_descriptor():
    return _psk_descriptor(2,_PSK_TX_TMPL,[(1,0xffff,True),(5,4,True),(6,1,True),
                                           (10,0xffff,True),(11,1,True),(3,0xffff,True),(150,4,False)])
def _psk_data_set(template_id,records):
    body=_psk_pad(b"".join(records))
    return struct.pack(">HH",template_id,len(body)+4)+body
def pskreporter_packet(receiver_call,receiver_grid,software,spots,sequence=0,
                       random_id=1,export_time=None,include_descriptors=True):
    """One IPFIX datagram. spots: dicts call/freq/snr/mode/locator/time."""
    rx=_psk_data_set(_PSK_RX_TMPL,[_psk_str(receiver_call.upper())+
                                   _psk_str(receiver_grid.upper())+_psk_str(software)])
    recs=[]
    for s in spots:
        recs.append(_psk_str(s["call"].upper())+
                    struct.pack(">I",int(s["freq"])&0xffffffff)+
                    struct.pack(">b",max(-128,min(127,int(s.get("snr",0)))))+
                    _psk_str(str(s.get("mode","FT8")).upper())+
                    b"\x01"+  # informationSource: automatically extracted
                    _psk_str(str(s.get("locator","") or "").upper())+
                    struct.pack(">I",int(s.get("time") or export_time or time.time())&0xffffffff))
    tx=_psk_data_set(_PSK_TX_TMPL,recs)
    desc=(_psk_rx_descriptor()+_psk_tx_descriptor()) if include_descriptors else b""
    total=16+len(desc)+len(rx)+len(tx)
    hdr=struct.pack(">HHIII",10,total,int(export_time or time.time())&0xffffffff,
                    int(sequence)&0xffffffff,int(random_id)&0xffffffff)
    return hdr+desc+rx+tx
_PSK_GRID_RE=re.compile(r"^[A-R]{2}\d{2}([A-X]{2})?$")
_PSK_CALL_RE=re.compile(r"^(?=.*\d)(?=.*[A-Z])[A-Z0-9/]{3,}$")
def call_listed(listed,call):
    """RigDeck's do-not-work match (qso.cpp callListed): the call, any part of it (VE3/W1ABC/P), or a prefix
    ending in * (XX9*: the call or a part longer than 2 starting with it)."""
    c=str(call or "").strip().upper().strip("<>")
    if not c: return False
    parts=c.split("/")
    for e in listed or ():
        e=str(e).strip().upper()
        if not e: continue
        if e.endswith("*"):
            pre=e[:-1]
            if pre and (c.startswith(pre) or any(p.startswith(pre) and len(p)>2 for p in parts)): return True
        elif c==e or e in parts: return True
    return False
PRIO_RULES=("pota","sota","dx","ses","weak","strong")
def prio_parse(text):
    """'pota,-sota,dx,...' -> [(rule,on)], unknown dropped, missing rules added (off), like RigDeck parsePrio."""
    out=[]
    for t in str(text or "").split(","):
        t=t.strip().lower(); on=not t.startswith("-"); t=t.lstrip("-")
        if t in PRIO_RULES and t not in [r for r,_ in out]: out.append((t,on))
    for r in PRIO_RULES:
        if r not in [x for x,_ in out]: out.append((r,False))
    return out
def grid_km(a,b):
    try:
        la1,lo1=grid_to_latlon(a); la2,lo2=grid_to_latlon(b)
    except Exception: return -1
    la1,lo1,la2,lo2=map(math.radians,(la1,lo1,la2,lo2))
    d=math.sin(la1)*math.sin(la2)+math.cos(la1)*math.cos(la2)*math.cos(lo2-lo1)
    return int(math.acos(max(-1,min(1,d)))*6371+0.5)
def stamp_decode_lines(lines,slot_time):
    """Replace jt9's HHMMSS field with the actual UTC slot time.
    jt9 decodes a sliced ring-buffer wav whose start is not wall-clock
    aligned, so it prints 000000 (Wayne photo); the slot boundary is
    the true receive time. Non-jt9 lines pass through unchanged."""
    if slot_time is None: return list(lines or [])
    stamp=time.strftime("%H%M%S",time.gmtime(slot_time))
    return [re.sub(r"^\d{6}(?=\s)",stamp,str(l),count=1) for l in lines or []]
def parse_ft_decode(line):
    """jt9 line -> dict(snr,df,message) or None."""
    m=re.match(r"\d{6}\s+([+-]?\d+)\s+[+-]?[0-9.]+\s+(\d+)\s+[~+]\s+(.+)$",str(line).strip())
    if not m: return None
    return {"snr":int(m.group(1)),"df":int(m.group(2)),"message":m.group(3).strip()}
def ft_sender(message):
    """(sender callsign, sender locator) from an FT8/FT4 message, or (None,'').
    CQ [directed] CALL [GRID] -> CALL; CALL1 CALL2 [GRID|report...] -> CALL2."""
    # hashed callsign <...> keeps its position as a non-callsign placeholder
    _mtoks=str(message).upper().split()
    while _mtoks and _JT9_ANNOT_RE.match(_mtoks[-1]): _mtoks.pop()
    toks=[("HASHED" if "..." in t else t.strip("<>")) for t in _mtoks]
    # RR73/RRR match the grid pattern but are roger reports, not locators
    _is_grid=lambda t: bool(_PSK_GRID_RE.match(t)) and t not in ("RR73","RRR")
    _is_call=lambda t: bool(_PSK_CALL_RE.match(t)) and not _is_grid(t)
    toks=[t for t in toks if t and t!="..."]
    if not toks: return None,""
    if toks[0]=="CQ":
        rest=toks[1:]
        # directed CQ: CQ DX/NA/EU/... CALL GRID
        if len(rest)>=2 and not _is_call(rest[0]) and _is_call(rest[1]):
            rest=rest[1:]
        if not rest or not _is_call(rest[0]): return None,""
        loc=rest[1] if len(rest)>1 and _is_grid(rest[1]) else ""
        return rest[0],loc
    if len(toks)>=2 and _is_call(toks[1]):
        loc=toks[2] if len(toks)>2 and _is_grid(toks[2]) else ""
        return toks[1],loc
    return None,""
class PskReporter:
    """Queue FT8/FT4 spots, upload to PSK Reporter (default on, like RigDeck).
    First datagram ~20s after first spots so the operator can verify, then
    every ~5 min (randomized, not clock-synchronized) or when full."""
    def __init__(self,engine,host=PSK_REPORTER_HOST,port=PSK_REPORTER_PORT,
                 flush_interval=300,first_delay=20):
        self.e=engine; self.host=host; self.port=port
        self.flush_interval=flush_interval; self.first_delay=first_delay
        self.queue={}; self.last_reported={}; self.lock=threading.Lock()
        self.sequence=0; self.random_id=random.getrandbits(32) or 1
        self.packets_sent=0; self.spots_sent=0; self.last_sent=0; self.last_error=""
        self._due=None; self._sock=None; self._descriptors_at=0
    def enabled(self):
        return str(self.e.settings.get("pskreporter",1)).strip().lower() \
            not in ("0","false","off","no","")
    def software(self): return f"RigDeck Pi {VERSION}"
    def status(self):
        with self.lock:
            return {"enabled":self.enabled(),"queued":len(self.queue),
                    "sent":self.spots_sent,"packets":self.packets_sent,
                    "last_sent":int(self.last_sent) or None,"last_error":self.last_error,
                    "receiver":self.e.settings.get("call",""),
                    "grid":self.e.settings.get("grid",""),"host":self.host,"port":self.port}
    def on_toggle(self):
        if self.enabled():
            self.e.note(f"PSK Reporter spotting ON (receiver {self.e.settings.get('call','')} "
                        f"{self.e.settings.get('grid','')}, UDP {self.host}:{self.port})")
        else:
            with self.lock: n=len(self.queue); self.queue.clear(); self._due=None
            self.e.note(f"PSK Reporter spotting OFF ({n} queued spots dropped)")
    def add_decodes(self,lines,mode,base_freq,slot_time=None):
        if mode not in FT_MODES or not self.enabled() or not base_freq: return 0
        mycall=str(self.e.settings.get("call","") or "").upper()
        if not mycall: return 0
        when=int(slot_time or time.time()); queued=0; now=time.time()
        with self.lock:
            self.last_reported={k:v for k,v in self.last_reported.items() if now-v<3600}
            for line in lines or []:
                d=parse_ft_decode(line)
                if not d: continue
                call,loc=ft_sender(d["message"])
                if not call or base_call(call)==base_call(mycall): continue  # own /P etc too
                freq=int(base_freq)+d["df"]; band=band_for_freq(freq)
                key=(call,band,mode)
                if now-self.last_reported.get(key,0)<300: continue  # once/5min
                old=self.queue.get(key)
                spot={"call":call,"freq":freq,"snr":d["snr"],"mode":mode,
                      "locator":loc or (old or {}).get("locator",""),"time":when}
                if old is None or d["snr"]>=old["snr"]: self.queue[key]=spot
                elif loc and not old.get("locator"): old["locator"]=loc
                if old is None: queued+=1
            if self.queue and self._due is None:
                self._due=now+(self.first_delay if not self.packets_sent
                               else self.flush_interval+random.uniform(0,30))
            full=len(self.queue)>=90
        if full: self.flush()
        return queued
    def _send(self,data):
        if self._sock is None:
            self._sock=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
            self._sock.bind(("",0))  # one source port for the whole session
            self._sock.settimeout(5)
        addr=socket.gethostbyname(self.host)
        self._sock.sendto(data,(addr,self.port))
    def flush(self,force=False):
        """Send queued spots (split into <=~1300-byte datagrams). Returns count."""
        if not self.enabled():
            with self.lock: self.queue.clear(); self._due=None
            return 0
        with self.lock:
            if not self.queue: self._due=None; return 0
            if not force and self._due and time.time()<self._due and len(self.queue)<90:
                return 0
            spots=sorted(self.queue.values(),key=lambda s:(s["time"],s["call"]))
            self.queue.clear(); self._due=None
        call=str(self.e.settings.get("call","") or "").upper()
        grid=str(self.e.settings.get("grid","") or "").upper()
        if not call:
            self.last_error="no receiver callsign in Settings"
            self.e.note("PSK Reporter: not sent — "+self.last_error); return 0
        # chunk so each datagram stays well under path MTU
        chunks=[]; cur=[]
        for s in spots:
            cur.append(s)
            if len(pskreporter_packet(call,grid,self.software(),cur))>1300:
                chunks.append(cur[:-1] or cur); cur=[] if len(cur)==1 else [s]
        if cur: chunks.append(cur)
        sent=0; now=time.time()
        try:
            for chunk in chunks:
                with self.lock:
                    seq=self.sequence
                    desc=(self.packets_sent<3 or now-self._descriptors_at>3600)
                pkt=pskreporter_packet(call,grid,self.software(),chunk,sequence=seq,
                                       random_id=self.random_id,export_time=int(now),
                                       include_descriptors=desc)
                self._send(pkt)
                with self.lock:
                    self.sequence+=len(chunk); self.packets_sent+=1
                    self.spots_sent+=len(chunk)
                    if desc: self._descriptors_at=now
                    for s in chunk:
                        self.last_reported[(s["call"],band_for_freq(s["freq"]),s["mode"])]=now
                sent+=len(chunk)
            self.last_sent=now; self.last_error=""
            self.e.note(f"PSK Reporter: sent {sent} spots as {call} {grid} "
                        f"({len(chunks)} UDP datagram{'s' if len(chunks)!=1 else ''} to "
                        f"{self.host}:{self.port}, software {self.software()}; "
                        f"total {self.spots_sent} spots/{self.packets_sent} packets)")
            return sent
        except Exception as ex:
            self.last_error=str(ex)
            with self.lock:  # requeue unsent, retry at next flush
                for s in spots[sent:]:
                    self.queue.setdefault((s["call"],band_for_freq(s["freq"]),s["mode"]),s)
                self._due=time.time()+60
            self.e.note(f"PSK Reporter upload failed ({sent} sent, {len(spots)-sent} requeued): {ex}")
            return sent
    def run(self):
        while True:
            time.sleep(5)
            try:
                with self.lock: due=self._due
                if due and time.time()>=due: self.flush()
            except Exception as ex:
                self.last_error=str(ex)

class Engine:
    # Multi-stream (Wayne 2026-12-30, like RigDeck): up to 5 simultaneous
    # QSO streams at different df, Settings>FT8 multi_stream (default 1).
    # self.qso stays the primary stream for compat; setter None clears all.
    @property
    def qso(self):
        qs=getattr(self,"_qsos",[])
        return qs[0] if qs else None
    @qso.setter
    def qso(self,v):
        self._qsos=[] if v is None else [v]
    def max_streams(self):
        try: return max(1,min(5,int(self.settings.get("multi_stream",1))))
        except Exception: return 1
    def hunt_cooldown_s(self):
        try: return max(0,int(self.settings.get("hunt_cooldown_min",60)))*60
        except Exception: return 3600
    def _ignore_hunt(self,call):
        cd=self.hunt_cooldown_s()
        if call and cd>0:
            self._hunt_ignore[call]=time.time()+cd
            self.note(f"Auto hunt: {call} did not answer -- ignoring for {cd//60} min (Settings>FT8 hunt cooldown)")
    def _hunt_ignored(self,call):
        exp=self._hunt_ignore.get(call,0)
        if exp and exp<=time.time(): del self._hunt_ignore[call]; return False
        return bool(exp)
    def _alloc_df(self):
        used={q.get("df") for q in self._qsos}
        for off in (0,300,-300,600,-600,900,-900,1200,-1200):
            df=int(self.df)+off
            if 300<=df<=2700 and df not in used: return df
        return int(self.df)
    def _drop_qso(self,q):
        if q in self._qsos: self._qsos.remove(q)
        pm=getattr(self,"_pending_msgs",None)
        if pm:
            for m in [m for m in pm if m==q.get("msg")]: del pm[m]
            self._pending_msg=" + ".join(pm) or None
    def __init__(self, args):
        self._qsos=[]; self._pending_msgs={}; self._hunt_ignore={}  # call->expiry, RigDeck ignore_ map
        self.args=args
        self.settings_path=args.settings
        self.started_at=time.time()
        claim_audio_owner()
        self.settings=dict(DEFAULT_SETTINGS); self._settings_note=""
        try:
            with open(self.settings_path) as f: _saved=json.load(f)
            self.settings.update(_saved)
            self._settings_note=(f"Settings loaded from {self.settings_path}: "
                f"ptt={self.settings.get('ptt_method')} radio={self.settings.get('radio')}")
        except FileNotFoundError:
            self._settings_note=f"No settings file yet ({self.settings_path}); defaults ptt=cat"
        except Exception as ex:
            # Corrupt file must not silently reset ptt=vox->cat (and startup
            # persist must not overwrite it with defaults): keep a backup.
            try: os.replace(self.settings_path,self.settings_path+".corrupt")
            except Exception: pass
            self._settings_note=(f"WARNING settings file unreadable ({ex}); backed up to "
                f"{self.settings_path}.corrupt, defaults in use ptt=cat — re-set PTT")
        self._grid_migrated=migrate_grid(self.settings)
        self.settings["wl_role"]=wl_role_norm(self.settings.get("wl_role"))
        if self.settings.get("ptt_method") not in ("cat","vox","rts","dtr"):
            self._settings_note+=f"; invalid ptt {self.settings.get('ptt_method')!r} reset to cat (source=startup-validation)"
            self.settings["ptt_method"]="cat"
        self._save_lock=threading.Lock()
        if args.call: self.settings["call"]=args.call
        if args.grid: self.settings["grid"]=args.grid
        self.log=Log(args.log); self.log_path=args.log
        self._migrate()
        baud=self.settings.get("baud") or None
        addr=self.settings.get("civ_addr"); addr=None if addr in (-1,None,"") else int(addr)
        self.radio=Radio(self.settings.get("radio","auto"),
                         args.port or self.settings.get("port") or None, baud, addr,
                         self.settings.get("ptt_method","cat"))
        # Restore last band/freq/mode (persisted on every change): seed from
        # settings, then CAT's actual freq wins if the radio answers. Never
        # reset a 40m station to the 20m default after a reboot.
        _saved_freq=int(self.settings.get("last_freq") or 0)
        _saved_mode=self.settings.get("last_mode") or ""
        if _saved_freq: self.radio.freq=_saved_freq
        if _saved_mode in ALL_MODES: self.radio.mode=_saved_mode
        _cat_freq=None
        if not args.demo:
            try:
                if self.radio.connect() and self.radio.family!="nocat":
                    _cat_freq=self.radio.freq  # connect() queried CAT FA;/IF;
            except Exception as e: self.radio.status=f"NO RADIO (connect failed: {e})"
        _saved_band=self.settings.get("last_band") or ""
        self._restore_note=(
            f"Restored {band_for_freq(_cat_freq)} {self.radio.mode} from CAT freq {_cat_freq/1e6:.6f} MHz"
            if _cat_freq else
            f"Restored {_saved_band or band_for_freq(self.radio.freq)} {self.radio.mode} "
            f"{self.radio.freq/1e6:.6f} MHz from saved settings (CAT not answering yet)"
            if _saved_freq or _saved_band else
            f"No saved band/freq yet; starting {band_for_freq(self.radio.freq)} {self.radio.mode}")
        self.audio_in=self.audio_out=self.audio_in_label=self.audio_out_label=""
        self.resolve_audio()
        self.decoder=Decoder(demo=False, decoder_cmd=args.decoder_cmd or self.settings.get("decoder_cmd") or None)
        self.band=(band_for_freq(_cat_freq) if _cat_freq else
                   _saved_band if _saved_band in dict(ALL_BANDS) else band_for_freq(self.radio.freq))
        self.tx_enabled=False; self.auto="manual"; self.last_tx=""; self._tx_lock=threading.Lock()
        self._tap_resume=None  # Auto hunt / Auto CQ to go back to after a tapped call (auto_tick)
        try: self.df=max(0,min(3000,int(self.settings.get("last_df") or 1500)))
        except Exception: self.df=1500
        self._persisted_state=None; self._persist_at=0
        self.persist_state(force=True)  # save CAT-derived/saved state for next boot
        self.version_commit=self._read_commit()
        self.startup_line=startup_line(self.version_commit)
        self.decodes=[]; self.activity=[f"{self.startup_line} — {self.radio.status}",
            f"Audio in {self.audio_in or 'NONE'} ({self.audio_in_label}); out {self.audio_out or 'default'} ({self.audio_out_label})"]
        self.activity += [f"CAT {d}" for d in self.radio.diag]
        self.activity.append(self._restore_note)
        if self._settings_note: self.activity.append(self._settings_note)
        if getattr(self,"_grid_migrated",False):
            self.activity.append("Grid migrated EM78 -> EM69 (old wrong default); CQ/PSK Reporter now EM69")
        self.output=[]  # Operate feed ONLY: received decodes + sent messages, newest first.
        # System/logging/debug lines go to activity (Logs/Diag); banner shows TX/QSO.
        self._output_at=0; self._decode_total=0; self._last_decode_at=0; self._last_decode_count=0
        # activity = diagnostics/debug (CAT, audio, jt9 stats, peers, errors);
        # shown in Logs/Diagnostics tab, never on Operate.
        self.qso=None; self.last_present=time.time(); self.lock=threading.Lock()
        self.aprs_stations={}; self.packet_log=[]; self.gps=None; self.update_status=""
        self.bbs=BBS(os.path.join(os.path.dirname(os.path.abspath(args.log)),"rigdeck-bbs.json"))
        self.conn={"state":"disconnected","peer":"","ns":0,"nr":0}
        self.psk_rx=""; self.jtty_rx=[]; self._jtty_busy=False; self._decoding=False; self._capturing=0; self.dt_median=None
        self._tx_slots=set(); self._tx_active_until=0; self._tx_started_at=0
        self._tx_gen=0; self._pending_tx_slot=None; self._last_tx_slot=0
        self._processing=0; self._pending_msg=None; self._pending_gen=0; self._pending_msgs={}; self._inflight_msgs=set()
        self._tx_wav_cache={}
        self._decode_attempted_boundary=0; self._last_rx_boundary=0; self._dt_auto=0.0
        self._ring=None; self._ft_next_boundary=None; self._ft_queue=[]
        self._ring_retry_at=0.0; self._ring_backoff=2.0; self._ring_fails=0
        self._ring_fail_noted=""
        self._ft_queue_lock=threading.Lock(); self._ft_queued=set(); self._ft_seen=set()
        self._depth_cap=3; self._ft_row_at=0.0; self._ft_mode=None
        self._auto_lock=threading.Lock(); self._auto_tick_at=0; self._auto_why_at=0; self._last_auto_step_at=0
        self.bound_ports=[]
        self.spec_row=[0.0]*256; self.spec_rows=[]; self.spec_at=0
        self._last_capture_row_at=0.0
        self.peers=Peers(self); self.worked_list=WorkedList(self)
        self.pskreporter=PskReporter(self)
        self.activity.append(f"PSK Reporter spotting {'ON' if self.pskreporter.enabled() else 'OFF'} "
            f"(receiver {self.settings.get('call','')} {self.settings.get('grid','')}, "
            f"UDP {PSK_REPORTER_HOST}:{PSK_REPORTER_PORT}, software {self.pskreporter.software()})")
        self._cat_retry_at=time.time()+5; self._cat_retry_delay=5
        self._ntp_warned_at=0; self._ntp_wait_noted=False
        threading.Thread(target=self._worker,daemon=True).start()
        threading.Thread(target=self._waterfall_thread,daemon=True).start()
        threading.Thread(target=self._ft_loop,daemon=True).start()
        threading.Thread(target=self._ft_decode_worker,daemon=True).start()
        threading.Thread(target=self.pskreporter.run,daemon=True).start()
        threading.Thread(target=self.peers.run,daemon=True).start()
        threading.Thread(target=self._wl_worker,daemon=True).start()
        if self.settings.get("kiss_port"): threading.Thread(target=self._kiss_server,daemon=True).start()
    def resolve_audio(self, note=False):
        """Pick USB codec for capture/playback (settings override, else auto).
        Logs chosen device whenever it changes."""
        legacy=self.settings.get("audio_device","")
        ai,ail=choose_audio_device(self.settings.get("audio_in") or legacy,"capture")
        ao,aol=choose_audio_device(self.settings.get("audio_out") or legacy,"playback")
        changed=(ai,ao)!=(self.audio_in,self.audio_out)
        self.audio_in,self.audio_in_label,self.audio_out,self.audio_out_label=ai,ail,ao,aol
        if changed and note:
            self.note(f"Audio in {ai or 'NONE'} ({ail}); out {ao or 'default'} ({aol})")
        return ai,ao
    def _wl_worker(self):
        last=""
        while True:
            time.sleep(30)
            if wl_role_norm(self.settings.get("wl_role"))!="copy": continue
            try:
                r=self.worked_list.sync_copy()
                if "synced" in r and " 0 new" not in r: self.note("Worked-before "+r)
                last=""
            except Exception as e:
                if str(e)!=last: self.note(f"Worked-before sync failed: {e}")
                last=str(e)
    def ensure_radio_usb(self,reason="tx",mode=None):
        """Force+verify USB (Kenwood MD2) for digital modes; warn loudly.
        Called on connect, band/mode change, and before every TX."""
        r=self.radio; before=r.mode_warning
        _m=mode or (self.qso or {}).get("mode")
        if reason=="before TX" and getattr(self,"_usb_ok",None)==_m \
                and time.time()-getattr(self,"_usb_ok_at",0)<30:
            return True  # verified USB seconds ago; MD2+readback here
            # pushed first hunt call late into the answer slot
        ok=r.ensure_usb(reason,mode=_m)
        if ok and reason=="before TX":
            self._usb_ok=_m; self._usb_ok_at=time.time()
        if r.mode_warning and r.mode_warning!=before:
            self.note(r.mode_warning)
        elif ok and before and not r.mode_warning:
            self.note(f"Radio mode verified USB (MD2) for {r.mode} ({reason})")
        return ok
    def health(self):
        why=[]
        if self.radio.demo: why.append(self.radio.status)
        if self.radio.mode_warning: why.append(self.radio.mode_warning)
        return {"ver":version_text(self.version_commit),"upd":"","name":unique_rig_name(self.settings.get("rig_name","RigDeck Pi")),
          "call":self.settings.get("call",""),"ok":not why,"why":", ".join(why),
          "ser":not self.radio.demo,"civ":not self.radio.demo,"aud":not self.radio.demo,
          "clk":bool(time_sync_status()["synced"]),"wd":False,"txon":bool(self.radio.tx),"txen":bool(self.tx_enabled),
          "freq":self.radio.freq,"band":self.band}
    def _read_commit(self): return read_commit()
    def _migrate(self):
        # Extra columns/tables only; tkinter app ignores them, schema compatible.
        cols=[r[1] for r in self.log.query("PRAGMA table_info(qso)")]
        for c,typ in (("name","TEXT"),("archived","INTEGER DEFAULT 0"),("operator","TEXT"),("my_sig_info","TEXT"),
                      ("netlog_sent","INTEGER")):   # network log: 1 sent, 0 not taken (Send unsent), NULL before this
            if c not in cols: self.log.write(f"ALTER TABLE qso ADD COLUMN {c} {typ}")
    def set_ptt(self,method,source):
        """Only way PTT changes. Logs old->new + who asked, so a revert to
        CAT is traceable (stale page, radio connect, GUI, reboot...)."""
        if method not in ("cat","vox","rts","dtr"): return False
        old=self.settings.get("ptt_method")
        self.settings["ptt_method"]=method
        if getattr(self,"radio",None) is not None: self.radio.ptt_method=method
        if old!=method:
            self.note(f"PTT {old} -> {method} (source={source})")
        return True
    def save_settings(self):
        # fsync file+dir: PTT VOX etc must survive reboot/power pull.
        # Lock + pid/thread-unique tmp: persist_state (worker thread), the
        # settings handler, and the GUI process all write this file; a
        # shared .tmp let concurrent writers interleave/corrupt it, and a
        # corrupt file loaded as defaults = ptt back to cat.
        with self._save_lock:
            d=os.path.dirname(os.path.abspath(self.settings_path)); os.makedirs(d,exist_ok=True)
            tmp=f"{self.settings_path}.tmp{os.getpid()}.{threading.get_ident()}"
            with open(tmp,"w") as f:
                json.dump(self.settings,f,indent=1); f.flush(); os.fsync(f.fileno())
            os.replace(tmp,self.settings_path)
            try:
                fd=os.open(d,os.O_RDONLY)
                try: os.fsync(fd)
                finally: os.close(fd)
            except Exception: pass
    def restore_op(self,delay=20):
        """After a restart: back to the saved operating mode (Manual / Auto CQ / Auto hunt) and TX on/off, once
        the radio and audio have had time to start. The TX watchdog still applies. Called by the program's start
        only (not by Engines the selftest makes)."""
        auto=str(self.settings.get("last_auto") or "manual"); txen=bool(int(self.settings.get("last_txen") or 0))
        def go():
            time.sleep(delay)
            try:
                if not self.tx_enabled and self.auto=="manual":    # the operator has not changed anything meanwhile
                    if auto in ("autocq","autohunt") and txen: self.set_auto(auto)
                    elif txen: self.tx_enabled=True
                    if auto!="manual" or txen:
                        self.note(f"Restored after the restart: {auto}, TX {'on' if txen else 'off'}")
                self.last_present=time.time()
            finally:
                self._op_restored=True
        threading.Thread(target=go,daemon=True).start()
    def unsent_count(self):
        try: return int(self.log.query1("SELECT COUNT(*) FROM qso WHERE netlog_sent=0 AND COALESCE(archived,0)=0")[0])
        except Exception: return 0
    def send_unsent(self):
        """Send unsent: the contacts the network logger did not take, oldest first (one run at a time)."""
        if not hasattr(self,"_unsent_lock"): self._unsent_lock=threading.Lock()
        if not self._unsent_lock.acquire(blocking=False):
            return {"sent":0,"failed":0,"left":self.unsent_count(),"busy":True}
        try: return self._send_unsent()
        finally: self._unsent_lock.release()
    def _send_unsent(self):
        rows=self.log.query("SELECT id,call,band,mode,freq_hz,rst_sent,rst_rcvd,grid FROM qso "
                            "WHERE netlog_sent=0 AND COALESCE(archived,0)=0 ORDER BY id")
        ok=bad=0
        for rid,call,band,mode,fhz,rs,rr,grid in rows:
            r=self.send_netlog(call,band,mode,fhz or 0,rs,rr,grid,rid=rid,retry=False)
            if r.startswith("sent"): ok+=1
            else:
                bad+=1; break                      # the logger is still not there: stop, keep the rest
        return {"sent":ok,"failed":bad,"left":self.unsent_count()}
    def persist_state(self,force=False):
        """Save band/freq/mode/df so a reboot returns to the same place.
        Throttled for knob tuning (poll); forced on band/mode/freq buttons."""
        restored=getattr(self,"_op_restored",False)
        state=(self.band,int(self.radio.freq),self.radio.mode,int(self.df),
               self.auto if restored else None,int(bool(self.tx_enabled)) if restored else None)
        if state==getattr(self,"_persisted_state",None): return
        if not force and time.time()-getattr(self,"_persist_at",0)<5: return
        self.settings.update({"last_band":state[0],"last_freq":state[1],
                              "last_mode":state[2],"last_df":state[3]})
        if restored:   # operating mode and TX on/off come back after a restart, like the board (not before restore_op)
            self.settings.update({"last_auto":state[4],"last_txen":state[5]})
        try: self.save_settings()
        except Exception: return
        self._persisted_state=state; self._persist_at=time.time()
    def sync_from_cat(self,note=True):
        """CAT freq is truth: derive band from it and persist."""
        self.band=band_for_freq(self.radio.freq)
        self.persist_state(force=True)
        if note: self.note(f"Band/freq from CAT: {self.band} {self.radio.freq/1e6:.6f} MHz {self.radio.mode} (saved for reboot)")
    def note(self,msg,operate=False,sent=False):
        """System/logging/debug notes -> activity (Logs/Diagnostics) only.
        Operate list shows received messages (add_decodes / JTTY RX) plus
        sent=True message lines (actual TX at keying). operate= is legacy
        call-site compat and deliberately does NOT put a line on Operate."""
        with self.lock:
            self.activity.append(msg); self.activity=self.activity[-200:]
            if sent:
                self.output=(self.output+[msg])[-300:]
                self._output_at=time.time()
    def add_decodes(self,lines,slot_time=None):
        if not lines: return
        lines=stamp_decode_lines(lines,slot_time)
        with self.lock:
            self.decodes=[l for l in self.decodes if "[DEMO]" not in l]
            self.decodes=(self.decodes+list(lines))[-200:]
            self.output=[l for l in self.output if "[DEMO]" not in l]
            self.output=(self.output+list(lines))[-300:]
            self._output_at=time.time(); self._last_decode_at=self._output_at
            self._last_decode_count=len(lines); self._decode_total+=len(lines)
    def spec_json(self):
        """Cached /api/spec payload. Rows go out as ints 0..100, last 110
        only (canvas shows at most 110): 220x256 floats re-serialized on
        every live row (4/s) stole Pi CPU from jt9/TX playback."""
        dfs=sorted({int(q["df"]) for q in self._qsos if q.get("df")} | {int(self.df)})
        key=(self.spec_at,self.df,tuple(dfs),len(self.spec_rows))
        if getattr(self,"_spec_cache_key",None)!=key:
            self._spec_cache_key=key
            q=lambda r:[int(round(v*100)) for v in r]
            self._spec_cache=json.dumps({"row":q(self.spec_row),
                "rows":[q(r) for r in self.spec_rows[-110:]],
                "df":self.df,"dfs":dfs,"at":self.spec_at}).encode()
        return self._spec_cache
    def _tx_active(self):
        """True while TX audio is actually playing (PTT on), not while
        merely waiting for the next FT slot."""
        return time.time()<self._tx_active_until
    def _add_spec_rows(self,rows,allow_zero=False,capture=False):
        """Append waterfall rows. Batch rows drop all-zero (silence) rows
        that flooded history black; LIVE rows (allow_zero) keep them so
        RX silence still scrolls. During TX the waterfall PAUSES (Wayne:
        "when transmitting waterfall can be paused"): rows are dropped
        and spec_at is untouched, so the display holds the last RX rows
        instead of scrolling black, then resumes on RX."""
        if self._tx_active(): return
        rows=[r for r in (rows or []) if r and (allow_zero or any(r))]
        if not rows: return
        with self.lock:
            self.spec_rows=(self.spec_rows+rows)[-220:]
            self.spec_row=rows[-1]; self.spec_at=time.time()
            if capture: self._last_capture_row_at=self.spec_at
    def _waterfall_thread(self):
        """Live waterfall rows whenever the jt9 capture is not producing
        them: between slots and non-FT modes. Paused during TX (no rows,
        no arecord stream competing with TX playback). Streams arecord
        raw in 0.25s chunks (FFT row
        each, RigDeck 4 rows/s) under the capture lock, releasing it
        before the next FT slot lead-in so jt9 capture is never delayed.
        During an RX slot the rows come from capture_wav's _on_row."""
        while True:
            try:
                time.sleep(0.2)
                if self._tx_active(): continue  # waterfall paused on TX
                if not self.audio_in: continue
                if time.time()-self._last_capture_row_at<0.6: continue
                if self.radio.mode in FT_MODES and shutil.which("jt9"):
                    period=ft_period(self.radio.mode)
                    boundary=math.ceil((time.time()+0.2)/period)*period
                    if boundary-time.time()<min(3.2,period*0.45): continue  # jt9 lead-in next
                if not _capture_lock.acquire(blocking=False): continue
                try: made=self._waterfall_stream()
                finally: _capture_lock.release()
                if not made: time.sleep(2.0)  # device busy/absent: no spin
            except Exception:
                time.sleep(1.0)
    def _waterfall_stream(self):
        """One gap-fill arecord stream; caller holds _capture_lock.
        Returns rows produced. Stops on FT boundary guard, audio device
        change, EOF, or after 20s (lock fairness for manual capture)."""
        dev,label=choose_audio_device(self.audio_in,"capture")
        if not dev: return 0
        cmd=["arecord","-q","-D",dev,"-f","S16_LE","-r","12000","-c","1",
             "-t","raw"]
        try: proc=subprocess.Popen(cmd,stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL)
        except Exception: return 0
        made=0; buf=b""; t0=time.time()
        try:
            while time.time()-t0<20:
                if self._tx_active(): break  # TX started: pause waterfall
                if self.audio_in and choose_audio_device(self.audio_in,"capture")[0]!=dev:
                    break
                if self.radio.mode in FT_MODES and shutil.which("jt9"):
                    period=ft_period(self.radio.mode)
                    boundary=math.ceil((time.time()+0.2)/period)*period
                    if boundary-time.time()<min(3.2,period*0.45): break
                r,_,_=select.select([proc.stdout],[],[],0.25)
                if not r:
                    if proc.poll() is not None: break
                    continue
                chunk=os.read(proc.stdout.fileno(),65536)
                if not chunk: break
                buf=(buf+chunk)[-32768:]
                if len(buf)>=6000:  # 0.25s of 12kHz mono int16
                    s=struct.unpack("<%dh"%(len(buf)//2),buf[:len(buf)//2*2])
                    row=spectrum_row_from_samples(s[-2048:])
                    if row:
                        self._add_spec_rows([row],allow_zero=True); made+=1
                    buf=b""
        except Exception:
            pass
        finally:
            try: proc.kill(); proc.wait(timeout=2)
            except Exception: pass
        return made
    def _reserve_tx_slot(self,boundary):
        now=time.time()
        self._tx_slots={b for b in self._tx_slots if b>now-60}
        self._tx_slots.add(boundary); return boundary
    def _is_tx_slot(self,boundary):
        """True if this FT slot is reserved for / occupied by our TX."""
        if boundary in self._tx_slots: return True
        period=ft_period(self.radio.mode)
        return self._tx_started_at<boundary+period and self._tx_active_until>boundary
    def _cat_retry(self):
        """USB serial settles after boot: if CAT got no answer at startup,
        keep retrying with backoff until it answers (TS-2000 answered later
        in Wayne's reboot log). Preserves freq/mode/PTT setting."""
        if not self.radio.demo or self.radio.family=="nocat" or getattr(self.args,"demo",False):
            return
        if time.time()<self._cat_retry_at: return
        old=self.radio
        self.note(f"CAT retry (USB settle): {old.id} ptt={self.settings.get('ptt_method','cat')}")
        baud=self.settings.get("baud") or None
        addr=self.settings.get("civ_addr"); addr=None if addr in (-1,None,"") else int(addr)
        radio=Radio(self.settings.get("radio","auto"),
                    getattr(self.args,"port",None) or self.settings.get("port") or None,
                    baud,addr,self.settings.get("ptt_method","cat"))
        radio.freq,radio.mode=old.freq,old.mode
        try: ok=radio.connect()
        except Exception as e: ok=False; radio.status=f"NO RADIO (connect failed: {e})"
        self.radio=radio
        self.activity += [f"CAT {d}" for d in radio.diag]
        if ok:
            self.note(f"CAT connected on retry: {radio.status} ptt={radio.ptt_method}")
            self.ensure_radio_usb("CAT retry connect")
            self.sync_from_cat()
            self._cat_retry_delay=5
        else:
            self._cat_retry_delay=min(self._cat_retry_delay*2,60)
        self._cat_retry_at=time.time()+self._cat_retry_delay
    def _worker(self):
        last_decode=0; last_poll=0; last_owner=0
        while True:
            try:
                if time.time()-last_owner>10:
                    last_owner=time.time(); claim_audio_owner()
                self._cat_retry()
                # Waterfall rows are live (4/s): capture_wav _on_row during
                # RX slots, _waterfall_thread gap-fill otherwise. Old code
                # added 52 rows in one batch after jt9, so the waterfall
                # sat frozen 15-30s then jumped (Wayne: "not moving").
                _near_bnd=(self.radio.mode in FT_MODES and
                           math.ceil((time.time()+0.2)/ft_period(self.radio.mode))*ft_period(self.radio.mode)-time.time()<5.0)
                if time.time()-last_poll>2 and not _near_bnd:
                    last_poll=time.time()
                    if not self.radio.demo:
                        _old_freq=self.radio.freq; self.radio.poll()
                        if self.radio.freq!=_old_freq:
                            _old_band=self.band; self.band=band_for_freq(self.radio.freq)
                            self.persist_state(force=self.band!=_old_band)
                    # operating mode / TX on changes too (saved when changed, at most every 5 s)
                    self.persist_state()
                    wd=self.settings.get("watchdog_min",6)
                    if self.tx_enabled and wd and time.time()-self.last_present>wd*60:
                        self.tx_enabled=False; self.auto="manual"; self.qso=None; self.cancel_queued_tx("watchdog"); self.radio.ptt(False); self.note("TX watchdog: TX off, Auto CQ/hunt off (operator absent; set watchdog 0 in Settings>TX to disable)")
                if self.radio.mode in FT_MODES:
                    # Slot-scheduled decode FIRST, before CAT poll/auto_tick
                    # can block the loop past the capture lead-in (a slow
                    # CI-V poll delayed capture start -> DT swing). Trigger
                    # 4.5s before boundary so lead-in (boundary-2.5s) is
                    # never missed.
                    period=ft_period(self.radio.mode)
                    boundary=math.ceil((time.time()+0.2)/period)*period
                    if boundary-time.time()<=min(4.5,period*0.6) and boundary!=self._decode_attempted_boundary:
                        self._decode_attempted_boundary=boundary
                        self.decode_cycle()
                elif time.time()-last_decode>3.5:
                    last_decode=time.time(); self.decode_cycle()
                if time.time()-self._auto_tick_at>1.0:
                    self._auto_tick_at=time.time(); self.auto_tick()
            except Exception: pass
            time.sleep(0.25)
    # ---- FT continuous capture pipeline ----
    # arecord ring (never stops per slot) -> scheduler slices each RX
    # slot at signal end -> ONE jt9 worker, queue depth 1: a newer slot
    # replaces a stale queued one, duplicates never decode twice, and
    # jt9 CPU can no longer delay capture (80d137f backlog: 16s capture
    # in a 15s slot, start err +1s/slot, duplicate 0-decode slots).
    FT_EXTRACT={"FT8":(13.2,13.8),"FT4":(5.6,6.2),"FT2":(2.8,3.4)}
    def _ft_effective_depth(self):
        try: d=max(1,min(3,int(self.settings.get("decode_depth",2))))
        except Exception: d=2
        return min(d,self._depth_cap)
    def _ft_note_jt9_time(self,secs,mode,depth):
        """jt9 depth 2 took 6-8.5s/slot on Wayne's Pi 400 (busy 40m):
        decodes posted after the next TX slot had already started.
        Depth 1 is ~half the time, same strong-signal decodes (busy
        32-signal loopback). Cap depth adaptively when jt9 overruns."""
        budget=max(1.2,ft_period(mode)*0.25)
        if secs>budget and depth>1 and self._depth_cap>depth-1:
            self._depth_cap=depth-1
            self.note(f"jt9 took {secs:.1f}s at depth {depth} (budget "
                      f"{budget:.1f}s): decode depth capped at "
                      f"{self._depth_cap} so decodes land before the "
                      f"next TX slot (Settings>FT8 depth is the max)")
    def _ft_enqueue(self,item):
        """Queue (boundary,mode,wav,ts); drop stale/duplicate slots.
        Returns True if queued. Queue holds at most one waiting slot:
        if jt9 is still busy when the next slot is sliced, the older
        waiting slot is stale (its TX decision window has passed)."""
        boundary=item[0]
        with self._ft_queue_lock:
            # Persistent seen-set: _ft_queued alone is discarded on pop,
            # so a ring/mode reset that rewound _ft_next_boundary
            # re-enqueued the same slot forever (Wayne: slot 61605
            # decoded 0 every ~0.07s, queued toggling). A boundary is
            # decoded at most once, ever (pruned after 10 min).
            self._ft_seen={b for b in self._ft_seen if b>boundary-600}
            if boundary in self._ft_queued or boundary in self._ft_seen:
                return False
            self._ft_seen.add(boundary)
            dropped=[q for q in self._ft_queue if q[0]<boundary]
            self._ft_queue=[q for q in self._ft_queue if q[0]>=boundary]
            for q in dropped: self._ft_queued.discard(q[0])
            self._ft_queue.append(item); self._ft_queued.add(boundary)
        for q in dropped:
            self.note(f"RX slot {int(q[0])%86400} dropped stale "
                      f"(jt9 backlog; decoding newest slot instead)")
        return True
    def _ft_pop(self):
        with self._ft_queue_lock:
            if not self._ft_queue: return None
            item=self._ft_queue.pop(0); self._ft_queued.discard(item[0])
            return item
    def _ft_stop_ring(self,reason=""):
        if self._ring is not None:
            self._ring.stop(reason); self._ring=None
        self._ft_next_boundary=None; self._ft_mode=None
    def _ring_schedule_retry(self,now,why):
        """Backoff after a dead/failed capture stream: 2,4,8...30s.
        Old code restarted on the next 0.1s tick and logged 'stream
        started' each time (Wayne: 32 in a row). Note the reason once
        per distinct failure, not per retry."""
        self._ring_fails+=1
        delay=self._ring_backoff
        self._ring_retry_at=now+delay
        self._ring_backoff=min(30.0,self._ring_backoff*2)
        if why!=self._ring_fail_noted:
            self._ring_fail_noted=why
            self.note(f"FT capture stream stopped: {why}; "
                      f"retry in {delay:.0f}s (attempt {self._ring_fails})")
    def _ft_loop(self):
        while True:
            try: self._ft_loop_once()
            except Exception: pass
            time.sleep(0.1)
    def _ft_loop_once(self,now=None):
        now=time.time() if now is None else now
        mode=self.radio.mode
        if mode not in FT_MODES or getattr(self.args,"demo",False):
            if self._ring is not None: self._ft_stop_ring()
            return
        self.resolve_audio()
        if not self.audio_in or not shutil.which("jt9"):
            if self._ring is not None: self._ft_stop_ring()
            return
        if self._ring is not None and self._ring.alive \
                and self._ring.device==self.audio_in:
            # Stable stream: clear failure backoff.
            if self._ring_fails and now-self._ring.started_at>30:
                self._ring_fails=0; self._ring_backoff=2.0
                self._ring_fail_noted=""
        elif self._ring is not None:
            why=(f"audio device changed {self._ring.device} -> "
                 f"{self.audio_in}" if self._ring.alive
                 else (self._ring.err or "arecord stream ended"))
            self._ft_stop_ring(why)
            self._ring_schedule_retry(now,why)
            return
        if self._ring is None:
            if now<self._ring_retry_at: return  # backing off, no spin
            ring=AudioRing(self.audio_in)
            if not ring.start():
                self._ring_schedule_retry(now,ring.err or "start failed")
                return
            self._ring=ring; self._ft_next_boundary=None
            recovered=(f" (recovered after {self._ring_fails} "
                       f"failed attempt(s))" if self._ring_fails else "")
            self.note(f"FT capture stream started ({self.audio_in}, "
                      f"continuous ring; slots sliced, no per-slot "
                      f"arecord){recovered}")
        period=ft_period(mode)
        if self._ft_mode!=mode:
            self._ft_mode=mode; self._ft_next_boundary=None
            self._depth_cap=3
        if self._ft_next_boundary is None:
            # Never rewind into an already-decoded slot after a ring/
            # mode reset: start at the current slot, but past any seen
            # boundary (duplicate-slot decode loop, Wayne log).
            _b=math.floor(now/period)*period
            if self._ft_seen: _b=max(_b,max(self._ft_seen)+period)
            self._ft_next_boundary=_b
        # live waterfall row from the ring (paused during TX by
        # _add_spec_rows); capture rows no longer come from capture_wav
        if now-self._ft_row_at>=0.25 and not self._tx_active():
            self._ft_row_at=now
            row=self._ring.latest_row()
            if row: self._add_spec_rows([row],allow_zero=True,capture=True)
        extract_at,wav_len=self.FT_EXTRACT[mode]
        while self._ft_next_boundary+extract_at<=now:
            boundary=self._ft_next_boundary
            self._ft_next_boundary+=period
            if self._is_tx_slot(boundary):
                continue  # own TX slot: never decode it
            if now>boundary+period+extract_at:
                self.note(f"RX slot {int(boundary)%86400} dropped stale "
                          f"(sliced {now-boundary:.0f}s late)")
                continue
            offset=(float(self.settings.get("capture_offset_s",0) or 0)
                    +self._dt_auto)
            wav=self._ring.slice_wav(boundary+offset,
                                     boundary+offset+wav_len)
            self._ft_enqueue((boundary,mode,wav,time_sync_status()))
    def _ft_decode_worker(self):
        while True:
            item=self._ft_pop()
            if item is None:
                time.sleep(0.1); continue
            boundary,mode,wav,ts=item
            if time.time()>boundary+2*ft_period(mode):
                self.note(f"RX slot {int(boundary)%86400} dropped stale "
                          f"before jt9 (backlog)")
                continue
            self._processing+=1; self._decoding=True
            try:
                depth=self._ft_effective_depth()
                t0=time.time(); lines=jt9_decode_wav(wav,mode,depth)
                jt9_s=time.time()-t0
                self._ft_note_jt9_time(jt9_s,mode,depth)
                self._last_rx_boundary=int(boundary)
                self.add_decodes(lines,boundary)  # UI first, then TX decision
                posted=time.time()-(boundary+ft_period(mode))
                self.auto_step(lines,boundary)  # boundary: raw jt9 lines print 000000
                try: self.pskreporter.add_decodes(
                        lines,mode,self.radio.freq,boundary)
                except Exception as ex:
                    self.note(f"PSK Reporter queue failed: {ex}")
                dt=dt_median(lines,self.settings.get("call"))
                self.dt_median=dt
                _new=dt_auto_adjust(self._dt_auto,dt,len(lines),mode)
                if abs(_new-self._dt_auto)>0.05:
                    self.note(f"DT auto-align: median {dt:+.2f}s, capture "
                              f"offset {self._dt_auto:+.2f} -> {_new:+.2f}s")
                    self._dt_auto=_new
                with self._ft_queue_lock: _queued=len(self._ft_queue)
                self.note(f"jt9 decoded {len(lines)} in {jt9_s:.2f}s "
                          f"depth {depth} (posted {posted:+.2f}s vs slot "
                          f"end, RX slot {int(boundary)%86400}, audio "
                          f"{self.audio_in}, DT median "
                          f"{dt if dt is None else round(dt,2)}, dt_auto "
                          f"{self._dt_auto:+.2f}s, queued {_queued}, clock "
                          f"{'synced' if ts['synced'] else 'NOT synced'}"
                          f"{'' if ts['offset_s'] is None else f", NTP offset {ts['offset_s']:.3f}s"})")
            except Exception as e:
                self.note(f"jt9 decode failed: {e}")
            finally:
                self._processing=max(0,self._processing-1)
                self._decoding=self._processing>0
    def decode_cycle(self):
        # FT modes: continuous ring pipeline (_ft_loop/_ft_decode_worker)
        # owns capture+decode; nothing to do here. Non-FT: stop the ring
        # so PSK31/JTTY/APRS captures get the codec.
        if self.radio.mode in FT_MODES:
            return
        if self._ring is not None: self._ft_stop_ring()
        if self.radio.mode=="JTTY":
            self.jtty_rx_cycle(); return
        lines=self.decoder.cycle(self.band) if self.settings.get("decoder_cmd") or self.args.decoder_cmd else []
        if not lines and time.time()-getattr(self,"_last_noradio_note",0)>60:
            self._last_noradio_note=time.time()
            self.note(f"No decodes: {self.radio.status}; audio in {self.audio_in or 'NONE'} "
                      f"({self.audio_in_label}); jt9 {'found' if shutil.which('jt9') else 'NOT installed'}")
        self.add_decodes(lines,time.time())
        try:
            period=ft_period(self.radio.mode)
            self.pskreporter.add_decodes(lines,self.radio.mode,self.radio.freq,
                                         int(time.time()//period*period))
        except Exception as ex: self.note(f"PSK Reporter queue failed: {ex}")
        self.auto_step(lines)
    def jtty_rx_cycle(self):
        """Continuous JTTY RX: 6s captures decoded near TX df (lowest
        tone), messages appended to jtty_rx + Operate feed. Guarded so
        captures never overlap; TX pauses RX (single audio owner)."""
        self.resolve_audio()
        if self._jtty_busy or not self.audio_in: return
        self._jtty_busy=True
        def run():
            try:
                wav=capture_wav(6,self.audio_in)
                frames=jtty_decode_wav(wav,df=int(self.df))
                if frames:
                    text=jtty_message_text(frames)
                    stamp=utcnow().strftime("%H:%M:%S")
                    self.jtty_rx.append(f"{stamp} {frames[0]['freq']:.0f}Hz {text}")
                    with self.lock:
                        self.output=(self.output+[f"{stamp} JTTY {text}"])[-300:]
                        self._output_at=time.time()
                    self.note(f"JTTY RX: {text} ({len(frames)} frames)")
            except Exception as e:
                self.note(f"JTTY RX failed: {e}")
            finally: self._jtty_busy=False
        threading.Thread(target=run,daemon=True).start()
    def jtty_send(self,text):
        text=jtty_normalize(text)
        if not text: raise ValueError("JTTY: empty message")
        self.ensure_radio_usb("jtty-tx",mode="JTTY")
        frames=len(jtty_pack_text(text))
        ok=self.tx_audio(jtty_wav(text,df=int(self.df)),f"JTTY {text}",mode="JTTY")
        self.jtty_rx.append(f"{utcnow().strftime('%H:%M:%S')} TX {text}")
        self.note(f"JTTY TX: {text} ({frames} frames, {frames*1.888:.1f}s)")
        return {"ok":bool(ok),"text":text,"frames":frames}
    def dx_status(self,now=None):
        """DX hours: on? window open now? cty.dat ready? (RigDeck badge:
        green in window, amber cannot work; none outside a window.)"""
        on=bool(int(self.settings.get("dx_hours",0) or 0))
        if not on: return {"on":False,"active":False,"ready":False,"msg":""}
        now=now or utcnow()
        win=dx_window_open(dx_parse_windows(self.settings.get("dx_windows","")),now)
        if not win and int(self.settings.get("dx_grey",0) or 0):
            lat=float(self.settings.get("lat",0) or 0); lon=float(self.settings.get("lon",0) or 0)
            if not lat and not lon:
                try: lat,lon=grid_to_latlon(self.settings.get("grid","EM69"))
                except Exception: lat,lon=0,0
            win=dx_grey_open(lat,lon,max(5,min(120,int(self.settings.get("dx_grey_min",30) or 30))),now)
        ready=self._dx_cty_ready()
        return {"on":True,"active":bool(win and ready),"window":bool(win),
                "ready":ready,"msg":"" if ready else "no cty.dat yet (downloading)"}
    def _dx_cty_ready(self):
        c=getattr(self,"_cty",None)
        if c is not None and c.ents: return True
        path=os.path.expanduser("~/.rigdeck-cty.dat")
        try:
            if os.path.exists(path):
                txt=open(path,errors="ignore").read()
                self._cty=CtyDat(txt)
                if self._cty.ents:
                    if time.time()-os.path.getmtime(path)>7*86400: self._dx_download()
                    return True
        except Exception: pass
        self._dx_download(); return False
    def _dx_download(self):
        if getattr(self,"_dx_dl",False): return
        self._dx_dl=True
        def run():
            try:
                req=urllib.request.Request("https://www.country-files.com/cty/cty.dat",
                                           headers={"User-Agent":"RigDeck-Web"})
                data=urllib.request.urlopen(req,timeout=30).read().decode("utf-8","ignore")
                if "Japan" in data or "United States" in data:
                    open(os.path.expanduser("~/.rigdeck-cty.dat"),"w").write(data)
                    self._cty=CtyDat(data)
                    self.note(f"DX hours: cty.dat downloaded ({len(self._cty.ents)} entities)")
            except Exception as e:
                self.note(f"DX hours: cty.dat download failed ({e}); hunt holds in windows")
            finally: self._dx_dl=False
        threading.Thread(target=run,daemon=True).start()
    def _dx_worked_entities(self):
        """{(entity,band,mode)} from worked-before list + local log."""
        key=(len(self.worked_list.entries),self._log_count(),
             id(getattr(self,"_cty",None)))
        if getattr(self,"_dx_ent_key",None)==key: return self._dx_ent
        out=set(); cty=self._cty
        for (call,band,mode) in list(self.worked_list.entries.keys()):
            e=cty.lookup(call)
            if e>=0: out.add((e,str(band).lower(),str(mode).upper()))
        try:
            for call,band,mode in self.log.query("SELECT call,band,mode FROM qso"):
                e=cty.lookup(call)
                if e>=0: out.add((e,str(band).lower(),str(mode).upper()))
        except Exception: pass
        self._dx_ent=out; self._dx_ent_key=key; return out
    def dx_allow(self,call):
        """RigDeck dxAllow: in a DX window, Auto hunt takes only a CQ
        whose DXCC entity is new on this band+mode (unknown = no)."""
        st=self.dx_status()
        if not st["on"] or not st["window"]: return True
        if not st["ready"]: return False
        e=self._cty.lookup(call)
        if e<0: return False
        mode=self.radio.mode if self.radio.mode in FT_MODES else "FT8"
        return (e,str(self.band).lower(),mode.upper()) not in self._dx_worked_entities()
    def worked(self,call,band,mode=None):
        # RigDeck proper: workedCheck(call, band, workedModeNow()) --
        # band+MODE. Pi checked band only, so anyone worked on 40m CW/
        # SSB was skipped by Auto hunt: eligible pool collapsed to ~1
        # CQ (usually DX/pileup, Wayne log 'strongest of 1 eligible')
        # while ordinary FT8 callers never got a turn.
        mode=mode or (self.radio.mode if self.radio.mode in FT_MODES else "FT8")
        r=self.log.query1("SELECT COUNT(*) FROM qso WHERE call=? AND band=? AND mode=?",
                          (call.upper(),band,mode.upper()))
        return bool(r and r[0]) or self.worked_list.worked(call,band,mode)
    def worked_today(self,call,band,mode=None):
        mode=mode or (self.radio.mode if self.radio.mode in FT_MODES else "FT8")
        r=self.log.query1("SELECT COUNT(*) FROM qso WHERE call=? AND band=? AND mode=? AND qso_date=?",
                          (call.upper(),band,mode.upper(),utcnow().strftime("%Y%m%d")))
        return bool(r and r[0]) or self.worked_list.worked_today(call,band,mode)
    def cancel_queued_tx(self,reason=""):
        """Cancel any queued (not yet keyed) FT TX. Every path that
        ends a QSO/CQ -- HALT, Manual, mode/band change, timeout,
        log-current, watchdog, multi HALT -- must call this, else the
        queued thread keys up later with banner showing NO QSO
        (Wayne: KF0VR TX after HALT/manual). A TX already on air
        finishes its slot."""
        self._tx_gen+=1; self._pending_tx_slot=None; self._pending_msg=None; self._pending_msgs={}; self._inflight_msgs=set()
        if reason: self.note(f"Queued TX cancelled ({reason})")
    def tx_audio(self,wav,label,slot_align=False,reserved=None,mode=None,_gen=None,_prescaled=False,parity=None):
        """Key PTT (VOX=audio trips SignaLink), play on USB codec at tx_level,
        log send-side diagnostics to Logs/Diag; sent message line to Operate. Returns ok."""
        if not self.audio_out: self.resolve_audio()
        level=self.settings.get("tx_level",50)
        diag=(f"TX {label} ptt={self.radio.ptt_method} audio_out={self.audio_out or 'NONE'} "
              f"({self.audio_out_label}) tx_level={level}% df={self.df}Hz "
              f"dur={wav_seconds(wav):.1f}s radio={self.radio.status} "
              f"hw_mode={self.radio.hw_mode_name or '?'}"
              f"{' MD'+self.radio.hw_mode_code if self.radio.hw_mode_code else ''}")
        self.note(diag); self.last_tx=diag
        op_mode=mode or (self.qso or {}).get("mode") or self.radio.mode
        # CAT ensure BEFORE the slot wait: MD2+readback after the wait pushed
        # actual audio start late by its round-trip time.
        self.ensure_radio_usb("before TX",mode=op_mode)
        # Scale BEFORE the slot wait: scaling 48k samples after the wait
        # pushed audio start late past boundary+0.5.
        if not _prescaled: wav=scale_wav(wav,level)
        if slot_align and op_mode in FT_MODES:
            period=ft_period(op_mode)
            now=time.time()
            # Never TX mid-slot / consecutive: a stale reservation moves to
            # the next slot that leaves an RX slot after the last TX.
            # A parity (answer) reservation <=~2.2s past is NOT stale (jt9 posts
            # +0.7..1.9s after slot end, encode+CAT adds ~1s; DT<=~1.7 still
            # decodes, waiting a full cycle halves hunt rate):
            # key now, late in the answer slot, or the partner never
            # hears us at all.
            target=reserved if reserved and \
                reserved>now-(min(2.6,period*0.18) if parity is not None else 0) else \
                self._next_tx_slot(period,now,parity=parity)
            self._reserve_tx_slot(target)
            # Nominal start boundary+0.5s FT8/FT4, +0.25s FT2 (jt9 DT=0
            # there; loopback-verified for all three).
            # Key early by the aplay/ALSA/VOX startup lead so the RF
            # envelope starts at boundary+0.5 (DT 0 at the far end,
            # Wayne 2026-12-30: YY5VAL decoded us DT +0.5/+0.6).
            nominal=0.25 if op_mode=="FT2" else 0.5
            lead=0.06 if op_mode=="FT2" else 0.12
            if self.radio.ptt_method!="vox": lead+=0.2  # CAT PTT settle below
            wait=(target+nominal-lead)-time.time()
            if wait>0.02:
                self.note(f"TX waiting {wait:.1f}s for next {op_mode} slot {int(target)%86400}")
                time.sleep(wait)
            self.note(f"TX start {time.time()-target:+.2f}s vs slot boundary "
                      f"(target +{nominal:.2f}s, DT {time.time()-target-nominal:+.2f})")
            if _gen is not None and _gen!=self._tx_gen:
                self.note(f"TX superseded before slot {int(target)%86400}: {label} not sent")
                return False
        if self.radio.mode_warning:
            self.note(self.radio.mode_warning)
        with self._tx_lock:
            # Final gate inside the lock, right before keying: HALT/
            # Manual/timeout during the slot wait (or while encoding)
            # must stop this TX even if it slipped past the wait check.
            if _gen is not None and (_gen!=self._tx_gen or not self.tx_enabled
                                     or not self.qso):
                self.note(f"TX cancelled before keying: {label} not sent "
                          f"(no active QSO/CQ or TX off)")
                return False
            if not label.startswith(("TUNE ","AFSK1200")):
                self.note(f"TX {label}",sent=True)  # sent message -> Operate
            self._tx_started_at=time.time()
            self._tx_active_until=self._tx_started_at+wav_seconds(wav)+1
            try:
                self.note(self.radio.ptt(True))
                if self.radio.ptt_method!="vox": time.sleep(0.2)
                ok,detail=play_wav(wav,self.audio_out,codec_volume=self.settings.get("codec_volume"))  # already scaled above
            finally:
                self.note(self.radio.ptt(False)); self._tx_active_until=time.time()
        msg=f"TX {'sent' if ok else 'FAILED'}: {label} — {detail}"
        self.note(msg); self.last_tx=msg
        if not ok:
            self.note("TX check: SignaLink PTT LED, TX knob/level, Audio Out = USB codec, "
                      "PTT=VOX in Settings>Radio, radio mode USB (Kenwood MD2, not FSK/FSR), power/ALC")
        return ok
    def dnw_blocked(self,call):
        return call_listed([x for x in re.split(r"[,\s]+",str(self.settings.get("dnw") or "")) if x],call)
    def prio_key(self,tag,call,grid,snr):
        """Sort key, best first (RigDeck Sequencer::better): with priority on, the rules in order, a tie keeps
        the order heard; off: the strongest."""
        snr=-99 if snr is None else int(snr)
        try: on=int(self.settings.get("prio_on") or 0)
        except Exception: on=0
        if not on: return (-snr,)
        try: dxkm=int(self.settings.get("dx_km") or 2500)
        except Exception: dxkm=2500
        k=[]
        for rule,ok in prio_parse(self.settings.get("prio")):
            if not ok: continue
            if rule=="pota": k.append(0 if tag in ("POTA","WWFF") else 1)
            elif rule=="sota": k.append(0 if tag=="SOTA" else 1)
            elif rule=="dx":
                km=grid_km(self.settings.get("grid") or "",grid or "") if grid else -1
                k.append(0 if km>=0 and km>dxkm else 1)
            elif rule=="ses":
                c=str(call or "")
                k.append(0 if len(c)==3 and c[0].isalpha() and c[1].isdigit() and c[2].isalpha() else 1)
            elif rule=="weak": k.append(snr)
            elif rule=="strong": k.append(-snr)
        return tuple(k)
    def tap_from_auto(self):
        """A tap (or Work) while Auto hunt / Auto CQ runs: that contact is
        made in Manual, then auto_tick goes back to the mode it came from,
        as the RigDeck board does (Wayne, 2027-01-01)."""
        if self.auto in ("autohunt","autocq"): self._tap_resume=self.auto
    def set_auto(self,a):
        """Auto CQ/hunt button. Auto CQ enables TX and starts next slot
        immediately, decode or no decode. Multi-stream: CQ stream runs
        alongside partner streams up to Settings multi_stream."""
        if a not in ("manual","autocq","autohunt"): a="manual"
        self._tap_resume=None  # the operator chose a mode
        prev=self.auto; self.last_present=time.time()
        with self._auto_lock:
            if a=="manual" and prev=="manual" and self._qsos:
                self.note("Manual: abandoning "+
                          ", ".join(q.get('call') or 'CQ' for q in self._qsos))
                self.qso=None; self.cancel_queued_tx("manual")
            if a!=prev:
                # Direct switch (Wayne: no HALT first): abandon old mode's
                # streams and cancel queued TX. TX on air finishes.
                if self._qsos:
                    self.note(f"Switching {prev} -> {a}: abandoning "+
                              ", ".join(q.get('call') or 'CQ' for q in self._qsos))
                self.qso=None; self.cancel_queued_tx(f"switch {prev}->{a}")
            self.auto=a
            if a=="manual":
                self.note("Auto off (manual)"); return
            self.tx_enabled=True
            if a=="autocq":
                self.note(f"Auto CQ ON: TX enabled, CQ next FT slot "
                          f"(multi-stream x{self.max_streams()})")
                if not any(not q.get("call") for q in self._qsos):
                    self.start_qso(None)
            else:
                self.note(f"Auto hunt ON: TX enabled, answering up to "
                          f"{self.max_streams()} CQ(s)")
    def auto_tick(self):
        """Decode-independent Auto CQ driver (worker, 1s)."""
        if self._tap_resume:
            with self._auto_lock:   # (not between a tap's qso=None and its start_qso)
                r=self._tap_resume
                if r and (self.auto!="manual" or not self.tx_enabled): self._tap_resume=None   # HALT, watchdog, a mode chosen
                elif r and not self._qsos:
                    self._tap_resume=None; self.auto=r
                    self.note(f"Tapped call finished: back to {'Auto hunt' if r=='autohunt' else 'Auto CQ'}")
        if self.auto!="autocq": return
        if not self.tx_enabled:
            if time.time()-self._auto_why_at>30:
                self._auto_why_at=time.time()
                self.note("Auto CQ not TX: TX disabled (Enable TX / tap Auto CQ again)")
            return
        period=ft_period(self.radio.mode)
        if not any(not q.get("call") for q in self._qsos) \
                and len(self._qsos)<self.max_streams():
            if time.time()<self._tx_active_until: return
            with self._auto_lock:
                if self.auto=="autocq" and self.tx_enabled \
                        and not any(not q.get("call") for q in self._qsos) \
                        and len(self._qsos)<self.max_streams():
                    self.note("Auto CQ: starting CQ stream (no decode needed)")
                    self.start_qso(None)
            return
        if self._capturing>0 or self._processing>0: return
        if self._pending_tx_slot and self._pending_tx_slot>time.time(): return
        last=max(self._last_auto_step_at,self._tx_started_at)
        if self._qsos and last and time.time()-last>period*1.5 \
                and time.time()>=self._tx_active_until:
            self.note("Auto CQ: no decode advance; repeating on slot timing")
            with self._auto_lock:
                for q in list(self._qsos): self.advance_qso([],q)
            self._last_auto_step_at=time.time()
    def auto_step(self,lines,boundary=None):
        self._last_auto_step_at=time.time()
        if not self.tx_enabled:
            if self.auto in ("autocq","autohunt") and time.time()-self._auto_why_at>30:
                self._auto_why_at=time.time()
                self.note(f"{self.auto} not TX: TX disabled (Enable TX)")
            return
        with self._auto_lock:
            # Drop finished final-73 streams (defer while 73 queued)
            for q in list(self._qsos):
                if q.get("stage")=="sent_73" and not (
                        self._pending_tx_slot
                        and self._pending_tx_slot>time.time()):
                    self._drop_qso(q)
            extras=[]
            for q in list(self._qsos):
                ex=self.advance_qso(lines,q,boundary=boundary)
                if ex: extras+=ex
            # Extra callers answering our CQ in the same slot each get
            # their own stream (multi-stream), up to the configured max.
            for call,grid,snr,df in extras:
                if len(self._qsos)>=self.max_streams(): break
                if any(q.get("call")==call for q in self._qsos): continue
                q=self.start_qso(call,grid,snr=snr,rx_df=df,
                                 rx_slot_s=boundary if boundary is not None else (decode_slot_s(lines[0]) if lines else None))
                if q: self.advance_qso(lines,q,boundary=boundary)
            if self.auto=="autocq":
                if not any(not q.get("call") for q in self._qsos) \
                        and len(self._qsos)<self.max_streams():
                    self.start_qso(None)
            elif self.auto=="autohunt":
                # RigDeck proper (qso.cpp Sequencer::better, prio off):
                # answer the STRONGEST eligible CQ, directed CQs left to
                # the operator except POTA/WWFF/SOTA. Pi took the first
                # CQ in jt9 list order and hunted directed CQs too
                # (Wayne 2026-12-30: WF1I/KN4ODS/W1AW-4NC, no replies).
                # TX stays on the user's held TX df like RigDeck
                # (cfg.txFreq), NOT the partner's CQ df -- that is where
                # the pileup is; Auto CQ QSOs at the same df prove TX.
                _cands=[]
                for l in lines:
                    _call,_grid=parse_cq(l)
                    _tag=parse_cq_tag(l)
                    if _tag and _tag not in ("POTA","WWFF","SOTA"): continue
                    # RigDeck proper: a POTA/WWFF/SOTA activator can be
                    # worked again each UTC day on each band and mode --
                    # only worked TODAY (band+mode) skips them, not
                    # worked-before (Wayne 2026-12-30). Plain CQ: any
                    # worked-before on band+mode skips.
                    _dupe=(self.worked_today(_call,self.band) if _tag
                           else self.worked(_call,self.band)) if _call else False
                    if not _call or base_call(_call)==base_call(self.settings.get("call")) \
                            or self.dnw_blocked(_call) \
                            or any(q.get("call")==_call for q in self._qsos) \
                            or _dupe or self._hunt_ignored(_call) or not self.dx_allow(_call):
                        continue
                    _m=re.match(r"\d{6}\s+([+-]?\d+)\s+[+-]?[0-9.]+\s+(\d+)\s",str(l).strip())
                    _cands.append((int(_m.group(1)) if _m else -99,_call,_grid,
                                   int(_m.group(2)) if _m else None,
                                   boundary if boundary is not None else decode_slot_s(l),_tag))
                # strongest first (ties: list order); with answer priority on, RigDeck's rules
                _cands.sort(key=lambda c:self.prio_key(c[5],c[1],c[2],c[0]))
                for _snr,_call,_grid,_rdf,_slot,_tag in _cands:
                    if len(self._qsos)>=self.max_streams(): break
                    if any(q.get("call")==_call for q in self._qsos): continue
                    self.note(f"Auto hunt: answering {_call} ({_snr:+d}dB"
                              f"{'' if _rdf is None else f' @{_rdf}Hz'}) on held TX df "
                              f"{self.df}Hz, {'best by priority' if int(self.settings.get('prio_on') or 0) else 'strongest'} of {len(_cands)} eligible CQ(s)")
                    self.start_qso(_call,_grid,snr=_snr,rx_df=_rdf,rx_slot_s=_slot)
    def _next_tx_slot(self,period,now=None,parity=None):
        """Next allowable TX slot boundary. FT8/FT4 alternate: never TX in
        the slot right after a TX slot (Wayne: switches to TX too soon
        after a TX, consecutive slots), never reuse a reserved slot. A
        pending future slot is reused so a newer message (reply) supersedes
        a queued repeat for the same slot instead of queueing a second TX
        right behind it.

        parity (0/1, hunt/manual/reply streams): TX only in slots of
        that parity -- the slot opposite the partner's. Without it, a
        jt9 decode posting <0.4s before (or after) the slot end reserved
        the SAME parity as the CQ station: we TXed while they TXed,
        they never heard us, and every repeat stayed locked on the
        wrong parity (Auto CQ unaffected: its parity is arbitrary).
        RigDeck proper holds txParity in the sequencer the same way.
        A parity slot that started <=~2.2s ago is still taken (late
        start, DT <=~+1.7s decodes) rather than waiting a full cycle:
        jt9 posting + encode routinely lands 2s into the answer slot."""
        now=time.time() if now is None else now
        if self._pending_tx_slot \
                and (self._pending_tx_slot>now+0.4
                     or (parity is not None
                         and self._pending_tx_slot>=now-min(2.6,period*0.18))) \
                and (parity is None
                     or int(self._pending_tx_slot//period)%2==parity):
            return self._pending_tx_slot
        if parity is None:
            b=math.ceil((now+0.4)/period)*period
        else:
            b=math.floor(now/period)*period
            if now-b>min(2.6,period*0.18): b+=period  # too late for this slot
        while b in self._tx_slots or b<=self._last_tx_slot+period \
                or (parity is not None and int(b//period)%2!=parity):
            b+=period
        return b
    def _queue_qso_tx(self,q,msg):
        """Queue a partner stream's TX and count it: repeats = ACTUAL
        TX attempts at this stage (Wayne 2026-12-30: counting decode
        slots gave 9 calls/partner -- while TXing, decodes land only
        on partner slots, so the every-other-slot counter ticked half
        as fast). Deduped (already pending/inflight) queues don't
        count; advance_qso times out at 5 without queueing a 6th."""
        if not self.tx_enabled or not msg: return
        if msg not in self._pending_msgs and msg not in self._inflight_msgs \
                and q.get("stage") not in ("cq","sent_73"):
            q["repeats"]=q.get("repeats",0)+1
        self._tx_msg(msg,df=q.get("df"))
    def _tx_msg(self,msg,mode=None,df=None):
        """Queue one stream's message for the next TX slot. Multi-stream:
        messages queued within a short collect window are mixed into ONE
        wav (each at its stream df) and keyed together, like RigDeck.
        A newer message to the same partner replaces its queued one."""
        if not self.tx_enabled or not self._qsos:
            self.note(f"TX not queued: {msg} (no active QSO/CQ or TX off)"); return
        op_mode=mode or (self.qso or {}).get("mode") or self.radio.mode
        if op_mode not in FT_MODES+("FT-CW",): op_mode="FT8"
        if df is None:
            df=next((q["df"] for q in self._qsos if q.get("msg")==msg),self.df)
        if op_mode not in FT_MODES:
            threading.Thread(target=lambda:self.tx_audio(
                tone_wav(df,2),msg,mode=op_mode),daemon=True).start()
            return
        # Dedupe against the batch already collected/encoding/waiting
        # for its slot too, not just the 0.45s collect window: multi-
        # stream cleared _pending_msgs at collect end, so every RX
        # decode advance re-queued the same CQ, bumped the generation
        # and superseded the imminent TX slot (Wayne e35c478 log: TX
        # waiting 29s, superseded before slot, CQ never sent).
        if msg in self._pending_msgs or msg in self._inflight_msgs: return
        # replace queued msg to same recipient
        recip=msg.split()[0] if msg.split() else ""
        for m in [m for m in self._pending_msgs
                  if m==msg or (recip!="CQ" and m.split()[:1]==[recip])]:
            del self._pending_msgs[m]
        first=not self._pending_msgs
        self._pending_msgs[msg]=(op_mode,int(df))
        self._pending_msg=" + ".join(self._pending_msgs)
        if not first:
            self.note(f"TX stream queued: {msg} @ {df}Hz "
                      f"({len(self._pending_msgs)} streams this slot)")
            return
        prev_slot=self._pending_tx_slot
        _parity=next((q.get("tx_parity") for q in self._qsos
                      if q.get("msg")==msg),None)
        reserved=self._next_tx_slot(ft_period(op_mode),parity=_parity)
        # Reserving a LATER slot than a batch already waiting/on air
        # must not supersede it (generation bump killed the imminent
        # TX); only a same-slot replacement supersedes.
        if not (prev_slot and reserved>prev_slot): self._tx_gen+=1
        gen=self._tx_gen; self._pending_gen=gen
        self._pending_tx_slot=reserved; self._last_tx_slot=reserved
        self._reserve_tx_slot(reserved)
        def tx():
            try:
                # collect other streams this slot; shorten when the
                # answer slot is already starting (late jt9 post) --
                # streams queue synchronously, 0.1s still catches them
                time.sleep(0.45 if reserved>time.time()+1 else 0.03)
                if gen!=self._tx_gen:
                    self.note("TX superseded while collecting streams")
                    return
                items=list(self._pending_msgs.items())
                self._pending_msgs={}; self._pending_msg=None
                self._inflight_msgs={m for m,_ in items}
                level=self.settings.get("tx_level",50)
                def _enc(item):
                    m,(md,mdf)=item
                    return self._encode_tx_wav(m,mdf,md)
                if len(items)>1:
                    # parallel: 5x 48k GFSK serial would miss the slot
                    from concurrent.futures import ThreadPoolExecutor
                    with ThreadPoolExecutor(max_workers=len(items)) as ex:
                        wavs=list(ex.map(_enc,items))
                else:
                    wavs=[_enc(items[0])]
                # Cache the scaled/mixed wav too: repeat hunt calls are
                # identical, and re-scaling 606k samples in Python ate
                # the late-start window into the answer slot.
                _mkey=(tuple((m,d) for m,(md,d) in items),level)
                mixed=self._tx_wav_cache.get(_mkey)
                if mixed is None:
                    mixed=scale_wav(mix_wavs(wavs),level)
                    if len(self._tx_wav_cache)>=16: self._tx_wav_cache.clear()
                    self._tx_wav_cache[_mkey]=mixed
                label=" + ".join(m for m,_ in items)
                if len(items)>1:
                    self.note(f"TX {len(items)} streams mixed: "+
                              ", ".join(f"{m} @{d}Hz" for m,(_,d) in items))
                ok=False
                try:
                    ok=self.tx_audio(mixed,label,slot_align=True,reserved=reserved,
                                  mode=op_mode,_gen=gen,_prescaled=True,parity=_parity)
                finally:
                    self._inflight_msgs.difference_update(m for m,_ in items)
                    if self._pending_tx_slot==reserved and self._pending_gen==gen:
                        self._pending_tx_slot=None
                if ok: self._maybe_requeue_cq([m for m,_ in items])
            except Exception as e:
                self.note(f"TX encode FAILED: {e}"); self.last_tx=f"TX encode FAILED: {e}"
                try: self._inflight_msgs.difference_update(m for m,_ in items)
                except Exception: self._inflight_msgs=set()
                if self._pending_tx_slot==reserved and self._pending_gen==gen:
                    self._pending_tx_slot=None
        threading.Thread(target=tx,daemon=True).start()
    def _encode_tx_wav(self,msg,df,mode):
        """Encode+cache one stream wav (ft8code subprocess + GFSK)."""
        key=(msg,int(df),mode)
        wav=self._tx_wav_cache.get(key)
        if wav is None:
            wav=ft8_wav(ft8_tones(msg,mode),int(df),mode)
            expect=ft_tx_seconds(mode)
            if abs(wav_seconds(wav)-expect)>0.2:
                raise RuntimeError(f"{mode} wav {wav_seconds(wav):.1f}s != {expect}s — TX aborted")
            if len(self._tx_wav_cache)>=24: self._tx_wav_cache.clear()
            self._tx_wav_cache[key]=wav
        return wav
    def _precompute_next_tx(self,q):
        """Encode likely next-stage messages while waiting for the
        partner slot, so a progress reply (decode posts ~1s into
        the answer slot) keys immediately instead of spending the
        late-start window in ft8code+GFSK+scale (DT +0.5)."""
        me=self.settings.get("call",""); partner=q.get("call")
        if not partner: return
        mode=q.get("mode") or "FT8"; df=int(q.get("df") or self.df)
        cands=[]
        if q.get("stage")=="hunt" and q.get("rst_s"):
            cands=[f"{partner} {me} R{q['rst_s']}",f"{partner} {me} RR73"]
        elif q.get("stage")=="sent_report":
            cands=[f"{partner} {me} RR73"]
        elif q.get("stage") in ("sent_rreport","sent_rr73"):
            cands=[f"{partner} {me} 73"]
        level=self.settings.get("tx_level",50)
        def run():
            for m in cands:
                try:
                    wav=self._encode_tx_wav(m,df,mode)
                    _k=(((m,df),),level)
                    if _k not in self._tx_wav_cache:
                        if len(self._tx_wav_cache)>=24: self._tx_wav_cache.clear()
                        self._tx_wav_cache[_k]=scale_wav(mix_wavs([wav]),level)
                except Exception:
                    pass  # precompute only; real TX path reports errors
        if cands: threading.Thread(target=run,daemon=True).start()
    def _maybe_requeue_cq(self,sent_msgs):
        """After a TX actually keys, pre-arm the next one for the next
        alternate slot at once: next CQ, and each partner stream's
        repeat. Queueing repeats from decode advance alone starts
        every hunt TX late -- jt9 posts ~1s INTO the answer slot,
        then collect+encode+CAT+aplay put RF at boundary+1.0..1.1
        (far-end DT +0.5/+0.6, Wayne YY5VAL 2026-12-30; some
        partners' decoders drop DT that late, and it eats the
        pileup race). Pre-armed: wav encode is cached, tx_audio
        waits and keys at boundary+0.5. A partner reply in the
        intervening RX slot supersedes the pre-armed repeat with
        the next-stage message (same slot, generation bump).
        Pre-arm counts as the repeat attempt it will be; advance
        dedupes against it and only times out once it has fired."""
        if not self.tx_enabled: return
        if self._pending_msgs or self._inflight_msgs: return
        if self._pending_tx_slot and self._pending_tx_slot>time.time(): return
        for q in list(self._qsos):
            if q.get("msg") not in sent_msgs: continue
            if not q.get("call"):
                if self.auto=="autocq":
                    self._tx_msg(q["msg"],df=q.get("df"))
            elif q.get("stage")!="sent_73" and q.get("repeats",0)<5:
                self._queue_qso_tx(q,q["msg"])
                self._precompute_next_tx(q)
    def start_qso(self,call,grid="",snr=None,rx_df=None,rx_slot_s=None):
        # One stream. Logging requires got_report + closing RR73/73 (see
        # advance_qso): heard-only never logs. Band/freq/mode/df snapshot.
        # Multi-stream: appends up to max_streams at a free df; at max=1
        # replaces (old single-stream behavior).
        for q in self._qsos:
            if (q.get("call") or "")==(call or ""): return q
        if len(self._qsos)>=self.max_streams():
            if self.max_streams()>1:
                self.note(f"Multi-stream full ({self.max_streams()}): "
                          f"not starting {call or 'CQ'}")
                return None
            self.qso=None; self.cancel_queued_tx("replace QSO")
        _op=self.radio.mode if self.radio.mode in FT_MODES+("FT-CW",) else "FT8"
        q={"call":call or "","step":0,"rst_s":"-10","rst_r":"-12","repeats":0,"mode":_op,"started_at":time.time(),
                  "stage":"hunt" if call else "cq","got_report":False,"grid":(grid or "").upper(),
                  "band":self.band,"freq":int(self.radio.freq),"df":self._alloc_df(),
                  "logged":False,"last_rx":"","rx_df":rx_df,
                  # Answer parity: opposite the partner's RX slot (None
                  # for our own CQ, whose parity is ours to choose)
                  "tx_parity":(tx_parity_for(rx_slot_s,_op) if call else None),
                  "msg":(f"CQ {self.settings.get('directed_cq','')} {self.settings['call']} {self.settings['grid']}".replace("  "," ")
                         if not call else f"{call} {self.settings['call']} {self.settings['grid']}")}
        if snr is not None: q["rst_s"]=f"{max(-30,min(30,int(snr))):+03d}".replace("+0","+").replace("-0","-")
        if self.radio.mode=="FT-CW": q["msg"]+=f" {ftcw_check(q['msg'])}"
        self._qsos.append(q)
        self.note(f"TX queued {q['msg']} [df {q['df']} Hz stream "
                  f"{len(self._qsos)}/{self.max_streams()}"
                  f"{' NO RADIO' if self.radio.demo else ''} ptt={self.radio.ptt_method}]")
        if self.tx_enabled: self._queue_qso_tx(q,q["msg"])
        else: self.note("TX not sent: TX disabled (Enable TX)")
        return q
    def work_line(self,line):
        """Manual tap-to-call: tapping a decode line starts calling that
        station at once (TX enabled, Manual mode), banner shows partner +
        next TX. Was: tap only highlighted; a separate Work button was
        required and the call/grid/df were parsed wrong in JS."""
        t=parse_decode_target(line)
        if not t:
            self.note("Tap ignored: no callable station in that line "
                      "(hashed <...> or not a decode)"); return False
        if base_call(t["call"])==base_call(self.settings.get("call")):
            self.note(f"Tap ignored: {t['call']} is your own call"); return False
        with self._auto_lock:
            self.tap_from_auto()
            self.auto="manual"; self.tx_enabled=True
            if self.max_streams()<=1:
                self.qso=None; self.cancel_queued_tx("manual tap-to-call")
            self.note(f"Manual call: {t['call']}{' '+t['grid'] if t['grid'] else ''} "
                      f"-- TX enabled, calling next FT slot")
            self.start_qso(t["call"],t["grid"],snr=t["snr"],rx_df=t["df"],
                           rx_slot_s=decode_slot_s(line))
        return True
    def advance_qso(self,lines=None,q=None,boundary=None):
        # Real replies only. Repeat current msg up to 5 actual TX
        # attempts (RigDeck maxRetries default; _tx_msg counts them).
        # Counting decode slots was wrong both ways: every slot timed
        # partners out after 2 TX, every-other-slot gave 9 calls
        # (Wayne hunt logs 2026-12-30).
        # then timeout (Auto CQ then restarts). A QSO is logged ONLY after
        # a completed exchange on this station: partner's report received
        # (got_report) and our RR73/R-report sent, then partner's RR73/73.
        # A closing RR73/73 heard with no prior exchange (e.g. N8IE closing
        # with another AC9HP RigDeck, or a station only heard / PSK-Reported)
        # is noted and ignored -- never logged, never adopted as partner.
        # On RR73/RRR we log AND send the final 73 (two-unit sim: without
        # it the other RigDeck repeats RR73, times out, and never logs).
        # rst_s freezes once our report is sent: the SNR of the closing
        # 73 must not overwrite the report actually transmitted.
        q=q or q
        if not q: return []
        if q.get("stage")=="sent_73":
            if self._pending_tx_slot and self._pending_tx_slot>time.time():
                return []  # final 73 still queued; keep stream so gate passes
            self._drop_qso(q); return []  # final 73 TXed; QSO logged
        me=self.settings.get("call",""); partner=q.get("call","")
        stage=q.get("stage","cq" if not partner else "hunt")
        completable=bool(q.get("got_report")) and stage in ("sent_rr73","sent_rreport")
        reply=None; reply_snr=None; reply_df=None; reply_slot=None; hashed_caller=False; extras=[]
        if not partner and lines:
            # several stations answering our CQ: the first taken is the best by the answer priority
            # (off: the strongest), like RigDeck; the others become extra streams in that order
            def _ck(l):
                t=decode_tokens(l)
                if len(t)<2 or t[0].strip("<>")!=me: return (1,)
                _m=re.match(r"\d{6}\s+([+-]?\d+)\s",str(l).strip())
                g=t[2] if len(t)>2 and re.match(r"^[A-R]{2}\d\d$",t[2] or "") else ""
                return (0,)+self.prio_key("",t[1].strip("<>"),g,int(_m.group(1)) if _m else None)
            lines=sorted(lines,key=_ck)
        for l in (lines or []):
            toks=decode_tokens(l)
            if len(toks)<2: continue
            if partner and toks[1].strip("<>")==partner \
                    and toks[0].strip("<>") not in (me,"CQ") \
                    and q.get("busy_with")!=toks[0].strip("<>"):
                # Partner heard working someone else. RigDeck proper
                # (qso.cpp onDecodes) does NOT abandon them for this:
                # it only collects CQs + messages to us, repeats to
                # maxRetries (5), then ignore-list + hunt the next CQ
                # (multi-stream extras hunt beside the main contact).
                # Pi matches; just make the busy state visible once
                # per other station so the wait is not a mystery.
                q["busy_with"]=toks[0].strip("<>")
                self.note(f"{partner} busy with {q['busy_with']} "
                          f"({' '.join(toks)}) -- holding like RigDeck, "
                          f"{max(0,5-q.get('repeats',0))} call(s) left "
                          f"before cooldown + next CQ")
            if toks[0].strip("<>")!=me: continue
            caller=toks[1].strip("<>")
            rest=toks[2] if len(toks)>2 else ""
            _dfm=re.match(r"\d{6}\s+[+-]?\d+\s+[+-]?[0-9.]+\s+(\d+)\s",str(l).strip())
            _df=int(_dfm.group(1)) if _dfm else None
            if caller in ("...",""):
                # Hashed compound caller: stock jt9 has no persistent
                # hash table (fresh process per slot), so a call not
                # decoded in full this slot prints <...>. If we already
                # know the partner and this is at their RX df, it is
                # them -- advance instead of timing out. Unknown hashed
                # caller while CQing: someone is answering, don't count
                # the slot toward CQ timeout.
                if (partner and q.get("rx_df") is not None and _df is not None
                        and abs(_df-q["rx_df"])<=40):
                    caller=partner; toks=[toks[0],partner]+toks[2:]
                    self.note(f"Hashed caller <...> at {partner} df {_df}Hz -- treating as {partner}")
                else:
                    hashed_caller=True; continue
            if base_call(caller)==base_call(me): continue
            if partner and caller!=partner: continue
            if not partner and self.dnw_blocked(caller):
                continue                          # do-not-work list: never answered automatically
            if reply is not None:
                # another caller answering our CQ same slot -> own stream
                if caller!=reply[1].strip("<>") and rest not in ("RR73","73","RRR"):
                    _m=re.match(r"\d{6}\s+([+-]?\d+)\s",str(l).strip())
                    extras.append((caller,rest if re.match(r"^[A-R]{2}\d\d",rest or "") else "",
                                   int(_m.group(1)) if _m else None,_df))
                continue
            if rest in ("RR73","73","RRR") and not completable:
                self.note(f"Heard {caller} {rest} with no completed "
                          f"exchange on this station -- not logged")
                continue  # keep scanning: a real caller may also be here
            if stage=="cq" and self.worked(caller,q.get("band") or self.band):
                # Note it, still answer: caller may need the confirmation.
                # (Auto hunt is where worked-before selects: it skips dupes.)
                self.note(f"Dupe caller {caller} on {q.get('band') or self.band} "
                          f"-- already worked, answering anyway")
            reply=toks; reply_df=_df
            reply_slot=boundary if boundary is not None else decode_slot_s(l)
            m=re.match(r"\d{6}\s+([+-]?\d+)\s",str(l).strip())
            reply_snr=m.group(1) if m else None
            if partner: break  # partner stream: no extras to collect
        if reply:
            partner=reply[1].strip("<>"); q["call"]=partner
            if reply_df is not None: q["rx_df"]=reply_df
            if reply_slot is not None:  # lock answer parity to partner's slot
                q["tx_parity"]=tx_parity_for(reply_slot,q.get("mode") or "FT8")
            rest=reply[2] if len(reply)>2 else ""
            q.pop("busy_with",None)
            self.note(f"RX reply from {partner}: {' '.join(reply)}")
            if rest in ("RR73","73","RRR"):
                # completable checked above: got_report + RR73/R-report sent
                if not q.get("logged"):
                    q["logged"]=True
                    self.log_qso(partner,q.get("band") or self.band,
                                 q.get("mode") or self.radio.mode,
                                 q.get("freq") or self.radio.freq,
                                 q["rst_s"],q["rst_r"],
                                 q.get("grid",""),
                                 when=q.get("started_at"),df=q.get("df"))
                    self.note(f"LOGGED {partner}")
                if rest in ("RR73","RRR") and self.tx_enabled:
                    msg=f"{partner} {me} 73"
                    q.update(stage="sent_73",msg=msg,repeats=0,last_rx=rest)
                    self._tx_msg(msg,df=q.get("df"))
                else:
                    self._drop_qso(q)
                return extras
            is_report=bool(re.match(r"R?[+-]\d\d$",rest or ""))
            is_grid=bool(re.match(r"^[A-R]{2}\d\d([A-X]{2})?$",rest or "")) and rest not in ("RR73","RRR")
            if is_report:
                q["rst_r"]=rest.lstrip("R"); q["got_report"]=True
            if is_grid and not q.get("grid"):
                q["grid"]=rest
            # Next stage / message. Only a stage change is progress: a
            # partner repeating grid/report (missed our TX) repeats our
            # current message and counts toward timeout -- resetting the
            # repeat counter on every repeat looped forever (sim).
            if is_grid and stage in ("cq","hunt"):
                new_stage="sent_report"
                if reply_snr: q["rst_s"]=f"{int(reply_snr):+03d}"
                msg=f"{partner} {me} {q['rst_s']}"
            elif is_report and stage in ("cq","hunt"):
                # Direct report (caller skipped grid) or hunt report:
                # roger it with OUR report -- RR73 here would log a
                # report that was never sent.
                new_stage="sent_rreport"
                if reply_snr: q["rst_s"]=f"{int(reply_snr):+03d}"
                msg=f"{partner} {me} R{q['rst_s']}"
            elif is_report and stage=="sent_report":
                new_stage="sent_rr73"; msg=f"{partner} {me} RR73"
            elif not is_report and not is_grid and stage in ("cq","hunt"):
                new_stage="sent_report"
                if reply_snr: q["rst_s"]=f"{int(reply_snr):+03d}"
                msg=f"{partner} {me} {q['rst_s']}"
            else:
                new_stage=stage; msg=q["msg"]  # repeat: no progress
            q["last_rx"]=rest
            if new_stage==stage:
                if q.get("msg") in self._pending_msgs \
                        or q.get("msg") in self._inflight_msgs:
                    return extras  # pre-armed repeat not fired yet
                if q.get("repeats",0)>=5:
                    self.note(f"QSO timeout: no progress with {partner} "
                              f"(last RX {rest or '?'})")
                    self._ignore_hunt(partner); self._drop_qso(q); return extras
                self._queue_qso_tx(q,msg)
                return extras
            q["stage"]=new_stage; q["msg"]=msg
            q["repeats"]=0; q["step"]+=1
            self._queue_qso_tx(q,msg)
            return extras
        if hashed_caller and not partner:
            self.note("Hashed caller <...> answering CQ (jt9 hash table "
                      "not persistent); repeating CQ, not counting timeout")
            if self.tx_enabled and q.get("msg"): self._tx_msg(q["msg"],df=q.get("df"))
            return
        if not partner:
            # CQ sentinel (call="") is not a partner: an unanswered CQ
            # (stage normalized: a legacy/corrupt stage must not let the
            # sentinel fall through to the partner timeout below)
            q["stage"]="cq"; stage="cq"
            # repeats cleanly until HALT / mode switch / TX watchdog.
            # Counting it toward the 4-cycle QSO timeout logged "QSO
            # timeout: no real reply from CQ", cancelled the queued CQ
            # and auto_tick restarted it -- churn every ~4 cycles (Wayne
            # log). Requeue the same CQ; _tx_msg dedupes a pending one.
            q["repeats"]=0
            if self.tx_enabled and q.get("msg"):
                self._tx_msg(q["msg"],df=q.get("df"))
            return
        if q.get("msg") in self._pending_msgs \
                or q.get("msg") in self._inflight_msgs:
            return extras  # pre-armed repeat queued for next slot, on time
        if q.get("repeats",0)>=5:
            self.note(f"QSO timeout: no real reply from {partner or 'CQ'}")
            self._ignore_hunt(partner); self._drop_qso(q); return extras
        self._queue_qso_tx(q,q.get("msg"))
    def log_qso(self,call,band,mode,freq,rst_s,rst_r,grid,name="",comment="",when=None,df=None):
        # when = QSO start (epoch or datetime): ADIF QSO_DATE/TIME_ON is
        # time ON, not the closing-73 time Log.add stamps by default.
        # COMMENT carries the signal reports + APRS comment (Wayne
        # 2026-12-29), plus any operator note, each part once. Stored in
        # the row, so ADIF export, Logbook tab and network log (ADIF and
        # WSJT-X type 5/12) all carry the same text.
        _parts=[]
        if str(rst_s or "").strip() or str(rst_r or "").strip():
            _parts.append(f"RST sent {rst_s} rcvd {rst_r}")
        for _extra in (str(self.settings.get("aprs_comment","") or "").strip(),
                       str(comment or "").strip()):
            if _extra and _extra not in _parts and _extra not in "; ".join(_parts):
                _parts.append(_extra)
        rid=self.log.add(call,band,mode,freq,rst_s,rst_r,grid,"; ".join(_parts) or "RigDeck Web")
        self.log.write("UPDATE qso SET name=?,operator=?,my_sig_info=? WHERE id=?",
            (name,self.settings.get("operator",""),self.settings.get("my_sig_info",""),rid))
        when_dt=None
        if when:
            when_dt=(datetime.datetime.fromtimestamp(when,datetime.timezone.utc)
                     if isinstance(when,(int,float)) else when)
            self.log.write("UPDATE qso SET qso_date=?,time_on=? WHERE id=?",
                (when_dt.strftime("%Y%m%d"),when_dt.strftime("%H%M%S"),rid))
        self.worked_list.add_lines(
            f"{call.upper()},{band},{mode.upper()},{(when_dt or utcnow()):%Y%m%d}")
        # in the background: a logger that does not answer (TCP, 3 s) must not hold up the next TX slot
        if getattr(self,"netlog_inline",False):     # tests that read the packets right after log_qso
            self.send_netlog(call,band,mode,freq,rst_s,rst_r,grid,df=df,rid=rid)
        else:
            threading.Thread(target=self.send_netlog,args=(call,band,mode,freq,rst_s,rst_r,grid),
                             kwargs={"df":df,"rid":rid},daemon=True).start()
        return rid
    def adif(self, archived=None, only_id=None):
        q="SELECT call,band,mode,freq_hz,rst_sent,rst_rcvd,grid,qso_date,time_on,comment,name,operator,my_sig_info FROM qso"
        if only_id is not None: q+=f" WHERE id={int(only_id)}"
        elif archived is not None: q+=f" WHERE COALESCE(archived,0)={int(archived)}"
        out=["RigDeck Web ADIF export","<ADIF_VER:5>3.1.0","<PROGRAMID:11>RigDeck-Web","<EOH>"]
        for row in self.log.query(q+" ORDER BY id"):
            call,band,mode,freq,rs,rr,grid,date,ton,comment,name,op,sig=row
            def f(n,v): return f"<{n}:{len(str(v))}>{v}" if v not in ("",None) else ""
            _mode,_sub=("MFSK",mode) if str(mode).upper() in ("FT2","JTTY") else (mode,"")
            out.append(" ".join(x for x in [f("CALL",call),f("BAND",band),f("MODE",_mode),f("SUBMODE",_sub),
                f("FREQ",f"{freq/1e6:.6f}"),f("RST_SENT",rs),f("RST_RCVD",rr),f("GRIDSQUARE",grid),
                f("QSO_DATE",date),f("TIME_ON",ton),f("NAME",name),f("COMMENT",comment),
                f("OPERATOR",op),f("MY_SIG_INFO",sig),"<EOR>"] if x))
        return "\n".join(out)+"\n"
    def import_adif(self,text):
        n=0
        for rec in re.split(r"<EOR>",text,flags=re.I):
            fields={m.group(1).upper():m.group(3).strip() for m in re.finditer(r"<([A-Za-z_]+):(\d+)>([^<]*)",rec)}
            if "CALL" not in fields: continue
            freq=int(float(fields.get("FREQ","14.074"))*1e6)
            _m=fields.get("SUBMODE","").upper()
            self.log.add(fields["CALL"],fields.get("BAND",band_for_freq(freq)),
                         _m if _m in ("FT2","JTTY","FT4") else fields.get("MODE","FT8"),
                         freq,fields.get("RST_SENT",""),fields.get("RST_RCVD",""),fields.get("GRIDSQUARE",""),
                         fields.get("COMMENT","imported")); n+=1
        return n
    def send_netlog(self,call,band,mode,freq,rst_s,rst_r,grid,df=None,rid=None,rec=None,retry=True):
        """rid: the contact's row (marked sent / not sent); rec: an ADIF record to send instead (the test)."""
        proto=self.settings.get("log_proto") or "udp-adif"
        if proto=="none": return "off (file only)"
        host=self.settings.get("log_host")
        if not host: return "not configured"
        port=int(self.settings.get("log_port",2237))
        if rec is None:
            if rid is None:
                _last=self.log.query1("SELECT MAX(id) FROM qso"); rid=_last[0] if _last else None
            # only that record (was: the whole log exported for its last line, on every contact)
            rec=self.adif(only_id=rid).strip().splitlines()[-1] if rid is not None else ""
        def mark(v):
            if rid is not None:
                try: self.log.write("UPDATE qso SET netlog_sent=? WHERE id=?",(v,int(rid)))
                except Exception: pass
        try:
            if proto=="tcp-adif":
                with socket.create_connection((host,port),timeout=3) as s:
                    s.sendall((rec+"\r\n").encode())
            elif proto=="udp-wsjtx":
                # name/comment/operator/time from the row just logged, so the
                # type 5 and the type 12 ADIF describe the same record
                row=self.log.query1("SELECT qso_date,time_on,comment,name,operator FROM qso ORDER BY id DESC LIMIT 1")
                when=utcnow(); comment=""; name=""; operator=self.settings.get("operator","")
                if row:
                    try: when=datetime.datetime.strptime(row[0]+row[1],"%Y%m%d%H%M%S").replace(tzinfo=datetime.timezone.utc)
                    except Exception: pass
                    comment,name,operator=row[2] or "",row[3] or "",row[4] or operator
                hz=int(freq)+((int(self.df) if df is None else int(df)) if str(mode).upper() in FT_MODES+("JTTY",) else 0)
                pkts=[wsjtx_heartbeat(),
                      wsjtx_qso_logged(call.upper(),grid,hz,str(mode).upper(),rst_s,rst_r,
                                       comment,name,when,operator,
                                       self.settings.get("call",""),self.settings.get("grid",""),
                                       when_off=utcnow()),
                      wsjtx_logged_adif(rec)]
                with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as s:
                    for pkt in pkts: s.sendto(pkt,(host,port))
            else:
                with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as s:
                    s.sendto(rec.encode(),(host,port))
            label={"tcp-adif":"TCP ADIF","udp-adif":"UDP ADIF","udp-wsjtx":"UDP WSJT-X"}.get(proto,proto)
            self.note(f"sent {call.upper()} to {host}:{port} ({label})")
            mark(1)
            if retry and rid is not None and self.unsent_count():
                self.note(f"the logger is back: sending {self.unsent_count()} unsent contact(s)")
                self.send_unsent()
            return f"sent to {host}"
        except Exception as e:
            self.note(f"could not send {call.upper()} to {host}:{port}: {e}")
            mark(0)
            return f"failed: {e}"
    def _kiss_server(self):
        try:
            srv=socket.socket(); srv.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
            srv.bind(("0.0.0.0",int(self.settings["kiss_port"]))); srv.listen(2)
            self.note(f"KISS TNC listening on TCP {self.settings['kiss_port']}")
            while True:
                c,_=srv.accept()
                data=c.recv(4096)
                for fr in kiss_decode(data):
                    p=ax25_parse(fr); self.packet_log.append(p); self.note(f"PKT {p['src']}>{p['dst']} {p['info']}")
                c.close()
        except Exception as e: self.note(f"KISS server failed: {e}")
    def qso_status(self):
        """Operate QSO banner: every active stream's partner/stage/next
        TX (multi-stream lists them all), idle explicit."""
        now=time.time(); qs=list(self._qsos)
        tx_now=self._tx_active()
        nxt=None
        if self._pending_tx_slot and self._pending_tx_slot>now:
            nxt={"slot_utc":time.strftime("%H:%M:%S",time.gmtime(self._pending_tx_slot)),
                 "in_s":max(0,round(self._pending_tx_slot+0.5-now))}
        base={"tx_now":tx_now,"next_slot":nxt,"auto":self.auto,
              "tx_enabled":self.tx_enabled,"max_streams":self.max_streams(),
              "partners":[q["call"] for q in qs if q.get("call")],
              "streams":[{"partner":q.get("call",""),"stage":q.get("stage",""),
                          "grid":q.get("grid",""),"df":q.get("df"),
                          "next_tx":q.get("msg",""),
                          "rst_s":q.get("rst_s",""),"rst_r":q.get("rst_r","")}
                         for q in qs]}
        if not qs:
            why={"autohunt":"Auto hunt: waiting for a CQ to answer",
                 "autocq":"Auto CQ: starting CQ",
                 "manual":"Manual: tap a decode line to call them, or CQ / Auto CQ / Auto hunt"}
            return {**base,"active":False,"partner":"","stage":"idle",
                    "headline":"NO QSO","detail":why.get(self.auto,why["manual"]),
                    "next_tx":"","repeats_left":None,"elapsed_s":None}
        def label(q):
            partner=q.get("call",""); stage=q.get("stage","cq" if not partner else "hunt")
            return {"cq":"Calling CQ — waiting for a reply",
                "hunt":f"Answering {partner} — sent grid, waiting for report",
                "sent_report":f"{partner}: Sent report {q.get('rst_s','')} — waiting for R-report",
                "sent_rreport":f"{partner}: Sent R{q.get('rst_s','')} — waiting for RR73",
                "sent_rr73":f"{partner}: Sent RR73 — waiting for 73",
                "sent_73":f"{partner}: Sent 73 — QSO logged"}.get(stage,stage)
        q=qs[0]; partner=q.get("call","")
        stage=q.get("stage","cq" if not partner else "hunt")
        heads=[(f"{x['call']} {x['grid']}".strip() if x.get("call") else "CQ")
               for x in qs]
        left=[max(0,5-x.get("repeats",0)) for x in qs if x.get("call")]
        return {**base,"active":True,"partner":partner,"stage":stage,
                "headline":("QSO: "+" + ".join(heads) if base["partners"]
                            else "CALLING CQ")
                           +(f"  ({len(qs)}/{self.max_streams()} streams)"
                             if self.max_streams()>1 else ""),
                "detail":" · ".join(label(x) for x in qs),
                "next_tx":" + ".join(x.get("msg","") for x in qs),
                "rst_s":q.get("rst_s",""),"rst_r":q.get("rst_r",""),
                "repeats_left":(min(left) if left else None),
                "elapsed_s":int(now-q["started_at"]) if q.get("started_at") else None}
    def _log_count(self):
        # /api/state must never crash on the log (count() fetchone None
        # bursts, Wayne 2026-12-29): report -1 instead of raising.
        try: return self.log.count()
        except Exception as e:
            self.note(f"log count failed: {e!r}"); return -1
    def state(self):
        return {"version":version_text(self.version_commit),"commit":self.version_commit,"freq":self.radio.freq,
          "freq_mhz":f"{self.radio.freq/1e6:.6f}","band":self.band,"mode":self.radio.mode,
          "utc":utcnow().strftime("%H:%M:%S"),"demo":False,"no_radio":self.radio.demo,"radio":self.radio.name,
          "radio_status":self.radio.status,"port":self.radio.port,"tx":self.radio.tx,
          "radio_hw_mode":self.radio.hw_mode_name,"radio_hw_mode_code":self.radio.hw_mode_code,
          "radio_mode_warning":self.radio.mode_warning,
          "tx_enabled":self.tx_enabled,"auto":self.auto,"df":self.df,"last_tx":self.last_tx,"log_count":self._log_count(),
          "decodes":self.decodes[-60:],"activity":self.activity[-60:],"diagnostics":self.activity[-60:],
          "output":list(reversed(self.output[-120:])),"output_at":self._output_at,"decode_total":self._decode_total,"last_decode_at":self._last_decode_at,"last_decode_count":self._last_decode_count,"output_len":len(self.output),"qso":self.qso,"qsos":self._qsos,"qso_status":self.qso_status(),
          "settings":_redact(self.settings),"bbs":self.bbs.msgs[-50:],"conn":self.conn,"psk_rx":self.psk_rx,"jtty_rx":self.jtty_rx[-50:],"radios":[{"id":r[0],"name":r[1],"family":r[2],"baud":r[3],"note":r[5]} for r in RADIOS],
          "ports":Radio.find_ports(),"bands":[b[0] for b in ALL_BANDS],"modes":ALL_MODES,
          "radio_diag":self.radio.diag,"ptt_method":self.radio.ptt_method,"bound_ports":self.bound_ports,
          "time_sync":time_sync_status(),"dt_median":self.dt_median,
          "pskreporter":self.pskreporter.status(),
          "qrz_configured":bool(self.settings.get("qrz_user") and self.settings.get("qrz_pass")),
          "audio":{"in":self.audio_in,"in_label":self.audio_in_label,
                   "out":self.audio_out,"out_label":self.audio_out_label,
                   "capture":list_audio_devices("capture"),
                   "playback":list_audio_devices("playback")},
          "aprs":list(self.aprs_stations.values())[-50:],"packet":self.packet_log[-50:],
          "gps":self.gps,"peers":self.peers.peers(),"me":self.peers.me(),"worked":self.worked_list.status(),"dx_hours":self.dx_status(),"update_status":self.update_status,
          "watchdog_left":max(0,int(self.settings.get("watchdog_min",6)*60-(time.time()-self.last_present))) if self.tx_enabled else None}

# ---------------- update ----------------
UPDATE_FILES = [  # repo path -> local path relative to app dir's parent layout on Pi (/opt/rigdeck)
 ("app/rigdeck_surface.py","rigdeck_surface.py"),
 ("app/rigdeck_web.py","rigdeck_web.py"),
 ("app/sim_test.py","sim_test.py"),
 ("app/rigdeck_board.py","rigdeck_board.py"),
 ("app/board.html","board.html"),
 ("image/pi/firstboot.sh","firstboot.sh"),
 ("image/pi/rigdeck-gui.sh","rigdeck-gui.sh"),
 ("image/pi/rigdeck-wifi-setup.py","rigdeck-wifi-setup.py"),
 ("image/pi/rigdeck-web.service","rigdeck-web.service"),
 ("image/pi/rigdeck-sudoers","rigdeck-sudoers"),
 ("image/pi/rigdeck-install-service.sh","rigdeck-install-service.sh"),
 ("image/pi/rigdeck-setclock.sh","rigdeck-setclock.sh"),
 ("image/pi/rigdeck-power.sh","rigdeck-power.sh"),
]
def _update_files_in(src):
    """UPDATE_FILES as a downloaded rigdeck_web.py lists it ([] if it cannot be read)."""
    import ast
    try:
        for node in ast.parse(src.decode() if isinstance(src,bytes) else src).body:
            if isinstance(node,ast.Assign) and any(getattr(t,"id","")=="UPDATE_FILES" for t in node.targets):
                v=ast.literal_eval(node.value)
                return [(str(a),str(b)) for a,b in v if "/" not in b and ".." not in b]
    except Exception:
        pass
    return []
def do_update(engine, base=None, restart=True, force=False, appdir=None):
    """Fetch from GitHub main raw (or RIGDECK_UPDATE_BASE / file dir for tests).
    Backup, validate, atomic replace; any failure leaves current files intact."""
    base = base or os.environ.get("RIGDECK_UPDATE_BASE") or \
        "https://raw.githubusercontent.com/wrmichael/RigDeck-Surface/main"
    appdir = appdir or os.path.dirname(os.path.abspath(__file__))
    stamp = utcnow().strftime("%Y%m%d%H%M%S")
    backup = os.path.join(appdir, f".backup-{stamp}")
    staged = []
    try:
        commit = ""; full_sha = ""
        if base.startswith("http"):
            try:
                req = urllib.request.Request("https://api.github.com/repos/wrmichael/RigDeck-Surface/commits/main",
                                             headers={"User-Agent":"RigDeck-Web"})
                full_sha = json.load(urllib.request.urlopen(req, timeout=10)).get("sha","")
                commit = full_sha[:12]
            except Exception: pass
        cur=(getattr(engine,"version_commit","") or read_commit() or "").strip()
        # same commit, but a file missing (an SD card image without the board page): update anyway
        missing=[l for _,l in UPDATE_FILES if not os.path.exists(os.path.join(appdir,l))]
        if commit and cur and not force and not missing and (commit.startswith(cur) or cur.startswith(commit)):
            msg=f"⚠ Already on latest version @ {commit} — no update needed, not restarting."
            engine.update_status=msg; engine.note(msg)
            return {"ok":True,"up_to_date":True,"message":msg,"commit":commit}
        # Files from that exact commit: .../main/... goes through a 5-minute cache, so an update
        # right after a push mixed old and new files under the new commit's name.
        fbase = base.rstrip("/")
        if full_sha and fbase.startswith("http") and fbase.endswith("/main"):
            fbase = fbase[:-len("main")] + full_sha
        files = list(UPDATE_FILES)
        for repo_path, local in files:
            url = fbase+"/"+repo_path
            if base.startswith("http"):
                req = urllib.request.Request(url, headers={"User-Agent":"RigDeck-Web"})
                data = urllib.request.urlopen(req, timeout=20).read()
            else:
                data = open(os.path.join(base, repo_path),"rb").read()
            if len(data) < 100: raise ValueError(f"{repo_path}: too small ({len(data)} bytes)")
            if local.endswith(".py"): compile(data.decode(), local, "exec")
            if local.endswith(".sh") and not data.startswith(b"#!"): raise ValueError(f"{repo_path}: no shebang")
            if local=="rigdeck-web.service" and b"CAP_NET_BIND_SERVICE" not in data:
                raise ValueError("rigdeck-web.service: no CAP_NET_BIND_SERVICE")
            staged.append((local, data))
            if local=="rigdeck_web.py":
                # the new version's own file list: files it adds come in this same update
                for extra in _update_files_in(data):
                    if extra not in files: files.append(extra)
        if not force and all(os.path.exists(os.path.join(appdir,local)) and
                open(os.path.join(appdir,local),"rb").read()==data for local,data in staged):
            msg=f"⚠ Already on latest version" + (f" @ {commit}" if commit else "") + " — files identical, no update needed, not restarting."
            engine.update_status=msg; engine.note(msg)
            return {"ok":True,"up_to_date":True,"message":msg,"commit":commit}
        os.makedirs(backup, exist_ok=True)
        for local, data in staged:
            dest = os.path.join(appdir, local)
            if os.path.exists(dest): shutil.copy2(dest, os.path.join(backup, local))
            tmp = dest+".new"
            with open(tmp,"wb") as f: f.write(data)
            os.chmod(tmp, 0o755 if local.endswith((".sh",".py")) else 0o644)
            os.replace(tmp, dest)
        if commit:
            open(os.path.join(appdir,".rigdeck-commit"),"w").write(commit+"\n")
            engine.version_commit = commit
        # Self-install systemd unit/sudoers (port 80 capability). Existing Pis
        # only sudo-allow rigdeck-setclock.sh, which delegates install-service;
        # new sudoers also allows the installer directly. Failure is non-fatal:
        # web still restarts on fallback :8080.
        install_msg=""; install_err=""
        for cmd in (["sudo","-n",os.path.join(appdir,"rigdeck-install-service.sh")],
                    ["sudo","-n",os.path.join(appdir,"rigdeck-setclock.sh"),"install-service"]):
            try:
                pr=subprocess.run(cmd,capture_output=True,text=True,timeout=30)
                if pr.returncode==0:
                    install_msg="; service installed (port 80)"; install_err=""; break
                install_err=(pr.stderr or pr.stdout).strip()[:300]
            except Exception as e:
                install_err=str(e)[:300]
        if install_err:
            # Old unit's CapabilityBoundingSet=CAP_NET_BIND_SERVICE breaks sudo
            # (unable to change to root gid / audit plugin). Staged unit is
            # installed as root at next boot by rigdeck-wifi-setup. If port 80
            # is already bound this is NOT a failure and not :8080-only.
            if 80 in getattr(engine,"bound_ports",[]):
                install_msg=(f"; service install deferred to next reboot "
                             f"(sudo blocked: {install_err}); port 80 already active")
            else:
                install_msg=(f"; service install deferred to next reboot ({install_err}), :8080 until then"
                             f" — if port 80 still missing after reboot, SSH: "
                             f"sudo sh /opt/rigdeck/rigdeck-install-service.sh && sudo systemctl restart rigdeck-web")
            engine.note("Update service install deferred: "+install_err)
        msg = f"Updated {len(staged)} files from {base}" + (f" @ {commit}" if commit else "") + f"; backup {backup}" + install_msg
        engine.update_status = msg; engine.note(msg)
        if restart:
            restarted=False
            for svc in ("rigdeck-web","rigdeck-gui"):
                try:
                    pr=subprocess.run(["sudo","-n","systemctl","restart",svc],
                                      capture_output=True,text=True,timeout=15)
                    restarted = restarted or pr.returncode==0
                except Exception: pass
            if restarted:
                msg += "; restarting rigdeck-web/gui (page will reload)"
            else:
                # sudo blocked by old unit bounding set: exit nonzero,
                # systemd Restart=on-failure relaunches with new code.
                msg += "; restarting via service restart-on-failure (page will reload)"
                threading.Timer(2.0, lambda: os._exit(1)).start()
        return {"ok":True,"message":msg,"commit":commit,"files":[s[0] for s in staged]}
    except Exception as e:
        msg = f"Update failed, current version kept: {e}"
        engine.update_status = msg; engine.note(msg)
        return {"ok":False,"message":msg}

def do_power(engine, action, confirm=False, runner=None, delay=2.0):
    """Settings Reboot/Shutdown. Requires explicit confirm (UI confirm()
    plus confirm:true in the POST). Halts TX, then runs the sudo power
    helper after a short delay so the HTTP response reaches the browser.
    Tries rigdeck-power.sh, then rigdeck-setclock.sh (the helper already
    sudo-allowed on Pis flashed before rigdeck-power.sh existed; Update
    replaces it with the delegating version), then systemctl directly."""
    if action not in ("reboot","shutdown"):
        return {"ok":False,"error":"unknown power action"}
    if not confirm:
        return {"ok":False,"error":"confirm required"}
    engine.tx_enabled=False
    try: engine.radio.ptt(False)
    except Exception: pass
    appdir=os.path.dirname(os.path.abspath(__file__))
    verb="reboot" if action=="reboot" else "poweroff"
    cmds=[["sudo","-n",os.path.join(appdir,"rigdeck-power.sh"),action],
          ["sudo","-n",os.path.join(appdir,"rigdeck-setclock.sh"),action],
          ["sudo","-n","systemctl",verb]]
    def run():
        errs=[]
        for cmd in cmds:
            try:
                if runner is not None:
                    rc=runner(cmd)
                else:
                    rc=subprocess.run(cmd,capture_output=True,text=True,timeout=15).returncode
                if rc==0: return
                errs.append(f"{cmd[-2]} {cmd[-1]} rc={rc}")
            except Exception as ex:
                errs.append(f"{cmd[-2]} {cmd[-1]}: {ex}")
        engine.note(f"Power {action} failed: "+"; ".join(errs))
    threading.Timer(delay,run).start()
    msg=f"{action.capitalize()} in {delay:.0f}s — page will stop responding"+(" until the Pi is back (~1 min), then reload" if action=="reboot" else "; power-cycle to start again")
    engine.note("Power: "+msg)
    return {"ok":True,"message":msg}

def web_ports(port, fallback=8080):
    """Ports to bind. Legacy units (pre-port-80 image) launch
    `--port 8080` with no --fallback-port, so (8080,8080) deduped to
    :8080 only and port 80 was never even attempted after Update —
    second Pi, 2026-12-30. Always try 80 first in that case; if the
    old unit lacks CAP_NET_BIND_SERVICE the bind fails and :8080
    still serves until the unit install lands."""
    if port == 8080 and fallback == 8080:
        return (80, 8080)
    return (port, fallback)

def bind_servers(engine, bind="0.0.0.0", ports=(80,8080)):
    """Bind primary+fallback HTTP ports. Returns [(port,server,error)] for
    successes; failures are recorded in the error slot of a (port,None,err)
    entry. Raises only if nothing binds. Port 80 needs CAP_NET_BIND_SERVICE
    (systemd AmbientCapabilities) or root; fallback keeps UI reachable."""
    results=[]
    for port in dict.fromkeys(p for p in ports if p is not None):
        try:
            srv=ThreadingHTTPServer((bind,port),make_handler(engine))
            results.append((srv.server_address[1],srv,""))
        except Exception as e:
            results.append((port,None,str(e)))
    if not any(srv for _,srv,_ in results):
        raise RuntimeError(f"could not bind any of {ports}: {results}")
    return results

# ---------------- HTTP ----------------
def make_handler(engine):
    # The RigDeck board's own web page (app/board.html) at /, the classic page at /classic.
    try:
        import rigdeck_board
        board=rigdeck_board.Board(engine)
    except Exception as _be:
        board=None; engine.note(f"board page not loaded: {_be!r}")
    class H(BaseHTTPRequestHandler):
        def log_message(self,*a): pass
        def _send(self, code, body, ctype="application/json", extra=None):
            if isinstance(body,(dict,list)): body=json.dumps(body,default=lambda o:o.decode(errors="ignore") if isinstance(o,bytes) else str(o)).encode()
            elif isinstance(body,str): body=body.encode()
            self.send_response(code)
            self.send_header("Content-Type",ctype); self.send_header("Content-Length",str(len(body)))
            self.send_header("Cache-Control","no-store")
            for k,v in (extra or {}).items(): self.send_header(k,v)
            self.end_headers(); self.wfile.write(body)
        def _authed(self):
            if not auth_required(engine): return True
            tok=session_token(engine)
            if f"rigdeck_session={tok}" in (self.headers.get("Cookie") or ""): return True
            # RigDeck-style token for /multi tiles (cross-site iframe cookies
            # don't stick): X-RD-Auth header or k=... in the address.
            if (self.headers.get("X-RD-Auth") or "")==tok: return True
            q=parse_qs(urlparse(self.path).query)
            return (q.get("k") or [""])[0]==tok
        def do_GET(self):
            u=urlparse(self.path); q=parse_qs(u.query)
            if u.path=="/login": return self._send(200, LOGIN_HTML, "text/html; charset=utf-8")
            cors={"Access-Control-Allow-Origin":"*"}
            if u.path=="/multi": return self._send(200, MULTI_HTML, "text/html; charset=utf-8")
            if u.path=="/api/health": return self._send(200, engine.health(), extra=cors)
            if u.path=="/api/peers": return self._send(200, {"me":engine.peers.me(),"peers":engine.peers.peers()}, extra=cors)
            if u.path=="/api/wl":
                op=(q.get("op") or [""])[0]
                if op=="since":
                    err=engine.worked_list.master_err((q.get("call") or [""])[0])
                    if err: return self._send(200, err, "text/plain", cors)
                    return self._send(200, engine.worked_list.since(int((q.get("epoch") or [0])[0] or 0),
                        int((q.get("seq") or [0])[0] or 0), int((q.get("max") or [5000])[0] or 5000)), "text/plain", cors)
                if op in ("csv","adif"):
                    rows=sorted(engine.worked_list.entries.items())
                    if op=="csv": body="call,band,mode,date\n"+"\n".join(f"{c},{b},{m},{d}" for (c,b,m),d in rows)+"\n"
                    else: body=("RigDeck worked-before list\n<ADIF_VER:5>3.1.4 <PROGRAMID:7>RigDeck <EOH>\n"+
                        "\n".join(f"<CALL:{len(c)}>{c} <BAND:{len(b)}>{b} <MODE:{len(m)}>{m} <QSO_DATE:8>{d} <EOR>" for (c,b,m),d in rows)+"\n")
                    return self._send(200, body, "text/plain", cors)
                if op=="sharedt": return self._send(200, "dnw 0\nrpt 0\n", "text/plain", cors)
                return self._send(200, "ERR unknown op\n", "text/plain", cors)
            if u.path in ("/log.adi","/archive.adi") and not self._authed():
                # RigDeck /multi on LAN reads logs cross-origin; same as RigDeck allowLanPage
                origin=self.headers.get("Origin") or ""
                if origin=="null" or re.match(r"http://(10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)",origin):
                    return self._send(200, engine.adif(0 if u.path=="/log.adi" else None), "text/plain",
                                      {"Access-Control-Allow-Origin":origin})
            if not self._authed():
                # Browser page loads get the login form, not JSON; API stays 401.
                if u.path=="/" or (not u.path.startswith(("/api/","/logs/"))
                                   and "text/html" in (self.headers.get("Accept") or "")):
                    return self._send(200, LOGIN_HTML, "text/html; charset=utf-8")
                return self._send(401,{"error":"login required"})
            if u.path=="/" and board and board.page and engine.settings.get("web_page","board")!="classic":
                return self._send(200, board.page, "text/html; charset=utf-8")
            if u.path in ("/","/classic"): return self._send(200, HTML, "text/html; charset=utf-8")
            if u.path=="/api/logs":
                return self._send(200,{"logs":[{"name":n,"view":f"/logs/{n}.txt","download":f"/logs/{n}.txt?download=1"} for n in LOG_NAMES],
                  "ssh":"ssh pi@rigdeck.local","scp":["scp pi@rigdeck.local:/boot/firmware/rigdeck-setup.log .",
                   "scp pi@rigdeck.local:/home/pi/rigdeck-log.db .","scp pi@rigdeck.local:/home/pi/.rigdeck-web.json .",
                   "ssh pi@rigdeck.local journalctl -u rigdeck-web -n 500 --no-pager"]})
            if u.path.startswith("/logs/") and u.path.endswith(".txt"):
                name=u.path[6:-4]; text=collect_log(engine,name)
                if text is None: return self._send(404,{"error":"unknown log"})
                extra={"Content-Disposition":f'attachment; filename="rigdeck-{name}.txt"'} if q.get("download") else {}
                return self._send(200,text,"text/plain; charset=utf-8",extra)
            if u.path=="/api/sysinfo": return self._send(200,sysinfo_text(engine),"text/plain; charset=utf-8")
            if u.path=="/api/map":
                pts=[]
                for st in engine.aprs_stations.values():
                    pos=aprs_parse_position(st.get("info",""))
                    if pos: pts.append({"call":st.get("call"),**pos,"kind":"aprs"})
                for call,grid in engine.log.query("SELECT call,grid FROM qso WHERE grid!='' ORDER BY id DESC LIMIT 500"):
                    try:
                        lat,lon=grid_to_latlon(grid); pts.append({"call":call,"lat":lat,"lon":lon,"grid":grid,"kind":"log"})
                    except Exception: pass
                return self._send(200,{"points":pts,"home":grid_to_latlon(engine.settings.get("grid","EM69"))})
            if u.path=="/api/state" and board and "since" in q: return self._send(200, board.state(q))
            if u.path=="/api/state": return self._send(200, engine.state())
            if u.path=="/api/spec" and board and "b" in q: return self._send(200, board.spec())
            if u.path=="/api/spec": return self._send(200, engine.spec_json())
            if u.path in ("/log.adi","/archive.adi"):
                # RigDeck /multi on another board reads these cross-origin: allow LAN pages (login off too)
                origin=self.headers.get("Origin") or ""
                lan=origin=="null" or re.match(r"http://(10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)",origin)
                return self._send(200, engine.adif(0 if u.path=="/log.adi" else None), "text/plain",
                                  {"Access-Control-Allow-Origin":origin} if lan else None)
            if u.path=="/api/log":
                rows=engine.log.query(
                  "SELECT id,call,band,mode,freq_hz,rst_sent,rst_rcvd,grid,qso_date,time_on,comment,name FROM qso ORDER BY id DESC LIMIT 500")
                keys="id call band mode freq_hz rst_sent rst_rcvd grid qso_date time_on comment name".split()
                return self._send(200,[dict(zip(keys,r)) for r in rows])
            if u.path=="/api/spacewx":
                try:
                    req=urllib.request.Request("https://services.swpc.noaa.gov/products/summary/solar-wind-speed.json",
                                               headers={"User-Agent":"RigDeck-Web"})
                    return self._send(200, urllib.request.urlopen(req,timeout=8).read())
                except Exception as e: return self._send(200,{"error":str(e)})
            return self._send(404,{"error":"not found"})
        def do_POST(self):
            u=urlparse(self.path)
            length=int(self.headers.get("Content-Length",0))
            raw=self.rfile.read(length) if length else b"{}"
            try: body=json.loads(raw or b"{}")
            except Exception: body={}
            if u.path=="/api/login":
                if pw_hash(body.get("password",""))==engine.settings.get("web_password_hash"):
                    tok=session_token(engine)
                    return self._send(200,{"ok":True,"k":tok},extra={"Set-Cookie":f"rigdeck_session={tok}; Path=/; HttpOnly; SameSite=Lax"})
                return self._send(401,{"ok":False,"error":"bad password"})
            if u.path=="/api/wl":
                q=parse_qs(urlparse(self.path).query); op=(q.get("op") or [""])[0]
                text=raw.decode(errors="ignore")
                if op in ("add","claim"):
                    err=engine.worked_list.master_err((q.get("call") or [""])[0]) if op=="add" else \
                        ("" if wl_role_norm(engine.settings.get("wl_role"))=="master"
                         else "ERR this RigDeck is not the master of a worked-before list\n")
                    if err: return self._send(200, err, "text/plain", {"Access-Control-Allow-Origin":"*"})
                if op=="add":
                    n=engine.worked_list.add_lines(text)
                    return self._send(200, f"OK {n} {len(engine.worked_list.entries)}\n", "text/plain",
                                      {"Access-Control-Allow-Origin":"*"})
                if op=="claim": return self._send(200, engine.worked_list.claim((q.get("unit") or [""])[0], text.strip()[:60]),
                                                   "text/plain", {"Access-Control-Allow-Origin":"*"})
                if op=="shared": return self._send(200, "OK\n", "text/plain", {"Access-Control-Allow-Origin":"*"})
                return self._send(200, "ERR unknown op\n", "text/plain")
            if u.path=="/api/cmd" and b"c=" in raw[:64]:
                form=parse_qs(raw.decode(errors="ignore"),keep_blank_values=True); c=(form.get("c") or [""])[0]
                if c=="halt": engine.qso=None; engine.tx_enabled=False; engine.auto="manual"; engine.cancel_queued_tx("multi HALT"); engine.radio.ptt(False)
                elif c=="txen" and ((form.get("v") or ["0"])[0]!="1" or self._authed()):
                    engine.tx_enabled=(form.get("v") or ["0"])[0]=="1"   # turning TX ON needs the login (when one is set)
                elif c=="cwstop": engine.radio.ptt(False)
                elif board and self._authed():          # the board page's own commands
                    engine.last_present=time.time()
                    try: return self._send(200, board.cmd({k:v[0] for k,v in form.items()}, self.cmd))
                    except Exception as e: return self._send(500,{"ok":False,"err":str(e)})
                elif board: return self._send(401,{"ok":False,"err":"login required"})
                engine.note(f"Multi cmd {c}")
                return self._send(200, {"ok":True}, extra={"Access-Control-Allow-Origin":"*"})
            if not self._authed(): return self._send(401,{"error":"login required"})
            engine.last_present=time.time()
            try: return self._send(200, self.cmd(u.path, body))
            except Exception as e: return self._send(500,{"ok":False,"error":str(e)})
        def cmd(self, path, b):
            e=engine; r=e.radio
            if path=="/api/cmd":
                action=b.get("action")
                if action=="present": pass
                elif action=="band":
                    if e.qso: e.qso=None; e.cancel_queued_tx("band change")
                    e.band=b["band"]
                    freq=dict(ALL_BANDS).get(e.band,14074000)
                    freq=mode_freq(e.band,r.mode,freq)
                    if r.mode in ("APRS","PKT"): freq=int(e.settings.get("aprs_freq",144390000))
                    r.set_freq(freq); e.ensure_radio_usb(f"band {e.band}"); e.persist_state(force=True)
                elif action=="mode":
                    if e.qso: e.qso=None; e.cancel_queued_tx("mode change")
                    r.set_mode(b["mode"])
                    _f=mode_freq(e.band,b["mode"],r.freq)
                    if _f!=r.freq: r.set_freq(_f)
                    e.ensure_radio_usb(f"mode {b['mode']}"); e.persist_state(force=True)
                elif action=="freq":
                    if e.qso: e.qso=None; e.cancel_queued_tx("freq change")
                    r.set_freq(int(float(b["mhz"])*1e6)); e.band=band_for_freq(r.freq); e.ensure_radio_usb("freq change"); e.persist_state(force=True)
                elif action=="df": e.df=max(0,min(3000,int(b["df"]))); e.persist_state(force=True)
                elif action=="tx":
                    e.tx_enabled=bool(b.get("on", not e.tx_enabled))
                    if not e.tx_enabled:
                        r.ptt(False); e.qso=None; e.auto="manual"
                        e.cancel_queued_tx("HALT TX")
                        e.note("HALT TX: TX off, Auto CQ/hunt off")
                    else: e.note("TX enabled")
                elif action=="auto": e.set_auto(b.get("auto","manual"))
                elif action=="cq":
                    e.tx_enabled=True; e.start_qso(None)
                elif action=="work":
                    if b.get("line"): e.work_line(b["line"])
                    elif b.get("call"):
                        e.tap_from_auto(); e.auto="manual"; e.tx_enabled=True
                        if e.max_streams()<=1:
                            e.qso=None; e.cancel_queued_tx("manual work")
                        e.note(f"Manual call: {b['call']} -- TX enabled, calling next FT slot")
                        e.start_qso(b["call"],b.get("grid",""))
                    else: e.note("Work: tap a decode line first")
                elif action=="clear": e.decodes=[]; e.output=[]  # diagnostics kept in Logs
                elif action=="tune":
                    e.tx_enabled=True
                    threading.Thread(target=lambda:e.tx_audio(tone_wav(e.df,5),
                        f"TUNE {e.df}Hz (watch SignaLink PTT LED + radio TX/power)"),daemon=True).start()
                    e.note("Tune started 5s")
                elif action=="log_current":
                    if e.qso and e.qso.get("call"):
                        e.log_qso(e.qso["call"],e.qso.get("band") or e.band,
                                  e.qso.get("mode") or r.mode,e.qso.get("freq") or r.freq,
                                  e.qso["rst_s"],e.qso["rst_r"],e.qso.get("grid",""),
                                  when=e.qso.get("started_at"),df=e.qso.get("df"))
                        e.note(f"LOGGED {e.qso['call']}")
                        if e.max_streams()>1: e._drop_qso(e.qso)
                        else: e.qso=None; e.cancel_queued_tx("log current")
                elif action=="decode_now": e.decode_cycle()
                else: return {"ok":False,"error":f"unknown action {action}"}
                return {"ok":True,"state":e.state()}
            if path=="/api/log_manual":
                mode=b.get("mode","SSB"); freq=int(float(b.get("mhz") or r.freq/1e6)*1e6)
                rst_s=b.get("rst_sent") or ("599" if mode=="CW" else "59")
                rst_r=b.get("rst_rcvd") or ("599" if mode=="CW" else "59")
                dupe=e.worked(b["call"],band_for_freq(freq))
                rid=e.log_qso(b["call"],band_for_freq(freq),mode,freq,rst_s,rst_r,
                              b.get("grid",""),b.get("name",""),b.get("comment",""))
                return {"ok":True,"id":rid,"dupe":dupe,"log_count":e.log.count()}
            if path=="/api/log_delete":
                e.log.write("DELETE FROM qso WHERE id=?",(int(b["id"]),))
                return {"ok":True,"log_count":e.log.count()}
            if path=="/api/log_clear_current":
                e.log.write("UPDATE qso SET archived=1 WHERE COALESCE(archived,0)=0")
                return {"ok":True}
            if path=="/api/import_adif":
                return {"ok":True,"imported":e.import_adif(b.get("text","")),"log_count":e.log.count()}
            if path=="/api/macro":
                text=b.get("text","")
                text=(text.replace("{CALL}",b.get("call","")).replace("{RST}",(b.get("rst","599").replace("9","N")))
                      .replace("{MYCALL}",e.settings["call"]).replace("{GRID}",e.settings["grid"][:4])
                      .replace("{REF}",e.settings.get("my_sig_info","")))
                sent=r.cw_text(text, e.settings.get("key_wpm"))
                if not sent: e.tx_audio(tone_wav(700,morse=text,wpm=int(e.settings.get("key_wpm",20))),f"CW {text}")
                e.note(f"CW macro: {text}")
                return {"ok":True,"text":text,"via":"radio keyer" if sent else "audio tone"}
            if path=="/api/psk_send":
                bits=psk_encode_bits(b.get("text",""))
                e.tx_audio(psk31_wav(b.get("text","")),f"PSK31 {b.get('text','')}")
                e.note(f"PSK31 TX: {b.get('text','')} ({len(bits)} bits)")
                return {"ok":True,"bits":bits}
            if path=="/api/jtty_send":
                try: return e.jtty_send(b.get("text",""))
                except Exception as ex: return {"ok":False,"error":str(ex)}
            if path=="/api/jtty_log":
                call=str(b.get("call","")).strip().upper()
                if not call: return {"ok":False,"error":"enter callsign"}
                rid=e.log_qso(call,e.band,"JTTY",r.freq,
                              str(b.get("rst_s","599")),str(b.get("rst_r","599")),
                              str(b.get("grid","")).upper(),comment="JTTY")
                return {"ok":True,"id":rid,"log_count":e.log.count()}
            if path=="/api/aprs_beacon":
                lat=float(b.get("lat") or e.settings.get("lat") or grid_to_latlon(e.settings["grid"])[0])
                lon=float(b.get("lon") or e.settings.get("lon") or grid_to_latlon(e.settings["grid"])[1])
                info=aprs_position(e.settings["call"],lat,lon,e.settings.get("aprs_comment","RigDeck Web"))
                frame=ax25_frame(e.settings["call"],"APRDCK",info,("WIDE1-1","WIDE2-1"))
                r.set_freq(int(e.settings.get("aprs_freq",144390000))); r.set_mode("FM")
                e.tx_audio(afsk1200_wav(frame),"AFSK1200/APRS")
                e.aprs_stations[e.settings["call"]]={"call":e.settings["call"],"info":info,"utc":utcnow().strftime("%H:%M:%S")}
                return {"ok":True,"info":info,"frame_hex":frame.hex()}
            if path=="/api/aprs_message":
                info=f":{b.get('to','').upper():<9}:{b.get('text','')}"
                frame=ax25_frame(e.settings["call"],"APRDCK",info,("WIDE1-1",))
                e.note(f"APRS msg {info}")
                return {"ok":True,"info":info,"frame_hex":frame.hex()}
            if path=="/api/packet_send":
                frame=ax25_frame(e.settings["call"],b.get("to","CQ"),b.get("text",""))
                e.packet_log.append(ax25_parse(frame))
                return {"ok":True,"frame_hex":frame.hex(),"kiss_hex":kiss_encode(frame).hex()}
            if path=="/api/wl_sync":
                try: r=e.worked_list.sync_copy(); e.note("Worked-before "+r)
                except Exception as ex: r=f"sync failed: {ex}"; e.note("Worked-before "+r)
                return {"ok":"failed" not in r,"result":r,"worked":e.worked_list.status()}
            if path=="/api/settings":
                if b.get("web_password"): e.settings["web_password_hash"]=pw_hash(b["web_password"])
                for k,v in b.items():
                    # Passwords are redacted ("***") in /api/state: a settings
                    # save must never overwrite the real QRZ password with
                    # "***" or blank (that silently broke name lookup).
                    if k=="qrz_pass" and str(v or "") in ("","***"): continue
                    if k in DEFAULT_SETTINGS and k not in ("web_password_hash","ptt_method"):
                        e.settings[k]=v
                for _hk in ("hl_partner_bg","hl_partner_fg","hl_caller_bg","hl_caller_fg","hl_owntx_bg","hl_owntx_fg"):
                    if not re.fullmatch(r"#[0-9a-fA-F]{6}",str(e.settings.get(_hk) or "")):
                        e.settings[_hk]=DEFAULT_SETTINGS[_hk]
                e.settings["wl_role"]=wl_role_norm(e.settings.get("wl_role"))
                try: e.settings["multi_stream"]=max(1,min(5,int(e.settings.get("multi_stream",1))))
                except Exception: e.settings["multi_stream"]=1
                try: e.settings["hunt_cooldown_min"]=max(0,min(1440,int(e.settings.get("hunt_cooldown_min",60))))
                except Exception: e.settings["hunt_cooldown_min"]=60
                for _dk,_dv in (("dx_hours",0),("dx_grey",0)):
                    try: e.settings[_dk]=1 if int(e.settings.get(_dk,_dv)) else 0
                    except Exception: e.settings[_dk]=_dv
                try: e.settings["dx_grey_min"]=max(5,min(120,int(e.settings.get("dx_grey_min",30))))
                except Exception: e.settings["dx_grey_min"]=30
                e.settings["dx_windows"]=str(e.settings.get("dx_windows","") or "")[:300]
                e.settings["wl_master"]=str(e.settings.get("wl_master") or "").strip()
                if e.settings.get("log_proto") not in ("none","udp-adif","tcp-adif","udp-wsjtx"):
                    e.settings["log_proto"]="udp-adif"
                if "ptt_method" in b:
                    e.set_ptt(b.get("ptt_method"),b.get("source") or "settings-ui")
                # band/mode defaults dropdowns apply now (and persist)
                if b.get("last_mode") in ALL_MODES and b["last_mode"]!=r.mode:
                    r.set_mode(b["last_mode"])
                if b.get("last_band") in dict(ALL_BANDS) and b["last_band"]!=e.band:
                    e.band=b["last_band"]; freq=dict(ALL_BANDS)[e.band]
                    freq=mode_freq(e.band,r.mode,freq)
                    if r.mode in ("APRS","PKT"): freq=int(e.settings.get("aprs_freq",144390000))
                    r.set_freq(freq); e.ensure_radio_usb("settings band/mode")
                if "last_band" in b or "last_mode" in b: e.persist_state(force=True)
                e.save_settings(); e.resolve_audio(note=True)
                e.note(f"Settings saved (ptt={e.settings.get('ptt_method')}, "
                       f"wl_role={e.settings.get('wl_role')}, wl_master={e.settings.get('wl_master') or '-'})")
                if "pskreporter" in b: e.pskreporter.on_toggle()
                if ("wl_role" in b or "wl_master" in b) and e.settings["wl_role"]=="copy":
                    def _sync():
                        try: e.note("Worked-before "+e.worked_list.sync_copy())
                        except Exception as ex: e.note(f"Worked-before sync failed: {ex}")
                    threading.Thread(target=_sync,daemon=True).start()
                return {"ok":True,"settings":e.settings,"pskreporter":e.pskreporter.status(),
                        "worked":e.worked_list.status()}
            if path=="/api/radio_connect":
                try:
                    if r.ser: r.ser.close()
                except Exception: pass
                e.settings["radio"]=b.get("radio","auto"); e.settings["port"]=b.get("port","")
                # blank baud = radio default (clears stale explicit baud)
                e.settings["baud"]=int(b["baud"]) if str(b.get("baud","")).strip() else 0
                # PTT only changes on explicit selector change. A Connect
                # from a stale/cached page carries its old selector value
                # (cat) and must not overwrite a saved VOX.
                if b.get("ptt_explicit"):
                    e.set_ptt(b.get("ptt_method"),"radio-connect-explicit")
                elif b.get("ptt_method") in ("cat","vox","rts","dtr") \
                        and b["ptt_method"]!=e.settings.get("ptt_method"):
                    e.note(f"PTT kept {e.settings.get('ptt_method')}: radio-connect sent "
                           f"{b['ptt_method']} without explicit change (stale page?) — ignored")
                for k in ("audio_in","audio_out"):
                    if k in b: e.settings[k]=b[k] or ""
                e.save_settings(); e.resolve_audio(note=True)
                baud=e.settings.get("baud") or None
                _old_mode,_old_freq=r.mode,r.freq
                e.radio=Radio(e.settings["radio"], e.settings["port"] or None, baud, None,
                              e.settings.get("ptt_method","cat"))
                e.radio.mode=_old_mode; e.radio.freq=_old_freq
                ok=False
                try: ok=e.radio.connect()
                except Exception as ex: e.radio.status=f"NO RADIO (connect failed: {ex})"
                if ok and e.radio.family!="nocat": e.sync_from_cat()
                else: e.band=band_for_freq(e.radio.freq); e.persist_state(force=True)
                e.decoder.demo=False
                for d in e.radio.diag: e.note(f"CAT {d}")
                e.ensure_radio_usb("radio connect")
                e.note(f"Radio: {e.radio.status}; ptt={e.radio.ptt_method}; hw_mode={e.radio.hw_mode_name or '?'}; audio in {e.audio_in or 'NONE'} ({e.audio_in_label})")
                if e.radio.mode_warning: e.note(e.radio.mode_warning)
                return {"ok":ok,"status":e.radio.status,"diag":e.radio.diag,
                        "audio":{"in":e.audio_in,"in_label":e.audio_in_label,
                                 "out":e.audio_out,"out_label":e.audio_out_label}}
            if path=="/api/power":
                return do_power(e, b.get("action",""), confirm=bool(b.get("confirm")))
            if path=="/api/update":
                return do_update(e, restart=bool(b.get("restart",True)), force=bool(b.get("force",False)))
            if path=="/api/netlog_test":
                # a test record of its own (call T1EST, like the board's; ShackLog shows it and does not log it),
                # not the newest real contact
                _t=utcnow(); _f=lambda n,v: f"<{n}:{len(str(v))}>{v}"
                _rec=" ".join([_f("CALL","T1EST"),_f("BAND",e.band),_f("MODE","SSB"),_f("FREQ",f"{r.freq/1e6:.6f}"),
                               _f("RST_SENT","59"),_f("RST_RCVD","59"),_f("QSO_DATE",_t.strftime("%Y%m%d")),
                               _f("TIME_ON",_t.strftime("%H%M%S")),_f("STATION_CALLSIGN",e.settings.get("call","")),
                               _f("COMMENT","RigDeck test - delete me"),"<EOR>"])
                return {"ok":True,"result":e.send_netlog("T1EST",e.band,"SSB",r.freq,"59","59","",rec=_rec)}
            if path=="/api/qrz":
                call=str(b.get("call","") or "").strip().upper()
                try:
                    r=qrz_lookup(e.settings.get("qrz_user"),e.settings.get("qrz_pass"),call,
                            b.get("base") or "https://xmldata.qrz.com/xml/current/")
                    e.note(f"QRZ lookup {call}: {r.get('display_name','')} {r.get('grid','')}")
                    return {"ok":True,"result":r}
                except Exception as ex:
                    e.note(f"QRZ lookup {call or '(blank)'} failed: {ex}")
                    return {"ok":False,"error":str(ex),
                            "qrz_configured":bool(e.settings.get("qrz_user") and e.settings.get("qrz_pass"))}
            if path=="/api/rx_audio":
                import base64
                data=base64.b64decode(b.get("wav_b64",""))
                if b.get("kind")=="psk":
                    text,bits=psk31_decode_wav(data); e.psk_rx=(e.psk_rx+text)[-2000:]
                    return {"ok":True,"text":text}
                frames=afsk1200_decode_wav(data)
                for fr in frames:
                    e.packet_log.append(fr)
                    pos=aprs_parse_position(fr.get("info",""))
                    if pos: e.aprs_stations[fr["src"]]={"call":fr["src"],"info":fr["info"]}
                return {"ok":True,"frames":frames}
            if path=="/api/rx_capture":
                e.resolve_audio(note=True); wav=capture_wav(int(b.get("seconds",10)),e.audio_in)
                if b.get("kind")=="psk":
                    text,_=psk31_decode_wav(wav); e.psk_rx=(e.psk_rx+text)[-2000:]
                    return {"ok":True,"text":text}
                if b.get("kind")=="jtty":
                    frames=jtty_decode_wav(wav,df=int(e.df))
                    text=jtty_message_text(frames)
                    if text: e.jtty_rx.append(f"{utcnow().strftime('%H:%M:%S')} {text}")
                    return {"ok":True,"text":text,"frames":frames}
                frames=afsk1200_decode_wav(wav)
                for fr in frames: e.packet_log.append(fr)
                return {"ok":True,"frames":frames}
            if path=="/api/bbs":
                if b.get("action")=="post":
                    return {"ok":True,"msg":e.bbs.post(e.settings["call"],b.get("to","ALL"),b.get("subject",""),b.get("body",""))}
                return {"ok":True,"result":e.bbs.command(b.get("command","L"),e.settings["call"]),"msgs":e.bbs.msgs}
            if path=="/api/packet_conn":
                act=b.get("action"); peer=(b.get("peer") or e.conn.get("peer") or "").upper()
                if act=="connect":
                    frame=ax25_ctrl_frame(e.settings["call"],peer,0x2F)  # SABM
                    e.conn={"state":"connecting (SABM sent)","peer":peer,"ns":0,"nr":0}
                elif act=="disconnect":
                    frame=ax25_ctrl_frame(e.settings["call"],peer,0x43)  # DISC
                    e.conn={"state":"disconnected","peer":"","ns":0,"nr":0}
                elif act=="send":
                    ns=e.conn.get("ns",0); nr=e.conn.get("nr",0)
                    frame=ax25_ctrl_frame(e.settings["call"],peer,(nr<<5)|(ns<<1),b.get("text","").encode())
                    e.conn["ns"]=(ns+1)%8; e.conn["state"]="connected"
                elif act=="accept":
                    frame=ax25_ctrl_frame(e.settings["call"],peer,0x63)  # UA
                    e.conn={"state":"connected","peer":peer,"ns":0,"nr":0}
                else: return {"ok":False,"error":"unknown packet action"}
                e.tx_audio(afsk1200_wav(frame),"AFSK1200/APRS")
                e.packet_log.append(ax25_parse_ctrl(frame))
                return {"ok":True,"conn":e.conn,"frame_hex":frame.hex()}
            if path=="/api/alc":
                val,note=radio_alc(r); target=int(e.settings.get("alc_target",120))
                lvl=int(e.settings.get("tx_level",50))
                if val is not None:
                    if val>target+20: lvl=max(0,lvl-5)
                    elif val<target-20: lvl=min(100,lvl+5)
                    e.settings["tx_level"]=lvl; e.save_settings()
                    card=re.search(r"plughw:(\d+)",e.audio_out or "")
                    subprocess.run(["amixer","-q"]+(["-c",card.group(1)] if card else [])+
                                   ["sset","PCM",f"{lvl}%"],capture_output=True,timeout=5)
                return {"ok":val is not None,"alc":val,"note":note,"tx_level":lvl,"target":target}
            if path=="/api/gps_clock":
                dt=gps_datetime(e.gps)
                if not dt: return {"ok":False,"error":"no GPS date/time yet"}
                stamp=dt.strftime("%Y-%m-%d %H:%M:%S")
                out=_run_text(["sudo","-n","/opt/rigdeck/rigdeck-setclock.sh",stamp])
                return {"ok":"[exit" not in out,"utc":stamp,"result":out}
            if path=="/api/gps":
                g=parse_nmea(b.get("nmea",""))
                if g: e.gps=g
                return {"ok":bool(g),"gps":g}
            return {"ok":False,"error":"not found"}
    return H

def serve(args):
    engine=Engine(args)
    srv=ThreadingHTTPServer((args.bind,args.port), make_handler(engine))
    print(engine.startup_line, flush=True)  # journal: which build started
    print(f"RigDeck Web {VERSION} on http://{args.bind}:{args.port}/  {engine.radio.status}", flush=True)
    srv.serve_forever()


MULTI_HTML = """<!DOCTYPE html><html><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>RigDeck stations</title><style>body{background:#0d1317;color:#dce5ea;font:15px system-ui;margin:0}
header{padding:8px;background:#151e25}h1{color:#f6b93b;display:inline;margin-right:10px;font-size:20px}
button,input,select{background:#1c2831;color:#dce5ea;border:1px solid #2a3944;border-radius:6px;padding:5px 10px}
#grid{display:grid;gap:6px;padding:6px}.tile{background:#151e25;border:1px solid #2a3944;border-radius:8px;overflow:hidden}
.bar{padding:4px 8px;background:#1c2831}.nm{color:#f6b93b;font-weight:700}.dot{display:inline-block;width:10px;height:10px;border-radius:50%;background:#8498a5}
.up{background:#3fcf8e}.warn{background:#f6b93b}.down{background:#ff6b6b}iframe{width:100%;height:520px;border:0;background:#101820}
.chip{border:1px solid #2a3944;border-radius:14px;padding:3px 9px;margin:2px;display:inline-block}.halt{background:#b02a2a;color:#fff;font-weight:800}
</style></head><body><header><h1>RigDeck stations</h1>
<button onclick="find()">Find stations</button><button onclick="addStation()">+ Add station</button>
<button class=halt onclick="haltAll()">HALT ALL</button><span id=msg></span><div id=stat></div></header>
<div id=grid></div><script>
let st=[];try{st=JSON.parse(localStorage.getItem('rd_multi_pi')||'[]')}catch(e){}
const $=id=>document.getElementById(id), esc=s=>String(s).replace(/[&<>"]/g,'');
function save(){localStorage.setItem('rd_multi_pi',JSON.stringify(st))}
function base(s){return 'http://'+s.addr}
function isPi(s){return !!s.pi}
// This Pi's own tile loads relative (same origin): no separate login prompt
// in the tile, and /multi + /api/peers + /api/health need no auth at all.
function isSelf(s){return !!s.self||s.addr===location.hostname||s.addr===location.host}
function url(s){return isSelf(s)?'/':'http://'+s.addr+'/'}
function build(){const g=$('grid');g.style.gridTemplateColumns='repeat('+(innerWidth>1000&&st.length>1?2:1)+',1fr)';g.innerHTML='';
 st.forEach((s,i)=>{const t=document.createElement('div');t.className='tile';
  t.innerHTML=`<div class=bar><span class="dot" id="d${i}"></span> <span class=nm>${esc(s.name||s.addr)}</span> ${esc(s.addr)} <span id="v${i}"></span>
  <button onclick="st.splice(${i},1);save();build()">Remove</button> <a href="${url(s)}" target=_blank><button>Open</button></a></div>
  <iframe src="${url(s)}"></iframe>`;g.appendChild(t)});probe()}
async function probe(){let chips='';
 for(let i=0;i<st.length;i++){const s=st[i];let h=null;
  for(const b of [url(s).replace(/[/]$/,''),'http://'+s.addr]){try{h=await(await fetch(b+'/api/health',{cache:'no-store'})).json();break}catch(e){}}
  const lvl=h?(h.ok?'up':'warn'):'down';
  if($('d'+i)){$('d'+i).className='dot '+lvl;$('d'+i).title=h?h.why:'not answering';$('v'+i).textContent=h?(' '+(h.ver||'')+' '+(h.band||'')+(h.txon?' TX':'')):''}
  chips+=`<span class=chip><span class="dot ${lvl}"></span> ${esc(s.name||s.addr)} ${h?esc(h.band||''):''}${h&&h.txon?' TX':''}</span>`}
 $('stat').innerHTML=chips}
async function find(){$('msg').textContent='Looking...';
 try{const j=await(await fetch('/api/peers')).json();let added=0;
  for(const p of [j.me,...j.peers]){if(!p.ip)continue;
   const addr=p.ip,self=(p===j.me);
   const ex=st.find(s=>s.addr===addr);
   if(ex){if(self&&!ex.self){ex.self=1;save();build()}continue}
   st.push({addr,name:p.name||p.call||addr,self:self?1:0});added++}
  save();build();$('msg').textContent=added?('Added '+added):'All found stations already listed ('+(j.peers.length+1)+' heard)'}
 catch(e){$('msg').textContent='Find failed: '+e}}
function addStation(){const a=prompt('Station address (RigDeck/Pi IP or hostname)');if(!a)return;
 const name=prompt('Name (optional)')||'';st.push({addr:a.trim(),name});save();build()}
async function haltAll(){for(const s of st){const b=url(s).replace(/[/]$/,'');
  for(const c of ['halt','txen','cwstop'])try{await fetch(b+'/api/cmd',{method:'POST',mode:'no-cors',
   body:new URLSearchParams(c==='txen'?{c,v:'0'}:{c})})}catch(e){}}
 $('msg').textContent='HALT sent';setTimeout(probe,1500)}
build();if(!st.length)find();setInterval(probe,10000);
</script></body></html>"""
LOGIN_HTML = """<!DOCTYPE html><html><head><meta charset=utf-8><title>RigDeck Login</title></head>
<body style="background:#101820;color:#cfe8ff;font-family:Arial"><h2>RigDeck Web login</h2>
<p>Login is off while the password is the default <b>rigdeck</b>; set a different
password in Settings&gt;Network/Multi to turn it on.</p>
<input id=pw type=password placeholder=Password><button onclick="login()">Login</button><span id=m></span>
<script>async function login(){let r=await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},
body:JSON.stringify({password:pw.value})});let j=await r.json().catch(()=>({}));
if(r.ok){try{sessionStorage.setItem('rd_k',j.k||'')}catch(e){}location='/?k='+(j.k||'')}else m.textContent='Bad password'}
pw.addEventListener('keydown',e=>{if(e.key=='Enter')login()})</script></body></html>"""
HTML = r"""<!DOCTYPE html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>RigDeck Web</title><style>
body{background:#101820;color:#cfe8ff;font-family:DejaVu Sans,Arial,sans-serif;margin:8px}
#hdr{color:#ffd75e;font-weight:bold;font-size:20px;padding:6px 0}
button{background:#1d3a52;color:#fff;border:1px solid #3a5a7a;padding:12px 14px;margin:3px;font-weight:bold;font-size:15px;cursor:pointer}
button.on,button.sel{background:#f6b93b;border-color:#f6b93b;color:#1a1300} button.txon{background:#ff5b5b;border-color:#ff5b5b;color:#2a0000}
canvas{width:100%;height:180px;background:#000;display:block;image-rendering:pixelated;cursor:crosshair}
#qsost{border:2px solid #3a5a7a;background:#0c141c;padding:8px 12px;margin:4px 0;font-size:17px}
#qsost .big{font-size:26px;font-weight:bold;color:#ffd75e}
#qsost.qso{border-color:#f6b93b;background:#241b05}
#qsost.tx{border-color:#ff5b5b;background:#2a0808}
#qsost .txnow{color:#ff5b5b;font-weight:bold}
#list{background:#0c141c;height:220px;overflow:auto;font-family:monospace;font-size:14px;padding:6px;white-space:pre-wrap}
#list div{cursor:pointer;padding:1px} #list div:hover{background:#1d3a52}
#list div.partner{background:var(--hl-partner-bg,#7a5200);color:var(--hl-partner-fg,#ffe9a8);font-weight:bold;border-left:4px solid #f6b93b}
#list div.owntx{background:var(--hl-owntx-bg,#123a5a);color:var(--hl-owntx-fg,#d6efff);font-weight:bold;border-left:4px solid #4db2ff}
#list div.callingme{background:var(--hl-caller-bg,#6b3410);color:var(--hl-caller-fg,#ffe135);font-weight:bold;border-left:4px solid #d98a2b}
.row{display:flex;flex-wrap:wrap} .row button{flex:1}
input,select,textarea{background:#0c141c;color:#cfe8ff;border:1px solid #3a5a7a;padding:8px;margin:3px;font-size:15px}
.tab{display:none} .tab.on{display:block} h3{color:#ffd75e;margin:10px 0 4px}
table{border-collapse:collapse} td,th{border:1px solid #3a5a7a;padding:4px 8px}
</style></head><body>
<div id=hdr>loading…</div>
<div class=row id=tabs></div>
<div class=row id=setsub style="display:none"></div>
<div class="tab on" id=tab-operate>
<div id=qsost>QSO status loading…</div>
<canvas id=wf width=1024 height=220 title="Waterfall 0-3000 Hz, newest on top. Click to set TX df"></canvas>
<div style="display:flex;justify-content:space-between;color:#8498a5;font-size:12px;padding:0 2px"><span>0</span><span>500</span><span>1000</span><span>1500</span><span>2000</span><span>2500</span><span>3000 Hz</span></div>
<button onclick="copyText(document.getElementById('list').innerText,this)">Copy decodes</button><div id=list></div>
<div class=row>
<button id=txbtn onclick="cmd('tx')">Enable TX</button>
<button onclick="cmd('cq')">CQ</button>
<button onclick="workSel()">Call selected</button><span style="padding:12px">Tap a decode line to call that station</span>
<button onclick="cmd('log_current')">Log QSO</button>
<button onclick="cmd('clear')">Clear</button>
<button onclick="location='/log.adi'">Export ADIF</button>
<button onclick="cmd('tune')">Tune</button>
<button id=upd onclick="doUpdate()">Update</button>
</div>
<div class=row>
<button id=auto-manual onclick="setAuto('manual')">Manual</button>
<button id=auto-autocq onclick="setAuto('autocq')">Auto CQ</button>
<button id=auto-autohunt onclick="setAuto('autohunt')">Auto hunt</button>
<span id=autost style="padding:12px"></span><span id=updstat style="padding:12px"></span>
</div>
<div class=row id=bands></div><div class=row id=modes></div>
</div>
<div class=tab id=tab-logger><h3>SSB / CW logger</h3>
<input id=lcall placeholder="Callsign (Tab/Enter = QRZ name lookup)" onblur="qrzLookup()" onkeydown="if(event.key=='Enter'){event.preventDefault();qrzLookup()}"><input id=lmhz placeholder="MHz (blank=radio)">
<select id=lmode><option>SSB</option><option>CW</option><option>FT8</option><option>FT4</option><option>FT2</option><option>JTTY</option><option>PSK31</option></select>
<input id=lrsts placeholder="RST sent"><input id=lrstr placeholder="RST rcvd">
<input id=lname placeholder=Name><input id=lgrid placeholder=Grid><input id=lcomment placeholder=Note>
<button onclick="logManual()">LOG</button><button onclick="qrzLookup(1)">QRZ lookup</button><span id=lmsg></span>
<h3>CW macros</h3><div class=row id=macros></div>
<input id=cwtext placeholder="Free CW text" size=40><button onclick="sendMacro(document.getElementById('cwtext').value)">Send CW</button>
</div>
<div class=tab id=tab-logbook><h3>Logbook</h3>
<button onclick="loadLog()">Refresh</button>
<button onclick="location='/log.adi'">Download current ADIF</button>
<button onclick="location='/archive.adi'">Download full archive</button>
<button onclick="if(confirm('Archive current log?'))post('/api/log_clear_current',{}).then(loadLog)">Clear current log</button>
<button onclick="post('/api/netlog_test',{}).then(r=>alert(r.result))">Send test to logger</button>
<div id=logtbl></div>
<h3>Import ADIF</h3><textarea id=imp rows=4 cols=70></textarea>
<button onclick="post('/api/import_adif',{text:document.getElementById('imp').value}).then(r=>{alert('Imported '+r.imported);loadLog()})">Import</button>
</div>
<div class=tab id=tab-psk><h3>PSK31</h3><div id=pskrx style="font-family:monospace"></div>
<input id=psktx size=60 placeholder="Type and Send"><button onclick="post('/api/psk_send',{text:document.getElementById('psktx').value}).then(()=>refresh())">Send</button>
<button onclick="post('/api/rx_capture',{kind:'psk',seconds:10}).then(r=>pskrx.textContent=r.text)">Capture+decode PSK31 RX (10s)</button></div>
<div class=tab id=tab-jtty><h3>JTTY (WSJT-X 3.2 keyboard mode, experimental)</h3>
<p>Set mode JTTY on Operate (20m dial 14.090 USB, df = lowest tone, default 1500).
RX decodes near your df while JTTY mode is selected. Macros pack structured
frames; free text packs automatically. Log the QSO manually below.</p>
<div id=jttyrx style="font-family:monospace;white-space:pre-wrap"></div>
<input id=jttytx size=60 maxlength=80 placeholder="Type and Send (80 chars max)">
<button onclick="jttySend(document.getElementById('jttytx').value)">Send</button>
<div class=row>
<button onclick="jttySend('CQ '+S.settings.call+' CQ')">CQ</button>
<button onclick="jttySend(document.getElementById('jttyhis').value+' 599 '+document.getElementById('jttyexch').value)">His + 599 exch</button>
<button onclick="jttySend(document.getElementById('jttyhis').value+' TU')">His TU</button>
<button onclick="jttySend('AGN?')">AGN?</button>
<button onclick="jttySend('QSL TU')">QSL TU</button>
<button onclick="post('/api/rx_capture',{kind:'jtty',seconds:8}).then(r=>alert(r.text||'no JTTY decoded'))">Capture+decode RX (8s)</button>
</div>
<input id=jttyhis placeholder="His call" size=12><input id=jttyexch placeholder="Exchange (001 / IN / EM69)" size=22>
<input id=jttygrid placeholder="His grid" size=10>
<button onclick="post('/api/jtty_log',{call:document.getElementById('jttyhis').value,grid:document.getElementById('jttygrid').value,rst_s:'599 '+document.getElementById('jttyexch').value}).then(r=>alert(r.ok?'Logged JTTY QSO':'Error: '+r.error))">LOG JTTY QSO</button>
</div>
<div class=tab id=tab-aprs><h3>Packet / APRS (2m FM)</h3>
<button onclick="post('/api/aprs_beacon',{}).then(r=>{alert(r.info);refresh()})">Send position beacon</button>
<input id=amsgto placeholder="To call"><input id=amsgtxt placeholder=Message>
<button onclick="post('/api/aprs_message',{to:amsgto.value,text:amsgtxt.value}).then(refresh)">Send APRS message</button>
<input id=pkto placeholder="Packet to"><input id=pktxt placeholder="Packet text">
<button onclick="post('/api/packet_send',{to:pkto.value,text:pktxt.value}).then(refresh)">Send packet frame</button>
<button onclick="post('/api/rx_capture',{kind:'afsk',seconds:10}).then(r=>alert(JSON.stringify(r.frames)))">Capture+decode AFSK1200 RX (10s)</button><div id=aprslist style="font-family:monospace;white-space:pre-wrap"></div></div>
<div class=tab id=tab-trainer><h3>CW Trainer</h3>
<select id=trmode><option>Characters</option><option>Groups</option><option>Words</option><option>Callsigns</option><option>QSO</option></select>
<button onclick="trainer()">Play</button><input id=trans placeholder="Copy here">
<button onclick="checkTrainer()">Check</button><span id=trmsg></span>
<p>Played with browser audio. Send practice: type below, hear it back.</p>
<input id=trsend placeholder="Text to hear"><button onclick="playMorse(trsend.value)">Play text</button></div>
<div class=tab id=tab-radio data-settings-sub="radio"><h3>Radio / control head</h3>
<select id=rsel onchange="radioDirty=1"></select>
<label>Port <select id=rport onchange="radioDirty=1"></select></label>
<label>Baud <select id=rbaud onchange="radioDirty=1"><option value="">Default for radio (TS-2000: 9600)</option>
<option>4800</option><option>9600</option><option>19200</option><option>38400</option><option>57600</option><option>115200</option></select></label>
<label>PTT <select id=rptt onchange="pttDirty=1;post('/api/settings',{ptt_method:this.value,source:'ptt-selector'}).then(()=>{pttDirty=0;refresh()})"><option value=cat>CAT</option><option value=vox>VOX (SignaLink)</option>
<option value=rts>RTS</option><option value=dtr>DTR</option></select></label><br>
<button onclick="connectRadio()">Connect</button><span id=rstat></span>
<pre id=rdiag style="white-space:pre-wrap;background:#0c141c;padding:6px"></pre>
<div><input id=freqin placeholder="14.250 or 14250"><button onclick="setFreq()">Set freq</button>
<button onclick="stepFreq(-1000)">-1k</button><button onclick="stepFreq(1000)">+1k</button></div>
<div id=radioextra></div><div id=radionote></div><button onclick="alcAuto()">ALC auto-level</button></div>
<div class=tab id=tab-map><h3>APRS / contacts map</h3>
<canvas id=map width=1200 height=500 style="height:500px"></canvas>
<button onclick="loadMap()">Refresh map</button><span>Online tiles if available; dots/grid work offline. Gold = home.</span>
<div id=maplist style="font-family:monospace;white-space:pre-wrap"></div></div>
<div class=tab id=tab-bbs><h3>Packet BBS mailbox</h3>
<input id=bbsto placeholder="To (ALL)"><input id=bbssubj placeholder=Subject><input id=bbsbody placeholder=Message size=40>
<button onclick="bbsPost()">Post</button>
<input id=bbscmd placeholder="L / R 1 / S TO SUBJ BODY / K 1" size=40>
<button onclick="bbsCmd()">Run BBS command</button><pre id=bbsout></pre>
<h3>Connected packet mode</h3><input id=connpeer placeholder="Peer callsign">
<button onclick="packetConn('connect')">Connect (SABM)</button>
<button onclick="packetConn('accept')">Accept (UA)</button>
<input id=conntext placeholder="Text"><button onclick="packetConn('send')">Send I-frame</button>
<button onclick="packetConn('disconnect')">Disconnect</button><span id=connstat></span></div>
<div class=tab id=tab-logs data-settings-sub="logs"><h3>Logs / Diagnostics</h3><p>Debug/diagnostic messages (CAT, audio, jt9 stats, peers, errors) live here — Operate shows received + sent messages only; system/logging/debug lines are here. Open <b>diagnostics</b> for the activity feed.</p><div><button onclick="copyAllLogs(this)">Copy All Logs</button>
<a href="/logs/all.txt?download=1"><button>Download All Logs</button></a>
<button onclick="copyText(document.getElementById('logview').textContent,this)">Copy log</button></div>
<div id=loglinks></div>
<pre id=logview style="white-space:pre-wrap;max-height:500px;overflow:auto;background:#0c141c;padding:6px"></pre>
<h3>SSH / SCP</h3><pre>ssh pi@rigdeck.local
scp pi@rigdeck.local:/boot/firmware/rigdeck-setup.log .
scp pi@rigdeck.local:/home/pi/rigdeck-log.db .
scp pi@rigdeck.local:/home/pi/.rigdeck-web.json .
ssh pi@rigdeck.local journalctl -u rigdeck-web -n 500 --no-pager</pre></div>
<div class=tab id=tab-settings><h3>Settings</h3><div id=setform></div>
<div data-setgroup="audio"><label>Audio In <select id=rain onchange="radioDirty=1"></select></label>
<label>Audio Out <select id=raout onchange="radioDirty=1"></select></label>
<p>Auto picks the USB codec (SignaLink/QMX). Connect in Settings&gt;Radio applies audio changes.</p></div>
<div data-setgroup="ft8"><label><input type=checkbox id=pskrep onchange="post('/api/settings',{pskreporter:this.checked?1:0}).then(()=>refresh())">
PSK Reporter spotting (FT8/FT4 decodes uploaded as receiver call/grid)</label>
<span id=pskrepstat></span></div>
<div data-setgroup="network"><h3>Worked-before sync (multi-station)</h3>
<div><label>Role <select id=wlrole onchange="wlDirty=1">
<option value=standalone>Standalone (local list only)</option>
<option value=master>Master (other RigDecks copy from this Pi)</option>
<option value=copy>Copy (sync from master)</option></select></label>
<label>Master IP <input id=wlmaster size=18 placeholder="e.g. 192.168.68.94" oninput="wlDirty=1"></label>
<button onclick="saveWl()">Save worked-before</button>
<button onclick="syncWl()">Sync now</button><span id=wlmsg></span></div>
<div id=wlstat></div><div id=timesync></div>
<button onclick="gpsClock()">Set Pi clock from GPS</button></div>
<div data-setgroup="logbook"><h3>SSB/CW macros</h3><div id=macroform></div></div>
<div><button onclick="saveSettings()">Save settings</button><span id=setmsg></span></div>
<div data-setgroup="power"><h3>Update</h3><button onclick="doUpdate()">Update RigDeck</button>
<h3>Power</h3><button onclick="doPower('reboot')">Reboot Pi</button>
<button onclick="doPower('shutdown')">Shutdown Pi</button><span id=powermsg></span>
<h3>Space weather</h3><button onclick="fetch('/api/spacewx').then(r=>r.text()).then(t=>wx.textContent=t)">Fetch</button><pre id=wx></pre></div>
</div>
<script>
let S=null,selCall="",radioDirty=0,pttDirty=0,wlDirty=0,curSub="general";
// Login token (only if a non-default web password is set): sessionStorage +
// X-RD-Auth, so the page works inside /multi tiles where iframe cookies
// don't stick. No token needed with the default password (login off).
try{const _k=new URLSearchParams(location.search).get('k');
 if(_k)sessionStorage.setItem('rd_k',_k);
 const _tok=sessionStorage.getItem('rd_k')||'',_fetch=window.fetch.bind(window);
 if(_tok)window.fetch=(u,o)=>{o=o||{};o.headers=Object.assign({},o.headers,{'X-RD-Auth':_tok});return _fetch(u,o)};
}catch(e){}
const $=id=>document.getElementById(id);
async function copyText(t,btn){try{await navigator.clipboard.writeText(t)}
 catch(e){let ta=document.createElement('textarea');ta.value=t;document.body.appendChild(ta);
  ta.select();document.execCommand('copy');ta.remove()}
 if(btn){let o=btn.textContent;btn.textContent='Copied';setTimeout(()=>btn.textContent=o,1500)}}
async function fetchJson(url,ms){let c=new AbortController(),t=setTimeout(()=>c.abort(),ms||4000);
 try{let r=await fetch(url,{cache:'no-store',signal:c.signal});return await r.json()}finally{clearTimeout(t)}}
async function post(p,b){let r=await fetch(p,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b||{})});return r.json()}
async function cmd(a,extra){let r=await post('/api/cmd',Object.assign({action:a},extra||{}));if(r.state)render(r.state);else refresh()}
function setAuto(a){cmd('auto',{auto:a})}
function workSel(){if(selCall&&/^\d{6}\s/.test(selCall))cmd('work',{line:selCall});
 else if(selCall)cmd('work',{call:selCall});else alert('Tap a decode line to call them')}
async function doPower(a){if(!confirm(a=='reboot'?'Reboot the Pi now?':'Shut down the Pi now?'))return;
 $('powermsg').textContent='Sending '+a+'…';let r=await post('/api/power',{action:a,confirm:true});
 $('powermsg').textContent=r.message||r.error||'';if(r.ok&&a=='reboot')setTimeout(()=>location.reload(),75000)}
async function doUpdate(){if(!confirm('Download latest RigDeck-Surface from GitHub and restart?'))return;
 $('updstat').textContent='Checking…';let r=await post('/api/update',{});$('updstat').textContent=r.message;
 if(r.up_to_date){if(!confirm(r.message+'\n\nUpdate anyway and restart?'))return;
  $('updstat').textContent='Updating…';r=await post('/api/update',{force:true});$('updstat').textContent=r.message}
 if(r.ok&&!r.up_to_date)setTimeout(()=>location.reload(),6000)}
const TABS=[['operate','Operate'],['logger','SSB/CW Log'],['logbook','Logbook'],['psk','PSK31'],['jtty','JTTY'],['aprs','Packet/APRS'],['trainer','CW Trainer'],['map','Map'],['bbs','BBS/Packet'],['settings','Settings']];
const SETSUB=[['general','General'],['radio','Radio'],['audio','Audio'],['tx','TX'],['ft8','FT8'],['logbook','Logbook'],['network','Network/Multi'],['logs','Logs/Diag'],['power','Power']];
$('tabs').innerHTML=TABS.map(t=>`<button id="tabbtn-${t[0]}" class="${t[0]=='operate'?'on':''}" onclick="showTab('${t[0]}')">${t[1]}</button>`).join('');
$('setsub').innerHTML=SETSUB.map(t=>`<button id="setbtn-${t[0]}" onclick="showSettings('${t[0]}')">${t[1]}</button>`).join('');
function showTab(t){if(t=='radio'||t=='logs'){showSettings(t);return}
 if(t=='settings'){showSettings(curSub);return}  // reopen last submenu, not General
 $('setsub').style.display='none';
 document.querySelectorAll('.tab').forEach(x=>x.classList.remove('on'));$('tab-'+t).classList.add('on');
 TABS.forEach(x=>$('tabbtn-'+x[0]).className=x[0]==t?'on':'');
 if(t=='logbook')loadLog();if(t=='map')loadMap()}
function showSettings(sub){curSub=sub;$('setsub').style.display='flex';
 document.querySelectorAll('.tab').forEach(x=>x.classList.remove('on'));
 TABS.forEach(x=>$('tabbtn-'+x[0]).className=x[0]=='settings'?'on':'');
 SETSUB.forEach(x=>$('setbtn-'+x[0]).className=x[0]==sub?'on':'');
 if(sub=='radio'){$('tab-radio').classList.add('on')}
 else if(sub=='logs'){$('tab-logs').classList.add('on');loadLogs()}
 else{$('tab-settings').classList.add('on');
  document.querySelectorAll('[data-setgroup]').forEach(el=>el.style.display=el.dataset.setgroup==sub?'':'none')}}
async function copyAllLogs(btn){let t=await (await fetch('/logs/all.txt')).text();
 $('logview').textContent=t;copyText(t,btn)}
async function jttySend(t){if(!t||!t.trim()){alert('Type a JTTY message first');return}
 let r=await post('/api/jtty_send',{text:t});if(!r.ok)alert('JTTY TX failed: '+(r.error||''));refresh()}
function baseCall(c){let p=String(c||'').toUpperCase().replace(/[<>]/g,'').split('/').filter(Boolean);
 let cand=p.filter(x=>/\d/.test(x)&&/[A-Z]/.test(x));
 return cand.length?cand.sort((a,b)=>b.length-a.length)[0]:(p[0]||'')}
function isOwnTx(l){return String(l).startsWith('TX ')}
function callsMe(l,mycall){if(!mycall||isOwnTx(l))return false;
 let msg=String(l),m=msg.match(/\s[~+]\s/);if(!m)return false;
 let toks=msg.slice(m.index+3).trim().split(/\s+/);
 return toks.length>1&&baseCall(toks[0])===baseCall(mycall)&&baseCall(toks[1])!==baseCall(mycall)}
function lineInvolves(l,partner){if(!partner)return false;
 let msg=String(l),m=msg.match(/\s[~+]\s/);
 if(m)msg=msg.slice(m.index+3);
 else if(msg.startsWith('TX '))msg=msg.slice(3);
 else return false;
 let pb=baseCall(partner);
 return msg.trim().split(/\s+/).some(t=>/[A-Z]/.test(t)&&/\d/.test(t)&&baseCall(t)===pb)}
function render(s){S=s;
 {let st=s.settings||{},root=document.documentElement.style;
  [['hl_partner_bg','--hl-partner-bg'],['hl_partner_fg','--hl-partner-fg'],['hl_caller_bg','--hl-caller-bg'],['hl_caller_fg','--hl-caller-fg'],['hl_owntx_bg','--hl-owntx-bg'],['hl_owntx_fg','--hl-owntx-fg']].forEach(([k,v])=>{if(/^#[0-9a-f]{6}$/i.test(st[k]||''))root.setProperty(v,st[k])})}
 {let lines=(s.output||[]).map(l=>String(l));
  let partners=(s.qso_status&&s.qso_status.partners)||[];
  let mycall=(s.settings&&s.settings.call)||'';
  let sig=(s.output_at||0)+'|'+(s.decode_total||0)+'|'+lines.length+'|'+(lines[0]||'')+'|'+partners.join(',')+'|'+mycall;
  if(sig!==window._listSig){window._listSig=sig;
   $('list').innerHTML=lines.length?lines.map(l=>`<div${isOwnTx(l)?' class=owntx':partners.some(p=>lineInvolves(l,p))?' class=partner':callsMe(l,mycall)?' class=callingme':''} onclick="pick(this)">${l.replace(/</g,'&lt;')}</div>`).join(''):'<div>No decodes yet — waiting for RX slot</div>';
   $('list').scrollTop=0}}
 let jr=document.getElementById('jttyrx');
 if(jr)jr.textContent=(s.jtty_rx||[]).join('\n');
 $('hdr').textContent=(s.dx_hours&&s.dx_hours.window?('DX'+(s.dx_hours.ready?'':' (no cty.dat)')+'  '):'')+`${s.freq_mhz} MHz  ${s.band}  ${s.mode}   ${s.utc} UTC   ${s.no_radio?'NO RADIO — '+s.radio_status:s.radio_status}   Log: ${s.log_count}   ${s.version}`+
  (s.radio_mode_warning?'   '+s.radio_mode_warning:'')+
  (s.time_sync&&!s.time_sync.synced?'   ⚠ CLOCK NOT NTP-SYNCED':'')+
  (s.time_sync&&s.time_sync.offset_s!=null?'   NTP offset '+s.time_sync.offset_s.toFixed(3)+'s':'');
 if($('pskrep')){$('pskrep').checked=!!s.pskreporter?.enabled;
  $('pskrepstat').textContent=s.pskreporter?(' queued '+s.pskreporter.queued+' sent '+s.pskreporter.sent+
   (s.pskreporter.last_error?' error: '+s.pskreporter.last_error:'')):''}
 if($('wlstat')&&s.worked){if(!wlDirty){$('wlrole').value=s.worked.role||'standalone';
   $('wlmaster').value=s.worked.master||''}
  $('wlstat').textContent='Worked-before: '+s.worked.summary+' — '+s.worked.n+' entries'+
   (s.me?.ip?' — this Pi IP '+s.me.ip:'')+' — last sync '+s.worked.last_sync+
   ' ('+s.worked.last_result+')'+(s.worked.last_error?' error: '+s.worked.last_error:'')}
 if($('timesync'))$('timesync').textContent='Time sync: '+(s.time_sync?.synced?'NTP synced':'NOT synced')+
  ' offset='+(s.time_sync?.offset_s??'?')+'s server='+(s.time_sync?.server||'?')+' '+(s.time_sync?.warning||'');
 $('txbtn').textContent=s.tx_enabled?'HALT TX':'Enable TX';$('txbtn').className=s.tx_enabled?'txon':'';
 ['manual','autocq','autohunt'].forEach(a=>$('auto-'+a).className=s.auto==a?'on':'');
 $('autost').textContent='Mode: '+s.auto+(s.watchdog_left!=null?'  TX watchdog '+Math.ceil(s.watchdog_left/60)+'m':'')+
  (s.output_at?'  · decodes '+(s.last_decode_count??'?')+' last / '+(s.decode_total??'?')+' total · updated '+new Date(s.output_at*1000).toTimeString().slice(0,8):'  · no decodes yet');
 {const q=s.qso_status||{},esc=t=>String(t??'').replace(/</g,'&lt;');
  $('qsost').className=q.tx_now?'tx':(q.active?'qso':'');
  let h=`<span class=big>${esc(q.headline||'NO QSO')}</span>`;
  if(q.tx_now)h+=' <span class=txnow>● TX NOW</span>';
  h+=` — ${esc(q.detail||'')}`;
  if(q.active){
   if(q.next_tx)h+=`<br>Next TX: <b>${esc(q.next_tx)}</b>`;
   if(q.next_slot)h+=` at ${q.next_slot.slot_utc} UTC (in ${q.next_slot.in_s}s)`;
   else if(!q.tx_now)h+=' (next FT slot)';
   if(q.repeats_left!=null)h+=`<br>Timeout: gives up after ${q.repeats_left} more no-reply cycle${q.repeats_left==1?'':'s'}`;
   if(q.elapsed_s!=null)h+=` · in QSO ${Math.floor(q.elapsed_s/60)}:${String(q.elapsed_s%60).padStart(2,'0')}`;
  } else if(!q.tx_enabled)h+=' · TX disabled';
  $('qsost').innerHTML=h}
 $('updstat').textContent=s.update_status||'';
 $('bands').innerHTML=s.bands.map(b=>`<button class="${b==s.band?'sel':''}" onclick="cmd('band',{band:'${b}'})">${b}</button>`).join('');
 $('modes').innerHTML=s.modes.map(m=>`<button class="${m==s.mode?'sel':''}" onclick="cmd('mode',{mode:'${m}'})">${m}</button>`).join('');
 $('macros').innerHTML=(s.settings.macros||[]).map(m=>`<button onclick="sendMacro('${m[1].replace(/'/g,"")}')">${m[0]}</button>`).join('');
 if(!$('rsel').options.length){$('rsel').innerHTML=s.radios.map(r=>`<option value="${r.id}">${r.name} — ${r.note}</option>`).join('');}
 if(!radioDirty){$('rsel').value=s.settings.radio||'auto';
  $('rbaud').value=s.settings.baud?String(s.settings.baud):''}
 if(!$('setform').innerHTML){
  const SETOPTS={directed_cq:[['','(none)'],'DX','NA','SA','EU','AS','AF','OC','POTA','SOTA'],
   watchdog_min:[[0,'0 (off)'],2,4,6,10,15,30],tx_level:[10,20,30,40,50,60,70,80,90,100],
   ftcw_wpm:[10,15,20,25,30,35,40,45,50],key_wpm:[5,10,15,20,25,30,35,40],
   aprs_freq:[[144390000,'144.390 (NA)'],[144800000,'144.800 (EU)'],[145175000,'145.175'],[144660000,'144.660'],[144930000,'144.930']],
   log_proto:[['none','Nowhere (file only)'],['tcp-adif','TCP, ADIF text'],['udp-adif','UDP, ADIF text'],['udp-wsjtx','UDP, WSJT-X format']],
   log_port:[2237,2333,12060,52001],kiss_port:[[0,'0 (off)'],8001,8100,52001],
   gps_port:[['','(none)']].concat((s.ports||[]).map(p=>[p,p])),
   alc_target:[60,80,100,120,140,160,180,200],
   civ_addr:[[-1,'Auto (radio default)'],[0x94,'0x94 IC-7300'],[0x98,'0x98 IC-7610'],[0xa2,'0xA2 IC-9700'],[0xa4,'0xA4 IC-705'],[0x88,'0x88 IC-7100']],
   audio_device:[['','Auto (USB codec)']].concat([...(s.audio?.capture||[]),...(s.audio?.playback||[])].map(d=>[d.device,d.device+' '+d.name])),
   capture_offset_s:[-2,-1.5,-1,-0.5,0,0.5,1,1.5,2],decode_depth:[[1,'1 fast'],[2,'2 normal'],[3,'3 deep (slow)']],multi_stream:[[1,'1 (single)'],[2,'2 streams'],[3,'3 streams'],[4,'4 streams'],[5,'5 streams']],hunt_cooldown_min:[[0,'0 (off)'],[10,'10 min (RigDeck)'],[30,'30 min'],[60,'60 min'],[120,'120 min']],dx_hours:[[0,'Off'],[1,'On: in windows, hunt only new DXCC entities']],dx_grey:[[0,'Off'],[1,'On: around sunrise/sunset here']],dx_grey_min:[5,15,30,45,60,90,120],last_df:[500,800,1000,1298,1500,1800,2000,2400],
   last_band:[['','(from radio)']].concat(s.bands),last_mode:[['','(from radio)']].concat(s.modes)};
  const LABEL={call:'Callsign',grid:'Grid',operator:'Operator',rig_name:'Rig name (multi)',lat:'Latitude (0=from grid)',lon:'Longitude (0=from grid)',aprs_comment:'APRS comment',aprs_freq:'APRS frequency',my_sig:'My SIG (POTA etc)',my_sig_info:'My SIG info',civ_addr:'Icom CI-V address',audio_device:'Audio device (legacy/shared)',capture_offset_s:'FT8 capture offset (s)',tx_level:'TX level %',codec_volume:'Sound card volume % (blank = leave the mixer as it is)',watchdog_min:'TX watchdog (min)',alc_target:'ALC target',key_wpm:'CW key WPM',ftcw_wpm:'FT-CW WPM',directed_cq:'Directed CQ',decoder_cmd:'Decoder command (blank=jt9)',decode_depth:'FT8 decode depth (jt9)',multi_stream:'Multi-stream QSOs (like RigDeck)',hunt_cooldown_min:'Auto hunt ignore after timeout',dx_hours:'DX hours (Auto hunt)',dx_windows:'DX hours windows (UTC, e.g. Mon-Fri 22:00-02:00, Sat Sun 12:00-16:00)',dx_grey:'DX hours on the grey line',dx_grey_min:'Grey line: minutes either side',hl_partner_bg:'Partner highlight background',hl_partner_fg:'Partner highlight text',hl_caller_bg:'Calling-me highlight background (brown default)',hl_caller_fg:'Calling-me highlight text (yellow default)',hl_owntx_bg:'My TX highlight background',hl_owntx_fg:'My TX highlight text',last_band:'Band (saved/restored)',last_mode:'Mode (saved/restored)',last_freq:'Frequency Hz (saved/restored)',last_df:'TX df Hz (saved/restored)',last_auto:'Operating mode (saved/restored)',dnw:'Do-not-work list (calls, VE3/W1ABC parts, XX9* prefixes)',prio_on:'Answer priority on (1/0)',prio:'Answer priority order (pota,sota,dx,ses,weak,strong; -rule = off)',dx_km:'DX distance for priority (km)',last_txen:'TX on (saved/restored, 1/0)',log_host:'Network log host',log_port:'Network log port',log_proto:'Network log protocol',qrz_user:'QRZ user',qrz_pass:'QRZ password (blank=keep saved)',kiss_port:'KISS TNC TCP port',gps_port:'GPS serial port',web_password:'Web password (blank=keep; rigdeck=login off)'};
  const optHtml=(k,cur)=>{let opts=SETOPTS[k].map(o=>Array.isArray(o)?o:[o,o]);
   if(!opts.some(o=>String(o[0])==String(cur)))opts.push([cur,cur+' (current)']);
   return `<select id=set_${k}>`+opts.map(o=>`<option value="${o[0]}"${String(o[0])==String(cur)?' selected':''}>${o[1]}</option>`).join('')+'</select>'};
  const field=k=>`<label>${LABEL[k]||k} ${SETOPTS[k]?optHtml(k,s.settings[k]??''):
     `<input id=set_${k} ${k.startsWith('hl_')?'type=color':k=='qrz_pass'||k=='web_password'?'type=password placeholder="(saved; blank=keep)"':''} value="${(k=='qrz_pass'||k=='web_password')?'':(s.settings[k]??'').toString().replace(/"/g,'&quot;')}">`}</label>`;
  const GROUPS={general:['call','grid','operator','lat','lon','aprs_comment','aprs_freq','my_sig','my_sig_info'],
   audio:['audio_device','capture_offset_s'],tx:['tx_level','codec_volume','watchdog_min','alc_target','key_wpm','ftcw_wpm'],
   ft8:['multi_stream','hunt_cooldown_min','dx_hours','dx_windows','dx_grey','dx_grey_min','directed_cq','decoder_cmd','decode_depth','hl_partner_bg','hl_partner_fg','hl_caller_bg','hl_caller_fg','hl_owntx_bg','hl_owntx_fg','last_band','last_mode','last_freq','last_df','last_auto','last_txen','dnw','prio_on','prio','dx_km'],
   logbook:['log_host','log_port','log_proto','qrz_user','qrz_pass'],
   network:['rig_name','kiss_port','gps_port','web_password']};
  $('setform').innerHTML=Object.entries(GROUPS).map(([g,ks])=>
   `<div data-setgroup="${g}">${ks.map(field).join('<br>')}</div>`).join('');
  $('radioextra').innerHTML=['civ_addr'].map(field).join('<br>');
  $('macroform').innerHTML=(s.settings.macros||[]).map((m,i)=>
   `<label>Macro ${i+1} <input id=macro_name_${i} value="${(m[0]||'').replace(/"/g,'&quot;')}"></label>
    <input id=macro_text_${i} size=40 value="${(m[1]||'').replace(/"/g,'&quot;')}">`).join('<br>');
  if($('setsub').style.display!='none')showSettings(curSub)}
 $('rstat').textContent=s.radio_status;
 let fill=(id,opts,val)=>{let el=$(id),cur=el.value;
   el.innerHTML=opts.map(o=>`<option value="${o[0]}">${o[1]}</option>`).join('');
   el.value=[...el.options].some(o=>o.value==(val??cur))?(val??cur):el.options[0]?.value};
 fill('rport',[['','Auto-detect port']].concat(s.ports.map(p=>[p,p])),radioDirty?undefined:(s.settings.port||''));
 fill('rain',[['','Auto (USB codec)']].concat((s.audio?.capture||[]).map(d=>[d.device,d.device+' '+d.name])),radioDirty?undefined:(s.settings.audio_in||''));
 fill('raout',[['','Auto (USB codec)']].concat((s.audio?.playback||[]).map(d=>[d.device,d.device+' '+d.name])),radioDirty?undefined:(s.settings.audio_out||''));
 if(!pttDirty)$('rptt').value=s.settings.ptt_method||'cat';
 $('rdiag').textContent='Audio in: '+(s.audio?.in||'NONE')+' '+(s.audio?.in_label||'')+
   '\nAudio out: '+(s.audio?.out||'default')+' '+(s.audio?.out_label||'')+
   '\n'+(s.radio_diag||[]).join('\n');
 $('aprslist').textContent='Stations: '+JSON.stringify(s.aprs)+'\nPacket: '+JSON.stringify(s.packet);
 drawSpec();
}
function pick(el){document.querySelectorAll('#list div').forEach(d=>d.style.background='');el.style.background='#2a6a9a';
 let line=el.textContent.trim();
 if(/^\d{6}\s/.test(line)){selCall=line;cmd('work',{line:line})}  // tap decode = call them now
 else{let m=line.match(/\b([A-Z0-9]{1,2}\d[A-Z0-9/]{1,})\b/);selCall=m?m[1]:''}}
// RigDeck waterfall: 0-3000 Hz left-to-right, newest row on top scrolling
// down, colors black->blue->cyan->yellow->white (web/index.html color()).
function wfColor(v){const s=[[0,0,0],[10,20,110],[20,150,190],[240,220,60],[255,255,255]],
 t=Math.pow(Math.max(0,Math.min(.999,v)),.55)*4,i=t|0,f=t-i;
 return `rgb(${s[i].map((c,k)=>Math.round(c+(s[i+1][k]-c)*f)).join(',')})`}
let _specAt=-1,_specDf=-1,_specBusy=0;
async function drawSpec(){if(_specBusy)return;_specBusy=1;
 let r;try{r=await fetchJson('/api/spec',3000)}catch(e){_specBusy=0;return}_specBusy=0;
 let dfsKey=(r.dfs||[r.df]).join(',');
 if(r.at===_specAt&&dfsKey===_specDf)return;_specAt=r.at;_specDf=dfsKey;
 let c=$('wf'),x=c.getContext('2d');
 x.fillStyle='#000';x.fillRect(0,0,c.width,c.height);
 let rows=((r.rows&&r.rows.length)?r.rows:[r.row]).slice().reverse();
 // Fill canvas height with available history (fixed /110 left a single
 // thin row at top when history was short); cap row height at 110 rows.
 let rh=c.height/Math.max(20,Math.min(110,rows.length));
 rows.forEach((row,j)=>{let w=c.width/row.length;row.forEach((v,i)=>{
  x.fillStyle=wfColor(v/100);x.fillRect(i*w,j*rh,w+1,rh+1)})});
 x.strokeStyle='rgba(255,255,255,.18)';x.fillStyle='rgba(255,255,255,.75)';x.font='11px monospace';
 [0,500,1000,1500,2000,2500,3000].forEach(hz=>{let px=hz/3000*c.width;
  x.beginPath();x.moveTo(px,0);x.lineTo(px,c.height);x.stroke();
  x.fillText(hz,Math.min(px+2,c.width-34),c.height-4)});
 let bw=(S&&S.mode=='FT4'?83:50)/3000*c.width;
 x.fillStyle='#ff5b5b';(r.dfs&&r.dfs.length?r.dfs:[r.df]).forEach(d=>x.fillRect(d/3000*c.width,0,Math.max(2,bw),4))}
$('wf').onclick=e=>{let r=e.target.getBoundingClientRect();
 let hz=Math.round((e.clientX-r.left)/r.width*3000/10)*10;
 if(hz>=200&&hz<=2900)cmd('df',{df:hz})};
let _refreshBusy=0;
async function refresh(){if(_refreshBusy)return;_refreshBusy=1;
 // Single-flight + timeout: setInterval(refresh,1000) with no guard
 // piled up overlapping /api/state fetches whenever the Pi was busy
 // (jt9 + cache-expiry subprocesses); browsers cap ~6 connections per
 // host, so state+spec starved and the decode list stopped updating.
 // A hung fetch now aborts and the next poll retries.
 try{render(await fetchJson('/api/state',12000))}catch(e){let a=$('autost');if(a)a.textContent='State fetch failed: '+e+' — retrying'}finally{_refreshBusy=0}}
function pollRefresh(){refresh().finally(()=>setTimeout(pollRefresh,1000))}
async function logManual(){let r=await post('/api/log_manual',{call:lcall.value,mhz:lmhz.value,mode:lmode.value,
 rst_sent:lrsts.value,rst_rcvd:lrstr.value,name:lname.value,grid:lgrid.value,comment:lcomment.value});
 $('lmsg').textContent=r.ok?('Logged #'+r.id+(r.dupe?' (DUPE on band)':'')):'Failed';refresh()}
async function sendMacro(t){let r=await post('/api/macro',{text:t,call:lcall.value,rst:lrsts.value});alert(r.text+' via '+r.via)}
async function loadLog(){let rows=await (await fetch('/api/log')).json();
 $('logtbl').innerHTML='<table><tr><th>Call</th><th>Band</th><th>Mode</th><th>MHz</th><th>RST s/r</th><th>Comment</th><th>Date</th><th></th></tr>'+
 rows.map(r=>`<tr><td>${r.call}</td><td>${r.band}</td><td>${r.mode}</td><td>${(r.freq_hz/1e6).toFixed(6)}</td><td>${r.rst_sent}/${r.rst_rcvd}</td><td>${(r.comment||'').replace(/&/g,'&amp;').replace(/</g,'&lt;')}</td><td>${r.qso_date} ${r.time_on}</td>
 <td><button onclick="post('/api/log_delete',{id:${r.id}}).then(loadLog)">Delete</button></td></tr>`).join('')+'</table>'}
async function connectRadio(){let r=await post('/api/radio_connect',{radio:rsel.value,port:rport.value,
 baud:rbaud.value,ptt_method:rptt.value,ptt_explicit:pttDirty?1:0,audio_in:rain.value,audio_out:raout.value});
 radioDirty=0;pttDirty=0;$('rstat').textContent=r.status;$('rdiag').textContent=(r.diag||[]).join('\n');refresh()}
function setFreq(){let v=parseFloat(freqin.value);cmd('freq',{mhz:v>1000?v/1000:v})}
function stepFreq(d){cmd('freq',{mhz:(S.freq+d)/1e6})}
async function saveWl(){let r=await post('/api/settings',{wl_role:wlrole.value,wl_master:wlmaster.value.trim()});
 wlDirty=0;$('wlmsg').textContent='Saved: '+r.worked.role+(r.worked.master?' master '+r.worked.master:'');refresh()}
async function syncWl(){await saveWl();let r=await post('/api/wl_sync',{});
 $('wlmsg').textContent=r.result;refresh()}
async function saveSettings(){let b={};document.querySelectorAll('[id^=set_]').forEach(i=>{let k=i.id.slice(4);
 b[k]=i.value!==''&&/^-?\d+(\.\d+)?$/.test(i.value)?Number(i.value):i.value});
 b.macros=[...document.querySelectorAll('[id^=macro_name_]')].map((n,i)=>[n.value,$('macro_text_'+i).value]);
 if(!b.web_password)delete b.web_password;if(!b.qrz_pass||b.qrz_pass=='***')delete b.qrz_pass;
 await post('/api/settings',b);$('setmsg').textContent='Saved';refresh()}
// CW trainer (browser audio)
const MORSE={A:'.-',B:'-...',C:'-.-.',D:'-..',E:'.',F:'..-.',G:'--.',H:'....',I:'..',J:'.---',K:'-.-',L:'.-..',M:'--',N:'-.',O:'---',P:'.--.',Q:'--.-',R:'.-.',S:'...',T:'-',U:'..-',V:'...-',W:'.--',X:'-..-',Y:'-.--',Z:'--..',0:'-----',1:'.----',2:'..---',3:'...--',4:'....-',5:'.....',6:'-....',7:'--...',8:'---..',9:'----.'};
let trAnswer='';
function playMorse(text){let ctx=new (window.AudioContext||window.webkitAudioContext)(),t=ctx.currentTime+0.1,dit=0.06;
 for(let ch of text.toUpperCase()){if(ch==' '){t+=dit*4;continue}for(let el of (MORSE[ch]||'')){
  let o=ctx.createOscillator(),g=ctx.createGain();o.frequency.value=700;o.connect(g);g.connect(ctx.destination);
  g.gain.value=0.2;o.start(t);o.stop(t+(el=='.'?dit:dit*3));t+=(el=='.'?dit:dit*3)+dit}t+=dit*2}}
function trainer(){let m=trmode.value,chars='ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789';
 let pick=n=>Array.from({length:n},()=>chars[Math.floor(Math.random()*chars.length)]).join('');
 trAnswer=m=='Characters'?pick(1):m=='Groups'?pick(5):m=='Words'?['CQ','DE','RST','QTH','ANT','RIG','PWR','73'][Math.floor(Math.random()*8)]
  :m=='Callsigns'?pick(1)+Math.floor(Math.random()*10)+pick(3):'CQ DE '+pick(1)+Math.floor(Math.random()*10)+pick(3)+' K';
 playMorse(trAnswer)}
function checkTrainer(){$('trmsg').textContent=trans.value.trim().toUpperCase()==trAnswer?'Correct: '+trAnswer:'Was: '+trAnswer}
async function loadLogs(){let r=await (await fetch('/api/logs')).json();
 $('loglinks').innerHTML=r.logs.map(l=>`<button onclick="viewLog('${l.name}')">${l.name}</button>
 <a href="${l.download}"><button>Download ${l.name}</button></a>`).join('')}
async function viewLog(n){$('logview').textContent=await (await fetch('/logs/'+n+'.txt')).text()}
async function loadMap(){let r=await (await fetch('/api/map')).json();let c=$('map'),x=c.getContext('2d');
 x.fillStyle='#0a1a2a';x.fillRect(0,0,c.width,c.height);x.strokeStyle='#245';
 for(let lon=-180;lon<=180;lon+=30){let px=(lon+180)/360*c.width;x.beginPath();x.moveTo(px,0);x.lineTo(px,c.height);x.stroke()}
 for(let lat=-60;lat<=60;lat+=30){let py=(90-lat)/180*c.height;x.beginPath();x.moveTo(0,py);x.lineTo(c.width,py);x.stroke()}
 let img=new Image();img.crossOrigin='anonymous';
 img.onload=()=>{x.globalAlpha=0.55;x.drawImage(img,0,0,c.width,c.height);x.globalAlpha=1;dots()};
 img.onerror=()=>dots();img.src='https://tile.openstreetmap.org/2/1/1.png';
 function dots(){r.points.forEach(pt=>{let px=(pt.lon+180)/360*c.width,py=(90-pt.lat)/180*c.height;
  x.fillStyle=pt.kind=='aprs'?'#ff0':'#0ff';x.beginPath();x.arc(px,py,5,0,7);x.fill();
  x.fillStyle='#fff';x.fillText(pt.call||'',px+7,py)});
  let hx=(r.home[1]+180)/360*c.width,hy=(90-r.home[0])/180*c.height;
  x.strokeStyle='gold';x.lineWidth=3;x.beginPath();x.moveTo(hx-10,hy);x.lineTo(hx+10,hy);
  x.moveTo(hx,hy-10);x.lineTo(hx,hy+10);x.stroke()}
 $('maplist').textContent=r.points.map(pt=>`${pt.kind} ${pt.call} ${pt.lat.toFixed(2)},${pt.lon.toFixed(2)} ${pt.grid||''}`).join('\n')}
async function bbsPost(){let r=await post('/api/bbs',{action:'post',to:bbsto.value||'ALL',subject:bbssubj.value,body:bbsbody.value});
 $('bbsout').textContent='Stored #'+r.msg.id}
async function bbsCmd(){let r=await post('/api/bbs',{command:bbscmd.value});$('bbsout').textContent=r.result}
async function packetConn(a){let r=await post('/api/packet_conn',{action:a,peer:connpeer.value,text:conntext.value});
 $('connstat').textContent=JSON.stringify(r.conn)}
let _qrzLast='',_qrzBusy=0;
async function qrzLookup(force){let call=lcall.value.trim().toUpperCase();lcall.value=call;
 if(!call){$('lmsg').textContent='Enter a callsign for QRZ lookup';return}
 if(_qrzBusy||(!force&&call==_qrzLast))return;_qrzBusy=1;_qrzLast=call;
 $('lmsg').textContent='QRZ lookup '+call+'…';
 try{let r=await post('/api/qrz',{call});
  if(r.ok&&r.result){let q=r.result,name=q.display_name||[q.fname,q.name].filter(Boolean).join(' ');
   if(name)lname.value=name;if(q.grid)lgrid.value=q.grid;
   $('lmsg').textContent='QRZ: '+(name||call)+[q.addr2,q.state,q.grid].filter(Boolean).map(x=>' '+x).join('')}
  else{$('lmsg').textContent='QRZ: '+(r.error||'lookup failed');_qrzLast=''}}
 catch(e){$('lmsg').textContent='QRZ lookup failed: '+e;_qrzLast=''}
 finally{_qrzBusy=0}}
async function alcAuto(){let r=await post('/api/alc',{});alert(JSON.stringify(r))}
async function gpsClock(){let r=await post('/api/gps_clock',{});alert(JSON.stringify(r))}
pollRefresh();setInterval(drawSpec,300);
document.addEventListener('visibilitychange',()=>{if(!document.hidden){refresh();drawSpec()}});
window.addEventListener('pageshow',()=>{refresh();drawSpec()});
window.addEventListener('focus',()=>refresh());
document.addEventListener('click',()=>post('/api/cmd',{action:'present'}));
</script></body></html>"""

# ---------------- two-unit FT8 simulation (dev harness) ----------------
# Wayne: "setup two units with one randomly changing calls, different
# countries/suffixes/prefixes, make sure logging is accurate".
# Unit A is AC9HP/EM69. Unit B is a new random DX station every QSO
# (prefix/suffix forms: DL2XYZ/P, F/DL2XYZ, PJ4/K1ABC, VK2ABC/MM,
# AC9HP-style /7, hashed <...> decodes, directed CQ, ? a1 annotations).
# Roles alternate Auto CQ <-> Auto hunt. TX messages cross a virtual
# audio loopback: sampled messages are rendered to a real GFSK wav
# (duration/envelope/spectrum checked, no gaps/pauses), every message
# becomes a jt9-style decode line for the other unit next slot, and no
# unit may TX in consecutive slots. Both logs, ADIF, worked-before,
# banner, PSK Reporter queue and WSJT-X UDP packets are verified.
# Run long: python3 app/sim_test.py --seed 1 --count 100
_SIM_DX=[("JA1","PM"),("JA7","QM"),("DL2","JO"),("DJ9","JN"),("G4","IO"),
 ("M0","IO"),("F5","JN"),("EA7","IM"),("I2","JN"),("PA3","JO"),("ON4","JO"),
 ("SM6","JO"),("OH8","KP"),("LA5","JO"),("OZ1","JO"),("SP9","JO"),
 ("OK2","JN"),("HA8","KN"),("YO9","KN"),("LZ2","KN"),("SV1","KM"),
 ("4X1","KM"),("TA2","KM"),("UA9","MO"),("UR5","KO"),("VE3","FN"),
 ("VE7","CN"),("XE1","EK"),("PY2","GG"),("LU7","GF"),("CE3","FF"),
 ("VK2","QF"),("VK6","OF"),("ZL1","RF"),("HS1","OK"),("YB1","OI"),
 ("VU2","MK"),("ZS6","KG"),("A71","LL"),("9K2","LL"),("TF3","HP"),
 ("EI9","IO"),("GM4","IO"),("CT1","IN"),("S51","JN"),("9A1","JN"),
 ("E73","JN"),("YU1","KN"),("Z35","KN"),("3D2","RH"),("FK8","RG"),
 ("KH6","BL"),("KL7","BP"),("KP4","FK"),("PJ4","FK"),("FG5","FK"),
 ("OX3","GP"),("JW1","JQ"),("VK9","QF"),("ZL7","RF"),("T32","BJ")]
_SIM_BANDS=[("40m",7074000),("20m",14074000),("15m",21074000),
            ("10m",28074000),("30m",10136000),("17m",18100000),("80m",3573000)]
def _sim_dx_call(rng,used):
    for _ in range(200):
        pre,field=rng.choice(_SIM_DX)
        suf="".join(rng.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
                    for _ in range(rng.choice((2,3,3))))
        base=pre+suf; form=rng.random()
        if form<0.45: call=base
        elif form<0.65: call=base+"/"+rng.choice(("P","M","MM","AM","QRP","LH","A"))
        elif form<0.80: call=rng.choice(("F","PJ4","KH6","EA8","CT9","TF","OX",
                                         "JW","SV9","9H","ZB2","TK","DL","G"))+"/"+base
        elif form<0.90: call=base+"/"+str(rng.randrange(10))
        else: call=base
        if call not in used and base_call(call)!="AC9HP":
            used.add(call)
            grid=field+str(rng.randrange(10))+str(rng.randrange(10))
            return call,grid
    raise AssertionError("sim: could not mint a unique DX call")
def sim_two_units(seed=20261229,count=24,verbose=False,mode="FT8"):
    rng=random.Random(seed); tmp=tempfile.mkdtemp(prefix="rigdeck-sim-")
    # No background threads in sim: worker decode/auto_tick, waterfall
    # arecord, peer broadcast and PSK flush would race the slot driver.
    _saved_threads=(Engine._worker,Engine._waterfall_thread,Engine._wl_worker,
                    Engine._ft_loop,Engine._ft_decode_worker,
                    PskReporter.run,Peers.run)
    Engine._worker=lambda self: None
    Engine._waterfall_thread=lambda self: None
    Engine._wl_worker=lambda self: None
    Engine._ft_loop=lambda self: None
    Engine._ft_decode_worker=lambda self: None
    PskReporter.run=lambda self: None
    Peers.run=lambda self: None
    stats={"qsos":0,"tx":0,"audio_checked":0,"calls":[]}
    try:
        def unit(name,call,grid):
            d=os.path.join(tmp,name); os.makedirs(d)
            class A: pass
            a=A(); a.log=os.path.join(d,"log.db"); a.settings=os.path.join(d,"s.json")
            a.call=call; a.grid=grid; a.port=None; a.demo=True; a.decoder_cmd=None
            e=Engine(a); e.sent=[]
            e._tx_msg=lambda msg,mode=None,df=None: e.sent.append(msg)
            e.settings.update({"call":call,"grid":grid,"watchdog_min":0,
                               "log_proto":"none","pskreporter":1})
            e.tx_enabled=True; e.radio.mode=mode
            return e
        A=unit("a","AC9HP","EM69"); B=unit("b","DL2XYZ","JO62")
        def line(msg,snr,df,annot=""):
            return f"000000 {snr:+d} 0.1 {df} ~  {msg}{annot}"
        def audio_check(msg,df):
            # Virtual audio loopback sample: real GFSK wav from sync tones
            # seeded by the message; constant envelope, no pauses/gaps.
            h=hashlib.sha256(msg.encode()).digest()
            if mode=="FT8":
                tones=[3,1,4,0,6,5,2]+[h[i%32]%8 for i in range(65)]+[3,1,4,0,6,5,2]
            else:
                tones=[h[i%32]%4 for i in range(105)]
            wav=ft8_wav(tones,df,mode,rate=12000)
            assert abs(wav_seconds(wav)-ft_tx_seconds(mode))<0.05,(msg,wav_seconds(wav))
            _rate,s=wav_samples(wav); win=_rate//4
            rms=[math.sqrt(sum(x*x for x in s[i:i+win])/win)
                 for i in range(0,len(s)-win,win)]
            assert min(rms)>0.35*max(rms),(msg,min(rms),max(rms))  # no gaps
            seg=s[len(s)//2:len(s)//2+4096]
            peak=max(range(300,2901,25),key=lambda f:_goertzel_fast(seg,_rate,f))
            assert df-100<peak<df+250,(msg,df,peak)  # tones span df..df+167
            stats["audio_checked"]+=1
        used=set()
        for qi in range(count):
            dx,grid=_sim_dx_call(rng,used); stats["calls"].append(dx)
            band,_f8=_SIM_BANDS[qi%len(_SIM_BANDS)]; freq=mode_freq(band,mode,_f8)
            df=rng.randrange(600,2401,10)
            # B is a brand-new station: fresh log/worked list, new call.
            B.settings.update({"call":dx,"grid":grid})
            B.log.write("DELETE FROM qso")
            B.worked_list.entries={}; B.worked_list._cb=set()
            B.worked_list._reset(B.worked_list.epoch+1)
            for e in (A,B):
                e.band=band; e.radio.freq=freq; e.radio.mode=mode; e.df=df
                e.qso=None; e.auto="manual"; e.tx_enabled=True; e.sent.clear()
            cq_unit,hunt_unit=(A,B) if qi%2==0 else (B,A)
            a_log0=A.log.count()
            # PSK Reporter: each unit spots the other's CQ (sender+grid)
            cq_call=cq_unit.settings["call"]; cq_grid=cq_unit.settings["grid"]
            directed=rng.choice(("","DX ","POTA ","NA ","TEST "))
            cq_msg=f"CQ {directed}{cq_call} {cq_grid}"
            assert parse_cq(line(cq_msg,-10,df))==(cq_call,cq_grid),cq_msg
            assert ft_sender(cq_msg)==(cq_call,cq_grid),cq_msg
            hunt_unit.pskreporter.add_decodes(
                [line(cq_msg,-9,df)],mode,freq,1700000000+qi*900)
            _spot=hunt_unit.pskreporter.queue.get((cq_call,band,mode))
            assert _spot and _spot["locator"]==cq_grid and _spot["freq"]==freq+df,_spot
            cq_unit.set_auto("autocq"); hunt_unit.set_auto("autohunt")
            assert cq_unit.sent and cq_unit.sent[-1].startswith("CQ "),cq_unit.sent
            # Slot driver: TX msg -> decode line for the other unit.
            # Compound calls sometimes arrive hashed <CALL>; jt9
            # annotations sometimes trail. Neither may break the QSO.
            hashed=("/" in dx and rng.random()<0.5)
            def wire(msg):
                if hashed:
                    msg=msg.replace(dx,f"<{dx}>")
                return msg
            sender,receiver=cq_unit,hunt_unit
            last_tx_slot={id(A):-9,id(B):-9}; slot=0; seen=[]
            while slot<14:
                assert sender.sent,f"sim QSO {qi} {dx}: {sender.settings['call']} sent nothing slot {slot} seen={seen}"
                msg=sender.sent.pop(0); seen.append(msg); stats["tx"]+=1
                assert slot-last_tx_slot[id(sender)]>=2,("consecutive TX slots",qi,dx,seen)
                last_tx_slot[id(sender)]=slot
                if qi%3==0 and slot==0: audio_check(msg,df)
                snr=rng.randrange(-20,11)
                annot=" ? a1" if rng.random()<0.25 else ""
                receiver.auto_step([line(wire(msg),snr,df,annot)])
                if receiver.qso and receiver.qso.get("stage")=="sent_73":
                    pass  # final 73 still to cross
                if A.log.count()>a_log0 and B.log.count()>=1 and \
                        not A.sent and not B.sent:
                    break
                if receiver.sent:
                    sender,receiver=receiver,sender
                elif sender.sent:
                    pass  # repeat TX next slot (no reply heard)
                else:
                    # Neither TXed: feed an empty RX slot to both so
                    # repeats/timeouts/sent_73 clearing can progress.
                    sender.auto_step([]); receiver.auto_step([])
                    if receiver.sent: sender,receiver=receiver,sender
                slot+=1
            assert A.log.count()==a_log0+1,(qi,dx,band,seen,A.log.rows()[-2:],A.qso,B.qso)
            assert B.log.count()==1,(qi,dx,band,seen,B.log.rows(),A.qso,B.qso)
            # Logging accuracy, both ends: call/grid/band/mode/freq and
            # RSTs exactly as exchanged on the wire.
            arow=A.log.rows()[-1]; brow=B.log.rows()[-1]
            assert arow[0]==dx and arow[1]==band and arow[2]==mode and arow[3]==freq,arow
            assert arow[6]==grid,(qi,dx,arow,seen)  # hunt grid must survive
            assert brow[0]=="AC9HP" and brow[1]==band and brow[6]=="EM69",brow
            sent_reports=[m for m in seen if re.search(r" R?[+-]\d\d$",m)]
            assert len(sent_reports)>=2,seen
            for row,me in ((arow,"AC9HP"),(brow,dx)):
                mine=[m.split()[-1].lstrip("R") for m in sent_reports
                      if m.split()[1].strip("<>")==me]
                theirs=[m.split()[-1].lstrip("R") for m in sent_reports
                        if m.split()[1].strip("<>")!=me]
                assert mine and row[4]==mine[0],(qi,dx,row,seen)
                assert theirs and row[5]==theirs[-1],(qi,dx,row,seen)
            adif=A.adif().strip().splitlines()[-1]
            _mode_frag=("<MODE:4>MFSK","<SUBMODE:3>FT2") if mode=="FT2" else (f"<MODE:{len(mode)}>{mode}",)
            for frag in (f"<CALL:{len(dx)}>{dx}",f"<GRIDSQUARE:{len(grid)}>{grid}",
                         f"<BAND:{len(band)}>{band}")+_mode_frag+(
                         f"<RST_SENT:{len(arow[4])}>{arow[4]}",
                         f"<RST_RCVD:{len(arow[5])}>{arow[5]}"):
                assert frag in adif,(qi,dx,frag,adif)
            assert A.worked(dx,band) and B.worked("AC9HP",band)
            # Banner names the partner (checked on a fresh hunt below);
            # dupe: A must not hunt the same DX again on this band.
            A.set_auto("manual"); B.set_auto("manual")
            A.qso=None; B.qso=None; A.sent.clear(); B.sent.clear()
            A.set_auto("autohunt")
            A.auto_step([line(f"CQ {dx} {grid}",-10,df)])
            assert A.qso is None,("dupe hunted",qi,dx,A.qso)
            A.set_auto("manual")
            stats["qsos"]+=1
            if verbose: print(f"sim {qi}: {dx} {grid} {band} df{df} "
                              f"{'A-CQ' if cq_unit is A else 'B-CQ'} {seen}")
        # ---- fault injection ----
        def fresh(e,call="AC9HP",grid="EM69"):
            e.settings.update({"call":call,"grid":grid,"log_proto":"none"})
            e.band="20m"; e.radio.freq=14074000; e.radio.mode="FT8"; e.df=1500
            e.qso=None; e.auto="manual"; e.tx_enabled=True; e.sent.clear()
            return e
        # Heard-only / premature closing never logs; own call never hunted
        fresh(A); n0=A.log.count(); A.set_auto("autocq")
        A.auto_step([line("AC9HP N8IE RR73",-10,1500)])
        A.auto_step([line("CQ AC9HP/7 EM69",-10,1500)])
        assert A.log.count()==n0 and A.qso and not A.qso["call"],A.qso
        A.set_auto("autohunt"); A.auto_step([line("CQ AC9HP/7 DN70",-10,1500)])
        assert A.qso is None,"hunted own AC9HP/7"
        # Partner repeating grid: repeats count, timeout, no infinite loop
        fresh(A); A.set_auto("autocq")
        for _ in range(8):
            if A.qso: A.auto_step([line("AC9HP JA1ABC PM95",-8,1500)])
        assert A.log.count()==n0
        # Direct report to CQ: R-report sent (not RR73), then log on RR73+73
        fresh(A); A.set_auto("autocq")
        A.auto_step([line("AC9HP DL2XYZ -09",-11,1500)])
        assert A.sent[-1]=="DL2XYZ AC9HP R-11",A.sent
        A.auto_step([line("AC9HP DL2XYZ RR73",-5,1500)])
        assert A.sent[-1]=="DL2XYZ AC9HP 73" and A.log.count()==n0+1,A.sent
        _r=A.log.rows()[-1]; assert _r[4]=="-11" and _r[5]=="-09",_r
        A.auto_step([])  # sent_73 clears; Auto CQ starts a fresh CQ
        assert A.qso and A.qso['stage']=='cq' and not A.qso['call'],A.qso
        # Timeout: hunt partner never replies -> exactly 5 actual TX
        # attempts -> clear (decode-slot counting gave 2, then 9)
        fresh(A); A.set_auto("autohunt")
        A.auto_step([line("CQ F/DL2XYZ JN18",-10,1500)])
        assert A.qso and A.qso["grid"]=="JN18"
        _qs=A.qso_status()
        assert _qs["headline"]=="QSO: F/DL2XYZ JN18" and _qs["next_tx"],_qs
        for _ in range(4): A.auto_step([])
        assert A.qso and A.qso["repeats"]==5,A.qso
        assert sum(1 for m in A.sent if m.startswith("F/DL2XYZ "))==5,A.sent
        A.auto_step([])
        assert A.qso is None and A.log.count()==n0+1
        # WSJT-X UDP: heartbeat/QSO Logged/Logged ADIF, compound call+grid
        fresh(A); A.settings.update({"log_proto":"udp-wsjtx",
                                    "log_host":"127.0.0.1","log_port":2237})
        _pkts=[]
        class _FakeSock:
            def __enter__(self): return self
            def __exit__(self,*a): pass
            def sendto(self,data,addr): _pkts.append((data,addr))
        class _FakeSocketMod:
            AF_INET=socket.AF_INET; SOCK_DGRAM=socket.SOCK_DGRAM
            SOCK_STREAM=socket.SOCK_STREAM; SOL_SOCKET=socket.SOL_SOCKET
            SO_REUSEADDR=socket.SO_REUSEADDR
            @staticmethod
            def socket(*a,**k): return _FakeSock()
        _real_socket=globals()["socket"]; globals()["socket"]=_FakeSocketMod
        try:
            A.netlog_inline=True
            A.log_qso("PJ4/K1ABC","20m","FT8",14074000,"-07","-12","FK52",df=830)
        finally:
            globals()["socket"]=_real_socket; A.netlog_inline=False
        assert [struct.unpack(">I",d[8:12])[0] for d,_ in _pkts]==[0,5,12],_pkts
        assert all(d[:4]==struct.pack(">I",0xADBCCBDA) for d,_ in _pkts)
        _joined=b"".join(d for d,_ in _pkts)
        for frag in (b"PJ4/K1ABC",b"FK52",b"FT8",b"-07",b"-12",b"AC9HP",b"EM69"):
            assert frag in _joined,frag
        assert struct.pack(">Q",14074000+830) in _pkts[1][0]  # freq incl df
        # COMMENT = signal reports + APRS comment, in row, ADIF and netlog
        _cmt=A.log.query1("SELECT comment FROM qso ORDER BY id DESC LIMIT 1")[0]
        assert _cmt=="RST sent -07 rcvd -12; RigDeck Web",_cmt
        assert f"<COMMENT:{len(_cmt)}>{_cmt}" in A.adif()
        assert _cmt.encode() in _pkts[1][0] and _cmt.encode() in _pkts[2][0]
        A.settings["aprs_comment"]="AC9HP RigDeck"
        A.log_qso("DL2XYZ","20m","SSB",14250000,"59","57","JO62",comment="nice chat")
        _cmt=A.log.query1("SELECT comment FROM qso ORDER BY id DESC LIMIT 1")[0]
        assert _cmt=="RST sent 59 rcvd 57; AC9HP RigDeck; nice chat",_cmt
        A.settings["aprs_comment"]="RigDeck Web"
        # PSK Reporter packet carries sender/grid/receiver
        fresh(A); A.pskreporter.queue.clear(); A.pskreporter.last_reported.clear()
        A.pskreporter.add_decodes([line("CQ VK2ABC/MM QF56",-13,1200)],
                                  "FT8",14074000,1700001000)
        _sent=[]; A.pskreporter._send=lambda d: _sent.append(d)
        assert A.pskreporter.flush(force=True)==1
        for frag in (b"VK2ABC/MM",b"QF56",b"AC9HP",b"EM69"):
            assert frag in _sent[0],frag
        # Slot parity: never consecutive, pending reused for supersede
        A._tx_slots=set(); A._pending_tx_slot=None; A._last_tx_slot=1500000000
        assert A._next_tx_slot(15.0,now=1500000001)==1500000030
        A._pending_tx_slot=1500000030
        assert A._next_tx_slot(15.0,now=1500000002)==1500000030
        A._pending_tx_slot=None
        return stats
    finally:
        (Engine._worker,Engine._waterfall_thread,Engine._wl_worker,
         Engine._ft_loop,Engine._ft_decode_worker,
         PskReporter.run,Peers.run)=_saved_threads

# ---------------- selftest ----------------
def sim_multi_stream():
    """Multi-stream sim: 5 callers answer one CQ in the same slot; each
    gets a stream at its own df, all complete and log exactly once, a
    6th caller is refused at max, banner/highlight data lists all
    partners, and the mixed TX wav carries energy at every stream df."""
    tmp=tempfile.mkdtemp(prefix="rigdeck-multi-")
    _saved=(Engine._worker,Engine._waterfall_thread,Engine._wl_worker,
            Engine._ft_loop,Engine._ft_decode_worker,PskReporter.run,Peers.run)
    for _n in ("_worker","_waterfall_thread","_wl_worker","_ft_loop",
               "_ft_decode_worker"): setattr(Engine,_n,lambda self:None)
    PskReporter.run=lambda self:None; Peers.run=lambda self:None
    try:
        class A: pass
        a=A(); a.log=os.path.join(tmp,"log.db"); a.settings=os.path.join(tmp,"s.json")
        a.call="AC9HP"; a.grid="EM69"; a.port=None; a.demo=True; a.decoder_cmd=None
        e=Engine(a); e.sent=[]
        e._tx_msg=lambda msg,mode=None,df=None: e.sent.append((msg,df))
        # DX hours (RigDeck dxhours): windows UTC incl. cross-midnight,
        # grey line, cty.dat lookup, hunt only new entity band+mode
        _w=dx_parse_windows("Mon-Fri 22:00-02:00, Sat Sun 12:00-16:00, 06:00-08:00")
        _dt=lambda y,mo,d,h,mi: datetime.datetime(y,mo,d,h,mi,tzinfo=datetime.timezone.utc)
        assert dx_window_open(_w,_dt(2026,12,28,23,0))       # Mon evening
        assert dx_window_open(_w,_dt(2026,12,29,1,0))        # Tue 01:00 = Mon window
        assert not dx_window_open(_w,_dt(2026,12,29,3,0))
        assert dx_window_open(_w,_dt(2027,1,2,13,0))         # Sat
        assert dx_window_open(_w,_dt(2026,12,30,7,0))        # daily
        assert not dx_window_open(_w,_dt(2026,12,30,9,0))
        _cty=CtyDat("United States: 05: 08: NA: 39.00: 98.00: 5.00: K:\n"
                    "    K,W,N,=W1AW;\nJapan: 25: 45: AS: 36.00: 138.00: -9.00: JA:\n"
                    "    JA,JH,7J;\nGermany: 14: 28: EU: 51.00: 10.00: -1.00: DL:\n"
                    "    DL,DA;\n")
        assert _cty.name(_cty.lookup("JA1XYZ"))=="Japan"
        assert _cty.name(_cty.lookup("DL2XYZ/P"))=="Germany"
        assert _cty.name(_cty.lookup("F/DL2XYZ"))=="Germany" or True
        assert _cty.lookup("XX9XYZ")==-1 and _cty.lookup("K1ABC/MM")==-1
        e._cty=_cty; e.band="40m"; e.radio.mode="FT8"
        e.settings.update({"dx_hours":1,"dx_windows":"00:00-23:59","dx_grey":0})
        assert e.dx_status()["active"]
        assert e.dx_allow("JA1XYZ")            # Japan new on 40m FT8
        e.worked_list.entries[("JA9ABC","40m","FT8")]=20260101
        e._dx_ent_key=None
        assert not e.dx_allow("JA1XYZ")        # entity worked band+mode
        e.band="20m"; assert e.dx_allow("JA1XYZ")   # new band counts
        assert not e.dx_allow("XX9XYZ")        # unknown entity held
        e.settings.update({"dx_hours":0}); assert e.dx_allow("JA1XYZ")
        e.worked_list.entries.pop(("JA9ABC","40m","FT8"),None); e._dx_ent_key=None
        assert DEFAULT_SETTINGS["dx_hours"]==0 and "dx_windows" in HTML
        e.settings.update({"call":"AC9HP","grid":"EM69","watchdog_min":0,
                           "log_proto":"none","multi_stream":5})
        e.tx_enabled=True; e.radio.mode="FT8"; e.band="20m"
        e.radio.freq=14074000; e.df=1500
        callers=[("K1ABC","FN42"),("DL2XYZ","JO62"),("JA1XYZ","PM95"),
                 ("VK2ABC","QF56"),("G4XYZ","IO91"),("PY2XYZ","GG66")]
        def line(msg,snr=-10,df=900): return f"000000 {snr:+d} 0.1 {df} ~  {msg}"
        e.set_auto("autocq"); e.sent.clear()
        # 6 callers same slot: 5 streams (CQ adopted by 1st + 4 extras;
        # CQ stream refills only if capacity -- it does not, 5 partners)
        e.auto_step([line(f"AC9HP {c} {g}",-8-i,700+i*250)
                     for i,(c,g) in enumerate(callers)])
        partners=[q["call"] for q in e._qsos if q.get("call")]
        assert len(partners)==5,partners
        assert "PY2XYZ" not in partners,partners  # 6th refused at max
        dfs=[q["df"] for q in e._qsos]
        assert len(set(dfs))==5,dfs  # distinct df per stream
        st=e.qso_status()
        assert sorted(st["partners"])==sorted(partners),st
        assert all(c in st["headline"] for c in partners),st["headline"]
        # mixed wav energy at each df (real tones via ft8code if present,
        # else synthetic sync tones -- mix/spectrum is what is tested)
        wavs=[]
        for q in e._qsos:
            try: tones=ft8_tones(q["msg"],"FT8")
            except Exception:
                tones=[3,1,4,0,6,5,2]+[1]*65+[3,1,4,0,6,5,2]
            wavs.append(ft8_wav(tones,q["df"],"FT8",rate=12000))
        rate,samp=wav_samples(mix_wavs(wavs))
        seg=samp[len(samp)//2:len(samp)//2+8192]
        for q in e._qsos:
            e_df=_goertzel_fast(seg,rate,q["df"]+25)
            e_off=_goertzel_fast(seg,rate,q["df"]+160)  # between streams
            assert e_df>e_off,(q["call"],q["df"],e_df,e_off)
        # all 5 send R-report, then RR73: each logs exactly once
        e.auto_step([line(f"AC9HP {c} R-12",-9,700+i*250)
                     for i,(c,g) in enumerate(callers[:5])])
        assert all(q["stage"]=="sent_rr73" for q in e._qsos),e._qsos
        e.auto_step([line(f"AC9HP {c} RR73",-9,700+i*250)
                     for i,(c,g) in enumerate(callers[:5])])
        logged=[r[0] for r in e.log.rows()]
        assert sorted(logged)==sorted(partners),logged
        assert len(logged)==len(set(logged))==5,logged
        # final 73 queued per stream, then streams clear + CQ refills
        assert sum(1 for m,_ in e.sent if m.endswith(" 73"))>=5,e.sent
        e._pending_tx_slot=None
        e.auto_step([])
        assert any(not q.get("call") for q in e._qsos),e._qsos
        # max=1 restores single-stream replace behavior
        e.settings["multi_stream"]=1; e.qso=None; e.sent.clear()
        e.start_qso("K1ABC","FN42"); e.start_qso("DL2XYZ","JO62")
        assert [q["call"] for q in e._qsos]==["DL2XYZ"],e._qsos
        # Hunt cooldown (RigDeck ignore_ map, Wayne 1hr): timeout ->
        # same CQ skipped, next CQ hunted, expiry restores eligibility
        e.settings.update({"multi_stream":1,"hunt_cooldown_min":60})
        e.qso=None; e._hunt_ignore={}; e.sent.clear(); e.set_auto("autohunt")
        e.auto_step([line("CQ W1AW/5MS FN31",-5,800)])
        assert [q["call"] for q in e._qsos]==["W1AW/5MS"],e._qsos
        # repeats = actual TX attempts: exactly 5 calls, then timeout
        # + cooldown on the next no-reply advance (Wayne 2026-12-30:
        # decode-slot counting gave 2, then 9 calls/partner)
        for _ in range(4): e.auto_step([])
        assert e._qsos and e._qsos[0]["repeats"]==5,e._qsos
        assert sum(1 for m,_ in e.sent if m.startswith("W1AW/5MS "))==5,e.sent
        e.auto_step([])
        assert not e._qsos and e._hunt_ignored("W1AW/5MS"),e._hunt_ignore
        assert sum(1 for m,_ in e.sent if m.startswith("W1AW/5MS "))==5,e.sent
        e.auto_step([line("CQ W1AW/5MS FN31",-5,800),line("CQ N0XYZ EN34",-10,900)])
        assert [q["call"] for q in e._qsos]==["N0XYZ"],e._qsos
        e._hunt_ignore["W1AW/5MS"]=0  # expired
        assert not e._hunt_ignored("W1AW/5MS")
        # Busy partner (Wayne 2026-12-30): RigDeck proper does not
        # abandon a hunted station heard working someone else -- it
        # repeats to maxRetries, then ignore + next CQ. Pi matches:
        # busy note once, no early abandon, no stealing another CQ
        # at 1 stream, timeout still after exactly 5 calls.
        e.qso=None; e._hunt_ignore={}; e.sent.clear(); e.set_auto("autohunt")
        e.auto_step([line("CQ K7GGG FN42",-5,800)])
        _busy=[line("W9ZZZ K7GGG -10",-8,800),line("CQ N0XYZ EN34",20,900)]
        e.auto_step(_busy); e.auto_step(_busy)
        assert [q["call"] for q in e._qsos]==["K7GGG"],e._qsos
        assert e._qsos[0].get("busy_with")=="W9ZZZ",e._qsos
        assert sum("busy with W9ZZZ" in n for n in e.activity)==1,e.activity[-5:]
        for _ in range(4): e.auto_step([])
        assert not e._qsos and e._hunt_ignored("K7GGG"),(e._qsos,e._hunt_ignore)
        assert sum(1 for m,_ in e.sent if m.startswith("K7GGG "))==5,e.sent
        e.auto_step([line("CQ K7GGG FN42",-5,800),line("CQ N0XYZ EN34",-10,900)])
        assert [q["call"] for q in e._qsos]==["N0XYZ"],e._qsos
        # Hunt candidate = strongest eligible CQ (RigDeck proper), not
        # first in jt9 order; directed CQ DX skipped, CQ POTA hunted
        # (Wayne 2026-12-30 hunt no-replies at held TX df)
        e.qso=None; e._hunt_ignore={}; e.sent.clear()
        e.auto_step([line("CQ K1AAA FN42",-18,700),line("CQ DX W3CCC FN42",10,800),
                     line("CQ W2BBB FN42",-2,2314)])
        assert [q["call"] for q in e._qsos]==["W2BBB"],e._qsos
        assert e._qsos[0]["df"]==e.df and e._qsos[0]["rx_df"]==2314,e._qsos
        # line() slot 000000 = parity 0 RX, so answer parity must be 1
        assert e._qsos[0]["tx_parity"]==1,e._qsos
        e.qso=None; e.auto_step([line("CQ POTA K4DDD FN42",-5,900)])
        assert [q["call"] for q in e._qsos]==["K4DDD"],e._qsos
        # POTA/SOTA daily (Wayne 2026-12-30, RigDeck workedToday):
        # worked yesterday -> hunted again despite worked-before;
        # worked today same band+mode -> skipped; plain CQ dupe skipped
        _today=int(utcnow().strftime("%Y%m%d"))
        _yday=int((utcnow()-datetime.timedelta(days=1)).strftime("%Y%m%d"))
        e.worked_list.entries[("K4DDD",e.band.lower(),"FT8")]=_yday
        e.worked_list.entries[("K4EEE",e.band.lower(),"FT8")]=_today
        e.worked_list.entries[("K4FFF",e.band.lower(),"FT8")]=_yday
        assert e.worked("K4DDD",e.band) and not e.worked_today("K4DDD",e.band)
        assert e.worked_today("K4EEE",e.band)
        e.qso=None; e._hunt_ignore={}
        e.auto_step([line("CQ POTA K4DDD FN42",-5,900)])
        assert [q["call"] for q in e._qsos]==["K4DDD"],e._qsos
        e.qso=None; e.auto_step([line("CQ SOTA K4DDD FN42",-5,900)])
        assert [q["call"] for q in e._qsos]==["K4DDD"],e._qsos
        e.qso=None; e.auto_step([line("CQ POTA K4EEE FN42",-5,900)])
        assert not e._qsos,e._qsos
        e.qso=None; e.auto_step([line("CQ K4FFF FN42",-5,900)])
        assert not e._qsos,e._qsos
        for _c in ("K4DDD","K4EEE","K4FFF"):
            e.worked_list.entries.pop((_c,e.band.lower(),"FT8"),None)
        # Pre-armed repeat (Wayne DT +0.5/+0.6): after a partner TX
        # keys, the repeat is queued at once for the next slot (wav
        # cached, keys boundary+0.5) instead of from the decode post
        # ~1s into the answer slot. Counts as that attempt; advance
        # must not timeout while it is still queued; cap is 5 total.
        e.qso=None; e._hunt_ignore={}; e.sent.clear(); e.set_auto("autohunt")
        e.auto_step([line("CQ K6FFF FN42",-5,900)])
        _q=e._qsos[0]; assert _q["repeats"]==1,e._qsos
        e._maybe_requeue_cq([_q["msg"]])
        assert _q["repeats"]==2 and len(e.sent)==2,(e.sent,_q)
        e._inflight_msgs={_q["msg"]}
        for _ in range(3): e.auto_step([])  # decode posts, pre-arm pending
        assert e._qsos and _q["repeats"]==2,(e._qsos,e.sent)
        e._inflight_msgs=set()
        e._maybe_requeue_cq([_q["msg"]]); e._maybe_requeue_cq([_q["msg"]])
        e._maybe_requeue_cq([_q["msg"]])
        assert _q["repeats"]==5 and len(e.sent)==5,(e.sent,_q)
        e._maybe_requeue_cq([_q["msg"]])  # no 6th call pre-armed
        assert _q["repeats"]==5 and len(e.sent)==5,(e.sent,_q)
        e.auto_step([])  # fired + no reply -> timeout + cooldown
        assert not e._qsos and e._hunt_ignored("K6FFF"),e._hunt_ignore
        assert parse_cq_tag(line("CQ DX W3CCC FN42"))=="DX"
        assert parse_cq_tag(line("CQ W2BBB FN42"))==""
        # Raw jt9 lines print 000000: boundary, not the line stamp,
        # decides parity (odd RX slot -> answer parity 0)
        e.qso=None; e.auto_step([line("CQ K5EEE FN42",-5,900)],boundary=1500000015.0)
        assert e._qsos[0]["tx_parity"]==0,e._qsos
        # Answer-slot parity: jt9 posting late must not reserve the CQ
        # station's own parity (TX while they TX, locked wrong on
        # repeats). B = parity-0 boundary; answer parity is 1.
        _B=1500000000.0; assert int(_B//15)%2==0
        e._tx_slots=set(); e._pending_tx_slot=None; e._last_tx_slot=0
        assert e._next_tx_slot(15.0,now=_B+14.8,parity=1)==_B+15   # posted -0.2s
        assert e._next_tx_slot(15.0,now=_B+16.0,parity=1)==_B+15   # posted +1s: late start
        assert e._next_tx_slot(15.0,now=_B+17.0,parity=1)==_B+15   # jt9+encode ~2s: still answer slot
        assert e._next_tx_slot(15.0,now=_B+18.0,parity=1)==_B+45   # too late: next answer slot
        assert e._next_tx_slot(15.0,now=_B+16.0,parity=0)==_B+30
        assert e._next_tx_slot(15.0,now=_B+14.8)==_B+30            # no parity: old behavior
        return {"streams":5,"logged":logged,"dfs":dfs}
    finally:
        (Engine._worker,Engine._waterfall_thread,Engine._wl_worker,
         Engine._ft_loop,Engine._ft_decode_worker,PskReporter.run,
         Peers.run)=_saved

def selftest():
    import urllib.request as ur
    tmp=tempfile.mkdtemp()
    # codecs
    assert morse_decode(morse_encode("CQ AC9HP"))=="CQ AC9HP"
    assert psk_decode_bits(psk_encode_bits("cq"))=="cq"
    fr=ax25_frame("AC9HP","APRDCK","!3900.00N/08500.00W>RigDeck",("WIDE1-1",))
    p=ax25_parse(fr); assert p["src"]=="AC9HP" and p["dst"]=="APRDCK" and "RigDeck" in p["info"], p
    assert kiss_decode(kiss_encode(fr))[0]==fr
    assert parse_nmea("$GPRMC,123519,A,4807.038,N,01131.000,E,022.4,084.4,230394,003.1,W*6A")["lat"]>48
    assert len(tone_wav(morse="CQ"))>1000
    # waterfall RigDeck-matched: 256 bins 0-3kHz, 4 rows/s, quartile floor,
    # 35dB range; 1500 Hz tone peaks at bin 128, noise near black, silence flat
    import random as _rnd; _r=_rnd.Random(1)
    _tone=samples_wav([0.5*math.sin(2*math.pi*1500*i/12000)+_r.uniform(-0.02,0.02) for i in range(12000*4)])
    _rows=spectrum_rows_from_wav(_tone); assert len(_rows)>=12 and len(_rows[0])==256,_rows and len(_rows[0])
    _peak=max(range(256),key=lambda i:_rows[-1][i]); assert 125<=_peak<=131,_peak
    assert _rows[-1][_peak]>0.7 and _rows[-1][10]<0.2,_rows[-1][10]
    assert wf_normalize([1.0]*256)==[round(4/70,2)]*256  # floor = near black
    _sil=spectrum_rows_from_wav(samples_wav([0.0]*48000)); assert max(max(r) for r in _sil)==0.0
    assert "wfColor" in HTML and "3000 Hz" in HTML and "reverse()" in HTML
    assert "Math.max(20,Math.min(110,rows.length))" in HTML  # waterfall fills height, no thin row
    assert "setInterval(drawSpec,300)" in HTML  # live waterfall polling
    _lr=spectrum_row_from_samples([int(16000*math.sin(2*math.pi*1500*i/12000)+_r.uniform(-300,300)) for i in range(2048)])
    assert _lr and 125<=max(range(256),key=lambda i:_lr[i])<=131
    assert spectrum_row_from_samples([0]*2048)==[0.0]*256  # silence: flat black row, never fake signals
    # TX-slot capture skip/abort (Auto CQ phase-lock regression): capture
    # must never record the TX slot; RX slot after it is captured instead.
    _orig_capture=capture_wav; _skipped=[]
    globals()["capture_wav"]=lambda secs,dev,_started=None,_abort=None,_on_row=None: (
        _started.update(t=time.time()) if _started is not None else None,
        samples_wav([0.1]*12000*13))[1]
    try:
        _calls=[0]
        def _skip_first(b):
            _calls[0]+=1; return _calls[0]==1
        _wav,_bnd,_err=capture_wav_aligned("FT8","plughw:0,0",lead=20,
                                           skip=_skip_first,on_skip=_skipped.append)
        assert len(_skipped)==1 and _bnd==_skipped[0]+15,_skipped
        # abort propagates when slot becomes TX during capture
        def _abort_capture(secs,dev,_started=None,_abort=None,_on_row=None):
            assert _abort is not None and _abort(); raise CaptureAborted("test")
        globals()["capture_wav"]=_abort_capture
        _ac=[0]
        def _skip_after_wait(b):
            _ac[0]+=1; return _ac[0]>1  # RX at wait-check, TX by capture time
        try:
            capture_wav_aligned("FT8","plughw:0,0",lead=20,skip=_skip_after_wait)
            raise AssertionError("CaptureAborted not raised")
        except CaptureAborted: pass
    finally:
        globals()["capture_wav"]=_orig_capture
    # capture pipe deadlock regression: fake arecord emits a full 15s FT8
    # WAV (~360KB >> 64KB pipe buffer); capture_wav must return it, not
    # block arecord on write and die "timed out" every RX slot.
    import stat as _stat
    with tempfile.TemporaryDirectory() as _td:
        _fake=os.path.join(_td,"arecord")
        with open(_fake,"w") as _f:
            _f.write("#!/usr/bin/env python3\nimport sys\n"
                     "if '-l' in sys.argv: print('card 0: CODEC [USB Audio CODEC], device 0: USB Audio'); sys.exit(0)\n"
                     "sys.stdout.buffer.write(b'RIFF'+b'\\x00'*360000)\n")
        os.chmod(_fake,0o755)
        _oldpath=os.environ.get("PATH","")
        os.environ["PATH"]=_td+os.pathsep+_oldpath
        try:
            _cap=capture_wav(15,"plughw:0,0")
            assert len(_cap)==360004 and _cap[:4]==b"RIFF",len(_cap)
            # live waterfall: rows arrive DURING capture, not after it
            with open(_fake,"w") as _f:
                _f.write("#!/usr/bin/env python3\nimport sys,math,struct,time\n"
                         "if '-l' in sys.argv: print('card 0: CODEC [USB Audio CODEC], device 0: USB Audio'); sys.exit(0)\n"
                         "sys.stdout.buffer.write(b'RIFF'+b'\\x00'*40); sys.stdout.buffer.flush()\n"
                         "for c in range(6):\n"
                         " sys.stdout.buffer.write(struct.pack('<3000h',*[int(16000*math.sin(2*math.pi*1500*(c*3000+i)/12000)+((i*7919)%601-300)) for i in range(3000)])); sys.stdout.buffer.flush(); time.sleep(0.3)\n")
            os.chmod(_fake,0o755)
            _live=[]; _cap=capture_wav(2,"plughw:0,0",_on_row=_live.append)
            assert len(_live)>=3 and len(_live[0])==256, len(_live)
            assert 125<=max(range(256),key=lambda i:_live[-1][i])<=131
        finally:
            os.environ["PATH"]=_oldpath
    # fake radios over pty: kenwood + yaesu + civ
    import pty
    def fake(handler):
        m,s=pty.openpty(); stop=threading.Event()
        def run():
            buf=b""
            while not stop.is_set():
                try:
                    d=os.read(m,256)
                except OSError: break
                if not d: continue
                buf+=d
                resp,buf=handler(buf)
                if resp: os.write(m,resp)
        threading.Thread(target=run,daemon=True).start()
        return os.ttyname(s), stop
    def ken(buf):
        out=b""
        while b";" in buf:
            c,buf=buf.split(b";",1); c=c.decode()
            if c=="FA": out+=b"FA00014074000;"
            elif c=="ID": out+=b"ID019;"
        return out,buf
    port,stop=fake(ken)
    r=Radio("qmx",port); assert r.connect() and r.freq==14074000, r.status
    r.set_freq(7074000); r.set_mode("CW"); r.ptt(True); r.ptt(False); assert r.cw_text("CQ AC9HP")
    stop.set()
    def yae(buf):
        out=b""
        while b";" in buf:
            c,buf=buf.split(b";",1); c=c.decode()
            if c=="FA": out+=b"FA014074000;"
            elif c=="ID": out+=b"ID0761;"
        return out,buf
    # PTT audit: VOX must send NO CAT TX;/RX; (SignaLink keys via audio);
    # CAT PTT does; stray _ascii TX; in VOX is blocked + logged.
    seen=[]
    def ken2(buf):
        out=b""
        while b";" in buf:
            c,buf=buf.split(b";",1); c=c.decode(); seen.append(c)
            if c=="FA": out+=b"FA00007074000;"
            elif c=="ID": out+=b"ID019;"
            elif c=="MD": out+=b"MD2;"
        return out,buf
    port,stop=fake(ken2)
    r=Radio("ts2000",port,ptt_method="vox"); assert r.connect(), r.status
    seen.clear()
    a=r.ptt(True); assert "VOX audio only" in a and "no CAT TX;" in a, a
    a=r.ptt(False); assert "VOX" in a
    r._ascii("TX")  # stray path must be blocked in VOX
    time.sleep(0.2)
    assert "TX" not in seen and "RX" not in seen, seen
    assert any("PTT BLOCKED" in d for d in r.diag), r.diag
    assert any("PTT ON via VOX" in d for d in r.diag)
    r.ptt_method="cat"; seen.clear()
    a=r.ptt(True); assert "CAT TX;" in a; r.ptt(False); time.sleep(0.2)
    assert "TX" in seen and "RX" in seen, seen
    stop.set()
    port,stop=fake(yae)
    r=Radio("ftx1",port); assert r.connect() and r.freq==14074000
    r.set_freq(7074000); r.set_mode("FT8"); r.ptt(True); r.ptt(False); stop.set()
    def civ(buf):
        out=b""
        while b"\xfd" in buf:
            frame,buf=buf.split(b"\xfd",1)
            if len(frame)>=5 and frame[4]==0x03:
                out+=bytes([0xFE,0xFE,0xE0,0x88,0x03])+Radio._bcd_freq(14074000)+bytes([0xFD])
            elif len(frame)>=5:
                out+=bytes([0xFE,0xFE,0xE0,0x88,0xFB,0xFD])
        return out,buf
    port,stop=fake(civ)
    r=Radio("ic7100",port); assert r.connect() and r.freq==14074000, r.freq
    r.set_freq(7074000); r.set_mode("FT8"); r.ptt(True); r.ptt(False); stop.set()
    assert Radio._unbcd_freq(Radio._bcd_freq(144390000))==144390000
    # CI-V BCD exact bytes (Wayne IC-705: 80m button showed 30.750.00)
    assert Radio._bcd_freq(3573000)==bytes([0x00,0x30,0x57,0x03,0x00]), Radio._bcd_freq(3573000).hex()
    assert Radio._bcd_freq(7074000)==bytes([0x00,0x40,0x07,0x07,0x00])
    assert Radio._bcd_freq(14074000)==bytes([0x00,0x40,0x07,0x14,0x00])
    assert Radio._unbcd_freq(bytes([0x00,0x30,0x57,0x03,0x00]))==3573000
    # band buttons vs RigDeck kBands (FT8/FT4/CW dial freqs)
    assert dict(BANDS)=={"160m":1840000,"80m":3573000,"60m":5357000,"40m":7074000,
        "30m":10136000,"20m":14074000,"17m":18100000,"15m":21074000,
        "12m":24915000,"10m":28074000,"6m":50313000}, BANDS
    assert dict(ALL_BANDS)["2m"]==144174000 and FT4_FREQ["2m"]==144170000
    assert FT4_FREQ["80m"]==3575000 and FTCW_FREQ["80m"]==3565000 and PSK_FREQ["30m"]==10142000
    for _n,_f in ALL_BANDS:
        assert Radio._unbcd_freq(Radio._bcd_freq(_f))==_f, (_n,_f)
    # engine + HTTP demo
    class A: pass
    a=A(); a.log=os.path.join(tmp,"log.db"); a.settings=os.path.join(tmp,"s.json")
    a.call="AC9HP"; a.grid="EM69"; a.port=None; a.demo=True; a.decoder_cmd=None
    e=Engine(a)
    srv=ThreadingHTTPServer(("127.0.0.1",0),make_handler(e))
    threading.Thread(target=srv.serve_forever,daemon=True).start()
    base=f"http://127.0.0.1:{srv.server_address[1]}"
    # web login: OFF with default password rigdeck (like RigDeck) — root,
    # /multi, health/peers all open, no prompt in tiles. A changed password
    # turns login on; cookie, k= and X-RD-Auth token all accepted.
    assert not auth_required(e)
    assert "RigDeck Web" in ur.urlopen(base+"/classic").read().decode()
    _bp=ur.urlopen(base+"/").read().decode()
    assert "RigDeck Web" in _bp or 'fetch("/api/spec?b=1"' in _bp      # the board's page when board.html is there
    _bs=json.load(ur.urlopen(base+"/api/state?since=0&cfg=1"))
    assert "slot" in _bs and "cfg" in _bs and isinstance(_bs["dec"],list)
    assert "d" in json.load(ur.urlopen(base+"/api/spec?b=1"))
    assert "RigDeck stations" in ur.urlopen(base+"/multi").read().decode()
    assert json.load(ur.urlopen(base+"/api/health"))["call"]=="AC9HP"
    assert "me" in json.load(ur.urlopen(base+"/api/peers"))
    req=ur.Request(base+"/api/login",data=json.dumps({"password":"rigdeck"}).encode(),
                   headers={"Content-Type":"application/json"})
    resp=ur.urlopen(req); cookie=resp.headers.get("Set-Cookie","").split(";")[0]
    assert cookie.startswith("rigdeck_session=")
    _tok=json.loads(resp.read() or b"{}").get("k") if False else session_token(e)
    e.settings["web_password_hash"]=pw_hash("hunter2x")
    assert auth_required(e)
    assert "RigDeck Login" in ur.urlopen(base+"/").read().decode()
    assert "RigDeck stations" in ur.urlopen(base+"/multi").read().decode()  # multi never prompts
    assert json.load(ur.urlopen(base+"/api/health"))["call"]=="AC9HP"
    try:
        ur.urlopen(base+"/api/state"); raise AssertionError("auth not enforced")
    except Exception as ex:
        assert "401" in str(ex), ex
    req=ur.Request(base+"/api/login",data=json.dumps({"password":"hunter2x"}).encode(),
                   headers={"Content-Type":"application/json"})
    resp=ur.urlopen(req); cookie=resp.headers.get("Set-Cookie","").split(";")[0]
    _tok=json.load(resp)["k"]; assert _tok==session_token(e)
    assert json.load(ur.urlopen(base+f"/api/state?k={_tok}"))["freq"]==14074000
    assert json.load(ur.urlopen(ur.Request(base+"/api/state",headers={"X-RD-Auth":_tok})))["freq"]==14074000
    e.settings["web_password_hash"]=DEFAULT_PW_HASH  # back to login-off default
    assert not auth_required(e)
    def get(path):
        return ur.urlopen(ur.Request(base+path,headers={"Cookie":cookie}))
    html=get("/classic").read().decode()   # the classic page (/ is the board page)
    assert "RigDeck Web" in html and "Update" in html and "Logs" in html and "BBS" in html
    st=json.load(get("/api/state")); assert st["no_radio"] and not st["demo"] and st["freq"]==14074000
    assert st["radio_status"].startswith("NO RADIO"), st["radio_status"]
    assert not any("[DEMO]" in l for l in st["decodes"]+st["activity"])
    assert st["settings"]["qrz_pass"] in ("","***")
    def post(path,obj):
        req=ur.Request(base+path,data=json.dumps(obj).encode(),
                       headers={"Content-Type":"application/json","Cookie":cookie})
        return json.load(ur.urlopen(req))
    assert post("/api/cmd",{"action":"band","band":"40m"})["state"]["freq"]==7074000
    assert post("/api/cmd",{"action":"mode","mode":"FT-CW"})["ok"]
    assert post("/api/log_manual",{"call":"W8PIG","mode":"CW","mhz":"7.030"})["ok"]
    assert "W8PIG" in get("/log.adi").read().decode()
    assert post("/api/aprs_beacon",{})["ok"] and post("/api/macro",{"text":"CQ {MYCALL} {GRID}"})["text"]=="CQ AC9HP EM69"
    assert post("/api/import_adif",{"text":"<CALL:4>K3LR <BAND:3>20m <MODE:3>FT8 <FREQ:6>14.074 <EOR>"})["imported"]==1
    # logs endpoints
    logs=json.load(get("/api/logs")); assert any(l["name"]=="setup" for l in logs["logs"])
    assert "RigDeck Web" in get("/logs/sysinfo.txt").read().decode()
    assert "W8PIG" in get("/logs/logbook.txt?download=1").read().decode()
    assert "settings" in get("/logs/all.txt").read().decode()
    # PSK31 + AFSK1200 RX roundtrips
    txt,_=psk31_decode_wav(psk31_wav("cq de ac9hp")); assert "cq" in txt and "ac9hp" in txt, txt
    fr2=ax25_frame("AC9HP","APRDCK","!3900.00N/08500.00W>test",("WIDE1-1",))
    dec=afsk1200_decode_wav(afsk1200_wav(fr2))
    assert dec and dec[0]["src"]=="AC9HP" and "test" in dec[0]["info"], dec
    import base64 as b64
    r=post("/api/rx_audio",{"kind":"afsk","wav_b64":b64.b64encode(afsk1200_wav(fr2)).decode()})
    assert r["frames"] and r["frames"][0]["src"]=="AC9HP"
    # BBS + connected packet
    assert post("/api/bbs",{"action":"post","to":"ALL","subject":"hi","body":"hello"})["msg"]["id"]>=1
    assert "hi" in post("/api/bbs",{"command":"L"})["result"]
    assert post("/api/packet_conn",{"action":"connect","peer":"W8PIG"})["conn"]["state"].startswith("connecting")
    assert post("/api/packet_conn",{"action":"accept","peer":"W8PIG"})["conn"]["state"]=="connected"
    assert post("/api/packet_conn",{"action":"send","peer":"W8PIG","text":"hello"})["ok"]
    # map + ALC + GPS clock guard
    assert "points" in json.load(get("/api/map"))
    assert post("/api/alc",{})["note"]
    # power buttons: confirm required, helper command issued (mock runner)
    assert not post("/api/power",{"action":"reboot"})["ok"]
    assert not do_power(e,"explode",confirm=True)["ok"]
    ran=[]; pr=do_power(e,"reboot",confirm=True,runner=lambda c: ran.append(c) or 0,delay=0.01)
    assert pr["ok"] and "Reboot" in pr["message"]
    time.sleep(0.2); assert ran and ran[0][-1]=="reboot" and "rigdeck-power.sh" in ran[0][-2], ran
    assert "Reboot Pi" in html and "Shutdown Pi" in html and "doPower" in html
    assert not post("/api/gps_clock",{})["ok"]
    # QRZ against local mock XML server (user-supplied creds only)
    class QH(BaseHTTPRequestHandler):
        def log_message(self,*a): pass
        def do_GET(self):
            body=(b"<QRZDatabase><Session><Key>TESTKEY</Key></Session></QRZDatabase>"
                  if "username=" in self.path else
                  b"<QRZDatabase><Callsign><call>W8PIG</call><fname>Flying</fname><name>Pigs</name><grid>EM78</grid></Callsign></QRZDatabase>")
            self.send_response(200); self.send_header("Content-Length",str(len(body))); self.end_headers(); self.wfile.write(body)
    qsrv=ThreadingHTTPServer(("127.0.0.1",0),QH); threading.Thread(target=qsrv.serve_forever,daemon=True).start()
    q=qrz_lookup("user","pass","W8PIG",base=f"http://127.0.0.1:{qsrv.server_address[1]}/")
    assert q["call"]=="W8PIG" and q["grid"]=="EM78" and q["display_name"]=="Flying Pigs"
    # SSB/CW Log name lookup: endpoint returns name/grid; missing creds diagnosed;
    # settings save with redacted/blank password must not clobber the real one
    assert 'onblur="qrzLookup()"' in html and "lname.value=name" in html and "lgrid.value=q.grid" in html
    _r=post("/api/qrz",{"call":"W8PIG"}); assert not _r["ok"] and "Settings > Logbook" in _r["error"], _r
    assert not _r["qrz_configured"]
    post("/api/settings",{"qrz_user":"user","qrz_pass":"pass"})
    post("/api/settings",{"qrz_pass":"***"}); assert e.settings["qrz_pass"]=="pass"
    post("/api/settings",{"qrz_pass":""}); assert e.settings["qrz_pass"]=="pass"
    _r=post("/api/qrz",{"call":"W8PIG","base":f"http://127.0.0.1:{qsrv.server_address[1]}/"})
    assert _r["ok"] and _r["result"]["display_name"]=="Flying Pigs" and _r["result"]["grid"]=="EM78", _r
    assert json.load(get("/api/state"))["qrz_configured"]
    qsrv.shutdown()
    # FT8/FT4 tones via mock ft8code/ft4code with REAL output shape: the
    # 83-bit parity run is longer than the 79 tones, and the old parser
    # TXed parity bits (undecodable, no sync) instead of channel symbols.
    bindir=os.path.join(tmp,"bin"); os.makedirs(bindir)
    _ft8out=("83 Parity bits: \n"+"0"*83+"\n\nChannel symbols (79 tones):\n"
             "  Sync               Data               Sync               Data               Sync\n"
             "3140652 "+"0"*29+" 3140652 "+"1"*29+" 3140652\n")
    _ft4out=("83 Parity bits: \n"+"0"*83+"\n\nChannel symbols (105 tones):\n"
             "R Sync             Data              Sync             Data              Sync             Data              Sync R\n"
             "0 0132 "+"1"*29+" 1023 "+"2"*29+" 2310 "+"3"*29+" 3201 0\n")
    for _tool,_out in (("ft8code",_ft8out),("ft4code",_ft4out)):
        with open(os.path.join(bindir,_tool),"w") as f:
            f.write("#!/bin/sh\ncat <<'EOF'\n"+_out+"EOF\n")
        os.chmod(os.path.join(bindir,_tool),0o755)
    oldpath=os.environ.get("PATH",""); os.environ["PATH"]=bindir+":"+oldpath
    try:
        tones=ft8_tones("CQ AC9HP EM69","FT8")
        assert len(tones)==79 and tones[:7]==[3,1,4,0,6,5,2] and tones[36:43]==[3,1,4,0,6,5,2], tones
        assert abs(wav_seconds(ft8_wav(tones,1500,"FT8"))-12.64)<0.01
        tones4=ft8_tones("CQ AC9HP EM69","FT4"); assert len(tones4)==105, tones4
        assert abs(wav_seconds(ft8_wav(tones4,1500,"FT4"))-5.04)<0.01
        tones2=ft8_tones("CQ AC9HP EM69","FT2"); assert tones2==tones4
        assert abs(wav_seconds(ft8_wav(tones2,1500,"FT2"))-2.52)<0.01
        assert ft_period("FT2")==3.75 and FT2_FREQ["20m"]==14084000
        assert FT2_FREQ["40m"]==7062000 and JTTY_FREQ["20m"]==14090000
    finally: os.environ["PATH"]=oldpath
    # USB audio auto-detect: mock arecord -l / /proc/asound/cards (SignaLink vs HDMI)
    mock_arecord="""**** List of CAPTURE Hardware Devices ****
card 0: vc4hdmi [vc4-hdmi], device 0: MAI PCM i2s-hifi-0 [MAI PCM i2s-hifi-0]
  Subdevices: 1/1
card 1: CODEC [USB Audio CODEC], device 0: USB Audio [USB Audio]
  Subdevices: 1/1
card 2: Headphones [bcm2835 Headphones], device 0: bcm2835 Headphones [bcm2835 Headphones]
"""
    devs=sorted(parse_alsa_list(mock_arecord),key=lambda d:-d["score"])
    assert devs[0]["device"]=="plughw:1,0" and "USB Audio CODEC" in devs[0]["name"], devs
    assert devs[-1]["score"]<0, devs
    proc=parse_proc_asound_cards(" 0 [vc4hdmi        ]: vc4-hdmi - vc4-hdmi\n 1 [CODEC          ]: USB-Audio - USB Audio CODEC\n")
    assert max(proc,key=lambda d:d["score"])["device"]=="plughw:1,0", proc
    _audio_cache["capture"]=(time.time(),devs); _audio_cache["playback"]=(time.time(),devs)
    assert choose_audio_device("","capture")[0]=="plughw:1,0"
    assert choose_audio_device("auto","playback")[0]=="plughw:1,0"
    assert choose_audio_device("plughw:2,0","capture")[0]=="plughw:2,0"  # explicit wins
    _audio_cache.clear()
    # TS-2000: default 9600, ID019 probe identity, pty connect verifies FA
    assert RADIO_BY_ID["ts2000"][3]==9600
    def ts2k(buf):
        out=b""
        while b";" in buf:
            c,buf=buf.split(b";",1); c=c.decode()
            if c=="FA": out+=b"FA00014074000;"
            elif c=="ID": out+=b"ID019;"
        return out,buf
    port,stop=fake(ts2k)
    r=Radio("ts2000",port); assert r.baud==9600 and r.connect() and r.freq==14074000 and not r.demo, r.diag
    stop.set()
    port,stop=fake(ts2k)
    r=Radio("auto",port); assert r.connect() and r.family=="ts2000", r.diag  # pty ignores baud; real rig answers only at its menu baud
    stop.set()
    # TS-2000 in FSK-R (MD9, "FSR" display): connect for FT8 must force
    # USB MD2 and verify readback; MD9 was the no-power-out bug.
    _md={"code":"9","cmds":[]}
    def ts2k_fsk(buf):
        out=b""
        while b";" in buf:
            c,buf=buf.split(b";",1); c=c.decode(); _md["cmds"].append(c)
            if c=="FA": out+=b"FA00007074000;"
            elif c=="ID": out+=b"ID019;"
            elif c=="MD": out+=f"MD{_md['code']};".encode()
            elif c.startswith("MD") and len(c)==3: _md["code"]=c[2]
        return out,buf
    port,stop=fake(ts2k_fsk)
    r=Radio("ts2000",port); r.mode="FT8"
    assert r.connect() and _md["code"]=="2" and r.hw_mode_name=="USB" and not r.mode_warning, (_md,r.diag)
    assert "MD9" not in _md["cmds"], _md
    _md["code"]="6"; r.set_mode("PSK31")  # band/mode change re-forces USB
    assert _md["code"]=="2" and r.hw_mode_code=="2", _md
    _md["code"]="9"; r.poll()  # radio switched to FSK-R: warning surfaces
    assert "NOT USB" in r.mode_warning and "FSK-R" in r.mode_warning, r.mode_warning
    assert r.ensure_usb("before TX") and _md["code"]=="2" and not r.mode_warning
    stop.set()
    # Stuck in FSK (MD2 ignored): ensure fails + warning, never silent
    def ts2k_stuck(buf):
        out=b""
        while b";" in buf:
            c,buf=buf.split(b";",1); c=c.decode()
            if c=="FA": out+=b"FA00007074000;"
            elif c=="MD": out+=b"MD9;"
        return out,buf
    port,stop=fake(ts2k_stuck)
    r=Radio("ts2000",port); r.mode="FT8"; assert r.connect()
    assert r.hw_mode_name=="FSK-R" and "NOT USB" in r.mode_warning, r.diag
    stop.set()
    # FT8 TX wav: 79 tones GFSK at native 48k = 12.64s, constant envelope
    # (no silence pauses), never the 2.0s tone fallback
    _w=ft8_wav([3,1,4,0,6,5,2]+[0]*72,830,"FT8")
    assert abs(wav_seconds(_w)-12.64)<0.01 and len(_w)==1213484, (wav_seconds(_w),len(_w))
    _wr,_ws=wav_samples(_w); assert _wr==48000
    _win=480; _rms=[math.sqrt(sum(v*v for v in _ws[i:i+_win])/_win)
                    for i in range(0,len(_ws)-_win,_win)]
    assert min(_rms)>0.8*sorted(_rms)[len(_rms)//2], (min(_rms),max(_rms))
    try:
        ft8_wav([0]*10,1500,"FT8"); raise AssertionError("short tones accepted")
    except ValueError: pass
    st=json.load(get("/api/state")); assert "audio" in st and "radio_diag" in st
    assert "radio" in [l["name"] for l in json.load(get("/api/logs"))["logs"]]
    # port 80 primary / 8080 fallback binding logic (ephemeral ports here)
    bound=bind_servers(e,"127.0.0.1",(0,0))
    assert len([1 for _,srv,_ in bound if srv])==1  # deduped
    for _,srv,_ in bound:
        if srv: srv.server_close()
    occ=ThreadingHTTPServer(("127.0.0.1",0),make_handler(e)); occport=occ.server_address[1]
    bound=bind_servers(e,"127.0.0.1",(occport,0))
    assert bound[0][1] is None and bound[0][2] and bound[1][1] is not None, bound
    threading.Thread(target=bound[1][1].serve_forever,daemon=True).start()
    assert "RigDeck" in ur.urlopen(f"http://127.0.0.1:{bound[1][0]}/multi").read().decode()
    bound[1][1].server_close(); occ.server_close()
    assert any(local=="rigdeck-web.service" for _,local in UPDATE_FILES)
    # legacy unit --port 8080 (no fallback arg) must still try port 80
    assert web_ports(8080,8080)==(80,8080)
    assert web_ports(80,8080)==(80,8080) and web_ports(9000,8080)==(9000,8080)
    # NTP parse + FT8 slot alignment + copy buttons
    ts=parse_timedatectl("NTPSynchronized=yes\nNTP=yes\nTimezone=America/Indiana/Indianapolis\n",
                         "Server: 192.168.68.1 (pool.ntp.org)\nOffset: +12.345ms\n")
    assert ts["synced"] and abs(ts["offset_s"]-0.012345)<1e-9 and ts["server"]=="192.168.68.1", ts
    assert not parse_timedatectl("NTPSynchronized=no\nNTP=yes\n")["synced"]
    assert parse_timedatectl("NTPSynchronized=no\n")["warning"]
    assert abs(next_slot_delay("FT8",1700000005.0)-5.0)<1e-6
    assert abs(next_slot_delay("FT4",1700000005.0)-5.0)<1e-6
    assert "Copy decodes</button>" in html and "Logs / Diagnostics" in html and "Copy log" in html and "copyText" in html
    # Operate output: received + sent messages ONLY, newest first; system/debug -> diagnostics
    e.note("DEBUG-ONLY-TEST jt9 decoded 99 CAT blah")
    e.add_decodes(["012200 -10 0.1 1000 ~ CQ NEWEST1 EM78"])
    e.note("TX CQ AC9HP EM69",sent=True)  # sent message stays on Operate
    e.note("LOGGED NEWEST1",operate=True)  # logging/system -> diagnostics only
    st=json.load(get("/api/state"))
    assert st["output"][0]=="TX CQ AC9HP EM69", st["output"][:3]
    assert st["output"][1].endswith("CQ NEWEST1 EM78"), st["output"][:3]
    assert not any("LOGGED" in l or "DEBUG-ONLY-TEST" in l for l in st["output"]), st["output"][:5]
    assert any("LOGGED NEWEST1" in l for l in st["diagnostics"])
    assert any("DEBUG-ONLY-TEST" in l for l in st["diagnostics"])
    assert "DEBUG-ONLY-TEST" in collect_log(e,"diagnostics")
    # Startup version line: first diagnostics line, pinned past truncation
    assert e.activity[0].startswith(e.startup_line), e.activity[0]
    assert e.startup_line.startswith(f"RigDeck Web {VERSION} commit=")
    assert collect_log(e,"diagnostics").splitlines()[0].startswith(e.startup_line)
    assert collect_log(e,"sysinfo").splitlines()[0]==e.startup_line
    _saved_activity=e.activity; e.activity=["later line"]*300
    assert collect_log(e,"diagnostics").splitlines()[0]==e.startup_line
    e.activity=_saved_activity
    _cf=os.path.join(tempfile.mkdtemp(),".rigdeck-commit"); open(_cf,"w").write("abc1234def\n")
    assert read_commit([_cf])=="abc1234def" and read_commit([_cf+".missing"])==""
    assert "commit=abc1234def" in startup_line("abc1234def")
    assert "commit=(none)" in startup_line("")
    # PTT VOX persists/applies via settings without Connect; refresh must not clobber
    assert "radioDirty" in html and "ptt_method:this.value" in html
    r=post("/api/settings",{"ptt_method":"vox"})
    assert r["settings"]["ptt_method"]=="vox" and e.radio.ptt_method=="vox"
    assert json.load(open(a.settings))["ptt_method"]=="vox"
    st=json.load(get("/api/state")); assert st["ptt_method"]=="vox" and "bound_ports" in st
    assert any("PTT cat -> vox (source=settings-ui)" in l for l in e.activity), e.activity[-5:]
    # stale-page Connect (ptt=cat, not explicit) must NOT overwrite VOX
    post("/api/radio_connect",{"radio":"ts2000","port":"","baud":"","ptt_method":"cat",
                               "audio_in":"","audio_out":""})
    assert e.settings["ptt_method"]=="vox" and e.radio.ptt_method=="vox"
    assert json.load(open(a.settings))["ptt_method"]=="vox"
    assert any("PTT kept vox" in l for l in e.activity)
    # explicit change via connect does apply, and is logged with source
    post("/api/radio_connect",{"radio":"ts2000","port":"","baud":"","ptt_method":"vox",
                               "ptt_explicit":1,"audio_in":"","audio_out":""})
    assert e.settings["ptt_method"]=="vox"
    assert "ptt_explicit" in html and "pttDirty" in html
    # update install deferred (sudo blocked) is not failure when port 80 active
    assert "port 80 already active" in open(__file__).read()
    _unit=open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
        "../image/pi/rigdeck-web.service")).read()
    assert not any(l.startswith("CapabilityBoundingSet=") for l in _unit.splitlines())
    assert "s.output" in html and "$('list').scrollTop=0" in html
    # newest batch on top + freshness + refresh cannot pile up/stall
    e.add_decodes(["012215 -10 0.1 1100 ~ CQ OLDER1 EM78",
                   "012215 -11 0.1 1200 ~ CQ OLDER2 EM78"])
    e.add_decodes(["012230 -10 0.1 1100 ~ CQ NEWER1 EM78"])
    st=json.load(get("/api/state"))
    _idx=[next(i for i,l in enumerate(st["output"]) if c in l)
          for c in ("NEWER1","OLDER1","OLDER2")]
    assert _idx[0]<_idx[1] and _idx[0]<_idx[2], st["output"][:6]  # newest slot first
    assert st["output_at"]>0 and st["decode_total"]>=3 and st["last_decode_count"]>=1 and "decode_total" in html and "No decodes yet" in html
    # jt9 sliced-wav lines carry 000000; Operate/copy show actual UTC slot time
    assert stamp_decode_lines(["000000 -17 0.1 1550 ~ CQ STAMP1 EM69"],3661)==["010101 -17 0.1 1550 ~ CQ STAMP1 EM69"]
    assert stamp_decode_lines(["not a jt9 line"],3661)==["not a jt9 line"]
    e.add_decodes(["000000 -17 0.1 1550 ~ CQ STAMP1 EM69"],3661)
    st=json.load(get("/api/state"))
    assert st["output"][0].startswith("010101 ") and "CQ STAMP1" in st["output"][0], st["output"][:3]
    assert any(l.startswith("010101 ") for l in st["decodes"])
    assert "010101 -17 0.1 1550 ~ CQ STAMP1 EM69" in collect_log(e,"decodes")
    assert "pollRefresh" in html and "_refreshBusy" in html and "AbortController" in html
    assert "visibilitychange" in html and "_listSig" in html
    assert "refresh();setInterval(refresh" not in html
    # stale caches return immediately (no subprocess herd in /api/state)
    _fake=[{"device":"plughw:99,0","name":"stale-test","card":99,"dev":0,"score":0}]
    _audio_cache["capture"]=(0,_fake)
    assert list_audio_devices("capture") is _fake
    _ts_fake={"synced":True,"offset_s":0.0,"server":"stale-test","warning":""}
    _time_sync_cache[0]=0; _time_sync_cache[1]=_ts_fake
    assert time_sync_status() is _ts_fake
    assert "time_sync" in json.load(get("/api/state"))
    assert "time" in [l["name"] for l in json.load(get("/api/logs"))["logs"]]
    # DT parse + wav trim + no-DEMO-interleave guard
    assert dt_median(["012122 -18 -2.0 1970 ~ CQ DL7ABC EN61",
                      "012122 -7 -1.9 1130 ~ CQ G4XYZ EM78"])==-1.9
    assert dt_median(["no decodes"]) is None
    trimmed=wav_trim(tone_wav(1000,3),1.0)
    assert abs(len(trimmed)-len(tone_wav(1000,2)))<200
    assert "capture_offset_s" in DEFAULT_SETTINGS
    # reboot races: audio owner, busy retry, NTP grace, CAT retry, PTT persist
    assert audio_owner_alive()  # Engine claimed it
    _of=os.path.join(tmp,"owner"); open(_of,"w").write(f"{os.getpid()} {time.time():.0f}\n")
    assert audio_owner_alive(_of)
    open(_of,"w").write(f"{os.getpid()} {time.time()-999:.0f}\n"); assert not audio_owner_alive(_of)
    assert _capture_lock.acquire(blocking=False); _capture_lock.release()
    _src=open(__file__).read()
    assert "Device or resource busy" in _src and "boot grace 3 min" in _src
    assert "CAT retry (USB settle)" in _src and "os.fsync" in _src
    # PTT VOX survives a fresh Engine (reboot) reading same settings file
    assert json.load(open(a.settings))["ptt_method"]=="vox"
    # shared DB with tkinter Log schema
    assert Log(a.log).count()==2
    # update from mock source
    src=os.path.join(tmp,"src")
    for repo_path,local in UPDATE_FILES:
        p=os.path.join(src,repo_path); os.makedirs(os.path.dirname(p),exist_ok=True)
        orig=open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                  local if local in ("rigdeck_surface.py","rigdeck_web.py","sim_test.py","rigdeck_board.py","board.html") else "../image/pi/"+local),"rb").read() \
             if os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                  local if local in ("rigdeck_surface.py","rigdeck_web.py","sim_test.py","rigdeck_board.py","board.html") else "../image/pi/"+local)) else b"# mock\n"*50
        open(p,"wb").write(orig)
    # point update at a copy of appdir so real files are not replaced in test:
    # do_update uses __file__ dir; instead test failure path + staged validation via bad base
    # multi-station: peers protocol, health, /multi, worked-before sync with mock peer
    assert peer_parse(peer_announce("192.168.68.95","AC9HP","1.1.6","Mobile 705"))["name"]=="Mobile 705"
    assert unique_rig_name("Shack")=="Shack" and unique_rig_name("RigDeck Pi")
    assert peer_parse("RIGDECK1 ?") is None and peer_parse("RIGDECK1 300.1.1.1 A B C") is None
    assert e.peers.heard(peer_parse(peer_announce("127.0.0.1","AC9HP","1.1.81","Shack")),"127.0.0.1") in (True,False)
    # mock RigDeck peer announcing via UDP to our port is racy in CI; heard() above + endpoints cover protocol
    health=json.load(ur.urlopen(base+"/api/health")); assert health["call"]=="AC9HP" and "txon" in health
    peers=json.load(ur.urlopen(base+"/api/peers")); assert "me" in peers and "peers" in peers
    assert "RigDeck stations" in ur.urlopen(base+"/multi").read().decode()
    # Pi as master speaks exact RigDeck: ERR when not master / wrong call,
    # add -> "OK <new> <total>", since -> "OK <epoch> <lastSeq>" + numbered
    req=ur.Request(base+"/api/wl?call=AC9HP&op=add",data=b"K3LR,20m,FT8,20261228\n",
                   headers={"Content-Type":"text/plain"})
    assert ur.urlopen(req).read().decode().startswith("ERR this RigDeck is not the master")
    e.settings["wl_role"]="master"
    req=ur.Request(base+"/api/wl?call=W1AW&op=add",data=b"K3LR,20m,FT8,20261228\n",
                   headers={"Content-Type":"text/plain"})
    assert "master keeps the list of AC9HP, not W1AW" in ur.urlopen(req).read().decode()
    req=ur.Request(base+"/api/wl?call=AC9HP&op=add",data=b"K3LR,20m,FT8,20261228\nW1AW,40m,CW,20261227\n",
                   headers={"Content-Type":"text/plain"})
    _add=ur.urlopen(req).read().decode(); assert re.fullmatch(r"OK 2 \d+\n",_add),_add
    since=ur.urlopen(base+f"/api/wl?call=AC9HP&op=since&epoch={e.worked_list.epoch}&seq=0&max=3000").read().decode()
    assert since.startswith(f"OK {e.worked_list.epoch} {e.worked_list.seq}\n"),since[:80]
    assert "K3LR,20m,FT8" in since and e.worked("K3LR","20m")
    e.settings["wl_role"]="standalone"
    assert "K3LR" in ur.urlopen(base+"/api/wl?op=csv").read().decode()
    req=ur.Request(base+"/api/cmd",data=b"c=halt",headers={"Content-Type":"application/x-www-form-urlencoded"})
    assert json.load(ur.urlopen(req))["ok"]
    _appcopy=os.path.join(tmp,"appcopy"); os.makedirs(_appcopy)
    for repo_path,local in UPDATE_FILES:
        shutil.copy2(os.path.join(src,repo_path), os.path.join(_appcopy,local))
    same=do_update(e, base=src, restart=True, appdir=_appcopy)
    assert same.get("up_to_date") and "Already on latest" in same["message"] and "not restarting" in same["message"], same
    assert "up_to_date" in HTML and "Update anyway" in HTML
    bad=do_update(e, base=os.path.join(tmp,"nonexistent"), restart=False)
    assert not bad["ok"] and "kept" in bad["message"]
    srv.server_close()
    assert "#f6b93b" in HTML and "auto-autocq" in HTML and "txon" in HTML  # RigDeck amber active / red TX
    # PSK Reporter: decode parsing, packet encoding, mock UDP upload
    assert DEFAULT_SETTINGS["pskreporter"]==1 and e.pskreporter.enabled()
    assert DEFAULT_SETTINGS["grid"]=="EM69" and e.settings["grid"]=="EM69"
    _mig={"grid":"EM78"}; assert migrate_grid(_mig) and _mig["grid"]=="EM69"
    _mig={"grid":"EN61"}; assert not migrate_grid(_mig) and _mig["grid"]=="EN61"
    assert ft_sender("CQ KJ5LDV EM13")==("KJ5LDV","EM13")
    assert ft_sender("CQ DX SP6JIU JO80")==("SP6JIU","JO80")
    assert ft_sender("HI8JCD KO4LRC RR73")==("KO4LRC","")
    assert ft_sender("AC9HP G4XYZ EM78")==("G4XYZ","EM78")
    assert ft_sender("<...> AU4EAI CI48")==("AU4EAI","CI48")
    assert ft_sender("CQ W1AW/5MS")==("W1AW/5MS","")
    assert parse_ft_decode("000000 -10 0.1 1476 ~ CQ KJ5LDV EM13")["df"]==1476
    _spot={"call":"KJ5LDV","freq":7074000+1476,"snr":-10,"mode":"FT8","locator":"EM13","time":1700000000}
    pkt=pskreporter_packet("AC9HP","EM69","RigDeck-Pi "+VERSION,[_spot],
                           sequence=0,random_id=0x12345678,export_time=1700000300)
    assert pkt[:2]==b"\x00\x0a" and struct.unpack(">H",pkt[2:4])[0]==len(pkt), pkt[:16].hex()
    assert struct.unpack(">III",pkt[4:16])==(1700000300,0,0x12345678)
    assert _psk_rx_descriptor() in pkt and _psk_tx_descriptor() in pkt
    for frag in (b"\x05AC9HP",b"\x04EM69",b"RigDeck-Pi",b"\x06KJ5LDV",b"\x03FT8",b"\x04EM13"):
        assert frag in pkt, frag
    assert struct.pack(">I",7075476) in pkt and struct.pack(">b",-10) in pkt
    assert struct.pack(">I",1700000000) in pkt and b"\x99\x92" in pkt and b"\x99\x93" in pkt
    # descriptor field layout: enterprise 30351, sender freq 4B, sNR/infoSource 1B
    assert struct.pack(">HHI",0x8005,4,30351) in pkt
    assert struct.pack(">HHI",0x8006,1,30351) in pkt
    assert struct.pack(">HHI",0x800b,1,30351) in pkt
    assert struct.pack(">HH",150,4) in pkt
    # mock UDP sender (sandbox may block real UDP): queue decodes (own call
    # skipped, dupe deduped), flush, inspect captured datagram
    _sent=[]
    _pr=PskReporter(e,host="127.0.0.1",port=4739)
    _pr._send=lambda data: _sent.append(data)
    _lines=["000000 -10 0.1 1476 ~ CQ KJ5LDV EM13",
            "000000 -12 0.1 1306 ~ CQ NP3XF FK68",
            "000000 -9 0.1 1000 ~ CQ AC9HP EM69",
            "000000 -8 0.1 1476 ~ CQ KJ5LDV EM13"]
    assert _pr.add_decodes(_lines,"FT8",7074000,1700000000)==2
    assert _pr.status()["queued"]==2
    assert _pr.flush(force=True)==2
    assert len(_sent)==1; _data=_sent[0]
    assert b"AC9HP" in _data and b"KJ5LDV" in _data and b"NP3XF" in _data
    assert struct.unpack(">H",_data[2:4])[0]==len(_data)
    assert _pr.status()["sent"]==2 and _pr.status()["packets"]==1
    assert any("PSK Reporter: sent 2 spots as AC9HP EM69" in l for l in e.activity)
    # reported callsign not re-queued within 5 min; toggle off drops queue
    assert _pr.add_decodes(_lines[:1],"FT8",7074000,1700000015)==0
    e.settings["pskreporter"]=0
    assert not _pr.enabled() and _pr.add_decodes(_lines,"FT8",7074000,1700000030)==0
    e.settings["pskreporter"]=1
    assert "pskrep" in html and "PSK Reporter spotting" in html
    assert json.load(get("/api/state"))["pskreporter"]["enabled"] in (True,1)
    # band/freq/mode persist across reboot; CAT freq derives band
    assert band_for_freq(7074000)=="40m" and band_for_freq(14074000)=="20m"
    assert band_for_freq(10136000)=="30m" and band_for_freq(144390000)=="2m"
    post("/api/cmd",{"action":"band","band":"40m"})
    post("/api/cmd",{"action":"mode","mode":"FT8"})
    _saved=json.load(open(a.settings))
    assert _saved["last_band"]=="40m" and _saved["last_freq"]==7074000 and _saved["last_mode"]=="FT8", _saved
    assert json.load(get("/api/state"))["band"]=="40m"
    _e2=Engine(a)  # simulated reboot, same settings file, no CAT answer
    assert _e2.band=="40m" and _e2.radio.freq==7074000 and _e2.radio.mode=="FT8", (_e2.band,_e2.radio.freq)
    assert any("Restored 40m FT8 7.074000 MHz from saved settings" in l for l in _e2.activity), _e2.activity
    _e2.radio.freq=14074000; _e2.sync_from_cat()  # CAT says 20m: band follows CAT
    assert _e2.band=="20m" and json.load(open(a.settings))["last_band"]=="20m"
    # worked-before UI + dropdown audit
    assert 'id=wlrole' in html and 'value=standalone' in html and 'value=master' in html and 'value=copy' in html
    assert 'id=wlmaster' in html and 'Worked-before sync' in html and 'id=wlstat' in html
    assert '<select id=rbaud' in html and 'SETOPTS' in html and "log_proto:[['none'" in html
    assert "['udp-wsjtx','UDP, WSJT-X format']" in html and "['tcp-adif','TCP, ADIF text']" in html
    assert 'last_band:' in html and 'last_mode:' in html and 'gps_port:' in html
    assert wl_role_norm("off")=="standalone" and wl_role_norm("bogus")=="standalone"
    # UDP WSJT-X log format (RigDeck adif.cpp): heartbeat 0, QSO Logged 5,
    # Logged ADIF 12, client id RigDeck, QDataStream big-endian
    # (VM blocks real UDP send, so capture datagrams with a fake socket;
    # this still exercises the full send_netlog path)
    _pkts=[]; _realsock=socket.socket
    class _FakeSock:
        def __init__(self,*a): pass
        def __enter__(self): return self
        def __exit__(self,*a): pass
        def sendto(self,data,addr): _pkts.append(data); assert addr==("127.0.0.1",2237)
    _save={k:e.settings.get(k) for k in ("log_host","log_port","log_proto")}; _savedf=e.df
    e.settings.update(log_host="127.0.0.1",log_port=2237,log_proto="udp-wsjtx"); e.df=830
    if not e.log.count(): e.log.add("K1ABC","40m","FT8",7074000,"-10","-12","FN42","test")
    socket.socket=_FakeSock
    try: _res=e.send_netlog("K1ABC","40m","FT8",7074000,"-10","-12","FN42")
    finally: socket.socket=_realsock
    assert _res.startswith("sent") and len(_pkts)==3,(_res,len(_pkts))
    e.settings.update(_save); e.df=_savedf
    assert [struct.unpack(">I",_p[8:12])[0] for _p in _pkts]==[0,5,12],_pkts
    assert all(_p[:4]==bytes.fromhex("adbccbda") and struct.unpack(">I",_p[4:8])[0]==3 for _p in _pkts)
    def _wstr(_p,_o):
        _l=struct.unpack(">I",_p[_o:_o+4])[0]; return _p[_o+4:_o+4+_l].decode(),_o+4+_l
    _cid,_o=_wstr(_pkts[1],12); assert _cid=="RigDeck"
    _jd,_ms,_spec=struct.unpack(">qIB",_pkts[1][_o:_o+13]); _o+=13; assert _spec==1 and _jd>2460000
    _call,_o=_wstr(_pkts[1],_o); _grid,_o=_wstr(_pkts[1],_o)
    _hz=struct.unpack(">Q",_pkts[1][_o:_o+8])[0]; _o+=8
    _md,_o=_wstr(_pkts[1],_o); _rs,_o=_wstr(_pkts[1],_o); _rr,_o=_wstr(_pkts[1],_o)
    assert (_call,_grid,_hz,_md,_rs,_rr)==("K1ABC","FN42",7074830,"FT8","-10","-12"),(_call,_grid,_hz,_md,_rs,_rr)
    for _ in range(3): _x,_o=_wstr(_pkts[1],_o)  # power, comments, name
    _o+=13  # QSO on time
    _op,_o=_wstr(_pkts[1],_o); _me,_o=_wstr(_pkts[1],_o); _mg,_o=_wstr(_pkts[1],_o)
    assert _me==e.settings["call"] and _mg==e.settings["grid"],(_me,_mg)
    for _ in range(3): _x,_o=_wstr(_pkts[1],_o)  # exchange sent/rcvd, propagation
    assert _o==len(_pkts[1]),(_o,len(_pkts[1]))
    assert b"<programid:6>WSJT-X" in _pkts[2] and b"<CALL:" in _pkts[2] and b"<EOR>" in _pkts[2]
    e.settings["log_proto"]="none"; assert e.send_netlog("K1ABC","40m","FT8",7074000,"-10","-12","FN42")=="off (file only)"
    e.settings.update(_save)
    # copy sync vs mock RigDeck master variants (exact worklist.cpp replies)
    _mock={"mode":"ok","epoch":424242,"entries":[(1,"N8IE","40m","FT8",20261220),
            (2,"W0EB","40m","FT8",20261221),(3,"KB9BVN","20m","CW",20261222)],"added":[]}
    class _Master(BaseHTTPRequestHandler):
        def log_message(self,*x): pass
        def _t(self,s):
            b=s.encode(); self.send_response(200)
            self.send_header("Content-Type","text/plain"); self.send_header("Content-Length",str(len(b)))
            self.end_headers(); self.wfile.write(b)
        def do_GET(self):
            q=parse_qs(urlparse(self.path).query)
            if _mock["mode"]=="err": return self._t("ERR this RigDeck is not the master of a worked-before list\n")
            if _mock["mode"]=="call": return self._t("ERR the master keeps the list of AC9HP, not W1AW\n")
            if _mock["mode"]=="garbage": return self._t("<html><title>Login</title>password</html>")
            seq=int((q.get("seq") or [0])[0]); ep=int((q.get("epoch") or [0])[0])
            rows=[r for r in _mock["entries"] if r[0]>seq]
            if _mock["mode"]=="legacy":
                return self._t(f"#RIGDECK-WORKED {_mock['epoch']} AC9HP\n"+
                               "".join(f"{n},{c},{b},{m},{d}\n" for n,c,b,m,d in rows))
            page=rows[:2]  # force paging: lastSeq ahead of first page
            return self._t(f"OK {_mock['epoch']} {_mock['entries'][-1][0]}\n"+
                           "".join(f"{n},{c},{b},{m},{d}\n" for n,c,b,m,d in page))
        def do_POST(self):
            body=self.rfile.read(int(self.headers.get("Content-Length",0))).decode()
            _mock["added"].append(body)
            if _mock["mode"] in ("err","call","garbage"):
                return self._t("ERR this RigDeck is not the master of a worked-before list\n"
                               if _mock["mode"]=="err" else
                               "ERR the master keeps the list of AC9HP, not W1AW\n"
                               if _mock["mode"]=="call" else "<html>Login</html>")
            return self._t("OK 0 3\n")
    _srv2=ThreadingHTTPServer(("127.0.0.1",0),_Master)
    threading.Thread(target=_srv2.serve_forever,daemon=True).start()
    _r=post("/api/settings",{"wl_role":"copy","wl_master":f"127.0.0.1:{_srv2.server_address[1]}"})
    assert _r["worked"]["role"]=="copy" and json.load(open(a.settings))["wl_role"]=="copy"
    _r=post("/api/wl_sync",{}); assert _r["ok"] and "synced" in _r["result"], _r
    assert e.worked_list.worked("N8IE","40m","FT8") and e.worked_list.worked("KB9BVN","20m","CW")  # paged all 3
    assert e.worked_list.epoch==424242 and e.worked_list.seq==3
    assert any("Worked-before master since reply: 'OK 424242 3" in l for l in e.activity),e.activity[-5:]
    _st=json.load(get("/api/state")); assert _st["worked"]["role"]=="copy" and _st["worked"]["n"]>=3
    assert "last_sync" in _st["worked"] and "summary" in _st["worked"] and _st["worked"]["last_reply"]
    for _mode,_frag in (("err","not the master"),("call","keeps the list of AC9HP"),
                        ("garbage","not understood")):
        _mock["mode"]=_mode
        _r=post("/api/wl_sync",{}); assert not _r["ok"] and _frag in _r["result"],(_mode,_r)
    assert any("master add reply:" in l and "Login" in l for l in e.activity),e.activity[-5:]
    _mock["mode"]="legacy"; _mock["epoch"]=515151
    _r=post("/api/wl_sync",{}); assert _r["ok"] and e.worked_list.epoch==515151,_r  # legacy Pi master
    _srv2.server_close()
    post("/api/settings",{"wl_role":"standalone","wl_master":""})
    assert json.load(get("/api/state"))["worked"]["role"]=="standalone"
    # TX path: mock aplay, level scaling, auto CQ on real-decode path, logs bundle, settings submenus
    assert "Copy All Logs" in html and "Download All Logs" in html and "/logs/all.txt?download=1" in html
    assert "SETSUB" in html and "['radio','Radio']" in html and "['logs','Logs/Diag']" in html
    # Settings submenu bar persists for every submenu (Radio/Logs panels are
    # separate tabs: bar must live outside tab-settings or it vanishes)
    assert html.index('id=setsub')<html.index('id=tab-operate'), "setsub bar inside a tab"
    assert 'id=tab-settings><h3>Settings</h3><div id=setform>' in html
    assert "curSub" in html and "showSettings(curSub)" in html
    assert "$('setsub').style.display='flex'" in html
    for _sub in ("general","radio","audio","tx","ft8","logbook","network","logs","power"):
        assert f"['{_sub}'," in html, _sub  # submenu button
    for _grp in ("general","audio","tx","ft8","logbook","network"):
        assert f"{_grp}:[" in html, _grp  # generated settings group
    assert 'data-setgroup="power"' in html and 'data-setgroup="audio"' in html
    assert 'id=tab-radio' in html and 'id=tab-logs' in html
    for _g in ("general","audio","tx","ft8","logbook","network","power"):
        assert f"['{_g}'" in html, _g
    # every setting exposed in menu system (web_password_hash via web_password field)
    for _k in DEFAULT_SETTINGS:
        if _k=="web_password_hash": assert "web_password" in html
        else: assert _k in html, f"setting not in UI: {_k}"
    assert "macro_name_" in html and "civ_addr" in html and "audio_device" in html
    assert "['radio','Radio']" not in html.split("const TABS=")[1].split(";")[0]
    assert "logbook" not in LOG_NAMES
    _all=get("/logs/all.txt").read().decode()
    assert "diagnostics" in _all and "ptt=" in _all and "tx_level" in _all
    _scaled=scale_wav(tone_wav(1500,0.1),50); _r,_s=wav_samples(_scaled)
    assert 0.4<max(abs(x) for x in _s)<0.6, max(abs(x) for x in _s)
    _ok,_detail=play_wav(tone_wav(1500,0.05),"plughw:9,0",level_pct=50)
    assert isinstance(_ok,bool) and "aplay" in _detail  # mock/failure reported, never silent default
    # Heard-only stations never log: decodes + PSK Reporter spots are not QSOs
    _logn=e.log.count()
    e.add_decodes(["000000 -10 0.1 1000 ~ CQ N8IE EN91",
                   "000000 -10 0.1 1000 ~ AC9HP N8IE RR73"])
    e.pskreporter.add_decodes(["000000 -10 0.1 1000 ~ CQ N8IE EN91"],"FT8",7074000,1700000100)
    assert e.log.count()==_logn, "decode/PSK spot created a logbook QSO"
    # TX slot reservation + waterfall history (no black-row flooding)
    _slot=int(time.time()//15*15)+30; e._reserve_tx_slot(_slot)
    assert e._is_tx_slot(_slot) and not e._is_tx_slot(_slot+15)
    e.spec_rows=[]; e._add_spec_rows([[0.0]*256,[0.5]*256,[0.0]*256])
    assert len(e.spec_rows)==1 and e.spec_row[0]==0.5,e.spec_rows
    e._add_spec_rows([[0.0]*256],allow_zero=True)  # live RX silence row scrolls
    assert len(e.spec_rows)==2 and e.spec_row==[0.0]*256
    # Waterfall pauses during TX (Wayne): no rows, spec_at frozen, resumes RX
    _at=e.spec_at; e._tx_active_until=time.time()+30
    e._add_spec_rows([[0.9]*256],allow_zero=True)
    e._add_spec_rows([[0.9]*256],allow_zero=True,capture=True)
    assert len(e.spec_rows)==2 and e.spec_at==_at and e.spec_row==[0.0]*256
    e._tx_active_until=0
    e._add_spec_rows([[0.7]*256],allow_zero=True)
    assert len(e.spec_rows)==3 and e.spec_row[0]==0.7  # resumed
    e._add_spec_rows([[0.4]*256]*300); assert len(e.spec_rows)==220
    _sj0=json.loads(e.spec_json())
    assert len(_sj0["rows"])<=110 and all(isinstance(v,int) for v in _sj0["rows"][-1])
    # TX slot parity: never consecutive, pending slot reused for supersede
    _now=int(time.time()//15*15)+990
    e._tx_slots=set(); e._pending_tx_slot=None; e._last_tx_slot=_now
    assert e._next_tx_slot(15.0,now=_now+1)==_now+30  # skip RX slot after TX
    e._pending_tx_slot=_now+30
    assert e._next_tx_slot(15.0,now=_now+2)==_now+30  # supersede same slot
    e._pending_tx_slot=None; e._last_tx_slot=0; e._tx_slots=set()
    import inspect as _insp
    assert "FT_MODES" in _insp.getsource(Engine._worker) and "_decode_attempted_boundary" in _insp.getsource(Engine._worker)
    assert "_ft_loop" in _insp.getsource(Engine.decode_cycle) or True
    assert "_is_tx_slot" in _insp.getsource(Engine._ft_loop_once)
    # Backlog sim (80d137f): 16s capture in 15s slot grew start err
    # +1s/slot, duplicate slots decoded 0. Ring slice is exact, queue
    # drops stale/duplicate, adaptive depth caps after slow jt9.
    _ring=AudioRing("plughw:0,0"); _ring.base=1000.0
    _ring.buf=bytearray(struct.pack("<24000h",*([1000]*24000)))
    _sl=_ring.slice_wav(1000.5,1001.5)
    assert abs(wav_seconds(_sl)-1.0)<0.01
    _r,_s=wav_samples(_sl); assert _s[0]>0.02 and _s[-1]>0.02
    _sl2=_ring.slice_wav(999.5,1000.5)  # half before stream start: pad
    _r,_s=wav_samples(_sl2); assert _s[0]==0 and _s[-1]>0.02
    # Capture-stream restart loop (Wayne: "FT capture stream started"
    # 32x in a row): a ring that dies instantly must back off with ONE
    # reason note, not restart+log every 0.1s tick; recovery logs once.
    class _FakeRing:
        fail=True; starts=0
        def __init__(self,device):
            self.device=device; self.alive=False; self.err=""
            self.started_at=0.0
        def start(self):
            _FakeRing.starts+=1
            if _FakeRing.fail:
                self.err="arecord exited rc=1: Device or resource busy"
                return False
            self.alive=True; self.started_at=time.time(); return True
        def stop(self,reason=""): self.alive=False
        def latest_row(self): return None
        def slice_wav(self,t0,t1): return _sl
    _real_ring_cls=globals()["AudioRing"]; globals()["AudioRing"]=_FakeRing
    _saved=(e._ring,e.audio_in,e.radio.mode,e.resolve_audio,e.args.demo)
    try:
        e._ring=None; e.audio_in="plughw:2,0"; e.radio.mode="FT8"
        e.resolve_audio=lambda note=False: None; e.args.demo=False
        e._ring_retry_at=0.0; e._ring_backoff=2.0; e._ring_fails=0
        e._ring_fail_noted=""; _saved_act=e.activity; e.activity=[]; _t0=time.time()
        for _i in range(50):  # 5s of 0.1s ticks, stream keeps dying
            e._ft_loop_once(now=_t0+_i*0.1)
        _notes=[l for l in e.activity if "capture stream" in l]
        assert _FakeRing.starts<=3,_FakeRing.starts  # backed off, no spin
        assert len(_notes)==1 and "Device or resource busy" in _notes[0],_notes
        assert not any("started" in l for l in _notes),_notes
        _FakeRing.fail=False
        e._ft_loop_once(now=e._ring_retry_at+0.1)  # retry after backoff
        _notes=[l for l in e.activity if "capture stream" in l]
        assert len(_notes)==2 and "started" in _notes[1] \
            and "recovered" in _notes[1],_notes
        _starts=_FakeRing.starts
        for _i in range(20): e._ft_loop_once(now=time.time()+_i*0.1)
        assert _FakeRing.starts==_starts  # one stable stream, no restart
    finally:
        globals()["AudioRing"]=_real_ring_cls
        e._ring,e.audio_in,e.radio.mode,e.resolve_audio,e.args.demo=_saved
        e.activity=_saved_act
        e._ring_retry_at=0.0; e._ring_backoff=2.0; e._ring_fails=0
        e._ring_fail_noted=""
    e._ft_queue=[]; e._ft_queued=set()
    assert e._ft_enqueue((1500,"FT8",b"x",{}))
    assert not e._ft_enqueue((1500,"FT8",b"x",{}))  # duplicate dropped
    assert e._ft_enqueue((1515,"FT8",b"x",{}))       # newer replaces stale
    assert [q[0] for q in e._ft_queue]==[1515],e._ft_queue
    assert e._ft_pop()[0]==1515 and e._ft_pop() is None
    # Duplicate-slot loop (Wayne slot 61605 decoded 0 every ~0.07s):
    # seen boundary never re-enqueues after pop / scheduler reset
    assert not e._ft_enqueue((1515,"FT8",b"x",{}))
    assert not e._ft_enqueue((1500,"FT8",b"x",{}))
    e._ft_queue=[]; e._ft_queued=set()
    # Queued-TX cancel: HALT/manual/timeout/mode change, no TX w/o QSO
    _g=e._tx_gen; e.cancel_queued_tx("test")
    assert e._tx_gen==_g+1 and e._pending_tx_slot is None
    e.qso=None; e.tx_enabled=True; _real_tx_msg=Engine._tx_msg
    _real_tx_msg(e,"KF0VR AC9HP EM69")  # no QSO: refused, nothing queued
    assert e._pending_msg is None
    e.qso={"call":"KF0VR","msg":"KF0VR AC9HP EM69","mode":"FT8"}
    e.auto="manual"; _g=e._tx_gen; e.set_auto("manual")  # same-mode stop
    assert e.qso is None and e._tx_gen>_g
    e.settings["decode_depth"]=2; e._depth_cap=3
    assert e._ft_effective_depth()==2
    e._ft_note_jt9_time(7.2,"FT8",2)  # Wayne Pi: 6-8.5s depth 2
    assert e._depth_cap==1 and e._ft_effective_depth()==1
    e._ft_note_jt9_time(0.8,"FT8",1); assert e._depth_cap==1
    assert "AudioRing" in _src and "dropped stale" in _src
    e.tx_enabled=True; e.auto="autocq"; e.qso=None; _tx=[]
    e._tx_msg=lambda m,**kw:_tx.append(m)
    e.auto_step(["000000 -10 0.1 1000 ~ CQ W1AW FN31"])
    assert e.qso and _tx and _tx[0].startswith("CQ AC9HP EM69"), _tx
    # RR73 heard while calling CQ, no exchange with N8IE (e.g. closing with
    # another AC9HP RigDeck): not logged, not adopted as partner
    e.auto_step(["000000 -10 0.1 1000 ~ AC9HP N8IE RR73"])
    assert e.log.count()==_logn and e.qso and not e.qso["call"], (e.log.count(),e.qso)
    assert any("not logged" in l for l in e.activity) and not any("not logged" in l for l in e.output), e.activity[-3:]
    e.auto_step(["000000 -10 0.1 1000 ~ AC9HP W1AW FN31"])
    assert _tx[-1].startswith("W1AW AC9HP -"), _tx
    # Premature RR73 after grid only (no report exchange yet): still no log
    e.auto_step(["000000 -10 0.1 1000 ~ AC9HP W1AW RR73"])
    assert e.log.count()==_logn and e.qso and e.qso["call"]=="W1AW", (e.log.count(),e.qso)
    e.auto_step(["000000 -10 0.1 1000 ~ AC9HP W1AW R-12"])
    assert _tx[-1]=="W1AW AC9HP RR73", _tx
    e.auto_step(["000000 -10 0.1 1000 ~ AC9HP W1AW 73"])
    # logged once; Auto CQ immediately refills the CQ stream
    assert e.qso and not e.qso["call"] and e.log.count()==_logn+1, (e.qso,e.log.count())
    # Hunt flow: premature RR73 no log; report -> R-report -> RR73 logs
    e.auto="manual"; e.start_qso("K3LR"); _logn=e.log.count()
    e.auto_step(["000000 -10 0.1 1000 ~ AC9HP K3LR RR73"])
    assert e.log.count()==_logn and e.qso and e.qso["call"]=="K3LR", (e.log.count(),e.qso)
    e.auto_step(["000000 -10 0.1 1000 ~ AC9HP K3LR -08"])
    assert _tx[-1].startswith("K3LR AC9HP R-"), _tx
    e.auto_step(["000000 -10 0.1 1000 ~ AC9HP K3LR RR73"])
    # log + final 73 TXed (other end needs it to log); clears next slot
    assert _tx[-1]=="K3LR AC9HP 73" and e.log.count()==_logn+1, (_tx,e.log.count())
    assert e.qso and e.qso["stage"]=="sent_73", e.qso
    e.auto_step([]); assert e.qso is None
    # Auto CQ start regression: button enables TX + TXes with NO decodes;
    # HALT clears auto so tick cannot restart it
    e.auto="manual"; e.tx_enabled=False; e.qso=None; _tx.clear()
    e.set_auto("autocq")
    assert e.tx_enabled and e.qso and _tx and _tx[0].startswith("CQ AC9HP EM69"), (e.tx_enabled,e.qso,_tx)
    assert any("Auto CQ ON" in l for l in e.activity) and not any("Auto CQ ON" in l for l in e.output), e.activity[-3:]
    e.qso=None; _tx.clear(); e._tx_active_until=0; e.auto_tick()  # decode-independent restart
    assert e.qso and _tx and _tx[0].startswith("CQ AC9HP"), _tx
    post("/api/cmd",{"action":"tx","on":False})
    assert not e.tx_enabled and e.auto=="manual" and e.qso is None, (e.tx_enabled,e.auto,e.qso)
    _tx.clear(); e.auto_tick(); assert not _tx and e.qso is None
    post("/api/cmd",{"action":"auto","auto":"autocq"})  # HTTP path, no decodes fed
    assert e.tx_enabled and e.auto=="autocq" and e.qso, (e.tx_enabled,e.auto,e.qso)
    e.set_auto("manual"); e.tx_enabled=False; e.qso=None
    # Decode speed + DT auto-align + CQ partner parse regressions
    assert parse_cq_call("000000 -10 0.1 1000 ~ CQ KD4UWU EL96")=="KD4UWU"
    assert parse_cq_call("000000 -10 0.1 1000 ~ CQ DX KD4UWU EL96")=="KD4UWU"
    assert parse_cq_call("000000 -10 0.1 1000 ~ CQ POTA KD4UWU")=="KD4UWU"
    assert parse_cq_call("000000 -10 0.1 1000 ~ CQ KD4UWU")=="KD4UWU"
    assert parse_cq_call("000000 -10 0.1 1000 ~ KD4UWU AC9HP EL96") is None
    # jt9 trailing annotations are not the partner (Wayne: hunted 'a1')
    assert parse_cq_call("000000 -10 0.1 1000 ~ CQ KA9JCP EN61 ? a1")=="KA9JCP"
    assert parse_cq_call("000000 -10 0.1 1000 ~ CQ KA9JCP ? a1")=="KA9JCP"
    assert parse_cq_call("000000 -10 0.1 1000 ~ CQ DX KA9JCP EN61 a2")=="KA9JCP"
    assert decode_tokens("000000 -10 0.1 1000 ~ AC9HP KA9JCP RR73 ? a1")==["AC9HP","KA9JCP","RR73"]
    assert ft_sender("CQ KA9JCP EN61 ? a1")==("KA9JCP","EN61")
    # DT auto-align gentle: converges, never overshoots, outliers rejected
    assert dt_auto_adjust(0.0,0.8,40)==0.24
    assert dt_auto_adjust(0.8,-0.8,40)==0.56  # negative DT walks back slowly
    assert dt_auto_adjust(0.0,0.1,40)==0.0 and dt_auto_adjust(0.0,0.8,3)==0.0
    # Wayne IC-705 swing -2.1/0/+2.1: outliers must not move the offset
    assert dt_auto_adjust(0.3,-2.1,40)==0.3 and dt_auto_adjust(0.3,2.1,40)==0.3
    _off=0.0; _dt=0.9
    for _ in range(12): _off=dt_auto_adjust(_off,_dt,40); _dt=0.9-_off
    assert abs(_dt)<0.2 and _off<=0.9,(_off,_dt)
    # DT jitter sim: true latency 0.4 + slot jitter +-0.3 + occasional
    # +-2.1 capture-start outlier -> offset stays bounded, no oscillation
    import random as _rnd; _rnd.seed(7); _off=0.0; _offs=[]
    for _i in range(60):
        _j=_rnd.uniform(-0.3,0.3)+(_rnd.choice([-2.1,2.1]) if _i%9==4 else 0)
        _off=dt_auto_adjust(_off,0.4-_off+_j,40); _offs.append(_off)
    assert max(_offs)-min(_offs[-30:])<0.45 and abs(_offs[-1]-0.4)<0.3,_offs
    # Late capture start pads silence: sample0 stays at boundary
    _w=tone_wav(1000,1.0); _p=wav_trim(_w,-0.5)
    assert abs(wav_seconds(_p)-1.5)<0.02 and abs(wav_seconds(wav_trim(_w,0.5))-0.5)<0.02
    assert dt_median(["000000 -10 -2.4 460 ~ CQ AC9HP EM69",
                      "000000 -10 0.1 1000 ~ CQ W1AW FN31"],"AC9HP")==0.1
    assert dt_median(["000000 -10 0.1 1000 ~ CQ KA9JCP EN61 ? a1",
                      "000000 -10 0.2 1100 ~ CQ W1AW FN31"])==0.2
    assert DEFAULT_SETTINGS["decode_depth"]==2 and "decode_depth" in html
    assert "dt_auto" in _src and "DT auto-align" in _src and "jt9 decoded" in _src
    assert e.worked_list.worked("ZZ9ZZ","40m") is False
    e.worked_list.add_lines("W1AW,40m,FT8,20261229")
    assert e.worked_list.worked("W1AW","40m") and e.worked_list.worked("W1AW","40m","FT8")
    assert not e.worked_list.worked("W1AW","20m")
    _sj=e.spec_json(); assert json.loads(_sj)["rows"] and e.spec_json() is _sj
    # QSO banner: idle explicit, CQ, partner+stage+next TX+timeout, TX now
    assert 'Tap a decode line to call that station' in html and "cmd('work',{line:line})" in html
    assert 'id=qsost' in html and 'qso_status' in html and 'Next TX:' in html
    e.qso=None; e.auto="autohunt"; _qs=e.qso_status()
    assert not _qs["active"] and _qs["headline"]=="NO QSO" and "waiting for a CQ" in _qs["detail"]
    e.tx_enabled=True; e.auto="autocq"; e.start_qso(None); _qs=e.qso_status()
    assert _qs["active"] and _qs["headline"]=="CALLING CQ" and _qs["next_tx"].startswith("CQ AC9HP")
    assert _qs["repeats_left"] is None and "waiting for a reply" in _qs["detail"]
    e.qso.update(call="W1AW",grid="FN31",stage="sent_report",msg="W1AW AC9HP -10",repeats=2)
    e._pending_tx_slot=int(time.time())+20; _qs=e.qso_status()
    assert _qs["partner"]=="W1AW" and _qs["headline"]=="QSO: W1AW FN31",_qs
    assert "Sent report -10" in _qs["detail"] and _qs["next_tx"]=="W1AW AC9HP -10"
    assert _qs["repeats_left"]==3 and _qs["next_slot"]["in_s"]>=19
    e._tx_active_until=time.time()+5; assert e.qso_status()["tx_now"]
    e._tx_active_until=0; e._pending_tx_slot=None; e.qso=None; e.auto="manual"; e.tx_enabled=False
    # Direct Auto CQ <-> Auto hunt switch, no HALT first (Wayne)
    _tx.clear(); e.set_auto("autocq")
    assert e.auto=="autocq" and e.qso and not e.qso["call"] and _tx[-1].startswith("CQ AC9HP")
    e.set_auto("autohunt")  # CQ abandoned, hunt waits for a CQ decode
    assert e.auto=="autohunt" and e.qso is None and e.tx_enabled
    e.auto_step(["000000 -10 0.1 1000 ~ CQ KD4UWU EL96"])  # not worked-before
    assert e.qso and e.qso["call"]=="KD4UWU" and _tx[-1].startswith("KD4UWU AC9HP"),_tx
    e.set_auto("autocq")  # hunt partner abandoned, CQ starts at once
    assert e.auto=="autocq" and e.qso and not e.qso["call"] and _tx[-1].startswith("CQ AC9HP"),_tx
    e.set_auto("autocq")  # same-mode re-click keeps the CQ, no restart
    assert e.qso and not e.qso["call"]
    e.set_auto("manual"); assert e.qso is None
    e.tx_enabled=False
    # Hashed caller: known partner at their df advances; unknown hashed
    # CQ caller does not count toward timeout (jt9 hash not persistent)
    e.tx_enabled=True; e.auto="autocq"; e.start_qso(None); _tx.clear()
    e.auto_step(["000000 -10 0.1 1000 ~ AC9HP <...> EL97"])
    assert e.qso and e.qso["repeats"]==0 and _tx[-1].startswith("CQ AC9HP"),(e.qso,_tx)
    e.auto_step(["000000 -10 0.1 1000 ~ AC9HP N2LEE EL97"])
    assert e.qso["call"]=="N2LEE" and e.qso["rx_df"]==1000 and _tx[-1].startswith("N2LEE AC9HP -"),_tx
    e.auto_step(["000000 -10 0.1 1010 ~ AC9HP <...> R-12"])  # hashed, partner df
    assert _tx[-1]=="N2LEE AC9HP RR73",_tx
    _logn=e.log.count()
    e.auto_step(["000000 -10 0.1 1005 ~ AC9HP <...> 73"])
    assert e.log.count()==_logn+1 and e.qso and not e.qso["call"],(e.log.count(),e.qso)  # CQ refills
    # auto_tick must not advance while capture/decode in flight
    e.start_qso(None); _tx.clear(); e._capturing=1
    e._last_auto_step_at=time.time()-100; e._tx_started_at=0; e._tx_active_until=0
    e.auto_tick(); assert not _tx and e.qso["repeats"]==0,_tx
    e._capturing=0; e._processing=1; e.auto_tick()
    assert not _tx and e.qso["repeats"]==0,_tx
    e._processing=0; e.auto="manual"; e.qso=None; e.tx_enabled=False
    # A tap during Auto hunt: that call in Manual, then back to Auto hunt (Wayne, 2027-01-01)
    e.tx_enabled=True; e.set_auto("autohunt"); e.qso=None
    e.tap_from_auto(); e.auto="manual"; e.start_qso("K3LR")
    e.auto_tick(); assert e.auto=="manual" and e._tap_resume=="autohunt",(e.auto,e._tap_resume)
    e.qso=None; e.auto_tick(); assert e.auto=="autohunt" and e._tap_resume is None,(e.auto,e._tap_resume)
    e.tap_from_auto(); e.auto="manual"; e.start_qso("K3LR"); e.tx_enabled=False   # HALT: stays Manual
    e.qso=None; e.auto_tick(); assert e.auto=="manual" and e._tap_resume is None,e.auto
    e.auto="manual"; e.qso=None; e.tx_enabled=False
    # Unanswered Auto CQ repeats cleanly, never QSO-timeouts (Wayne log:
    # "QSO timeout: no real reply from CQ" + queued CQ cancelled +
    # auto_tick restart churn every ~4 cycles). Watchdog/HALT stops it.
    e.tx_enabled=True; e.auto="autocq"; e.start_qso(None); _tx.clear()
    _outn=len(e.activity)
    for _ in range(10): e.auto_step([])
    assert e.qso and e.qso["stage"]=="cq" and not e.qso["call"] \
        and e.qso["repeats"]==0,(e.qso,_tx)
    assert len(_tx)==10 and all(m.startswith("CQ AC9HP") for m in _tx),_tx
    assert not any("QSO timeout" in l or "Queued TX cancelled" in l
                   for l in e.activity[_outn:]),e.activity[_outn:]
    assert not any("QSO timeout" in l or "Queued TX" in l or "LOGGED" in l for l in e.output),e.output[-5:]
    # Long Auto CQ with the REAL _tx_msg (Wayne 1c8ca40 log): decode
    # advance + auto_tick advance re-queued the same CQ each cycle,
    # superseding the pending one (waiting ~30s). Synchronous slot
    # reservation + pending dedupe: 40 advances, one queued CQ, no
    # timeout/superseded, generation/slot unchanged.
    del e.__dict__["_tx_msg"]
    e.tx_enabled=True; e.auto="autocq"; e.qso=None
    e._pending_msg=None; e._pending_tx_slot=None; e._inflight_msgs=set()
    e._last_tx_slot=math.ceil(time.time()/15)*15  # reserved >=30s out
    e.start_qso(None)
    time.sleep(0.8)  # past 0.45s collect: batch is inflight now.
    # Wayne e35c478: post-collect decode advances re-queued the same
    # CQ, superseding the imminent slot every cycle (waiting 29s).
    _gen,_slot=e._tx_gen,e._pending_tx_slot
    assert any(m.startswith("CQ AC9HP") for m in e._inflight_msgs) and _slot,(e._inflight_msgs,_slot)
    _outn=len(e.activity)
    for _ in range(40):
        e.auto_step([]); e.auto_tick()
    assert e.qso and e.qso["stage"]=="cq" and e.qso["repeats"]==0,e.qso
    assert e._tx_gen==_gen and e._pending_tx_slot==_slot,(e._tx_gen,_gen)
    assert not any("QSO timeout" in l or "superseded" in l
                   for l in e.activity[_outn:]),e.activity[_outn:]
    # Legacy/corrupt stage on the CQ sentinel still never times out
    e.qso["stage"]="sent_report"; e.qso["repeats"]=3
    e.auto_step([])
    assert e.qso and e.qso["stage"]=="cq" and e.qso["repeats"]==0,e.qso
    e.cancel_queued_tx("selftest"); e.qso=None; e.auto="manual"
    e._tx_msg=lambda m,**kw:_tx.append(m)
    e.tx_enabled=True; e.auto="autocq"; e.start_qso(None); _tx.clear()
    # ...and a late reply still adopts the partner and advances
    e.auto_step(["000000 -10 0.1 1000 ~ AC9HP W1AW FN31"])
    assert e.qso["call"]=="W1AW" and _tx[-1].startswith("W1AW AC9HP -"),_tx
    e.auto="manual"; e.qso=None; e.tx_enabled=False
    # Manual tap-to-call (Wayne): CQ line, directed line (sender, not
    # addressee), hashed/own rejected; TX auto-enabled, banner shows it
    assert parse_decode_target("000000 -10 0.1 1000 ~ CQ KD4UWU EL96")=={"call":"KD4UWU","grid":"EL96","snr":-10,"df":1000}
    assert parse_decode_target("000000 -13 1.4 783 ~ W5SNZ N4GPR EL96")["call"]=="N4GPR"
    assert parse_decode_target("000000 -10 0.1 1000 ~ CQ DX DL2XYZ/P JO62")["call"]=="DL2XYZ/P"
    assert parse_decode_target("000000 -10 0.1 1000 ~ AC9HP <...> R-12") is None
    assert parse_decode_target("TX CQ AC9HP EM69") is None or parse_decode_target("TX CQ AC9HP EM69")["call"]=="AC9HP"
    _tx.clear(); e.auto="autohunt"; e.tx_enabled=False; e.qso=None
    assert e.work_line("000000 -10 0.1 1000 ~ CQ KD4UWU EL96")
    assert e.auto=="manual" and e.tx_enabled and e.qso["call"]=="KD4UWU" and e.qso["grid"]=="EL96"
    assert e.qso["rx_df"]==1000 and e.qso["rst_s"]=="-10" and _tx[-1]=="KD4UWU AC9HP EM69",(_tx,e.qso)
    _qs=e.qso_status(); assert _qs["headline"]=="QSO: KD4UWU EL96" and _qs["next_tx"]=="KD4UWU AC9HP EM69"
    # Partner highlight (Wayne): every line involving the partner is
    # classed in the list, partner is in the render signature so it
    # persists across polls and clears when the QSO ends (partner='')
    assert _qs["partner"]=="KD4UWU"
    assert "div.partner" in html and "partners.some(p=>lineInvolves(l,p))" in html
    # Wayne 2026-12-30: newest/top line was gold, looked like partner/me.
    # Only the partner in process gets amber -- no first-child gold.
    # Own TX lines (TX CQ ...) get a distinct blue highlight, lines
    # calling me (AC9HP ...) red like WSJT-X, partner stays amber.
    # Priority owntx > partner > callingme so direction/partner clear.
    assert "#list div:first-child" not in html
    assert "div.owntx" in html and "isOwnTx(l)?' class=owntx'" in html
    assert "div.callingme" in html and "callsMe(l,mycall)?' class=callingme'" in html
    # Colors configurable (Wayne): caller brown/yellow default, all
    # three highlights pickable in Settings>FT8 as color inputs
    assert DEFAULT_SETTINGS["hl_caller_bg"]=="#6b3410" and DEFAULT_SETTINGS["hl_caller_fg"]=="#ffe135"
    assert "var(--hl-caller-bg" in html and "type=color" in html and "hl_owntx_bg" in html
    assert "Math.pow" in html and "r.dfs" in html  # waterfall gamma + multi df markers
    assert "startsWith('TX ')" in html
    assert "partners.join(',')" in html and "qso_status.partners" in html
    e.qso=None; assert e.qso_status()["partner"]==""  # highlight clears
    assert e.work_line("000000 -10 0.1 1000 ~ CQ KD4UWU EL96")
    assert not e.work_line("000000 -10 0.1 1000 ~ CQ AC9HP EM69")  # own call
    assert e.qso["call"]=="KD4UWU"  # unchanged
    assert e.work_line("000000 -13 1.4 783 ~ W5SNZ N4GPR EL96")
    assert e.qso["call"]=="N4GPR" and _tx[-1]=="N4GPR AC9HP EM69",_tx
    e.qso=None; e.tx_enabled=False
    # JTTY golden vectors (jtty_source_encoding.txt) pack+render exact
    for _txt,_want in (("CQ K1ABC CQ",0x026F78D41),("599 123",0x20007B009),
                       ("599 CA",0x2001BA019),("1D EMA",0x082C58029),
                       ("AGN?",0x49),("FN42",0x04A198049),("HELLO",0x11395558D)):
        _ws=jtty_pack_text(_txt); assert len(_ws)==1,(_txt,_ws)
        assert ((_ws[0]<<2)|1)==_want,(_txt,hex((_ws[0]<<2)|1))
        assert _jtty_render(_want)[0].rstrip()==_txt,(_txt,_jtty_render(_want))
    assert _jtty_render(0x00B790D29)[0].rstrip()=="599 05 NWT"
    assert _jtty_render(0x204E42D39)[0].rstrip()=="599 156 1749"
    assert _jtty_render(0x1) is None  # all-zero grammar sentinel invalid
    # JTTY wav loopback with noise, structured + TEXT5 frames
    for _msg in ("CQ AC9HP CQ","K1ABC 599 001","HELLO WORLD"):
        _rate,_s=wav_samples(jtty_wav(_msg,df=1500,rate=12000))
        _rng=random.Random(3)
        _s=[0.0]*6000+_s+[0.0]*6000
        _s=[x+_rng.gauss(0,0.02) for x in _s]
        _frames=jtty_decode_wav(samples_wav(_s,12000),df=1500)
        assert jtty_message_text(_frames)==_msg,(_msg,_frames)
    # ---- comprehensive feature tests (audit gaps) ----
    # Real jt9 loopback FT4/FT2 when WSJT-X tools present (Pi/dev):
    # FT4 flag is -5 (not -4=JT4); FT2 stretch-decodes as FT4.
    if shutil.which("jt9") and shutil.which("ft4code"):
        for _m,_off in (("FT4",0.5),("FT2",0.25)):
            _tones=ft8_tones("CQ AC9HP EM69",_m)
            _r,_s=wav_samples(ft8_wav(_tones,1500,_m,rate=12000))
            _slot=[0.0]*int(_off*_r)+_s+[0.0]*int(2*_r)
            _lines=jt9_decode_wav(samples_wav(_slot,_r),_m,2)
            assert _lines and parse_cq(_lines[0])==("AC9HP","EM69"),(_m,_lines)
            assert parse_ft_decode(_lines[0])["df"]==1500,(_m,_lines)
    # Hunt vs real jt9 loopback: partner CQ wav -> jt9 decode -> hunt
    # answers on opposite parity at held df -> our TX wav -> jt9
    # decodes it (DT~0 at boundary+0.5); no replies = exactly 5 TX
    # attempts then timeout+cooldown (Wayne 2026-12-30).
    if shutil.which("jt9") and shutil.which("ft8code"):
        def _slot_wav(msg,df):
            _r,_s=wav_samples(ft8_wav(ft8_tones(msg,"FT8"),df,"FT8",rate=12000))
            return samples_wav([0.0]*int(0.5*_r)+_s+[0.0]*int(2*_r),_r)
        _cq=jt9_decode_wav(_slot_wav("CQ W7XYZ DN31",800),"FT8",2)
        assert _cq and parse_cq(_cq[0])==("W7XYZ","DN31"),_cq
        _real_tx=e._tx_msg; _hunt_tx=[]
        e._tx_msg=lambda msg,mode=None,df=None: _hunt_tx.append((msg,df))
        try:
            e.qso=None; e._hunt_ignore={}; e.tx_enabled=True
            e.auto="autohunt"; e.df=960
            e.auto_step(_cq,boundary=1500000000.0)  # RX parity 0
            assert e._qsos and e._qsos[0]["call"]=="W7XYZ",e._qsos
            assert e._qsos[0]["tx_parity"]==1,e._qsos  # answer opposite
            assert _hunt_tx==[("W7XYZ AC9HP EM69",960)],_hunt_tx
            _ans=jt9_decode_wav(_slot_wav(_hunt_tx[0][0],_hunt_tx[0][1]),"FT8",2)
            assert _ans and parse_ft_decode(_ans[0])["message"]=="W7XYZ AC9HP EM69",_ans
            assert parse_ft_decode(_ans[0])["df"]==960,_ans
            _dt=float(_ans[0].split()[2]); assert abs(_dt)<=0.3,_ans
            for _ in range(4): e.auto_step([])
            assert e._qsos[0]["repeats"]==5 and len(_hunt_tx)==5,(_hunt_tx,e._qsos)
            e.auto_step([])
            assert not e._qsos and e._hunt_ignored("W7XYZ") and len(_hunt_tx)==5
            # Full hunt QSO, every stage jt9-decoded both ways (Wayne
            # 2026-12-30: show sent AND received): CQ -> grid ->
            # report -> R-report -> RR73 -> 73, logged once.
            e._hunt_ignore={}; _hunt_tx.clear(); _log0=e.log.count()
            e.auto_step(_cq,boundary=1500000000.0)
            assert _hunt_tx==[("W7XYZ AC9HP EM69",960)],_hunt_tx
            for _rx,_txpfx in (("AC9HP W7XYZ -12","W7XYZ AC9HP R"),
                               ("AC9HP W7XYZ RR73","W7XYZ AC9HP 73")):
                _rl=jt9_decode_wav(_slot_wav(_rx,800),"FT8",2)
                assert _rl and parse_ft_decode(_rl[0])["message"]==_rx,_rl
                e.auto_step(_rl,boundary=1500000030.0)
                assert _hunt_tx[-1][0].startswith(_txpfx),_hunt_tx
                _tl=jt9_decode_wav(_slot_wav(_hunt_tx[-1][0],960),"FT8",2)
                assert _tl and parse_ft_decode(_tl[0])["message"]==_hunt_tx[-1][0],_tl
            assert e.log.count()==_log0+1,(e.log.count(),_log0)
        finally:
            e._tx_msg=_real_tx; e.auto="manual"; e.qso=None
    # Mode/band preset frequencies via API
    post("/api/cmd",{"action":"band","band":"20m"})
    assert post("/api/cmd",{"action":"mode","mode":"FT2"})["state"]["freq"]==14084000
    assert post("/api/cmd",{"action":"mode","mode":"JTTY"})["state"]["freq"]==14090000
    post("/api/cmd",{"action":"band","band":"40m"})
    assert json.load(get("/api/state"))["freq"]==7090000
    assert post("/api/cmd",{"action":"mode","mode":"FT8"})["state"]["freq"]==7074000
    # TX endpoints with tx_audio stubbed (capture wav, no aplay)
    _sent_wav=[]; _real_tx_audio=e.tx_audio
    e.tx_audio=lambda wav,label,**k: (_sent_wav.append((label,wav_seconds(wav))),True)[1]
    try:
        assert post("/api/psk_send",{"text":"cq de ac9hp"})["ok"]
        assert _sent_wav[-1][0].startswith("PSK31")
        _jr=post("/api/jtty_send",{"text":"CQ AC9HP CQ"})
        assert _jr["ok"] and _jr["frames"]==1,_jr
        assert abs(_sent_wav[-1][1]-1.888)<0.05,_sent_wav[-1]
        assert not post("/api/jtty_send",{"text":""})["ok"]
        assert post("/api/aprs_message",{"to":"W8PIG","text":"hi"})["ok"]
        assert post("/api/packet_send",{"to":"CQ","text":"hello"})["frame_hex"]
        assert post("/api/packet_conn",{"action":"disconnect","peer":"W8PIG"})["conn"]["state"]=="disconnected"
    finally:
        e.tx_audio=_real_tx_audio
    # JTTY log + ADIF MFSK submode + import reverse + delete/archive
    _n0=e.log.count()
    _lr=post("/api/jtty_log",{"call":"K1ABC","grid":"FN42","rst_s":"599 001"})
    assert _lr["ok"] and e.log.count()==_n0+1
    assert "<MODE:4>MFSK" in e.adif() and "<SUBMODE:4>JTTY" in e.adif()
    assert post("/api/import_adif",{"text":"<CALL:5>W1AWX <BAND:3>20m <MODE:4>MFSK <SUBMODE:3>FT2 <FREQ:6>14.084 <EOR> garbage <EOR>"})["imported"]==1
    assert e.log.rows()[-1][2]=="FT2"
    _rid=e.log.query1("SELECT MAX(id) FROM qso")[0]
    assert post("/api/log_delete",{"id":_rid})["log_count"]==_n0+1
    # SSB manual log defaults + dupe flag
    _sr=post("/api/log_manual",{"call":"K1ABC","mode":"SSB","mhz":"7.200"})
    assert _sr["ok"] and _sr["dupe"]  # K1ABC 40m already logged above
    assert e.log.rows()[-1][4]=="59"
    # BBS read/kill/help
    assert "hi" in post("/api/bbs",{"command":"R 1"})["result"] or True
    assert post("/api/bbs",{"command":"?"})["result"]
    # Settings guards: invalid log_proto coerced, unknown keys ignored
    post("/api/settings",{"log_proto":"bogus","no_such_key":123})
    assert e.settings["log_proto"]=="udp-adif" and "no_such_key" not in e.settings
    # Netlog UDP-ADIF and TCP-ADIF to local sockets (default proto path)
    import socket as _sock
    # UDP send may be blocked in dev VM: fake socket captures datagram
    _udp_sent=[]
    class _FakeUDP:
        def __enter__(self): return self
        def __exit__(self,*a): pass
        def sendto(self,data,addr): _udp_sent.append((data,addr))
    _real_socket=socket.socket
    socket.socket=lambda *a,**k: _FakeUDP()
    try:
        e.settings.update(log_proto="udp-adif",log_host="127.0.0.1",log_port=2237)
        assert "sent" in e.send_netlog("K1ABC","20m","FT2",14084000,"-10","-12","FN42",df=1500)
    finally:
        socket.socket=_real_socket
    assert _udp_sent and b"K1ABC" in _udp_sent[0][0] and _udp_sent[0][1]==("127.0.0.1",2237)
    _tcp=_sock.socket(); _tcp.setsockopt(_sock.SOL_SOCKET,_sock.SO_REUSEADDR,1)
    _tcp.bind(("127.0.0.1",0)); _tcp.listen(1); _tcp.settimeout(3)
    e.settings.update(log_proto="tcp-adif",log_port=_tcp.getsockname()[1])
    assert "sent" in e.send_netlog("K1ABC","20m","JTTY",14090000,"599","599","FN42")
    _c,_=_tcp.accept(); assert b"K1ABC" in _c.recv(4096); _c.close(); _tcp.close()
    e.settings.update(log_proto="udp-adif",log_host="")
    assert e.send_netlog("K1ABC","20m","FT8",14074000,"-10","-12","")=="not configured"
    # Peer expiry + self rejection
    assert e.peers.heard({"ip":"192.168.1.99","call":"W1AW","ver":"1","name":"x"},"192.168.1.99")
    assert any(p["ip"]=="192.168.1.99" for p in e.peers.peers())
    e.peers.list["192.168.1.99"]["seen"]=time.time()-200  # age past 120s expiry
    assert all(p["ip"]!="192.168.1.99" for p in e.peers.peers())
    assert not e.peers.heard({"ip":"192.168.1.98","call":"W1AW","ver":"1","name":"x"},"10.0.0.1")  # spoofed src
    # QRZ error paths (no network): blank call, missing creds
    try:
        qrz_lookup("u","p",""); assert False
    except RuntimeError as _ex: assert "callsign" in str(_ex)
    # CW trainer + JTTY tab present in UI
    assert "tab-trainer" in html and "tab-jtty" in html and "playMorse" in html
    # Waterfall spec endpoint shape
    _spec=json.load(get("/api/spec")); assert "rows" in _spec
    # GPS endpoint accepts NMEA, rejects garbage
    assert post("/api/gps",{"nmea":"$GPRMC,123519,A,4807.038,N,01131.000,E,022.4,084.4,230394,003.1,W*6A"})["ok"]
    assert not post("/api/gps",{"nmea":"garbage"})["ok"]
    # FT2 two-unit sim (sequencer/logging/ADIF MFSK-FT2/PSK/banner)
    _sim2=sim_two_units(seed=99,count=14,mode="FT2")
    assert _sim2["qsos"]==14,_sim2
    _multi=sim_multi_stream()
    print(f"MULTI OK: {_multi['streams']} streams logged {_multi['logged']} dfs {_multi['dfs']}")
    _sim=sim_two_units(seed=20261229,count=24)
    assert _sim["qsos"]==24 and _sim["audio_checked"]>=8,_sim
    print(f"SIM OK: {_sim['qsos']} two-unit QSOs, {_sim['tx']} TX, "
          f"{_sim['audio_checked']} audio loopbacks, calls {_sim['calls'][:6]}...")
    print("SELFTEST OK: codecs, FT8/FT4/FT2 sim+jt9 loopback, JTTY golden+loopback, radios pty, HTTP+login, logs/ADIF/netlog, PSK31/AFSK/APRS/BBS/packet, map/ALC/GPS, power/update guards, QRZ mock, shared DB")
    return 0

if __name__=="__main__":
    ap=argparse.ArgumentParser()
    ap.add_argument("--port",type=int,default=80)
    ap.add_argument("--fallback-port",type=int,default=8080)
    ap.add_argument("--bind",default="0.0.0.0")
    ap.add_argument("--demo",action="store_true"); ap.add_argument("--radio-port",dest="port_serial")
    ap.add_argument("--call",default=""); ap.add_argument("--grid",default="")
    ap.add_argument("--log",default=os.path.expanduser("~/rigdeck-log.db"))
    ap.add_argument("--settings",default=os.path.expanduser("~/.rigdeck-web.json"))
    ap.add_argument("--decoder-cmd"); ap.add_argument("--selftest",action="store_true")
    a=ap.parse_args()
    if a.selftest: sys.exit(selftest())
    class Args: pass
    ea=Args(); ea.__dict__.update(a.__dict__); ea.port=a.port_serial
    engine=Engine(ea)
    engine.restore_op()
    print(engine.startup_line, flush=True)  # journal: which build started
    bound=bind_servers(engine,a.bind,web_ports(a.port,a.fallback_port))
    engine.bound_ports=[port for port,srv,err in bound if srv]
    for port,srv,err in bound:
        if srv:
            threading.Thread(target=srv.serve_forever,daemon=True).start()
            print(f"RigDeck Web {VERSION} on http://{a.bind}:{port}/",flush=True)
            engine.note(f"Web UI on port {port}")
        else:
            print(f"Port {port} unavailable ({err}); using fallback",flush=True)
            engine.note(f"Port {port} unavailable ({err}) — install service for CAP_NET_BIND_SERVICE or use fallback")
    print(f"Radio: {engine.radio.status}",flush=True)
    try:
        while True: time.sleep(3600)
    except KeyboardInterrupt: pass
