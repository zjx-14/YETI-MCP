# About YETI

YETI stands for Your Expert Transcription-factor footprinting Intelligence.

A transcription-factor footprint is a short interval of accessible chromatin where a protein was bound. ATAC-seq, DNase-seq, scATAC-seq, and deaminase-based assays can carry that signal. The callers that turn the signal into intervals do not share one input layout, one score, or one compute budget.

YETI-MCP puts that decision in an MCP conversation. The two servers include their operating rules in the connection, and the client passes those rules to the model it has loaded. The model name and the API key stay in the client.

- The Footprint server reads the assay, the files, and the objective you name.
- It recommends a caller from a bundled benchmark catalog. Motif-agnostic and motif-informed callers stay in separate lists.
- It asks before preparing genomes, motif scans, container images, or a job.
- The HPC server executes the accepted plan locally or through SSH and Slurm.

The MCP process itself is a small Python environment. Caller programs run inside Docker or Apptainer images named by the registry.

## What you can ask for

- A caller recommendation for bulk ATAC-seq, DNase-seq, scATAC-seq, or deaminase-based assay data
- Peak calling when you do not already have a peak file
- Pseudo-bulk for scATAC-seq fragments, or pseudo-cutsites for deaminase-based assay libraries
- The footprint BED, a score explanation, motif annotation, and an optional genetic-enrichment stage
- A written summary of the run

## What stays under your control

The server shows the plan and waits. Downloads, image pulls, directory creation, and Slurm submission each wait for an explicit yes in that conversation. A real `sbatch` runs after that confirmation.
