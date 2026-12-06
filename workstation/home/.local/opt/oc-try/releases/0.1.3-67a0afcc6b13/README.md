# oc-try

Apply a change to OpenCode's `opencode.jsonc` (a plugin entry, or a whole candidate file) with a way back.
One file, Python 3 standard library only. Not installed anywhere; run it as `python3 -B oc_try.py …`.

Why: Core's file watcher applies a config change to the running service within about a second. A syntax error
unloads every plugin and MCP server, a plugin whose hook throws refuses every tool call, and `opencode.jsonc`
has no checkpoint. `oc-try` tries the change away from production first, writes atomically with a pre-image,
checks the live service, and puts the pre-image back unless the change is confirmed. A session that locked
itself out cannot confirm, so its change is undone.

## Commands

    oc-try check (--plugin DIR | --config FILE) [--expect-tool NAME]... [--timeout S]
    oc-try apply (--plugin-add DIR | --plugin-replace OLD NEW | --plugin-remove DIR | --config FILE)
                 [--expect-tool NAME]... [--confirm-within S] [--no-check]
    oc-try keep ID
    oc-try back ID
    oc-try status [ID]

Every command prints one JSON object. Exit 0: done. Exit 1: a check failed, or the change was put back.
Exit 2: refused before anything was changed.

`check` changes nothing live. It checks the candidate's shape (`plugins`, `mcp.servers`, plugin directories
that do not exist), then boots a scratch server with the live ELF: private `HOME`, config, data, cache and
state directories under the temp directory, a config holding only the plugin entries that are not in the
live config as they stand, no MCP servers, no providers. It requires every external plugin to be `active`,
every `--expect-tool` to be in the registered tool list (`GET /api/experimental/runtime/catalog`), and no
plugin or config failure line in the scratch log. The server is stopped and its directory removed.

`apply`:

1. the same pre-flight (`--no-check` skips only the scratch server);
2. reads the live service: active plugins, connected MCP servers;
3. stores the pre-image and `apply.json` under `~/.local/state/oc-try/<id>/` (0700, files 0600);
4. starts the guard, then writes the file (temp file beside it, same mode, fsync, rename; a symlink's target is
   written). Plugin operations edit the text: one element of `plugins` is added, re-pointed or removed, every
   other byte stays. The result is parsed again and must equal the intended config;
5. waits up to 20 s for the live service: a new or changed plugin must be active, a removed one gone, no plugin
   that was active may be missing or failed, no MCP server that was connected may be lost (one the candidate
   itself removes is not a loss). Otherwise the pre-image goes back at once. After the wait it reads its record
   and the file again: if the guard, `back` or another writer acted meanwhile, it reports that state and exits 1;
6. prints the id, the deadline and the `keep` command. At the deadline (default 180 s) the guard puts the
   pre-image back unless `keep` ran. The guard is a transient user unit `oc-try-guard-<id>`, or a detached
   process where `systemctl --user` does not work.

The live service answers per location (a directory). The global config counts in every location, so for a
config under `~/.config/opencode/` the requests in steps 2 and 5 name none and the server answers for its own
working directory. A project config (`<project>/opencode.json[c]` or `<project>/.opencode/opencode.json[c]`)
counts only in that project, so the requests name it: `?location[directory]=<project>`. `--location DIR`
overrides both; any other file name is refused without it. The location is in the output and in `apply.json`.
Asking about a project makes the live service load that location if it was not loaded.

`keep` confirms. `back` puts the pre-image back now, also for a kept change. Both `back` and the guard write
only if the file still holds exactly what `apply` wrote; otherwise they record `conflict` and leave it alone.

## Rules it follows

- It refuses rather than guesses: OLD not present exactly once, DIR already present, a config that does not
  parse, an edit it cannot place, a file that changed since it was read, a live API that does not answer.
- A second `apply` on the same file is refused while an earlier one is still waiting for `keep` or `back`.
- It never prints or records config contents: hashes, plugin directories and statuses only. The pre-image
  copy is the one place the content is stored (0600).

## What it does not do

- The pre-flight makes no model call and no tool call, so a hook that throws only when a tool runs passes
  `check`. That case is what the guard is for.
- `--expect-tool` is checked on the scratch server only, not on the live service after the write.
- Only plugin entries that are absolute directories are verified; a package spec is written but not checked.
- `mcp` entries outside `mcp.servers` are not shape-checked.

## Options for tests and unusual setups

`--live-config PATH`, `--location DIR`, `--state-dir PATH`, `--api URL` (password in `OC_TRY_API_PASSWORD`; default: the live
service record), `--elf PATH` (default: the binary behind `~/.local/bin/opencode`), `--watch-timeout S`,
`--settle S`. `OC_TRY_GUARD=inprocess|fork|systemd` picks how the guard runs (`inprocess`: a thread of the
calling process, for tests).

## Tests

    python3 -B -m unittest -q

They run in a temp directory against a fake HTTP API and a stub server binary; nothing live is touched.
