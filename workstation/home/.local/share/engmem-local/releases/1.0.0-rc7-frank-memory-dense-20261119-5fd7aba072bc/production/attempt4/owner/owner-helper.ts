/** One bounded read request on stdin. No ACP runtime, lock, commit, or DB layer. */
import { open, realpath } from "node:fs/promises"
import { createHash } from "node:crypto"
import path from "node:path"
import { AcpPersistence } from "./core/packages/core/src/session/acp/persistence"
import { AcpProjection } from "./core/packages/core/src/session/acp/projection"

const request = JSON.parse(await Bun.stdin.text())
const maximum = Math.min(Math.max(Number(request.maximum) || 33554432, 1), 67108864)
async function bounded(file: string) {
  if (await realpath(file) !== path.resolve(file)) throw new Error("source_symlink")
  const handle = await open(file, "r")
  try {
    const before = await handle.stat()
    if (!before.isFile() || before.size > maximum) throw new Error("file_budget")
    const raw = await handle.readFile()
    const after = await handle.stat()
    if (raw.length > maximum || before.size !== after.size || before.mtimeMs !== after.mtimeMs)
      throw new Error("file_changed")
    return raw
  } finally { await handle.close() }
}

try {
  if (Array.isArray(request.history)) {
    const latest = new Map<string, typeof request.history[number]>()
    let sources = 0
    for (const capture of request.history) {
      const manifest = capture.manifest
      if (!manifest || !["main", "review", "subagent"].includes(capture.binding?.scope) ||
        AcpProjection.identity(capture.binding) !== capture.identity || manifest.identity !== capture.identity ||
        manifest.schema !== AcpProjection.SCHEMA || manifest.kernel !== AcpProjection.KERNEL ||
        !Number.isSafeInteger(manifest.revision) || manifest.revision !== capture.revision ||
        AcpProjection.digest(manifest) !== capture.state_hash || !Array.isArray(capture.originals)) throw new Error("capture_manifest")
      const ids = new Set<string>()
      for (const item of capture.originals) {
        const source = manifest.sources[item.source_id]
        if (!source || ids.has(item.source_id) || AcpProjection.stable(source) !== AcpProjection.stable(item.source) ||
          typeof item.raw_json !== "string" || Buffer.byteLength(item.raw_json) > maximum ||
          createHash("sha256").update(item.raw_json).digest("hex") !== item.raw_sha256) throw new Error("capture_source")
        const value = JSON.parse(item.raw_json)
        if (!Array.isArray(value) || !AcpProjection.sameRevision(source.revision, value)) throw new Error("capture_original_revision")
        ids.add(item.source_id); sources++
      }
      if (ids.size !== Object.keys(manifest.sources).length) throw new Error("capture_sources_incomplete")
      latest.set(capture.identity, capture)
    }
    for (const capture of latest.values()) {
      const file = path.join(request.root, capture.binding.scope, capture.identity, "state.json")
      // Missing initial manifests have no committed sources. Symlinks and corrupt
      // existing manifests are never interpreted as an empty initial state.
      try { if (await realpath(file) !== path.resolve(file)) throw new Error("state_symlink") }
      catch (error) { if (!(error && typeof error === "object" && "code" in error && error.code === "ENOENT")) throw error }
      const current = (await AcpPersistence.readIdentity(request.root, capture.binding.scope, capture.identity, maximum)) ?? AcpProjection.initial(capture.binding)
      if (AcpProjection.digest(current) !== capture.state_hash) throw new Error("current_manifest_unjournaled")
      for (const source of Object.values(current.sources)) {
        const raw = await bounded(path.join(request.root, capture.binding.scope, capture.identity, "sources", `${source.revision}.json`))
        const value = JSON.parse(raw.toString("utf8"))
        if (!Array.isArray(value) || !AcpProjection.sameRevision(source.revision, value)) throw new Error("current_original_corrupt")
      }
    }
    process.stdout.write(JSON.stringify({ status: "verified", captures: request.history.length, sources, identities: latest.size }))
  } else {
  const statePath = path.join(request.root, request.scope, request.identity, "state.json")
  if (await realpath(statePath) !== path.resolve(statePath)) throw new Error("state_symlink")
  const state = await AcpPersistence.readIdentity(request.root, request.scope, request.identity, maximum)
  if (!state) throw new Error("state_missing")
  if (!request.source_id) {
    process.stdout.write(JSON.stringify({ status: "verified", kind: "acp_manifest", identity: state.identity,
      revision: state.revision, state_hash: AcpProjection.digest(state), sources: state.sources,
      boundaries: state.boundaries, operations: state.operations, blocks: state.compression.blocks,
      independent_evidence: false, privacy_admission_required: true }))
  } else {
    const source = state.sources[request.source_id]
    if (!source || !/^[a-f0-9]{64}$/.test(source.revision)) throw new Error("source_missing")
    const raw = await bounded(path.join(request.root, request.scope, request.identity, "sources", `${source.revision}.json`))
    const value = JSON.parse(raw.toString("utf8"))
    if (!Array.isArray(value) || !AcpProjection.sameRevision(source.revision, value)) throw new Error("source_corrupt")
    process.stdout.write(JSON.stringify({ status: "verified", kind: "acp_original", identity: state.identity,
      state_revision: state.revision, state_hash: AcpProjection.digest(state), source,
      raw_sha256: createHash("sha256").update(raw).digest("hex"), bytes: raw.length, originals: value,
      scope_binding: source.boundary ?? state.boundaries[source.id] ?? null,
      independent_evidence: false, privacy_admission_required: true }))
  }
  }
} catch (error) {
  // Never send content, local paths, or credentials through diagnostic errors.
  process.stdout.write(JSON.stringify({ status: "unavailable", error_class: error instanceof Error ? error.name : "Error" }))
  process.exitCode = 1
}
