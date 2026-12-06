# OpenCode: one maintained version

Maintenance entry: `/home/frank/opencode` (source, runtime, manifest, reports and rollout tools).
Daily command: `/home/frank/.local/bin/opencode`.
Runtime selector: `/home/frank/.local/share/opencode-runtime/current`.

`opencode`, legacy `opencode2`, and `lr` use this same selected release. Compatibility names are not separate versions. No `opencode1` or `opencode-backup` command is installed on this host.

Verified current native ELF SHA-256 on 2026-10-16: `0786bee20349da643c0aa598ff8b8c38bbebc1d3d0f4c971565b727c691b0f98`.
The maintenance manifest and current selector are authoritative for later updates.

Historical source/build/evidence directories are retained as history and dependencies; they are not separately maintained releases. Existing old user TUI/SSH-hold processes are preserved until their normal exit. The preceding qualified native binary `56dce773f9a6ab3ab86f602dff453354fa036bd39403b58a869b7c0d75223b9d` is the explicit rollback artifact.

The removed PATH backup launcher and exact entry/document preimages are recorded under `/home/frank/.local/state/opencode-maintenance/archives/entries-20261016`; restoring them requires the reviewed CAS rollback, which refuses independent drift.
