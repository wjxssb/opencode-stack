// @bun
// src/hierarchy.ts
function hierarchy(actors) {
  const byID = new Map(actors.map((a) => [a.id, a]));
  const bySession = new Map(actors.filter((a) => a.runtimeRef?.sessionID).map((a) => [a.runtimeRef.sessionID, a.id]));
  const parentOf = (id) => {
    const a = byID.get(id);
    if (a?.parent)
      return a.parent;
    const parent = a?.runtimeRef?.parentID;
    return parent ? bySession.get(parent) ?? `oc:${parent}` : null;
  };
  const roots = new Map;
  const rootOf = (id) => {
    if (roots.has(id))
      return roots.get(id);
    const trail = [];
    const seen = new Map;
    let cursor = id;
    while (!roots.has(cursor) && !seen.has(cursor)) {
      seen.set(cursor, trail.length);
      trail.push(cursor);
      const parent = parentOf(cursor);
      if (!parent)
        break;
      cursor = parent;
    }
    const cycle = seen.has(cursor) && parentOf(cursor) ? trail.slice(seen.get(cursor)) : [];
    const root = roots.get(cursor) ?? (cycle.length ? [...cycle].sort()[0] : cursor);
    for (const member of trail)
      roots.set(member, root);
    return root;
  };
  const membersOf = (id) => {
    const root = rootOf(id);
    return new Set(actors.filter((a) => rootOf(a.id) === root).map((a) => a.id));
  };
  return { parentOf, rootOf, membersOf };
}

// src/driver-opencode/sidebar.ts
function createSidebarReader(query, publish) {
  let status = null;
  let generation = 0;
  let closed = false;
  let pending;
  return {
    invalidate() {
      generation++;
      if (!closed)
        publish({ status, sync: "loading" });
    },
    refresh() {
      if (closed)
        return Promise.resolve();
      if (pending?.generation === generation)
        return pending.promise;
      const current = generation;
      const promise = Promise.resolve().then(query).then((value) => {
        if (!value || typeof value !== "object" || !Array.isArray(value.actors))
          throw new Error("Invalid Kernel session snapshot");
        if (closed || current !== generation)
          return;
        status = value;
        publish({ status, sync: "ready" });
      }).catch(() => {
        if (!closed && current === generation)
          publish({ status, sync: "error" });
      }).finally(() => {
        if (pending?.promise === promise)
          pending = undefined;
      });
      pending = { generation: current, promise };
      return promise;
    },
    close() {
      closed = true;
      generation++;
    }
  };
}
var sessionOf = (a) => a.runtime === "opencode" ? a.runtimeRef?.sessionID : undefined;
var currentActorId = (actors, sessionID) => actors.find((a) => sessionID && sessionOf(a) === sessionID)?.id ?? (sessionID ? `oc:${sessionID}` : "");
var titleOf = (a) => (a.title || a.id).replace(/[\p{Cc}\u2028\u2029\u202a-\u202e\u2066-\u2069]/gu, " ");
var activityOf = (a) => a?.activityAt ?? a?.observedSince ?? 0;
var since = (a) => a.stopped && a.terminal ? a.terminal.at : a.health === "WAITING_TOOL" && a.executions?.length ? Math.min(...a.executions.map((wait) => wait.startedAt)) : a.health === "SUSPECTED_STALL" ? a.progressAt ?? a.observedSince : a.phase === "ACTIVE" && a.observed === "busy" ? a.observedSince ?? activityOf(a) : activityOf(a);
var age = (ms) => ms < 90000 ? `${Math.max(0, Math.round(ms / 1000))}s` : ms < 5400000 ? `${Math.round(ms / 60000)}m` : `${Math.round(ms / 3600000)}h`;
var stateOf = (a) => a.phase !== "ACTIVE" ? a.phase.toLowerCase() : a.stopped ? a.terminal?.outcome ?? "stopped" : a.health === "SUSPECTED_STALL" ? "stalled?" : a.health === "WAITING_TOOL" ? "tool wait" : a.health === "WAITING_EXTERNAL" ? "user wait" : a.observed === "busy" && (!a.waiting || a.waiting.delivery === "park") ? a.delegates?.length ? "subagent" : "busy" : a.waiting ? a.waiting.targets?.length && a.waiting.targets.every((t) => t.kind === "timer") ? "timer" : "waiting" : a.observed;
function rows(actors, root, self, expanded = new Set) {
  const graph = hierarchy(actors);
  const byID = new Map(actors.map((a) => [a.id, a]));
  const selected = new Set;
  let cursor = self;
  while (cursor && !selected.has(cursor)) {
    selected.add(cursor);
    cursor = graph.parentOf(cursor);
  }
  const kids = new Map;
  for (const a of actors) {
    if (a.id === root)
      continue;
    const parent = graph.parentOf(a.id) ?? root;
    kids.set(parent, [...kids.get(parent) ?? [], a]);
  }
  for (const children of kids.values())
    children.sort((a, b) => Number(selected.has(b.id)) - Number(selected.has(a.id)) || activityOf(b) - activityOf(a) || a.id.localeCompare(b.id));
  const result = [];
  const seen = new Set;
  const visit = (id, depth) => {
    if (seen.has(id))
      return;
    seen.add(id);
    const children = kids.get(id) ?? [];
    result.push({ id, actor: byID.get(id), current: id === self, depth, hasChildren: children.length > 0, expanded: expanded.has(id) });
    children.forEach((a) => visit(a.id, depth + 1));
  };
  visit(root, 0);
  return result;
}
function foldRows(rows, overrides = new Map) {
  const result = [];
  let hiddenBelow = null;
  for (const row of rows) {
    if (hiddenBelow !== null && row.depth > hiddenBelow)
      continue;
    hiddenBelow = null;
    const expanded = overrides.get(row.id) ?? row.expanded;
    result.push({ ...row, expanded });
    if (row.hasChildren && !expanded)
      hiddenBelow = row.depth;
  }
  return result;
}
function sidebarModel(status, sessionID, _now) {
  const actors = status?.actors ?? [];
  const graph = hierarchy(actors);
  const self = currentActorId(actors, sessionID);
  const joined = actors.some((a) => a.id === self);
  const root = joined ? graph.rootOf(self) : null;
  const members = joined ? graph.membersOf(self) : new Set;
  const current = actors.filter((a) => members.has(a.id));
  const byID = new Map(actors.map((a) => [a.id, a]));
  const expanded = new Set;
  let ancestor = joined ? graph.parentOf(self) : null;
  while (ancestor && !expanded.has(ancestor)) {
    expanded.add(ancestor);
    ancestor = graph.parentOf(ancestor);
  }
  const shown = root ? rows(current, root, self, expanded) : [];
  const allRoots = [...new Set(actors.map((a) => graph.rootOf(a.id)))];
  const otherRoots = allRoots.filter((id) => id !== root);
  const allRows = allRoots.sort((a, b) => a === root ? -1 : b === root ? 1 : activityOf(byID.get(b)) - activityOf(byID.get(a)) || a.localeCompare(b)).flatMap((id) => rows(actors.filter((a) => graph.rootOf(a.id) === id), id, self));
  return {
    actors,
    byID,
    graph,
    self,
    root,
    members,
    current,
    joined,
    shown,
    allRows,
    otherRoots,
    busy: current.filter((a) => a.phase === "ACTIVE" && a.observed === "busy").length,
    missingSupervisor: root !== null && !byID.has(root),
    ownershipCycle: root !== null && byID.has(root) && graph.parentOf(root) !== null
  };
}
var rowTitle = (row) => row.actor ? row.depth ? titleOf(row.actor).replace(/^\[worker\]\s*/u, "") || titleOf(row.actor) : titleOf(row.actor) : "Supervisor unavailable";
function sessionOptions(model, tree = true) {
  const included = new Set;
  for (const row of model.allRows) {
    if (!row.actor || !sessionOf(row.actor))
      continue;
    let id = row.id;
    while (id && !included.has(id)) {
      included.add(id);
      id = model.graph.parentOf(id);
    }
  }
  const options = model.allRows.filter((row) => included.has(row.id)).map((row) => ({
    value: row.id,
    title: rowTitle(row),
    parent: row.depth ? model.graph.parentOf(row.id) ?? undefined : undefined,
    selectable: !!row.actor && !!sessionOf(row.actor)
  }));
  if (tree)
    return options;
  const byID = new Map(options.map((option) => [option.value, option]));
  return options.filter((option) => option.selectable).map((option) => {
    const ancestors = [];
    const seen = new Set([option.value]);
    let parent = option.parent;
    while (parent && !seen.has(parent)) {
      seen.add(parent);
      const ancestor = byID.get(parent);
      ancestors.unshift(ancestor?.title ?? "Supervisor unavailable");
      parent = ancestor?.parent;
    }
    return {
      value: option.value,
      title: `${ancestors.length ? "\u21B3 " : ""}${option.title}`,
      description: ancestors.length ? `\xB7 ${ancestors.join(" \u203A ")}` : undefined
    };
  });
}
var segmenter = new Intl.Segmenter(undefined, { granularity: "grapheme" });
var wide = /[\u1100-\u115f\u2329\u232a\u2e80-\ua4cf\uac00-\ud7a3\uf900-\ufaff\ufe10-\ufe19\ufe30-\ufe6f\uff00-\uff60\uffe0-\uffe6\u{20000}-\u{3ffff}]/u;
var graphemes = (s) => [...segmenter.segment(s)].map((x) => x.segment);
var cellWidth = (s) => !s.replace(/[\p{Mark}\p{Cf}]/gu, "") ? 0 : wide.test(s) || /\p{Emoji_Presentation}|\ufe0f|\u20e3/u.test(s) ? 2 : 1;
var columns = (s) => graphemes(s).reduce((n, ch) => n + cellWidth(ch), 0);
var take = (parts, width) => {
  let used = 0;
  let out = "";
  for (const part of parts) {
    const n = cellWidth(part);
    if (used + n > width)
      break;
    used += n;
    out += part;
  }
  return out;
};
function fit(s, width) {
  width = Math.max(0, Math.floor(width));
  if (!width)
    return "";
  if (columns(s) <= width)
    return s;
  const parts = graphemes(s);
  const tail = graphemes(take([...parts].reverse(), Math.floor((width - 1) / 2))).reverse().join("");
  return `${take(parts, width - 1 - columns(tail))}\u2026${tail}`;
}
function fitTitle(s, width) {
  width = Math.max(0, Math.floor(width));
  if (!width)
    return "";
  if (columns(s) <= width)
    return s;
  const suffix = /\s+([\uFF08(][^()\uFF08\uFF09]{1,12}[)\uFF09])$/u.exec(s);
  if (suffix && columns(suffix[1]) <= Math.min(14, Math.floor(width / 2))) {
    const ending = ` ${suffix[1]}`;
    return `${take(graphemes(s.slice(0, suffix.index)), width - columns(ending) - 1)}\u2026${ending}`;
  }
  return `${take(graphemes(s), width - 1)}\u2026`;
}
function rowLayout(row, width, statusWidth) {
  const available = Math.max(1, Math.floor(width));
  const indent = Math.min(row.depth * 2, Math.max(0, available - statusWidth - 12));
  const suffix = Math.min(statusWidth, Math.max(0, available - indent - 10));
  const titleWidth = Math.max(1, available - indent - 2 - (suffix ? suffix + 1 : 0));
  return { indent, statusWidth: suffix, titleWidth };
}
export {
  activityOf,
  age,
  columns,
  createSidebarReader,
  currentActorId,
  fit,
  fitTitle,
  foldRows,
  rowLayout,
  rowTitle,
  sessionOf,
  sessionOptions,
  sidebarModel,
  since,
  stateOf,
  titleOf
};
