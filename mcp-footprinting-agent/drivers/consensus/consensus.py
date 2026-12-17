"""Annotation-first cross-caller comparison; standard-library-only interval engine."""
from __future__ import annotations

import bisect
import csv
import hashlib
import json
import math
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

# One entry per method, never one entry per configuration or downsample.
PRIMARY_CALLERS = {'hint': 'HINT', 'wellington': 'Wellington', 'dnase2tf': 'DNase2TF',
                   'neph': 'Neph', 'footprint-tools': 'Footprint-tools'}
OPTIONAL_CALLERS = {
    'scprinter': 'scPrinter',
    'scprinter-print': 'scPrinter',
    'print': 'scPrinter',
    'trail': 'TRAIL',
}


def canonical_caller(name, include_experimental=False):
    choices = {**PRIMARY_CALLERS, **(OPTIONAL_CALLERS if include_experimental else {})}
    key = name.strip().lower().replace('_', '-')
    if key not in choices:
        raise ValueError(f'{name!r} is not in the eligible motif-independent panel')
    return choices[key]


def chrom_name(chrom):
    raw = chrom[3:] if chrom.startswith('chr') else chrom
    if raw.isdigit() or raw in {'X', 'Y', 'M', 'MT'}:
        return 'chr' + ('M' if raw == 'MT' else raw)
    return chrom


def coordinate(fields):
    chrom, start, end = chrom_name(fields[0]), int(fields[1]), int(fields[2])
    if start < 0 or end <= start:
        raise ValueError(f'invalid half-open BED interval: {fields[:3]}')
    return chrom, start, end


def read_bed(path):
    records = {}
    with Path(path).open() as handle:
        for line_no, line in enumerate(handle, 1):
            if not line.strip() or line.startswith(('#', 'track', 'browser')):
                continue
            fields = line.rstrip('\r\n').split('\t')
            if len(fields) < 3:
                raise ValueError(f'{path}:{line_no}: expected tab-separated BED3+')
            key = coordinate(fields)
            records.setdefault(key, fields[3:])
    return records


def read_annotations(path, expected_keys):
    labels = {}
    with Path(path).open(newline='') as handle:
        reader = csv.DictReader(handle, delimiter='\t')
        if reader.fieldnames != ['chr', 'start', 'end', 'annotated_tfs']:
            raise ValueError(f'{path}: expected chr/start/end/annotated_tfs columns')
        for row in reader:
            if row.get('annotated_tfs') is None:
                raise ValueError(f'{path}: missing fourth column (empty annotation must retain its tab)')
            key = coordinate([row['chr'], row['start'], row['end']])
            value = tuple(sorted(filter(None, row['annotated_tfs'].replace('，', ',').split(','))))
            if key in labels and labels[key] != value:
                raise ValueError(f'{path}: conflicting duplicate annotations for {key}')
            labels[key] = value
    if set(labels) != set(expected_keys):
        raise ValueError(f'{path}: annotation/BED coordinate mismatch; use the matching footprints_3.bed')
    return labels


@dataclass(frozen=True)
class Footprint:
    caller: str
    chrom: str
    start: int
    end: int
    annotations: tuple = ()
    original_annotations: tuple | None = None
    score_fields: tuple = ()

    @property
    def key(self):
        return self.chrom, self.start, self.end

    @property
    def uid(self):
        return self.caller, *self.key

    @property
    def center(self):
        return (self.start + self.end) / 2

    @property
    def width(self):
        return self.end - self.start


class IntervalIndex:
    """Static overlap index with prefix maxima; supports nested BED intervals."""
    def __init__(self, keys):
        self.data = {}
        grouped = defaultdict(list)
        for key in keys:
            grouped[key[0]].append(key)
        for chrom, rows in grouped.items():
            rows = sorted(set(rows))
            maximum, ends = -1, []
            for row in rows:
                maximum = max(maximum, row[2])
                ends.append(maximum)
            self.data[chrom] = rows, [row[1] for row in rows], ends

    def overlap(self, key):
        rows, starts, ends = self.data.get(key[0], ([], [], []))
        lo = bisect.bisect_right(ends, key[1])
        hi = bisect.bisect_left(starts, key[2])
        return [row for row in rows[lo:hi] if row[2] > key[1]]

    def contains(self, key):
        return any(row[1] <= key[1] and row[2] >= key[2] for row in self.overlap(key))


def compatible(a, b, overlap_fraction=0.5, center_distance=15, max_width=80, width_ratio=3):
    if a.chrom != b.chrom or max(a.width, b.width) > max_width:
        return False
    overlap = min(a.end, b.end) - max(a.start, b.start)
    return (overlap > 0 and overlap / min(a.width, b.width) >= overlap_fraction
            and abs(a.center - b.center) <= center_distance
            and max(a.width, b.width) / min(a.width, b.width) <= width_ratio)


def find_groups(footprints, panel, *, overlap_fraction=0.5, center_distance=15,
                max_width=80, width_ratio=3, min_support=3, support_fraction=0.6):
    """Queries originate only from unannotated footprints; matches use all calls.

    Build bounded anchor groups sharing a core, then greedily assign each original
    footprint to at most one group. Never take transitive connected components.
    """
    if len(panel) != len(set(panel)) or len(panel) < 2:
        raise ValueError('Provide at least two distinct eligible methods')
    if not (0 < overlap_fraction <= 1 and 0 < support_fraction <= 1):
        raise ValueError('Fractions must be in (0, 1]')
    if not all(math.isfinite(v) for v in (overlap_fraction, support_fraction, center_distance, width_ratio)):
        raise ValueError('Thresholds must be finite')
    if center_distance < 0 or max_width < 1 or width_ratio < 1 or min_support < 3:
        raise ValueError('Invalid threshold; majority tier requires min_support >= 3')
    unique = {}
    for fp in footprints:
        if fp.caller not in panel:
            raise ValueError('Footprint caller is outside the declared panel')
        if fp.uid in unique and unique[fp.uid] != fp:
            raise ValueError('Conflicting duplicate caller footprint')
        unique[fp.uid] = fp
    by_chrom = defaultdict(list)
    for fp in unique.values():
        if fp.width <= max_width:
            by_chrom[fp.chrom].append(fp)
    indexed = {}
    for chrom, fps in by_chrom.items():
        ordered = sorted(fps, key=lambda f: (f.center, f.uid))
        indexed[chrom] = ordered, [f.center for f in ordered]
    proposals, exclusions, matches = [], [], []
    for query in sorted(unique.values(), key=lambda f: f.uid):
        # Existing empty annotations are also retained as queries so stale labels
        # can be explained by the fresh shared-core check instead of disappearing.
        if (query.original_annotations if query.original_annotations is not None else query.annotations):
            continue
        if query.width > max_width:
            exclusions.append({'query': query.uid, 'reason': 'broad_interval'})
            continue
        rows, centers = indexed[query.chrom]
        lo = bisect.bisect_left(centers, query.center - center_distance)
        hi = bisect.bisect_right(centers, query.center + center_distance)
        hits = [f for f in rows[lo:hi] if f.caller != query.caller and
                compatible(query, f, overlap_fraction, center_distance, max_width, width_ratio)]
        hits.sort(key=lambda f: (abs(f.center-query.center), -min(f.end, query.end)+max(f.start, query.start), f.uid))
        group, callers, start, end = [query], {query.caller}, query.start, query.end
        for hit in hits:
            shared_start, shared_end = max(start, hit.start), min(end, hit.end)
            selected = hit.caller not in callers and shared_end > shared_start
            matches.append({'query': query.uid, 'match': hit.uid, 'selected': selected,
                            'center_distance': abs(hit.center-query.center)})
            if selected:
                group.append(hit)
                callers.add(hit.caller)
                start, end = shared_start, shared_end
        proposals.append({'query': query, 'members': sorted(group, key=lambda f:f.uid),
                          'core': (query.chrom, start, end)})
    proposals.sort(key=lambda g: (-len(g['members']), -(g['core'][2]-g['core'][1]), g['core'], g['query'].uid))
    assigned, groups = {}, []
    threshold = max(min_support, math.floor(len(panel)/2)+1, math.ceil(support_fraction*len(panel)))
    for group in proposals:
        owners = {assigned[f.uid] for f in group['members'] if f.uid in assigned}
        if owners:
            exclusions.append({'query': group['query'].uid, 'reason': 'assigned_to_existing_locus',
                               'candidate_ids': sorted(owners)})
            continue
        digest = hashlib.sha256(json.dumps([group['core'], [f.uid for f in group['members']]]).encode()).hexdigest()[:16]
        group['candidate_id'] = 'ufp_' + digest
        n = len(group['members'])
        group['support_tier'] = 'majority_supported' if n >= threshold else ('supported' if n >= 2 else 'method_specific')
        group['required_support'] = threshold
        groups.append(group)
        for fp in group['members']:
            assigned[fp.uid] = group['candidate_id']
    return groups, exclusions, matches
