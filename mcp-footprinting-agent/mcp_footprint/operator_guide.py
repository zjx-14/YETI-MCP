"""Classify operator docs and serve the living contracts on demand.

A file in ``docs/`` has one role. ``on_demand`` contracts are the only ones
exposed as MCP resources. Audits, session notes, and the question catalog are
not instructions for a user session. The question catalog stays on disk
because ``prompt_fixed_choice`` already returns the options.
"""

from __future__ import annotations

from pathlib import Path

DOCS = Path(__file__).resolve().parents[1] / "docs"

# slug, filename, when the product agent should read it
ON_DEMAND: tuple[tuple[str, str, str], ...] = (
    ("prep", "mcp_prep.md", "Choose the prep tool for this assay before any caller."),
    ("prep-parity", "prep_parity_contract.md", "Check that a prep stage matches the shipped reference chain."),
    ("prep-stages", "prep_chain_benchmark_parity.md", "Look up the stage order for one assay."),
    ("prep-authority", "pipeline_prep_authority.md", "Decide which prep implementation is authoritative."),
    ("legacy-prep", "legacy_prep.md", "The user explicitly asked about the old prep path."),
    ("confirmation-defaults", "confirmation_defaults.md", "Explain a gate default the tool proposed."),
    ("autonomous-workflow", "autonomous_workflow.md", "The user asked for an unattended run."),
    ("readiness", "readiness.md", "A readiness check failed and the tool did not name the next step."),
    ("scprinter-cold-start", "scprinter_cold_start_orchestration.md", "scPrinter cache is empty or missing indexes."),
    ("runtime-identity", "runtime_identity.md", "The user asked which checkout or interpreter is running."),
    (
        "image-pull-timing",
        "image_pull_timing.md",
        "Choosing a caller, estimating image download time, or pulling container images.",
    ),
)

HUMAN = {
    "README.md": "This map. Not a contract.",
    "questionnaire.md": "Option tables. The product agent uses prompt_fixed_choice, not this file.",
}

RECORD: dict[str, str] = {}


def _is_audit(name: str) -> bool:
    return name.endswith("_AUDIT.md") or name.endswith("_REPORT.md") or "GAP_REPORT" in name


def classified_names() -> dict[str, str]:
    """Every ``docs/*.md`` name mapped to its role. Missing or extra files raise."""
    found = {path.name for path in DOCS.glob("*.md")}
    assigned: dict[str, str] = {}
    for _slug, filename, _when in ON_DEMAND:
        assigned[filename] = "on_demand"
    assigned.update({name: "human" for name in HUMAN})
    assigned.update({name: "record" for name in RECORD})
    missing = sorted(name for name in found if name not in assigned and not _is_audit(name))
    extra = sorted(name for name in assigned if name not in found)
    if missing or extra:
        raise KeyError(f"docs catalog drift: unclassified={missing} absent={extra}")
    for name in found:
        if name not in assigned and _is_audit(name):
            assigned[name] = "audit"
    return {name: assigned[name] for name in sorted(found)}


def guide_index() -> dict[str, object]:
    classified_names()
    return {
        "read": (
            "Read footprint://knowledge for the task index. "
            "Read footprint://guide/<slug> for one contract. "
            "Read footprint://runtime for the constitution. "
            "Do not read an audit, a report, or a session note as instructions."
        ),
        "contracts": [
            {
                "slug": slug,
                "uri": f"footprint://guide/{slug}",
                "when": when,
            }
            for slug, _filename, when in ON_DEMAND
        ],
    }


def guide_document(slug: str) -> dict[str, str]:
    for key, filename, when in ON_DEMAND:
        if key == slug:
            body = (DOCS / filename).read_text(encoding="utf-8")
            return {"slug": slug, "when": when, "body": body}
    raise KeyError(slug)
