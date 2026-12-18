# Operator docs

One fact has one home. The catalog is `mcp_footprint/operator_guide.py`. A new file in this directory is unclassified until that module names it, and the catalog test fails until then.

| Role | Who uses it | What belongs here |
|------|-------------|-------------------|
| `YETI_RUNTIME.md` | The model, core only, every new session | The constitution. This directory does not copy it |
| Tool description | The model, beside that tool | How to call one tool, and the caveats for that tool |
| `client_instructions.py` and `agent/prompts/system.md` | The model, every turn | Delivery of the core, then the product procedure |
| `on_demand` in the catalog | The model, after the knowledge index matches and it reads `footprint://guide/<slug>` | A contract that is not already on a tool: prep order, gate defaults, unattended run, readiness, scPrinter cold start, runtime identity, image pull timing |
| `human` | People | `questionnaire.md`. The product agent gets options from `prompt_fixed_choice`, not from this file |

`AGENTS.md` is the handbook for this checkout. It is not loaded into the product prompt. Reading it into a session would be that prompt.
