#!/usr/bin/env python3
"""
Per-TF TRACE (motif-guided) inside trace_docker.sif.
Aligned with Boyle-Lab/TRACE (<https://github.com/Boyle-Lab/TRACE>): ``init_hmm`` → FIMO + bedtools-style
``intersect -wo`` → ``{tf}_peak_7.bed`` (**7 columns**: peak chr/start/end, motif chr/start/end, overlap_bp) →
deduplicated ``{tf}_peak_3.bed`` (BED3, no duplicate intervals per README) → ``dataProcessing.py`` **on peak_3** →
``TRACE <seq> <count> <slope_2> ... --peak-file peak_3 --motif-file peak_7`` (Boyle ``src/esthmm.c``: three positionals after flags).
``peak_7`` rows are written **grouped by peak interval** (genomic order of peaks, then score within peak): Boyle
``getPosterior_motif`` advances peak index when column 2 changes and cannot handle the same peak block recurring
after other peaks (score-only global sort would SIGSEGV the TRACE binary).

``narrow_peaks_3`` is only the peak universe for ``peak ∩ motif``; **dataProcessing** and **--peak-file** both
use **the same** ``{tf}_peak_3.bed`` (TRACE README: training regions must match ``--peak-file``).

FIMO under ``--fimo-root`` → ``{tf}_fimo.bed`` (BED6): ``tf`` comes from tf_list lines and should match the
FIRST directory segment under ``fimo-root`` literally (same case as on disk); see ``tf_list.example.txt``.
Peaks vs FIMO: ``sequence_name`` is filtered to peak chroms with common ``chr``/numeric/X/Y/M/MT aliases;
MEME standard columns are recognized, plus BED-like ``chromosome``/``chrom_start``/``chrom_end`` headers.
Optional ``--fimo-top`` truncates merged hits by BED score
before intersect. ``--motif-unique-peak-top-n`` keeps the top N distinct peaks by max FIMO score and trims
``peak_7`` to peaks present in final ``peak_3``.

Set ``TRACE_SKIP_ON_EMPTY=1`` (default via ``[tools.trace] skip_on_empty`` in runtime) so **no FIMO rows / chrom-only drop /
empty peak–motif intersect** exits 0 and writes ``TRACE_SKIP_EMPTY.txt`` instead of failing the array task.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import resource
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

TRACE_HOME = "/app/TRACE"
INIT_HMM = f"{TRACE_HOME}/scripts/init_hmm.py"
DATA_PROC = f"{TRACE_HOME}/scripts/dataProcessing.py"
TRACE_BIN = f"{TRACE_HOME}/TRACE"

_MA_ACC = re.compile(r"(MA\d+\.\d+)")
_BASE_COMP = str.maketrans("ACGTNRYSWKMBDHV-", "TGCANYRSWMVKHBD-")


def _ordered_transfac_ids(transfac_path: Path) -> list[str]:
    """First ID token per TRANSFAC // block, in file order."""
    text = transfac_path.read_text(encoding="utf-8", errors="replace")
    out: list[str] = []
    for block in text.split("//"):
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        for ln in lines:
            if ln.upper().startswith("ID "):
                out.append(ln[3:].split()[0])
                break
    return out


def _raise_stack_limit() -> None:
    """TRACE C++ can be stack-heavy; match trace_denovo / boyle_denovo."""
    try:
        _soft, hard = resource.getrlimit(resource.RLIMIT_STACK)
        if hard != resource.RLIM_INFINITY:
            resource.setrlimit(resource.RLIMIT_STACK, (hard, hard))
        else:
            resource.setrlimit(resource.RLIMIT_STACK, (resource.RLIM_INFINITY, resource.RLIM_INFINITY))
    except (ValueError, OSError):
        pass


def _trace_child_raise_stack() -> None:
    """Child pre-exec before replacing the process with the TRACE binary (Slurm often sets small stacks)."""
    try:
        resource.setrlimit(resource.RLIMIT_STACK, (resource.RLIM_INFINITY, resource.RLIM_INFINITY))
    except (ValueError, OSError):
        pass


def _trace_subprocess_call_kwargs() -> dict:
    if os.name == "posix":
        return {"preexec_fn": _trace_child_raise_stack}
    return {}


def _trace_subprocess_env(threads: int) -> dict[str, str]:
    """Reduce glibc arena blow-ups / thread oversubscription (same as boyle_denovo)."""
    env = os.environ.copy()
    env.setdefault("MALLOC_ARENA_MAX", "2")
    env.setdefault("OMP_NUM_THREADS", str(threads))
    env.setdefault("OMP_DYNAMIC", "FALSE")
    env.setdefault("MKL_NUM_THREADS", str(threads))
    env.setdefault("OPENBLAS_NUM_THREADS", str(threads))
    env.setdefault("NUMEXPR_MAX_THREADS", str(threads))
    return env


def _trace_retry_lower_max_iter_or_exit(
    tf: str,
    e1: subprocess.CalledProcessError,
    e2: subprocess.CalledProcessError,
    trace_cmd: list,
    threads: int,
) -> None:
    """After multi-cluster EM fails and single-cluster EM fails, try a lower Boyle ``--max-inter``."""
    cur = int(float(trace_cmd[-1]))
    if cur > 35:
        print(
            f"[motif_tf] TRACE failed after motif-number=1 (exit {e2.returncode}); "
            f"retrying --max-inter 35 (first exit={e1.returncode}).",
            file=sys.stderr,
        )
        trace_cmd[-1] = "35"
        try:
            subprocess.check_call(
                trace_cmd,
                env=_trace_subprocess_env(threads),
                **_trace_subprocess_call_kwargs(),
            )
        except subprocess.CalledProcessError as e3:
            sys.exit(
                f"TRACE binary failed after --max-inter 35 retry (exit {e3.returncode}) for tf_list {tf!r}. "
                f"init attempt exit={e1.returncode}, single-cluster exit={e2.returncode}. Check Slurm *.out for Boyle errors."
            )
        return
    sys.exit(
        f"TRACE binary failed after motif-number=1 retry (exit {e2.returncode}) for tf_list {tf!r}. "
        f"First attempt exit={e1.returncode}. Check Slurm *.out for Boyle ``ERROR:`` lines; "
        f"reduce max_iter/span or peak caps; confirm seq/count/slope/init_model/peak_7."
    )


def _jaspar_ac_for_tf_id(transfac_path: Path, transfac_id: str) -> frozenset[str]:
    """
    Collect JASPAR TRANSFAC AC accessions (e.g. MA0139.2) for records whose ``ID`` matches ``transfac_id``.

    Used for on-disk FIMO layout scoring (heterodimer dir/MA matching), not for filtering FIMO hit rows.
    """
    text = transfac_path.read_text(encoding="utf-8", errors="replace")
    allowed: set[str] = set()
    for block in text.split("//"):
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        block_id: str | None = None
        for ln in lines:
            if ln.upper().startswith("ID "):
                block_id = ln[3:].split()[0]
                break
        if block_id != transfac_id:
            continue
        for ln in lines:
            if ln.upper().startswith("AC "):
                tok = ln[3:].split()[0]
                m = _MA_ACC.search(tok)
                if m:
                    allowed.add(m.group(1))
    return frozenset(allowed)


def _transfac_library_ids(transfac_path: Path) -> frozenset[str]:
    return frozenset(_ordered_transfac_ids(transfac_path))


def _count_nonempty_bed_like_lines(path: str) -> int:
    n = 0
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            n += 1
    return n


def _env_truthy(key: str) -> bool:
    return os.environ.get(key, "").strip().lower() in ("1", "true", "yes", "on")


TRACE_SKIP_EMPTY_MARKER = "TRACE_SKIP_EMPTY.txt"


def _write_trace_skip_empty_marker(outdir: str, tf: str, reason: str) -> None:
    path = os.path.join(outdir, TRACE_SKIP_EMPTY_MARKER)
    with open(path, "w", encoding="utf-8") as fo:
        fo.write(reason.rstrip() + "\n")
        fo.write(f"tf={tf}\n")


def _exit_or_skip_empty(outdir: str, tf: str, reason: str) -> None:
    """When TRACE_SKIP_ON_EMPTY is set: treat ``reason`` as an expected no-data path — exit 0 + marker for metrics."""
    print(reason, file=sys.stderr)
    if _env_truthy("TRACE_SKIP_ON_EMPTY"):
        _write_trace_skip_empty_marker(outdir, tf, reason)
        print(
            "[motif_tf] TRACE_SKIP_ON_EMPTY enabled → exit 0 (skipped: empty / no overlap).",
            file=sys.stderr,
        )
        sys.exit(0)
    sys.exit(reason)


def _rss_triplet_kb() -> tuple[object, object, object]:
    """Best-effort RSS from getrusage (Linux: KB; macOS: normalize to KB)."""
    try:
        rs = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        rc = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
        if sys.platform == "darwin":
            rs = int(rs // 1024)
            rc = int(rc // 1024)
        else:
            rs = int(rs)
            rc = int(rc)
        if isinstance(rs, int) and isinstance(rc, int):
            mx: object = max(rs, rc)
        else:
            mx = rc
        return (rs, rc, mx)
    except Exception:
        return ("n/a", "n/a", "n/a")


def _mark_stage(outdir: str, stage: str, detail: str = "") -> None:
    """Write immediately so a long subprocess still shows the current step."""
    line = f"{datetime.now(timezone.utc).isoformat()}\t{stage}\t{detail}\n"
    print(f"[trace_progress] {stage} {detail}".rstrip(), file=sys.stderr, flush=True)
    path = Path(outdir) / "trace_progress.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fo:
        fo.write(line)
        fo.flush()
        os.fsync(fo.fileno())


def _append_step_metrics_jsonl(path: str | None, *, stage: str, t0: float, **extra: object) -> None:
    if not path:
        return
    t1 = time.perf_counter()
    rs, rc, mx = _rss_triplet_kb()
    rec: dict[str, object] = {
        "ts_utc": datetime.now(timezone.utc).isoformat(),
        "stage": stage,
        "wall_seconds": round(t1 - t0, 3),
        "rss_self_kb": rs,
        "rss_children_kb": rc,
        "max_rss_kb": mx,
    }
    rec.update(extra)
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(rec, ensure_ascii=False, sort_keys=False) + "\n"
    with open(p, "a", encoding="utf-8") as fo:
        fo.write(line)
        fo.flush()
        os.fsync(fo.fileno())


def _write_trace_wdl_prep_checkpoint(
    outdir: str,
    tf_list_label: str,
    *,
    peak7: str,
    peak3: str,
    init_model: str,
) -> None:
    payload = {
        "schema": "trace_wdl_prep_checkpoint",
        "tf": tf_list_label,
        "peak_7_bed": peak7,
        "peak_3_bed": peak3,
        "init_hmm_model": init_model,
        "ts_utc": datetime.now(timezone.utc).isoformat(),
    }
    path = Path(outdir) / "trace_wdl_prep_checkpoint.json"
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    try:
        fd = os.open(path, os.O_RDWR)
        os.fsync(fd)
        os.close(fd)
    except OSError:
        pass


def _fimo_motif_ac(motif_field: str) -> str | None:
    m = _MA_ACC.search(motif_field.strip())
    return m.group(1) if m else None


def _heterodimer_fimo_dir_candidates(tf_list_label: str, motif_transfac_id: str) -> list[str]:
    """
    JASPAR / FIMO trees often mirror HGNC dirs (``AHR``), while TRANSFAC heterodimers use ``Ahr::Arnt``.
    Gather directory name candidates so we union precomputed scans from each partner folder.

    On case-sensitive filesystems, also probe ``upper()`` / ``lower()`` spellings when the on-disk TF
    folder does not match the ``tf_list`` label literally.
    """
    out: list[str] = []
    seen: set[str] = set()

    def add_with_case_aliases(name: str) -> None:
        n = name.strip()
        if not n:
            return
        for v in (n, n.upper(), n.lower()):
            if v not in seen:
                seen.add(v)
                out.append(v)

    add_with_case_aliases(tf_list_label)
    if "::" in motif_transfac_id:
        for piece in motif_transfac_id.split("::"):
            add_with_case_aliases(piece.strip())
    return out


def _pwm_from_transfac_id(transfac_path: Path, motif_transfac_id: str):
    """Probability matrix ``(W, 4)`` with columns ``A,C,G,T``, or ``None`` if unmappable."""
    try:
        import numpy as np
    except ImportError:
        return None
    txt = transfac_path.read_text(encoding="utf-8", errors="replace")
    for block in txt.split("//"):
        bid: str | None = None
        for ln in block.splitlines():
            u = ln.strip()
            if u.upper().startswith("ID"):
                parts = ln.split(None, 1)
                bid = parts[1].strip() if len(parts) > 1 else ""
                break
        if bid != motif_transfac_id:
            continue
        rows: list[list[float]] = []
        seen_po = False
        for ln in block.splitlines():
            ls = ln.strip()
            if not ls:
                continue
            if not seen_po:
                if ls.upper().startswith("PO") and "\t" in ln:
                    seen_po = True
                continue
            if ls.upper().startswith("XX"):
                break
            cells = ln.split("\t")
            if len(cells) < 5:
                break
            head = cells[0].strip()
            if not head.isdigit():
                break
            try:
                v = [float(cells[j]) for j in range(1, 5)]
            except ValueError:
                break
            rows.append(v)
        if not rows:
            return None
        m = np.array(rows, dtype=np.float64)
        rs = m.sum(axis=1, keepdims=True)
        rs[rs <= 0.0] = 1.0
        return m / rs
    return None


def _rc_dna(seq: str) -> str:
    return seq.translate(_BASE_COMP)[::-1]


_BASE_TO_IX = {"A": 0, "C": 1, "G": 2, "T": 3}


def _pwm_best_windows_for_seq(
    seq: str,
    pwm: np.ndarray,
    *,
    thresh: float,
    max_hits_per_seq: int,
) -> list[tuple[int, float, str]]:
    """Return tuples ``(offset0, score, strand)`` for windows scoring >= thresh (log-likelihood sum)."""
    import numpy as np

    eps = 1e-10
    log_p = np.log(pwm + eps)
    W = pwm.shape[0]
    seq_u = "".join(x if x in _BASE_TO_IX else "N" for x in seq.upper())
    rc = _rc_dna(seq_u)
    if len(seq_u) < W:
        return []
    best: list[tuple[int, float, str]] = []

    def scan(s: str, strand: str) -> None:
        for i in range(0, len(s) - W + 1):
            win = s[i : i + W]
            tot = 0.0
            bad = False
            for j, bp in enumerate(win):
                idx = _BASE_TO_IX.get(bp)
                if idx is None:
                    bad = True
                    break
                tot += float(log_p[j, idx])
            if bad:
                continue
            if tot >= thresh:
                best.append((i, tot, strand))

    scan(seq_u, "+")
    scan(rc, "-")
    if not best:
        return []
    best.sort(key=lambda x: (-x[1], x[0], x[2]))
    return best[: max(1, max_hits_per_seq)]


_RE_FA_HDR = re.compile(r"^([^:]+):(\d+)-(\d+)")


def _pwm_peak_fallback_bed6_lines(
    *,
    narrow3: str,
    ref_fa: str,
    genome_hint: str,
    chrom_sizes: str,
    flank_bp: int,
    transfac_path: Path,
    motif_transfac_id: str,
    pwm_log_margin: float,
    pwm_max_lines: int,
) -> tuple[list[str], str]:
    """
    Scan peak-interval sequences with PWM from TRANSFAC (no genome-wide MEME/FIMO dependency).
    Returns ``(BED6 lines, motif_name_field)``.
    """
    pwm = _pwm_from_transfac_id(transfac_path, motif_transfac_id)
    if pwm is None:
        return [], ""

    try:
        import numpy as np
    except ImportError:
        return [], ""

    eps = 1e-10
    log_p_max = np.log(np.max(pwm, axis=1) + eps)
    thresh = float(np.sum(log_p_max)) - pwm_log_margin

    try:
        import pybedtools  # type: ignore
    except ImportError as e:
        return [], f"[motif_tf] PWM peak fallback: pybedtools missing: {e}"

    motif_label = motif_transfac_id

    peaks = pybedtools.BedTool(narrow3)
    if flank_bp > 0:
        if chrom_sizes and os.path.isfile(chrom_sizes):
            peaks = peaks.slop(b=flank_bp, g=chrom_sizes)
        else:
            try:
                peaks = peaks.slop(b=flank_bp, genome=genome_hint)
            except Exception as err:  # noqa: BLE001
                return [], f"[motif_tf] PWM peak fallback: slop({flank_bp}bp) failed ({err}); set TRACE_CHROM_SIZES or reduce pwm_peak_fallback_flank to 0."

    tmp_fa = os.path.join(os.getcwd(), f".motif_tf_pwmfb_{os.getpid()}.fa")
    peaks.sequence(fi=ref_fa, fo=tmp_fa, name=True)
    entries: list[tuple[str, str]] = []
    cur_h: str | None = None
    cur_parts: list[str] = []
    with open(tmp_fa, encoding="utf-8", errors="replace") as fh:
        for ln in fh:
            if ln.startswith(">"):
                if cur_h is not None:
                    entries.append((cur_h, "".join(cur_parts)))
                cur_h = ln[1:].strip().split()[0]
                cur_parts = []
            else:
                cur_parts.append(ln.strip())
        if cur_h is not None:
            entries.append((cur_h, "".join(cur_parts)))
    try:
        os.remove(tmp_fa)
    except OSError:
        pass

    bed_lines: list[tuple[float, str]] = []
    per_seq_cap = 80
    for hdr, dna in entries:
        m = _RE_FA_HDR.match(hdr)
        if not m:
            continue
        chrom, s0s, e1s = m.group(1), m.group(2), m.group(3)
        try:
            frag0, frag1 = int(s0s), int(e1s)
        except ValueError:
            continue
        hits = _pwm_best_windows_for_seq(
            dna,
            pwm,
            thresh=thresh,
            max_hits_per_seq=per_seq_cap,
        )
        for off0, sc, strand in hits:
            g0 = frag0 + off0
            g1 = g0 + pwm.shape[0]
            sc_bed = int(max(0.0, min(999.0, 250.0 * (sc - thresh + 1.0))))
            bed_lines.append(
                (-sc, f"{chrom}\t{g0}\t{g1}\t{motif_label}\t{sc_bed}\t{strand}\n")
            )
            if len(bed_lines) >= pwm_max_lines * 2:
                break
        if len(bed_lines) >= pwm_max_lines * 2:
            break

    bed_lines.sort(key=lambda x: x[0])
    uniq: list[str] = []
    for _s, ln in bed_lines[:pwm_max_lines]:
        uniq.append(ln)
    note = ""
    if uniq:
        note = (
            f"[motif_tf] PWM peak fallback: wrote {len(uniq)} motif window(s) for TRANSFAC "
            f"{motif_transfac_id!r} (log-margin={pwm_log_margin}; flank={flank_bp}bp)."
        )
    return uniq, note


def _validate_tf_matches_fimo_top_dir(fimo_root: str, tf: str) -> None:
    """
    Ensure ``tf`` (tf_list label) equals a **first-level** subdirectory name under ``fimo_root``, including case.

    If only a different-case spelling exists under ``fimo_root``, exit with instructions to fix ``tf_list.txt``.
    If there is neither an exact nor a unique case-fold match at the top level, emit a stderr warning only
    (FIMO outputs are sometimes nested under a batch folder — ``_collect_fimo_tsvs`` may still find TSVs).

    Set env ``TRACE_SKIP_FIMO_TF_DIR_CHECK=1`` to skip this check.
    """
    if _env_truthy("TRACE_SKIP_FIMO_TF_DIR_CHECK"):
        return
    raw = str(fimo_root or "").strip()
    if not raw or not tf or not tf.strip():
        return
    root = Path(raw).expanduser()
    try:
        if not root.is_dir():
            return
    except OSError:
        return
    label = tf.strip()
    exact = root / label
    try:
        if exact.is_dir():
            return
    except OSError:
        return
    try:
        fold_same = sorted(
            [p.name for p in root.iterdir() if p.is_dir() and p.name.casefold() == label.casefold()]
        )
    except OSError:
        return
    if len(fold_same) == 1 and fold_same[0] != label:
        sys.exit(
            f"[motif_tf] tf_list name {label!r} must match FIMO top-level directory under {root} exactly "
            f"(Linux paths are case-sensitive). Found folder {fold_same[0]!r} — use that spelling in tf_list.txt."
        )
    if len(fold_same) > 1:
        print(
            f"[motif_tf] warning: multiple top-level dirs match {label!r} case-insensitively under {root}: "
            f"{fold_same}; use an exact folder name from fimo_root in tf_list.",
            file=sys.stderr,
        )
        return
    print(
        f"[motif_tf] warning: no top-level subdirectory {label!r} under {root} (nor a unique case-variant). "
        "If your FIMO tree nests TF under batch/sample folders only, paths may still work; "
        "otherwise rename tf_list to match `{fimo_root}/<THIS>/`. "
        "Set TRACE_SKIP_FIMO_TF_DIR_CHECK=1 to suppress this check.",
        file=sys.stderr,
    )


def _list_fimo_tsvs_under_tf_dir(fimo_root: str, tf_dir_name: str) -> list[str]:
    """Sorted unique fimo.tsv paths under ``{root}/{tf_dir_name}/`` (exact directory name match)."""
    root = Path(fimo_root)
    seen: set[str] = set()
    ordered: list[str] = []

    def add(p: Path) -> None:
        if not p.is_file():
            return
        key = str(p.resolve())
        if key not in seen:
            seen.add(key)
            ordered.append(str(p))

    tf_dir = root / tf_dir_name
    if tf_dir.is_dir():
        for name in ("fimo.tsv", "fimo.tsv.gz"):
            add(tf_dir / name)
        for p in sorted(tf_dir.rglob("fimo.tsv*"), key=lambda x: str(x)):
            add(p)
        return ordered

    # Root-level or glob walk (sparse layouts)
    for name in ("fimo.tsv", "fimo.tsv.gz"):
        add(root / name)
    for pattern in (f"**/{tf_dir_name}/**/fimo.tsv*", f"**/{tf_dir_name}/fimo.tsv*"):
        for p in sorted(root.glob(pattern), key=lambda x: str(x)):
            add(p)
    if ordered:
        return ordered
    for p in sorted(root.glob("**/fimo.tsv*"), key=lambda x: str(x)):
        if tf_dir_name in p.parts:
            add(p)
    return ordered


def _collect_fimo_tsvs(fimo_root: str, tf_list_label: str, motif_transfac_id: str) -> list[str]:
    """
    All FIMO TSV paths under ``fimo_root`` relevant to ``tf_list_label`` plus heterodimer partners.

    Typical layout remains ``{root}/{TF}/MAxxxx.x/fimo.tsv``; unions multiple ``{TF}`` dirs when
    TRANSFAC ID uses ``Partner1::Partner2``.
    """
    names = _heterodimer_fimo_dir_candidates(tf_list_label, motif_transfac_id)
    uniq: set[str] = set()
    ordered: list[str] = []
    for name in names:
        paths = _list_fimo_tsvs_under_tf_dir(fimo_root, name)
        for pth in paths:
            if pth not in uniq:
                uniq.add(pth)
                ordered.append(pth)
    if not ordered:
        raise FileNotFoundError(
            f"No fimo.tsv under {fimo_root} for TF {tf_list_label!r} "
            f"(tried dirs {names!r} from motif ID {motif_transfac_id!r})"
        )
    return ordered


def _resolved_init_model_path(outdir: str, motif_transfac_id: str) -> str | None:
    """Boyle writes ``{ID}_init_model.txt``; some builds replace ``:`` for filenames."""
    primary = os.path.join(outdir, f"{motif_transfac_id}_init_model.txt")
    if os.path.isfile(primary):
        return primary
    if ":" in motif_transfac_id:
        alt_id = motif_transfac_id.replace(":", "_")
        cand = os.path.join(outdir, f"{alt_id}_init_model.txt")
        if os.path.isfile(cand):
            print(
                f"[motif_tf] init model file uses sanitized ID filename: {cand!r}",
                file=sys.stderr,
            )
            return cand
    return None


def _run_init_hmm_robust(
    outdir: str,
    motif_transfac_id: str,
    motif_transfac: str,
    motif_number: int,
    *,
    tf_list_label: str,
    attempts_override: list[int] | None = None,
) -> str:
    """
    Call Boyle ``init_hmm`` (unchanged). First positional can matter for BOTH TRANSFAC PWM id and an
    internal cluster table — they sometimes disagree (e.g. ``Banp`` vs ``BANP``).

    Try order: ``motif_transfac_id`` (JASPAR ``ID``) then ``tf_list_label`` if distinct; within each,
    motif_number then 1. Returns path to ``*_init_model.txt`` Boyle created.
    """
    prefix_arg = outdir.rstrip(os.sep) + os.sep
    hmm_args: list[str] = []
    for cand in (motif_transfac_id.strip(), tf_list_label.strip()):
        if not cand:
            continue
        if not hmm_args or hmm_args[-1] != cand:
            hmm_args.append(cand)

    if attempts_override is not None:
        attempts = list(attempts_override)
    else:
        attempts = [motif_number]
        if motif_number != 1:
            attempts.append(1)

    last_problem: str = ""
    mtf_abs = os.path.abspath(motif_transfac)

    for hi, hmm_arg in enumerate(hmm_args):
        nth = hi + 1
        print(
            f"[motif_tf] init_hmm TF positional {nth}/{len(hmm_args)}: {hmm_arg!r} "
            f"(tf_list={tf_list_label!r}; TRANSFAC_ID={motif_transfac_id!r}).",
            file=sys.stderr,
        )
        primary = os.path.join(outdir, f"{hmm_arg}_init_model.txt")

        for mi, mn in enumerate(attempts):
            if mi > 0:
                print(
                    f"[motif_tf] init_hmm: retry --motif-number {mn} for hmm_arg={hmm_arg!r} "
                    f"(tf_list {tf_list_label!r}).",
                    file=sys.stderr,
                )

            cmd = [
                sys.executable,
                INIT_HMM,
                hmm_arg,
                "--prefix",
                prefix_arg,
                "--motif-number",
                str(mn),
                "--motif-transfec",
                mtf_abs,
                "--file-path",
                f"{TRACE_HOME}/data",
            ]
            try:
                subprocess.check_call(cmd)
            except subprocess.CalledProcessError as e:
                prob = (
                    f"init_hmm exit {e.returncode} hmm_arg={hmm_arg!r} "
                    f"--motif-number {mn} (tf_list {tf_list_label!r})"
                )
                last_problem = prob
                print(f"[motif_tf] {prob}.", file=sys.stderr)
                continue

            found = _resolved_init_model_path(outdir, hmm_arg)
            if found:
                if nth > 1 or mn != motif_number:
                    print(
                        f"[motif_tf] init_hmm: success hmm_arg={hmm_arg!r} --motif-number {mn} "
                        f"→ {found!r} (tf_list {tf_list_label!r}).",
                        file=sys.stderr,
                    )
                return found

            prob = f"init_hmm exit 0 but no init_model next to {primary!r} (hmm_arg={hmm_arg!r} mn={mn})"
            last_problem = prob
            print(f"[motif_tf] {prob}.", file=sys.stderr)

    sys.exit(
        f"init_hmm failed for tf_list={tf_list_label!r}: tried hmm_args={hmm_args} "
        f"with motif_numbers={attempts} on {motif_transfac}. Last issue: {last_problem}. "
        "See stderr traceback above (cluster IndexError vs None PWM, etc.)."
    )


def _open_text(path: str):
    if path.endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return open(path, "r", encoding="utf-8", errors="replace")


def _fimo_header_row_cells(line: str) -> list[str] | None:
    """
    If ``line`` is a MEME FIMO-style header row (optionally prefixed with `#`), return cells.
    Otherwise return ``None``. Used to avoid dropping ``# motif_id \\t motif_alt_id \\t …`` rows.
    """
    s = line.strip()
    if s.startswith("#"):
        s = s[1:].lstrip(" \t")
        if not s:
            return None
    parts = s.split("\t")
    if not parts or not parts[0].strip():
        return None
    low = [x.strip().lower().replace(" ", "_") for x in parts]
    if "motif_id" not in low and "sequence_name" not in low:
        has_bedlike = ("chromosome" in low or "chrom" in low) and (
            "start" in low or "chrom_start" in low or "stop" in low or "chrom_end" in low
        )
        if not has_bedlike:
            return None
    keywords = frozenset(
        {
            "motif_id",
            "sequence_name",
            "strand",
            "start",
            "stop",
            "end",
            "p-value",
            "q-value",
            "matched_sequence",
            "chromosome",
            "chrom",
            "chrom_start",
            "chrom_end",
            "score",
            "motif_alt_id",
        },
    )
    overlap = keywords.intersection(low)
    if len(low) >= 3 and overlap and (
        "motif_id" in low
        or "sequence_name" in low
        or "strand" in low
        or ("chromosome" in low and ("start" in low or "chrom_start" in low))
    ):
        return parts
    return None


def _fimo_maybe_meme_wide_data(parts: list[str]) -> dict[str, int] | None:
    """
    MEME FIMO (wide) numeric row without explicit header rows: motif, alt_id, seq, strand,
    start, end, ...
    Detect when col4/col5 parse as ints and col2 resembles a chromosome or FASTA-derived name.
    """
    if len(parts) < 6:
        return None
    try:
        lo = int(parts[4].strip())
        hi = int(parts[5].strip())
    except ValueError:
        return None
    if lo < 0 or hi < 1 or hi < lo:
        return None
    seq = parts[2].strip()
    if len(seq) < 1:
        return None
    chromish = "_" in seq or seq.startswith(("chr", "Chr", "GL", "JH", "KI", "NC_"))
    if chromish or len(parts) >= 7:
        return {
            "motif_id": 0,
            "motif_alt_id": 1,
            "sequence_name": 2,
            "strand": 3,
            "start": 4,
            "stop": 5,
            "score": 6 if len(parts) > 6 else len(parts) - 1,
        }
    return None


def _fimo_tsv_header_and_body(raw: str) -> tuple[dict[str, int], list[str]]:
    """
    MEME FIMO text: normalize ``#``-prefixed **column header** lines; strip BOM; blank lines omitted.

    The official MEME FIMO `.tsv` often places the schema row as ``# motif_id \\t motif_alt_id \\t …``;
    if we drop every `#` line, the first surviving row is **data** but was misclassified as legacy
    6-column FIMO (`motif_id, sequence_name, start, …`) — wrong indices → coords never parse → 0 hits.

    Legacy 6‑column layouts (still used by old tools): ``motif_id, sequence_name, start, stop, strand, score``.

    MEME-wide default (no `#` header in file): infer column map from ``_fimo_maybe_meme_wide_data``.
    """
    if raw.startswith("\ufeff"):
        raw = raw[1:]
    normalized: list[str] = []
    for ln_raw in raw.splitlines():
        s = ln_raw.strip()
        if not s:
            continue
        hdr_cells = _fimo_header_row_cells(s)
        if hdr_cells is not None:
            normalized.append("\t".join(hdr_cells))
            continue
        if s.startswith("#"):
            continue
        normalized.append(s)
    if not normalized:
        return {}, []
    parts0 = normalized[0].split("\t")
    low0 = [x.lower().replace(" ", "_") for x in parts0]
    if "sequence_name" in low0 or "motif_id" in low0:
        header = {low0[j]: j for j in range(len(low0))}
        return header, normalized[1:]
    if ("chromosome" in low0 or "chrom" in low0) and (
        "start" in low0 or "chrom_start" in low0 or "stop" in low0 or "chrom_end" in low0
    ):
        header = {low0[j]: j for j in range(len(low0))}
        return header, normalized[1:]
    wide = _fimo_maybe_meme_wide_data(parts0)
    if wide is not None:
        return wide, normalized
    header = {
        "motif_id": 0,
        "sequence_name": 1,
        "start": 2,
        "stop": 3,
        "strand": 4,
        "score": 5,
    }
    return header, normalized


_CANONICAL_AHR_ARNT_CF = frozenset({"ahr", "arnt"})


def _is_ahr_arnt_canonical_id(bid: str) -> bool:
    if "::" not in bid:
        return False
    parts_cf = {p.strip().casefold() for p in bid.split("::")}
    return parts_cf == _CANONICAL_AHR_ARNT_CF


def _heterodimers_matching_symbol(ordered: list[str], tf_cf: str) -> list[str]:
    """All ``::`` IDs in file order whose partner list contains ``tf_cf`` (unique, preserve order)."""
    out: list[str] = []
    seen: set[str] = set()
    for bid in ordered:
        if "::" not in bid or bid in seen:
            continue
        for p in bid.split("::"):
            if p.strip().casefold() == tf_cf:
                seen.add(bid)
                out.append(bid)
                break
    return out


def _fimo_layout_support_score(
    fimo_root: str,
    tf_list_label: str,
    heterodimer_bid: str,
    transfac_path: Path,
) -> int:
    """
    Score how well on-disk FIMO trees under ``fimo_root`` match a candidate heterodimer TRANSFAC ID:
    partner directories present, ``MA*.x`` subdirs, and non-empty ``fimo.tsv`` bodies.
    """
    allowed = _jaspar_ac_for_tf_id(transfac_path, heterodimer_bid)
    if not allowed:
        return 0
    root = Path(fimo_root)
    if not root.is_dir():
        return 0
    names = _heterodimer_fimo_dir_candidates(tf_list_label, heterodimer_bid)
    score = 0
    for name in names:
        td = root / name
        if not td.is_dir():
            continue
        for ac in allowed:
            sub = td / ac
            if not sub.is_dir():
                continue
            score += 40
            for fn in ("fimo.tsv", "fimo.tsv.gz"):
                fp = sub / fn
                if not fp.is_file():
                    continue
                try:
                    with _open_text(str(fp)) as fh:
                        raw = fh.read(4_000_000)
                except OSError:
                    continue
                _h, body = _fimo_tsv_header_and_body(raw)
                n = len(body)
                if n > 0:
                    score += 100_000 + min(n, 500_000)
                elif len(raw.strip()) > 400:
                    score += 3
    return score


def _resolve_jaspar_motif_id(
    tf: str,
    transfac_path: Path,
    *,
    fimo_root: str | None = None,
) -> str:
    """
    Map tf_list label → TRANSFAC ``ID`` for Boyle ``init_hmm`` and motif AC filtering.

    * ``AHR`` and ``ARNT`` both resolve to ``Ahr::Arnt`` when that pair block exists (not ``ARNT::…`` by
    left-partner preference alone).

    * If several ``::`` IDs contain the same symbol, choose using **FIMO scan layout** under
      ``--fimo-root`` (partner dirs + ``MA*.x`` + non-empty TSV). If all scores are zero (e.g. empty
      scans), break ties by **first occurrence in the TRANSFAC library file**, not by ``::`` position.

    * Singleton: exact match → casefold match → unchanged ``tf``.
    """
    ordered = _ordered_transfac_ids(transfac_path)
    if not ordered:
        return tf
    tf_cf = tf.casefold()

    for bid in ordered:
        if _is_ahr_arnt_canonical_id(bid) and tf_cf in _CANONICAL_AHR_ARNT_CF:
            return bid

    hets = _heterodimers_matching_symbol(ordered, tf_cf)
    if len(hets) == 1:
        return hets[0]

    if len(hets) > 1:
        root_s = (fimo_root or "").strip()
        if root_s and Path(root_s).is_dir():
            ranked: list[tuple[int, int, str]] = []
            for bid in hets:
                sc = _fimo_layout_support_score(root_s, tf, bid, transfac_path)
                ranked.append((sc, ordered.index(bid), bid))
            ranked.sort(key=lambda x: (-x[0], x[1]))
            if ranked[0][0] > 0:
                return ranked[0][2]
        return min(hets, key=lambda b: ordered.index(b))

    for bid in ordered:
        if bid == tf:
            return tf
    for bid in ordered:
        if bid.casefold() == tf_cf:
            return bid
    return tf


def _fimo_tsv_stats_for_paths(fimo_paths: list[str]) -> tuple[int, int]:
    """Diagnostics: total FIMO body rows vs rows with parsable chrom/start/stop."""
    total_body = 0
    with_coords = 0

    def col(parts: list[str], header: dict[str, int], *names: str) -> str:
        for n in names:
            k = n.lower().replace(" ", "_")
            if k in header:
                return parts[header[k]] if header[k] < len(parts) else ""
        return ""

    for fimo_path in fimo_paths:
        with _open_text(fimo_path) as fh:
            raw = fh.read()
        header, body = _fimo_tsv_header_and_body(raw)
        if not header and not body:
            continue
        for line in body:
            total_body += 1
            parts = line.split("\t")
            chrom = col(parts, header, "sequence_name", "chr", "chrom", "chromosome")
            start_s = col(parts, header, "start", "chrom_start")
            end_s = col(parts, header, "stop", "end", "chrom_end", "chromend")
            if not chrom or not start_s or not end_s:
                continue
            try:
                int(start_s)
                int(end_s)
            except ValueError:
                continue
            with_coords += 1
    return total_body, with_coords


def _fimo_tsv_to_bed6_lines(
    fimo_path: str,
    *,
    allowed_motif_ac: frozenset[str] | None = None,
) -> list[str]:
    """Parse one MEME FIMO TSV → BED6 lines (with newline). Empty or all-filtered → []."""
    with _open_text(fimo_path) as fh:
        raw = fh.read()
    header, body = _fimo_tsv_header_and_body(raw)
    if not header and not body:
        return []

    def col(parts: list[str], *names: str) -> str:
        for n in names:
            k = n.lower().replace(" ", "_")
            if k in header:
                return parts[header[k]] if header[k] < len(parts) else ""
        return ""

    out: list[str] = []
    for line in body:
        parts = line.split("\t")
        chrom = col(parts, "sequence_name", "chr", "chrom", "chromosome")
        start_s = col(parts, "start", "chrom_start")
        end_s = col(parts, "stop", "end", "chrom_end", "chromend")
        score = col(parts, "score", "p-value", "q-value")
        strand = col(parts, "strand") or "."
        motif_id = col(parts, "motif_id", "motif_alt_id") or "."
        if allowed_motif_ac:
            ac = _fimo_motif_ac(motif_id)
            if ac is None or ac not in allowed_motif_ac:
                continue
        if not chrom or not start_s or not end_s:
            continue
        try:
            s1, e1 = int(start_s), int(end_s)
        except ValueError:
            continue
        s0 = s1 - 1
        if s0 < 0:
            s0 = 0
        out.append(f"{chrom}\t{s0}\t{e1}\t{motif_id}\t{score}\t{strand}\n")
    return out


def _merge_fimo_tsvs_to_bed6(
    fimo_paths: list[str],
    out_bed: str,
    *,
    allowed_motif_ac: frozenset[str] | None = None,
) -> None:
    """Concatenate BED6 from every FIMO TSV (all motif subdirs per TF)."""
    acc: list[str] = []
    for fp in fimo_paths:
        acc.extend(_fimo_tsv_to_bed6_lines(fp, allowed_motif_ac=allowed_motif_ac))
    with open(out_bed, "w", encoding="utf-8") as fo:
        fo.writelines(acc)


def _bed_chroms_first_column(bed_path: str) -> set[str]:
    """Unique chrom names (col1) in a BED/narrowPeak file (e.g. narrow_peaks_3)."""
    chroms: set[str] = set()
    with open(bed_path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            chrom = line.split("\t", 1)[0]
            if chrom:
                chroms.add(chrom)
    return chroms


def _expand_peak_chroms_for_fimo_match(peak_chroms: set[str]) -> set[str]:
    """
    Build a superset of peak BED col1 names so FIMO ``sequence_name`` can match when UCSC ``chr`` prefix
    differs from the peak file (common: peaks ``chr1`` vs FIMO FASTA ``1``).

    Only adds safe aliases for main nuclear chromosomes and mitochondrion; arbitrary contigs keep the
    literal peak name plus a single ``strip chr`` variant when the peak name is ``chr*``.
    """
    expanded: set[str] = set(peak_chroms)
    for c in peak_chroms:
        if not c:
            continue
        lc = c.lower()
        if lc.startswith("chr") and len(c) > 3:
            suffix = c[3:]
            expanded.add(suffix)
            sl = suffix.lower()
            if sl in {"m", "mt"}:
                expanded.update({"M", "MT", "m", "mt", "chrM", "ChrM", "chrMT"})
        else:
            if re.fullmatch(r"[0-9]+", c):
                n = int(c)
                if 1 <= n <= 22:
                    expanded.add(f"chr{c}")
            elif len(c) == 1 and c.upper() in "XY":
                expanded.add(f"chr{c.upper()}")
            elif lc in ("m", "mt", "mtdna"):
                expanded.update({"chrM", "ChrM", "M", "MT"})
    return expanded


def _filter_bed6_by_peak_chroms(bed_path: str, peak_chroms: set[str]) -> tuple[int, int]:
    """
    Keep only BED lines whose chrom appears in peak_chroms (same assembly/naming as peaks).

    ``peak_chroms`` is expanded with common ``chr``/no-prefix aliases for main chromosomes so FIMO output
    from a differently named reference FASTA can still intersect. Arbitrary contigs still require an exact
    match or a single ``chr``-strip alias when peaks use a ``chr`` prefix.

    Drops hg38 alt/fix/unplaced hits (e.g. KI270768.1) that peaks do not use — avoids BedTools naming
    warnings and reduces TRACE instability on orphan contigs.
    """
    accepted = _expand_peak_chroms_for_fimo_match(peak_chroms)
    kept: list[str] = []
    dropped = 0
    with open(bed_path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip():
                continue
            chrom = line.split("\t", 1)[0]
            if chrom in accepted:
                kept.append(line if line.endswith("\n") else line + "\n")
            else:
                dropped += 1
    with open(bed_path, "w", encoding="utf-8") as fo:
        fo.writelines(kept)
    return len(kept), dropped


def _bed6_truncate_top_by_score(bed_path: str, max_lines: int) -> tuple[int, int]:
    """
    Keep the top ``max_lines`` rows by numeric BED score (column 5, 1-based). Other columns unchanged.
    Returns ``(lines_kept, lines_before)``.
    """
    if max_lines < 1:
        return 0, 0
    rows: list[tuple[float, str]] = []
    with open(bed_path, encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            if not raw.strip():
                continue
            line = raw if raw.endswith("\n") else raw + "\n"
            fs = line.rstrip("\n").split("\t")
            sc = 0.0
            if len(fs) >= 5 and fs[4] not in (".", ""):
                try:
                    sc = float(fs[4])
                except ValueError:
                    sc = float("-inf")
            rows.append((-sc, line))
    before = len(rows)
    rows.sort(key=lambda x: x[0])
    rows = rows[:max_lines]
    with open(bed_path, "w", encoding="utf-8") as fo:
        for _, ln in rows:
            fo.write(ln)
    return len(rows), before


def _bed3_dedup_sorted(peak7_path: str, peak3_path: str) -> int:
    """
    Unique chrom/start/end from a BED3 file; output sorted by (chr, start, end) like ``sort -k1,1 -k2,2n -k3,3n | uniq``.
    Returns number of lines written.
    """
    rows: set[tuple[str, int, int]] = set()
    with open(peak7_path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            parts = s.split("\t")
            if len(parts) < 3:
                continue
            try:
                chrom, s0, s1 = parts[0], int(parts[1]), int(parts[2])
            except ValueError:
                continue
            rows.add((chrom, s0, s1))
    ordered = sorted(rows, key=lambda t: (t[0], t[1], t[2]))
    with open(peak3_path, "w", encoding="utf-8") as fo:
        for chrom, s0, s1 in ordered:
            fo.write(f"{chrom}\t{s0}\t{s1}\n")
    return len(ordered)


def _bed3_interval_set(bed3_path: str) -> set[tuple[str, int, int]]:
    keys: set[tuple[str, int, int]] = set()
    with open(bed3_path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            parts = s.split("\t")
            if len(parts) < 3:
                continue
            try:
                keys.add((parts[0], int(parts[1]), int(parts[2])))
            except ValueError:
                continue
    return keys


def _restrict_peak7_to_peak3_bed(peak7_path: str, peak3_path: str) -> int:
    """
    Drop ``peak_7`` rows whose **peak** interval (first 3 BED columns) is not in ``peak_3``.
    Returns the number of peak_7 lines removed.
    """
    allow = _bed3_interval_set(peak3_path)
    if not allow:
        return 0
    kept: list[str] = []
    removed = 0
    with open(peak7_path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            parts = s.split("\t")
            if len(parts) < 3:
                removed += 1
                continue
            try:
                k = (parts[0], int(parts[1]), int(parts[2]))
            except ValueError:
                removed += 1
                continue
            if k in allow:
                kept.append(line if line.endswith("\n") else line + "\n")
            else:
                removed += 1
    with open(peak7_path, "w", encoding="utf-8") as fo:
        fo.writelines(kept)
    return removed


def _build_peak7(
    peaks_for_intersect: str,
    fimo_bed: str,
    out_peak7: str,
    *,
    max_motif_unique_peaks: int = 0,
) -> None:
    """
    Boyle TRACE ``peak_motif_file`` / ``--motif-file``: 7 TAB columns —
    peak chr/start/end, motif chr/start/end, overlap_bp (from ``bedtools intersect -wo``).
    """
    try:
        import pybedtools  # type: ignore
    except ImportError as e:
        sys.exit(
            "pybedtools is required inside the TRACE SIF for peak_7 intersections "
            f"(motif_tf _build_peak7): {e}"
        )

    peaks = pybedtools.BedTool(peaks_for_intersect)
    fimo = pybedtools.BedTool(fimo_bed)
    hits = peaks.intersect(fimo, wo=True)
    overlaps: list[tuple[float, str, int, int, str, int, int, int]] = []
    for ln in hits:
        fs = str(ln).split("\t")
        n_motif, n_ov = 6, 1
        if len(fs) < 3 + n_motif + n_ov:
            continue
        n_peak = len(fs) - n_motif - n_ov
        if n_peak < 3:
            continue
        try:
            sc_raw = fs[-3]
            score = float(sc_raw) if sc_raw not in (".", "") else 0.0
            ov = int(float(fs[-1]))
        except ValueError:
            score, ov = 0.0, 0
        pchrom, pstart, pend = fs[0], fs[1], fs[2]
        mchr, mstart, mend = fs[n_peak], fs[n_peak + 1], fs[n_peak + 2]
        try:
            ps, pe = int(pstart), int(pend)
            ms, me = int(mstart), int(mend)
        except ValueError:
            continue
        overlaps.append((score, pchrom, ps, pe, mchr, ms, me, ov))

    if max_motif_unique_peaks and max_motif_unique_peaks > 0 and overlaps:
        best: dict[tuple[str, int, int], float] = {}
        for score, c, ps, pe, *_r in overlaps:
            k = (c, ps, pe)
            b = best.get(k)
            if b is None or score > b:
                best[k] = score
        ranked = sorted(best.items(), key=lambda kv: (-kv[1], kv[0]))
        allowed = {kv[0] for kv in ranked[:max_motif_unique_peaks]}
        before_u, after_u = len(best), len(allowed)
        overlaps = [t for t in overlaps if (t[1], t[2], t[3]) in allowed]
        if after_u < before_u:
            print(
                f"[motif_tf] motif-unique-peaks cap={max_motif_unique_peaks}: "
                f"kept {after_u}/{before_u} unique peak interval(s) by max FIMO score; overlap rows "
                f"{len(overlaps)}.",
                file=sys.stderr,
            )

    # Boyle ``getPosterior_motif`` (viterbi.c) advances peak index ``i`` whenever the **peak**
    # BED start coordinate changes vs the previous row; it does not handle the same peak
    # reappearing after rows for other peaks. All ``peak_7`` lines for one peak interval must
    # therefore be **contiguous**, and peaks should not be interleaved in FIMO-score order.
    rows_sorted: list[tuple[str, int, int, float, int, int, str, str]] = []
    for sc, pch, ps, pe, mch, ms, me, ov in overlaps:
        line_out = f"{pch}\t{ps}\t{pe}\t{mch}\t{ms}\t{me}\t{ov}\n"
        rows_sorted.append((pch, ps, pe, -sc, ms, me, mch, line_out))
    rows_sorted.sort(key=lambda t: (t[0], t[1], t[2], t[3], t[4], t[5], t[6]))
    with open(out_peak7, "w", encoding="utf-8") as fo:
        for *_, line in rows_sorted:
            fo.write(line)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--outdir", required=True)
    p.add_argument("--tf", required=True)
    p.add_argument("--bam", required=True)
    p.add_argument("--ref", required=True)
    p.add_argument("--narrow-peaks-3", required=True, dest="narrow3")
    p.add_argument("--motif-transfac", required=True)
    p.add_argument("--fimo-root", required=True)
    p.add_argument("--genome", default="hg38")
    p.add_argument("--span", type=float, default=0.05)
    p.add_argument("--max-iter", type=int, default=100)
    p.add_argument("--threads", type=int, default=1)
    p.add_argument("--motif-number", type=int, default=10)
    p.add_argument("--assay", default="DNase", choices=("DNase", "ATAC-pe", "ATAC-se"))
    p.add_argument(
        "--fimo-top",
        type=int,
        default=20000,
        help="If >0: after merge + chrom filter, keep only this many rows in {tf}_fimo.bed "
        "(BED column 5 score, highest first) before intersecting peaks. 0 = keep all rows on those chroms.",
    )
    p.add_argument(
        "--motif-unique-peak-top-n",
        type=int,
        default=10000,
        dest="motif_unique_peak_top_n",
        help="If >0: after peak∩FIMO, retain overlaps only on the top N distinct peak intervals ranked by "
        "max FIMO score among hits on that peak (ties: genomic order). Filters peak_7 / peak_3; "
        "0 = unlimited.",
    )
    p.add_argument("--final-model", default="")
    p.add_argument(
        "--chrom-sizes",
        default="",
        help="Optional hg38 chrom.sizes (for PWM peak fallback slop); also set TRACE_CHROM_SIZES in runtime.",
    )
    p.add_argument(
        "--stop-after",
        default="full",
        choices=("full", "peaks", "dataproc"),
        help="full: run TRACE binary after dataProcessing; peaks: stop once {tf}_peak_7/_peak_3 exist; "
        "dataproc: stop after seq/slope/count from dataProcessing.",
    )
    p.add_argument(
        "--step-metrics-jsonl",
        default="",
        dest="step_metrics_jsonl",
        help="Append one JSON line per major sub-stage (wall time + getrusage RSS).",
    )
    args = p.parse_args()

    outdir = os.path.abspath(args.outdir)
    tf = args.tf
    os.makedirs(outdir, exist_ok=True)
    os.chdir(outdir)
    skip_m = os.path.join(outdir, TRACE_SKIP_EMPTY_MARKER)
    if os.path.isfile(skip_m):
        try:
            os.remove(skip_m)
        except OSError:
            pass

    step_log = (args.step_metrics_jsonl or "").strip() or None
    stop_after = str(args.stop_after or "full").strip().lower()

    narrow3 = os.path.abspath(args.narrow3)
    if not os.path.isfile(narrow3):
        sys.exit(f"missing narrow_peaks_3: {narrow3}")

    _validate_tf_matches_fimo_top_dir(args.fimo_root, tf)

    motif_transfac_p = Path(os.path.abspath(args.motif_transfac))
    lib_ids = _transfac_library_ids(motif_transfac_p)
    motif_transfac_id = _resolve_jaspar_motif_id(tf, motif_transfac_p, fimo_root=args.fimo_root)
    if motif_transfac_id not in lib_ids:
        sys.exit(
            f"[motif_tf] No JASPAR block with TRANSFAC ID {motif_transfac_id!r} in {motif_transfac_p} "
            f"(tf_list {tf!r}). Fix tf_list spelling, use the exact ID from the motif file (e.g. "
            "heterodimers ``Ahr::Arnt``), or point motif_transfac to the library you used for FIMO."
        )
    if motif_transfac_id != tf:
        print(
            f"[motif_tf] tf_list {tf!r} → JASPAR TRANSFAC ID {motif_transfac_id!r} "
            f"(for Boyle init_hmm; outputs still use tf_list name).",
            file=sys.stderr,
        )

    _mark_stage(outdir, "init_hmm", tf)
    t_init0 = time.perf_counter()
    init_model = _run_init_hmm_robust(
        outdir,
        motif_transfac_id,
        os.path.abspath(args.motif_transfac),
        args.motif_number,
        tf_list_label=tf,
    )
    _append_step_metrics_jsonl(step_log, stage="init_hmm", t0=t_init0, tf=tf, init_model=os.path.abspath(init_model))

    dp_prefix = os.path.join(outdir, tf)

    _mark_stage(outdir, "fimo_peak7_peak3", tf)
    t_fimo0 = time.perf_counter()
    fimo_names = _heterodimer_fimo_dir_candidates(tf, motif_transfac_id)
    if len(fimo_names) > 1:
        print(
            f"[motif_tf] union precomputed FIMO dir name(s) for tf_list={tf!r} / TRANSFAC={motif_transfac_id!r}: "
            f"{fimo_names}",
            file=sys.stderr,
        )
    try:
        fimo_tsvs = _collect_fimo_tsvs(args.fimo_root, tf, motif_transfac_id)
    except FileNotFoundError as e:
        _exit_or_skip_empty(outdir, tf, str(e))
    fimo_bed = os.path.join(outdir, f"{tf}_fimo.bed")
    _merge_fimo_tsvs_to_bed6(fimo_tsvs, fimo_bed, allowed_motif_ac=None)
    n_merge = _count_nonempty_bed_like_lines(fimo_bed)
    if n_merge < 1:
        n_body, n_coords = _fimo_tsv_stats_for_paths(fimo_tsvs)
        if _env_truthy("TRACE_PWM_PEAK_FALLBACK"):
            flank_fb = int(float(os.environ.get("TRACE_PWM_PEAK_FALLBACK_FLANK") or "0"))
            margin_fb = float(os.environ.get("TRACE_PWM_PEAK_FALLBACK_LOG_MARGIN") or "8")
            max_pwm_rows = int(float(os.environ.get("TRACE_PWM_PEAK_FALLBACK_MAX_LINES") or "80000"))
            cs_arg = (args.chrom_sizes or "").strip()
            fb_lines, fb_note = _pwm_peak_fallback_bed6_lines(
                narrow3=narrow3,
                ref_fa=os.path.abspath(args.ref),
                genome_hint=args.genome,
                chrom_sizes=cs_arg,
                flank_bp=flank_fb,
                transfac_path=motif_transfac_p,
                motif_transfac_id=motif_transfac_id,
                pwm_log_margin=margin_fb,
                pwm_max_lines=max_pwm_rows,
            )
            if fb_note and not fb_lines:
                print(fb_note, file=sys.stderr)
            if fb_lines:
                with open(fimo_bed, "w", encoding="utf-8") as fo:
                    fo.writelines(fb_lines)
                n_merge = len(fb_lines)
                print(fb_note, file=sys.stderr)
    if n_merge < 1:
        if n_body < 1:
            _exit_or_skip_empty(
                outdir,
                tf,
                f"[motif_tf] FIMO→BED: 0 rows for tf_list {tf!r} — all collected fimo.tsv file(s) are empty "
                f"or comment-only (no MEME hit table after removing '#'). FIMO returned no significant hits "
                f"at the scan threshold / genome, or output was never written. "
                f"Paths: {fimo_tsvs!r}. (PWM peak fallback disabled or produced no hits — set TRACE_PWM_PEAK_FALLBACK=1 "
                "or lower TRACE_PWM_PEAK_FALLBACK_LOG_MARGIN.)",
            )
        elif n_coords < 1:
            _exit_or_skip_empty(
                outdir,
                tf,
                f"[motif_tf] FIMO→BED: {n_body} non-comment row(s) for tf_list {tf!r} but none had valid "
                f"chrom/start/stop columns (expected MEME columns sequence_name, start, stop, or legacy 6-col). "
                f"paths {fimo_tsvs!r}.",
            )
        else:
            _exit_or_skip_empty(
                outdir,
                tf,
                f"[motif_tf] FIMO→BED produced 0 rows for tf_list {tf!r} after parsing (unexpected; "
                f"body={n_body}, coords_ok={n_coords}). paths {fimo_tsvs!r}.",
            )
    peak_chroms = _bed_chroms_first_column(narrow3)
    n_kept, _drop_ch = _filter_bed6_by_peak_chroms(fimo_bed, peak_chroms)
    if _drop_ch > 0:
        print(
            f"[motif_tf] {tf}: dropped {_drop_ch} FIMO BED row(s) on chroms not in narrow_peaks_3 "
            f"(typically alt/fix/unplaced vs peak chroms).",
            file=sys.stderr,
        )
    if n_kept < 1:
        _exit_or_skip_empty(
            outdir,
            tf,
            f"[motif_tf] All {n_merge} FIMO BED row(s) dropped by chrom filter for tf_list {tf!r}: "
            f"FIMO sequence_name vs narrow_peaks_3 still disagree after chr/1↔chr1 expansion (or no overlap on main chroms); "
            "verify FIMO FASTA seqnames match peak BED assembly.",
        )
    fimo_top_n = int(args.fimo_top)
    if fimo_top_n > 0:
        kept, before = _bed6_truncate_top_by_score(fimo_bed, fimo_top_n)
        print(
            f"[motif_tf] {tf}: fimo_top={fimo_top_n} — kept {kept}/{before} {tf}_fimo.bed row(s) by BED score (col 5).",
            file=sys.stderr,
        )
        if kept < 1:
            _exit_or_skip_empty(
                outdir,
                tf,
                f"[motif_tf] After score truncation, {tf}_fimo.bed is empty for tf_list {tf!r} "
                f"(try --fimo-top 0 or raise cap).",
            )
    peak7 = os.path.join(outdir, f"{tf}_peak_7.bed")
    _build_peak7(
        narrow3,
        fimo_bed,
        peak7,
        max_motif_unique_peaks=int(args.motif_unique_peak_top_n),
    )
    _n_before_peak7 = _count_nonempty_bed_like_lines(peak7)
    if _n_before_peak7 < 1:
        _exit_or_skip_empty(
            outdir,
            tf,
            f"[motif_tf] peak_7 is empty after intersect(narrow_peaks_3, FIMO BED) for tf_list {tf!r}: "
            f"no motif hits overlap called peaks — check assay/assembly/strand consistency or broaden peaks/FIMO scan.",
        )
    peak3_tf = os.path.join(outdir, f"{tf}_peak_3.bed")
    n_peak3 = _bed3_dedup_sorted(peak7, peak3_tf)
    dropped_7 = _restrict_peak7_to_peak3_bed(peak7, peak3_tf)
    if dropped_7:
        print(
            f"[motif_tf] {tf}: removed {dropped_7} peak_7 row(s) not in final {tf}_peak_3.bed (enforce motif-file ⊆ peak_3).",
            file=sys.stderr,
        )
    n_peak7 = _count_nonempty_bed_like_lines(peak7)
    if n_peak7 < 1:
        _exit_or_skip_empty(
            outdir,
            tf,
            f"[motif_tf] peak_7 empty after aligning to peak_3 for tf_list {tf!r} — unexpected.",
        )
    fimo_note = f"fimo_top={fimo_top_n}" if fimo_top_n > 0 else "fimo_top=0 (all merged hits on peak chroms)"
    mu_cap = int(args.motif_unique_peak_top_n)
    mu_note = f"motif_unique_peak_top_n={mu_cap}" if mu_cap > 0 else "motif_unique_peak_top_n=0 (no cap)"
    print(
        f"[motif_tf] {tf}: {fimo_note}; {mu_note}; peak_7 (7-col motif-file) rows={n_peak7}; "
        f"peak_3 (BED3) unique peaks={n_peak3} → {peak3_tf!r}",
        file=sys.stderr,
    )
    _append_step_metrics_jsonl(
        step_log,
        stage="fimo_peak7_peak3",
        t0=t_fimo0,
        tf=tf,
        rows_peak7=int(n_peak7),
        rows_peak3=int(n_peak3),
    )

    _write_trace_wdl_prep_checkpoint(
        outdir,
        tf,
        peak7=os.path.abspath(peak7),
        peak3=os.path.abspath(peak3_tf),
        init_model=os.path.abspath(init_model),
    )

    if stop_after == "peaks":
        return

    _mark_stage(outdir, "data_processing", f"assay={args.assay} span={args.span}")
    t_dp0 = time.perf_counter()
    dp_cmd = [
        sys.executable,
        DATA_PROC,
        peak3_tf,
        os.path.abspath(args.bam),
        os.path.abspath(args.ref),
        "--genome",
        args.genome,
        "--span",
        str(args.span),
        "--prefix",
        dp_prefix,
    ]
    if args.assay == "ATAC-pe":
        dp_cmd.extend(["--atac-seq", "pe"])
    elif args.assay == "ATAC-se":
        dp_cmd.extend(["--atac-seq", "se"])
    try:
        subprocess.check_call(dp_cmd)
    except subprocess.CalledProcessError as e:
        sys.exit(
            f"dataProcessing failed (exit {e.returncode}) for tf_list={tf!r}: "
            f"peak_3={peak3_tf!r} — must match TRACE --peak-file (Boyle-Lab README); "
            "check BAM/REF paths and Boyle dataProcessing stderr."
        )
    _append_step_metrics_jsonl(step_log, stage="data_processing", t0=t_dp0, tf=tf, prefix=dp_prefix)

    seq_f = f"{dp_prefix}_seq.txt"
    slo_f = f"{dp_prefix}_slope_2.txt"
    cnt_f = f"{dp_prefix}_count.txt"
    for req in (seq_f, slo_f, cnt_f):
        if not os.path.isfile(req):
            sys.exit(f"missing dataProcessing output: {req}")

    if stop_after == "dataproc":
        return

    final_base = args.final_model.strip() or f"{tf}_final_model.txt"
    # Positional inputs: Boyle src/esthmm.c assigns argv[optind++] → seqfile, countfile, slopefile.
    peak3_tf_abs = os.path.abspath(peak3_tf)
    trace_cmd = [
        TRACE_BIN,
        seq_f,
        cnt_f,
        slo_f,
        "--initial-model",
        init_model,
        "--final-model",
        final_base,
        "--peak-file",
        peak3_tf_abs,
        "--motif-file",
        os.path.abspath(peak7),
        "--thread",
        str(args.threads),
        "--max-inter",
        str(args.max_iter),
    ]
    _mark_stage(outdir, "trace_binary", f"max_iter={args.max_iter} threads={args.threads}")
    _raise_stack_limit()
    t_tr0 = time.perf_counter()
    try:
        subprocess.check_call(
            trace_cmd, env=_trace_subprocess_env(args.threads), **_trace_subprocess_call_kwargs()
        )
    except subprocess.CalledProcessError as e:
        # EM instability (e.g. ``ERROR: -inf gamma``) or SIGSEGV often improve with a smaller PWM cluster
        # count — retry once with a single-cluster init only (keeps same dataProcessing outputs).
        if args.motif_number > 1:
            print(
                f"[motif_tf] TRACE binary failed (exit {e.returncode}) for tf_list {tf!r}; "
                f"retrying Boyle EM with --motif-number 1 init only (same seq/count/slope/peaks).",
                file=sys.stderr,
            )
            init_model = _run_init_hmm_robust(
                outdir,
                motif_transfac_id,
                os.path.abspath(args.motif_transfac),
                1,
                tf_list_label=tf,
                attempts_override=[1],
            )
            trace_cmd[5] = os.path.abspath(init_model)
            try:
                subprocess.check_call(
                    trace_cmd,
                    env=_trace_subprocess_env(args.threads),
                    **_trace_subprocess_call_kwargs(),
                )
            except subprocess.CalledProcessError as e2:
                _trace_retry_lower_max_iter_or_exit(tf, e, e2, trace_cmd, args.threads)
        else:
            # Already single-cluster: common on small peaks is immediate SIGSEGV (-11) — try a lower EM cap.
            if e.returncode < 0 and int(args.max_iter) > 35:
                print(
                    f"[motif_tf] TRACE binary failed (exit {e.returncode}) for tf_list {tf!r} "
                    f"with --motif-number 1; retrying with --max-inter 35.",
                    file=sys.stderr,
                )
                trace_cmd[-1] = "35"
                try:
                    subprocess.check_call(
                        trace_cmd,
                        env=_trace_subprocess_env(args.threads),
                        **_trace_subprocess_call_kwargs(),
                    )
                except subprocess.CalledProcessError as e2:
                    sys.exit(
                        f"TRACE binary failed after --max-inter 35 retry (exit {e2.returncode}) for tf_list {tf!r}. "
                        f"First exit={e.returncode}. Check Slurm *.out for Boyle errors."
                    )
            else:
                sys.exit(
                    f"TRACE binary failed (exit {e.returncode}) for tf_list {tf!r} — if negative, often SIGSEGV; "
                    f"else check Boyle stdout for ``ERROR:``. reduce max_iter/fimo/motif_unique_peak_top_n peaks/motif_number threads."
                )
    _append_step_metrics_jsonl(step_log, stage="trace_binary", t0=t_tr0, tf=tf, final_model=final_base)


if __name__ == "__main__":
    main()
