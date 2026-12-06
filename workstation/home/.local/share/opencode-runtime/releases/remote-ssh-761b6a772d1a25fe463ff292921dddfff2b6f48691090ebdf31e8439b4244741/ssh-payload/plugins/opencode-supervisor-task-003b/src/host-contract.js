// Public service discovery boundary for the pinned client and actual host PID.
import { discover as discoverService, headers } from "@opencode/client/service"
import { createHostDiscovery } from "./host-discovery.js"
export { headers }
export const discover = createHostDiscovery({ discoverService, hostInfo })

export async function hostInfo(endpoint, timeoutMs) {
  const response = await fetch(new URL("/api/info", endpoint.url), {
    headers: headers(endpoint), signal: AbortSignal.timeout(timeoutMs),
  })
  if (!response.ok) throw new Error(`public host info returned HTTP ${response.status}`)
  return response.json()
}
