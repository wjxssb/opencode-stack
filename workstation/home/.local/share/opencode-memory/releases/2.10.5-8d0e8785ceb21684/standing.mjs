// How long what a conversation was told of Memory in its system prompt may stay there once Memory says something else.
//
// Core sends a conversation's system prompt on as it was first sent, so that the model's cached prefix holds, and states a changed
// section on the newest message, for as long as the section's `stands` is the same (Core: session/system-changes.ts). Before,
// every memory kept anywhere, and every midnight, had the model read each open conversation again: 21 times in three and a half
// days, 40 to 100 seconds each in the long ones (2026-12-22).
//
// What was added, corrected or replaced, or ran out, may be told as a change. What was taken back or removed, and what the agent
// may not be told any more, may not be sent again: `stands` is another value then, and Core writes the prompt anew.
import { randomUUID } from "node:crypto"
import { readerFor } from "./access.mjs"

const MOST = 500
// One for the process: Memory closes after an hour in which no conversation went on (server.mjs release), and they go on after it.
const TOLD = Symbol.for("opencode-memory.told")

/** `open`: the special sections open now; `removed`: Core's word for what was removed from it (removed.mjs). */
export function createStanding(store, { open, removed }) {
  const files = (globalThis[TOLD] ??= new Map())
  const told = files.get(store.db.filename) ?? new Map() // conversation → { value, word, key, project, blocks: project → { ids, names, sessions } }
  files.set(store.db.filename, told)
  // a memory can come under a private thread, or a summary be forgotten, after it was told
  const may = (blocks) =>
    [...blocks].every(([project, said]) => readerFor(store, { agent: "engineering", mode: "profile", project, allowSpecial: open() }).tells(said))
  /**
   * The value for `block` (engine.mjs `profile`), told now to `conversation` about `project`: another one with every memory taken
   * back (`block.taken`), everything removed in Core and every special section opened or closed; once the conversation is about
   * another project than before (what is known of one is not told in a conversation about another: recall.mjs); and once anything
   * told before may not be told now, which is asked when what the block is made from has moved (`block.key`).
   */
  return (conversation, project, block) => {
    const held = (() => {
      try {
        const word = JSON.stringify([block.taken, open(), removed()]), was = told.get(conversation)
        if (was?.word === word && [null, project].includes(was.project) && (was.key === block.key || may(was.blocks)))
          return Object.assign(was, { key: block.key, project })
        return { value: randomUUID(), word, key: block.key, project, blocks: new Map() }
      } catch {
        // whether anything was taken back cannot be told: nothing told before stays
        return { value: randomUUID(), word: null, key: null, project, blocks: new Map() }
      }
    })()
    const said = held.blocks.get(project) ?? { ids: new Set(), names: new Set(), sessions: new Set() }
    for (const kind of Object.keys(said)) for (const x of block[kind] ?? []) said[kind].add(x)
    held.blocks.set(project, said)
    told.delete(conversation)
    told.set(conversation, held)
    if (told.size > MOST) told.delete(told.keys().next().value)
    return `opencode-memory.profile:${held.value}`
  }
}
