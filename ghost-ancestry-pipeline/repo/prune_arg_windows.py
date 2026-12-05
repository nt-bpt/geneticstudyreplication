#!/usr/bin/env python3
"""Reclaim disk space from finished SINGER windows (skill 10).

    python prune_arg_windows.py                 # dry run: report only
    python prune_arg_windows.py --delete        # actually delete

SINGER samples the posterior of each window SINGER_N_SAMPLES times (100 by
default) and writes nodes/branches/muts text for every one of them; the
converter can write a .trees for every one as well. Merging reads only the
samples skill 10 actually merges (SINGER_MERGE_SAMPLES of them, 4 by default),
and every skill after 10 reads only the merged whole-chromosome ARGs. So about
96% of what a whole-genome run leaves on disk is never read again -- well over
a terabyte of it.

This script deletes exactly that, and nothing else:

* a window is touched only if it has a DONE marker, so a window that is still
  running or that failed part way is left alone;
* a window is touched only if all three files of every merged posterior sample
  are present and non-empty, so pruning can never leave a window that can no
  longer be merged;
* only files named like SINGER's own per-sample output are considered. The
  markers, the window log and anything unrecognised stay.

It is safe to run while skill 10 is still working: it skips the windows that
have no DONE marker, which are the ones in flight.

Which samples are kept comes from repo/config.env, through the same function
skill 10 merges with. Raising SINGER_MERGE_SAMPLES *after* pruning will ask
for samples that are gone, so decide that number first. --keep adds further
samples to hold in reserve.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
import pipeline_common as pc  # noqa: E402


def gb(n):
    return f"{n / 1e9:,.1f} GB"


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--delete", action="store_true",
                    help="delete the files (without this, nothing is changed)")
    ap.add_argument("--trees-only", action="store_true",
                    help="delete only the per-window .trees files, which nothing reads at all, "
                         "and keep every posterior sample. About half the space, no decision "
                         "about merge samples needed.")
    ap.add_argument("--keep", default="", metavar="N,N",
                    help="extra posterior sample numbers to keep as well")
    ap.add_argument("--chrom", default="", metavar="chr1,chr2",
                    help="only these chromosomes (default: every one found on disk)")
    a = ap.parse_args()

    cfg = pc.Config()
    if not cfg.file:
        sys.exit(f"repo/config.env not found (looked under {pc.ROOT}). "
                 "Run this from the folder that holds repo/.")
    try:
        extra = {int(x) for x in a.keep.replace(",", " ").split()}
    except ValueError:
        sys.exit(f"--keep takes posterior sample numbers, for example --keep 40,75 "
                 f"(got {a.keep!r})")
    picks = sorted(set(pc.merge_picks(cfg)) | extra)
    argdir = cfg.path("WORK_DIR") / "arg"      # not pc.work(): asking must not create it
    if not argdir.is_dir() or not any(argdir.iterdir()):
        sys.exit(f"{pc.rel(argdir)} is empty or missing, so there is nothing to prune. "
                 "This folder is written by skill 10 with ARG_METHOD=singer.")

    only = {c if c.startswith("chr") else "chr" + c
            for c in a.chrom.replace(",", " ").split()}
    print(f"repo:              {pc.ROOT}")
    print(f"config:            {pc.rel(cfg.file)}")
    if a.trees_only:
        print("mode:              per-window .trees only; every posterior sample is kept")
    else:
        print(f"samples kept:      {picks}  "
              f"(of SINGER_N_SAMPLES={cfg.get('SINGER_N_SAMPLES')})")
        print(f"merge samples:     SINGER_MERGE_SAMPLES={cfg.get('SINGER_MERGE_SAMPLES')}. "
              "After this, only values whose samples are all in that list can be used.")
    rec = pc.pruned_record(cfg)
    if rec:
        print(f"already pruned:    kept {rec.get('kept')} as of {rec.get('updated')}")
    print(f"free space now:    {pc.free_gb(argdir):,.1f} GB")
    print()

    total_files = total_bytes = 0
    windows = kept_windows = 0
    failed = []
    for cdir in sorted(d for d in argdir.iterdir() if d.is_dir()):
        if only and cdir.name not in only:
            continue
        c_files = c_bytes = c_win = c_skip = 0
        for wdir in sorted(cdir.glob("w*")):
            if not wdir.is_dir():
                continue
            files, size = pc.window_prunable(wdir, picks, trees_only=a.trees_only)
            sizes = {}
            if a.delete:
                for f in files:
                    try:
                        sizes[f] = f.stat().st_size
                    except OSError:
                        sizes[f] = 0
            if not files:
                c_skip += 1
                continue
            c_win += 1
            if not a.delete:
                c_files += len(files)
                c_bytes += size
                continue
            for f in files:
                try:
                    f.unlink()
                except OSError as e:
                    failed.append(f"{pc.rel(f)}: {e}")
                    if len(failed) <= 5:
                        print(f"  could not delete {failed[-1]}")
                    continue
                c_files += 1          # counted only once gone, so a run that could
                c_bytes += sizes.get(f, 0)        # not delete does not claim it did
        verb = "deleted" if a.delete else "would delete"
        print(f"{cdir.name:>8}: {verb} {c_files:>7,} files, {gb(c_bytes):>12} "
              f"from {c_win:,} window(s); {c_skip:,} left alone")
        total_files += c_files
        total_bytes += c_bytes
        windows += c_win
        kept_windows += c_skip

    print()
    print(f"{'total:':>8} {total_files:,} files, {gb(total_bytes)} across {windows:,} windows")
    print(f"{'':>8} {kept_windows:,} windows left alone (unfinished, incomplete, "
          "or already pruned)")
    if len(failed) > 5:
        print(f"{'':>8} {len(failed):,} files could not be deleted; the first five are above. "
              "Check the owner and permissions of the window folders.")
    if not a.delete:
        print("\nNothing was changed. Run again with --delete to free that space.")
    else:
        # total_files now counts only files actually gone, so a run that deleted
        # nothing does not claim the samples were pruned
        if total_files and not a.trees_only:
            print(f"recorded the kept samples in "
                  f"{pc.rel(pc.work(cfg, 'arg', pc.PRUNE_RECORD))}: "
                  f"{pc.write_pruned_record(cfg, picks, partial=bool(only))}")
        print(f"free space now:    {pc.free_gb(argdir):,.1f} GB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
