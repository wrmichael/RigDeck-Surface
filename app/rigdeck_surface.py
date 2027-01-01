#!/usr/bin/env python3
"""RigDeck Surface - touchscreen FT8 station / logger / control head for Linux.
Stdlib-only (tkinter, sqlite3, termios serial). Demo mode works with no radio.
Real FT8 decoding: if `jt9`/`wsjtx` decoder binary is present it can be wired via
--decoder-cmd; otherwise decodes are clearly labelled DEMO. Audio input plumbing
uses arecord (ALSA) when available for waterfall; else synthetic demo waterfall.
CAT: Kenwood-style (QMX/QMX+ compatible subset): FA, MD, TX/RX, IF polling.
"""
import argparse, datetime, glob, json, math, os, random, sqlite3, subprocess, sys, threading, time

BANDS = [("160m",1840000),("80m",3573000),("60m",5357000),("40m",7074000),
         ("30m",10136000),("20m",14074000),("17m",18100000),("15m",21074000),
         ("12m",24915000),("10m",28074000),("6m",50313000)]
MODES = ["FT8","FT4","FT-CW","CW","SSB","PSK31","APRS"]
DEMO_CALLS = ["W1AW","K3LR","N8IE","KB9BVN","W0EB","KG5ZID","DL7ABC","JA1XYZ","G4XYZ","PY2ABC"]

def utcnow(): return datetime.datetime.now(datetime.timezone.utc)

VERSION = "1.1.3"   # same number as rigdeck_web.py VERSION
def read_commit(paths=None):
    """Commit recorded by the web Update button (.rigdeck-commit beside the
    app, or ~/.rigdeck-commit); '' if never updated that way."""
    if paths is None:
        paths = (os.path.join(os.path.dirname(os.path.abspath(__file__)), ".rigdeck-commit"),
                 os.path.expanduser("~/.rigdeck-commit"))
    for p in paths:
        try:
            c = open(p).read().strip().split()
            if c: return c[0]
        except Exception: pass
    return ""
def startup_line(commit=None):
    """One line logged at GUI startup (journal + activity list) so a log
    bundle always says which build was running (Wayne, 2026-12-29)."""
    if commit is None: commit = read_commit()
    return (f"RigDeck Surface {VERSION} commit={commit or '(none)'} "
            f"started {utcnow().isoformat()}")

class Log:
    """SQLite QSO log shared by every HTTP/engine/GUI thread.

    One connection, check_same_thread=False, so EVERY access must hold
    self._lock: unlocked, concurrent statements on the shared connection
    reset each other's cursors -- COUNT(*) fetchone() returned None and
    /api/state crashed in bursts (Wayne log 2026-12-29, several clients
    polling while clear/archive ran). Use query()/query1()/write() for
    ad-hoc SQL; never touch self.db directly outside this class.
    """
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
        """Execute + commit under the lock; returns cursor lastrowid."""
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
            out.append(" ".join(x for x in [f("CALL",call),f("BAND",band),f("MODE",mode),
                f("FREQ",f"{freq/1e6:.6f}"),f("RST_SENT",rs),f("RST_RCVD",rr),f("GRIDSQUARE",grid),
                f("QSO_DATE",date),f("TIME_ON",ton),"<EOR>"] if x))
        return "\n".join(out)+"\n"

class CAT:
    """Kenwood-style CAT over USB serial using termios (no pyserial needed)."""
    def __init__(self, port=None, baud=38400, ptt_method="vox"):
        self.port, self.baud, self.fd, self.demo = port, baud, None, port is None
        self.ptt_method = ptt_method; self.last_ptt_action = ""
        self.freq, self.mode = 14074000, "FT8"
        if port: self.open()
    @staticmethod
    def find_ports(): return sorted(glob.glob("/dev/ttyACM*")+glob.glob("/dev/ttyUSB*"))
    def open(self):
        import termios
        self.fd = os.open(self.port, os.O_RDWR|os.O_NOCTTY|os.O_NONBLOCK)
        a = termios.tcgetattr(self.fd)
        speed = getattr(termios, f"B{self.baud}", termios.B38400)
        a[4]=a[5]=speed; a[2] |= termios.CLOCAL|termios.CREAD; a[2] &= ~termios.PARENB
        a[3]=0; a[0]=0; a[1]=0; termios.tcsetattr(self.fd, termios.TCSANOW, a)
        self.demo=False
    def cmd(self, c):
        """Send one command; read its answer up to ';' (it can arrive in pieces), at most 0.3 s."""
        if self.demo: return ""
        import threading
        if not hasattr(self, "_lk"): self._lk = threading.Lock()
        with self._lk:
            os.write(self.fd, (c+";").encode())
            out, t_end = "", time.time()+0.3
            while time.time() < t_end and not out.endswith(";"):
                try: out += os.read(self.fd, 256).decode(errors="ignore")
                except BlockingIOError: time.sleep(0.02)
            return out
    def set_freq(self, hz):
        self.freq=int(hz); self.cmd(f"FA{self.freq:011d}")
    def set_mode(self, m):
        # Digital audio modes = USB MD2 (MD6=FSK put TS-2000 in FSR, no power)
        self.mode=m; self.cmd("MD"+{"SSB":"2","CW":"3","FT8":"2","FT4":"2","PSK31":"2"}.get(m,"2"))
    def ptt(self, on):
        """VOX: no CAT TX;/RX;, no RTS/DTR -- audio trips SignaLink.
        Only explicit CAT PTT sends TX;. Returns/logs the action."""
        if self.ptt_method == "cat" and not self.demo:
            self.cmd("TX" if on else "RX")
            self.last_ptt_action = f"PTT {'ON' if on else 'OFF'} via CAT {'TX' if on else 'RX'};"
        elif self.ptt_method in ("rts","dtr") and not self.demo and self.fd is not None:
            import fcntl, struct
            bit = 0x004 if self.ptt_method=="rts" else 0x002
            try: fcntl.ioctl(self.fd, 0x5416 if on else 0x5417, struct.pack("I", bit))
            except Exception: pass
            self.last_ptt_action = f"PTT {'ON' if on else 'OFF'} via {self.ptt_method.upper()} line (no CAT TX;)"
        else:
            self.last_ptt_action = (f"PTT {'ON' if on else 'OFF'} via VOX audio only "
                                    f"(no CAT TX;, no RTS/DTR toggle)")
        print(self.last_ptt_action, flush=True)
        return self.last_ptt_action
    def poll(self):
        if self.demo: return self.freq
        r=self.cmd("FA")
        try:
            if r.startswith("FA"): self.freq=int(r[2:13])
        except ValueError: pass
        return self.freq

class Decoder:
    """Demo decode generator + hook for real decoder command producing lines."""
    def __init__(self, demo=True, decoder_cmd=None):
        self.demo, self.decoder_cmd, self.rng = demo, decoder_cmd, random.Random()
    def cycle(self, band="20m"):
        if self.decoder_cmd:
            try:
                out=subprocess.run(self.decoder_cmd, shell=True, capture_output=True, text=True, timeout=20).stdout
                return [l for l in out.splitlines() if l.strip()]
            except Exception as e: return [f"decoder error: {e}"]
        lines=[]
        for _ in range(self.rng.randint(3,7)):
            call=self.rng.choice(DEMO_CALLS); df=self.rng.randrange(300,2600,10)
            snr=self.rng.randint(-22,5)
            msg=f"CQ {call} {self.rng.choice(['EM78','EN61','FN42','IO91','PM95'])}" if self.rng.random()<.6 else f"AC9HP {call} {snr:+03d}"
            lines.append(f"{utcnow():%H%M%S} {snr:+3d}  0.1 {df:4d} ~  {msg}   [DEMO]")
        return lines

def waterfall_row(width=96, t=None, tx_df=1200):
    """Synthetic spectrum row (demo) - values 0..1. Real audio: see audio_row()."""
    t = time.time() if t is None else t; rng=random.Random(int(t*2))
    row=[rng.uniform(0.05,0.25) for _ in range(width)]
    for c in (700,1200,1750,2200):
        i=int(c/3000*width)
        for d in range(-2,3):
            if 0<=i+d<width: row[i+d]=min(1,row[i+d]+0.65*math.exp(-d*d/2)*(0.7+0.3*math.sin(t+c)))
    return row

def web_owns_audio():
    """True if RigDeck Web is running (owner file pid alive + fresh heartbeat).
    Web is single owner of audio capture AND CAT serial; GUI must not grab
    either (plughw busy / CAT no-answer at boot)."""
    try:
        pid,ts=open(os.environ.get("RIGDECK_AUDIO_OWNER","/tmp/rigdeck-audio-owner")).read().split()[:2]
        if time.time()-float(ts)>30: return False
        os.kill(int(pid),0); return True
    except Exception: return False

def audio_row(width=256, seconds=0.25, device=""):
    """Real audio via arecord; RigDeck waterfall scaling: 256 bins 0-3kHz,
    quartile noise floor, (2*dB+4)/70 intensity (35dB range, floor ~black)."""
    try:
        cmd=["arecord","-q","-f","S16_LE","-r","12000","-c","1","-d","1","-t","raw"]
        if device: cmd[1:1]=["-D",device]
        p=subprocess.run(cmd,
                         capture_output=True, timeout=3)
        import struct
        s=struct.unpack("<%dh"%(len(p.stdout)//2), p.stdout[:len(p.stdout)//2*2])
        if len(s)<1024: return None
        rms=math.sqrt(sum(v*v for v in s)/len(s))
        if rms<20: return [0.0]*width  # silence: flat black, no fake signals
        # Goertzel bins 0-3000 Hz (bin b = b*3000/width, RigDeck axis)
        powers=[]
        seg=s[-1024:]
        for b in range(width):
            f=b*(3000/width); w=2*math.pi*f/12000
            re=sum(x*(math.sin(math.pi*i/1024)**2)*math.cos(w*i) for i,x in enumerate(seg))
            im=sum(x*(math.sin(math.pi*i/1024)**2)*math.sin(w*i) for i,x in enumerate(seg))
            powers.append(re*re+im*im)
        floor=sorted(powers)[len(powers)>>2] or 1e-12  # quartile = noise floor
        return [round(max(0.0,min(1.0,(2*(10*math.log10(max(p,1e-12)/floor))+4)/70.0)),3)
                for p in powers]
    except Exception: return None

def selftest():
    import tempfile
    log=Log(os.path.join(tempfile.mkdtemp(),"t.db")); log.add("w8pig","20m","FT8",14074000,grid="EM78")
    assert log.count()==1 and "W8PIG" in log.adif() and "<EOR>" in log.adif()
    # Regression: shared connection across threads -- count() fetchone()
    # returned None and crashed /api/state when polls raced clear/add.
    _errs=[]
    def _hammer(fn):
        try:
            for _ in range(300): fn()
        except Exception as e: _errs.append(repr(e))
    _ths=[threading.Thread(target=_hammer,args=(f,)) for f in (
        lambda: log.count(),
        lambda: log.query1("SELECT COUNT(*) FROM qso WHERE call=?",("W8PIG",)),
        lambda: log.write("UPDATE qso SET comment=comment"),  # clear/archive-style write
        lambda: log.rows())]
    [t.start() for t in _ths]; [t.join() for t in _ths]
    assert not _errs, _errs
    assert log.count()==1
    cat=CAT(); cat.set_freq(7074000); assert cat.poll()==7074000
    assert "VOX audio only" in cat.ptt(True) and "no CAT TX;" in cat.ptt(False)
    d=Decoder(); assert d.cycle() and "DEMO" in d.cycle()[0]
    assert len(waterfall_row())==96
    assert web_owns_audio() in (True,False)
    os.environ["RIGDECK_AUDIO_OWNER"]=os.path.join(tempfile.mkdtemp(),"owner")
    assert not web_owns_audio()
    open(os.environ["RIGDECK_AUDIO_OWNER"],"w").write(f"{os.getpid()} {time.time():.0f}\n")
    assert web_owns_audio()
    # Startup version line: commit from .rigdeck-commit, '(none)' without one
    _cf=os.path.join(tempfile.mkdtemp(),".rigdeck-commit"); open(_cf,"w").write("abc1234def\n")
    assert read_commit([_cf])=="abc1234def" and read_commit([_cf+".missing"])==""
    assert startup_line("abc1234def").startswith(
        "RigDeck Surface "+VERSION+" commit=abc1234def started ")
    assert "commit=(none)" in startup_line("")
    print("SELFTEST OK: log+ADIF, demo CAT, demo decoder, waterfall, startup version")
    return 0

def gui(args):
    import tkinter as tk
    from tkinter import ttk, messagebox, filedialog
    _commit=read_commit(); _startup=startup_line(_commit)
    print(_startup, flush=True)  # journal: which build started
    root=tk.Tk(); root.title(f"RigDeck Surface {VERSION}" + (f" @{_commit[:7]}" if _commit else ""))
    root.configure(bg="#101820")
    if args.fullscreen: root.attributes("-fullscreen", True)
    else: root.geometry("1280x800")
    log=Log(args.log)
    # Shared settings with web UI (~/.rigdeck-web.json): same call/grid/radio/log.
    settings_path=os.path.expanduser("~/.rigdeck-web.json"); settings={}
    try: settings=json.load(open(settings_path))
    except Exception: pass
    if settings.get("call"): args.call=settings["call"]
    if str(settings.get("grid","")).upper()=="EM78": settings["grid"]="EM69"  # old wrong default; Wayne is EM69
    if settings.get("grid"): args.grid=settings["grid"]
    ports=CAT.find_ports()
    # Web owns CAT+audiocapture when running; GUI is display/log only then.
    web_owns=web_owns_audio()
    cat=CAT(None if web_owns else (args.port or (ports[0] if ports and not args.demo else None)), ptt_method=settings.get("ptt_method","vox"))
    dec=Decoder(demo=cat.demo, decoder_cmd=args.decoder_cmd)
    state={"band":"20m","tx":False,"auto":False,"df":1200}
    hdr=tk.Label(root,bg="#101820",fg="#ffd75e",font=("DejaVu Sans",19,"bold")); hdr.pack(fill="x",pady=6)
    wf=tk.Canvas(root,height=180,bg="#081018",highlightthickness=0); wf.pack(fill="x",padx=8)
    activity=tk.Listbox(root,bg="#0c141c",fg="#cfe8ff",font=("DejaVu Sans Mono",13),height=9)
    activity.pack(fill="both",expand=True,padx=8,pady=6)
    import threading
    shared={"row":None}
    def worker():
        # Audio capture, the spectrum and the radio's frequency off the screen's thread: done on it they froze the
        # touch screen for over a second at a time (the same lesson as RigDeck's own screen stalls).
        while True:
            try:
                if web_owns_audio():
                    # Release CAT if web started after GUI; never capture.
                    if cat.fd is not None:
                        try: os.close(cat.fd)
                        except Exception: pass
                        cat.fd=None; cat.demo=True
                    shared["row"]=None; time.sleep(1); continue
                r=audio_row()
                shared["row"]=r
                if not cat.demo: cat.poll()
            except Exception: pass
            if shared["row"] is None: time.sleep(0.5)
    threading.Thread(target=worker,daemon=True).start()
    def refresh_hdr():
        hdr.config(text=f"{cat.freq/1e6:.6f} MHz  {state['band']}  {cat.mode}   "
                        f"{utcnow():%H:%M:%S} UTC   {'DEMO (no radio)' if cat.demo else cat.port}   Log: {log.count()}"
                        f"   {VERSION}" + (f" @{_commit[:7]}" if _commit else ""))
        root.after(500,refresh_hdr)
    def draw_wf():
        wf.delete("all"); w=max(wf.winfo_width(),400); row=shared["row"] or waterfall_row()
        for i,v in enumerate(row):
            x=i*w/len(row); c=int(40+v*215); wf.create_rectangle(x,180-v*170,x+w/len(row),180,fill=f"#00{c:02x}ff",outline="")
        x=state["df"]/3000*w; wf.create_line(x,0,x,180,fill="red",width=2)
        root.after(500,draw_wf)
    def decode_cycle():
        for l in dec.cycle(state["band"]): activity.insert("end",l)
        activity.see("end")
        while activity.size()>200: activity.delete(0)
        root.after(15000 if not cat.demo else 6000, decode_cycle)
    def on_wf(e): state["df"]=int(e.x/max(wf.winfo_width(),1)*3000)
    wf.bind("<Button-1>",on_wf)
    def work_selected():
        sel=activity.curselection()
        if not sel: return
        parts=activity.get(sel[0]).split()
        call=next((p for p in parts if any(ch.isdigit() for ch in p) and len(p)>=4 and p.isalnum()),"W8PIG")
        log.add(call,state["band"],cat.mode,cat.freq,comment="RigDeck Surface")
        activity.insert("end",f"LOGGED {call} {state['band']} {cat.mode}")
    bar=tk.Frame(root,bg="#101820"); bar.pack(fill="x",padx=8,pady=4)
    def btn(text,cmd,color="#1d3a52"):
        b=tk.Button(bar,text=text,command=cmd,bg=color,fg="white",font=("DejaVu Sans",14,"bold"),height=2,padx=10)
        b.pack(side="left",padx=3); return b
    def toggle_tx():
        state["tx"]=not state["tx"]; cat.ptt(state["tx"]); txb.config(text="HALT TX" if state["tx"] else "Enable TX",
            bg="#a02020" if state["tx"] else "#1d3a52")
    txb=btn("Enable TX",toggle_tx)
    btn("CQ",lambda: activity.insert("end",f"CQ {args.call} {args.grid}  [TX df {state['df']} Hz{' DEMO' if cat.demo else ''}]"))
    btn("Work selected / Log",work_selected)
    btn("Clear",lambda: activity.delete(0,"end"))
    def export():
        p=filedialog.asksaveasfilename(defaultextension=".adi",initialfile="rigdeck.adi")
        if p: open(p,"w").write(log.adif()); messagebox.showinfo("ADIF",f"Wrote {log.count()} QSOs to {p}")
    btn("Export ADIF",export)
    def top(title):
        w=tk.Toplevel(root); w.title(title); w.configure(bg="#101820"); w.geometry("900x600"); return w
    def show_logbook():
        w=top("Logbook"); lb=tk.Listbox(w,bg="#0c141c",fg="#cfe8ff",font=("DejaVu Sans Mono",12))
        lb.pack(fill="both",expand=True)
        for r in log.rows()[-500:]: lb.insert("end",f"{r[0]} {r[1]} {r[2]} {r[3]/1e6:.6f} {r[7]} {r[8]}")
        tk.Label(w,text=f"Log: {log.count()}  (shared DB {args.log})",bg="#101820",fg="#ffd75e").pack()
    def show_map():
        w=top("Contacts map"); c=tk.Canvas(w,bg="#0a1a2a",height=500); c.pack(fill="both",expand=True)
        def draw():
            c.delete("all"); W,H=max(c.winfo_width(),400),max(c.winfo_height(),300)
            for lon in range(-180,181,30):
                x=(lon+180)/360*W; c.create_line(x,0,x,H,fill="#224455")
            for lat in range(-60,61,30):
                y=(90-lat)/180*H; c.create_line(0,y,W,y,fill="#224455")
            try:
                rows=log.query("SELECT call,grid FROM qso WHERE grid!='' ORDER BY id DESC LIMIT 500")
            except Exception: rows=[]
            for call,grid in rows:
                g=(grid+"00")[:4].upper()
                try:
                    lon=(ord(g[0])-65)*20-180+int(g[2])*2+1; lat=(ord(g[1])-65)*10-90+int(g[3])+0.5
                except Exception: continue
                x,y=(lon+180)/360*W,(90-lat)/180*H
                c.create_oval(x-4,y-4,x+4,y+4,fill="cyan"); c.create_text(x+6,y,text=call,anchor="w",fill="white")
        w.after(200,draw)
    def show_logs():
        w=top("Logs"); t=tk.Text(w,bg="#0c141c",fg="#cfe8ff",font=("DejaVu Sans Mono",11)); t.pack(fill="both",expand=True)
        txt=""
        for path in ("/boot/firmware/rigdeck-setup.log","/boot/rigdeck-setup.log"):
            if os.path.exists(path): txt+=f"== {path} ==\n"+open(path,errors="ignore").read()[-20000:]
        for unit in ("rigdeck-web","rigdeck-gui","rigdeck-firstboot","rigdeck-wifi-setup"):
            try:
                txt+=f"\n== journal {unit} ==\n"+subprocess.run(
                    ["journalctl","-u",unit,"-n","100","--no-pager"],capture_output=True,text=True,timeout=5).stdout
            except Exception as e: txt+=f"\n{unit}: {e}"
        txt+="\nSSH: ssh pi@rigdeck.local  SCP: scp pi@rigdeck.local:/home/pi/rigdeck-log.db ."
        t.insert("end",txt or "(no logs yet)")
    def show_logger():
        w=top("SSB / CW logger")
        fields={}
        for name in ("call","mhz","mode","rst_sent","rst_rcvd","grid","name"):
            tk.Label(w,text=name,bg="#101820",fg="#cfe8ff").pack()
            e=tk.Entry(w,font=("DejaVu Sans",14)); e.pack(fill="x",padx=8); fields[name]=e
        fields["mode"].insert(0,"SSB")
        def save():
            freq=int(float(fields["mhz"].get() or cat.freq/1e6)*1e6)
            log.add(fields["call"].get(),state["band"],fields["mode"].get() or "SSB",freq,
                    fields["rst_sent"].get() or "59",fields["rst_rcvd"].get() or "59",fields["grid"].get())
            activity.insert("end",f"LOGGED {fields['call'].get()}"); w.destroy()
        tk.Button(w,text="LOG",command=save,bg="#1d3a52",fg="white",font=("DejaVu Sans",14,"bold"),height=2).pack(fill="x",padx=8,pady=8)
    def show_settings():
        w=top("Settings (shared with web)"); fields={}
        for name in ("call","grid","operator","radio","qrz_user"):
            tk.Label(w,text=name,bg="#101820",fg="#cfe8ff").pack()
            e=tk.Entry(w,font=("DejaVu Sans",14)); e.insert(0,str(settings.get(name,""))); e.pack(fill="x",padx=8); fields[name]=e
        def save():
            # Merge onto fresh file: GUI's stale dict must not clobber web
            # settings set since GUI start (e.g. ptt_method=vox -> cat).
            fresh={}
            try: fresh=json.load(open(settings_path))
            except Exception: pass
            for k,e in fields.items(): fresh[k]=e.get()
            settings.update(fresh)
            tmp=f"{settings_path}.tmp{os.getpid()}"  # unique: shared .tmp corrupted concurrent web saves
            with open(tmp,"w") as f:
                json.dump(fresh,f,indent=1); f.flush(); os.fsync(f.fileno())
            os.replace(tmp,settings_path)
            args.call=settings.get("call",args.call); args.grid=settings.get("grid",args.grid); w.destroy()
        tk.Button(w,text="Save",command=save,bg="#1d3a52",fg="white",font=("DejaVu Sans",14,"bold"),height=2).pack(fill="x",padx=8,pady=8)
    btn("Logbook",show_logbook); btn("Map",show_map); btn("SSB/CW Log",show_logger)
    btn("Logs",show_logs); btn("Settings",show_settings)
    btn("Manual",lambda:state.update(auto="manual"))
    btn("Auto CQ",lambda:state.update(auto="autocq"))
    btn("Auto hunt",lambda:state.update(auto="autohunt"))
    btn("Tune",lambda:(cat.ptt(True),root.after(2000,lambda:cat.ptt(False))))
    btn("Update",lambda:messagebox.showinfo("Update","Use Update button in web UI http://rigdeck.local/"))
    btn("Quit",root.destroy,"#444444")
    bands=tk.Frame(root,bg="#101820"); bands.pack(fill="x",padx=8,pady=4)
    for name,hz in BANDS:
        tk.Button(bands,text=name,bg="#24384a",fg="white",font=("DejaVu Sans",13,"bold"),height=2,
            command=lambda n=name,h=hz:(state.update(band=n),cat.set_freq(h))).pack(side="left",expand=True,fill="x",padx=2)
    modes=tk.Frame(root,bg="#101820"); modes.pack(fill="x",padx=8,pady=4)
    for m in MODES:
        tk.Button(modes,text=m,bg="#24384a",fg="white",font=("DejaVu Sans",13,"bold"),height=2,
            command=lambda m=m:cat.set_mode(m)).pack(side="left",expand=True,fill="x",padx=2)
    if args.screenshot:
        root.after(2500,lambda:(subprocess.run(["import","-window","root",args.screenshot]),root.destroy()))
    refresh_hdr(); draw_wf(); decode_cycle()
    activity.insert("end",_startup)
    activity.insert("end","RigDeck Surface ready — DEMO mode" if cat.demo else f"Radio CAT on {cat.port}")
    root.mainloop()

if __name__=="__main__":
    ap=argparse.ArgumentParser(); ap.add_argument("--demo",action="store_true")
    ap.add_argument("--port"); ap.add_argument("--call",default="AC9HP"); ap.add_argument("--grid",default="EM69"); ap.add_argument("--log",default=os.path.expanduser("~/rigdeck-log.db"))
    ap.add_argument("--fullscreen",action="store_true"); ap.add_argument("--decoder-cmd")
    ap.add_argument("--screenshot"); ap.add_argument("--selftest",action="store_true")
    a=ap.parse_args()
    sys.exit(selftest() if a.selftest else gui(a))
