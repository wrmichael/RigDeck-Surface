# RigDeck-Surface: notes for Claude

Owner: Wayne Michael, AC9HP. Pi / Surface version of RigDeck (Python, `app/rigdeck_web.py` web server,
`app/rigdeck_surface.py` tkinter GUI). Commit as Wayne:
`git -c user.name="Wayne Michael" -c user.email="wrmichael@users.noreply.github.com" commit`. Pull before you
start; more than one Claude session works on this repo.

## Version (Wayne, 2026-12-31: "pick one way to do version and make it so")
- One number, `VERSION` in `app/rigdeck_web.py` (and the same in `app/rigdeck_surface.py`), MAJOR.MINOR.PATCH,
  started at 1.1.0. **Raise PATCH with every change pushed** (MINOR for a big feature), in the same commit, and
  put the number in the commit message.
- Shown everywhere through `version_text(commit)`: `Pi 1.1.0 (02ab59c)`, the short commit the Update button
  installed (/api/health, the multi page, peers, the board page, /api/state, the classic header). PSK Reporter
  gets `RigDeck Pi 1.1.0` without the commit.

## Board page (2026-12-31, commit 6ea236f, PC session)
- Wayne chose "Same page": `/` now serves the RigDeck board firmware's own web page, `app/board.html` (a copy of
  the RigDeck repo's `main/web/index.html`). The earlier page is at `/classic`; `"web_page": "classic"` in
  `~/.rigdeck-web.json` puts it back at `/`.
- `app/rigdeck_board.py` answers the board page in the board's format from the same Engine: `/api/state?since=`
  (board state, `cfg` with `cfg=1`), `/api/spec?b=1` (load_page rewrites the page's `/api/spec` fetch to this),
  `POST /api/cmd` with `c=...` (handled in make_handler's existing `c=` branch; halt / txen / cwstop stay open for
  /multi, everything else needs the login). It wraps `engine.add_decodes` to give decodes board ids.
- Commands mapped: mode (board "CW" = Pi "FT-CW"), band, freq/qsy, txen, txfreq, op (0 manual, 1 autocq,
  2 autohunt), cq, call (decode id), dx, halt, tune, clear, set, logread, logtrash (empty), logqso, logdel,
  clearlog, logtest, ping/time/free. Others answer `{"ok":false,"err":"... not on the Pi version yet"}`.
- Settings: CFG_MAP maps board keys to Pi settings (call, grid, rigName, log*, qrz*, txLevel, watchdogMin,
  wl*, dx*, ...); other board keys are kept in `settings["board_cfg"]`.
- UPDATE_FILES includes `app/rigdeck_board.py` and `app/board.html`; the selftest checks `/classic` for the
  classic page and the board-format answers.
- Tested on the PC (WSL, demo + injected decodes; harness in the PC session's scratchpad): page renders,
  decodes and waterfall, call / TX Hz / Auto CQ / band / FT4 / Halt / settings / Log QSO / Log tab work.
  **Not yet on .106** (Wayne presses Update between contacts). Not done: APRS, BBS, CW trainer, repeaters,
  parks; S / Po / SWR meters are 0 (the Pi does not read them).
- To refresh the page after the firmware's page changes: copy `main/web/index.html` over `app/board.html`.
- Testing caution: a test instance with logProto/logHost set to ShackLog (192.168.68.114:2333) sends test
  contacts into Wayne's real log and on to QRZ.com. Point test instances' log nowhere.
- The selftest's audio-ring check (~line 6760, "Device or resource busy") fails under WSL with or without this
  change; not looked into.

## The Pi on Wayne's network
- .106 = rigdeck-95f8, TS-2000 on /dev/ttyUSB0, VOX PTT. Since 2026-12-31 its network log goes to ShackLog
  (TCP 192.168.68.114:2333), not Log4OM on .137 by UDP; its "Send test to logger" re-sends the latest contact
  (ShackLog answers "duplicate already in the log").

## Review 2026-12-31 (PC session; on .106 at cea4d32)
- Fixed: open `c=txen v=1` (TX on without the login); board page imported rigdeck_web a second time (runs as
  __main__); decode times 00:00:00 on the board page (jt9 prints 000000; stamp_decode_lines now applied);
  updater: files from `.../<sha>/...` (raw `.../main/` is cached 5 min and mixed versions), and a new version's
  own UPDATE_FILES are read so added files come in the same update; send_netlog built the whole log as ADIF
  per contact (now the newest row only), ran in the sequencer's thread (now background), leaked a UDP socket;
  selftest `html` -> `HTML`.
- pyflakes (ignoring unused names): clean after that.
- Selftest under WSL: the capture-stream block needs `jt9` on PATH; the real-TX timing block (~6984,
  `_inflight_msgs`) and a later dupe check fail on WSL with the untouched code too. Not looked into further.
- Fixed after that (same day, Wayne: "you can fix it"): qso.netlog_sent (1 sent / 0 not taken / NULL older);
  Send unsent (Engine.send_unsent, board page c=logsync, state log.unsent); after a successful send the unsent
  ones follow by themselves; "Send test to logger" sends its own T1EST record (ShackLog 0.5.2 shows it, does not
  log it); settings last_auto / last_txen: Engine.restore_op (called from the program start only, 20 s after
  start, only if nothing was changed meanwhile) brings back the operating mode and TX on; the TX watchdog still
  applies. Tests that read netlog packets right after log_qso set engine.netlog_inline=True.
- Selftest on WSL passes end to end with a stand-in jt9 on PATH and two blocks skipped (real-TX timing ~6984 and
  the dupe check that depends on it).
