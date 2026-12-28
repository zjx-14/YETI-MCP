# Quick start

After {doc}`installation`, the client lists `yeti-footprint` and `yeti-hpc-slurm`. Talk to the model in that client. The operating rules are already with that model. You supply the facts only you know.

## Tell the model what you have

- the assay: ATAC-seq, DNase-seq, scATAC-seq, or deaminase-based assay
- the path of the BAM, CRAM, SAM, or fragments file
- the genome build
- an absolute work directory on the machine that will run the job
- this machine, or the cluster host and Slurm partition
- whether you care about accuracy, robustness, time, memory, or a balance of those

Ask for a caller recommendation. The model shows two lists, motif-agnostic (eight published callers) and motif-informed (seven published callers). A missing number ranks last and stays on its list. The lists grow only when you ask to add a method. Pick one name from the list it shows.

## Agree before anything is created or downloaded

Read the plan. Say yes in the chat before directories are created, a genome is downloaded, or an image is pulled. The caller starts after that yes. On this machine the site file from Installation already selects Docker.

A step still asks its question unless this call waived that question. `confirmed` is the yes from the chat.

## Read the result

When the job finishes, the run directory contains `footprints.bed` and `footprints.summary.json`. The summary says how many intervals were written and what the score column means for that caller. Details are in {doc}`outputs`.

One finished bulk demo, including the request, the replies, and the files, is in {doc}`demo`.
