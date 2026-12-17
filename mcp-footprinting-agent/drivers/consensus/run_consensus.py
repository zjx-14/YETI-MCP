#!/usr/bin/env python3
"""Compare annotated motif-agnostic calls, auditing the existing full JASPAR FIMO panel.

The motif database is the project's existing TRANSFAC file, not a new download.
FIMO inputs are streamed without using potentially chromosome-truncated caches.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import re
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

from consensus import (Footprint, IntervalIndex, canonical_caller, chrom_name,
                       find_groups, read_annotations, read_bed)


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as handle:
        for block in iter(lambda: handle.read(1024*1024), b''):
            digest.update(block)
    return digest.hexdigest()


def motif_panel(path):
    """All AC/ID records in the supplied reference; never a ChIP-restricted TF list."""
    panel = defaultdict(set)
    for block in Path(path).read_text().split('//'):
        ac, tf = None, None
        for line in block.splitlines():
            parts = line.strip().split()
            if len(parts) >= 2 and parts[0] == 'AC':
                match = re.search(r'MA\d+\.\d+', parts[1])
                ac = match.group() if match else None
            if len(parts) >= 2 and parts[0] == 'ID':
                tf = parts[1]
        if ac and tf:
            panel[tf].add(ac)
    if not panel:
        raise ValueError('motif_db must be a JASPAR TRANSFAC file containing AC and ID records')
    return dict(panel)


def fimo_header_cells(line):
    """Recognize commented or plain FIMO schema rows without external modules."""
    text = line.strip()
    if text.startswith('#'):
        text = text[1:].lstrip(' \t')
    fields = text.split('\t')
    low = [field.strip().lower().replace(' ', '_') for field in fields]
    keys = {'motif_id', 'sequence_name', 'strand', 'start', 'stop', 'end',
            'chromosome', 'chrom', 'chrom_start', 'chrom_end', 'motif_alt_id'}
    is_fimo = ('motif_id' in low or 'sequence_name' in low or
               (('chromosome' in low or 'chrom' in low) and
                ('start' in low or 'chrom_start' in low)))
    return fields if len(fields) >= 3 and is_fimo and keys.intersection(low) else None


def fimo_wide_columns(fields):
    """Detect MEME's headerless motif/alt/sequence/strand/start/stop layout."""
    if len(fields) < 6:
        return None
    try:
        start, end = int(fields[4]), int(fields[5])
    except ValueError:
        return None
    sequence = fields[2].strip()
    if start < 0 or end < 1 or end < start or not sequence:
        return None
    if '_' in sequence or sequence.startswith(('chr', 'Chr', 'GL', 'JH', 'KI', 'NC_')) or len(fields) >= 7:
        return {'motif_id': 0, 'motif_alt_id': 1, 'sequence_name': 2,
                'strand': 3, 'start': 4, 'stop': 5}
    return None


def fimo_rows(path):
    """Yield validated 0-based intervals using the project's FIMO conventions.

    Header-only scans are valid empty results. Zero-byte/unrecognized/truncated
    records are incomplete, never evidence of a motif-free sequence.
    """
    header, seen_header, seen_data = None, False, False
    opener = gzip.open if str(path).endswith('.gz') else open
    with opener(path, 'rt', encoding='utf-8-sig') as handle:
        for line_no, line in enumerate(handle, 1):
            line = line.strip()
            if not line:
                continue
            cells = fimo_header_cells(line)
            if cells:
                header = {name.strip().lower().replace(' ', '_'): i for i, name in enumerate(cells)}
                seen_header = True
                continue
            if line.startswith('#'):
                continue
            fields = line.split('\t')
            if header is None:
                header = fimo_wide_columns(fields)
                if header is None and len(fields) >= 6:
                    header = {'motif_id': 0, 'sequence_name': 1, 'start': 2,
                              'stop': 3, 'strand': 4, 'score': 5}
            if header is None:
                raise ValueError(f'{path}:{line_no}: unrecognized FIMO format')
            def value(*names):
                for name in names:
                    index = header.get(name)
                    if index is not None:
                        if index >= len(fields):
                            raise ValueError(f'{path}:{line_no}: truncated FIMO row')
                        return fields[index]
                raise ValueError(f'{path}:{line_no}: missing FIMO columns {names}')
            chrom = chrom_name(value('sequence_name', 'chrom', 'chromosome', 'chr'))
            if ':' in chrom:
                raise ValueError(f'{path}:{line_no}: region-relative FASTA coordinates are unsupported')
            start = int(value('start', 'chrom_start')) - 1
            end = int(value('stop', 'end', 'chrom_end', 'chromend'))
            if start < 0 or end <= start:
                raise ValueError(f'{path}:{line_no}: invalid FIMO coordinates')
            motif = value('motif_id', 'motif_alt_id')
            seen_data = True
            yield (chrom, start, end), motif
    if not seen_header and not seen_data:
        raise ValueError(f'{path}: empty file without FIMO header')


def audit_fimo(panel, root, keys, db):
    """Annotate the union once, retaining only overlapping known hits on disk."""
    root = Path(root).resolve()
    index, labels = IntervalIndex(keys), defaultdict(set)
    db.execute('CREATE TABLE hits (chrom TEXT, start INT, end INT, tf TEXT, PRIMARY KEY(chrom,start,end,tf))')
    expected = set().union(*panel.values())
    accession_tfs = defaultdict(set)
    for tf, accessions in panel.items():
        for ac in accessions:
            accession_tfs[ac].add(tf)
    sources, issues, provenance, covered = {}, [], [], set()
    # Inventory once. Calling the vendored per-TF recursive lookup for hundreds
    # of absent matrices repeatedly walks the same full tree and can turn a
    # coverage audit into thousands of directory scans.
    tf_by_casefold = defaultdict(set)
    for tf in panel:
        tf_by_casefold[tf.casefold()].add(tf)
    for raw in sorted(root.rglob('fimo.tsv*')):
        if not raw.is_file():
            continue
        try:
            path = raw.resolve()
            relative = path.relative_to(root)
        except (OSError, ValueError) as exc:
            issues.append({'path': str(raw), 'error': f'FIMO path escapes/unreadable: {exc}'})
            continue
        path_accessions = set(re.findall(r'MA\d+\.\d+', str(relative))) & expected
        source_tfs = set().union(*(tf_by_casefold.get(part.casefold(), set())
                                   for part in relative.parts))
        for accession in path_accessions:
            source_tfs.update(accession_tfs[accession])
        sources[path] = (source_tfs, path_accessions)
    if not sources:
        issues.append({'path': str(root), 'error': 'no fimo.tsv or fimo.tsv.gz files found'})
    max_width = 0
    for path, (source_tfs, path_accessions) in sorted(sources.items()):
        found = set(path_accessions)
        n_rows = 0
        try:
            before = path.stat()
            for key, motif in fimo_rows(path):
                n_rows += 1
                ac_match = re.search(r'MA\d+\.\d+', motif)
                ac = ac_match.group() if ac_match else None
                if ac in expected:
                    found.add(ac)
                names = accession_tfs.get(ac, source_tfs)
                overlap = index.overlap(key)
                if not overlap:
                    continue
                max_width = max(max_width, key[2]-key[1])
                for tf in names:
                    db.execute('INSERT OR IGNORE INTO hits VALUES (?,?,?,?)', (*key, tf))
                for footprint in overlap:
                    labels[footprint].update(names)
            after = path.stat()
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise ValueError('FIMO source changed while being read')
            covered.update(found)
        except (OSError, ValueError, UnicodeError, EOFError) as exc:
            issues.append({'path': str(path), 'error': str(exc)})
            before = None
        provenance.append({'path': str(path), 'size': before.st_size if before else None,
                           'mtime_ns': before.st_mtime_ns if before else None,
                           'rows_read': n_rows})
        db.commit()
    missing = sorted(expected-covered)
    if missing:
        issues.append({'missing_accessions': missing})
    db.execute('CREATE INDEX hits_lookup ON hits(chrom,start)')
    db.commit()
    return labels, {'complete': not issues, 'expected_accessions': len(expected),
                    'covered_accessions': len(covered), 'issues': issues, 'sources': provenance}, max_width


def core_labels(db, core, max_width):
    chrom, start, end = core
    return sorted(row[0] for row in db.execute(
        'SELECT DISTINCT tf FROM hits WHERE chrom=? AND start>=? AND start<? AND end>?',
        (chrom, start-max_width, end, start)))


def write_table(path, columns, rows):
    with Path(path).open('w', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, delimiter='\t')
        writer.writeheader()
        for row in rows:
            writer.writerow({key: json.dumps(value, sort_keys=True) if isinstance(value, (dict,list,tuple)) else value
                             for key,value in row.items() if key in columns})


def run(manifest, outdir):
    outdir = Path(outdir)
    if any((outdir/name).exists() for name in ('analysis_summary.json', 'known_hits.sqlite', 'unannotated_consensus_footprints.bed')):
        raise ValueError('Analysis outputs already exist; use a fresh output directory')
    for field in ('sample', 'assay', 'genome', 'common_peaks', 'fimo_root', 'motif_db', 'runs'):
        if not manifest.get(field):
            raise ValueError(f'Manifest requires {field}')
    if manifest['assay'] not in {'ATAC-seq', 'DNase-seq', 'scATAC'}:
        raise ValueError('This primary panel supports ATAC-seq, DNase-seq and scATAC only')
    if not Path(manifest['fimo_root']).is_dir():
        raise ValueError('FIMO root does not exist')
    panel = motif_panel(manifest['motif_db'])
    universe_keys = read_bed(manifest['common_peaks'])
    if not universe_keys:
        raise ValueError('Common evaluable peak universe is empty')
    universe = IntervalIndex(universe_keys)
    methods, records, old_labels, excluded, inputs = [], {}, {}, [], []
    for item in manifest['runs']:
        caller = canonical_caller(item['caller'], manifest.get('include_experimental', False))
        if caller in methods:
            raise ValueError(f'Duplicate caller {caller}; each method receives one vote')
        methods.append(caller)
        for field in ('sample', 'assay', 'genome'):
            if item.get(field) != manifest[field]:
                raise ValueError(f'{caller}: {field} differs or is missing')
        bed_path = Path(item.get('footprint_bed') or str(Path(item['run_dir'])/'footprints.bed'))
        # Existing failed local runs cannot become supporting evidence.
        rc = bed_path.parent / 'job.exitcode'
        exit_code = rc.read_text().strip() if rc.exists() else None
        if exit_code is not None and exit_code != '0':
            raise ValueError(f'{caller}: input run has a nonzero/invalid job.exitcode')
        bed = read_bed(bed_path)
        ann_path = Path(item['annotation_dir'])/'footprint_tf_annotations.tsv' if item.get('annotation_dir') else None
        if ann_path is not None and ann_path.parent.name == "annotation":
            lib = Path(__file__).resolve().parent.parent / "_lib"
            if str(lib) not in sys.path:
                sys.path.insert(0, str(lib))
            import motif_annotation
            if motif_annotation.accept_tf_annotation(ann_path, caller) is None:
                ann_path = None
        original = read_annotations(ann_path, bed) if ann_path else None
        kept = {}
        for key, fields in bed.items():
            if universe.contains(key):
                kept[key] = fields
            else:
                excluded.append({'query': (caller,*key), 'reason': 'outside_common_universe'})
        records[caller], old_labels[caller] = kept, original
        inputs.append({'caller': caller, 'footprint_bed': str(bed_path), 'sha256': sha256(bed_path),
                       'n_input': len(bed), 'n_in_universe': len(kept),
                       'job_exitcode': int(exit_code) if exit_code is not None else None,
                       'annotation_path': str(ann_path) if ann_path else None,
                       'annotation_sha256': sha256(ann_path) if ann_path else None})
    params = manifest.get('parameters', {})
    # Validate thresholds before expensive FIMO processing.
    find_groups([], methods, **params)
    outdir.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(outdir/'known_hits.sqlite') as db:
        all_keys = {key for bed in records.values() for key in bed}
        labels, coverage, max_hit_width = audit_fimo(panel, Path(manifest['fimo_root']), all_keys, db)
        footprints, changed = [], []
        for caller in methods:
            ann_rows = []
            for key, fields in records[caller].items():
                current = tuple(sorted(labels.get(key, ())))
                original = old_labels[caller].get(key) if old_labels[caller] is not None else None
                if original is not None and original != current:
                    changed.append({'caller': caller, 'coordinate': key, 'old': original, 'current': current})
                footprints.append(Footprint(caller, *key, current, original, tuple(fields)))
                ann_rows.append({'chr': key[0], 'start': key[1], 'end': key[2], 'annotated_tfs': '，'.join(current)})
            target = outdir/'annotations'/caller
            target.mkdir(parents=True)
            write_table(target/'footprint_tf_annotations.tsv', ['chr','start','end','annotated_tfs'], ann_rows)
        groups, rejected, matches = find_groups(footprints, methods, **params)
        output, accepted = [], []
        for group in groups:
            core, members = group['core'], group['members']
            known = core_labels(db, core, max_hit_width)
            status = 'known_motif_in_core' if known else ('unannotated' if coverage['complete'] else 'annotation_incomplete')
            tier = group['support_tier'] if status == 'unannotated' else status
            row = {'candidate_id': group['candidate_id'], 'sample': manifest['sample'],
                   'assay': manifest['assay'], 'genome': manifest['genome'],
                   'chrom': core[0], 'core_start': core[1], 'core_end': core[2],
                   'query_caller': group['query'].caller, 'supporting_callers': [f.caller for f in members],
                   'n_supporting_callers': len(members), 'n_eligible_callers': len(methods),
                   'support_fraction': len(members)/len(methods), 'required_support': group['required_support'],
                   'per_caller_coordinates': {f.caller:f.key for f in members},
                   'per_caller_annotations': {f.caller:f.annotations for f in members},
                   'per_caller_original_annotations': {f.caller:f.original_annotations for f in members},
                   'per_caller_bed_fields': {f.caller:f.score_fields for f in members},
                   'core_annotation_status': status, 'core_annotated_tfs': known,
                   'annotation_coverage_complete': coverage['complete'],
                   'replicate_support': 'not_assessed', 'bias_and_depth_qc': 'not_assessed',
                   'candidate_tier': tier}
            output.append(row)
            if tier == 'majority_supported':
                accepted.append(row)
    columns = ['candidate_id','sample','assay','genome','chrom','core_start','core_end','query_caller',
               'supporting_callers','n_supporting_callers','n_eligible_callers','support_fraction','required_support',
               'per_caller_coordinates','per_caller_annotations','per_caller_original_annotations',
               'per_caller_bed_fields','core_annotation_status','core_annotated_tfs',
               'annotation_coverage_complete','replicate_support','bias_and_depth_qc','candidate_tier']
    output.sort(key=lambda r:(r['chrom'],r['core_start'],r['core_end'],r['candidate_id']))
    write_table(outdir/'unannotated_consensus_footprints.tsv', columns, output)
    with (outdir/'unannotated_consensus_footprints.bed').open('w') as handle:
        for row in sorted(accepted, key=lambda r:(r['chrom'],r['core_start'],r['core_end'])):
            handle.write(f"{row['chrom']}\t{row['core_start']}\t{row['core_end']}\t{row['candidate_id']}\t{row['n_supporting_callers']}\n")
    write_table(outdir/'query_matches.tsv', ['query','match','selected','center_distance'], matches)
    write_table(outdir/'excluded_queries.tsv', ['query','reason','candidate_ids'], excluded+rejected)
    write_table(outdir/'annotation_changes.tsv', ['caller','coordinate','old','current'], changed)
    (outdir/'annotation_coverage.json').write_text(json.dumps(coverage, indent=2)+'\n')
    summary = {'ok': True, 'analysis': 'unannotated_consensus', 'sample': manifest['sample'],
               'assay': manifest['assay'], 'genome': manifest['genome'], 'eligible_callers': methods,
               'annotation_coverage_complete': coverage['complete'],
               'status': 'complete' if coverage['complete'] else 'incomplete_annotation',
               'annotation_scope': 'all accessions in the supplied TRANSFAC file; precomputed FIMO scan scope',
               'n_candidate_groups': len(output), 'n_majority_candidates': len(accepted),
               'n_known_core_groups': sum(r['core_annotation_status']=='known_motif_in_core' for r in output),
               'n_annotation_changes': len(changed), 'inputs': inputs, 'parameters': params,
               'motif_db_sha256': sha256(manifest['motif_db']), 'common_peaks_sha256': sha256(manifest['common_peaks']),
               'limitations': ['Candidate footprints, not validated new motifs or TFs.',
                              'Replicate and bias/depth validation are not performed.',
                              'An input without job.exitcode must be confirmed complete by the caller workflow or scheduler.',
                              'FIMO source files must cover the declared genome/universe; file presence cannot prove upstream scan completion.',
                              'A restricted TRANSFAC file limits the scope even when all of its matrices are covered.']}
    (outdir/'analysis_summary.json').write_text(json.dumps(summary, indent=2)+'\n')
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--outdir', type=Path, required=True)
    args = parser.parse_args()
    try:
        result = run(json.loads(args.manifest.read_text()), args.outdir)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        print(json.dumps({'ok': False, 'error': str(exc)}), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
