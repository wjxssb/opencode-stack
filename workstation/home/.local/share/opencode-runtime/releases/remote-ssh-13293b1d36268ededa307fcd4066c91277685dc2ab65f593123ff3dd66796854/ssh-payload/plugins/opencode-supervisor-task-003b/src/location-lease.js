const registrySymbol = Symbol.for("opencode-supervisor.task-003b.location-registry.v1")
const activeLocations = globalThis[registrySymbol] ??= new Map()

export function acquireLocationLease(locationKey) {
  const previous = activeLocations.get(locationKey)
  if (previous?.closing && previous.inFlight === 0) activeLocations.delete(locationKey)
  // Native location invalidation can leave an idle generation alive while a
  // TUI subscription still holds its Scope. Retire its own tracker/timer before
  // transferring ownership; an operation that is still running remains owned.
  if (activeLocations.get(locationKey) === previous && previous &&
      !previous.closing && previous.inFlight === 0 && previous.retirement?.isIdle() === true)
    previous.retirement.retire()
  if (activeLocations.has(locationKey))
    throw new Error(`another Supervisor controller or in-flight owner is active for ${locationKey}`)
  const lease = { version: 1, locationKey, closing: false, inFlight: 0 }
  activeLocations.set(locationKey, lease)
  return lease
}

export function registerLocationRetirement(lease, retirement) {
  if (activeLocations.get(lease.locationKey) !== lease || lease.closing ||
      lease.retirement || typeof retirement?.isIdle !== "function" || typeof retirement?.retire !== "function")
    throw new Error("Supervisor retirement requires the current owning generation")
  lease.retirement = retirement
}

export function acquireRun(lease) {
  if (activeLocations.get(lease.locationKey) !== lease || lease.closing)
    throw new Error("Supervisor location lease is closing; refusing a new supervised shell call")
  lease.inFlight += 1
}

export function releaseRun(lease) {
  lease.inFlight = Math.max(0, lease.inFlight - 1)
  if (lease.closing && lease.inFlight === 0 && activeLocations.get(lease.locationKey) === lease)
    activeLocations.delete(lease.locationKey)
}

export function closeLocationLease(lease) {
  lease.closing = true
  if (lease.inFlight === 0 && activeLocations.get(lease.locationKey) === lease)
    activeLocations.delete(lease.locationKey)
}

export function runDurable(lease, run) {
  // A Promise-backed storage operation may outlive its interrupted Effect
  // waiter. Keep this plugin generation registered until the whole operation
  // settles so a reload cannot install another writer in the meantime.
  // Late callbacks from a retired, still-held Native Scope cannot write state.
  // Keep the Promise API even for rejection so a timer never throws uncaught.
  try { acquireRun(lease) } catch (error) { return Promise.reject(error) }
  const operation = Promise.resolve().then(run)
  void operation.then(
    () => releaseRun(lease),
    () => releaseRun(lease),
  )
  return operation
}
