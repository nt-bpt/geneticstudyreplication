#!/usr/bin/env python3
"""Does the ARG actually reach back past TRACE's time cutoff?

    python check_coalescence.py            # all merged chromosomes, user haplotypes
    python check_coalescence.py --chrom chr1 --t 15000

TRACE calls a segment archaic by looking at the branch above the focal haplotype
that SPANS t generations. If the focal lineage has already coalesced with the
rest of the sample before t, there is no such branch and TRACE has nothing to
see, no matter how much archaic ancestry is really there.

Inferred coalescent times scale with the effective population size SINGER was
given (-Ne). Too small an Ne compresses the whole timescale, pushes branches
below the cutoff, and silently suppresses detections. This reports how often the
focal lineage actually reaches past t, which is the precondition for TRACE
finding anything at all.

Reads nothing but the merged tree sequences, changes nothing.
"""
from __future__ import annotations

import argparse
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
import pipeline_common as pc  # noqa: E402


def spanning_branch(tree, ts, node, t):
    """(length of the branch above `node` that spans time t, ancestor time) or None."""
    u = node
    while True:
        p = tree.parent(u)
        if p == -1:
            return None                      # lineage ends before t: nothing spans it
        tu, tp = ts.node(u).time, ts.node(p).time
        if tu <= t < tp:
            return tp - tu, tp
        u = p


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--chrom", default="", help="one chromosome (default: all merged)")
    ap.add_argument("--t", type=float, default=None, help="time cutoff (default: TRACE_T_GHOST)")
    ap.add_argument("--nodes", default="", help="haplotype node IDs (default: the user's)")
    ap.add_argument("--trees", type=int, default=200,
                    help="how many marginal trees to sample per file, spread evenly along it")
    ap.add_argument("--all-samples", action="store_true",
                    help="every merged posterior sample, not just the first per chromosome")
    a = ap.parse_args()

    import tskit

    cfg = pc.Config()
    t = a.t if a.t is not None else cfg.float("TRACE_T_GHOST")
    nodes = [int(x) for x in a.nodes.replace(",", " ").split()] if a.nodes else \
        (pc.metric("08-build-cohort", "user_hap_nodes") or [])
    argdir = cfg.path("WORK_DIR") / "arg"
    files = sorted(argdir.glob(f"{a.chrom or '*'}/merged/*.trees"))
    if not a.all_samples:   # posterior samples barely differ for this question
        seen, one = set(), []
        for f in files:
            if f.parent.parent.name not in seen:
                seen.add(f.parent.parent.name)
                one.append(f)
        files = one
    if not files:
        sys.exit(f"no merged tree sequences under {pc.rel(argdir)}; run 10-build-arg first")

    print(f"time cutoff t = {t:,.0f} generations")
    print(f"SINGER_NE    = {cfg.get('SINGER_NE')}   (the paper's 1000 Genomes run used 2e4)")
    print()
    print(f"{'file':34s} {'trees':>7} {'median TMRCA':>13} {'max TMRCA':>11} "
          f"{'lineage reaches t':>18}")
    overall, all_med = [], []
    for f in files:
        t0 = time.time()
        ts = tskit.load(str(f))
        use = nodes or list(ts.samples()[-2:])
        # One sequential pass, doing the per-tree work only every stride-th tree.
        # Seeking to scattered positions is NOT cheaper: each seek restarts from
        # the nearest end of the tree sequence, so a couple of hundred of them
        # costs more than walking through once.
        roots, reach, n = [], 0, 0
        stride = max(1, ts.num_trees // max(1, a.trees))
        for i, tree in enumerate(ts.trees()):
            if i % stride or tree.num_edges == 0:
                continue
            n += 1
            roots.append(max(ts.node(r).time for r in tree.roots))
            if any(spanning_branch(tree, ts, u, t) for u in use if u < ts.num_nodes):
                reach += 1
        if not n:
            continue
        frac = reach / n
        overall.append(frac)
        all_med.append(statistics.median(roots))
        print(f"{f.parent.parent.name + '/' + f.name:34s} {n:>7,} {statistics.median(roots):>13,.0f} "
              f"{max(roots):>11,.0f} {frac:>17.1%}   [{ts.num_trees:,} trees, "
              f"{ts.num_edges:,} edges, {time.time() - t0:.0f}s]")

    if overall:
        m = statistics.mean(overall)
        med = statistics.median(all_med)
        print()
        print(f"the focal lineage spans t in {m:.1%} of sampled trees, on average")
        print(f"median TMRCA across chromosomes: {med:,.0f} generations")
        # No 4*Ne yardstick here. Measured with real SINGER on identical data:
        # doubling -Ne from 1e4 to 2e4 moved the median TMRCA by only 1.26x
        # (36,518 -> 46,103), i.e. from 91% of 4*Ne to 58% of it. The ratio to
        # 4*Ne therefore says more about the prior than about the genealogy, and
        # using it as a measure of "compressed times" would be misleading.
        # Tenfold more MCMC moved it 1.10x (36,518 -> 40,147). Both effects are
        # real and both are modest.
        print()
        if m < 0.02:
            print("The lineage almost never reaches t. TRACE cannot call anything, and no\n"
                  "filter setting will recover it.")
        elif med < 2 * t:
            print(f"The median TMRCA sits close to the cutoff of {t:,.0f}, so in about half\n"
                  "the genome the lineage barely reaches past t, and where it does the\n"
                  "branch above t is short -- and that branch is what TRACE measures.\n"
                  "\nFor context, the human-Neanderthal split is roughly 20,000-26,000\n"
                  "generations ago. A tree whose root is younger than that has nowhere to\n"
                  "put an archaic lineage.\n"
                  "\nThis reports the depth; it does not diagnose the cause. Raising\n"
                  "SINGER_NE is NOT a reliable fix: measured on real SINGER output,\n"
                  "doubling it moved the median TMRCA by about 1.26x, and tenfold more\n"
                  "MCMC by about 1.10x. Neither transforms a genealogy this shallow.")
        elif m < 0.2:
            print("The lineage reaches past t only sometimes, so detections are limited by\n"
                  "the depth of the inferred genealogy as much as by TRACE's thresholds.")
        else:
            print("The genealogy reaches comfortably past the cutoff, so a low segment count\n"
                  "is not explained by the ARG being too shallow.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
