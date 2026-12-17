configfile: "config/config.yaml"

rule all:
    input:
        "result/report.html"

rule qc:
    input:
        bam=config["bam"]
    output:
        "result/qc.txt"
    shell:
        "samtools flagstat {input.bam} > {output}"

rule footprint:
    input:
        bam=config["bam"]
    output:
        "result/footprint.bed"
    container:
        config["container"]
    shell:
        "hint footprinting --bam {input.bam} --output {output}"

rule report:
    input:
        "result/footprint.bed"
    output:
        "result/report.html"
    shell:
        "generate_report {input} > {output}"
