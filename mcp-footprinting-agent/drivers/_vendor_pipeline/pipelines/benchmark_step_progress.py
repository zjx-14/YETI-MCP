"""Live progress monitoring and atomic JSON checkpoints for long benchmark steps.

Wired for all main-line ``*_benchmark`` packages via:

- ``benchmark_caller_step.run_caller_step`` — footprint caller (core)
- ``benchmark_motif_step.run_motif_step`` — footprint_motif TF annotate (post)
- ``benchmark_evaluate_step.run_evaluate_step`` + ``benchmark_evaluate.run_evaluation`` (post)
- ``hint_benchmark/mpbs_tc`` — HINT literature MPBS TC (post)
- ``utils.pipeline.BasePipeline._run_step_profiled`` — in-container multi-step callers
  (Wellington, Neph, TOBIAS snakemake steps, Footprint-tools, …)

Sixteen end-to-end methods on the shared panel (``benchmark_mpbs/dispatch.TOOL_MPBS`` +
``hint_benchmark`` MPBS extensions): HINT, Wellington, DNase2TF, Footprint-tools,
ACCESS-ATAC, Neph, MILLIPEDE, FLR, TOBIAS, PIQ, BinDNase, CENTIPEDE, msCentipede,
TraceBIND, peaks-FIMO, ChromBPNet, scPrinter (+ peaks_fimo_benchmark baseline).

Unit-level live files (under each ``work_dir``):

- ``run_metrics/current_step.txt`` — active step and percent
- ``run_metrics/step_progress.tsv`` — milestone log
- ``run_metrics/caller_progress.json`` — caller checkpoint
- ``footprint_motif/progress.json`` — motif TF progress
- ``evaluate/progress.json`` + ``evaluate/metrics.partial.json`` — evaluate progress
- ``evaluate/mpbs_tc/`` — HINT MPBS TC checkpoints
- ``evaluate/mpbs_peak/progress.json`` + ``metrics.partial.json`` — peak MPBS (15 tools + dispatch)

**Policy:** end-to-end and ``run_*_benchmark`` / ``run_evaluate_step`` paths **must** emit the above.
One-off backfill (``scripts/backfill_mpbs_peak_main.py``, Slurm array ``mpbs_main*``) may run without
progress requirements; do not rely on backfill for monitoring.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_PROGRESS_TSV_HEADER = (
    "ts_utc\tphase\tstep_id\tstep_name\tdone\ttotal\tpct\tmessage\n"
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_unit_progress_dirs(work_dir: Path | str) -> None:
    """Create run_metrics + evaluate MPBS dirs before StepProgress or Slurm wrappers write."""
    wd = Path(work_dir)
    (wd / "run_metrics").mkdir(parents=True, exist_ok=True)
    (wd / "evaluate" / "mpbs_tc").mkdir(parents=True, exist_ok=True)
    (wd / "evaluate" / "mpbs_peak").mkdir(parents=True, exist_ok=True)


def write_json_checkpoint(path: Path, payload: dict[str, Any]) -> None:
    """Atomic JSON write (crash-safe partial results)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = dict(payload)
    body.setdefault("updated_at", utc_now_iso())
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(body, indent=2), encoding="utf-8")
    os.replace(tmp, path)


class StepProgress:
    """
    Unit-level progress under ``{work_dir}/run_metrics/``:

    - ``current_step.txt`` — overwritten on each ``start`` / ``tick``
    - ``step_progress.tsv`` — append-only milestones (fsync)
    - optional ``checkpoint_path`` — JSON snapshot via ``checkpoint()``
    """

    def __init__(
        self,
        work_dir: Path,
        *,
        phase: str,
        step_id: str,
        step_name: str,
        checkpoint_path: Path | None = None,
        log_every_pct: float = 5.0,
        heartbeat_sec: float = 60.0,
    ) -> None:
        self.work_dir = Path(work_dir)
        self.phase = phase
        self.step_id = step_id
        self.step_name = step_name
        self.checkpoint_path = Path(checkpoint_path) if checkpoint_path else None
        self.log_every_pct = log_every_pct
        self.heartbeat_sec = heartbeat_sec
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._started_mono = time.monotonic()
        self._last_message = ""
        self._last_pct: float | None = None
        self._last_done: float | None = None
        self._last_total: float | None = None
        # Nested steps share current_step.txt. Only the writer that last called
        # start() may refresh it; a parent heartbeat must not wipe the live step.
        self._writer = f"{time.time_ns():x}-{step_id}"
        ensure_unit_progress_dirs(self.work_dir)
        self.metrics_dir = self.work_dir / "run_metrics"
        self.current_path = self.metrics_dir / "current_step.txt"
        self.progress_tsv = self.metrics_dir / "step_progress.tsv"
        self._last_logged_pct = -1.0
        self._started_at = utc_now_iso()
        if not self.progress_tsv.is_file():
            self.progress_tsv.write_text(_PROGRESS_TSV_HEADER, encoding="utf-8")

    def start(self, message: str = "") -> None:
        self._started_at = utc_now_iso()
        self._started_mono = time.monotonic()
        text = message or "started"
        self._remember(text)
        self._write_current(text, claim=True)
        self._append_tsv(0, 0, text)
        logger.info("[%s] start %s — %s", self.step_id, self.step_name, text)
        self._start_heartbeat()

    def tick(
        self,
        done: int | float,
        total: int | float,
        message: str = "",
        *,
        force_log: bool = False,
    ) -> None:
        total_f = float(total) if total else 0.0
        done_f = float(done)
        pct = (100.0 * done_f / total_f) if total_f > 0 else 0.0
        msg = message or f"{done_f:.0f}/{total_f:.0f}"
        self._remember(msg, pct=pct, done=done_f, total=total_f)
        self._write_current(msg, pct=pct, done=done_f, total=total_f)
        should_log = force_log
        if total_f > 0 and not should_log:
            if pct - self._last_logged_pct >= self.log_every_pct or pct >= 99.9:
                should_log = True
                self._last_logged_pct = pct
        if should_log:
            logger.info(
                "[%s] progress %s/%s (%.1f%%) %s — %s",
                self.step_id,
                int(done_f) if done_f == int(done_f) else done_f,
                int(total_f) if total_f == int(total_f) else total_f,
                pct,
                self.step_name,
                msg,
            )
            self._append_tsv(done_f, total_f, msg)

    def checkpoint(self, payload: dict[str, Any]) -> None:
        if not self.checkpoint_path:
            return
        body = {
            "phase": self.phase,
            "step_id": self.step_id,
            "step_name": self.step_name,
            "started_at": self._started_at,
            **payload,
        }
        write_json_checkpoint(self.checkpoint_path, body)

    def finish(self, message: str = "ok", *, exit_code: int = 0) -> None:
        self._stop_heartbeat()
        failed = exit_code != 0
        if not self._owns_file():
            # A child step already owns the live line. Record the failure on that
            # line instead of replacing it with this wrapper's empty percent.
            if failed:
                self._stamp_failure(message)
            return
        pct = 100.0 if not failed else self._last_pct
        done = None if not failed else self._last_done
        total = None if not failed else self._last_total
        self._write_current(
            message,
            pct=pct,
            done=done,
            total=total,
            exit_code=exit_code,
            claim=True,
        )
        if failed:
            done_n = self._last_done if self._last_done is not None else 0
            total_n = self._last_total if self._last_total is not None else 0
            self._append_tsv(done_n, total_n, f"failed:{message}")
        else:
            self._append_tsv(1, 1, message)
        logger.info(
            "[%s] finish %s — %s",
            self.step_id,
            self.step_name,
            message if not failed else f"failed:{message}",
        )

    def _remember(
        self,
        message: str,
        *,
        pct: float | None = None,
        done: float | None = None,
        total: float | None = None,
    ) -> None:
        with self._lock:
            self._last_message = message
            self._last_pct = pct
            self._last_done = done
            self._last_total = total

    def _start_heartbeat(self) -> None:
        self._stop_heartbeat()
        if self.heartbeat_sec <= 0:
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._heartbeat_loop,
            name=f"step-heartbeat-{self.step_id}",
            daemon=True,
        )
        self._thread.start()

    def _stop_heartbeat(self) -> None:
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2)

    def _heartbeat_loop(self) -> None:
        while not self._stop.wait(self.heartbeat_sec):
            with self._lock:
                message = self._last_message or "running"
                pct = self._last_pct
                done = self._last_done
                total = self._last_total
            elapsed = time.monotonic() - self._started_mono
            text = f"heartbeat {message} elapsed_s={elapsed:.0f}"
            self._write_current(text, pct=pct, done=done, total=total)
            logger.info("[%s] %s — %s", self.step_id, self.step_name, text)

    def _file_writer(self) -> str | None:
        """Owner token in current_step.txt. None if the file is absent."""
        if not self.current_path.is_file():
            return None
        try:
            text = self.current_path.read_text(encoding="utf-8")
        except OSError:
            return None
        for line in text.splitlines():
            if line.startswith("writer="):
                return line.split("=", 1)[1].strip()
        return ""

    def _owns_file(self) -> bool:
        owner = self._file_writer()
        if owner is None or owner == "":
            return True
        return owner == self._writer

    def _stamp_failure(self, message: str) -> None:
        """Mark the live step failed without dropping its id or percent."""
        if not self.current_path.is_file():
            self._write_current(
                message,
                pct=self._last_pct,
                done=self._last_done,
                total=self._last_total,
                exit_code=1,
                claim=True,
            )
            return
        try:
            text = self.current_path.read_text(encoding="utf-8")
        except OSError:
            return
        rows: dict[str, str] = {}
        order: list[str] = []
        for line in text.splitlines():
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if key not in rows:
                order.append(key)
            rows[key] = value.strip()
        rows["message"] = message.replace("\n", " ")
        rows["exit_code"] = "1"
        rows["updated_at"] = utc_now_iso()
        if "pct" not in rows and self._last_pct is not None:
            rows["pct"] = f"{self._last_pct:.2f}"
        for key in ("message", "exit_code", "updated_at", "pct"):
            if key in rows and key not in order:
                order.append(key)
        body = "\n".join(f"{key}={rows[key]}" for key in order if key in rows) + "\n"
        self._replace_text(self.current_path, body)

    def _replace_text(self, path: Path, body: str) -> None:
        """Write ``path`` via a per-thread temp name.

        Heartbeat and ``tick`` used to share ``current_step.tmp``. One ``os.replace``
        removed that file and the other thread raised ``FileNotFoundError``, which
        aborted MPBS scoring.
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        with self._lock:
            try:
                tmp.write_text(body, encoding="utf-8")
                os.replace(tmp, path)
            finally:
                if tmp.exists():
                    tmp.unlink()

    def _write_current(
        self,
        message: str,
        *,
        pct: float | None = None,
        done: float | None = None,
        total: float | None = None,
        exit_code: int | None = None,
        claim: bool = False,
    ) -> None:
        if not claim and not self._owns_file():
            self._stop_heartbeat()
            return
        lines = [
            f"phase={self.phase}",
            f"step_id={self.step_id}",
            f"step_name={self.step_name}",
            f"updated_at={utc_now_iso()}",
            "message=" + message.replace("\n", " "),
            f"writer={self._writer}",
        ]
        if pct is not None:
            lines.append(f"pct={pct:.2f}")
        if done is not None:
            lines.append(f"done={done}")
        if total is not None:
            lines.append(f"total={total}")
        if exit_code is not None:
            lines.append(f"exit_code={exit_code}")
        self._replace_text(self.current_path, "\n".join(lines) + "\n")

    def _append_tsv(self, done: float, total: float, message: str) -> None:
        self.metrics_dir.mkdir(parents=True, exist_ok=True)
        pct = (100.0 * done / total) if total > 0 else 0.0
        line = (
            f"{utc_now_iso()}\t{self.phase}\t{self.step_id}\t{self.step_name}\t"
            f"{done}\t{total}\t{pct:.2f}\t{message}\n"
        )
        with self.progress_tsv.open("a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
