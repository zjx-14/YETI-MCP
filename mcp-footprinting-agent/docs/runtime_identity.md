# Runtime identity

The MCP process records an execution baseline when `runtime_identity` is imported and seals it once, after tool registration and dynamic imports. Later tool calls compare that baseline with the process as it is now. The baseline is not replaced when Git metadata changes.

Pinned layers from `runtime_pin` still fail closed. Those cover the interpreter and dependency lock, effective site configuration, container digests, remote pipeline pin, and source bytes. A source file leaving `git status` because it was committed is not drift when its bytes still match the startup hash.

## What can lock the process

A mismatch latches. Restoring the file does not clear the latch; the process has to be restarted.

- Package directory of the running `mcp_footprint` module
- Import path of a loaded `mcp_footprint` module, or of a file the package loaded dynamically
- SHA-256 of the critical package modules, including `server.py` and `figure_render.py`
- SHA-256 of dynamically loaded execution files, such as `drivers/tf_list/build_cell_tf_list.py`
- A critical file that cannot be hashed, or a package path that cannot be resolved
- Interpreter path, dependency lock, and virtualenv identity
- Startup environment that selects config, workdir, or execution mode
- Site YAML path or bytes, container digest, and remote pipeline pin
- Working directory and repository root

Git is not in this list. A HEAD change still re-runs the checks above. If those checks cannot be completed, the call is refused.

## What is diagnostic

HEAD, branch, detached state, and tracked worktree status are reported on every check. They can change without latching, including a normal commit, creating a branch from a detached HEAD, or editing a document or test that this process does not load.

Missing Git output does not mean the code is trusted. `git.trust_source` is always false. `git.metadata_matches` is false when Git cannot be read. The admission decision stays with the execution checks. If those checks pass, calls continue and the report says Git was unavailable. If a source hash or path cannot be confirmed, calls with side effects are refused even when Git is silent.

## Incident `79176f6` → `f2a1a63`

The previous baseline treated any HEAD or porcelain change as drift. Commit `f2a1a63` moved HEAD, so a process started on `79176f6` latched before the source comparison was considered. The guard integrated onto `test` keeps the runtime pin layers and no longer latches on Git metadata alone.
