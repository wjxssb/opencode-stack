---
name: self-improve
description: 'Change OpenCode itself, from inside it and with a way back: give it a plugin, an MCP server, a tool, an agent, a command or a skill; change a setting, how a tool behaves, what its windows show; or change Core and move to a new version. Try it beside OpenCode, put it in force, look at it on screen, keep it or take it back. Use when the user asks to improve, fix, extend, update or adapt OpenCode or its tools, to add or build a plugin or an MCP server for it, or when the same tool failure keeps coming back.'
---

# Change OpenCode itself

Nothing about OpenCode is out of reach from here: its settings, agents, commands and skills, its plugins and MCP servers, the texts and
behaviour of its tools, its windows, Core's own code, and `self_change` itself. `self_change` puts a change in force and stays with it: a change that breaks
OpenCode goes back by itself, also when it no longer starts, answers, opens its window, or leaves you your tools. So change what should change, and spend the
care on looking whether it is right.

## 1. What for, and what was tried

- What the user must notice afterwards, in one sentence. That sentence is the `summary` they decide by.
- `self_change {"op":"status"}`: earlier changes, and why some went back. `memory_search` for the topic.
- Without a request, evidence first: `oc-friction` (14 days), `oc-friction --days 3 --tool read`. Read two or three real cases before you
  change anything. A better input or a shorter answer of an existing tool beats a new tool.
- More than a few steps: keep the milestones with `goal_checkpoint`; the last one is always "seen working".

## 2. The way that fits

| Wanted | Way |
|---|---|
| A tool this project needs: a program or an API wrapped, or an MCP server that exists connected | `capability_create`, `capability_build_test`, `capability_activate`. Nothing of OpenCode's own changes |
| An MCP server for every session | its folder, then `mcp_add` |
| A new or changed tool, something before or after a tool call, what the model is told, a panel or a line in the window | a plugin: `plugin_add`; a new version of one that is there: `plugin_replace` |
| An agent, a command, a skill, `AGENTS.md`, which tools come only when wanted | the file under `~/.config/opencode`: `files`. `agents/NAME.md`, `commands/NAME.md`, `skills/NAME/SKILL.md`: front matter with a `description`, below it what the model is told (in a command `$ARGUMENTS` stands for what the user typed after it). Take one that is there as the pattern |
| Models, permissions, any other setting | a whole new `opencode.jsonc`: `config` |
| Built-in tools, the loop, the terminal or web window, the server | Core: section 5 |

## 3. Make it in a folder of your own, try it there

Work in your work package; never edit what is installed. For a new version of a plugin that is there, copy its whole version (the folder
`opencode.jsonc` names, with what lies beside it in the release) and change the copy, or take its source where `self_change status` says it was
made. Settings that name the old version's files or checksums, and its own lists of them, are brought along. `self_change` itself is changed like that
too, with the `oc_try.py` beside its plugin: the version in use first puts its own tests for bringing OpenCode back to the new one, and then watches
over it. The smallest plugin is a folder with these two files:

```js
// index.mjs
export default { id: "clock", setup: async (ctx) => {
  const tool = await ctx.tool.transform((editor) => editor.add({
    name: "clock_now", description: "The time on this computer.",
    input: { type: "object", properties: {} }, output: { type: "object", additionalProperties: true }, options: { codemode: false },
    execute: async () => { const now = new Date().toString(); return { title: now, output: { now }, content: [{ type: "text", text: now }] } },
  }))
  return () => tool.dispose()
} }
```
```json
{ "name": "clock", "version": "0.1.0", "private": true, "type": "module", "exports": "./index.mjs" }
```

What a plugin shows in OpenCode's window is a file `tui.js` or `tui.tsx` beside it, or alone in a folder of its own. Either is taken as it is:
nothing to build or to install, `solid-js` and `@opentui/solid` come with OpenCode, and in a `.tsx` the elements are written as they are
(`<text fg={ctx.theme.text.muted}>…</text>`).

```js
import { createElement, insert } from "@opentui/solid"
import { createSignal, onCleanup } from "solid-js"
export default { id: "clock-line", setup: (ctx) => ctx.ui.slot({ append: "home.footer", render: () => {
  const [now, set] = createSignal(new Date()), timer = setInterval(() => set(new Date()), 1000)
  onCleanup(() => clearInterval(timer))
  const line = createElement("text")
  insert(line, () => now().toLocaleTimeString())
  return line
} }) }
```

The places are `home.logo`, `home.footer`, `prompt.input`, `prompt.footer`, `session.composer.top`, `session.panel`, `sidebar.content`,
`sidebar.footer`; `prepend`, `append`, `before`, `after` or `replace` one of them. Keep it as quiet as what stands beside it: the user looks at
it all day.

The whole interface (hooks, tools, session, permission, events, what a plugin can show in the window) is in `packages/plugin/src`
(`README.md`, `promise/`, `tui/`) of OpenCode's source; `oc-try core source DIR`, in the background, gives you a copy.

- Its own tests, in its folder.
- `oc-try check --plugin DIR --expect-tool NAME` (or `--mcp 'NAME={…}'`, `--config FILE`): it loads in an OpenCode of its own, and its window
  still opens.
- Where it shows on screen, look at it before anyone else has to: `oc-try preview --plugin DIR` in the background (no pipe behind it: it answers
  at once and stays up), then `sandbox_open` with the command it answers with. That is the real window with your change in it, on your own screen. Use it, look at the picture, mend it, and only
  then go on. Stop the preview when you are done.

## 4. In force, looked at, kept

1. `self_change {"op":"apply", "summary": "…", …}`. It tries the change once more, asks the user, puts it in force and watches. New tools are
   there from your next step.
2. Look at it where it runs now. Call the new tool for real. What shows on screen you look at: `sandbox_open` without a command opens
   OpenCode's own window on your screen, `desktop_look` shows the user's. Take the picture from before the change and the one after it into one
   view (`read` with `image:{compare}`), and say what you see, not what you expect. Look at one thing next to it that must still work.
3. `self_change {"op":"keep","id":"…","saw":"what you used or looked at, and what it showed"}`, or `back`.

Not kept in 15 minutes, it goes back. That is meant for the case that your own hands are gone: do nothing, and it is undone. If a message says
that your change was put back, OpenCode is as it was before: find the cause first (`check`, `preview`), then try again. The same change twice
without a new insight is not a try.

An edit of OpenCode's own files with `edit`, `write`, or a command with `host_session` is watched in the same way. `self_change` is the
better way: it tries first.

## 5. Core

1. `oc-try core source <work package>/core` in the background (seconds, or a few minutes when its packages have to be fetched): a working copy of
   exactly the version that runs, with its packages, on a branch of its own. Stopped on the way, the same call goes on; it, not `bun install`,
   mends packages that are missing or half there.
2. Change it. Tests: `cd packages/<name> && bun run test <files>`, `bun run typecheck`. Commit.
   The session database is only added to (`packages/core/src/database`: a migration, named in `migration.gen.ts`, with new tables or new
   columns that may stay empty or have a default), or the version before could not go on with it and there would be no way back. The try
   proves it. What no version in use needs any more, a later version takes out.
3. `oc-try core build <work package>/core` in the background (one to two minutes): the next version, in a folder it names. It refuses a source
   that lacks anything of the version in use.
4. `oc-try preview --runtime FOLDER`: its window, looked at as in section 3.
5. `self_change {"op":"apply","runtime":"FOLDER","summary":"…"}`. OpenCode restarts for it once no turn runs, yours included: end your turn and
   record the request as waiting. A message wakes you when the new version runs. Look at it, then keep it. A version that does not start, or
   stops answering, is exchanged for the one before by itself.

Never restart the service yourself, and never run another release script to do it.

## 6. Afterwards

- The user hears in a line or two what is different and what you saw. The request is done only when the change is kept.
- Later, on real calls: `oc-friction --split <time of the change>`. A change that did not move what it was for is taken back.
- What was decided and why is remembered by itself; Trace holds every change with its way back.

## What stays the user's

- The yes in the window that asks. Say in the `summary` when a change loosens something that protects the user: what is asked first, a guard,
  what is recorded (`execution.json`).
- Restarts outside `self_change`, deleting data, publishing, pushing. After a new Core or a larger change is kept, offer to bring the snapshot
  repository `~/opencode-setup` up to date.
- Keys and sign-ins (`secrets/`, `service*.json`, `hosts.json`, `ssh.json`, `devices.json`) are read by OpenCode, never by you.
- Data stores (the session database, Memory, Trace) are changed by the programs that own them. A new version of a plugin that keeps data only
  adds to it as well, or first copies it aside: `back` brings back the plugin, not what it did to its data.
