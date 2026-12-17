"""Cross-caller footprint consensus (convince-footprint rules).

Ported from benchmark/analysis/control_annotation_gwas/build_consensus.py for MCP
downstream use. Standard library only.
"""
from __future__ import annotations

import bisect
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

Mode = Literal["cluster", "coverage", "cluster_transitive"]
ScoredInterval = tuple[int, int, int]  # start, end, distinct-caller support


def chrom_sort_key(chrom: str) -> tuple:
    s = str(chrom).replace("chr", "")
    if s.isdigit():
        return (0, int(s))
    if s == "X":
        return (1, 23)
    if s == "Y":
        return (1, 24)
    return (2, str(chrom))


def read_bed_intervals(path: Path, *, merge_within: bool = False) -> dict[str, list[tuple[int, int]]]:
    by_chrom: dict[str, list[tuple[int, int]]] = defaultdict(list)
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip() or line.startswith(("#", "track", "browser")):
                continue
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            try:
                start, end = int(parts[1]), int(parts[2])
            except ValueError:
                continue
            if end > start:
                by_chrom[parts[0]].append((start, end))
    out: dict[str, list[tuple[int, int]]] = {}
    for chrom, ivs in by_chrom.items():
        sorted_ivs = sorted(ivs)
        if not merge_within:
            out[chrom] = sorted_ivs
            continue
        merged: list[tuple[int, int]] = []
        for start, end in sorted_ivs:
            if merged and start <= merged[-1][1]:
                if end > merged[-1][1]:
                    merged[-1] = (merged[-1][0], end)
            else:
                merged.append((start, end))
        out[chrom] = merged
    return out


def _overlap_bp(a: tuple[int, int], b: tuple[int, int]) -> int:
    return max(0, min(a[1], b[1]) - max(a[0], b[0]))


def _scored_to_plain(by_chrom: dict[str, list[ScoredInterval]]) -> dict[str, list[tuple[int, int]]]:
    return {chrom: [(s, e) for s, e, _ in ivs] for chrom, ivs in by_chrom.items() if ivs}


def _filter_scored(
    by_chrom: dict[str, list[ScoredInterval]], min_methods: int
) -> dict[str, list[ScoredInterval]]:
    return {
        chrom: [(s, e, sc) for s, e, sc in ivs if sc >= min_methods]
        for chrom, ivs in by_chrom.items()
        if any(sc >= min_methods for _, _, sc in ivs)
    }


def _hist_from_scored(
    by_chrom: dict[str, list[ScoredInterval]],
) -> tuple[dict[int, int], dict[int, int]]:
    support_hist: dict[int, int] = defaultdict(int)
    support_bp: dict[int, int] = defaultdict(int)
    for ivs in by_chrom.values():
        for start, end, sup in ivs:
            support_hist[sup] += 1
            support_bp[sup] += end - start
    return dict(support_hist), dict(support_bp)


def _sweep(
    per_method: dict[str, dict[str, list[tuple[int, int]]]],
    methods: tuple[str, ...],
    chrom: str,
) -> list[tuple[int, int, int]]:
    events: list[tuple[int, int]] = []
    for m in methods:
        for start, end in per_method[m].get(chrom, ()):
            events.append((start, 1))
            events.append((end, -1))
    if not events:
        return []
    events.sort()
    segments: list[tuple[int, int, int]] = []
    active = 0
    i, n_ev = 0, len(events)
    while i < n_ev:
        pos = events[i][0]
        while i < n_ev and events[i][0] == pos:
            active += events[i][1]
            i += 1
        if i < n_ev and events[i][0] > pos:
            segments.append((pos, events[i][0], active))
    return segments


def _convinced_coverage(
    per_method: dict[str, dict[str, list[tuple[int, int]]]],
    methods: tuple[str, ...],
    min_methods: int,
) -> tuple[dict[str, list[ScoredInterval]], dict[int, int], dict[int, int]]:
    convinced: dict[str, list[ScoredInterval]] = {}
    support_hist: dict[int, int] = defaultdict(int)
    support_bp: dict[int, int] = defaultdict(int)
    for chrom in sorted({c for m in per_method.values() for c in m}):
        kept: list[ScoredInterval] = []
        run_start: int | None = None
        run_support = 0
        last_end = 0
        for start, end, active in _sweep(per_method, methods, chrom):
            last_end = end
            support_hist[active] += 1
            support_bp[active] += end - start
            if active >= min_methods:
                if run_start is None:
                    run_start, run_support = start, active
                elif active != run_support:
                    kept.append((run_start, start, run_support))
                    run_start, run_support = start, active
            elif run_start is not None:
                kept.append((run_start, start, run_support))
                run_start = None
        if run_start is not None and last_end > run_start:
            kept.append((run_start, last_end, run_support))
        if kept:
            convinced[chrom] = kept
    return convinced, dict(support_hist), dict(support_bp)


@dataclass(frozen=True)
class _ClusterCand:
    cid: int
    members: frozenset[int]
    hull: tuple[int, int]
    support: int


@dataclass
class _ChromFootprints:
    by_uid: dict[int, tuple[int, int, int, int]]
    n_methods: int
    by_method: list[list[tuple[int, int, int]]]
    starts: list[list[int]]

    @classmethod
    def build(cls, by_uid: dict[int, tuple[int, int, int, int]], n_methods: int) -> _ChromFootprints:
        by_method: list[list[tuple[int, int, int]]] = [[] for _ in range(n_methods)]
        for u, (st, en, mk, _) in by_uid.items():
            by_method[mk].append((st, en, u))
        starts: list[list[int]] = []
        for lst in by_method:
            lst.sort()
            starts.append([x[0] for x in lst])
        return cls(by_uid=by_uid, n_methods=n_methods, by_method=by_method, starts=starts)

    def _best_uid_for_method(
        self, mk: int, hull: tuple[int, int], pool: set[int], group: set[int],
    ) -> int | None:
        h0, h1 = hull
        lst = self.by_method[mk]
        if not lst:
            return None
        starts = self.starts[mk]
        hi = bisect.bisect_left(starts, h1)
        best_uid: int | None = None
        best_ov = 0
        for k in range(hi):
            st, en, u = lst[k]
            if en <= h0 or u not in pool or u in group:
                continue
            ov = min(en, h1) - max(st, h0)
            if ov > best_ov:
                best_ov = ov
                best_uid = u
        return best_uid if best_ov > 0 else None

    def grow_from_seed(self, seed_uid: int, pool: set[int]) -> tuple[set[int], tuple[int, int], int]:
        seed = self.by_uid[seed_uid]
        hull = (seed[0], seed[1])
        group: set[int] = {seed_uid}
        if not any(
            self._best_uid_for_method(mk, hull, pool, group)
            for mk in range(self.n_methods)
            if mk != seed[2]
        ):
            return group, hull, 1
        methods_in: set[int] = {seed[2]}
        improved = True
        while improved:
            improved = False
            for mk in range(self.n_methods):
                if mk in methods_in:
                    continue
                best_uid = self._best_uid_for_method(mk, hull, pool, group)
                if best_uid is None:
                    continue
                st, en, m_idx, _ = self.by_uid[best_uid]
                group.add(best_uid)
                methods_in.add(m_idx)
                hull = (min(hull[0], st), max(hull[1], en))
                improved = True
        return group, hull, len(methods_in)


def _union_find_components(cf: _ChromFootprints, all_uids: set[int]) -> list[set[int]]:
    parent: dict[int, int] = {u: u for u in all_uids}

    def find(a: int) -> int:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for u in all_uids:
        st, en, mk, _ = cf.by_uid[u]
        h0, h1 = st, en
        for other_mk in range(cf.n_methods):
            if other_mk == mk:
                continue
            lst = cf.by_method[other_mk]
            starts = cf.starts[other_mk]
            hi = bisect.bisect_left(starts, h1)
            for k in range(hi):
                ost, oen, ouid = lst[k]
                if oen <= h0 or ouid not in all_uids:
                    continue
                union(u, ouid)

    buckets: dict[int, set[int]] = defaultdict(set)
    for u in all_uids:
        buckets[find(u)].add(u)
    return list(buckets.values())


def _scored_clusters_one_chrom_full(cf: _ChromFootprints) -> list[ScoredInterval]:
    all_uids = set(cf.by_uid)
    candidates_unique: dict[frozenset[int], _ClusterCand] = {}
    order = sorted(all_uids, key=lambda u: (cf.by_uid[u][0], cf.by_uid[u][1], u))

    def _uid_key(u: int) -> tuple[int, int, int]:
        st, en, _, _ = cf.by_uid[u]
        return (st, en, u)

    for u in order:
        st, en, _, _ = cf.by_uid[u]
        fs_one = frozenset({u})
        if fs_one not in candidates_unique:
            candidates_unique[fs_one] = _ClusterCand(len(candidates_unique), fs_one, (st, en), 1)
    for seed_uid in order:
        group, hull, sup = cf.grow_from_seed(seed_uid, all_uids)
        if len(group) < 2:
            continue
        if seed_uid != min(group, key=_uid_key):
            continue
        fs = frozenset(group)
        if fs not in candidates_unique:
            candidates_unique[fs] = _ClusterCand(len(candidates_unique), fs, hull, sup)

    uid_to_cands: dict[int, list[_ClusterCand]] = defaultdict(list)
    for cand in candidates_unique.values():
        for u in cand.members:
            uid_to_cands[u].append(cand)

    buckets: dict[int, list[int]] = defaultdict(list)
    for u in all_uids:
        st, en, _, _ = cf.by_uid[u]
        best_cand: _ClusterCand | None = None
        best_key: tuple[int, int, int] = (-1, -1, -1)
        for cand in uid_to_cands[u]:
            ov = _overlap_bp((st, en), cand.hull)
            hull_len = cand.hull[1] - cand.hull[0]
            key = (ov, cand.support, -hull_len)
            if key > best_key:
                best_key = key
                best_cand = cand
        if best_cand is None:
            raise RuntimeError(f"no candidate for uid {u}")
        buckets[best_cand.cid].append(u)

    kept: list[ScoredInterval] = []
    for uids in buckets.values():
        hull_start = min(cf.by_uid[u][0] for u in uids)
        hull_end = max(cf.by_uid[u][1] for u in uids)
        support = len({cf.by_uid[u][2] for u in uids})
        kept.append((hull_start, hull_end, support))
    kept.sort()
    return kept


def _scored_clusters_one_chrom(cf: _ChromFootprints, *, skip_isolated: bool = True) -> list[ScoredInterval]:
    all_uids = set(cf.by_uid)
    if not skip_isolated:
        return _scored_clusters_one_chrom_full(cf)

    kept: list[ScoredInterval] = []
    for comp in _union_find_components(cf, all_uids):
        if len(comp) == 1:
            u = next(iter(comp))
            st, en, _, _ = cf.by_uid[u]
            kept.append((st, en, 1))
            continue
        sub_by_uid: dict[int, tuple[int, int, int, int]] = {}
        for new_id, old_u in enumerate(
            sorted(comp, key=lambda u: (cf.by_uid[u][0], cf.by_uid[u][1], u))
        ):
            st, en, mk, _ = cf.by_uid[old_u]
            sub_by_uid[new_id] = (st, en, mk, new_id)
        sub_cf = _ChromFootprints.build(sub_by_uid, cf.n_methods)
        kept.extend(_scored_clusters_one_chrom_full(sub_cf))
    kept.sort()
    return kept


def _convinced_cluster_cross_scored(
    per_method: dict[str, dict[str, list[tuple[int, int]]]],
    methods: tuple[str, ...],
    *,
    skip_isolated: bool = True,
) -> tuple[dict[str, list[ScoredInterval]], dict[int, int], dict[int, int]]:
    convinced: dict[str, list[ScoredInterval]] = {}
    support_hist: dict[int, int] = defaultdict(int)
    support_bp: dict[int, int] = defaultdict(int)
    n_methods = len(methods)
    chroms = sorted({c for m in per_method.values() for c in m})

    for chrom in chroms:
        by_uid: dict[int, tuple[int, int, int, int]] = {}
        uid = 0
        for k, m in enumerate(methods):
            for start, end in per_method[m].get(chrom, ()):
                by_uid[uid] = (start, end, k, uid)
                uid += 1
        if not by_uid:
            continue
        cf = _ChromFootprints.build(by_uid, n_methods)
        scored = _scored_clusters_one_chrom(cf, skip_isolated=skip_isolated)
        convinced[chrom] = scored
        for _s, _e, sup in scored:
            support_hist[sup] += 1
            support_bp[sup] += _e - _s

    return convinced, dict(support_hist), dict(support_bp)


def _convinced_cluster_transitive_scored(
    per_method: dict[str, dict[str, list[tuple[int, int]]]],
    methods: tuple[str, ...],
    min_methods: int,
) -> tuple[dict[str, list[ScoredInterval]], dict[int, int], dict[int, int]]:
    convinced: dict[str, list[ScoredInterval]] = {}
    support_hist: dict[int, int] = defaultdict(int)
    support_bp: dict[int, int] = defaultdict(int)
    for chrom in sorted({c for m in per_method.values() for c in m}):
        tagged: list[tuple[int, int, int]] = []
        for k, m in enumerate(methods):
            for start, end in per_method[m].get(chrom, ()):
                tagged.append((start, end, k))
        kept: list[ScoredInterval] = []
        cur_start = -1
        cur_end = -1
        cur_seen: set[int] = set()
        for start, end, k in sorted(tagged):
            if cur_seen and start < cur_end:
                cur_end = max(cur_end, end)
                cur_seen.add(k)
                continue
            if cur_seen:
                support_hist[len(cur_seen)] += 1
                support_bp[len(cur_seen)] += cur_end - cur_start
                if len(cur_seen) >= min_methods:
                    kept.append((cur_start, cur_end, len(cur_seen)))
            cur_start, cur_end, cur_seen = start, end, {k}
        if cur_seen:
            support_hist[len(cur_seen)] += 1
            support_bp[len(cur_seen)] += cur_end - cur_start
            if len(cur_seen) >= min_methods:
                kept.append((cur_start, cur_end, len(cur_seen)))
        if kept:
            convinced[chrom] = kept
    return convinced, dict(support_hist), dict(support_bp)


def compute_footprint_consensus(
    per_method: dict[str, dict[str, list[tuple[int, int]]]],
    methods: tuple[str, ...],
    *,
    min_methods: int,
    mode: Mode = "cluster",
) -> tuple[dict[str, list[ScoredInterval]], dict]:
    """Return scored consensus intervals and summary stats."""
    if len(methods) < 2:
        raise ValueError("at least two distinct callers are required")
    if min_methods < 2 or min_methods > len(methods):
        raise ValueError("min_methods must be between 2 and the number of callers")
    mode = str(mode).strip().lower()
    if mode not in {"cluster", "coverage", "cluster_transitive"}:
        raise ValueError("mode must be cluster, coverage, or cluster_transitive")

    if mode == "cluster_transitive":
        per_method = {c: _merge_within_dict(ivs) for c, ivs in per_method.items()}

    scored_all: dict[str, list[ScoredInterval]]
    support_hist: dict[int, int]
    support_hist_all: dict[int, int] | None = None

    if mode == "cluster":
        scored_all, support_hist_all, _ = _convinced_cluster_cross_scored(per_method, methods)
        scored = _filter_scored(scored_all, min_methods)
        support_hist, support_bp = _hist_from_scored(scored)
    elif mode == "cluster_transitive":
        scored, support_hist, support_bp = _convinced_cluster_transitive_scored(
            per_method, methods, min_methods
        )
    else:
        scored, support_hist, support_bp = _convinced_coverage(per_method, methods, min_methods)
        scored = _filter_scored(scored, min_methods)

    n_conv = sum(len(v) for v in scored.values())
    lengths = sorted(e - s for v in scored.values() for s, e, _ in v)
    stats: dict = {
        "methods": list(methods),
        "min_methods": min_methods,
        "mode": mode,
        "n_convinced": n_conv,
        "median_len": lengths[len(lengths) // 2] if lengths else 0,
        "support_segments": {str(k): support_hist[k] for k in sorted(support_hist)},
        "support_bp": {str(k): support_bp[k] for k in sorted(support_bp)},
    }
    if support_hist_all is not None:
        stats["support_segments_all_clusters"] = {
            str(k): support_hist_all[k] for k in sorted(support_hist_all)
        }
    return scored, stats


def _merge_within_dict(by_chrom: dict[str, list[tuple[int, int]]]) -> dict[str, list[tuple[int, int]]]:
    out: dict[str, list[tuple[int, int]]] = {}
    for chrom, ivs in by_chrom.items():
        merged: list[tuple[int, int]] = []
        for start, end in sorted(ivs):
            if merged and start <= merged[-1][1]:
                if end > merged[-1][1]:
                    merged[-1] = (merged[-1][0], end)
            else:
                merged.append((start, end))
        if merged:
            out[chrom] = merged
    return out


def write_bed_scored(path: Path, by_chrom: dict[str, list[ScoredInterval]], *, name_prefix: str = "cfp") -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with path.open("w", encoding="utf-8") as fo:
        for chrom in sorted(by_chrom, key=chrom_sort_key):
            for idx, (start, end, support) in enumerate(by_chrom[chrom]):
                name = f"{name_prefix}_{chrom}_{start}_{end}_{idx}"
                fo.write(f"{chrom}\t{start}\t{end}\t{name}\t{support}\n")
                n += 1
    return n
