#!/usr/bin/env python3
"""Find out why skill 10's windows are failing, from the files on disk.

    python diagnose_windows.py

Skill 10 counts failures in its progress line but, before today, only reported
the text of the first one when the whole run ended. This reads the per-window
logs directly instead, so a run in progress can be diagnosed without waiting
for it or restarting it.

Every window is classified from its markers, which separates the cases that
need different fixes:

  running      -- touched in the last few minutes; SINGER is working on it
  not sampled  -- SINGER did not finish: re-running costs a full sample
  not converted-- SINGER finished, convert_to_tskit did not: re-running is cheap
  finished     -- has its DONE marker

For the windows that are stuck it prints the tail of the failed attempt and
counts the error patterns across all of them, which is what distinguishes a
systematic cause from scattered bad luck.
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
import pipeline_common as pc  # noqa: E402

# the shapes a failure takes in a window log, as patterns rather than guesses
SIGNS = [
    ("killed by the kernel (out of memory)", r"Killed|signal 9|SIGKILL|out of memory|bad_alloc"),
    ("disk full", r"No space left|ENOSPC|Disk quota|quota exceeded"),
    ("permission or path problem", r"Permission denied|No such file or directory|Input/output error"),
    ("network filesystem error", r"Stale file handle|NFS|Resource temporarily unavailable"),
    ("SINGER assertion or crash", r"Assertion|terminate called|Segmentation|core dumped|std::"),
    ("tskit rejected the conversion", r"LibraryError|tskit|TSK_ERR"),
    ("python traceback", r"Traceback \(most recent call last\)"),
]


def classify(wdir, fresh_seconds):
    if (wdir / "DONE").exists():
        return "finished"
    log = wdir / "singer.log"
    try:
        if log.exists() and time.time() - log.stat().st_mtime < fresh_seconds:
            return "running"
    except OSError:
        pass
    return "not converted" if (wdir / "SAMPLED").exists() else "not sampled"


def last_attempt(log, lines=25):
    """The tail of the most recent attempt, which is what failed."""
    try:
        text = log.read_text(errors="replace")
    except OSError:
        return []
    chunk = text.rsplit(pc.ATTEMPT_MARK, 1)[-1]
    out = [l for l in chunk.splitlines() if l.strip()]
    return out[-lines:]


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--show", type=int, default=3, help="how many stuck windows to print in full")
    ap.add_argument("--fresh-minutes", type=float, default=15,
                    help="a window touched this recently counts as still running")
    a = ap.parse_args()

    cfg = pc.Config()
    # With no worker running, nothing can be "still running" however fresh a log
    # looks -- which matters most when the container has been stopped.
    alive = False
    try:
        pid = int((pc.LOGS / "10-build-arg.pid").read_text().strip())
        alive = pc._pid_alive(pid)
    except Exception:
        pid = None
    print(f"== worker: {'running, pid ' + str(pid) if alive else 'not running'}\n")
    if not alive:
        a.fresh_minutes = 0
    argdir = cfg.path("WORK_DIR") / "arg"
    if not argdir.is_dir():
        sys.exit(f"{pc.rel(argdir)} does not exist; skill 10 has not run with SINGER yet.")

    groups, stuck = Counter(), []
    for cdir in sorted(d for d in argdir.iterdir() if d.is_dir()):
        for wdir in cdir.glob("w*"):
            if not wdir.is_dir():
                continue
            state = classify(wdir, a.fresh_minutes * 60)
            groups[state] += 1
            if state in ("not sampled", "not converted"):
                try:
                    mtime = (wdir / "singer.log").stat().st_mtime
                except OSError:
                    mtime = 0
                stuck.append((mtime, wdir, state))

    print("== windows by state")
    for k in ("finished", "running", "not converted", "not sampled"):
        print(f"  {k:>14}: {groups.get(k, 0):,}")
    if not stuck:
        print("\nNothing is stuck: every window is finished or still running.")
        return 0

    print(f"\n== error patterns across {len(stuck):,} stuck windows")
    found, unknown = Counter(), 0
    tails = {}
    for _, wdir, _state in stuck:
        tail = last_attempt(wdir / "singer.log", 400)
        tails[wdir] = tail
        blob = "\n".join(tail)
        hit = [name for name, pat in SIGNS if re.search(pat, blob, re.I)]
        if hit:
            for name in hit:
                found[name] += 1
        elif blob.strip():
            unknown += 1
        else:
            found["window log is empty"] += 1
    for name, n in found.most_common():
        print(f"  {n:>6,}  {name}")
    if unknown:
        print(f"  {unknown:>6,}  no recognised error text (the log just stops)")

    stuck.sort(reverse=True)
    for mtime, wdir, state in stuck[:a.show]:
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime)) if mtime else "unknown"
        print(f"\n== {pc.rel(wdir)}  [{state}, last written {when}]")
        for line in (tails.get(wdir) or ["(no log)"])[-25:]:
            print("   ", line)
    print("\nA window that is 'not converted' only needs converting again, which is quick. "
          "A window that is 'not sampled' has to be sampled again.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
