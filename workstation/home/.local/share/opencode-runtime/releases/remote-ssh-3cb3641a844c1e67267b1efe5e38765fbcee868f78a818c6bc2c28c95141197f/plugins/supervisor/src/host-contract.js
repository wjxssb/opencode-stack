// Public service discovery boundary for the pinned custom 2.0.7 local channel.
import { discover as discoverService, headers } from "@opencode/client/service"
import { homedir } from "node:os"
import { join } from "node:path"
export { headers }
export function discover() {
  return discoverService({ file: join(process.env.XDG_STATE_HOME ?? join(homedir(), ".local", "state"), "opencode", "service-local.json") })
}

export async function hostInfo(endpoint, timeoutMs) {
  const response = await fetch(new URL("/api/info", endpoint.url), {
    headers: headers(endpoint), signal: AbortSignal.timeout(timeoutMs),
  })
  if (!response.ok) throw new Error(`public host info returned HTTP ${response.status}`)
  return response.json()
}
