# Legacy external runner (opt-in only)

**Default:** [`mcp_prep.md`](mcp_prep.md) + [`prep_parity_contract.md`](prep_parity_contract.md)
(`benchmark_prep_backend: parity`).

Set `paths.benchmark_prep_backend` to `pipeline_gitlab` only when you intentionally run
an **external** staged checkout via legacy runner commands (see `prep_backend.commands`
on a plan when that mode is enabled).

Normal catalog and custom prep stay on MCP drivers aligned with the shipped reference chain.
