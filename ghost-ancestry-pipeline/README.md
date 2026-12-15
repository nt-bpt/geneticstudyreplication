# Ghost-ancestry pipeline: ADK skills for a small agent model

Runs the approach of Zhang et al., *Science* 2026 (doi:10.1126/science.aef8874) on one
person's genome: align, genotype and phase it, add it to the paper's 503-sample
1000 Genomes cohort, build genealogies (ARGs) with Relate, run TRACE, then label segments as
Neanderthal / Denisovan / Ghost and screen Denisovan segments for super-archaic pieces.

Input is **either** two FASTQ files (`FASTQ_R1`, `FASTQ_R2`) **or** one CRAM/BAM
(`INPUT_FILE`, plus `INPUT_REFERENCE` for a CRAM). A GRCh38 alignment with `chr` names is used
directly; anything else is converted back to reads and realigned to GRCh38.

## Check it works before running a real genome

A full run takes days, so test the whole chain first on simulated data with a
known answer:

```
pip install msprime
python testdata/make_test_data.py --out testdata/fixture
cp testdata/fixture/config.env.test config.env     # then set RELATE_DIR and BEAGLE_JAR
# run skills 00-16, then:
python testdata/check_result.py --fixture testdata/fixture
```

This runs in minutes on a simulated 5 Mb region carrying a planted archaic
introgression event, using the real tools, and reports how much of the planted
signal was recovered. See `testdata/README.md` for what it does and does not
prove.

## When a download fails

The reference files are large and their hosts are sometimes slow or briefly
unavailable. Every `*_URL` setting accepts several whitespace-separated
mirrors and the first that works is used, so a failure part-way through a long
run does not end it.

Every download is integrity-checked before it is accepted: compressed files
are tested with `gzip -t` (or the zip equivalent), so a transfer that a proxy
cut short is rejected rather than handed to `bcftools`. Partial files resume,
but a partial file that is itself corrupt cannot be repaired by resuming onto
it, so each mirror also gets one clean attempt from the beginning. Nothing
damaged is left on disk for the next run to resume. The defaults list EMBL-EBI, NCBI and the public AWS
bucket `s3://1000genomes`; `s3://` URLs need the AWS CLI (`pip install
awscli`) and are fetched unsigned, with no AWS account. Partial downloads
resume, so rerunning the skill continues rather than starting over.

Only EMBL-EBI URLs are set as defaults, because those are the locations given
in the key resources table of the data's own paper (Byrska-Bishop et al.,
*Cell* 2022). Note that `ftp.1000genomes.ebi.ac.uk` serves **FTP and HTTP, not
HTTPS**, which is why the defaults use `http://`; the panel also lists the
`ftp://` copy as a second mirror, which is worth having where a network
inspects or truncates large HTTP responses. For an HTTPS route to the same
submission, use the ENA accession `PRJEB55077` on `www.ebi.ac.uk`. The NCBI and AWS copies exist but are **not** a flat mirror of
the EBI tree: the paper lists them as
`https://ftp-trace.ncbi.nlm.nih.gov/1000genomes/ftp/1000G_2504_high_coverage/`
and `s3://1000genomes/1000G_2504_high_coverage/` — no `data_collections/`
level — and lists them for the **CRAM alignment files**, not for the phased
panel. So confirm a path before adding it as a mirror:

```
aws s3 ls --no-sign-request s3://1000genomes/1000G_2504_high_coverage/
curl -s https://ftp-trace.ncbi.nlm.nih.gov/1000genomes/ftp/1000G_2504_high_coverage/ | grep -o 'href="[^"]*"'
```

If the phased panel is not under those prefixes, it is only at EBI, and the
answer to a failing download is to retry rather than to switch host.

## Before publishing this anywhere

Read `repo/THIRD-PARTY.md`. The short version: the pipeline bundles no other
program or dataset, and the top-level `.gitignore` keeps your genetic data,
downloaded data and third-party programs out of git. Relate is licensed for
academic non-commercial use and must not be redistributed, so never commit
`repo/tools/`. Do not commit the paper PDF.

## Layout

The agent's working directory holds two folders: `.agent/skills/` (the skills) and
`repo/` (everything else). The skill scripts read settings **only** from
`repo/config.env`, and everything they write stays under `repo/`.

```
<working directory>/          start the agent here
├── .agent/skills/
│   └── NN-name/              one ADK skill per folder (17 in all)
│       ├── SKILL.md            frontmatter `name: NN-name` (matches the folder)
│       └── scripts/
│           ├── NN-name.py        the skill's script
│           └── pipeline_common.py  loader that imports repo/lib/pipeline_common.py
└── repo/
    ├── config.env            your settings (copy of config.env.example)
    ├── config.env.example
    ├── AGENTS.md             instructions for the agent (use as its instruction)
    ├── adk_agent_example.py  example ADK agent wiring
    ├── requirements.txt      Python packages (pip)
    ├── testdata/             simulated test data with known truth, and a checker
    ├── README.md
    ├── build_skills.py       regenerates .agent/skills from lib/ (maintenance only)
    ├── lib/                  pipeline_common.py -- the ONLY copy of the library
    └── results/ logs/ work/ data/ tools/ .skill_runtime/   created by the skills
```

Skill names follow ADK's rule: lowercase letters, digits and single hyphens, matching the
folder name. The agent calls `run_skill_script` with `skill_name` = `NN-name` and
`file_path` = `scripts/NN-name.py`; the JSON result comes back in the tool's `stdout`.

## Disk space with SINGER

SINGER samples the posterior of each 1 Mb window `SINGER_N_SAMPLES` times (100 by default)
and writes nodes/branches/muts text for every sample. On a whole genome that is about
2,700 windows, and in practice around **600 MB per window, so roughly 1.4 TB** by the end.

Almost none of it is read again. Merging builds whole-chromosome ARGs from the
`SINGER_MERGE_SAMPLES` samples it actually merges (4 by default: samples 50, 66, 83 and
99 of 100), and every skill after 10 reads only those merged files. So about 96% of that
1.4 TB is dead weight.

Two things keep it under control:

* `SINGER_PRUNE_WINDOWS=1` (the default) deletes a window's unused posterior samples as
  soon as that window finishes, which holds the total to roughly 60 GB instead of 1.4 TB.
* `SINGER_CONVERT_TEMPLATE` converts only the last posterior sample to tskit, because the
  per-window tree sequences are never read either — merging works from the text files.
  Converting all 100 cost hours of CPU and about half the disk per window for one file's
  worth of use, which is to prove tskit accepts SINGER's output.

To reclaim space from a run that has already filled the disk, including one still going:

```
python prune_arg_windows.py            # dry run: reports what it would delete
python prune_arg_windows.py --delete
```

`--trees-only` is the cautious first step: it deletes only the per-window `.trees` files,
which nothing in the pipeline reads at all, keeps every posterior sample, and still recovers
about half the space. No decision about merge samples is needed for it.

What the full prune keeps and deletes, exactly:

* kept — the `nodes`, `branches`, `muts` *and* `recombs` files of each merged sample, so a
  kept sample can still be converted on its own; `singer_coordinates.txt`; the `_start_`
  and `_fast_start_` files; the markers and the window log; anything else whatsoever.
* deleted — `singer_{nodes,branches,muts,recombs}_<i>.txt` for samples that are not merged,
  and `singer_<i>.trees` for every sample.

It is an allowlist of those two name patterns, not a sweep, so a file this does not
recognise is kept rather than guessed at. A window is touched only if it is marked DONE and
every merged sample is present and non-empty, so it is safe to run while skill 10 is still
working — it skips the windows in flight — and it cannot leave a window that can no longer
be merged.

Verified by merging two windows with SINGER 0.1.9's own `merge_ARG.py` before and after
pruning: the resulting tree sequences are identical apart from the UUID tskit stamps into
every file it writes.

**Decide `SINGER_MERGE_SAMPLES` before pruning.** Pruning keeps exactly the samples that
number selects, and the spacing is recomputed from scratch for each value, so most later
changes ask for samples that are gone. After pruning at 4 (samples 50, 66, 83, 99), only
halving works — 2 gives 50 and 99, 1 gives 99 — while 3 asks for sample 74 and fails.
Skill 10 says so explicitly if it happens, and `work/arg/pruned_samples.json` records what
survives. `--keep 40,75` holds extra samples in reserve.

The merged output is small by comparison. One whole-chromosome ARG for a five-population
cohort is a few hundred MB, so 4 posterior samples × 24 chromosomes is tens of GB. Measure
it on one chromosome before committing the disk:

```
ls -l work/arg/chr22/merged/
```

## The two changes skill 10 makes to SINGER's merge script

Skill 10 never edits your SINGER install. It reads `merge_ARG.py` out of the release
folder, applies the two changes below, and writes the result to
`work/arg/merge_ARG_patched.py`, which is what actually runs. SINGER is MIT licensed,
so this is permitted; see THIRD-PARTY.md.

**1. Indexing before building a tree sequence.** `read_long_ARG()` calls
`tables.tree_sequence()` without indexing the tables or computing mutation parents, so
current tskit rejects the result with *"A mutation's parent is not consistent with the
topology of the tree"*. Two lines — `tables.build_index()` and
`tables.compute_mutation_parents()` — are inserted before that call. SINGER's own
`sort_nodes_by_time()` already does exactly this later in the same file; the earlier
call site was missed.

**2. The node-time assertion is removed.** This one needs explaining, because deleting
an assertion to make an error go away is normally the wrong move.

`read_long_ARG()` walks each window's node times and asserts they never step backwards:

```python
assert t >= min_time
t = max(min_time + 1e-7, t)
min_time = t
```

`min_time` is not the previous node's time. It is advanced by **at least 1e-7 for every
node**, needed or not. So when three or more node times fall within 1e-7 of each other —
a cluster of near-contemporaneous ancestors, which is ordinary in a large sample —
`min_time` runs ahead of the real data, and the assertion then compares untouched,
correctly sorted values against a number the script inflated itself.

This was confirmed on real output, not inferred. A window that failed the assertion at
`chr1:108000000` for posterior sample 99 had **zero** inversions in its raw data
(`np.diff` over the non-zero times). The gap the assertion tripped on was 7.3e-8
generations against a node age of 155,436 — a relative difference of 5e-13, the
sixteenth significant digit of a float64. The failure was reproduced from scratch with
three synthetic times 2.7e-8 apart.

Removing the assertion is safe because the very next line already performs the repair,
and because `convert_to_tskit` — SINGER's own other tool, reading the same files — has
no such assertion and clamps unconditionally. Every window in a run has already passed
through that tool. So the patched merger does what SINGER's converter does.

What is **not** done, and should not be: sorting a window's node times before appending
them. The *i*-th line of `singer_nodes_N.txt` **is** node *i*, and the branches file
references nodes by that index. Sorting the times alone reassigns ages to different
nodes and breaks the age relationship of every edge touching them — output that loads
cleanly and is wrong. A global re-sort with correct edge remapping already happens in
`sort_nodes_by_time()`.

**The corrections are counted, not hidden.** The patched script prints
`CLAMPED <n> node time(s); largest correction <x> generations`, and skill 10 reads that
back into its result as `node_times_clamped` and `largest_clamp_generations`, with a
warning either way. **If any correction exceeds one generation the warning says so
explicitly and tells you to check that window's nodes file**, because a correction that
large is not floating-point noise — it would mean the node ages in that window are
genuinely wrong, and clamping would be inventing an age rather than repairing a rounding
artifact. In that case re-sample the window instead of accepting the result.

## Putting the result in context

An archaic percentage from this pipeline **cannot be compared with published figures.**
Papers reporting ~2% Neanderthal ancestry use different methods, no 50 kb length floor and
different labelling rules, so they measure a different quantity. A low number here says
more about the configuration than about ancestry.

Two comparisons are built in, and they are the only interpretable ones:

**Published ghost regions (15-annotate-genes).** The paper's Zenodo bundle ships ghost
*peaks*, where ghost ancestry is enriched, and ghost *deserts*, where it is depleted. The
skill scores both, in opposite directions: segments should be enriched in peaks and
depleted in deserts. Each is compared against the overlap the same segments would produce
at random positions inside the analysed spans, with an empirical p-value, because raw
overlap means nothing on its own -- a region set covering 30% of the genome is hit 30% of
the time by chance. `POPULATION_FOR_PEAKS` picks whose peaks to use; peaks are
population-level, so a single genome can miss them by chance even when its segments are
real.

The skill scores **every label** against those peaks, not just Ghost, and this is the
control that decides what the result means. Published ghost peaks are not random genome:
archaic sequence of any origin survives better in some regions. If Ghost, Neanderthal and
Denisovan segments are all enriched to the same degree, the enrichment shows where archaic
ancestry is found and says nothing about a third lineage. Only a Ghost enrichment that
stands clear of the other labels is evidence for super-archaic ancestry, and
`ghost_enrichment_specific` records that judgement. The report prints the full per-label
table either way.

**A comparison group (17-compare-population, optional).** Set `COMPARE_POPULATION=GBR` and
TRACE is run over that population's panel genomes through the identical pipeline, filters
and posterior samples. If their median matches the user's total, the user's result is
unremarkable; if the user sits far outside the range, that is a finding about the person
rather than about the filters. The ARGs already contain those genomes, so nothing is
re-sampled: TRACE's extraction is shared and only the per-haplotype inference runs. That
still scales with the number of genomes, so 20 genomes is 40 haplotypes against the
user's 2. It compares total archaic sequence, not the per-label breakdown.

## Where this departs from the paper

The defaults follow the paper's 1000 Genomes analysis (supplementary S4.1) wherever that
costs nothing: `-Ne 2e4`, `-m 1.25e-8`, `-polar 0.99`, merging the last posterior samples,
and requiring 30 derived sites to label a segment. Three differences remain, and they
matter when comparing a result with the paper's own figures.

**MCMC length.** The paper ran `-n 300 -thin 100`, which is 30,000 iterations per window.
The default here is `-n 100 -thin 20`, 2,000 iterations -- **15 times less compute**. At
these settings a whole genome takes around three weeks; at the paper's it would take most
of a year. Shorter chains mean less well mixed posteriors and, in practice, fewer detected
segments.

**Posterior samples fed to TRACE.** The paper averaged 50. The default here is 20, because
each one is a whole-chromosome ARG that has to be stored and is kept in every window's
output. Raising `SINGER_MERGE_SAMPLES` improves the averaging and costs disk.

**The accessibility mask.** The paper applied the 1000 Genomes strict mask and kept only
marginal trees overlapping it by more than 99%. `TRACE_INCLUDE_REGIONS` is empty by
default, so nothing is masked. The pipeline does not download the mask; set that option to
a BED file to use one. Running unmasked admits segments in regions where genotypes are
unreliable.

A fourth difference is in the labelling rule. The paper classifies by counts of mutation
types on the introgressed branch (its Rule Group 1: Ghost if P_ND00 > 0.8, Neanderthal if
P_ND10 > 0.2 and N_ND10 > N_ND01). Skill 13 instead compares Neanderthal and Denisovan
affinity against `LABEL_DELTA`. Both separate the sources, but the Ghost category is not
defined the same way, so the per-label split here is not directly comparable to the
paper's.

**What the paper found, for comparison.** Figure S15 reports per-individual archaic
ancestry from TRACE itself: in Europeans (GBR) roughly 1.6% in total, of which about 1.0%
Neanderthal, 0.2-0.3% Denisovan and 0.5% Ghost. Those are the right numbers to compare a
run against -- not the ~2% Neanderthal figures from other methods, which use different
filters and have different recall.

## How the scripts work under ADK

- **Finding repo/.** ADK copies the skill into a temporary folder, runs the script there
  and deletes the folder afterwards, so a script can't find `repo/` from its own location.
  It looks for the folder that contains both `.agent/skills/` and `repo/`, starting from
  the agent's working directory (`$PWD`) and moving up through its parents. Setting
  `PIPELINE_ROOT` to the repo folder overrides this; `adk_agent_example.py` does so.
  A `config.env` anywhere other than `repo/` is ignored, and skill 00 refuses `DATA_DIR`,
  `WORK_DIR` or `TOOLS_DIR` settings that point outside `repo/`.
- **Timeouts.** ADK's local executor stops a call after 300 s by default. No pipeline call
  comes close: skills 02–15 start a background worker (from a persistent copy in
  `.skill_runtime/`) and return `RUNNING` within a second; later calls report progress.
- **Code executor.** `run_skill_script` needs a code executor on the `SkillToolset` or the
  agent; `UnsafeLocalCodeExecutor` runs scripts on this machine with the agent's
  environment, so run the agent from the virtual environment that has CrossMap.
- **Output.** Scripts print only one JSON object and always exit 0; the status is in the
  JSON. Skill 09 includes the start of the TRACE README, and skill 16 includes the full
  report, because the agent cannot open files.

## Before the first run

No conda needed. Python 3.8+ is required.

1. System programs (samtools, bcftools, tabix/bgzip, bwa, curl, Java), version 1.13 or
   newer for samtools and bcftools:
   - Debian/Ubuntu: `sudo apt install samtools bcftools tabix bwa curl default-jre`
   - Fedora: `sudo dnf install samtools bcftools htslib-tools bwa curl java-21-openjdk`
   - macOS (Homebrew): `brew install samtools bcftools htslib bwa openjdk`
   Ubuntu 22.04 or newer ships recent enough versions; skill 00 checks this.
2. Python packages: `python3 -m venv .venv && . .venv/bin/activate && pip install -r repo/requirements.txt`
   (run the agent from this activated environment so CrossMap is on the PATH).
3. Download Relate from https://myersgroup.github.io/relate/ (prebuilt binaries, e.g.
   `relate_v1.2.4_x86_64_static`), unpack it under `repo/tools/`, and set `RELATE_DIR` to that
   folder, relative to `repo/`. Relate is free for academic, non-commercial use only; read its
   licence before other use. To use SINGER instead, set `ARG_METHOD=singer` and `SINGER_DIR`.
4. `cp repo/config.env.example repo/config.env`, set the input files and `SAMPLE_NAME`.
   Leave `CHROMOSOMES=22` for the pilot run.
5. Install TRACE into the same environment (it is a Python package, MIT licence):
   `pip install 'git+https://github.com/YulinZhang9806/trace.git'`. It provides
   `trace-extract`, `trace-infer` and `trace-summarize`, which skills 11 and 14 call
   themselves, so there is no TRACE command to configure.
6. Optional: install `bedtools` if you want to use an accessibility mask
   (`TRACE_INCLUDE_REGIONS`), which is what the paper did and which TRACE needs bedtools for.

## Running

Skills run in order 00 → 16. Each one checks that the earlier skills it needs finished.

Skills 02–15 run **in the background**: the first call starts a worker and
returns `RUNNING`; later calls report progress; the result is OK/WARN/FAIL/SKIPPED once it
ends. This keeps the agent's tool calls short even when a step takes days. Finished work is
kept, so after a FAIL, fixing the cause and running the skill again continues where it
stopped. To force a fresh run of a finished skill, delete its `repo/results/NN-name.json`.
Set `PIPELINE_FOREGROUND=1` to run everything in the foreground instead (not under ADK:
long skills would then hit the executor timeout).

## What has been tested, and what you must check

All 17 skills were run end to end through ADK 2.13's own skill loader and script executor
(`load_skills_from_dir` + `UnsafeLocalCodeExecutor`), on a synthetic genome: a 300 kb region
of chr22, simulated reads, a mini panel, stand-in ARG/TRACE/Beagle programs and planted
archaic segments. Earlier rounds also covered all three input types (FASTQ pair, GRCh38 CRAM,
non-`chr` BAM). The pipeline recovered the planted segments, labels and genes; a wrong
starting folder and a failing skill both return a clear FAIL in the JSON.
The final round ran in this layout: the agent started in a working directory holding only
`.agent/skills/` and `repo/`, with no `PIPELINE_ROOT`. All output landed in `repo/`, and a
`config.env` placed in the working directory instead of `repo/` was correctly ignored.
Skill 10 was then tested with the **real Relate 1.2.4 binaries**: input preparation and
polarisation, the parallel build, population-size recalibration, and conversion to tskit, all
through ADK with no `.venv` on the search path. The converted trees load in tskit, the user's
haplotypes are the last two sample nodes as skill 08 assumes, and an interrupted run resumes at
the right stage. The synthetic genotypes are random, so this checks that the steps work, not how
many archaic segments Relate lets TRACE find.
Skills 09, 11 and 14 were then tested with the **real TRACE** (installed from its GitHub
repository): all three of its commands, at both time cutoffs (t = 15,000 and t = 31,500), with
the resulting segments flowing through labelling, gene annotation and the report. TRACE's own
example data reproduces its documented output.
It has **not** run against the real Beagle or the download sites, which were unreachable from
my sandbox, nor with a live model driving the calls. Check these first, on the chr22 pilot:

| Item | Where | Why |
|---|---|---|
| Accessibility mask | `TRACE_INCLUDE_REGIONS` | Empty by default, so poorly mappable regions are kept; the paper used the 1000 Genomes strict mask (needs bedtools) |
| Posterior threshold | `TRACE_POSTERIOR` | TRACE's own default (0.9); the paper's value is in its supplementary text |
| Relate parameters | `RELATE_MU`, `RELATE_N` | `RELATE_N` is the HAPLOID Ne (2x diploid); defaults are Relate's own documented example values |
| Mappability mask | `RELATE_MASK` | Optional but recommended for real data; without it, poorly mappable regions are kept |
| SINGER options (with `ARG_METHOD=singer`) | `SINGER_CMD_TEMPLATE`, `SINGER_CONVERT_TEMPLATE` | Written from SINGER's documented usage; compare with `singer_master -h` |
| SINGER folder | `SINGER_DIR` | Must be a versioned release folder; `releases/` itself holds stale loose copies of `singer` and `convert_to_tskit` |
| Posterior samples merged | `SINGER_MERGE_SAMPLES` | How many whole-chromosome ARGs TRACE averages over; more is better and slower |
| Haplotype node IDs | skill 08 warning | Assumes the user's haplotypes are the last two sample nodes |
| Source labelling rule | `LABEL_DELTA` | Simplified version of supplementary S4.2 |
| Download URLs | `config.env.example` defaults | Beagle's jar name changes per release; others may move |

## Scale

A whole genome needs roughly 300–500 GB of free disk with `ARG_METHOD=relate`. With
`ARG_METHOD=singer` it needs far more than that unless the windows are pruned: see
**Disk space with SINGER** below. Alignment takes about a day at 30x
on 8 threads. Building the genealogies is the slowest step: with Relate, plan on hours per
large chromosome; with SINGER, days. Use a cloud machine with many cores for the full 1–22 run.

Results are research output on a single genome with a method of limited recall: in the paper's
simulations TRACE recovered under 10% of true archaic segments from Relate genealogies and about
50% from SINGER, so totals are underestimates either way. A segment overlapping a gene says nothing about the gene's function.
