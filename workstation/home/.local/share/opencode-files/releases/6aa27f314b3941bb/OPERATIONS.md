# Mutation, diagnosis and recovery

Owner/domain: workspace controller · status: contract v2 · source: control.py and test_control.py.

`inspect`, `status`, `provenance`, `history`, `doctor`, `reconcile` without `--apply`, `gc --dry-run`, and `graph validate` are read-only. Exit 0 means the requested query/operation completed; doctor/graph exit 2 means integrity failure/stale projection; exit 1 means invalid request, precondition, permission or conflict. Reconcile JSON also exposes unresolved physical conflicts and doctor status; RECONCILED means projection work completed, not that unrelated drift was accepted.

The one mutation layer provides register/create (`--from`), move, archive, restore, link, supersede, relate, quarantine and tombstone. Original files are retained; there is no automatic unlink/delete command. `continue` reopens a work package for a later session (state active, session rebound, the previous holder and state kept in `continued`); it reads and changes no file. Native write/edit/patch wraps this same layer around the original executor, preserving native permissions/checkpoints. Managed patch delete/move is refused in favor of a lifecycle command.

1. Acquire one process `flock`; validate authority, schema, class, ID/revision, paths and pending leases.
2. Stage exact bytes privately and fsync; persist PREPARE with operation/transaction ID, real actor/session/call, before-images, expected effects and request hash.
3. Rename without overwrite (`renameat2`), or perform the original authorized Native leaf; fsync changed directories.
4. Verify physical results/invariants; append and fsync COMMIT. The COMMIT is the durable workspace fact. A crash before it leaves a pending intent, not fabricated success.
5. Atomically rebuild/fsync Registry, its seal and the compatibility/DAG projections of what changed; a batch (a finished package) writes them once at its end. Any interrupted view is detectable and rebuildable, and the next operation writes what an interrupted one owed. `reconcile --apply` replays the whole Ledger and writes every view.

Global serialization makes concurrent different-file operations safe. A pending Native leaf leases its paths between prepare and finish. Same-artifact stale revisions conflict. Retrying the exact operation ID returns its receipt without a second leaf/side effect; reusing it for different arguments is refused. Default Native correlation IDs derive from actual session/call identity. CLI calls outside Native identify the local uid; their task/Trace binding is unknown unless provided by the real integration.

Run `doctor --json` first, then `reconcile` for a report. `reconcile --apply` replays only exact before-images or recognizes exact expected after-images. Two occupants, unknown edit results or mismatched bytes remain a named conflict; no overwrite/quarantine guessing. Original invalid Registry/graph bytes are saved under private control/forensics before rebuilding. A torn Ledger tail is retained byte-for-byte and explicitly acknowledged by a sequenced REPAIR event; checksum/parent corruption inside committed history fails closed. Valid histories are never rewritten.

A file changed outside the ledger (a shell append, another host writer) is refused as `BYTES_DRIFT` and reported by doctor as `HASH_MISMATCH`. Both name the expected and found sha256 and, where it applies, the exact `opencode-files accept <id> --expect <revision> --reason ...` command. Only that command records the current bytes as intended; no refusal, reconcile or doctor run accepts anything.

Doctor checks ledger sequence/checksums/schema, stable/unique identities and canonical paths, physical parity/hashes, lifecycle/archive isolation, links, lineage cycles/dangling refs, required objects, unknown durable files and derived-view parity. It reads without moving/repairing. Unknown artifacts are adopted only by explicit register/collection, never by reconcile. `accept ID --expect N --reason TEXT` explicitly records changed observed bytes, previous hash and UNKNOWN writer; it cannot bless generated handoff views or archived objects.

Doctor answers in seconds, also with millions of archived files. `status`, `critical`, `warning`, `codes` (how many findings of each code) and the exit code always cover every finding; what is listed is folded:

- Few findings of a code stay as they are. More are one entry for each place (the work package, or the folder below work/, archive/ or quarantine/) with `count`, some paths and `list`, the command that lists them. Places beyond the limit are one last entry that still counts. `list_count` says when the command lists more than the entry (a place inside another, or the whole code).
- `--code CODE` (repeatable) and `--under PATH` list those findings one by one, `--details` lists everything including all info. `reconcile` shows the same short report, `reconcile --details` the whole one.
- A folder below archive/ or quarantine/ in which nothing is registered, at any depth, is one `UNREGISTERED_LIFECYCLE_TREE` with its number of files; the archive's own namespaces are looked into. Counting takes about 15 s at most in the short report (`counted` then says `at least`); the folder itself is always reported. A file beside registered objects is still one `UNREGISTERED_LIFECYCLE_FILE`. A folder covered by a registered legacy report is not entered. Folders that cannot be listed, there or in a work package, are counted (`unreadable_folders`) or named (`UNREADABLE_FOLDER`, a warning).
- Doctor waits up to 10 s for a running operation and holds no lock while it checks. When another operation runs meanwhile it checks once more, and says `CHANGED_DURING_CHECK` if that happens again.

Only `new` (and `migrate`, for a folder with a legacy task.json) writes a work package row. `register --kind work_package` is refused, and a row without a package's own facts is refused wherever it comes from: it would break every later status, mutation and doctor.

Release recovery drills cover stale/duplicate/invalid Registry, dangling/absent graph, orphan file, changed/archive bytes, torn intent, crashes after prepare/filesystem/commit, conflicting writers and idempotent retries. All use disposable roots, with failure injection disabled outside an explicitly marked /tmp fixture.
