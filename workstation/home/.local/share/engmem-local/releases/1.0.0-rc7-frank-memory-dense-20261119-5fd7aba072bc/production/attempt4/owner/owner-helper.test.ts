import { expect, test } from "bun:test"
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises"
import path from "node:path"
import { AcpProjection } from "./core/packages/core/src/session/acp/projection"

test("official ACP helper verifies normalized revisions and refuses corruption", async () => {
  const root = await mkdtemp(path.join(import.meta.dir, "fixture-acp-"))
  try {
    const binding = { scope: "main" as const, workspace: "/candidate", logicalSessionID: "ses_a",
      hostSessionID: "ses_a", generation: 1, model: "mock" }
    const state = AcpProjection.initial(binding)
    const original = [{ role: "user" as const, content: [{ type: "text" as const, text: "immutable source" }] }]
    const revision = AcpProjection.revision(original)
    state.sources.source_a = { id: "source_a", messageID: "msg_a", kind: "message", revision, model: "mock", boundary: binding }
    const directory = path.join(root, binding.scope, state.identity)
    await mkdir(path.join(directory, "sources"), { recursive: true })
    await writeFile(path.join(directory, "sources", revision + ".json"), JSON.stringify(original))
    await writeFile(path.join(directory, "state.json"), AcpProjection.stable({ hash: AcpProjection.digest(state), state }))
    const call = async () => {
      const child = Bun.spawn([process.execPath, path.join(import.meta.dir, "build/owner-helper.js")],
        { stdin: "pipe", stdout: "pipe", stderr: "pipe" })
      child.stdin.write(JSON.stringify({ root, scope: binding.scope, identity: state.identity, source_id: "source_a", maximum: 100000 }))
      child.stdin.end()
      const response = JSON.parse(await new Response(child.stdout).text())
      return { exit: await child.exited, response }
    }
    const good = await call()
    expect(good.exit).toBe(0)
    expect(good.response.status).toBe("verified")
    expect(good.response.originals).toEqual(original)
    expect(good.response.scope_binding).toEqual(binding)
    await writeFile(path.join(directory, "sources", revision + ".json"), JSON.stringify([{ role: "user", content: [{ type: "text", text: "changed" }] }]))
    const corrupt = await call()
    expect(corrupt.exit).toBe(1)
    expect(corrupt.response.status).toBe("unavailable")
  } finally { await rm(root, { recursive: true, force: true }) }
})
