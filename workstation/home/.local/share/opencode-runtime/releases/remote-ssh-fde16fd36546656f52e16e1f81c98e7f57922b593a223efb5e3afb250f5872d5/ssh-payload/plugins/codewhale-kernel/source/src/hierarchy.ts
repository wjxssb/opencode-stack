/** Explicit ownership only: a shared directory, role or workflow is not a parent. */
export interface HierarchyActor {
  id: string
  parent?: string | null
  runtimeRef?: { sessionID?: string; parentID?: string | null }
}

export function hierarchy(actors: readonly HierarchyActor[]) {
  const byID = new Map(actors.map((a) => [a.id, a]))
  const bySession = new Map(actors.filter((a) => a.runtimeRef?.sessionID).map((a) => [a.runtimeRef!.sessionID!, a.id]))
  const parentOf = (id: string): string | null => {
    const a = byID.get(id)
    if (a?.parent) return a.parent
    const parent = a?.runtimeRef?.parentID
    return parent ? bySession.get(parent) ?? `oc:${parent}` : null
  }
  const roots = new Map<string, string>()
  const rootOf = (id: string): string => {
    if (roots.has(id)) return roots.get(id)!
    const trail: string[] = []
    const seen = new Map<string, number>()
    let cursor = id
    while (!roots.has(cursor) && !seen.has(cursor)) {
      seen.set(cursor, trail.length)
      trail.push(cursor)
      const parent = parentOf(cursor)
      if (!parent) break
      cursor = parent
    }
    // Corrupt cycles have one deterministic display root and never hang a query.
    const cycle = seen.has(cursor) && parentOf(cursor) ? trail.slice(seen.get(cursor)!) : []
    const root = roots.get(cursor) ?? (cycle.length ? [...cycle].sort()[0]! : cursor)
    for (const member of trail) roots.set(member, root)
    return root
  }
  const membersOf = (id: string) => {
    const root = rootOf(id)
    return new Set(actors.filter((a) => rootOf(a.id) === root).map((a) => a.id))
  }
  return { parentOf, rootOf, membersOf }
}
