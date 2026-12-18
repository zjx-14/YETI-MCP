# Outputs

Results are written on the execution host, under the run directory you confirmed. They are not written into the release tree.

## Caller results

| File | Contents |
| --- | --- |
| `footprints.bed` | Called intervals |
| `footprints.summary.json` | Interval count, widths, format check, and the meaning of the score column |

The score column does not mean the same thing for every caller. Some callers are stronger when the number is higher. At least one is stronger when it is more negative. The summary file records which of those applies for the caller that just ran, so a later table does not have to guess. One finished summary is on {doc}`demo`.

Chromosome names in the BED follow the names you supplied. A rename applied only so the caller could read the BAM is reversed before the file is returned.

The same pass counts the intervals and writes `footprints.summary.json` beside the BED. The summary records the interval count, rows dropped as malformed, the median and total width, the number of chromosomes, and the score meaning for that caller.

## Later stages

When the plan included them:

- Motif annotation tables next to the BED
- Evaluation metrics for footprint recovery
- LDSC or g-chromVAR tables for a genetic-enrichment request
- PNG and PDF figures for the panels that had input

`summarize_run` gathers the tables and figures into `results_summary/`, with `SUMMARY.md` and `summary.html`. Panels that the run did not produce are listed as skipped rather than drawn empty.

## Run report

A finished run can also include a notebook. An example is in the [run reports](run_reports/index.md).

## Failure

A failed prepare or caller step leaves the error in the job log under the run directory and does not start the next step. The server does not replace a failed BED with an empty success file. Ask for the job status with the id returned at submit time.
