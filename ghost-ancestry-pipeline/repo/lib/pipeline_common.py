"""Shared helpers for the ghost-ancestry pipeline skills.

Every skill script imports this module (a copy sits next to each script).
It uses only the Python standard library, so it runs on Python 3.8+.

Conventions
-----------
* Folder layout: the agent's working directory holds .agent/skills/ (the
  skills) and repo/ (everything else). ROOT is that repo/ folder: repo/config.env,
  results/, logs/, work/, data/ and tools/ all live under it.
* ADK runs each skill script inside a temporary copy of the skill folder that
  is deleted afterwards, so the script's own location says nothing about
  where repo/ is. repo/ is found from PIPELINE_ROOT if set, else as repo/
  inside the agent's working directory ($PWD) or one of its parents
  (see find_root below).
* Settings come from repo/config.env only.
* Each skill writes results/<skill>.json and logs/<skill>.log.
* status is one of OK, WARN, FAIL, SKIPPED (plus RUNNING for long skills
  that work in the background).
"""
from __future__ import annotations

import bisect
import gzip
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import time
import traceback
import urllib.request
import zipfile
from pathlib import Path

# The agent framework activates .venv only for the skill's own Python process.
# Commands this pipeline starts through the shell (SINGER's convert_to_tskit,
# CrossMap, TRACE) would otherwise find the system python3 and miss packages.
# Put this Python's bin folder first on PATH for every child process.
_PY_BIN = str(Path(sys.executable).parent)  # not resolved: keep .venv/bin, not the system bin
if os.environ.get("PATH", "").split(os.pathsep)[:1] != [_PY_BIN]:
    os.environ["PATH"] = _PY_BIN + os.pathsep + os.environ.get("PATH", "")
if sys.prefix != sys.base_prefix:
    os.environ.setdefault("VIRTUAL_ENV", sys.prefix)


REPO_DIR = "repo"
SKILLS_DIR = Path(".agent") / "skills"


def find_root():
    """Return (repo folder, how it was found), or (None, reason)."""
    if os.environ.get("PIPELINE_ROOT"):
        p = Path(os.environ["PIPELINE_ROOT"]).expanduser().resolve()
        return (p, "PIPELINE_ROOT") if p.is_dir() else (None, f"PIPELINE_ROOT={p} is not a folder")
    bases = []
    if os.environ.get("PWD"):
        bases.append((Path(os.environ["PWD"]), "working directory ($PWD)"))
    bases.append((Path(os.getcwd()), "current directory"))
    # 1st choice: a folder holding both .agent/skills and repo (the agent's working dir)
    for base, how in bases:
        for d in [base, *base.parents]:
            if (d / REPO_DIR).is_dir() and (d / SKILLS_DIR).is_dir():
                return (d / REPO_DIR).resolve(), how
    # 2nd choice: a repo/ folder directly inside the working directory
    for base, how in bases:
        if (base / REPO_DIR).is_dir():
            return (base / REPO_DIR).resolve(), how
    return None, "no repo/ folder found"


_FOUND_ROOT, ROOT_SOURCE = find_root()
_BASE = Path(os.environ.get("PWD") or os.getcwd())
ROOT = _FOUND_ROOT or (_BASE / REPO_DIR)

# Every skill folder carries its own copy of this file. If only some folders are
# replaced during an update, skills disagree about what the library provides and
# the symptom appears far from the cause, so each result records this version and
# require() refuses to build on results from a different one.
PIPELINE_VERSION = "2026-11-20b"
RESULTS = ROOT / "results"
LOGS = ROOT / "logs"
DONE_STATUSES = ("OK", "WARN", "SKIPPED")

# --------------------------------------------------------------------------
# Defaults. Every key can be overridden in repo/config.env.
# --------------------------------------------------------------------------
DEFAULTS = {
    # input: set FASTQ_R1 + FASTQ_R2, OR INPUT_FILE (.cram / .bam)
    "FASTQ_R1": "", "FASTQ_R2": "", "INPUT_FILE": "", "INPUT_REFERENCE": "",
    "SAMPLE_NAME": "ME",
    # scope and resources
    "CHROMOSOMES": "22", "THREADS": "8", "MEMORY_GB": "16",
    "DATA_DIR": "data", "WORK_DIR": "work", "TOOLS_DIR": "tools",
    "MIN_FREE_GB": "100",
    # reference genome (GRCh38, chr-prefixed, same build as the 1000G panel)
    "REFERENCE_FASTA": "",
    # Each *_URL may list several whitespace-separated mirrors; the first that
    # works is used. Only EMBL-EBI is set as a default, because those are the
    # locations the data's own paper gives for these files, and it cites them
    # over http -- this host serves FTP and HTTP, not HTTPS. The panel lists
    # the ftp:// copy as a second mirror, which also avoids HTTP inspection on
    # networks that truncate large responses. The NCBI and AWS copies use a
    # different layout and mainly carry the CRAM alignments, so confirm a
    # mirror's path before adding it; see README.md.
    "REFERENCE_URL": "http://ftp.1000genomes.ebi.ac.uk/vol1/ftp/technical/reference/"
                     "GRCh38_reference_genome/GRCh38_full_analysis_set_plus_decoy_hla.fa",
    "ALIGNER": "bwa",
    # variant calling
    "MIN_DP": "8", "MAX_DP_FACTOR": "2.5", "MIN_MEAN_DEPTH": "10",
    # 1000 Genomes phased panel and cohort
    "PANEL_URL_TEMPLATE": "http://ftp.1000genomes.ebi.ac.uk/vol1/ftp/data_collections/"
                          "1000G_2504_high_coverage/working/20220422_3202_phased_SNV_INDEL_SV/"
                          "1kGP_high_coverage_Illumina.{chrom}.filtered.SNV_INDEL_SV_phased_panel.vcf.gz"
                          " ftp://ftp.1000genomes.ebi.ac.uk/vol1/ftp/data_collections/"
                          "1000G_2504_high_coverage/working/20220422_3202_phased_SNV_INDEL_SV/"
                          "1kGP_high_coverage_Illumina.{chrom}.filtered.SNV_INDEL_SV_phased_panel.vcf.gz",
    "PANEL_SAMPLES_URL": "http://ftp.1000genomes.ebi.ac.uk/vol1/ftp/data_collections/"
                         "1000G_2504_high_coverage/20130606_g1k_3202_samples_ped_population.txt",
    "COHORT_POPS": "GBR YRI",
    "GENETIC_MAP_URL": "https://bochet.gcc.biostat.washington.edu/beagle/genetic_maps/plink.GRCh38.map.zip",
    # phasing
    "JAVA": "java", "BEAGLE_JAR": "",
    "BEAGLE_URL": "https://faculty.washington.edu/browning/beagle/beagle.27Feb25.75f.jar",
    # ARG inference: relate (default) or singer
    "ARG_METHOD": "relate",
    "RELATE_DIR": "", "RELATE_MU": "1.25e-8", "RELATE_N": "30000", "RELATE_SEED": "1",
    "RELATE_MASK": "", "RELATE_POPSIZE": "1", "RELATE_POPSIZE_ITER": "5",
    # SINGER (ARG inference, ARG_METHOD=singer)
    "SINGER_DIR": "", "SINGER_MERGE_SAMPLES": "20", "SINGER_TRACE_WINDOW_BP": "1000",
    "SINGER_NE": "2e4", "SINGER_MU": "1.25e-8", "SINGER_RATIO": "1",
    "SINGER_POLAR": "0.99",      # the paper's value; singer_master defaults to 0.5
    "SINGER_WINDOW_BP": "1000000", "SINGER_MIN_SITES": "100",
    "SINGER_N_SAMPLES": "100", "SINGER_THIN": "20", "SINGER_JOBS": "4",
    "SINGER_USE_SAMPLE": "last", "SINGER_PRUNE_WINDOWS": "1",
    "SINGER_CMD_TEMPLATE": "{singer_dir}/singer_master -Ne {ne} -m {mu} -ratio {ratio} "
                           "-vcf {vcf_prefix} -output {out_prefix} -start {start} -end {end} "
                           "-n {n_samples} -thin {thin} -polar {polar}",
    # Only the last posterior sample is converted. The per-window tree
    # sequences are never read again -- merging works from the nodes/branches/
    # muts text files and TRACE reads the merged whole-chromosome ARGs -- so
    # converting all of them wrote hundreds of gigabytes and hours of CPU for
    # one file's worth of use, which is to prove that tskit accepts SINGER's
    # output. To convert every sample anyway, set the full template in
    # repo/config.env with -start 0 -end {last_sample}.
    # convert_to_tskit loops over range(start, end), so -end is EXCLUSIVE:
    # -start 99 -end 99 converts nothing at all.
    "SINGER_CONVERT_TEMPLATE": "{singer_dir}/convert_to_tskit -input {out_prefix} "
                               "-output {out_prefix} -start {last_sample} "
                               "-end {n_samples} -step 1",
    # TRACE
    "TRACE_SOFTWARE_RECORD": "21541833", "TRACE_PIPELINE_RECORD": "20213447",
    "TRACE_DATA_RECORD": "19685110",
    "TRACE_POSTERIOR": "0.9", "TRACE_SEED": "42", "TRACE_INCLUDE_REGIONS": "",
    "TRACE_T_GHOST": "15000", "TRACE_T_SUPER": "31500",
    "MIN_SEG_KB": "50", "MIN_SEG_CM": "0.05",
    "SUPER_MIN_SEG_KB": "10", "SUPER_MIN_SEG_CM": "0.01",
    # archaic genomes (hg19) for source labelling
    "ARCHAIC_GENOMES": "NEA_ALTAI NEA_VINDIJA NEA_CHAGYRSKAYA DEN_ALTAI",
    "ARCHAIC_URL_NEA_ALTAI": "http://cdna.eva.mpg.de/neandertal/Vindija/VCF/Altai/chr{n}_mq25_mapab100.vcf.gz",
    "ARCHAIC_URL_NEA_VINDIJA": "http://cdna.eva.mpg.de/neandertal/Vindija/VCF/Vindija33.19/chr{n}_mq25_mapab100.vcf.gz",
    "ARCHAIC_URL_NEA_CHAGYRSKAYA": "http://ftp.eva.mpg.de/neandertal/Chagyrskaya/VCF/chr{n}.noRB.vcf.gz",
    "ARCHAIC_URL_DEN_ALTAI": "http://cdna.eva.mpg.de/neandertal/Vindija/VCF/Denisova/chr{n}_mq25_mapab100.vcf.gz",
    "CHAIN_URL": "https://hgdownload.soe.ucsc.edu/goldenPath/hg38/liftOver/hg38ToHg19.over.chain.gz",
    "ANCESTRAL_URL": "https://ftp.ensembl.org/pub/release-112/fasta/ancestral_alleles/"
                     "homo_sapiens_ancestor_GRCh38.tar.gz",
    "ANCESTRAL_ALLOW_LOWCONF": "0",
    "LABEL_DELTA": "0.15", "MIN_DERIVED_SITES": "30",
    # Rule Group 1 of supplementary S4.2. "affinity" restores the old
    # difference-of-affinities rule, which mislabels segments matching both.
    "LABEL_RULE": "paper", "MIN_ARCHAIC_SITES": "10", "SUPER_MAX_AFFINITY": "0.25",
    # annotation
    "GENCODE_URL": "https://ftp.ebi.ac.uk/pub/databases/gencode/Gencode_human/release_47/"
                   "gencode.v47.basic.annotation.gtf.gz",
}

# How to install the command-line tools (no conda needed).
INSTALL_TOOLS = ("on Debian/Ubuntu: sudo apt install samtools bcftools tabix bwa curl; "
                 "on Fedora: sudo dnf install samtools bcftools htslib-tools bwa curl; "
                 "on macOS: brew install samtools bcftools htslib bwa")
INSTALL_JAVA = ("on Debian/Ubuntu: sudo apt install default-jre; on Fedora: sudo dnf install "
                "java-21-openjdk; on macOS: brew install openjdk")
MIN_TOOL_VERSION = (1, 13)  # samtools / bcftools

# Genes named in the paper's main text, with where they were mentioned.
PAPER_GENES = {
    "CSMD1": "ghost ancestry high-frequency peak (main text)",
    "RBFOX1": "ghost ancestry high-frequency peak (main text)",
    "CSNK2A2IP": "ghost peak ~20% in chr3 Neanderthal desert (fig. S40)",
    "RNF39": "super-archaic tract >70% in MHC (Fig. 4B)",
    "PPP1R11": "super-archaic tract >70% in MHC (Fig. 4B)",
    "POLR1H": "super-archaic tract >70% in MHC (Fig. 4B)",
    "CYP24A1": "super-archaic tract, vitamin D degradation (fig. S54)",
}
for _g in ("BCAP29 NRCAM IMMP2L IFRD1 THAP5 FOXP2 TFEC TES KCND2 TSPAN12 ING3 "
           "FAM3C FEZF1 TAS2R16 IQUB NDUFA5 FSCN3 IMPDH1").split():
    PAPER_GENES.setdefault(_g, "chr7 archaic desert with 13.3% ghost peak (Fig. 3B)")

# Genes with a documented neurodevelopmental role in the wider literature
# (NOT a claim made by the paper itself).
NEURO_LITERATURE_GENES = {"FOXP2", "RBFOX1", "NRCAM", "IMMP2L", "KCND2", "FEZF1", "CSMD1"}


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------
def find_config():
    c = ROOT / "config.env"  # ROOT is repo/, so this is repo/config.env only
    return c.resolve() if c.is_file() else None


def parse_env(path):
    out = {}
    for raw in Path(path).read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key, val = key.strip(), val.strip()
        if val[:1] in ("'", '"'):
            q = val[0]
            end = val.find(q, 1)
            val = val[1:end] if end > 0 else val[1:]
        else:
            val = re.sub(r"(^|\s+)#.*$", "", val).strip()
        out[key] = val
    return out


# Paths in config.env are relative to repo/. A value written relative to the
# working directory instead ("repo/work") would otherwise become repo/repo/work.
_REPO_PREFIXES = ("./repo/", "repo/")
_REPO_TOKEN = re.compile(r"(^|[\s'\"=])(?:\./)?repo/")


def strip_repo_prefix(value, key=None, record=None):
    v = value.replace("\\", "/")
    for pre in _REPO_PREFIXES:
        if v.startswith(pre):
            if record is not None and key:
                record[key] = value
            return v[len(pre):] or "."
    if v in ("repo", "./repo"):
        if record is not None and key:
            record[key] = value
        return "."
    return value


class Config:
    def __init__(self):
        self.file = find_config()
        self.repo_prefixed = {}  # settings written as repo/... (relative to the working dir)
        self.values = dict(DEFAULTS)
        if self.file:
            self.values.update(parse_env(self.file))

    def get(self, key, default=""):
        v = self.values.get(key, default)
        return default if v is None else str(v)

    def int(self, key):
        return int(float(self.get(key)))

    def float(self, key):
        return float(self.get(key))

    def list(self, key):
        return [x for x in re.split(r"[\s,]+", self.get(key)) if x]

    def path(self, key):
        v = self.get(key)
        if not v:
            return None
        p = Path(os.path.expandvars(v)).expanduser()
        if not p.is_absolute():
            p = Path(strip_repo_prefix(str(p), key, self.repo_prefixed))
        return (p if p.is_absolute() else ROOT / p).resolve()

    def template(self, key):
        """A command template with any "repo/..." path tokens made relative to repo/.
        Commands run from repo/, so relative paths in templates resolve there."""
        t = self.get(key)
        fixed = _REPO_TOKEN.sub(r"\1", t)
        if fixed != t:
            self.repo_prefixed[key] = t
        return fixed

    def chromosomes(self):
        out = []
        for part in self.list("CHROMOSOMES"):
            part = part.replace("chr", "")
            if "-" in part:
                a, b = part.split("-", 1)
                out += [str(i) for i in range(int(a), int(b) + 1)]
            else:
                out.append(part)
        seen, res = set(), []
        for c in out:
            name = "chr" + c
            if name not in seen:
                seen.add(name)
                res.append(name)
        return res

    def dir(self, key):
        p = self.path(key)
        p.mkdir(parents=True, exist_ok=True)
        return p


def chrom_number(chrom):
    return chrom[3:] if chrom.startswith("chr") else chrom


# --------------------------------------------------------------------------
# Step object: logging, commands, result JSON
# --------------------------------------------------------------------------
class StepError(Exception):
    pass


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, default=str))
    tmp.replace(path)


def read_json(path):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return None


def prev_result(name):
    return read_json(RESULTS / f"{name}.json")


class Step:
    def __init__(self, name, worker=False):
        self.name = name
        self.worker = worker
        RESULTS.mkdir(parents=True, exist_ok=True)
        LOGS.mkdir(parents=True, exist_ok=True)
        self.cfg = Config()
        self.log_path = LOGS / f"{name}.log"
        self.json_path = RESULTS / f"{name}.json"
        self.metrics, self.warnings, self.outputs, self.extra = {}, [], [], {}
        self.t0 = time.time()
        self._fh = open(self.log_path, "a", buffering=1)
        self.log(f"===== {name} start {time.strftime('%Y-%m-%d %H:%M:%S')} "
                 f"root={ROOT} config={self.cfg.file}")

    # logging -------------------------------------------------------------
    def log(self, msg, echo=False):
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        self._fh.write(line + "\n")
        self._fh.flush()
        if echo and not self.worker:
            print(line, flush=True)

    def progress(self, msg):
        self.log("PROGRESS: " + msg)

    def warn(self, msg):
        if msg not in self.warnings:
            self.warnings.append(msg)
        self.log("WARNING: " + msg)

    def fail(self, msg):
        raise StepError(msg)

    def tail(self, n=8):
        try:
            lines = [l for l in self.log_path.read_text(errors="replace").splitlines() if l.strip()]
            return " | ".join(lines[-n:])
        except Exception:
            return ""

    # commands ------------------------------------------------------------
    @staticmethod
    def _args(cmd):
        if isinstance(cmd, (list, tuple)):
            args = [str(c) for c in cmd]
            return args, " ".join(shlex.quote(a) for a in args)
        return ["bash", "-o", "pipefail", "-c", cmd], cmd

    def run(self, cmd, stdout=None, cwd=None, check=True, log_path=None):
        """Run a command. stderr (and stdout unless redirected) go to the log."""
        args, shown = self._args(cmd)
        self.log("$ " + shown, echo=False)
        self._fh.flush()
        target_log = open(log_path, "a") if log_path else self._fh
        out_fh = open(stdout, "wb") if stdout else target_log
        try:
            p = subprocess.run(args, stdout=out_fh, stderr=target_log, cwd=cwd)
        finally:
            if stdout:
                out_fh.close()
            if log_path:
                target_log.close()
        if check and p.returncode != 0:
            where = f" (see {log_path})" if log_path else ""
            # quote the program's own output (its log file), not the pipeline log
            last = tail_file(log_path) if log_path else self.tail()
            raise StepError(f"command failed (exit {p.returncode}{exit_hint(p.returncode)}){where}: "
                            f"{shown[:300]} -- last log lines: {last or '(the program printed nothing)'}")
        return p.returncode

    def capture(self, cmd, check=True):
        args, shown = self._args(cmd)
        self.log("$ " + shown, echo=False)
        self._fh.flush()
        p = subprocess.run(args, stdout=subprocess.PIPE, stderr=self._fh, text=True,
                           errors="replace")
        if check and p.returncode != 0:
            raise StepError(f"command failed (exit {p.returncode}): {shown[:300]} "
                            f"-- last log lines: {self.tail()}")
        return p.stdout

    # result --------------------------------------------------------------
    def finish(self, status, verdict):
        data = {
            "skill": self.name, "status": status, "verdict": verdict,
            "metrics": self.metrics, "warnings": self.warnings,
            "outputs": [rel(o) for o in self.outputs],
            "log": rel(self.log_path),
            "pipeline_version": PIPELINE_VERSION,
            "elapsed_seconds": round(time.time() - self.t0, 1),
            "finished": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        data.update(self.extra)
        write_json(self.json_path, data)
        self.log(f"===== {self.name} {status}: {verdict}")
        if not self.worker:
            print(json.dumps(data, indent=1, default=str), flush=True)
        self._fh.close()
        return data


def is_python_script(path):
    try:
        with open(path, "rb") as f:
            first = f.readline(200)
        return first.startswith(b"#!") and b"python" in first
    except OSError:
        return False


def use_own_python(cmd):
    """If a command starts with a Python script (e.g. SINGER's convert_to_tskit),
    run it with this pipeline's Python. Its "#!/usr/bin/env python3" line could
    otherwise pick a different Python that lacks the needed packages (tskit)."""
    parts = shlex.split(cmd)
    if parts and is_python_script(parts[0]):
        return shlex.quote(sys.executable) + " " + cmd
    return cmd


def missing_modules(*names):
    """Modules that this pipeline's Python cannot import."""
    import importlib.util
    return [n for n in names if importlib.util.find_spec(n) is None]


ATTEMPT_MARK = "===== attempt started "


def ancestral_fasta(step, chrom):
    """Path to the Ensembl ancestral-allele FASTA for one chromosome (downloaded once)."""
    cfg = step.cfg
    n = chrom_number(chrom)
    url = cfg.get("ANCESTRAL_URL")
    adir = data(cfg, "ancestral", "x").parent
    fa = next(adir.rglob(f"*ancestor_{n}.fa"), None)
    if not fa:
        tarp = download(step, url, data(cfg, "ancestral", url_name(url)))
        extract(step, tarp, adir, members=[f"_ancestor_{n}.fa"])
        fa = next(adir.rglob(f"*ancestor_{n}.fa"), None)
        if not fa:
            step.fail(f"no ancestral FASTA for {chrom} inside {rel(tarp)}")
    return fa


def tail_file(path, n=8):
    """Last lines of a log, counting only the newest attempt."""
    try:
        lines = [l.strip() for l in Path(path).read_text(errors="replace").splitlines() if l.strip()]
        starts = [i for i, l in enumerate(lines) if l.startswith(ATTEMPT_MARK)]
        if starts:
            lines = lines[starts[-1] + 1:]
        return " | ".join(lines[-n:])
    except Exception:
        return ""


def exit_hint(code):
    """Plain meaning of common exit codes."""
    if code in (-9, 137):
        return ": killed, usually out of memory; lower SINGER_JOBS or THREADS"
    if code in (-11, 139):
        return ": crashed (segmentation fault), often bad or unexpected input"
    if code in (-6, 134):
        return ": aborted, often an internal check in the program failed"
    if code == 127:
        return ": program or a program it calls was not found"
    if code == 126:
        return ": file is not executable (check permissions, or wrong platform)"
    if code < 0:
        return f": stopped by signal {-code}"
    return ""


def rel(p):
    try:
        return str(Path(p).resolve().relative_to(ROOT))
    except Exception:
        return str(p)


# --------------------------------------------------------------------------
# Running a skill (foreground or background)
# --------------------------------------------------------------------------
def _execute(name, work, worker):
    step = Step(name, worker=worker)
    try:
        status, verdict = work(step)
    except StepError as e:
        status, verdict = "FAIL", str(e)
    except KeyboardInterrupt:
        status, verdict = "FAIL", "interrupted"
    except Exception as e:  # noqa: BLE001
        step.log(traceback.format_exc(), echo=False)
        status, verdict = "FAIL", f"unexpected error {type(e).__name__}: {e} (traceback in log)"
    if status == "WARN" and not step.warnings:
        status = "OK"
    if status == "OK" and step.warnings:
        status = "WARN"
    step.finish(status, verdict)
    if worker:
        try:
            (LOGS / f"{name}.pid").unlink()
        except FileNotFoundError:
            pass
    # Always exit 0: the status is in the JSON. A non-zero exit makes ADK treat
    # the call as a tool error and can hide the JSON from the agent.


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:  # treat zombies as dead
        st = Path(f"/proc/{pid}/stat").read_text().split()
        if len(st) > 2 and st[2] == "Z":
            return False
    except Exception:
        pass
    return True


def _disk_progress(name):
    """What is finished according to the files themselves, not the log.

    A progress line can go missing for reasons that have nothing to do with the
    work: the log was replaced after the worker opened it, so its writes go to
    an unlinked inode; the folder was remapped; a container was restarted. The
    markers on disk cannot lie in that way, so the long skills report them.
    """
    marker = {"10-build-arg": ("arg", "*/w*/DONE", "windows")}.get(name)
    if not marker:
        return None
    sub, pattern, unit = marker
    try:
        n = sum(1 for _ in (Config().path("WORK_DIR") / sub).glob(pattern))
    except Exception:
        return None
    return f"{n:,} {unit} finished, counted on disk" if n else None


def _last_progress(name):
    try:
        lines = (LOGS / f"{name}.log").read_text(errors="replace").splitlines()
    except Exception:
        lines = []
    start = 0
    for i, l in enumerate(lines):
        if f"===== {name} start" in l:
            start = i
    for l in reversed(lines[start:]):
        if "PROGRESS:" in l:
            return l.split("PROGRESS:", 1)[1].strip()
    # nothing in the log: say what the files say, and that the log is silent
    disk = _disk_progress(name)
    return f"nothing logged since the worker started, but {disk}" if disk else "none yet"


def _controller(name, script):
    RESULTS.mkdir(parents=True, exist_ok=True)
    LOGS.mkdir(parents=True, exist_ok=True)
    jpath, ppath = RESULTS / f"{name}.json", LOGS / f"{name}.pid"
    prev = read_json(jpath) or {}
    status = prev.get("status")
    pid = None
    if ppath.exists():
        try:
            pid = int(ppath.read_text().strip())
        except ValueError:
            pid = None

    def emit(data, code=0):
        write_json(jpath, data)
        print(json.dumps(data, indent=1, default=str), flush=True)
        sys.exit(0)

    if status in DONE_STATUSES:
        prev["note"] = (f"already finished. To force a fresh run delete results/{name}.json "
                        "and run this skill again.")
        print(json.dumps(prev, indent=1, default=str), flush=True)
        sys.exit(0)

    if pid and _pid_alive(pid):
        started = prev.get("started", time.time())
        hours = (time.time() - started) / 3600
        prev.update({"skill": name, "status": "RUNNING",
                     "verdict": f"still running in the background (pid {pid}, {hours:.1f} h so far). "
                                f"Last progress: {_last_progress(name)}"})
        emit(prev)

    if status == "RUNNING":
        prev.update({"status": "FAIL", "reported": True,
                     "verdict": "the background worker stopped without finishing (killed, machine "
                                "restarted, or out of memory). Check the log, then run this skill "
                                "again to resume; finished parts are kept."})
        try:
            ppath.unlink()
        except FileNotFoundError:
            pass
        emit(prev, 1)

    if status == "FAIL" and not prev.get("reported"):
        prev["reported"] = True
        emit(prev, 1)

    # start (or restart) a background worker
    data = {"skill": name, "status": "RUNNING", "started": time.time(),
            "verdict": "started in the background. This skill takes a long time; run it "
                       "again later to check progress. Do not start the next skill yet.",
            "metrics": {}, "warnings": [], "log": rel(LOGS / f"{name}.log")}
    write_json(jpath, data)
    # ADK deletes the folder this script runs from as soon as the call returns,
    # so the worker runs from a persistent copy inside the pipeline folder.
    runtime = ROOT / ".skill_runtime" / name
    shutil.rmtree(runtime, ignore_errors=True)
    shutil.copytree(Path(script).resolve().parent, runtime,
                    ignore=shutil.ignore_patterns("__pycache__"))
    worker_script = runtime / Path(script).name
    env = dict(os.environ, PIPELINE_ROOT=str(ROOT))
    with open(LOGS / f"{name}.log", "a") as errlog:
        p = subprocess.Popen([sys.executable, str(worker_script), "--worker"],
                             cwd=str(ROOT), env=env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=errlog, start_new_session=True)
    ppath.write_text(str(p.pid))
    data["verdict"] = f"started in the background (pid {p.pid}). " + data["verdict"].split(". ", 1)[1]
    emit(data)


def _root_problem():
    if _FOUND_ROOT is not None:
        return None
    return (f"cannot find the repo folder ({ROOT_SOURCE}; looked for repo/ next to "
            f".agent/skills/ from {_BASE}). Ask the user to start the agent from the "
            "working directory that contains .agent/skills/ and repo/, or to set the "
            "PIPELINE_ROOT environment variable to the repo folder.")


def run_step(name, work, background=False):
    """Entry point used by every skill script."""
    script = sys._getframe(1).f_globals.get("__file__") or sys.argv[0]
    problem = _root_problem()
    if problem:
        print(json.dumps({"skill": name, "status": "FAIL", "verdict": problem,
                          "metrics": {"root_tried": str(ROOT), "root_source": ROOT_SOURCE},
                          "warnings": []}, indent=1), flush=True)
        sys.exit(0)
    worker = "--worker" in sys.argv
    if background and not worker and os.environ.get("PIPELINE_FOREGROUND") != "1":
        _controller(name, script)
    else:
        _execute(name, work, worker=worker)


# --------------------------------------------------------------------------
# Results of earlier skills
# --------------------------------------------------------------------------
def require(step, *names):
    out, older = {}, []
    for n in names:
        r = prev_result(n)
        if not r:
            step.fail(f"skill {n} has not been run yet. Run {n} first.")
        if r.get("status") not in DONE_STATUSES:
            step.fail(f"skill {n} has status {r.get('status')}. Finish {n} before this skill.")
        v = r.get("pipeline_version")
        if v and v != PIPELINE_VERSION:
            step.fail(
                f"skill {n} ran under pipeline version {v}, but this skill is version "
                f"{PIPELINE_VERSION}. The skill folders are from different releases, which "
                "happens when only some of them are replaced during an update. Ask the user to "
                "replace the whole .agent/skills folder with one release, delete the "
                f"results/*.json files for skills from {v}, and start again from the first "
                "skill that needs rerunning.")
        if not v:
            older.append(n)
        out[n] = r
    if older:
        step.warn(f"results for {', '.join(older)} were produced before this pipeline recorded "
                  "its version, so they may come from an older release. If anything downstream "
                  "looks wrong, rerun those skills.")
    return out


def metric(name, key, default=None):
    r = prev_result(name) or {}
    return (r.get("metrics") or {}).get(key, default)


# --------------------------------------------------------------------------
# Files, downloads, tools
# --------------------------------------------------------------------------
def have(tool):
    return shutil.which(tool) is not None


def free_gb(path):
    p = Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    return shutil.disk_usage(p).free / 1e9


def nonempty(path):
    p = Path(path)
    return p.exists() and p.stat().st_size > 0


def url_list(value):
    """A *_URL setting may hold several whitespace-separated mirrors."""
    return [u for u in str(value).split() if u]


def url_name(value):
    """Local file name for a URL setting, taken from the first mirror."""
    urls = url_list(value)
    if not urls:
        return "download"
    return urls[0].rstrip("/").rsplit("/", 1)[-1] or "download"


def url_suffix(value, suffix):
    """Append a suffix to every mirror, e.g. to fetch each one's .tbi index."""
    return " ".join(u + suffix for u in url_list(value))


def verify_file(path, name=None):
    """Is this a complete, readable archive? Returns (ok, reason).

    A download can finish and still be wrong: a proxy can cut a large transfer
    short, and resuming onto a partial file that is already corrupt only makes
    it longer. Compressed formats carry their own integrity check, so use it.

    `name` chooses which check to apply and defaults to the file's own name.
    Pass the final name when testing a temporary file: a ".part" suffix would
    otherwise match no format and every check would be skipped.
    """
    path = Path(path)
    name = (name or path.name).lower()
    if name.endswith((".gz", ".bgz", ".tgz")):
        if have("gzip"):
            # through stdin, so the temporary file's suffix cannot confuse gzip
            with open(path, "rb") as fh:
                r = subprocess.run(["gzip", "-t"], stdin=fh,
                                   capture_output=True, text=True)
            if r.returncode != 0:
                return False, (r.stderr or r.stdout or "gzip reports the file is damaged").strip()
        else:
            try:
                with gzip.open(path, "rb") as f:
                    while f.read(1 << 22):
                        pass
            except Exception as e:  # noqa: BLE001
                return False, f"{type(e).__name__}: {e}"
    elif name.endswith((".zip", ".jar")):
        try:
            with zipfile.ZipFile(path) as z:
                bad = z.testzip()
            if bad:
                return False, f"damaged member {bad}"
        except Exception as e:  # noqa: BLE001
            return False, f"{type(e).__name__}: {e}"
    return True, ""


def _fetch_one(step, url, part):
    """One attempt at one URL, resuming a partial file where the tool allows."""
    if url.startswith("s3://"):
        if not have("aws"):
            raise StepError("the AWS CLI is needed for an s3:// URL: pip install awscli")
        step.run(["aws", "s3", "cp", "--no-sign-request", "--only-show-errors",
                  url, str(part)])
    elif have("curl"):
        step.run(["curl", "-fL", "--retry", "5", "--retry-delay", "15", "-C", "-",
                  "--connect-timeout", "60", "-sS", "-o", str(part), url])
    elif have("wget"):
        step.run(["wget", "-c", "-q", "-O", str(part), url])
    else:
        with urllib.request.urlopen(url) as r, open(part, "wb") as f:
            shutil.copyfileobj(r, f, 1 << 20)
    if not nonempty(part):
        raise StepError(f"download produced an empty file: {url}")


def download(step, url, dest):
    """Download to dest, trying each mirror in turn.

    `url` may be several whitespace-separated URLs. The first that works wins;
    http(s), ftp and s3:// (via the AWS CLI, unsigned) are all accepted. Large
    reference files come from hosts that are regularly slow or briefly
    unavailable, and a run that has already taken days should not die because
    one of them did.
    """
    dest = Path(dest)
    if nonempty(dest):
        step.log(f"already downloaded: {rel(dest)}", echo=False)
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    urls = [u for u in str(url).split() if u]
    if not urls:
        step.fail(f"no URL given for {rel(dest)}")
    errors = []
    for i, u in enumerate(urls, 1):
        # A stale .part from an earlier run can be the whole problem: resuming
        # onto corrupt bytes fails, or succeeds and yields a file that never
        # checksums. So each mirror gets a second attempt from a clean start.
        stale = part.exists()
        if stale:
            step.log(f"a partial file already exists ({part.stat().st_size:,} bytes); "
                     "resuming it first")
        for attempt in (1, 2):
            if attempt == 2:
                part.unlink(missing_ok=True)
                step.log("starting this download again from the beginning")
            step.log(f"downloading {u}"
                     + (f" (mirror {i} of {len(urls)})" if len(urls) > 1 else ""))
            failed = None
            try:
                _fetch_one(step, u, part)
            except StepError as e:
                failed = f"{u}: {str(e)[:150]}"
            if failed is None:
                ok, why = verify_file(part, dest.name)
                if ok:
                    step.log(f"downloaded {part.stat().st_size:,} bytes, "
                             "integrity check passed")
                    if i > 1 or attempt > 1:
                        step.warn(f"{rel(dest)} needed mirror {i} attempt {attempt}; earlier "
                                  "attempts failed: " + "; ".join(errors)[:280])
                    part.replace(dest)
                    return dest
                failed = (f"{u}: transferred {part.stat().st_size:,} bytes but the file is "
                          f"incomplete or damaged ({why[:80]})")
            errors.append(failed)
            step.log(failed)
            # worth one clean retry when a stale partial could be to blame, or
            # when what arrived failed its integrity check
            if attempt == 1 and (stale or "damaged" in failed):
                continue
            part.unlink(missing_ok=True)
            break
    part.unlink(missing_ok=True)   # never leave damaged bytes for the next run
    step.fail(f"could not download a complete {rel(dest)} from {len(urls)} mirror(s), "
              f"{len(errors)} attempt(s). " + " | ".join(errors[-4:]))


def extract(step, archive, dest_dir, members=None):
    archive, dest_dir = Path(archive), Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = archive.name.lower()
    if name.endswith(".zip"):
        with zipfile.ZipFile(archive) as z:
            for m in z.namelist():
                if members and not any(x in m for x in members):
                    continue
                target = (dest_dir / m).resolve()
                if not str(target).startswith(str(dest_dir.resolve())):
                    continue
                z.extract(m, dest_dir)
    elif name.endswith((".tar.gz", ".tgz", ".tar", ".tar.bz2")):
        with tarfile.open(archive) as t:
            safe = []
            for m in t.getmembers():
                if members and not any(x in m.name for x in members):
                    continue
                target = (dest_dir / m.name).resolve()
                if not str(target).startswith(str(dest_dir.resolve())) or m.issym() or m.islnk():
                    continue
                safe.append(m)
            t.extractall(dest_dir, members=safe)
    else:
        step.log(f"not an archive, left as is: {rel(archive)}", echo=False)
    return dest_dir


def open_text(path):
    path = str(path)
    if path.endswith(".gz") or path.endswith(".bgz"):
        return gzip.open(path, "rt", errors="replace")
    return open(path, "r", errors="replace")


def index_vcf(step, path):
    path = Path(path)
    if not (Path(str(path) + ".tbi").exists() or Path(str(path) + ".csi").exists()):
        step.run(["bcftools", "index", "-f", "-t", str(path)])


def vcf_count(step, path):
    out = step.capture(["bcftools", "index", "-n", str(path)], check=False).strip()
    try:
        return int(out)
    except ValueError:
        return int(step.capture(f"bcftools view -H {shlex.quote(str(path))} | wc -l").strip())


# --------------------------------------------------------------------------
# Standard locations shared between skills
# --------------------------------------------------------------------------
def work(cfg, *parts):
    p = cfg.dir("WORK_DIR").joinpath(*parts)
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def human_bytes(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1000.0


def merge_picks(cfg):
    """Which posterior samples of each window are merged into whole-chromosome ARGs.

    Taken from the second half of the chain, evenly spaced, so they are past
    the early iterations and not immediate neighbours. Skill 10 merges these
    and prune_arg_windows.py keeps exactly these, so both must agree: change
    this in one place only.
    """
    n = cfg.int("SINGER_N_SAMPLES")
    k = max(1, min(cfg.int("SINGER_MERGE_SAMPLES"), n))
    # The last k, as the paper did: it averaged the 250th to 299th of 300
    # posterior tree sequences. Late samples are the best mixed, and taking a
    # contiguous run from the end matches the published analysis.
    return list(range(n - k, n))


# What SINGER writes per posterior sample, from Sampler.cpp: singer_nodes_7.txt,
# singer_branches_7.txt, singer_muts_7.txt, singer_recombs_7.txt. Per-sample tree
# sequences are singer_7.trees. This is an allowlist of what may be deleted, not a
# pattern sweep: anything else in a window folder -- singer_coordinates.txt, the
# _start_/_fast_ files written once at the head of the chain, the markers, the log,
# anything a future release adds -- is never considered.
_PER_SAMPLE_TEXT = re.compile(r"^singer_(?:nodes|branches|muts|recombs)_(\d+)\.txt$")
_PER_SAMPLE_TREES = re.compile(r"^singer_(\d+)\.trees$")

# merge_ARG.py (verified against SINGER 0.1.9) reads exactly these three per window.
MERGE_KINDS = ("nodes", "branches", "muts")


def window_prunable(wdir, picks, trees_only=False):
    """(files in a finished window that nothing will read again, total bytes).

    SINGER samples the posterior of a window SINGER_N_SAMPLES times and writes
    nodes/branches/muts/recombs text for every sample; the converter can write a
    .trees for every sample as well. SINGER's own merge_ARG.py reads only the
    nodes, branches and muts of the samples being merged, and every skill after
    10 reads only the merged whole-chromosome ARGs. On a whole genome the rest is
    hundreds of gigabytes of dead weight.

    Returns nothing at all unless the window is finished and every file of every
    picked sample is present and non-empty, so pruning cannot leave behind a
    window that can no longer be merged. The picked samples keep their recombs
    file too, so a kept sample can still be converted to tskit on its own.
    """
    wdir = Path(wdir)
    if not (wdir / "DONE").exists():
        return [], 0
    for i in picks:
        for kind in MERGE_KINDS:
            if not nonempty(wdir / f"singer_{kind}_{i}.txt"):
                return [], 0
    out, total = [], 0
    try:
        listing = sorted(wdir.iterdir())
    except OSError:
        return [], 0
    for p in listing:
        m = None if trees_only else _PER_SAMPLE_TEXT.match(p.name)
        if not ((m and int(m.group(1)) not in picks) or _PER_SAMPLE_TREES.match(p.name)):
            continue
        try:
            st = p.stat()
        except OSError:
            continue        # deleted underneath us: skill 10 prunes while this scans
        if not p.is_file():
            continue
        out.append(p)
        total += st.st_size
    return out, total


PRUNE_RECORD = "pruned_samples.json"


def pruned_record(cfg):
    """{"kept": [...]} if any window has been pruned, else None."""
    return read_json(work(cfg, "arg", PRUNE_RECORD))


def write_pruned_record(cfg, picks, partial=False):
    """Record which posterior samples survive pruning, merging with any earlier run.

    Pruning deletes every sample outside `picks`, so a second prune with a
    smaller `picks` genuinely narrows what is on disk and the record narrows
    with it. `partial` says only some chromosomes were pruned, in which case
    the record cannot narrow -- the untouched chromosomes still hold everything.
    """
    prev = pruned_record(cfg) or {}
    old = set(prev.get("kept", picks))
    kept = sorted(old | set(picks)) if partial else sorted(old & set(picks))
    note = ("posterior samples kept when unused SINGER output was deleted. "
            "Merging can only use these.")
    if partial or prev.get("partial"):
        note += (" Pruning was limited to some chromosomes, so this is the union across "
                 "them: a chromosome pruned with fewer samples holds only those.")
    write_json(work(cfg, "arg", PRUNE_RECORD),
               {"kept": kept or sorted(picks), "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
                "partial": bool(partial or prev.get("partial")), "note": note})
    return kept or sorted(picks)


def prune_window(cfg, wdir, picks):
    """Delete what window_prunable finds, if SINGER_PRUNE_WINDOWS is on."""
    if cfg.get("SINGER_PRUNE_WINDOWS") != "1":
        return 0, 0
    files, total = window_prunable(wdir, picks)
    gone = 0
    for p in files:
        try:
            p.unlink()
            gone += 1
        except OSError:
            total -= 0  # a file that will not delete is not worth failing a window over
    return gone, total


def data(cfg, *parts):
    p = cfg.dir("DATA_DIR").joinpath(*parts)
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def tools(cfg, *parts):
    p = cfg.dir("TOOLS_DIR").joinpath(*parts)
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def map_file(cfg, chrom):
    return work(cfg, "maps", f"{chrom}.map")


def cohort_vcf_gz(cfg, chrom):
    return work(cfg, "cohort", chrom, "cohort.vcf.gz")


def archaic_table(cfg, chrom):
    return work(cfg, "archaic", f"{chrom}.archaic.tsv")


# --------------------------------------------------------------------------
# Genetic map (PLINK format: chrom  id  cM  bp)
# --------------------------------------------------------------------------
class GeneticMap:
    def __init__(self, path):
        self.bp, self.cm = [], []
        with open_text(path) as f:
            for line in f:
                p = line.split()
                if len(p) < 4:
                    continue
                try:
                    self.bp.append(int(p[3]))
                    self.cm.append(float(p[2]))
                except ValueError:
                    continue
        if len(self.bp) < 2:
            raise StepError(f"genetic map {path} has fewer than two usable lines")

    def at(self, pos):
        bp, cm = self.bp, self.cm
        if pos <= bp[0]:
            return cm[0]
        if pos >= bp[-1]:
            return cm[-1]
        i = bisect.bisect_right(bp, pos)
        x0, x1, y0, y1 = bp[i - 1], bp[i], cm[i - 1], cm[i]
        return y0 if x1 == x0 else y0 + (y1 - y0) * (pos - x0) / (x1 - x0)

    def length(self, start, end):
        return max(0.0, self.at(end) - self.at(start))


# --------------------------------------------------------------------------
# Segment files (TRACE output, published tracts)
# --------------------------------------------------------------------------
_COLS = {
    "chrom": ("chrom", "chr", "chromosome", "contig", "seqname", "#chrom", "#chr"),
    "start": ("start", "begin", "left", "start_pos", "pos_start", "chromstart", "start_bp"),
    "end": ("end", "stop", "right", "end_pos", "pos_end", "chromend", "end_bp"),
    "hap": ("hap", "haplotype", "sample", "node", "sample_id", "focal", "hap_id", "individual"),
    "label": ("label", "ancestry", "source", "type", "state", "class", "origin"),
}


def _is_num(x):
    try:
        float(x)
        return True
    except ValueError:
        return False


def parse_segment_file(path, default_chrom=None, columns=None, state_col="", archaic_value="archaic"):
    """Return list of dicts {chrom,start,end,hap,label}. Raises StepError if unreadable."""
    rows = []
    with open_text(path) as f:
        lines = [l.rstrip("\n") for l in f if l.strip() and not l.startswith("##")]
    if not lines:
        return rows
    delim = "\t" if "\t" in lines[0] else ("," if "," in lines[0] else None)
    split = (lambda s: s.split(delim)) if delim else (lambda s: s.split())
    first = [c.strip() for c in split(lines[0])]
    idx = {}
    body = lines
    if columns:
        for i, c in enumerate(columns):
            if c and c != "-":
                idx[c] = i
        if not all(_is_num(x) for x in [first[idx["start"]]] if "start" in idx):
            body = lines[1:]
    elif not any(_is_num(x) for x in first[1:3]) or first[0].startswith("#"):
        low = [c.lower().lstrip("#") for c in first]
        for key, names in _COLS.items():
            for i, c in enumerate(low):
                if c in [n.lstrip("#") for n in names] and key not in idx:
                    idx[key] = i
        if state_col and state_col.lower() in low:
            idx["label"] = low.index(state_col.lower())
        body = lines[1:]
    else:
        idx = {"chrom": 0, "start": 1, "end": 2}
        if len(first) > 3:
            idx["hap"] = 3
    if "start" not in idx or "end" not in idx:
        raise StepError(f"cannot find start/end columns in {path}. First line: {lines[0][:200]!r}")
    for line in body:
        p = [c.strip() for c in split(line)]
        try:
            start, end = int(float(p[idx["start"]])), int(float(p[idx["end"]]))
        except (ValueError, IndexError):
            continue
        chrom = p[idx["chrom"]] if "chrom" in idx and idx["chrom"] < len(p) else default_chrom
        if chrom and not str(chrom).startswith("chr") and _is_num(chrom):
            chrom = "chr" + str(chrom)
        label = p[idx["label"]] if "label" in idx and idx["label"] < len(p) else ""
        if state_col and label and label.lower() != archaic_value.lower():
            continue
        rows.append({"chrom": chrom, "start": min(start, end), "end": max(start, end),
                     "hap": p[idx["hap"]] if "hap" in idx and idx["hap"] < len(p) else "NA",
                     "label": label})
    return rows


def merge_segments(segs, gap=1):
    """Merge overlapping/adjacent segments with the same chrom and hap."""
    out = []
    for s in sorted(segs, key=lambda x: (x["chrom"], str(x["hap"]), x["start"])):
        if out and out[-1]["chrom"] == s["chrom"] and out[-1]["hap"] == s["hap"] \
                and s["start"] <= out[-1]["end"] + gap:
            out[-1]["end"] = max(out[-1]["end"], s["end"])
        else:
            out.append(dict(s))
    return out


def write_tsv(path, rows, cols):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        f.write("\t".join(cols) + "\n")
        for r in rows:
            f.write("\t".join(str(r.get(c, "")) for c in cols) + "\n")
    return path


def read_tsv(path):
    with open_text(path) as f:
        header = f.readline().rstrip("\n").split("\t")
        return [dict(zip(header, l.rstrip("\n").split("\t"))) for l in f if l.strip()]


# --------------------------------------------------------------------------
# TRACE runner (used by skills 11 and 14)
# --------------------------------------------------------------------------
def patched_merge_script(step, singer_dir):
    """A working copy of SINGER's merge_ARG.py.

    The shipped script builds a tree sequence in read_long_ARG() without
    indexing the tables or computing mutation parents, so current tskit rejects
    it ("A mutation's parent is not consistent with the topology of the tree").
    SINGER is MIT licensed, so the pipeline keeps a corrected copy under work/
    rather than touching the user's install.
    """
    src = Path(singer_dir) / "merge_ARG.py"
    if not src.exists():
        step.fail(f"{src} not found. Merging per-window SINGER output needs merge_ARG.py, which "
                  "ships inside each versioned SINGER release folder. Point SINGER_DIR at one, "
                  "for example tools/SINGER/releases/singer-0.1.9-beta-linux-x86_64.")
    text = src.read_text(errors="replace")
    dest = work(step.cfg, "arg", "merge_ARG_patched.py")

    # SINGER's merge script asserts that a window's node times never step
    # backwards, but it compares the raw data against a min_time it has itself
    # advanced by 1e-7 per node. Three or more node times within 1e-7 of each
    # other therefore trip the assertion on data that is correctly sorted --
    # verified on SINGER 0.1.9 output where the raw times had no inversions at
    # all. convert_to_tskit reads the same files, has no such assertion, and
    # simply clamps, which is exactly what the line below the assertion already
    # does. So the assertion goes, and the clamps are counted and reported
    # rather than left silent: a large correction would mean real trouble.
    guard = "                assert t >= min_time \n"
    if guard in text:
        text = text.replace(guard, "                if t < min_time:\n"
                                   "                    _CLAMPED.append(min_time - t)\n", 1)
        text = text.replace("def read_long_ARG", "_CLAMPED = []\n\n\ndef read_long_ARG", 1)
        step.log("removed merge_ARG.py's node-time assertion; corrections will be reported")
    else:
        step.log(f"no node-time assertion found in {src}; leaving that alone")

    needle = "    tables.sort()\n    ts = tables.tree_sequence()"
    if needle in text:
        fixed = text.replace(needle, "    tables.sort()\n    tables.build_index()\n"
                                     "    tables.compute_mutation_parents()\n"
                                     "    if _CLAMPED:\n"
                                     "        print(f'CLAMPED {len(_CLAMPED)} node time(s); "
                                     "largest correction {max(_CLAMPED):.4g} generations')\n"
                                     "    ts = tables.tree_sequence()", 1)
        step.log(f"using a corrected copy of {src} (added build_index and "
                 f"compute_mutation_parents): {rel(dest)}")
    elif text.count("compute_mutation_parents") >= 2:
        fixed = text          # a release that already does this
        step.log(f"{src} already computes mutation parents; using it unchanged")
    else:
        step.fail(f"cannot tell whether {src} computes mutation parents, so merging may produce "
                  "a tree sequence tskit rejects. Report this with the SINGER version.")
    dest.write_text(fixed)
    return dest


def read_windows(cfg):
    idx = work(cfg, "arg", "trees_index.tsv")
    if not idx.exists():
        raise StepError("work/arg/trees_index.tsv is missing. Run 10-build-arg first.")
    return [dict(r, start=int(r["start"]), end=int(r["end"])) for r in read_tsv(idx)]


def trees_by_chrom(cfg):
    """{chrom: [rows]}; several rows mean posterior samples of a whole chromosome."""
    out = {}
    for w in read_windows(cfg):
        out.setdefault(w["chrom"], []).append(w)
    for rows in out.values():
        rows.sort(key=lambda r: str(r.get("sample", "")))
    return out


# --------------------------------------------------------------------------
# TRACE (https://github.com/YulinZhang9806/trace): a three-command CLI.
#   trace-extract   per tree sequence  -> .npz of observations
#   trace-infer     per haplotype      -> .[chrom].xss.npz posteriors
#   trace-summarize per haplotype      -> .summary.txt of archaic segments
# --------------------------------------------------------------------------
def trace_exe(step, name):
    """Full path to a trace-* command, preferring this Python's own bin folder."""
    cand = Path(sys.executable).parent / name
    if cand.exists():
        return str(cand)
    found = shutil.which(name)
    if found:
        return found
    step.fail(f"{name} not found. TRACE is a Python package providing trace-extract, "
              "trace-infer and trace-summarize. Ask the user to install it into the same "
              f"environment as this pipeline: {sys.executable} -m pip install "
              "'git+https://github.com/YulinZhang9806/trace.git'")


def write_hapmap_map(cfg, chrom, dest):
    """PLINK map (chrom id cM bp) -> HapMap-style map for trace-infer, which reads
    column 2 as position (bp) and column 4 as genetic distance (cM)."""
    rows = []
    for line in open_text(map_file(cfg, chrom)):
        p = line.split()
        if len(p) >= 4:
            rows.append((int(p[3]), float(p[2])))
    rows.sort()
    with open(dest, "w") as f:
        f.write("Chromosome Position(bp) Rate(cM/Mb) Map(cM)\n")
        for k, (bp, cm) in enumerate(rows):
            nxt = k + 1 < len(rows) and rows[k + 1][0] > bp
            rate = (rows[k + 1][1] - cm) / (rows[k + 1][0] - bp) * 1e6 if nxt else 0.0
            f.write(f"{chrom} {bp} {max(rate, 0.0):.8f} {cm:.8f}\n")
    return dest


def data_spans():
    """Per chromosome, the first and last variant position in the cohort VCF."""
    per = metric("08-build-cohort", "per_chromosome") or {}
    return {c: (int(v["first_pos"]), int(v["last_pos"])) for c, v in per.items()
            if v.get("first_pos") is not None}


def trace_include_regions(step, chrom):
    """Optional accessibility BED for trace-extract, e.g. the 1000 Genomes
    strict mask, which is what the paper used. TRACE needs bedtools for this.
    When unset, no mask is passed and segments are instead clipped afterwards
    to the region that holds variants (see run_trace)."""
    v = step.cfg.get("TRACE_INCLUDE_REGIONS")
    if not v:
        return None
    if not have("bedtools"):
        step.fail("TRACE_INCLUDE_REGIONS is set, but TRACE needs bedtools to apply it. Ask the "
                  "user to install bedtools (Debian/Ubuntu: sudo apt install bedtools; macOS: "
                  "brew install bedtools), or to clear TRACE_INCLUDE_REGIONS in repo/config.env.")
    v = v.replace("{chrom}", chrom).replace("{n}", chrom_number(chrom))
    p = Path(os.path.expandvars(v)).expanduser()
    p = p if p.is_absolute() else ROOT / strip_repo_prefix(str(p))
    if not p.exists():
        step.fail(f"TRACE_INCLUDE_REGIONS file {p} not found")
    return p


def run_trace(step, t, tag, min_bp, min_cm, nodes=None):
    """Drive the three TRACE commands for a set of haplotypes.

    With `nodes` left out this runs the user's two haplotypes, as before. Pass a
    list of node IDs to run any other haplotypes -- panel genomes, for a
    comparison -- against the same ARGs.

    The extraction stage does not depend on which haplotype is being asked
    about, so passing `nodes` reuses whatever extraction the tag already holds
    and only the per-haplotype inference runs. The per-haplotype filenames are
    keyed by node ID in that case, so a comparison run cannot overwrite the
    user's own hap0/hap1 results sitting in the same folder.

    Returns (segments, per_chromosome_info). Each segment has chrom, start, end,
    hap (the index within `nodes`), length_bp, length_cM and mean_posterior.
    """
    cfg = step.cfg
    own = nodes is None
    if own:
        nodes = metric("08-build-cohort", "user_hap_nodes") or []
        if len(nodes) != 2:
            step.fail("the user's haplotype node IDs are missing from 08-build-cohort results; "
                      "rerun 08-build-cohort")
    elif not nodes:
        step.fail("run_trace was given an empty list of haplotype nodes")
    extract, infer, summarize = (trace_exe(step, n) for n in
                                 ("trace-extract", "trace-infer", "trace-summarize"))
    base = work(cfg, "trace", tag, "x").parent
    log = base / "trace.log"
    with open(log, "a") as f:
        f.write(f"{ATTEMPT_MARK}{time.strftime('%Y-%m-%d %H:%M:%S')} =====\n")

    by_chrom = trees_by_chrom(cfg)
    if not by_chrom:
        step.fail("work/arg/trees_index.tsv lists no tree sequences; rerun 10-build-arg")
    for chrom, rows in by_chrom.items():
        for r in rows:
            if not Path(r["trees"]).exists():
                step.fail(f"{r['trees']} is missing; rerun 10-build-arg")
    # Several rows for one chromosome mean posterior samples of the whole
    # chromosome (SINGER). TRACE summarises across them, and then needs
    # --window-size; one row per chromosome (Relate) uses the marginal trees.
    n_per = {c: len(v) for c, v in by_chrom.items()}
    posterior = max(n_per.values()) > 1

    # 1. extract observations: one npz per tree sequence
    npz, chroms, maps = {}, [], {}
    for chrom, rows in sorted(by_chrom.items()):
        files = []
        for k, r in enumerate(rows):
            tag_k = f"extract_{r.get('sample', k)}"
            out = base / chrom / tag_k
            out.parent.mkdir(parents=True, exist_ok=True)
            target = Path(str(out) + ".npz")
            if not nonempty(target):
                cmd = [extract, "-f", r["trees"], "-t", t,
                       "-i", ",".join(str(n) for n in nodes), "--chrom", chrom, "-o", str(out)]
                if posterior:
                    cmd += ["--window-size", cfg.get("SINGER_TRACE_WINDOW_BP")]
                inc = trace_include_regions(step, chrom)
                if inc:
                    cmd += ["--include-regions", str(inc)]
                step.progress(f"TRACE t={t}: extracting {chrom} "
                              f"({k + 1}/{len(rows)} tree sequence(s))")
                step.run(cmd, log_path=log, cwd=str(ROOT))
                if not nonempty(target):
                    step.fail(f"trace-extract did not write {rel(target)} (log: {rel(log)})")
            files.append(target)
        if posterior:   # a data file listing this chromosome's posterior samples
            dfile = base / chrom / "data_files.txt"
            dfile.write_text("\n".join(str(f) for f in files) + "\n")
            npz[chrom] = dfile
        else:
            npz[chrom] = files[0]
        chroms.append(chrom)
        maps[chrom] = write_hapmap_map(cfg, chrom, base / chrom / "genetic_map.txt")
        # recorded as each chromosome is extracted, not up front: this metric
        # was read as proof that the work had been done when it only showed
        # what the index listed
        step.metrics["tree_sequences_per_chromosome"] = {c: n_per[c] for c in chroms}

    # 2. infer posteriors, once per haplotype across all chromosomes together
    segs, per_chrom = [], {}
    for hap_index, node in enumerate(nodes):
        prefix = base / (f"hap{hap_index}" if own else f"n{node}")
        xss = [Path(f"{prefix}.{c}.xss.npz") for c in chroms]
        if not all(nonempty(x) for x in xss):
            step.progress(f"TRACE t={t}: inferring haplotype {hap_index + 1} of {len(nodes)} "
                          f"({len(chroms)} chromosome(s))")
            step.run([infer, "-i", node,
                      "--data-files" if posterior else "--npz-files",
                      ",".join(str(npz[c]) for c in chroms),
                      "--chroms", ",".join(chroms),
                      "--genetic-maps", ",".join(str(maps[c]) for c in chroms),
                      "--seed", cfg.get("TRACE_SEED"), "-o", str(prefix)],
                     log_path=log, cwd=str(ROOT))
            missing = [rel(x) for x in xss if not nonempty(x)]
            if missing:
                step.fail(f"trace-infer did not write {missing} (log: {rel(log)})")

        # 3. summarise into segments
        # The filename must depend on the chromosome set. Keyed only by
        # haplotype, a summary left by an earlier run over fewer chromosomes
        # satisfies the guard below and is silently reused, so the run reports
        # segments for those chromosomes alone.
        key = hashlib.sha1(",".join(chroms).encode()).hexdigest()[:8]
        sm = base / ((f"hap{hap_index}" if own else f"n{node}") + f"_segments_{key}")
        summary = Path(str(sm) + ".summary.txt")
        if not nonempty(summary):
            step.run([summarize, "-f", ",".join(str(x) for x in xss),
                      "-c", ",".join(chroms),
                      "--posterior-threshold", cfg.get("TRACE_POSTERIOR"),
                      "--physical-length-threshold", int(min_bp),
                      "--genetic-distance-threshold", min_cm,
                      "-o", str(sm)], log_path=log, cwd=str(ROOT))
            if not summary.exists():
                step.fail(f"trace-summarize did not write {rel(summary)} (log: {rel(log)})")
        spans, clipped = data_spans(), 0
        for r in read_tsv(summary):
            chrom = r.get("chromosome") or r.get("chrom")
            start, end = int(float(r["start"])), int(float(r["end"]))
            lo, hi = spans.get(chrom, (start, end))
            a, b = max(start, lo), min(end, hi)   # keep only the part holding data
            if b <= a:
                clipped += 1
                continue
            if (a, b) != (start, end):
                clipped += 1
            segs.append({"chrom": chrom, "start": a, "end": b, "hap": hap_index,
                         "length_bp": b - a, "length_cM": float(r.get("length(cM)") or 0.0),
                         "mean_posterior": float(r.get("mean_posterior") or 0.0)})
            per_chrom[chrom] = per_chrom.get(chrom, 0) + 1
        if clipped:
            step.log(f"haplotype {hap_index}: {clipped} segment(s) reached outside the region "
                     "holding variants and were clipped or dropped")
    # recompute genetic lengths for the clipped spans and re-apply the filters
    segs = filter_segments(cfg, segs, min_bp - 1, min_cm - 1e-9)
    return segs, per_chrom


def filter_segments(cfg, segs, min_bp, min_cm):
    maps, kept = {}, []
    for s in segs:
        if s["chrom"] not in maps:
            maps[s["chrom"]] = GeneticMap(map_file(cfg, s["chrom"]))
        s["length_bp"] = s["end"] - s["start"]
        s["length_cM"] = round(maps[s["chrom"]].length(s["start"], s["end"]), 5)
        if s["length_bp"] > min_bp and s["length_cM"] > min_cm:
            kept.append(s)
    return kept


# --------------------------------------------------------------------------
# Allele affinity (used by skills 13 and 14)
# --------------------------------------------------------------------------
class ChromAlleles:
    """User haplotype alleles plus ancestral and archaic alleles for one chromosome."""

    def __init__(self, step, chrom):
        cfg = step.cfg
        name = cfg.get("SAMPLE_NAME")
        txt = step.capture(["bcftools", "query", "-s", name, "-f", "%POS\t%REF\t%ALT\t[%GT]\n",
                            str(cohort_vcf_gz(cfg, chrom))])
        self.pos, self.h = [], ([], [])
        for line in txt.splitlines():
            p = line.split("\t")
            if len(p) < 4 or "|" not in p[3]:
                continue
            a = p[3].split("|")
            alle = [p[1]] + p[2].split(",")
            try:
                b0, b1 = alle[int(a[0])], alle[int(a[1])]
            except (ValueError, IndexError):
                continue
            self.pos.append(int(p[0]))
            self.h[0].append(b0)
            self.h[1].append(b1)
        self.anc, self.arch = {}, {}
        tab = archaic_table(cfg, chrom)
        if not tab.exists():
            raise StepError(f"{rel(tab)} is missing. Run 12-fetch-archaic first.")
        with open(tab) as f:
            header = f.readline().rstrip("\n").split("\t")
            self.arch_names = header[4:]
            for line in f:
                p = line.rstrip("\n").split("\t")
                pos = int(p[0])
                self.anc[pos] = p[3]
                self.arch[pos] = p[4:]
        self.allow_low = cfg.get("ANCESTRAL_ALLOW_LOWCONF") == "1"

    def affinity(self, start, end, hap):
        hap = int(hap) if str(hap) in ("0", "1") else 0
        i0, i1 = bisect.bisect_left(self.pos, start), bisect.bisect_right(self.pos, end)
        names = self.arch_names
        den = [0] * len(names)
        sh = [0] * len(names)
        n_derived = 0
        for i in range(i0, i1):
            pos = self.pos[i]
            anc = self.anc.get(pos, ".")
            if anc == "." or (anc.islower() and not self.allow_low):
                continue
            b = self.h[hap][i]
            if b.upper() == anc.upper():
                continue
            n_derived += 1
            for j, val in enumerate(self.arch.get(pos, ["."] * len(names))):
                if val == ".":
                    continue
                den[j] += 1
                if b in val:
                    sh[j] += 1
        aff = {n: (sh[j] / den[j] if den[j] else None) for j, n in enumerate(names)}
        nea = [v for n, v in aff.items() if n.startswith("NEA") and v is not None]
        dee = [v for n, v in aff.items() if n.startswith("DEN") and v is not None]
        return {"n_derived": n_derived, "affinity": aff,
                "nea_affinity": max(nea) if nea else None,
                "den_affinity": max(dee) if dee else None}

    def nd_counts(self, start, end, hap):
        """The paper's mutation categories for one segment (supplementary S4.2).

        Each derived allele the user carries is put in one of four classes by
        what the sequenced archaics have at that site:

            ND10  derived in at least one Neanderthal, ancestral in the Denisovan
            ND01  ancestral in all Neanderthals, derived in the Denisovan
            ND11  derived in at least one Neanderthal AND in the Denisovan
            ND00  ancestral in all of them

        A site counts only where at least one Neanderthal and the Denisovan were
        actually sequenced, so missing archaic data cannot masquerade as ND00 --
        which would otherwise inflate the Ghost class, the very thing this is
        meant to measure.

        The paper derives these from mutations mapped onto the introgressed
        branch using mutation ages from the ARG. This uses every derived allele
        in the segment instead, so the proportions approximate theirs rather
        than reproducing them.
        """
        hap = int(hap) if str(hap) in ("0", "1") else 0
        i0, i1 = bisect.bisect_left(self.pos, start), bisect.bisect_right(self.pos, end)
        names = self.arch_names
        nea_j = [j for j, n in enumerate(names) if n.startswith("NEA")]
        den_j = [j for j, n in enumerate(names) if n.startswith("DEN")]
        c = {"ND10": 0, "ND01": 0, "ND11": 0, "ND00": 0}
        usable = 0
        for i in range(i0, i1):
            pos = self.pos[i]
            anc = self.anc.get(pos, ".")
            if anc == "." or (anc.islower() and not self.allow_low):
                continue
            b = self.h[hap][i]
            if b.upper() == anc.upper():
                continue
            vals = self.arch.get(pos, ["."] * len(names))
            nea_seen = [vals[j] for j in nea_j if vals[j] != "."]
            den_seen = [vals[j] for j in den_j if vals[j] != "."]
            if not nea_seen or not den_seen:
                continue                      # not sequenced in both: no evidence
            usable += 1
            n_der = any(b in v for v in nea_seen)
            d_der = any(b in v for v in den_seen)
            c["ND11" if (n_der and d_der) else
              "ND10" if n_der else
              "ND01" if d_der else "ND00"] += 1
        three = c["ND01"] + c["ND10"] + c["ND00"]
        four = three + c["ND11"]
        c["n_archaic_sites"] = usable
        c["P_ND10"] = c["ND10"] / three if three else None
        c["P_ND01"] = c["ND01"] / three if three else None
        c["P_ND00"] = c["ND00"] / four if four else None
        return c


def label_paper_rule(nd, min_archaic_sites):
    """Rule Group 1 of supplementary S4.2, applied in the paper's own order.

    Returns (label, why). Unlike the affinity-difference rule this replaces, a
    segment matching BOTH archaic genomes strongly is not Ghost: Ghost requires
    that the derived alleles match NEITHER.
    """
    if nd["n_archaic_sites"] < min_archaic_sites:
        return "Unclassified", f"only {nd['n_archaic_sites']} sites sequenced in both archaics"
    p10, p01, p00 = nd["P_ND10"], nd["P_ND01"], nd["P_ND00"]
    if p10 is None or p00 is None:
        return "Unclassified", "no usable archaic sites"
    if p10 > 0.2 and nd["ND10"] > nd["ND01"]:
        return "Neanderthal", f"P_ND10={p10:.2f}>0.2 and ND10>ND01"
    if p01 > 0.2 and nd["ND10"] < nd["ND01"]:
        return "Denisovan", f"P_ND01={p01:.2f}>0.2 and ND01>ND10"
    if p00 > 0.8:
        return "Ghost", f"P_ND00={p00:.2f}>0.8"
    return "Unclassified", f"P_ND10={p10:.2f} P_ND01={p01:.2f} P_ND00={p00:.2f} fit no rule"
