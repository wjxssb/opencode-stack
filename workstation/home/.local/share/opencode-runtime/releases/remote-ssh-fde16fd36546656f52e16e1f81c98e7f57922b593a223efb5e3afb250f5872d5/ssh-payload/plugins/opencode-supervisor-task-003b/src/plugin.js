import { createNativeShellSupervisor } from "./native-shell-supervisor.js"

export function createSupervisorPlugin(options = {}) {
  return createNativeShellSupervisor(options)
}

export default createSupervisorPlugin()
