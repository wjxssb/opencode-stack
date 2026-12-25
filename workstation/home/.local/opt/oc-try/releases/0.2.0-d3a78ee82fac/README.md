# oc-try

OpenCode changes itself through this, with a way back whatever happens: its plugins, MCP servers, agents, commands, skills and settings, and
its own code and version. Python 3 and its standard library; `plugin/` is the tool `self_change` that OpenCode's agents use.

Why: Core's file watcher puts a changed configuration in force within about a second. Before this, a syntax error left OpenCode without plugins
and MCP servers, a plugin that ended the process on load kept it from ever starting, one that never returned kept it from ever answering, and a
permission rule could take from the agent the tools to undo it, a plugin's part in the window could end or hang every window while the service
was well. Each of these stayed until a person repaired it.

## How a change stays safe

1. **Tried beside OpenCode.** `check` starts an OpenCode of its own (private folders, the live program) with the changed parts. Where they have a
   part in the window (a plugin's `tui`, `cli.json`, a new version) it also opens the window on a terminal of its own, empty and with a session,
   waits until the plugins are in, and presses a key. `preview` keeps it up and gives the command that opens its real window, so that what shows on
   screen can be looked at first.
   A folder of a try whose program was killed before it could clean up is taken away by the next try.
2. **Remembered.** `apply` keeps what was there, writes in one step, and looks at the live service: what worked before must still work, the
   agent that made the change must still be able to put it right, and the window a person opens must still open (looked at before and after a
   change that has a part in it). If not, it is put back at once.
3. **On trial.** A guard, a process outside OpenCode, waits for `keep`. At the deadline, or as soon as OpenCode has not answered for a minute, it
   puts everything back and restarts the service if it hangs.
4. **Before every start** (`boot`, `ExecStartPre` of the unit): a configuration that cannot be read, or three starts that ended at once, takes the
   last set that worked. This does not depend on how the change got in.
5. **Every two minutes** (`tend`, `opencode-oc-try.timer`): sets that really worked are kept as such (ten minutes up, a turn that ended well, the
   window opens); a service that no longer answers for four minutes is restarted, with the last set that worked if the newest is not proven. A new
   set on which the window does not open, twice, while a bare one does, goes back to the last it opened on, without a restart.
6. **Told.** What becomes of a change after the call that made it has ended (put back, a new version running, no word on it yet) is said in the
   session that made it, once, and wakes it unless the person had stopped it.

What is put back is written only where the file still holds what the change wrote; otherwise the state is `conflict` and nothing is overwritten.
What was taken out is kept beside the record.

## Commands

    oc-try check   (--plugin DIR | --mcp NAME=JSON | --runtime DIR | --config FILE) [--expect-tool NAME]
    oc-try preview (the same)                      ends by itself after --minutes 20
    oc-try apply   [--plugin-add DIR] [--plugin-replace OLD NEW] [--plugin-remove DIR] [--mcp-add NAME=JSON] [--mcp-remove NAME]
                   [--file PATH=SOURCE] [--config FILE] [--runtime DIR] [--install] [--dry-run]     several make one change
    oc-try keep ID --saw TEXT      oc-try back ID      oc-try status [ID]
    oc-try core source DIR         a working copy of the source of the version that runs, with its packages; stopped on the way, the same call goes on
    oc-try core build [DIR]        the next version from it; the folder it names is what --runtime takes
    oc-try core stage BUILD        a release of it (apply does it)
    oc-try note, adopt             another tool's change of OpenCode's own files: a copy before, on trial after
    oc-try boot, tend, guard       for the unit, the timer and apply

One JSON object each. Exit 0: done. 1: a check failed, or it was put back. 2: refused, nothing changed.

A change that needs a restart (`--runtime`, the service's unit) runs under `ocsvc update --authorize "user:…" -- …`, which waits until no turn
runs. `self_change` does that after the person said yes; what waits is on record as `planned`, and dropped if it never comes to it.

A plugin with nothing for the service (only `tui`) is named in `cli.json`, where the window looks for it; the others in `opencode.jsonc`.

`--plugin-replace` takes the new plugin's folder or its whole version, changed from a copy of the version in use. What names the old one follows:
settings anywhere in the configuration that hold a place in it or the checksum of one of its files, and the new version's own lists of files
with their checksums. Programs outside it whose checksums it relies on are taken as they are now, and the question names them. Units and other
files that still name the old version are listed as `still_old`; they are changed with `--file`.

This program is changed the same way, with its plugin: `~/.local/opt/oc-try/current`, which `boot` and `tend` run from, follows. The tests of the
version in use (`test_oc_try.py`: a crash, a configuration nobody can read, nobody confirming, a version that does not start) are put to the new
one first, and the version in use watches over the trial.

`--install` copies a plugin's folder, or the `dir` of an MCP server, to `~/.local/share/opencode-plugins|opencode-mcp/<name>/<version>-<digest>`;
`{dir}` in the server's entry stands for that place. `status` says where each copy came from.

## State: `~/.local/state/oc-try`

`<id>/apply.json` (record and events; never contents), `<id>/preimage*`, `<id>/taken-out*`; `good/`: the sets that worked; `watch.json`,
`restored.json`. 0700/0600.

## What it does not do

- The try makes no model call. What only shows when a tool runs is found in the trial.
- It does not judge whether a change is good. That is what looking at it is for.
- It brings back programs, settings and files, not data. A new Core is started on a database of the shape of the live one (nothing in it); if it
  changes that shape, the version in use has to go on with it afterwards: it writes a session, the new one is started on that, then it reads and
  writes again. A change that only adds passes; one that takes away, renames or rewrites is refused with what is missing. What a plugin does to
  its own data is not looked at.
- Files with keys and sign-ins (`secrets/`, `service*.json`, `hosts.json`, `ssh.json`, `devices.json`) are refused.

## Installed

`~/.local/opt/oc-try/releases/<version>-<digest>` with `current`; `~/.local/bin/oc-try` leads there; the plugin is the last entry of `plugins`;
a drop-in of `opencode.service` (`ExecStartPre=-… boot`) and `opencode-oc-try.{service,timer}` (`tend`). The first begins with `-`, both have a
time limit: a fault in here never keeps OpenCode from starting. `tend` opens OpenCode's window for every new set of files: 2 GB are its limit.

## Tests

    python3 -B -m unittest -q                     in temporary folders, against a stand-in for the service; nothing live is touched
    bun plugin/test.mjs; node plugin/test.mjs

`OC_TRY_GUARD=inprocess|fork|systemd` picks how the guard runs. `--state-dir`, `--live-config`, `--api`, `--elf`, `--location` point it elsewhere.
