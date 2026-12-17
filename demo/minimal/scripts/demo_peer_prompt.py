"""Interactive peer / strategy selection when demo shell args are missing."""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass


BULK_STRATEGIES = ("motif-agnostic", "motif-informed", "both")
SINGLECELL_DATASETS = ("scatac", "bmmc", "all")
SINGLECELL_STRATEGIES = BULK_STRATEGIES


@dataclass(frozen=True)
class DemoPeer:
    peer_id: str
    label_zh: str
    kind: str  # bulk | singlecell
    dataset: str | None  # scatac | bmmc | all
    strategy: str  # single strategy; "both" runs two bulk passes from run_demo.sh


PEERS: tuple[DemoPeer, ...] = (
    DemoPeer("bulk_motif_agnostic", "Bulk ATAC · motif-agnostic (DNase2TF)", "bulk", None, "motif-agnostic"),
    DemoPeer("bulk_motif_informed", "Bulk ATAC · motif-informed (TOBIAS)", "bulk", None, "motif-informed"),
    DemoPeer(
        "scatac_motif_agnostic",
        "scATAC GM12878 · motif-agnostic (DNase2TF)",
        "singlecell",
        "scatac",
        "motif-agnostic",
    ),
    DemoPeer(
        "scatac_motif_informed",
        "scATAC GM12878 · motif-informed (TOBIAS)",
        "singlecell",
        "scatac",
        "motif-informed",
    ),
    DemoPeer(
        "bmmc_motif_agnostic",
        "BMMC · motif-agnostic (DNase2TF)",
        "singlecell",
        "bmmc",
        "motif-agnostic",
    ),
    DemoPeer(
        "bmmc_motif_informed",
        "BMMC · motif-informed (TOBIAS)",
        "singlecell",
        "bmmc",
        "motif-informed",
    ),
)


def peer_prefilled_from_env() -> DemoPeer | None:
    raw = os.environ.get("YETI_DEMO_PEER", "").strip()
    if not raw:
        return None
    for peer in PEERS:
        if peer.peer_id == raw:
            return peer
    return None


def peer_auto_accept() -> bool:
    return os.environ.get("YETI_DEMO_ACCEPT_PEER", "").strip().lower() in {
        "1",
        "yes",
        "true",
        "y",
    }


def _fail(message: str) -> None:
    print(f"ERROR: {message}", file=sys.stderr)
    raise SystemExit(message)


def _require_tty(context: str) -> None:
    if sys.stdin.isatty():
        return
    _fail(
        f"{context}: choose a demo on the command line, or run in a terminal for the menu. "
        "Unattended batch may set YETI_DEMO_PEER=<peer_id> and YETI_DEMO_ACCEPT_PEER=1 "
        "(see demo/minimal/README.md)."
    )


def _read_choice(prompt: str, valid: set[str]) -> str:
    print("")
    print(prompt)
    try:
        answer = input("> ").strip().lower()
    except EOFError:
        _fail("demo selection: EOF on stdin")
    if answer not in valid:
        _fail(f"demo selection: invalid choice {answer!r}")
    return answer


def prompt_pick_peer() -> DemoPeer:
    _require_tty("demo peer")
    print("")
    print("Which demo peer should run? (goal=balanced on each)")
    for index, peer in enumerate(PEERS, start=1):
        print(f"  {index}. {peer.label_zh}  [{peer.peer_id}]")
    print("  q. Abort")
    keys = {str(i) for i in range(1, len(PEERS) + 1)}
    print("")
    print("Enter 1–6 or the peer_id (e.g. bulk_motif_agnostic).")
    try:
        answer = input("> ").strip().lower()
    except EOFError:
        _fail("demo selection: EOF on stdin")
    if answer in ("q", "quit", "abort"):
        _fail("demo selection: aborted by operator")
    if answer in keys:
        return PEERS[int(answer) - 1]
    for peer in PEERS:
        if answer == peer.peer_id:
            return peer
    _fail(f"demo selection: unknown choice {answer!r}")


def resolve_bulk_strategy(argv: str | None) -> str:
    if argv and argv in BULK_STRATEGIES:
        return argv
    env = os.environ.get("YETI_DEMO_BULK_STRATEGY", "").strip()
    if env in BULK_STRATEGIES:
        return env
    pref = peer_prefilled_from_env()
    if pref and pref.kind == "bulk" and peer_auto_accept():
        return pref.strategy
    if peer_auto_accept() and not argv:
        return "both"
    _require_tty("bulk demo")
    print("")
    print("Which bulk demo strategy?")
    print("  1. motif-agnostic  (DNase2TF)")
    print("  2. motif-informed  (TOBIAS)")
    print("  3. both            (run agnostic then informed)")
    print("  q. Abort")
    map_choice = {
        "1": "motif-agnostic",
        "motif-agnostic": "motif-agnostic",
        "agnostic": "motif-agnostic",
        "2": "motif-informed",
        "motif-informed": "motif-informed",
        "informed": "motif-informed",
        "3": "both",
        "both": "both",
    }
    try:
        answer = input("> ").strip().lower()
    except EOFError:
        _fail("demo selection: EOF on stdin")
    if answer in ("q", "quit", "abort"):
        _fail("demo selection: aborted by operator")
    if answer not in map_choice:
        _fail(f"demo selection: unknown bulk strategy {answer!r}")
    return map_choice[answer]


def resolve_singlecell_dataset(argv: str | None) -> str:
    if argv and argv in SINGLECELL_DATASETS:
        return argv
    env = os.environ.get("YETI_DEMO_SINGLECELL_DATASET", "").strip()
    if env in SINGLECELL_DATASETS:
        return env
    pref = peer_prefilled_from_env()
    if pref and pref.kind == "singlecell" and pref.dataset and peer_auto_accept():
        return pref.dataset
    _require_tty("single-cell demo dataset")
    print("")
    print("Which single-cell dataset?")
    print("  1. scatac  (GM12878 scATAC)")
    print("  2. bmmc    (BMMC)")
    print("  3. all     (scatac and bmmc in one process)")
    print("  q. Abort")
    map_choice = {
        "1": "scatac",
        "scatac": "scatac",
        "2": "bmmc",
        "bmmc": "bmmc",
        "3": "all",
        "all": "all",
    }
    try:
        answer = input("> ").strip().lower()
    except EOFError:
        _fail("demo selection: EOF on stdin")
    if answer in ("q", "quit", "abort"):
        _fail("demo selection: aborted by operator")
    if answer not in map_choice:
        _fail(f"demo selection: unknown dataset {answer!r}")
    return map_choice[answer]


def resolve_singlecell_strategy(argv: str | None, *, dataset: str) -> str:
    if argv and argv in SINGLECELL_STRATEGIES:
        return argv
    env = os.environ.get("YETI_DEMO_SINGLECELL_STRATEGY", "").strip()
    if env in SINGLECELL_STRATEGIES:
        return env
    pref = peer_prefilled_from_env()
    if pref and pref.kind == "singlecell" and peer_auto_accept():
        return pref.strategy
    _require_tty("single-cell demo strategy")
    print("")
    print(f"Which strategy for {dataset}?")
    print("  1. motif-agnostic  (DNase2TF)")
    print("  2. motif-informed  (TOBIAS)")
    print("  3. both            (run agnostic then informed in one process)")
    print("  q. Abort")
    map_choice = {
        "1": "motif-agnostic",
        "motif-agnostic": "motif-agnostic",
        "2": "motif-informed",
        "motif-informed": "motif-informed",
        "3": "both",
        "both": "both",
    }
    try:
        answer = input("> ").strip().lower()
    except EOFError:
        _fail("demo selection: EOF on stdin")
    if answer in ("q", "quit", "abort"):
        _fail("demo selection: aborted by operator")
    if answer not in map_choice:
        _fail(f"demo selection: unknown strategy {answer!r}")
    return map_choice[answer]


def resolve_peer_launch(argv_peer: str | None) -> DemoPeer:
    if argv_peer:
        for peer in PEERS:
            if argv_peer == peer.peer_id:
                return peer
        _fail(f"unknown peer {argv_peer!r}")
    pref = peer_prefilled_from_env()
    if pref and peer_auto_accept():
        return pref
    return prompt_pick_peer()


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_bulk = sub.add_parser("bulk", help="Resolve bulk strategy to stdout")
    p_bulk.add_argument("strategy", nargs="?")
    p_sc = sub.add_parser("singlecell", help="Print dataset and strategy on one line")
    p_sc.add_argument("dataset", nargs="?")
    p_sc.add_argument("strategy", nargs="?")
    p_peer = sub.add_parser("peer", help="Print peer launch line: kind<TAB>fields…")
    p_peer.add_argument("peer_id", nargs="?")
    args = parser.parse_args()
    if args.cmd == "bulk":
        print(resolve_bulk_strategy(args.strategy))
        return 0
    if args.cmd == "singlecell":
        dataset = resolve_singlecell_dataset(args.dataset)
        strategy = resolve_singlecell_strategy(args.strategy, dataset=dataset)
        print(f"{dataset}\t{strategy}")
        return 0
    peer = resolve_peer_launch(args.peer_id)
    if peer.kind == "bulk":
        print(f"bulk\t{peer.strategy}")
    else:
        print(f"singlecell\t{peer.dataset}\t{peer.strategy}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())