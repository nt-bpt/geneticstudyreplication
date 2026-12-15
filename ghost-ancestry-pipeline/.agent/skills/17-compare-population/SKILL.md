---
name: 17-compare-population
description: run TRACE over panel genomes of one population for comparison (optional)
---

#  17-compare-population Skill

SKILL 17 — Run TRACE over the panel genomes of one 1000 Genomes population, so the user's archaic total can be compared with people of known ancestry.

Expected workflow:

1. Call `run_skill_script` with `skill_name` set to `17-compare-population` and `file_path` set to `scripts/17-compare-population.py`. Pass no other arguments. The tool result's `stdout` is a JSON object (the same content is saved in `results/17-compare-population.json`).
2. Read that JSON. `status` is OK, WARN, FAIL, SKIPPED or RUNNING; `verdict` is the one-line finding; `metrics` holds the numbers; `warnings` lists anything to mention in the report. On a failed command the verdict ends with the last lines of the log.
3. RUNNING means the work continues in the background. Wait (at least 30 minutes), then call this skill again the same way to check progress. Never start the next skill while this one is RUNNING.
4. Only continue to the next skill when `status` is OK, WARN or SKIPPED. On FAIL, apply the fix below and run this skill again.

General expectations:

The script finds the repo folder (next to .agent/skills in your working directory) by itself; all paths below are relative to repo/.

This skill can take many hours. It reuses the TRACE extraction from 11-run-trace, so only the per-haplotype inference runs, but that scales with the number of genomes: 20 genomes is 40 haplotypes against the user's 2. The tool call itself returns within seconds.

This compares TOTAL archaic sequence, not the per-label breakdown: 13-label-segments is not rerun for the comparison genomes.

A single genome's total is noisy. Report the median and range of the comparison group, not just whether the user is above or below it.

Outputs:

work/compare/<POP>_totals.tsv
results/17-compare-population.json

If it fails:

- COMPARE_POPULATION is not set: the skill returns SKIPPED and nothing is run. Set it in repo/config.env to a population code such as GBR.
- no <POP> genomes in this cohort: the population must be one of COHORT_POPS, because only those genomes are in the ARG.
- 11-run-trace has not run: run the skills in order up to 11 first.
- cannot find the repo folder: ask the user to start the agent from the working directory that contains .agent/skills/ and repo/.

This is the last skill.
