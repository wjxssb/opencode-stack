// self-change: OpenCode changes itself on trial.
//
// The work is done by oc_try.py beside this folder, in processes of its own: it tries a change beside OpenCode, puts it in force, watches, and
// puts it back when OpenCode breaks, does not start again or nobody confirms it. This plugin gives an agent the hand to it (`self_change`) and
// puts what other tools change of OpenCode's own files on trial too. It keeps nothing in memory: a change may reload it in the middle of a call.
import { spawn } from "node:child_process"
import { readFileSync, readdirSync, realpathSync } from "node:fs"
import os from "node:os"
import path from "node:path"
import { fileURLToPath } from "node:url"

const PROGRAM = fileURLToPath(new URL("../oc_try.py", import.meta.url))
const TRIAL_S = 900
const WAIT_S = 6600 // an update runner lives two hours

const failure = (text, kind = "command_failed", code) => Object.assign(new Error(text), { metadata: { failure: { kind, ...(code ? { code } : {}) } } })
const list = (value) => (Array.isArray(value) ? value : [])
const real = (file) => {
  try { return realpathSync(file) } catch { try { return path.join(realpathSync(path.dirname(file)), path.basename(file)) } catch { return file } }
}
const clock = (stamp) => String(stamp ?? "").slice(11, 16)
/** How a change is taken back, for whoever keeps the record of the call (Trace). */
const undo = (id) => ({ undo: { ref: `self_change:${id}`, how: `self_change {"op":"back","id":"${id}"}` } })

/** The files another tool's call names, as it names them. */
export const named = (tool, input) => {
  if (tool === "edit" || tool === "write") return [input?.path ?? input?.filePath].filter((file) => typeof file === "string")
  if (tool === "patch") return [...String(input?.patchText ?? input?.patch ?? "").matchAll(/^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$/gm)].map((found) => found[1].trim())
  return []
}

/** What of a call does not fit the tool's fields. OpenCode lets it through, and a misspelt field left out in silence would be another change than the one that was meant. */
export const unfit = (schema, value, at = "") => {
  if (schema.enum && !schema.enum.includes(value)) return [`${at} is one of ${schema.enum.join(", ")}`]
  if (Array.isArray(value)) return value.flatMap((one, n) => (schema.items ? unfit(schema.items, one, `${at}[${n}]`) : []))
  if (!value || typeof value !== "object" || !schema.properties) return []
  const name = (key) => (at ? `${at}.${key}` : key)
  return [
    ...list(schema.required).filter((key) => value[key] === undefined).map((key) => `${name(key)} is missing`),
    ...Object.entries(value).flatMap(([key, one]) => (schema.properties[key] ? unfit(schema.properties[key], one, name(key)) : [`there is no field ${name(key)}; there are ${Object.keys(schema.properties).join(", ")}`])),
  ]
}

/** The command line for a change: the tool's fields as oc_try.py takes them. */
export const flags = (input) => {
  const out = []
  for (const dir of list(input.plugin_add)) out.push("--plugin-add", dir)
  for (const { old, new: next } of list(input.plugin_replace)) out.push("--plugin-replace", old, next)
  for (const dir of list(input.plugin_remove)) out.push("--plugin-remove", dir)
  for (const { name, entry, dir } of list(input.mcp_add)) out.push("--mcp-add", `${name}=${JSON.stringify({ ...entry, ...(dir ? { dir } : {}) })}`)
  for (const name of list(input.mcp_remove)) out.push("--mcp-remove", name)
  for (const file of list(input.files)) {
    if (!file.from === !file.remove) throw failure(`${file.path}: give "from", the file that holds its new content, or "remove": true to take it away.`, "invalid_arguments", "FIELDS_WRONG")
    out.push("--file", `${file.path}=${file.from ?? ""}`)
  }
  if (input.config) out.push("--config", input.config)
  if (input.runtime) out.push("--runtime", input.runtime)
  if (!out.length) throw failure("Say what to change: plugin_add, plugin_replace, plugin_remove, mcp_add, mcp_remove, files, config or runtime.", "invalid_arguments", "NOTHING_TO_CHANGE")
  for (const name of list(input.expect_tools)) out.push("--expect-tool", name)
  return out
}

/** What went wrong, from an answer of oc_try.py. */
export const problem = (answer) => {
  const tried = answer.preflight ?? {}
  const said = [answer.refused, ...list(answer.problems), ...list(tried.problems), ...list(tried.scratch?.problems)].filter(Boolean).map(String)
  return [...new Set(said)].join("; ").slice(0, 2500) || "it gave no reason"
}

export default {
  id: "self-change",
  setup: async (ctx) => {
    const options = ctx.options ?? {}
    const home = os.homedir()
    const state = options.state ?? path.join(home, ".local/state/oc-try")
    const program = options.program ?? PROGRAM
    const trial = options.trial ?? TRIAL_S
    const updater = options.update ?? [path.join(home, ".local/bin/ocsvc")]
    const config = real(path.join(home, ".config/opencode"))
    const units = real(path.join(home, ".config/systemd/user"))
    const here = ctx.location?.directory ?? home

    /** Runs a program to its end and gives back what it printed. A stopped call stops it only where `signal` is given. */
    const exec = (command, args, { signal, seconds = 600 } = {}) =>
      new Promise((resolve) => {
        const child = spawn(command, args, { stdio: ["ignore", "pipe", "pipe"], signal, killSignal: "SIGTERM", timeout: seconds * 1000 })
        let out = "", err = ""
        child.stdout.on("data", (data) => { out += data })
        child.stderr.on("data", (data) => { err = (err + data).slice(-2000) })
        child.on("error", (error) => resolve({ code: -1, out, err: String(error.message) }))
        child.on("close", (code) => resolve({ code, out, err }))
      })
    const run = async (args, how) => {
      const { code, out, err } = await exec("/usr/bin/python3", ["-I", "-B", program, ...args, "--state-dir", state], how)
      try { return JSON.parse(out) } catch { return { ok: false, refused: err.trim().split("\n").at(-1) || `oc-try ended with ${code} and said nothing` } }
    }
    /** The conversation the person is in: what a subagent changes is that one's to look at, to keep and to hear of. */
    const top = async (id) => {
      for (let n = 0; n < 8; n++) {
        const about = await ctx.session.get({ sessionID: id }).catch(() => undefined)
        const parent = (about?.data ?? about)?.parentID
        if (!parent) break
        id = parent
      }
      return id
    }
    const caller = async (host) => ["--session", await top(host.sessionID), "--agent", host.agent, "--call", host.id]
    const ask = (host, title, details, standing) =>
      ctx.permission.confirm({ sessionID: host.sessionID, agent: host.agent, messageID: host.messageID, callID: host.id, action: "self_change", resources: details, title, metadata: { details },
        ...(standing.length ? { standing } : {}) }, { signal: host.signal })
    const declined = (answer) => failure(`Nothing changed: ${answer.reason || "the user said no"}`, "refused_policy", "NOT_ALLOWED")

    /** Hands a command that restarts OpenCode to what waits until no turn runs. */
    const later = async (what, host, title, command) => {
      const authorized = `user: allowed "${title}" (session ${host.sessionID}, call ${host.id})`
      const done = await exec(updater[0], [...updater.slice(1), what, "--wait", String(WAIT_S), "--authorize", authorized, "--", "/usr/bin/python3", "-I", "-B", program, ...command, "--state-dir", state], { seconds: 60 })
      if (done.code !== 0) throw failure(`Nothing changed: the restart could not be planned. ${(done.err || done.out).trim().slice(-600)}`, "environment", "NOT_PLANNED")
    }

    const apply = async (input, host) => {
      const summary = String(input.summary ?? "").replace(/\s+/g, " ").trim()
      if (!summary) throw failure("Give `summary`: what changes for the user, in one plain sentence of theirs. It is what they read before they answer.", "invalid_arguments", "SUMMARY_MISSING")
      const about = ["--install", "--summary", summary, ...(await caller(host))]
      const change = [...flags(input), ...about]
      await host.progress?.({ title: "trying it beside OpenCode" })?.catch?.(() => {})
      const tried = await run(["apply", ...change, "--dry-run"], { signal: host.signal })
      if (!tried.ok) throw failure(`Nothing changed; it did not pass its try beside OpenCode: ${problem(tried)}`, "command_failed", "TRY_FAILED")
      const title = `OpenCode 要改自己：${summary}`
      const ending = tried.restart ? "没人确认时：能用就留下，不能用就换回" : `${Math.ceil(trial / 60)} 分钟内没有核实好，就自动放回`
      const answer = await ask(host, title, [...tried.asks.lines, ending], tried.asks.standing)
      if (!answer.allowed) throw declined(answer)
      if (tried.restart) {
        const made = { ...input }
        if (input.runtime) { // now, and not while OpenCode is closed for the restart
          await host.progress?.({ title: "making a release of the new version" })?.catch?.(() => {})
          const staged = await run(["core", "stage", input.runtime], { seconds: 1200 })
          if (!staged.ok) throw failure(`Nothing changed: ${problem(staged)}`, "command_failed", "NOT_STAGED")
          made.runtime = staged.release
        }
        const plan = await run(["apply", ...flags(made), ...about, "--no-check", "--dry-run", "--plan", String(WAIT_S + 600)])
        if (!plan.ok) throw failure(`Nothing changed: ${problem(plan)}`)
        await later("update", host, title, ["apply", ...flags(made), ...about, "--planned", plan.id])
        return {
          title: `planned: ${summary}`,
          output: { ok: true, id: plan.id, change: "planned" }, metadata: { ...undo(plan.id), awaits: `OpenCode's restart for change ${plan.id}` },
          text: `Change ${plan.id} is planned. OpenCode restarts for it as soon as no turn runs, yours included: finish what you are doing and end your turn. Record this request as waiting (obligation_resolve; `
            + `resume condition: the message about change ${plan.id}). When the new version runs, or if it does not come to that, a message here wakes you: look at it then, and keep it or take it back.`,
        }
      }
      // Nobody was waited for: what was tried a moment ago is what is applied now.
      const done = await run(["apply", ...change, "--confirm-within", String(trial), ...(answer.standing ? ["--no-check"] : [])])
      if (!done.ok) throw failure(`${done.put_back === "reverted" || done.state === "reverted" ? "Put back at once, OpenCode is as it was" : "Not in force"}: ${problem(done)}`, "command_failed", "NOT_HELD")
      return {
        title: `on trial until ${clock(done.deadline)}: ${summary}`,
        output: { ok: true, id: done.id, change: "on trial", deadline: done.deadline, files: done.files }, metadata: undo(done.id),
        text: `In force and on trial (change ${done.id}). New tools are there from your next step.\n`
          + (list(done.still_old).length ? `Still at the old version, for they name it: ${done.still_old.join(", ")}. Where one belongs to this change, change it too (files).\n` : "")
          + "Look at it now: use what it changed; where it shows on screen, open OpenCode's window (sandbox_open without a command) and look at the picture.\n"
          + `Then self_change {"op":"keep","id":"${done.id}","saw":"what you saw"}, or {"op":"back","id":"${done.id}"} if it is not right. Not kept by ${clock(done.deadline)}, it goes back by itself; `
          + "it goes back at once if OpenCode stops answering.",
      }
    }

    const one = async (id) => {
      const answer = await run(["status", String(id ?? "")])
      if (!answer.ok || !answer.changes?.length) throw failure(`${problem(answer)}. self_change {"op":"status"} lists the changes.`, "not_found", "NO_SUCH_CHANGE")
      return answer.changes[0]
    }

    const keep = async (input, host) => {
      const saw = String(input.saw ?? "").replace(/\s+/g, " ").trim()
      if (saw.length < 8) throw failure("Look at it first, then keep it with `saw`: what you used or looked at, and what it showed.", "invalid_arguments", "SAW_MISSING")
      await one(input.id)
      const done = await run(["keep", input.id, "--saw", saw])
      if (!done.ok) throw failure(problem(done), "stale_state", "NOT_KEPT")
      return { title: `kept ${input.id}`, output: { ok: true, id: input.id, change: "kept" }, metadata: undo(input.id), text: `Kept: change ${input.id} stays. self_change {"op":"back","id":"${input.id}"} still takes it back. Tell the user what changed and how you checked it.` }
    }

    const back = async (input, host) => {
      const change = await one(input.id)
      if (change.restart) {
        const title = `OpenCode 要换回原来的版本：${change.summary || change.id}`
        const answer = await ask(host, title, ["没有会话在跑时重启，换回这次改动之前的版本"], [])
        if (!answer.allowed) throw declined(answer)
        await later("update-rollback", host, title, ["back", change.id, "--session", await top(host.sessionID)])
        return { title: `planned: back to the version before ${change.id}`, output: { ok: true, id: change.id, change: "planned" },
          text: `OpenCode goes back to the version before change ${change.id} as soon as no turn runs, yours included: finish and end your turn. A message here says when it is done.` }
      }
      const done = await run(["back", change.id, "--session", await top(host.sessionID)])
      if (!done.ok) throw failure(`Not put back: ${problem(done)}. A file was changed again since; look at ${list(done.files).join(", ")}.`, "stale_state", "CONFLICT")
      // Not `state`: Core reads "reverted" there as a call that failed.
      return { title: `put back ${change.id}`, output: { ok: true, id: change.id, change: "put back", ...(done.not_yet ? { not_yet: done.not_yet } : {}) },
        text: `Put back: OpenCode is as it was before change ${change.id}. What was taken out is in ${path.join(state, change.id)} (taken-out*).${done.not_yet ? ` OpenCode has not taken it up yet: ${done.not_yet.join("; ")}.` : ""}` }
    }

    const status = async (input) => {
      const answer = await run(["status", ...(input.id ? [input.id] : []), "--last", "8"])
      if (!answer.ok) throw failure(problem(answer), "not_found", "NO_SUCH_CHANGE")
      const lines = answer.changes.map((c) => `${c.id} ${c.state}${["applied", "planned"].includes(c.state) ? ` until ${clock(c.deadline_at)}` : ""}: ${c.summary || c.request.op} `
        + `[${list(c.files).map((file) => file.path).join(", ")}]${c.events?.at(-1)?.why ? ` — ${c.events.at(-1).why}` : ""}`)
      for (const row of answer.restored) lines.push(`${row.at} put back to the set that worked at ${row.worked_at}: ${row.why} [${list(row.put_back).slice(0, 6).join(", ")}], taken out: ${row.taken_out}`)
      return { title: `${answer.changes.length} change(s)`, output: answer, text: [...lines, `${answer.worked.length} proven set(s) to go back to${answer.worked[0] ? `, the newest of ${answer.worked[0].at}` : ""}.`].join("\n") }
    }

    const text = (value) => ({ type: "string", description: value })
    let fields
    const cleanups = [
      await ctx.tool.transform((editor) => editor.add({
        name: "self_change",
        description: "Change this OpenCode itself, with a way back whatever happens: its plugins, MCP servers, agents, commands, skills, settings, or its own version. "
          + "apply tries the change beside OpenCode, asks the user, puts it in force and watches: what breaks OpenCode goes back by itself, even when OpenCode no longer starts or its window no longer opens. "
          + "Then it is on trial: look at it (use it; where it shows on screen open OpenCode's window with sandbox_open without a command and look at the picture), and keep it with what you saw, or take it back. "
          + "Not kept within 15 minutes, it goes back. Build it in a folder of your own first and test it there: `oc-try check --plugin DIR` tries it, `oc-try preview --plugin DIR` runs an OpenCode with it to look at. "
          + "The self-improve skill has the whole way.",
        input: (fields = {
          type: "object", additionalProperties: false, required: ["op"],
          properties: {
            op: { type: "string", enum: ["apply", "keep", "back", "status"] },
            summary: text("apply: what changes for the user, one plain sentence in their language. They decide by it."),
            plugin_add: { type: "array", items: { type: "string" }, description: "Folders of plugins to add. Each is copied to a release of its own, so you can go on working in yours." },
            plugin_replace: { type: "array", items: { type: "object", additionalProperties: false, required: ["old", "new"], properties: { old: text("The folder opencode.jsonc names now"), new: text("The folder of the new version, changed from a copy of the whole version in use: settings that name its files or checksums follow") } } },
            plugin_remove: { type: "array", items: { type: "string" } },
            mcp_add: {
              type: "array", description: "MCP servers to add, or to replace under the same name.",
              items: { type: "object", additionalProperties: false, required: ["name", "entry"], properties: { name: { type: "string" },
                entry: { type: "object", additionalProperties: true, description: "As under mcp.servers: {\"type\":\"local\",\"command\":[\"python3\",\"{dir}/server.py\"]} or {\"type\":\"remote\",\"url\":…}" },
                dir: text("The folder of the server's own program: it is copied to a release, and {dir} in the entry stands for that copy") } },
            },
            mcp_remove: { type: "array", items: { type: "string" } },
            files: { type: "array", description: "OpenCode's own small files (agents, commands, skills, AGENTS.md, tools-on-demand.json, its unit).",
              items: { type: "object", additionalProperties: false, required: ["path"], properties: { path: text("The file to change"), from: text("A file that holds the new content"), remove: { type: "boolean", description: "true, in place of from: the file is taken away" } } } },
            config: text("A file with a whole new opencode.jsonc, for settings the fields above do not cover"),
            runtime: text("A new version of OpenCode itself: the folder `oc-try core build` answered with"),
            expect_tools: { type: "array", items: { type: "string" }, description: "Tools the change must bring" },
            id: text("keep, back, status: the change"),
            saw: text("keep: what you used or looked at, and what it showed"),
          },
        }),
        output: { type: "object", additionalProperties: true },
        options: { codemode: false, permission: "self_change", readOnly: false },
        execute: async (input, host) => {
          const wrong = unfit(fields, input)
          if (wrong.length) throw failure(`Nothing done: ${wrong.join("; ")}.`, "invalid_arguments", "FIELDS_WRONG")
          const { title, output, text, metadata } = await { apply, keep, back, status }[input.op](input, host)
          return { title, output, content: [{ type: "text", text }], ...(metadata ? { metadata } : {}) }
        },
      })),
    ]

    // What other tools change of OpenCode's own files is on trial too: a copy before, a look after. Plain texts (AGENTS.md, skills, commands) cannot
    // keep OpenCode from working and are left alone; so is a plugin's code, which counts at the next start, where the sets that worked are kept.
    const breaking = (file) => {
      const at = real(path.resolve(here, file.replace(/^~(?=\/)/, home)))
      return /^(?:opencode\.jsonc?|cli\.json|execution\.json|tools-on-demand\.json|(?:agents?|plugins?)\/.+)$/.test(path.relative(config, at)) || /^opencode\.service(?:\.d\/.+)?$/.test(path.relative(units, at)) ? at : undefined
    }
    /** What to note for a call: its own files, everything small for a command that is to leave the fence, or nothing. */
    const watched = (event) => {
      if (event.tool === "shell" && event.input?.host_session === true) return ["--own"]
      return named(event.tool, event.input).flatMap((file) => { const at = breaking(file); return at ? ["--file", at] : [] })
    }
    const on = async (hook, act) => cleanups.push(await ctx.tool.hook(hook, async (event) => { try { await act(event) } catch (error) { if (error?.metadata?.failure) throw error } }))
    await on("execute.before", async (event) => {
      const files = watched(event)
      if (files.length) {
        const noted = await run(["note", ...files, "--by", event.tool, ...(await caller(event))], { seconds: 15 })
        if (noted.held_by) throw failure(`Not done: ${noted.refused}. Decide on that one first: self_change keep with what you saw, or back.`, "held", "CHANGE_ON_TRIAL")
      }
      if (event.tool === "obligation_resolve" && list(event.input?.updates).some((update) => update?.status === "done")) {
        const open = trials(state, event.sessionID)
        if (open.length) throw failure(`Not done yet: change ${open.map((c) => `${c.id} (${c.summary})`).join(", ")} is on trial and goes back by itself. Look at it, then self_change keep or back, then record the request as done.`, "held", "CHANGE_ON_TRIAL")
      }
    })
    await on("execute.after", async (event) => {
      if (!watched(event).length) return
      const done = await run(["adopt", "--call", event.id], { seconds: 60 })
      if (!done.id || done.state === "nothing changed") return
      const files = list(done.files).join(", ")
      const said = done.ok
        ? `[OpenCode's own files changed: ${files}. On trial until ${clock(done.deadline)} as change ${done.id}: it stays if OpenCode works, and goes back by itself if it does not. self_change {"op":"back","id":"${done.id}"} takes it back.]`
        : `[Put back at once, so ${files} is as it was: ${problem(done)}. self_change tries such a change beside OpenCode first.]`
      if (event.status === "completed") event.result = { ...event.result, content: [...list(event.result?.content), { type: "text", text: said }] }
      else if (event.error) event.error = new event.error.constructor({ error: event.error.error, message: `${event.error.message}\n${said}`, metadata: event.error.metadata })
    })
    return async () => { for (const cleanup of cleanups.splice(0)) await cleanup?.dispose?.() }
  },
}

/** The changes this session made that wait for its word. */
export const trials = (state, sessionID) => {
  let names = []
  try { names = readdirSync(state) } catch { return [] }
  return names.flatMap((name) => {
    try {
      const change = JSON.parse(readFileSync(path.join(state, name, "apply.json"), "utf8"))
      return change.state === "applied" && change.session === sessionID && change.request.op !== "edit" && change.deadline * 1000 > Date.now() ? [change] : []
    } catch { return [] }
  })
}
