"""Gate peak regions when the user supplies BAM/FASTQ/fragments but no peaks file.

Chromosome identity, reference length, and coordinate checks live in
``chromosome_compatibility``. ``assess_peaks_file`` remains the format gate.
The peaks gate calls the shared check once a peaks file is readable.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .registry import caller_requires_peaks, normalize_assay

PEAKS_SOURCE_SUPPLY = "supply"
PEAKS_SOURCE_MACS2 = "macs2"
# ACCESS-ATAC driver MACS2 when peaks= is omitted (access_atac_benchmark default).
PEAKS_SOURCE_INTERNAL = "internal"
VALID_PEAKS_SOURCES = frozenset(
    {PEAKS_SOURCE_SUPPLY, PEAKS_SOURCE_MACS2, PEAKS_SOURCE_INTERNAL}
)

# Bundled with K562_ATAC / GM12878_ATAC templates — not access_atac_benchmark deaminase peaks.
_DEAMINASE_DISCOURAGED_PEAK_MARKERS = (
    "ENCFF855PCP",
    "ENCFF346CZA",
    "ENCODE_ATAC",
)


def peaks_path_provided(peaks: str | None) -> bool:
    if peaks is None:
        return False
    p = str(peaks).strip()
    return bool(p) and not p.startswith("{")


def assess_peaks_file(
    peaks: str | None,
    *,
    exists: bool | None = None,
    nonempty: bool | None = None,
    sample_text: str | None = None,
    local_probe: bool = True,
) -> dict[str, Any]:
    """Validate a supplied peaks BED/narrowPeak before prepare_run succeeds.

    ``exists`` / ``nonempty`` / ``sample_text`` come from the execution host when
    probed. When those are omitted and ``local_probe`` is True, the path is
    inspected on the local filesystem (unit tests / same-host runs).
    """
    if not peaks_path_provided(peaks):
        return {
            "ok": False,
            "error": "peaks path missing",
            "code": "peaks_missing",
        }
    path = str(peaks).strip()
    text = sample_text
    file_exists = exists
    file_nonempty = nonempty

    if local_probe and file_exists is None:
        p = Path(path)
        file_exists = p.is_file()
        if file_exists:
            try:
                file_nonempty = p.stat().st_size > 0
            except OSError:
                file_nonempty = False
            if file_nonempty and text is None:
                try:
                    text = p.read_text(encoding="utf-8", errors="replace")[:65536]
                except OSError as exc:
                    return {
                        "ok": False,
                        "error": f"peaks not readable: {path} ({exc})",
                        "code": "peaks_unreadable",
                        "peaks": path,
                    }

    if file_exists is False:
        return {
            "ok": False,
            "error": f"peaks path does not exist: {path}",
            "code": "peaks_not_found",
            "peaks": path,
        }
    if file_nonempty is False:
        return {
            "ok": False,
            "error": f"peaks file is empty: {path}",
            "code": "peaks_empty",
            "peaks": path,
        }

    if text is not None:
        rows = 0
        bad = 0
        chroms: set[str] = set()
        for line in text.splitlines():
            s = line.strip()
            if not s or s.startswith(("#", "track", "browser")):
                continue
            parts = s.split("\t") if "\t" in s else s.split()
            if len(parts) < 3:
                bad += 1
                continue
            try:
                start, end = int(parts[1]), int(parts[2])
            except ValueError:
                bad += 1
                continue
            if end <= start:
                bad += 1
                continue
            rows += 1
            chroms.add(parts[0])
        if rows < 1:
            return {
                "ok": False,
                "error": (
                    f"peaks file has no valid BED/narrowPeak intervals: {path}"
                    + (f" ({bad} malformed line(s) in sample)" if bad else "")
                ),
                "code": "peaks_invalid_format",
                "peaks": path,
                "n_valid": 0,
                "n_malformed_sample": bad,
            }
        return {
            "ok": True,
            "peaks": path,
            "n_valid_sample": rows,
            "n_malformed_sample": bad,
            "chromosomes_sample": sorted(chroms),
            "code": "peaks_ok",
        }

    # Existence/non-empty confirmed remotely but content not sampled yet.
    return {
        "ok": True,
        "peaks": path,
        "code": "peaks_ok",
        "content_checked": False,
    }


def deaminase_peaks_gate_required(*, caller: str | None, assay: str | None) -> bool:
    """Deaminase runs need explicit peaks strategy even when registry marks peaks optional."""
    if (normalize_assay(assay) if assay else "") != "deaminase":
        return False
    name = (caller or "").strip().casefold().replace("_", "-")
    return name in ("access-atac", "accessatac")


def peaks_gate_applies(
    caller_info: dict[str, Any] | None,
    *,
    caller: str | None = None,
    assay: str | None = None,
) -> bool:
    if caller_requires_peaks(caller_info):
        return True
    return deaminase_peaks_gate_required(caller=caller, assay=assay)


def assay_is_scatac(assay: str | None) -> bool:
    """True for scATAC and for pseudo-bulk ATAC built from scATAC fragments."""
    raw = (assay or "").strip().lower().replace("_", " ").replace("-", " ")
    compact = raw.replace(" ", "")
    if compact in {"scatac", "scatacseq"}:
        return True
    if "pseudobulk" in compact and "atac" in compact:
        return True
    return normalize_assay(assay or "") == "scATAC"


def encode_bulk_atac_peak_warning(peaks_path: str, *, assay: str | None) -> str | None:
    """Warn when a bulk ATAC ENCODE peak file is attached to the wrong assay.

    GM12878_scATAC / K562_scATAC templates list ENCFF346CZA / ENCFF855PCP because
    those are the bulk ATAC peak tracks. The benchmark caller does not use them:
    scatac_pseudobulk writes MACS2 peaks and the generated ``*_lib_pe_bulk`` sample
    points at that narrowPeak. Those ENCODE files also contain chromosomes absent
    from the pseudo-bulk compact (chrY). DNase2TF iterates chromosomes from the
    peak BED; a missing ``*_chrY.txt`` errors inside mclapply and that worker's
    other chromosomes are discarded.
    """
    low = peaks_path.lower()
    marker = next((m for m in _DEAMINASE_DISCOURAGED_PEAK_MARKERS if m.lower() in low), None)
    if marker is None:
        return None
    if deaminase_peaks_gate_required(caller=None, assay=assay) or (
        normalize_assay(assay or "") == "deaminase"
    ):
        return (
            f"Peaks path looks like ENCODE bulk ATAC ({marker}), not MACS2 on the "
            "deaminase BAM. Pipeline access_atac_benchmark omits peaks and calls "
            "MACS2 BAMPE on K562_foodie_ACCESS (q=0.05). Prefer peaks_source=macs2 "
            "unless the user explicitly chose these peaks."
        )
    if assay_is_scatac(assay):
        return (
            f"Peaks path looks like ENCODE bulk ATAC ({marker}), not MACS2 on the "
            "scATAC pseudo-bulk BAM. Benchmark scATAC (GM12878_scATAC_lib_pe_bulk) "
            "calls MACS2 on pseudo_bulk.paired.bam. This ENCODE file includes "
            "chromosomes the pseudo-bulk compact does not (chrY); DNase2TF then "
            "aborts that mclapply worker and drops its other chromosomes. "
            "Prefer peaks_source=macs2 unless the user explicitly chose these peaks."
        )
    return None


def deaminase_peaks_supply_warning(peaks_path: str) -> str | None:
    return encode_bulk_atac_peak_warning(peaks_path, assay="deaminase")


def normalize_peaks_source(value: str | None) -> str | None:
    if value is None:
        return None
    v = str(value).strip().lower().replace("_", "-")
    if not v or v.startswith("{"):
        return None
    if v in ("supply", "provide", "user", "external", "bed", "narrowpeak"):
        return PEAKS_SOURCE_SUPPLY
    if v in ("macs2", "macs", "call", "call-peaks", "peak-calling"):
        return PEAKS_SOURCE_MACS2
    if v in ("internal", "caller", "access", "access-internal", "access-macs2"):
        return PEAKS_SOURCE_INTERNAL
    return v if v in VALID_PEAKS_SOURCES else None


def _deaminase_choices() -> list[dict[str, str]]:
    return [
        {
            "peaks_source": PEAKS_SOURCE_SUPPLY,
            "meaning": (
                "Use peaks BED/narrowPeak the user provides (preferred when available). "
                "Do not attach ENCODE bulk ATAC peaks unless explicitly requested."
            ),
        },
        {
            "peaks_source": PEAKS_SOURCE_INTERNAL,
            "meaning": (
                "No peaks file — ACCESS-ATAC calls MACS2 BAMPE inside the ACCESS job "
                "(access_atac_benchmark / K562_deaminase TOML: omit peaks= on prepare_run). "
                "BAMPE --nomodel --shift -100 --extsize 200 -q 0.05; no filter_peaks.py."
            ),
        },
        {
            "peaks_source": PEAKS_SOURCE_MACS2,
            "meaning": (
                "Optional: external run_peak_calling (biotools MACS2 + blacklist/chrom "
                "filter) then prepare_run(peaks=...). Slightly different from pipeline "
                "internal MACS2 — use only when the user asks for that prep step."
            ),
        },
    ]


def _scatac_choices() -> list[dict[str, str]]:
    return [
        {
            "peaks_source": PEAKS_SOURCE_MACS2,
            "meaning": (
                "MACS2 on the scATAC pseudo-bulk BAM (benchmark default: "
                "call_peaks=1 during run_scatac_pseudobulk, or run_peak_calling on "
                "pseudo_bulk.paired.bam). This is the peak set used by "
                "GM12878_scATAC_lib_pe_bulk. Do not pass ENCFF346CZA / ENCFF855PCP."
            ),
        },
        {
            "peaks_source": PEAKS_SOURCE_SUPPLY,
            "meaning": (
                "Use a peaks BED the user explicitly chose. Bundled ENCODE bulk ATAC "
                "peaks (ENCFF346CZA, ENCFF855PCP) are the bulk-ATAC track, not the "
                "scATAC benchmark peaks."
            ),
        },
    ]


def plan_peaks_source(
    *,
    stage: str,
    caller: str | None = None,
    peaks: str | None = None,
    peaks_source: str | None = None,
    confirm_peaks_source: bool = False,
    bam: str | None = None,
    assay: str | None = None,
    out_name: str | None = None,
    macs_peaks_out_name: str | None = None,
    genome: str | None = None,
    genome_size: str | None = None,
    peaks_assessment: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a peaks-source plan for the agent/user to confirm."""
    deaminase_gate = deaminase_peaks_gate_required(caller=caller, assay=assay)
    scatac = assay_is_scatac(assay)
    if deaminase_gate:
        choices = _deaminase_choices()
    elif scatac:
        choices = _scatac_choices()
    else:
        choices = [
            {
                "peaks_source": PEAKS_SOURCE_SUPPLY,
                "meaning": (
                    "Provide an existing peaks BED/narrowPeak (ENCODE, prior MACS2, etc.) "
                    "via peaks= on prepare_run."
                ),
            },
            {
                "peaks_source": PEAKS_SOURCE_MACS2,
                "meaning": (
                    "Run MACS2 on the alignment first (run_peak_calling on BAM, or "
                    "call_peaks=1 on scATAC pseudo-bulk), then pass peaks.narrowPeak."
                ),
            },
        ]

    if peaks_path_provided(peaks):
        p = str(peaks).strip()
        warn = encode_bulk_atac_peak_warning(p, assay=assay)
        explicit = normalize_peaks_source(peaks_source)
        # Bundled ENCODE bulk ATAC files are not the scATAC/deaminase benchmark peaks.
        # After confirmation, peaks_source=macs2 must not keep that file.
        mismatched = bool(warn) and (deaminase_gate or scatac)
        keep_file = not mismatched or (
            confirm_peaks_source
            and explicit == PEAKS_SOURCE_SUPPLY
        )
        if mismatched and not keep_file and not (
            confirm_peaks_source and explicit == PEAKS_SOURCE_MACS2
        ):
            return {
                "stage": stage,
                "caller": caller,
                "assay": assay,
                "choices": choices,
                "bam": bam,
                "needs_confirmation": True,
                "confirmed": False,
                "proposed_peaks_source": PEAKS_SOURCE_MACS2,
                "peaks": p,
                "warnings": [warn],
                "questions": [
                    "This peaks file is ENCODE bulk ATAC, not the benchmark peak set. "
                    "Confirm peaks_source=macs2 (MACS2 on this assay's BAM), or "
                    "peaks_source=supply with confirm_peaks_source=True to keep this file."
                ],
                "next": (
                    "Show peaks_plan to the user. Re-call with confirm_peaks_source=True and "
                    "peaks_source='supply' to keep this path, or peaks_source='macs2' + "
                    "confirm_peaks_source=True then run_peak_calling (or scATAC call_peaks=1) "
                    "before prepare_run."
                ),
            }
        if keep_file:
            # prepare_run / plan_peaks_source pass peaks_assessment after probing
            # the execution host. Path-only planning without a probe still accepts
            # the string; the hard gate is prepare_run via _peaks_source_gate.
            if peaks_assessment is not None and not peaks_assessment.get("ok"):
                return {
                    "stage": stage,
                    "caller": caller,
                    "assay": assay,
                    "choices": choices,
                    "bam": bam,
                    "needs_confirmation": True,
                    "confirmed": False,
                    "peaks_source": PEAKS_SOURCE_SUPPLY,
                    "peaks": p,
                    "peaks_assessment": peaks_assessment,
                    "error": peaks_assessment.get("error") or "peaks path invalid",
                    "questions": [
                        "Fix or replace the peaks file, then re-call with peaks=/path "
                        "to a non-empty BED/narrowPeak on the execution host."
                    ],
                    "next": (
                        "prepare_run refuses missing, empty, or malformed peaks. "
                        "Supply a valid peaks path, or peaks_source='macs2' + "
                        "confirm_peaks_source=True then run_peak_calling."
                    ),
                }
            out: dict[str, Any] = {
                "stage": stage,
                "caller": caller,
                "needs_confirmation": False,
                "confirmed": True,
                "peaks_source": PEAKS_SOURCE_SUPPLY,
                "peaks": p,
                "rationale": "User-supplied peaks path.",
            }
            if peaks_assessment is not None:
                out["peaks_assessment"] = peaks_assessment
            if warn and confirm_peaks_source:
                out["warnings"] = [warn]
            return out

    explicit = normalize_peaks_source(peaks_source)
    base: dict[str, Any] = {
        "stage": stage,
        "caller": caller,
        "choices": choices,
        "bam": bam,
        "assay": assay,
    }
    if deaminase_gate:
        base["benchmark_note"] = (
            "FOODIE / K562_deaminase reference data: do not attach ENCODE ATAC peaks; "
            "MACS2 on the deaminase BAM matches access_atac_benchmark."
        )
    elif scatac:
        base["benchmark_note"] = (
            "Benchmark scATAC uses MACS2 peaks on the pseudo-bulk BAM "
            "(generated *_lib_pe_bulk sample). ENCFF346CZA / ENCFF855PCP are the "
            "bulk ATAC peak tracks shipped beside the fragments, not that MACS2 set."
        )

    default_when_missing = (
        PEAKS_SOURCE_INTERNAL if deaminase_gate else PEAKS_SOURCE_MACS2
    )
    if not confirm_peaks_source:
        q = (
            "No peaks file for deaminase ACCESS-ATAC. Do you have peaks to provide "
            "(peaks=/path, peaks_source=supply)? If not, benchmark default is internal "
            "MACS2 in the ACCESS job (peaks_source=internal, omit peaks= on prepare_run)."
            if deaminase_gate
            else
            "No peaks file was given. Will you supply peaks, or call peaks with MACS2 "
            "on this BAM (benchmark default for scATAC pseudo-bulk)?"
        )
        return {
            **base,
            "needs_confirmation": True,
            "confirmed": False,
            "proposed_peaks_source": explicit or default_when_missing,
            "questions": [q],
            "next": (
                "Show choices to the user, then re-call with peaks_source='supply'|'internal'|"
                "'macs2' and confirm_peaks_source=True. For supply, also pass peaks=/path."
            ),
        }

    if explicit is None:
        explicit = default_when_missing

    if explicit not in VALID_PEAKS_SOURCES:
        return {
            **base,
            "needs_confirmation": True,
            "confirmed": False,
            "error": f"unknown peaks_source {peaks_source!r}",
        }

    if explicit == PEAKS_SOURCE_SUPPLY:
        return {
            **base,
            "needs_confirmation": True,
            "confirmed": False,
            "peaks_source": PEAKS_SOURCE_SUPPLY,
            "error": "peaks path missing",
            "questions": ["peaks_source=supply requires peaks=/path/to/peaks.bed"],
            "next": "Re-call with peaks= set to the BED/narrowPeak on the execution host.",
        }

    if explicit == PEAKS_SOURCE_INTERNAL:
        if not deaminase_gate:
            return {
                **base,
                "needs_confirmation": True,
                "confirmed": False,
                "error": "peaks_source=internal is only for ACCESS-ATAC deaminase runs",
            }
        return {
            **base,
            "needs_confirmation": False,
            "confirmed": True,
            "peaks_source": PEAKS_SOURCE_INTERNAL,
            "omit_peaks_on_prepare_run": True,
            "rationale": (
                "Omit peaks= on prepare_run; ACCESS-ATAC driver runs internal MACS2 "
                "(access_atac_benchmark parity)."
            ),
            "next": (
                "prepare_run(..., peaks_source='internal', confirm_peaks_source=True) "
                "without peaks= — the ACCESS job calls MACS2 when peaks are empty."
            ),
        }

    from .peak_calling_plan import require_peak_assay, resolve_peak_genome

    canon_assay, refused = require_peak_assay(assay)
    if refused is not None:
        return {**base, **refused, "choices": choices}
    build, gsize = resolve_peak_genome(genome, genome_size)
    if not build or not gsize:
        from .genome_refs import genome_clarification_needed

        clarified = genome_clarification_needed()
        return {
            **base,
            **clarified,
            "needs_confirmation": True,
            "confirmed": False,
            "peaks_source": PEAKS_SOURCE_MACS2,
            "error": clarified.get("error") or (
                "peaks_source=macs2 requires a genome assembly so MACS2 -g "
                "(genome-size) can be set before peak calling."
            ),
            "next": (
                "Pass genome='hg38'|'hg19'|'mm39'|'mm10' (and optional genome_size) "
                "with peaks_source='macs2' before run_peak_calling / prepare_run."
            ),
        }
    peak_run = macs_peaks_out_name or (f"{out_name}_macs_peaks" if out_name else "macs_peaks")
    peak_path = f"{{runs_root}}/{peak_run}/peaks.narrowPeak"
    macs_assay = canon_assay
    return {
        **base,
        "needs_confirmation": False,
        "confirmed": True,
        "needs_peaks_prep": True,
        "peaks_source": PEAKS_SOURCE_MACS2,
        "genome": build,
        "genome_size": gsize,
        "rationale": (
            "MACS2 peak calling on the deaminase BAM (ACCESS-ATAC benchmark parity)."
            if deaminase_gate
            else "MACS2 peak calling on the input BAM before footprint calling."
        ),
        "suggested_peak_calling": {
            "tool": "run_peak_calling",
            "bam": bam,
            "out_name": peak_run,
            "assay": macs_assay,
            "genome": build,
            "genome_size": gsize,
            "expected_peaks": peak_path.replace("{runs_root}", "<runs_root>"),
        },
        "next": (
            f"Call plan_peak_calling(bam=..., out_name='{peak_run}', assay='{macs_assay}', "
            f"genome='{build}'), then run_peak_calling(..., confirm_peak_calling=True, "
            f"genome='{build}'). MACS2 -g={gsize}. "
            f"Then prepare_run(..., peaks='<runs_root>/{peak_run}/peaks.narrowPeak', ...)."
        ),
    }
