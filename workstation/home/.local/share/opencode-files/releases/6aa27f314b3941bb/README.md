# OpenCode workspace/artifact control plane

Owner/domain: `frank.files` · contract v2 · verified by release qualification, not a wall-clock claim.

`opencode-files` is an installed shell CLI. Start with `opencode-files status` (work packages and project paths), `opencode-files inspect art_<id>` or `inspect /exact/registered/path` (canonical object/revision), and `opencode-files doctor --json` (integrity: totals, and findings folded by place; `--code CODE`, `--under PATH` or `--details` list them one by one). The existing bookshelf lists projects in place; it grants no ownership. Query actual active execution tasks with the advertised **SuperTask** `supertask_list`/`supertask_get` tools. An unbound package says `UNBOUND`.

Reuse the exact work-package directory returned by `new`:

| Directory | Contents |
|---|---|
| source/ | isolated source checkout; ordinary project edits stay in their repository |
| ops/ | operation/check/rollback scripts |
| logs/ | execution/activity logs |
| evidence/ | test and acceptance receipts |
| backups/ | private preimages with original-path metadata |
| build/ | disposable build output |
| tmp/ | scratch, including a script's internal outputs before register |
| deliverables/ | final reports/files intended for the user |

Native write/edit records a file at once, under the original permissions and transaction wrapper. Shell output in ops/logs/evidence/backups/deliverables/plans of an active package is adopted when the package is finished or handed off; `register --from` publishes one file at once.

The layout keeps files in order and described for whoever continues; it does not fence a session into one folder:

- Any work package may be added to: new files, and folders of your own beside the standard ones (a project folder, notes). The ledger records only the standard folders; the handoff names the others.
- What already exists in a package the session does not hold keeps its history: change it with write/edit, or `move`/`archive` it by ID. Raw shell `rm`/`mv`/overwrite there is refused.
- `opencode-files continue <package>` takes a package over: it is active again and bound to the calling session, whose `$OPENCODE_WORK` it becomes. Who held it before, and in which state, stays on the package (`continued`). No file is read or changed. A closed package takes new files in its standard folders only this way, or one at a time through `register --from`.
- A new entry directly in `work/` comes from `new`, which gives it its description (`task.json`).

If an external, source, or runtime reference is no longer required, an authorized writer may run `opencode-files retire-reference <artifact-id> --expect <revision> --reason <reason>`. To require it again when the object exists, use `require-reference` with its current revision and a reason. These commands record the explicit requirement change in the existing ledger and do not read, move, or delete the external object. Requiring it does not verify its content; republish and inspect the handoff.

One mutable artifact has one stable `art_…` identity across move/archive/restore. Current rows come from committed Ledger events: reading starts at the sealed Registry and applies what was appended since, or replays everything when a byte of either differs. Do not edit `control/registry.json`, `graph.json`, `task.json` or generated handoffs to change state.

The plugin registers the local [deep-research workflow](deep-research.md) with native tool names and this workspace layout. Read-only readers return findings; an authorized caller or explicitly delegated writer publishes them. Skill instructions never grant permissions. Native skill precedence requires Core's compatibility discovery to treat imported skills as fallbacks; qualify the selected skill path in an actual Native instance, not just plugin `active` status. Repeated context/generate/compaction hooks replace the plugin's current frame, including removing a finished package.

```sh
opencode-files new short-slug --session ACTUAL_SESSION --project /actual/repo
# Reuse its exact returned directory, here written as $WORK.
# Native write/edit records durable outputs automatically, preserving original permissions.
# Shell producers write scratch, then explicitly publish:
printf 'result\n' > "$WORK/tmp/report.txt"
opencode-files --operation-id report-v1 register "$WORK/deliverables/report.txt" --from "$WORK/tmp/report.txt" --class generated
opencode-files inspect art_RETURNED_ID
opencode-files move art_RETURNED_ID "$WORK/evidence/report.txt" --expect 1
opencode-files archive art_RETURNED_ID --expect 2
opencode-files restore art_RETURNED_ID --expect 3
opencode-files continue "$WORK"   # a later session takes the package over
opencode-files history --artifact art_RETURNED_ID
opencode-files provenance art_RETURNED_ID
opencode-files graph validate
opencode-files doctor --json
opencode-files doctor --json --under "$WORK"   # what concerns this package; the totals stay those of the workspace
```

`--operation-id` is a global option before the subcommand; reuse it only for the identical request. Revision conflicts require inspect, then a deliberate new request. `--help` and `schema` describe exact arguments; do not invent tools/skills or units. A process that must keep running uses `background:true`; an `&` job inside a command ends with that command (the result names it), and setsid is refused.

Maintenance builds a new immutable release with `python3 -B release.py build --source SOURCE --destination RELEASES --effect EFFECT_PACKAGE --parser PARSER_FILE`, then runs `release.py verify RELEASE` and `release.py smoke RELEASE` before activation. Verification checks bytes and modes; smoke launches the installed executable directly and checks work-package creation and the bound-HOME refusal.

For continuation, publish a bounded payload using `handoff WORK --from PAYLOAD.json` (see `handoff.schema.json`). Read `HANDOFF.md`, then `inspect WORK` once. PASS_FRESH completes inspection. Snapshots retain literal NOT_TESTED/PARTIAL/NOT_PROVEN. `finish WORK --state complete|partial|blocked` closes a **work package**, never a SuperTask execution task.

Progressive reading: [authority and architecture](AUTHORITY.md), [transactions and recovery](OPERATIONS.md), [class/permission/retention policy](POLICY.md). Source schema: [control.schema.json](control.schema.json). Test fixtures never target production. No daemon, new database, scheduler, Trace or Memory store is introduced.
