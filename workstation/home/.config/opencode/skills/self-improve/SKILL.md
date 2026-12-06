---
name: self-improve
description: 'Improve OpenCode itself: find where tool calls go wrong in real use, then change a plugin, a tool''s description or input handling, an MCP adapter, config, or Core, test the change away from production, apply it with a way back, and check afterwards that it helped. Use when the user asks to improve, fix or extend the harness, its tools or plugins, or when the same tool failure keeps coming back.'
---

# Improve OpenCode itself

build and goal can already write everything involved; this is the procedure that keeps a change from breaking the
service you are running in. It is a capability of the session you are in, not a separate mode. A long improvement
is a goal: `/goal <what must be true afterwards>` with a `check:` command.

## 1. Evidence first

`oc-friction` reads the execution journal (no model, about 0.1 s) and lists findings with counts:
`oc-friction` (14 days), `oc-friction --days 3 --tool read`, `oc-friction --json`.
A finding says something happens, not that it is worth a change. Before changing anything, read two or three real
cases of it (the session database holds inputs and error text: query one session by id, never scan or poll it).
Prefer the smallest fix that removes the failure: an input repair beats a longer description; a shorter tool answer
beats a bigger cap. Do not add a tool, an MCP server or a plugin when an existing one can be changed.

## 2. What can change without a restart

Core's file watcher applies these to running sessions at their next step:
- a plugin's files, or a `plugins` entry in `~/.config/opencode/opencode.jsonc` (a plugin can add tools and can
  rewrite any tool's description, input schema, input and output: `ctx.tool.transform`, the `session.context` hook,
  `tool.hook("execute.before" | "execute.after")`);
- an MCP server's entry; agents, commands, skills; `AGENTS.md`.
Core's own code (built-in tools, the loop, the TUI) needs a new binary: section 5.

## 3. Make the change in a copy

Releases are immutable: never edit an installed plugin or MCP release in place. Work in a work package under
`~/opencode/work/` (a git worktree of the component's source; `~/opencode/manifest.json` says where each source is),
run the component's own tests, then build a new release directory beside the old one.

## 4. Apply a plugin or config change: `oc-try`

Never hand-edit `opencode.jsonc`: it has no checkpoint, and one syntax error used to unload every plugin.
- `oc-try check --plugin <dir> --expect-tool <name>`: loads the candidate in a scratch server on a private data
  directory. Nothing live changes.
- `oc-try apply --plugin-add <dir>` | `--plugin-replace <old> <new>` | `--plugin-remove <dir>` | `--config <file>`:
  checks first, saves the current file, writes the new one atomically, then watches the live service. If a plugin
  fails or a connected MCP server disappears, the saved file goes back at once.
- After a successful apply, **make one real tool call**, then run the printed `oc-try keep <id>`. If you do not,
  the saved file goes back by itself at the deadline. That is the safety net for a change that broke your own tools:
  do nothing and it is undone.
- `oc-try back <id>` undoes a kept change; `oc-try status` lists them.

## 5. Core itself

Change Core in a worktree, run `bun typecheck` and the tests of what you touched (every `bun test` inside
`unshare --user --pid --fork --mount-proc sh -c '…'`), build and stage a candidate. Putting a new Core into service
restarts the service: that step is the user's to approve, through `ocsvc update`. Prepare it, show the plan check,
and ask. Never restart the service, and never run an activation script to see what it does.

## 6. Verify, then keep or revert

- The component's tests, and one real use of the changed tool in this session.
- Later, on real calls: `oc-friction --split <the time of the change>` shows each tool's failure rate before and
  after. A change that did not move its finding is reverted, not kept as decoration.
- Record what changed and why in the work package's report, and the result of the check.

## Limits that still hold

What needs the user's word still needs it: restarts, deleting data, publishing, sending. Do not write to the
production database, to `execution.json`, or to another session's files. Memory, Trace and review keep their own
rules. If the same approach fails twice, stop and say what you found.
