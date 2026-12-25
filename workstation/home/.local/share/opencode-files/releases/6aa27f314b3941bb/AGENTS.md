# Workspace/artifact subsystem

Read [README.md](README.md) for CLI entry points. Read [AUTHORITY.md](AUTHORITY.md) when deciding which state to trust; [OPERATIONS.md](OPERATIONS.md) for mutation/recovery; [POLICY.md](POLICY.md) for classes, permissions, plans and retention.

Change source in an isolated Git worktree. Never edit installed releases. Run `python3 -B -m unittest -q` and `node --test policy.test.mjs bridge.test.mjs server.test.mjs` before qualifying a release. Package with `release.py build`, then `release.py verify` and `release.py smoke` on the installed candidate; hashes alone cannot validate executable permissions. Keep actual Native/model acceptance separate from component tests. Runtime owner, DB, Trace, Memory, SuperTask and project worktrees retain their existing authority and permissions.
