#!/usr/bin/env python3
"""SKILL 15: list the genes inside the user's archaic segments, flag genes named
in the paper, and compare the user's ghost segments with the published tracts."""
import bisect
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pipeline_common as pc  # noqa: E402

NAME = "15-annotate-genes"


def load_genes(step, chroms):
    url = step.cfg.get("GENCODE_URL")
    gtf = pc.download(step, url, pc.data(step.cfg, "annotation", pc.url_name(url)))
    genes = {c: [] for c in chroms}
    with pc.open_text(gtf) as f:
        for line in f:
            if line.startswith("#"):
                continue
            p = line.split("\t", 9)
            if len(p) < 9 or p[2] != "gene" or p[0] not in genes:
                continue
            name = re.search(r'gene_name "([^"]+)"', p[8])
            gtype = re.search(r'gene_type "([^"]+)"', p[8])
            genes[p[0]].append((int(p[3]) - 1, int(p[4]), name.group(1) if name else "?",
                                gtype.group(1) if gtype else "?"))
    for c in genes:
        genes[c].sort()
    return genes


def overlapping(genes, chrom, start, end):
    lst = genes.get(chrom, [])
    starts = [g[0] for g in lst]
    i = bisect.bisect_left(starts, end)
    return [g for g in lst[:i] if g[1] > start]


def published_ghost(step, chroms):
    """Published ghost regions per chromosome, split by what they actually mean.

    The Zenodo bundle ships two opposite things whose filenames both contain
    "ghost": peaks, where ghost ancestry is ENRICHED, and deserts, where it is
    DEPLETED. Pooling them is meaningless, which this function used to do --
    a segment overlapping a desert was counted as agreeing with the paper.

    Returns {"peaks": {chrom: [(s, e)]}, "deserts": {...}}, plus the files used.
    POPULATION_FOR_PEAKS picks which population's files to read; peaks are
    population-level, so a European genome should be compared against EUR.
    """
    d = pc.metric("09-fetch-trace", "trace_data_dir")
    if not d or not Path(d).exists():
        return None, []
    want_pop = (step.cfg.get("POPULATION_FOR_PEAKS") or "EUR").upper()
    kinds = {"peaks": {c: [] for c in chroms}, "deserts": {c: [] for c in chroms}}
    used = []
    for p in sorted(Path(d).rglob("*")):
        if not p.is_file() or "archives" in p.parts:
            continue
        # macOS AppleDouble sidecars are binary junk that matches every filter
        if p.name.startswith("._"):
            continue
        if not re.search(r"\.(bed|tsv|txt|csv)(\.gz)?$", p.name, re.I):
            continue
        low = p.name.lower()
        if "ghost" not in low:
            continue
        kind = "deserts" if "desert" in low else ("peaks" if "peak" in low else None)
        if kind is None:          # enrichment statistics, gene lists: not regions
            continue
        pop = next((q for q in p.parts if q.upper() in
                    ("EUR", "AFR", "EAS", "SAS", "AMR", "JOINT1KG")), None)
        if pop and pop.upper() != want_pop:
            continue
        try:
            rows = pc.parse_segment_file(p)
        except Exception:  # noqa: BLE001
            continue
        n = 0
        for r in rows:
            if r["chrom"] in kinds[kind]:
                kinds[kind][r["chrom"]].append((r["start"], r["end"]))
                n += 1
        if n:
            used.append(f"{pc.rel(p)} -> {kind} ({n} regions)")
    out = {}
    for kind, tracts in kinds.items():
        merged_all = {}
        for c, iv in tracts.items():
            merged = []
            for st, en in sorted(iv):
                if merged and st <= merged[-1][1]:
                    merged[-1][1] = max(merged[-1][1], en)
                else:
                    merged.append([st, en])
            merged_all[c] = merged
        out[kind] = merged_all
    return out, used


def expected_overlap(regions, spans, lengths, trials, seed=7):
    """Overlap expected if the same segments sat at random positions.

    An observed overlap means nothing on its own: a region set covering 30% of
    the genome will be hit 30% of the time by chance. This repositions the
    segments uniformly inside the analysed spans and returns the mean overlap
    fraction and how often chance beat the observed value.
    """
    import random
    rnd = random.Random(seed)
    chroms = [c for c in spans if spans[c][1] - spans[c][0] > max(lengths, default=0)]
    if not chroms or not lengths:
        return None, None
    totals = []
    for _ in range(trials):
        hit = 0
        for L in lengths:
            c = rnd.choice(chroms)
            lo, hi = spans[c]
            st = rnd.randrange(lo, max(lo + 1, hi - L))
            hit += overlap_bp(regions.get(c, []), st, st + L)
        totals.append(hit)
    return totals, sum(lengths)


def overlap_bp(intervals, start, end):
    total = 0
    for s, e in intervals:
        if s >= end:
            break
        if e > start:
            total += min(e, end) - max(s, start)
    return total


def work(step):
    cfg = step.cfg
    pc.require(step, "13-label-segments")
    chroms = cfg.chromosomes()
    segs = pc.read_tsv(pc.work(cfg, "labels", "segments.labeled.tsv"))
    sup = pc.work(cfg, "labels", "super_archaic_candidates.tsv")
    if sup.exists():
        for r in pc.read_tsv(sup):
            segs.append(dict(r, label="SuperArchaicCandidate"))
    step.progress("loading GENCODE gene annotation")
    genes = load_genes(step, chroms)

    rows, paper_hits, neuro_hits = [], {}, {}
    for s in segs:
        start, end = int(s["start"]), int(s["end"])
        for gs, ge, name, gtype in overlapping(genes, s["chrom"], start, end):
            rows.append({"label": s["label"], "chrom": s["chrom"], "seg_start": start,
                         "seg_end": end, "hap": s["hap"], "gene": name, "gene_type": gtype,
                         "gene_start": gs, "gene_end": ge,
                         "named_in_paper": pc.PAPER_GENES.get(name, ""),
                         "neuro_role_in_literature": "yes" if name in pc.NEURO_LITERATURE_GENES else ""})
            if name in pc.PAPER_GENES:
                paper_hits.setdefault(name, set()).add(s["label"])
            if name in pc.NEURO_LITERATURE_GENES:
                neuro_hits.setdefault(name, set()).add(s["label"])
    cols = ["label", "chrom", "seg_start", "seg_end", "hap", "gene", "gene_type", "gene_start",
            "gene_end", "named_in_paper", "neuro_role_in_literature"]
    out = pc.write_tsv(pc.work(cfg, "annotation", "segment_genes.tsv"), rows, cols)
    step.outputs.append(out)

    # paper genes that fall on analysed chromosomes but are not in any segment
    absent = sorted(g for g in pc.PAPER_GENES if g not in paper_hits and any(
        x[2] == g for c in chroms for x in genes.get(c, [])))
    step.metrics.update({
        "gene_overlaps": len(rows),
        "genes_by_label": {lab: len({r["gene"] for r in rows if r["label"] == lab})
                           for lab in {r["label"] for r in rows}},
        "paper_genes_in_user_segments": {g: sorted(v) for g, v in paper_hits.items()},
        "paper_genes_on_analysed_chromosomes_not_hit": absent,
        "neuro_literature_genes_in_user_segments": {g: sorted(v) for g, v in neuro_hits.items()},
    })

    tracts, used = published_ghost(step, chroms)
    ghost = [s for s in segs if s["label"] == "Ghost"]
    if tracts is None:
        step.warn("Trace_data folder not found; skipped comparison with published regions")
    elif not used:
        step.warn("found no ghost peak or desert files for population "
                  f"{(cfg.get('POPULATION_FOR_PEAKS') or 'EUR').upper()} in "
                  f"{pc.metric('09-fetch-trace', 'trace_data_dir')}; set POPULATION_FOR_PEAKS "
                  "to one that is present (EUR, AFR, EAS, SAS, AMR or Joint1KG)")
    elif not ghost:
        step.warn("no segments were labelled Ghost, so there is nothing to compare")
    else:
        spans = {c: (int(v["first_pos"]), int(v["last_pos"]))
                 for c, v in (pc.metric("08-build-cohort", "per_chromosome") or {}).items()}
        lengths = [int(s["end"]) - int(s["start"]) for s in ghost]
        gbp = sum(lengths)
        trials = max(100, cfg.int("PEAK_SHUFFLES") if cfg.get("PEAK_SHUFFLES") else 1000)
        report = {"published_files_used": used, "user_ghost_bp": gbp,
                  "population_for_peaks": (cfg.get("POPULATION_FOR_PEAKS") or "EUR").upper()}
        # Specificity control. Published ghost peaks are not random genome: archaic
        # sequence of ANY origin survives better in some regions. If every label is
        # enriched in ghost peaks to the same degree, the enrichment says "archaic
        # ancestry lives here", not "this is ghost ancestry", and the Ghost result
        # carries no weight of its own. Scoring every label is the only way to tell.
        by_label = {}
        peak_regions = tracts.get("peaks") or {}
        if any(peak_regions.values()):
            for lab in sorted({x["label"] for x in segs}):
                group = [x for x in segs if x["label"] == lab]
                gl = [int(x["end"]) - int(x["start"]) for x in group]
                if sum(gl) == 0:
                    continue
                o = sum(overlap_bp(peak_regions.get(x["chrom"], []),
                                   int(x["start"]), int(x["end"])) for x in group)
                tt, _ = expected_overlap(peak_regions, spans, gl, trials)
                if not tt:
                    continue
                e = sum(tt) / len(tt) / sum(gl)
                by_label[lab] = {
                    "n": len(group), "observed_fraction": round(o / sum(gl), 4),
                    "expected_fraction": round(e, 4),
                    "enrichment": round((o / sum(gl)) / e, 2) if e else None,
                    "p_value": round((sum(1 for v in tt if v >= o) + 1) / (len(tt) + 1), 4)}
            if by_label:
                report["peaks_by_label"] = by_label
                g = by_label.get("Ghost")
                others = [v["enrichment"] for k, v in by_label.items()
                          if k != "Ghost" and v["enrichment"] is not None]
                if g and g["enrichment"] is not None and others:
                    report["ghost_enrichment_specific"] = bool(
                        g["p_value"] <= 0.05 and g["enrichment"] >= 2 * max(others))

        verdicts = []
        for kind, direction in (("peaks", "inside"), ("deserts", "outside")):
            regions = tracts.get(kind) or {}
            if not any(regions.values()):
                continue
            ov = sum(overlap_bp(regions.get(s["chrom"], []), int(s["start"]), int(s["end"]))
                     for s in ghost)
            totals, _ = expected_overlap(regions, spans, lengths, trials)
            obs = ov / gbp if gbp else None
            block = {f"{kind}_bp": ov, f"{kind}_fraction": round(obs, 4) if obs is not None else None}
            if totals:
                exp = sum(totals) / len(totals) / gbp
                # empirical p: how often chance alone reached the observed overlap
                at_least = sum(1 for x in totals if x >= ov)
                block.update({f"{kind}_fraction_expected_by_chance": round(exp, 4),
                              f"{kind}_enrichment": round(obs / exp, 2) if exp else None,
                              f"{kind}_p_value": round((at_least + 1) / (len(totals) + 1), 4)})
                verdicts.append(f"{kind}: {obs:.1%} observed vs {exp:.1%} by chance")
            report.update(block)
        step.metrics.update(report)
        bl = report.get("peaks_by_label") or {}
        if bl:
            step.warn("ghost-peak enrichment by label -- " + "; ".join(
                f"{k} {v['enrichment']}x (n={v['n']}, p={v['p_value']})"
                for k, v in sorted(bl.items())) +
                (". The Ghost enrichment is specific: it is at least twice any other label's "
                 "and not explained by chance."
                 if report.get("ghost_enrichment_specific") else
                 ". The Ghost enrichment is NOT distinguishable from the other labels', so it "
                 "shows that archaic sequence of any origin is concentrated in these regions "
                 "rather than that these segments are super-archaic."))
        if verdicts:
            step.warn("published-region comparison -- " + "; ".join(verdicts) +
                      ". Ghost segments should be ENRICHED in peaks and DEPLETED in deserts; "
                      "peaks are population-level, so one genome can miss them by chance. "
                      "Check the Trace_data regions are on GRCh38 before relying on this.")
    named = ", ".join(sorted(paper_hits)) or "none"
    return "OK", f"{len(rows)} gene overlaps; genes named in the paper found: {named}"


if __name__ == "__main__":
    pc.run_step(NAME, work, background=True)
