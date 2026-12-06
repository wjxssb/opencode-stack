// Discovery only. The official client reads/authenticates the registration;
// this module never reads credentials, starts services or copies registrations.
import { lstat } from "node:fs/promises"
import { homedir } from "node:os"
import { isAbsolute, join } from "node:path"

async function generation(file) {
  const value = await lstat(file, { bigint: true })
  if (!value.isFile() || (value.mode & 0o077n) !== 0n) throw new Error("private ordinary service registration required")
  return [value.dev,value.ino,value.size,value.mtimeNs,value.ctimeNs].map(String).join(":")
}

export function createHostDiscovery({ discoverService, hostInfo, ownerPID = process.pid,
  stateRoot = process.env.XDG_STATE_HOME ?? join(homedir(), ".local", "state"), snapshot = generation }) {
  return async function discover({ file } = {}) {
    if (!isAbsolute(stateRoot) || (file !== undefined && (typeof file !== "string" || !isAbsolute(file))))
      throw new Error("absolute managed registration path required")
    const files = file ? [file] : [join(stateRoot,"opencode","service.json"),join(stateRoot,"opencode","service-local.json")]
    const own = []
    for (const candidate of files) {
      try {
        const before = await snapshot(candidate)
        const endpoint = await discoverService({ file: candidate })
        if (!endpoint) continue
        const first = await hostInfo(endpoint, 2_000)
        if (first?.pid !== ownerPID) continue
        const again = await discoverService({ file: candidate })
        if (!again || JSON.stringify(again) !== JSON.stringify(endpoint) || await snapshot(candidate) !== before) continue
        const second = await hostInfo(again, 2_000)
        if (second?.pid !== ownerPID || second.version !== first.version ||
          JSON.stringify(second.build) !== JSON.stringify(first.build) || await snapshot(candidate) !== before) continue
        own.push(endpoint)
      } catch {
        // An absent, unhealthy, changing or wrong-PID registration grants no
        // control authority. Another known channel may be this exact host.
      }
    }
    if (!own.length) return undefined
    if (own.some(endpoint => JSON.stringify(endpoint) !== JSON.stringify(own[0])))
      throw new Error("ambiguous managed endpoints for this plugin process")
    return own[0]
  }
}
