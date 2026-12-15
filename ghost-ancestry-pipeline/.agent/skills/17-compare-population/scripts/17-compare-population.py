#!/usr/bin/env python3
"""SKILL 17 (optional): run TRACE over panel genomes of one population, so the
user's own archaic total has something to be compared against."""
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pipeline_common as pc  # noqa: E402

NAME = "17-compare-population"


def population_of(step, cfg):
    """{sample id: population} from the panel sample table skill 5 downloaded."""
    ped = pc.data(cfg, "panel", "samples_ped.txt")
    if not pc.nonempty(ped):
        step.fail(f"{pc.rel(ped)} not found; rerun 05-fetch-panel, which downloads it")
    rows = pc.read_tsv(ped)
    if not rows:
        step.fail(f"{pc.rel(ped)} has no rows")
    head = {k.lower().replace("_", "").replace(" ", ""): k for k in rows[0]}
    s_key = next((head[k] for k in ("sampleid", "sample", "sampleame", "name") if k in head), None)
    p_key = next((head[k] for k in ("population", "pop", "populationcode") if k in head), None)
    if not s_key or not p_key:
        step.fail(f"cannot find sample and population columns in {pc.rel(ped)}; "
                  f"columns are {sorted(rows[0])}")
    return {r[s_key]: (r[p_key] or "").upper() for r in rows if r.get(s_key)}


def cohort_order(step, cfg, chrom):
    """The cohort VCF's sample order, which is what decides node IDs."""
    vcf = pc.work(cfg, "cohort", chrom, "cohort.vcf")
    if not pc.nonempty(vcf):
        vcf = pc.work(cfg, "cohort", chrom, "cohort.vcf.gz")
    if not pc.nonempty(vcf):
        step.fail(f"no cohort VCF for {chrom}; rerun 08-build-cohort")
    out = step.capture(["bcftools", "query", "-l", str(vcf)])
    ids = [x.strip() for x in out.splitlines() if x.strip()]
    if not ids:
        step.fail(f"bcftools listed no samples in {pc.rel(vcf)}")
    return ids


def work(step):
    cfg = step.cfg
    res = pc.require(step, "10-build-arg", "11-run-trace")
    pop = (cfg.get("COMPARE_POPULATION") or "").upper()
    if not pop:
        return "SKIPPED", ("COMPARE_POPULATION is not set, so no comparison group was run. "
                           "Set it to a 1000 Genomes population code such as GBR to put the "
                           "user's archaic total in context.")

    want = cfg.int("COMPARE_SAMPLES") if cfg.get("COMPARE_SAMPLES") else 20
    t = cfg.int("TRACE_T_GHOST")
    # the same filters 11-run-trace uses, or the comparison is not like for like
    min_bp, min_cm = cfg.float("MIN_SEG_KB") * 1000, cfg.float("MIN_SEG_CM")
    analysed = res["10-build-arg"]["metrics"]["analysed_bp"]

    chroms = cfg.chromosomes()
    ids = cohort_order(step, cfg, chroms[0])
    user_index = pc.metric("08-build-cohort", "user_sample_index")
    pops = population_of(step, cfg)
    chosen = [(i, s) for i, s in enumerate(ids)
              if i != user_index and pops.get(s) == pop][:want]
    if not chosen:
        have = sorted({pops.get(s) for s in ids if pops.get(s)})
        step.fail(f"no {pop} genomes in this cohort. The populations present are {have}; "
                  "COMPARE_POPULATION must be one of them, and the cohort is chosen by "
                  "COHORT_POPS in 05-fetch-panel.")
    if len(chosen) < want:
        step.warn(f"only {len(chosen)} {pop} genomes are in the cohort, fewer than the "
                  f"{want} asked for; the comparison is based on those")

    # haplotype nodes: SINGER lays out sample i as nodes 2i and 2i+1, which is
    # how 08-build-cohort derived the user's own pair
    nodes = [str(2 * i + h) for i, _ in chosen for h in (0, 1)]
    step.log(f"comparing against {len(chosen)} {pop} genomes "
             f"({len(nodes)} haplotypes): {', '.join(s for _, s in chosen)}")
    step.log("TRACE extraction is shared with 11-run-trace; only the per-haplotype "
             "inference runs, which is the part that scales with haplotype count")

    segs, _per = pc.run_trace(step, t, f"t{t}", min_bp, min_cm, nodes=nodes)

    # segments carry hap = index into `nodes`; fold the two haplotypes back together
    bp_by_hap = {}
    for s in segs:
        bp_by_hap[int(s["hap"])] = bp_by_hap.get(int(s["hap"]), 0) + int(s["end"]) - int(s["start"])
    rows, fractions = [], []
    for k, (i, sample) in enumerate(chosen):
        bp = bp_by_hap.get(2 * k, 0) + bp_by_hap.get(2 * k + 1, 0)
        frac = bp / (2 * analysed) if analysed else 0.0
        rows.append({"sample": sample, "population": pop, "sample_index": i,
                     "archaic_bp": bp, "fraction_per_genome": round(frac, 6)})
        fractions.append(frac)
    out = pc.write_tsv(pc.work(cfg, "compare", f"{pop}_totals.tsv"), rows,
                       ["sample", "population", "sample_index", "archaic_bp",
                        "fraction_per_genome"])
    step.outputs.append(out)

    user_bp = sum(int(s["end"]) - int(s["start"])
                  for s in pc.read_tsv(pc.work(cfg, "trace", f"t{t}", "segments.filtered.tsv")))
    user_frac = user_bp / (2 * analysed) if analysed else 0.0
    below = sum(1 for f in fractions if f < user_frac)
    pct = round(100 * below / len(fractions), 1)

    step.metrics.update({
        "population": pop, "n_compared": len(chosen), "n_haplotypes": len(nodes),
        "user_fraction_per_genome": round(user_frac, 6),
        "comparison_median": round(statistics.median(fractions), 6),
        "comparison_min": round(min(fractions), 6),
        "comparison_max": round(max(fractions), 6),
        "comparison_stdev": round(statistics.pstdev(fractions), 6) if len(fractions) > 1 else None,
        "user_percentile": pct,
    })
    step.warn("this compares TOTAL archaic sequence, before the Neanderthal/Denisovan/Ghost "
              "labelling of 13-label-segments, which is not run for the comparison genomes. "
              "Per-label comparison would need that step repeated for every haplotype.")
    if len(chosen) < 10:
        step.warn(f"{len(chosen)} genomes is a small comparison group; the median and spread "
                  "are rough with fewer than about ten")
    return "OK", (f"user {user_frac:.3%} of genome archaic vs {pop} median "
                  f"{statistics.median(fractions):.3%} "
                  f"(range {min(fractions):.3%}-{max(fractions):.3%}, n={len(chosen)}); "
                  f"the user is at about the {pct:.0f}th percentile of this group")


if __name__ == "__main__":
    pc.run_step(NAME, work, background=True)
