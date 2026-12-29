#!/usr/bin/env python3
"""Two-unit RigDeck Pi FT8 simulation (dev harness).

Unit A = AC9HP/EM69; unit B = a new random DX station every QSO
(different countries, prefix/suffix forms /P /M /MM F/ PJ4/ /7 ...).
Roles alternate Auto CQ <-> Auto hunt; TX crosses a virtual audio
loopback and becomes a jt9-style decode for the other unit next slot.
Verifies both logs, ADIF, worked-before/dupes, banner, PSK Reporter,
WSJT-X UDP, timeouts, heard-only/premature closing, slot parity.

  python3 app/sim_test.py                 # 100 QSOs, default seed
  python3 app/sim_test.py --seed 7 --count 200 --verbose
"""
import argparse, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from rigdeck_web import sim_two_units, jtty_wav, jtty_decode_wav, jtty_message_text, wav_samples, samples_wav

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=20261229)
    ap.add_argument("--count", type=int, default=100)
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--mode", default="FT8", choices=["FT8","FT4","FT2"])
    a = ap.parse_args()
    stats = sim_two_units(seed=a.seed, count=a.count, verbose=a.verbose, mode=a.mode)
    print(f"SIM OK mode={a.mode} seed={a.seed}: {stats['qsos']} QSOs, {stats['tx']} TX, "
          f"{stats['audio_checked']} audio loopbacks")
    print("DX calls:", ", ".join(stats["calls"]))

    # JTTY audio loopback (structured + TEXT5, with noise)
    import random
    for msg in ("CQ AC9HP CQ", "K1ABC 599 001", "HELLO WORLD THIS IS JTTY"):
        rate, s = wav_samples(jtty_wav(msg, df=1500, rate=12000))
        rng = random.Random(5)
        s = [x + rng.gauss(0, 0.02) for x in [0.0]*6000 + s + [0.0]*6000]
        got = jtty_message_text(jtty_decode_wav(samples_wav(s, 12000), df=1500))
        assert got == msg, (msg, got)
        print(f"JTTY loopback OK: {msg!r}")
