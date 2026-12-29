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
from rigdeck_web import sim_two_units

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=20261229)
    ap.add_argument("--count", type=int, default=100)
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args()
    stats = sim_two_units(seed=a.seed, count=a.count, verbose=a.verbose)
    print(f"SIM OK seed={a.seed}: {stats['qsos']} QSOs, {stats['tx']} TX, "
          f"{stats['audio_checked']} audio loopbacks")
    print("DX calls:", ", ".join(stats["calls"]))
