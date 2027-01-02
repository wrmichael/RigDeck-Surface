"""The RigDeck board's own web page on RigDeck Web (Pi / Surface).

board.html is a copy of the board firmware's main/web/index.html (RigDeck repo). This module answers it in the
board's format: /api/state?since=..., /api/spec?b=1 and POST /api/cmd with c=<command>, by reading and driving
the same Engine the classic page (/classic) uses. Commands the Pi does not have yet answer
{"ok": false, "err": "... not on the Pi version yet"}, which the page shows in its banner.
"""
import collections
import datetime
import json
import os
import re
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PAGE_FILE = os.path.join(HERE, "board.html")

# board mode name <-> Pi mode name (the board's "CW" button is FT-CW)
MODE_TO_PI = {"CW": "FT-CW"}
MODE_FROM_PI = {"FT-CW": "CW"}
# radio's own mode -> the board's CI-V mode number (radio.rmode)
RMODE = {"LSB": 0, "USB": 1, "AM": 2, "CW": 3, "RTTY": 4, "FM": 5, "CW-R": 7, "RTTY-R": 8}
LOG_PROTO = ["none", "tcp-adif", "udp-adif", "udp-wsjtx"]          # board logProto 0..3
OP = {"manual": 0, "autocq": 1, "autohunt": 2}

# board setting -> Pi setting (kind: str, int, proto)
CFG_MAP = {"call": ("call", str), "grid": ("grid", str), "rigName": ("rig_name", str), "op": ("operator", str),
           "mySig": ("my_sig", str), "mySigInfo": ("my_sig_info", str), "logHost": ("log_host", str),
           "logPort": ("log_port", int), "logProto": ("log_proto", "proto"), "qrzUser": ("qrz_user", str),
           "qrzPass": ("qrz_pass", str), "txLevel": ("tx_level", int), "codecVol": ("codec_volume", str), "watchdogMin": ("watchdog_min", int),
           "wlMaster": ("wl_master", str), "cwWpm": ("ftcw_wpm", int), "keyWpm": ("key_wpm", int),
           "aprsFreq": ("aprs_freq", int), "aprsComment": ("aprs_comment", str), "kissPort": ("kiss_port", int),
           "dxOn": ("dx_hours", int), "dxWin": ("dx_windows", str), "dxGrey": ("dx_grey", int),
           "dxGreyMin": ("dx_grey_min", int), "ftMultiN": ("multi_stream", int),
           "dnw": ("dnw", str), "prioOn": ("prio_on", int), "prio": ("prio", str), "dxKm": ("dx_km", int)}
SECRET = {"qrzPass"}

# What a board shows for settings the Pi does not use (kept in settings["board_cfg"] when changed).
DEFAULT_CFG = {
    "macro1": "CQ|CQ CQ DE {MYCALL} {MYCALL} K", "macro2": "His call|{CALL}", "macro3": "Report|{CALL} UR {RST} {RST} BK",
    "macro4": "TU 73|TU 73 DE {MYCALL} E E", "macro5": "My call|{MYCALL}", "macro6": "AGN?|AGN?", "msetOn": "1",
    "mset1": "General~CQ|CQ CQ DE {MYCALL} {MYCALL} K~His call|{CALL}~Report|{CALL} UR {RST} {RST} BK~TU 73|TU 73 DE {MYCALL} E E~My call|{MYCALL}~AGN?|AGN?",
"opMode": "0", "cqParity": "0",
    "useRR73": "1", "maxRetries": "5", "consoleLog": "1", "betaNotice": "0", "confirmQso": "0", "uiTheme": "0",
    "uiMeter": "0", "radioType": "0", "pttMethod": "0", "asetOn": "1", "loginOn": "0", "talkOn": "0",
}


def load_page():
    try:
        with open(PAGE_FILE, encoding="utf-8") as f:
            html = f.read()
    except OSError:
        return None
    # the classic page owns /api/spec's own format; the board page asks for its own
    return html.replace('fetch("/api/spec"', 'fetch("/api/spec?b=1"')



# The page pops up "msg" as a banner. The engine's activity list is mostly the technical trail (aplay, PTT ON/OFF,
# jt9 timings, TX waiting ...): Wayne, 2027-01-01: "a lot of extra messages pop up on operating screen". Only the
# newest line meant for the operator is shown; the rest stays in Logs / Diagnostics.
_TECH = re.compile(r"^(TX (sent|waiting|start)\b|TX [A-Z0-9/<>.]+ [A-Z0-9/<>.]+( |$)|PTT |jt9 |CAT |Band/freq from CAT|"
                   r"aplay|arecord|PSK Reporter|Spot|spot|[Dd]ecod|NTP|DT |Clock|clock|audio |Audio |RX slot|slot |"
                   r"peers|Peer|worked|Worked|QRZ lookup|lookup|GPS|gps|"
                   r"TX queued|Auto hunt:|Auto CQ:|QSO timeout|Answering|Calling|\S+ busy with|"
                   r"TX TUNE|Tune started|Multi cmd|Queued TX)")
def operator_note(activity):
    for line in reversed(list(activity)[-40:]):
        line = str(line)
        if line and not _TECH.match(line):
            return line
    return ""


# Is there a newer Pi version on GitHub? (Wayne, 2027-01-02: "make it check for updates".) At start and every 6 hours
# it reads VERSION = "..." from the start of app/rigdeck_web.py on main (a ranged request: the file is large). The
# page shows the "Update available" box from state "piRel"; Install posts /api/update.
_PI_REL = {"v": "", "at": 0.0, "busy": False}
def _vtuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", v or "")[:3])
def _pi_rel_fetch():
    try:
        import urllib.request
        req = urllib.request.Request("https://raw.githubusercontent.com/wrmichael/RigDeck-Surface/main/app/rigdeck_web.py",
                                     headers={"User-Agent": "RigDeck-Web", "Range": "bytes=0-16383"})
        head = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", "replace")
        m = re.search(r'^VERSION\s*=\s*"([0-9.]+)"', head, re.M)
        if m:
            _PI_REL["v"] = m.group(1)
    except Exception:
        pass
    finally:
        _PI_REL["at"] = time.time()
        _PI_REL["busy"] = False
def pi_release(mine):
    """The newer Pi version to offer, or "" (none, or not checked yet)."""
    if not _PI_REL["busy"] and time.time() - _PI_REL["at"] > (6 * 3600 if _PI_REL["v"] else 1800):
        _PI_REL["busy"] = True
        threading.Thread(target=_pi_rel_fetch, daemon=True).start()
    v = _PI_REL["v"]
    return v if v and _vtuple(v) > _vtuple(mine) else ""

class Board:
    def __init__(self, engine):
        self.e = engine
        # the module the Engine came from (__main__ when rigdeck_web.py runs as a program): never import it again
        self.W = sys.modules[type(engine).__module__]
        self.lock = threading.Lock()
        self.dec = collections.deque(maxlen=400)       # {"id","t","p","snr","dt","f","m","line"}
        self.dec_id = 0
        self.msg = ""
        self.spec_seq = 0
        self._spec_key = None
        self.page = load_page()
        self.psk_buf, self.psk_base, self._psk_last = "", 0, ""   # PSK31 text with a running position (board: psk.seq)
        self.jt_buf, self.jt_base, self._jt_seen = "", 0, 0       # JTTY lines, the same way (board: jtty.seq)
        self.aprs_seen = {}                                       # call -> [first ms, last ms, count, info]
        self.aprs_msgs = []                                       # messages sent from this page: {n,t,f,to,x,out,ack,tries}
        self.aprs_n = 0
        orig = engine.add_decodes

        def add_decodes(lines, slot_time=None):
            orig(lines, slot_time)
            try:
                self._take(lines, slot_time)
            except Exception as ex:                    # the page must never break decoding
                engine.note(f"board page: decode not listed: {ex!r}")
        engine.add_decodes = add_decodes

    # ------------------------------------------------------------------ decodes
    def _slot_len(self):
        return 7500 if self.e.radio.mode == "FT4" else 15000

    def _take(self, lines, slot_time):
        now = time.time()
        L = self._slot_len()
        try:                                           # jt9 prints 000000: the Engine stamps the slot time, so do we
            lines = self.W.stamp_decode_lines(lines, slot_time)
        except Exception:
            pass
        for ln in lines:
            s = str(ln)
            if "[DEMO]" in s and not getattr(self.e.radio, "demo", False):
                continue
            m = re.match(r"\s*(\d{4,6})\s+(-?\d+)\s+(-?[\d.]+)\s+(\d+)\s+\S\s+(.*)$", s)
            if not m:
                continue
            hms, snr, dt, f, text = m.groups()
            text = re.sub(r"\s+(a\d|\?)\s*$", "", text)     # jt9's a-priori / low-confidence marks
            hms = hms.ljust(6, "0")
            d = datetime.datetime.now(datetime.timezone.utc)
            t = d.replace(hour=int(hms[:2]), minute=int(hms[2:4]), second=int(hms[4:6]), microsecond=0)
            if t.timestamp() > now + 60:
                t -= datetime.timedelta(days=1)
            ms = int(t.timestamp() * 1000)
            if hms == "000000" and slot_time is None:  # no time at all: the slot that just ended
                ms = (int(now * 1000) // L - 1) * L
            with self.lock:
                self.dec_id += 1
                self.dec.append({"id": self.dec_id, "t": ms, "p": (ms // L) & 1, "snr": int(snr), "dt": float(dt),
                                 "f": int(f), "m": text.strip(), "line": s})

    # ------------------------------------------------------------------ settings
    def cfg(self):
        e = self.e
        st = e.settings
        out = dict(DEFAULT_CFG)
        out.update({k: str(v) for k, v in (st.get("board_cfg") or {}).items()})
        for bk, (pk, kind) in CFG_MAP.items():
            if bk in SECRET:
                continue
            v = st.get(pk, "")
            if kind == "proto":
                v = LOG_PROTO.index(v) if v in LOG_PROTO else 2
            out[bk] = "" if v is None else str(v)
        out["qrzPassSet"] = bool(st.get("qrz_pass"))
        out["txFreq"] = str(e.df)
        out["opMode"] = str(OP.get(e.auto, 0))
        out["wlRole"] = {"off": "0", "master": "1", "copy": "2"}.get(str(st.get("wl_role", "")), "0")
        return out

    def set(self, form, pi_cmd):
        e = self.e
        pi, extra = {}, dict(e.settings.get("board_cfg") or {})
        for k, v in form.items():
            if k in ("c", "msetFor"):
                continue
            if k in CFG_MAP:
                pk, kind = CFG_MAP[k]
                if k in SECRET and not v:
                    continue
                if kind == "proto":
                    try:
                        v = LOG_PROTO[int(v)]
                    except (ValueError, IndexError):
                        continue
                elif kind is int:
                    try:
                        v = int(float(v)) if v != "" else 0
                    except ValueError:
                        return {"ok": False, "err": f"{k}: not a number"}
                pi[pk] = v
            elif k == "wlRole":
                pi["wl_role"] = {"0": "off", "1": "master", "2": "copy"}.get(v, "off")
            elif k == "txFreq":
                pi_cmd("/api/cmd", {"action": "df", "df": int(float(v or 0))})
            elif k == "opMode":
                pass
            else:
                extra[k] = v
        e.settings["board_cfg"] = extra
        if pi:
            pi_cmd("/api/settings", pi)
        else:
            try:
                e.save_settings()
            except Exception:
                pass
        return {"ok": True}

    # ------------------------------------------------------------------ state
    def _qso(self):
        e = self.e
        q = e.qso or {}
        me = (e.settings.get("call") or "").upper()
        grid = (e.settings.get("grid") or "")[:4]
        dx = (q.get("call") or "").upper()
        rs = q.get("rst_s") or ""
        m = ["", "", "", "", "", f"CQ {me} {grid}".strip(), ""]
        if dx:
            r = rs if str(rs).startswith(("+", "-")) else ("+" + str(rs) if str(rs).isdigit() else str(rs))
            m[:5] = [f"{dx} {me} {grid}", f"{dx} {me} {r}", f"{dx} {me} R{r}", f"{dx} {me} RR73", f"{dx} {me} 73"]
        nxt = q.get("msg") or ""
        n = m.index(nxt) + 1 if nxt and nxt in m else (6 if e.auto == "autocq" and not dx else 0)

        def num(v):
            try:
                return int(str(v).replace("+", ""))
            except ValueError:
                return -99
        return ({"dx": dx, "grid": q.get("grid") or "", "rs": num(rs) if dx else -99,
                 "rr": num(q.get("rst_r")) if dx and q.get("got_report") else -99,
                 "try": int(q.get("repeats") or 0), "m": m}, n, nxt)

    def _psk_take(self):
        """The Pi keeps the last 2000 PSK31 characters; turn that into new text with a running position."""
        cur = self.e.psk_rx or ""
        if cur == self._psk_last:
            return
        old = self._psk_last
        tail = old[-120:]
        i = cur.rfind(tail) if tail else -1
        new = cur[i + len(tail):] if tail and i >= 0 else cur
        self._psk_last = cur
        self.psk_buf += new
        if len(self.psk_buf) > 4000:
            cut = len(self.psk_buf) - 4000
            self.psk_buf, self.psk_base = self.psk_buf[cut:], self.psk_base + cut

    def _psk_state(self, query):
        self._psk_take()
        seq = self.psk_base + len(self.psk_buf)
        try:
            since = int((query.get("psk") or ["0"])[0])
        except ValueError:
            since = 0
        since = max(self.psk_base, min(since, seq))
        return {"seq": seq, "f": int(self.e.df), "afc": int(self.e.df), "q": 0,
                "text": self.psk_buf[since - self.psk_base:] if since < seq else ""}

    def _jtty_state(self, query):
        e = self.e
        lst = e.jtty_rx
        if len(lst) < self._jt_seen:
            self._jt_seen = 0
        heard = 0
        for line in lst[self._jt_seen:]:          # "HH:MM:SS 1502Hz TEXT" or "HH:MM:SS TX TEXT"
            m = re.match(r"\d\d:\d\d:\d\d (?:(\d+)Hz |(TX) )?(.*)$", line)
            if m and m.group(1):
                heard = int(m.group(1))
            self.jt_buf += ("[TX] " + m.group(3) if m and m.group(2) else m.group(3) if m else line) + "\n"
        self._jt_seen = len(lst)
        if heard:
            self._jt_heard = heard
        if len(self.jt_buf) > 4000:
            cut = len(self.jt_buf) - 4000
            self.jt_buf, self.jt_base = self.jt_buf[cut:], self.jt_base + cut
        seq = self.jt_base + len(self.jt_buf)
        try:
            since = int((query.get("jt") or ["0"])[0])
        except ValueError:
            since = 0
        since = max(self.jt_base, min(since, seq))
        return {"seq": seq, "f": int(e.df), "heard": getattr(self, "_jt_heard", 0), "q": 0,
                "text": self.jt_buf[since - self.jt_base:] if since < seq else ""}

    def _aprs_state(self):
        e, W = self.e, self.W
        now = int(time.time() * 1000)
        try:
            mlat, mlon = W.grid_to_latlon(e.settings.get("grid") or "EM69")
        except Exception:
            mlat = mlon = None
        st = []
        for call, x in list(e.aprs_stations.items()):
            info = x.get("info", "")
            seen = self.aprs_seen.get(call)
            if not seen:
                seen = self.aprs_seen[call] = [now, now, 1, info]
            elif seen[3] != info:
                seen[1], seen[2], seen[3] = now, seen[2] + 1, info
            d = {"c": call, "t": seen[1], "n": seen[2], "sym": "/-", "cm": info, "p": ""}
            try:
                pos = W.aprs_parse_position(info) or {}
                if pos.get("lat") is not None:
                    d["lat"], d["lon"] = pos["lat"], pos["lon"]
                    d["sym"] = pos.get("sym") or "/-"
                    if mlat is not None:
                        import math
                        la1, lo1, la2, lo2 = map(math.radians, (mlat, mlon, pos["lat"], pos["lon"]))
                        h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
                        d["km"] = round(6371 * 2 * math.asin(min(1, math.sqrt(h))), 1)
                        y = math.sin(lo2 - lo1) * math.cos(la2)
                        xx = math.cos(la1) * math.sin(la2) - math.sin(la1) * math.cos(la2) * math.cos(lo2 - lo1)
                        d["brg"] = int((math.degrees(math.atan2(y, xx)) + 360) % 360)
            except Exception:
                pass
            st.append(d)
        st.sort(key=lambda d: -d["t"])
        raw = []
        for fr in e.packet_log[-50:]:
            if isinstance(fr, dict):
                raw.append([now, "%s>%s:%s" % (fr.get("src", ""), fr.get("dst", ""), fr.get("info", ""))])
        return {"me": e.settings.get("call", ""), "src": "grid " + (e.settings.get("grid") or ""), "next": -1,
                "dcd": False, "queued": 0, "freq": int(e.settings.get("aprs_freq", 144390000) or 0), "st": st[:60],
                "msgs": self.aprs_msgs[-100:], "raw": raw, "mbIn": 0,
                "mbOut": len(self.aprs_msgs)}

    def _send_aprs(self, info, path=("WIDE1-1", "WIDE2-1"), why="APRS"):
        e, W = self.e, self.W
        frame = W.ax25_frame(e.settings["call"], "APRDCK", info, path)
        threading.Thread(target=lambda: e.tx_audio(W.afsk1200_wav(frame), "AFSK1200/" + why), daemon=True).start()
        return frame

    def state(self, query):
        e, r = self.e, self.e.radio
        try:
            since = int((query.get("since") or ["0"])[0])
        except ValueError:
            since = 0
        L = self._slot_len()
        now = int(time.time() * 1000)
        qso, msgn, nxt = self._qso()
        last = e.last_tx or ""
        mt = re.match(r"TX (.*?) ptt=", last)
        last = mt.group(1) if mt else last[:40]
        hw = (getattr(r, "hw_mode_name", "") or "").upper()
        ts = {}
        try:
            ts = self.W.time_sync_status()
        except Exception:
            pass
        with self.lock:
            dec = [{k: v for k, v in d.items() if k != "line"} for d in self.dec if d["id"] > since]
            dec_id = self.dec_id
        wl = {}
        try:
            w = e.worked_list.status()
            wl = {"role": {"off": 0, "master": 1, "copy": 2}.get(w.get("role"), 0), "on": w.get("role") != "off",
                  "call": e.settings.get("call", ""), "n": w.get("n", 0), "seq": w.get("seq", 0), "queued": 0,
                  "ago": int(time.time() - (w.get("last_sync_at") or time.time())), "claims": 0,
                  "err": w.get("last_error", "")}
        except Exception:
            pass
        n_cur = n_all = -1
        try:
            n_cur = e.log.query1("SELECT COUNT(*) FROM qso WHERE COALESCE(archived,0)=0")[0]
            n_all = e.log.count()
        except Exception:
            pass
        wdl = None
        try:
            wdl = e.state_watchdog_left() if hasattr(e, "state_watchdog_left") else None
        except Exception:
            pass
        if wdl is None and e.tx_enabled:
            try:
                wdl = max(0, int(float(e.settings.get("watchdog_min", 6)) * 60 - (time.time() - e.last_present)))
            except Exception:
                wdl = None
        tx_on = bool(r.tx)
        out = {
            "pi": True,   # the page hides the board firmware updates and offers the Pi's own
            "piRel": pi_release(getattr(self.W, "VERSION", "")), "piVer": getattr(self.W, "VERSION", ""),
            "utc": now, "clk": {"ok": bool(ts.get("synced", True)), "src": "ntp" if ts.get("ntp") else "pi", "age": 1},
            "mode": MODE_FROM_PI.get(r.mode, r.mode), "op": OP.get(e.auto, 0), "mset": 1,
            "radio": {"ser": not getattr(r, "demo", False), "aud": bool(getattr(e, "audio_in", True)),
                      "civ": not getattr(r, "demo", False), "model": r.name, "fw": "", "freq": int(r.freq),
                      "band": e.band, "rmode": RMODE.get(hw.replace("-D", "").replace("DATA", "").strip(), 1),
                      "data": 1 if ("DATA" in hw or hw.endswith("-D")) else 0, "ptt": tx_on, "s": 0, "po": 0, "swr": 0,
                      "alc": 0, "alcFull": 120, "ng": 0, "proto": 0, "wpm": -1, "bk": 0, "cwp": 1},
            "slot": {"len": L, "t": now % L, "par": (now // L) & 1},
            "tx": {"en": bool(e.tx_enabled), "wait": bool(e.tx_enabled and nxt and not tx_on), "on": tx_on,
                   "msg": msgn, "par": int((e.qso or {}).get("tx_parity") or 0), "text": nxt if tx_on else "",
                   "last": last, "freq": int(e.df), "lvl": int(e.settings.get("tx_level", 50) or 0), "txLvl": 0,
                   "tune": False, "wd": False, "rf": False, "wdLeft": -1 if wdl is None else int(wdl),
                   "wdMin": int(float(e.settings.get("watchdog_min", 0) or 0))},
            "qso": qso, "lvl": -30, "dec": dec, "decId": dec_id, "decMs": 0,
            "psk": self._psk_state(query),
            "cwdec": {"seq": 0, "clr": 0, "f": 700, "afc": 700, "wpm": 0, "q": 0, "key": False, "text": ""},
            "wl": wl,
            "log": {"n": n_cur, "all": n_all, "behind": False, "ok": 0, "fail": 0,
                    "unsent": e.unsent_count() if hasattr(e, "unsent_count") else 0, "last": []},
            "msg": self.msg or operator_note(e.activity),
            "net": "Pi / Surface: " + " ".join(str(p) for p in (e.peers.me().get("ip"),) if p),
            "ver": self.W.version_text(e.version_commit or ""),
            "site": "", "k0dog": False, "conlog": False, "betan": False,
        }
        if r.mode in ("APRS", "PKT"):
            out["aprs"] = self._aprs_state()
        if r.mode == "JTTY":
            out["jtty"] = self._jtty_state(query)
        if (query.get("cfg") or ["0"])[0] == "1":
            out["cfg"] = self.cfg()
        return out

    # ------------------------------------------------------------------ waterfall
    def spec(self):
        e = self.e
        key = e.spec_at
        if key != self._spec_key:
            self._spec_key = key
            self.spec_seq += 1
        row = list(e.spec_row or [])
        # the Pi's rows are 0..1 (already levelled); the board's are dB-like bytes it levels itself
        d = "".join("%02x" % max(0, min(255, int(60 + v * 90))) for v in row)
        return json.dumps({"seq": self.spec_seq, "hz": 3000 / max(1, len(row)), "d": d}).encode()

    # ------------------------------------------------------------------ commands
    def cmd(self, form, pi_cmd):
        """form: {name: value} from the board page's POST; pi_cmd(path, body) runs a classic-page command."""
        e = self.e
        c = form.get("c", "")
        g = form.get

        def hz():
            return int(float(g("hz") or 0))
        if c in ("ping", "time", "free"):
            return {"ok": True}
        if c == "mode":
            m = MODE_TO_PI.get(g("m"), g("m"))
            pi_cmd("/api/cmd", {"action": "mode", "mode": m})
        elif c == "band":
            pi_cmd("/api/cmd", {"action": "band", "band": self.W.band_for_freq(hz())})
        elif c in ("freq", "qsy"):
            pi_cmd("/api/cmd", {"action": "freq", "mhz": hz() / 1e6})
        elif c == "txen":
            pi_cmd("/api/cmd", {"action": "tx", "on": g("v") == "1"})
        elif c == "txfreq":
            pi_cmd("/api/cmd", {"action": "df", "df": hz()})
        elif c == "op":
            pi_cmd("/api/cmd", {"action": "auto", "auto": {"1": "autocq", "2": "autohunt"}.get(g("v"), "manual")})
        elif c == "cq":
            pi_cmd("/api/cmd", {"action": "cq"})
        elif c == "call":
            try:
                want = int(g("id") or 0)
            except ValueError:
                want = 0
            with self.lock:
                d = next((x for x in self.dec if x["id"] == want), None)
            if not d:
                return {"ok": False, "err": "That decode is no longer in the list"}
            pi_cmd("/api/cmd", {"action": "work", "line": d["line"]})
        elif c == "dx":
            if not g("call"):
                return {"ok": False, "err": "Enter a call"}
            pi_cmd("/api/cmd", {"action": "work", "call": g("call").upper(), "grid": g("grid") or ""})
        elif c in ("halt", "cwstop"):
            pi_cmd("/api/cmd", {"action": "tx", "on": False})
        elif c == "tune":
            if g("v") == "1":
                pi_cmd("/api/cmd", {"action": "tune"})
        elif c == "clear":
            pi_cmd("/api/cmd", {"action": "clear"})
            with self.lock:
                self.dec.clear()
        elif c in ("aprsbeacon", "aprsmsg") and not e.tx_enabled:
            return {"ok": False, "err": "Press Enable TX first"}
        elif c == "psktx":
            t = (g("text") or "").rstrip("\n")
            if not t.strip():
                return {"ok": False, "err": "Nothing to send"}
            threading.Thread(target=lambda: pi_cmd("/api/psk_send", {"text": t}), daemon=True).start()
        elif c == "jttytx":
            if e.radio.mode != "JTTY":
                return {"ok": False, "err": "Switch to JTTY first"}
            t = self.W.jtty_normalize(g("text") or "")
            if not t:
                return {"ok": False, "err": "Nothing to send"}
            threading.Thread(target=lambda: pi_cmd("/api/jtty_send", {"text": t}), daemon=True).start()
        elif c == "jttyfreq":
            pi_cmd("/api/cmd", {"action": "df", "df": hz()})
        elif c == "jttyclr":
            pass
        elif c == "pskfreq":
            pi_cmd("/api/cmd", {"action": "df", "df": hz()})
        elif c == "aprsbeacon":
            threading.Thread(target=lambda: pi_cmd("/api/aprs_beacon", {}), daemon=True).start()
            self.msg = "APRS beacon sent"
        elif c == "aprsmsg" and e.radio.mode not in ("APRS", "PKT"):
            return {"ok": False, "err": "Switch the mode to APRS first"}
        elif c == "aprsmsg":
            to, text = (g("to") or "").strip().upper(), (g("text") or "").strip()
            if not to or not text:
                return {"ok": False, "err": "Give a call and a message"}
            if len(text) > 67:
                return {"ok": False, "err": "Up to 67 characters"}
            self.aprs_n += 1
            self._send_aprs(":%-9s:%s{%d" % (to, text, self.aprs_n), ("WIDE1-1",), "APRS message")
            self.aprs_msgs.append({"n": self.aprs_n, "t": int(time.time() * 1000), "f": e.settings.get("call", ""),
                                   "to": to, "x": text, "out": True, "ack": False, "tries": 1})
        elif c == "aprsclear":
            e.aprs_stations.clear()
            self.aprs_seen.clear()
        elif c == "aprsdel":
            n = int(g("n") or 0)
            self.aprs_msgs = [m for m in self.aprs_msgs if m["n"] != n]
        elif c == "pktview":
            return self.pktview(form)
        elif c == "bbslist":
            return {"ok": True, "msgs": [{"n": m["id"], "to": m.get("to", ""), "from": m.get("from", ""),
                                          "date": m.get("utc", ""), "subj": m.get("subject", ""), "read": True}
                                         for m in reversed(e.bbs.msgs)]}
        elif c == "bbsread":
            m = next((x for x in e.bbs.msgs if str(x["id"]) == str(g("n"))), None)
            if not m:
                return {"ok": False, "err": "No such message"}
            return {"ok": True, "body": "From %s to %s, %s\nSubject: %s\n\n%s" % (
                m.get("from", ""), m.get("to", ""), m.get("utc", ""), m.get("subject", ""), m.get("body", ""))}
        elif c == "bbspost":
            if not (g("to") or "").strip():
                return {"ok": False, "err": "Give a call (or ALL)"}
            e.bbs.post(e.settings.get("call", ""), g("to").strip(), g("subj") or "", g("body") or "")
        elif c == "bbskill":
            e.bbs.msgs = [x for x in e.bbs.msgs if str(x["id"]) != str(g("n"))]
            e.bbs.save()
        elif c == "set":
            return self.set(form, pi_cmd)
        elif c == "logread":
            return self.logread(form)
        elif c == "logtrash":
            return {"ok": True, "items": [], "total": 0, "keep": False}
        elif c == "logqso":
            call = (g("call") or "").upper().strip()
            if not call:
                return {"ok": False, "err": "Enter a call"}
            body = {"call": call, "mode": (g("mode") or "AUTO").replace("AUTO", e.radio.mode),
                    "rst_sent": g("rs") or "", "rst_rcvd": g("rr") or "", "grid": g("grid") or "",
                    "name": g("name") or "", "comment": g("comment") or ""}
            if g("freq"):
                body["mhz"] = float(g("freq")) / (1e6 if float(g("freq")) > 1e5 else 1)
            j = pi_cmd("/api/log_manual", body)
            return {"ok": True, "dupe": bool(j.get("dupe")) if isinstance(j, dict) else False}
        elif c == "logdel":
            try:
                pi_cmd("/api/log_delete", {"id": int(g("i"))})
            except (TypeError, ValueError):
                return {"ok": False, "err": "No such contact"}
        elif c == "clearlog":
            if g("confirm") != "yes":
                return {"ok": False, "err": "Not confirmed"}
            pi_cmd("/api/log_clear_current", {})
        elif c == "logsync":
            if not hasattr(e, "send_unsent"):
                return {"ok": False, "err": "Send unsent is not on this Pi version yet"}
            if not e.unsent_count():
                self.msg = "Nothing unsent: the logger has every contact"
                return {"ok": True}
            def run():
                r = e.send_unsent()
                self.msg = ("Send unsent: %d sent" % r["sent"]) + (", the logger did not answer, %d left" % r["left"]
                                                                    if r["left"] else "")
            threading.Thread(target=run, daemon=True).start()
            self.msg = "Sending %d unsent contact(s)..." % e.unsent_count()
        elif c == "logtest":
            j = pi_cmd("/api/netlog_test", {})
            self.msg = (j or {}).get("result", "") if isinstance(j, dict) else ""
        elif c == "reboot":
            return {"ok": False, "err": "Restart the Pi from its own screen or the classic page (/classic)"}
        else:
            return {"ok": False, "err": f"\"{c}\" is not on the Pi version yet (the classic page is at /classic)"}
        return {"ok": True}

    def pktview(self, form):
        e = self.e
        try:
            mon_from = int(form.get("mon") or 0)
        except ValueError:
            mon_from = 0
        log = e.packet_log
        base = getattr(self, "_pk_base", 0)
        if len(log) > 500:                        # keep the Pi's list short; count what was dropped
            drop = len(log) - 500
            del log[:drop]
            base += drop
        self._pk_base = base
        mon = []
        for i, fr in enumerate(log):
            n = base + i + 1
            if n > mon_from and isinstance(fr, dict):
                mon.append([n, "%s>%s: %s" % (fr.get("src", ""), fr.get("dst", ""), fr.get("info", ""))])
        conn = e.conn or {}
        st = str(conn.get("state") or "disconnected")
        return {"ok": True, "state": "disconnected" if st.startswith("disc") else st.split(" ")[0],
                "peer": conn.get("peer", ""), "via": "", "wait": 0, "dcd": False,
                "aprsMode": e.radio.mode in ("APRS", "PKT"), "me": e.settings.get("call", ""),
                "txen": bool(e.tx_enabled), "accept": False, "freq": int(e.radio.freq),
                "pktFreq": int(e.settings.get("aprs_freq", 144390000) or 0),
                "aprsFreq": int(e.settings.get("aprs_freq", 144390000) or 0),
                "kiss": {"port": int(e.settings.get("kiss_port") or 0), "clients": 0}, "term": [], "mon": mon[-200:],
                "bbs": {"on": True, "call": e.settings.get("call", ""), "count": len(e.bbs.msgs), "users": [],
                        "note": "", "telnet": 0, "logins": []}}

    def logread(self, form):
        e = self.e
        try:
            frm = max(0, int(form.get("from") or 0))
            n = max(1, min(200, int(form.get("n") or 25)))
        except ValueError:
            frm, n = 0, 25
        where, args = [], []
        if form.get("file", "cur") != "all":
            where.append("COALESCE(archived,0)=0")
        q = (form.get("q") or "").strip().upper()
        if q:
            where.append("UPPER(call) LIKE ?")
            args.append("%" + q + "%")
        w = (" WHERE " + " AND ".join(where)) if where else ""
        total = e.log.query1("SELECT COUNT(*) FROM qso" + w, tuple(args))[0]
        rows = e.log.query("SELECT id,call,band,mode,freq_hz,rst_sent,rst_rcvd,grid,qso_date,time_on,comment,"
                           "COALESCE(name,'') FROM qso" + w + " ORDER BY id DESC LIMIT ? OFFSET ?",
                           tuple(args) + (n, frm))
        items = []
        for rid, call, band, mode, fhz, rs, rr, grid, date, ton, com, name in rows:
            f = {"CALL": call or "", "QSO_DATE": date or "", "TIME_ON": ton or "", "BAND": band or "",
                 "MODE": mode or "", "RST_SENT": rs or "", "RST_RCVD": rr or "", "GRIDSQUARE": grid or "",
                 "NAME": name or "", "COMMENT": com or ""}
            if fhz:
                f["FREQ"] = "%.6f" % (fhz / 1e6)
            items.append({"i": rid, "f": f})
        return {"ok": True, "total": total, "items": items}
