# Workflow

The conversation is the interface. Tool names below are what the server calls after you agree. You can say the same things in ordinary language.

## Information the plan needs

| Item | What to provide |
| --- | --- |
| Assay | ATAC-seq, DNase-seq, scATAC-seq, or deaminase-based assay |
| Reads | BAM, CRAM, SAM, or `fragments.tsv.gz` |
| Peaks | A peak file you already have, or permission to call peaks |
| Genome | The build, confirmed in the chat before any genome-dependent step |
| Objective | Accuracy, robustness, time, memory, or a balance |
| Where to run | This machine, or a cluster host, work directory, and Slurm partition |
| Container runtime | Docker or Apptainer, chosen before a caller starts |

The prepare step accepts CRAM, plain or gzipped SAM, and 10x fragments, and it rewrites peak files to a 10-column narrowPeak. Chromosome names are reconciled between the reads and the peaks. A `chr1` versus `1` mismatch that cannot be repaired stops the run instead of returning an empty BED.

## Recommendation

Ask for a caller after the assay and the objective are known. The catalog returns a motif-agnostic list and a motif-informed list. Pick a name from the list you were shown. The two families are not merged into one ranking. An empty family stays an empty list.

The published motif-agnostic list is ACCESS-ATAC, ChromBPNet, DNase2TF, Footprint-tools, RGT-HINT, Neph, Wellington, and scPrinter. The published motif-informed list is BinDNase, CENTIPEDE, FLR, MILLIPEDE, PIQ, TOBIAS, and msCentipede. That is membership, not a rank. The order for one library is computed when you ask, and one finished ranking is on {doc}`demo`.

## scATAC-seq and deaminase-based assay

scATAC-seq fragments are aggregated to a pseudo-bulk BAM before a bulk caller runs. A deaminase-based assay library can be converted to pseudo-cutsites for cut-site callers. ACCESS-ATAC uses the original deaminase-based assay sample, not the expanded pseudo-cutsite file.

## After you confirm

The confirmed plan is the only one that runs. The labels you see are the phases of that plan, with setup first. A fitted caller time uses the chromosome fraction of the genome you confirmed. A motif-informed caller also scales that time by this run's motif count against that cell line's benchmark panel.

Typical order:

1. Create the work directory you approved.
2. Stage references, motif scans, and images named in the plan.
3. Prepare reads and peaks.
4. Run the caller in its image.
5. Collect `footprints.bed`.
6. Run motif annotation, evaluation, or genetic enrichment only if that stage was in the plan.

Steps run one at a time, in that order. The next step starts only after the previous one has finished. Finished means done or skipped. A download is still running until its process has exited and the expected file is on disk. A failed step does not start the next step.

On Slurm, one progress job submits the later phases and waits for them. The chat can disconnect while that job continues. Ask for status with the job id the server returned.

## Example

One finished bulk demo, including the request, the replies, and the files, is in {doc}`demo`.
