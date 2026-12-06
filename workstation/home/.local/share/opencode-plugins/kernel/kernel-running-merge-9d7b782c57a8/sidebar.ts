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

// src/activity.ts
var epoch = (value) => {
  const n = Number(value);
  return Number.isFinite(n) && n > 0 ? n : 0;
};
var hostActivity = (a) => Math.max(epoch(a.runtimeRef?.executionStartedAt), epoch(a.runtimeRef?.executionIdleAt), epoch(a.runtimeRef?.sessionUpdatedAt));
function lastActivity(a) {
  if (!a)
    return 0;
  const host = hostActivity(a);
  if (a.observed === "busy")
    return Math.max(host, a.observedSince ?? 0);
  return host || (a.activityAt ?? a.observedSince ?? 0);
}
function stoppedAt(a, terminal) {
  const idle = epoch(a.runtimeRef?.executionIdleAt);
  return idle && idle <= terminal.at ? idle : terminal.at;
}

// src/core/health.ts
function backgroundDelegations(value) {
  if (!value)
    return [];
  try {
    const parsed = JSON.parse(value);
    return Array.isArray(parsed) ? parsed.filter((d) => typeof d?.session === "string" && typeof d.startedAt === "number") : [];
  } catch {
    return [];
  }
}
var awaitsBackground = (a) => {
  const shells = a.runtimeRef?.backgroundShells;
  return !!shells && shells !== "[]" || backgroundDelegations(a.runtimeRef?.backgroundDelegations).some((d) => d.stalledSince === undefined);
};
function turnState(a) {
  if (a.delegates?.length)
    return "subagent";
  const calls = a.executions ?? [];
  if (calls.length)
    return `tool ${longestCall(calls).name}${calls.length > 1 ? ` +${calls.length - 1}` : ""}`;
  switch (a.turn?.kind) {
    case "queued":
      return `queued${a.turn.position ? ` ${a.turn.position}${a.turn.total ? `/${a.turn.total}` : ""}` : ""}`;
    case "prefilling":
      return "prefilling";
    case "request":
      return "model wait";
    case "compacting":
      return "compacting";
    case "retrying":
      return "retrying";
    default:
      return "busy";
  }
}
var longestCall = (calls) => calls.reduce((a, b) => b.startedAt < a.startedAt ? b : a);
function turnStateSince(a) {
  if (a.delegates?.length)
    return;
  if (a.executions?.length)
    return longestCall(a.executions).startedAt;
  return a.turn && a.turn.kind !== "streaming" ? a.turn.since : undefined;
}

// src/driver-opencode/wait-status.ts
var WAIT_IDLE_GRACE_MS = 30000;
function waitDependencies(snapshot, actor, now, idleGraceMs = WAIT_IDLE_GRACE_MS) {
  const waiter = snapshot?.actors.find((a) => a.id === actor);
  if (!snapshot || !waiter || waiter.phase !== "ACTIVE" || waiter.stopped)
    return [];
  const background = backgroundDelegations(waiter.runtimeRef?.backgroundDelegations).flatMap((d) => d.stalledSince || waiter.observed === "idle" ? [{
    wait: `background:${d.session}`,
    key: `background:${d.session}:${d.startedAt}:${d.stalledSince ?? "running"}`,
    label: d.title || d.session,
    state: d.stalledSince ? "no progress" : "running",
    problem: d.stalledSince ? "no progress" : null,
    actor: undefined,
    title: d.title || d.session,
    since: d.startedAt,
    task: undefined,
    background: d.session
  }] : []);
  const wait = waiter.waiting;
  if (!wait)
    return background;
  const facts = snapshot.waits?.find((w) => w.id === wait.wait)?.facts;
  return [...(wait.targets ?? []).flatMap((target, index) => {
    if (target.kind === "timer" || facts?.[index]?.state === "satisfied")
      return [];
    const task = target.kind === "task" ? snapshot.tasks?.find((t) => t.id === target.id) : undefined;
    const holder = task?.status === "RUNNING" ? task.owner : task?.assignee;
    const responsible = holder ? [holder] : facts?.[index]?.responsible ?? (target.actor ? [target.actor] : target.from ? [target.from] : []);
    const actors = responsible.flatMap((id) => snapshot.actors.filter((a) => a.id === id));
    const unavailable = actors.find((a) => a.phase !== "ACTIVE" || a.stopped || a.health === "SUSPECTED_STALL");
    const idle = actors.find((a) => a.phase === "ACTIVE" && !a.stopped && a.observed === "idle" && a.health !== "WAITING_EXTERNAL" && a.health !== "WAITING_TOOL" && !a.waiting?.targets?.some((t) => t.kind !== "timer") && !awaitsBackground(a) && now - a.observedSince >= idleGraceMs);
    const problem = unavailable ? unavailable.stopped ? "stopped" : unavailable.phase !== "ACTIVE" ? "disconnected" : "stalled" : task && ["FAILED", "ORPHANED"].includes(task.status) ? task.status.toLowerCase() : task?.status === "READY" && !holder ? "unassigned" : idle ? task?.status === "READY" ? "unclaimed" : "idle" : null;
    const owner = unavailable ?? idle ?? actors[0];
    const label = target.id ?? target.message ?? target.kind;
    const state = problem ?? (task?.status === "READY" ? "unclaimed" : task?.status.toLowerCase() ?? "pending");
    return [{
      wait: wait.wait,
      key: `${index}:${label}:${responsible.join(",")}:${task?.epoch ?? 0}:${problem}`,
      label,
      state,
      problem,
      actor: owner?.id,
      title: owner?.title || owner?.id,
      since: owner?.observedSince,
      task: task?.id,
      background: undefined
    }];
  }), ...background];
}
// src/driver-opencode/live-view.ts
var SHELL_ACTIVE_MS = 8000;
var AGENT_ACTIVE_MS = 25000;
var QUIET_SAY_MS = 30000;
var FINISHED_SHOW_MS = 3 * 60000;
var READING_STALE_MS = 1e4;
var MINUTE = 60000;
var HOUR = 60 * MINUTE;
var duration = (ms) => {
  const s = Math.max(0, Math.floor(ms / 1000));
  if (s < 60)
    return `${s}s`;
  if (ms < HOUR)
    return `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, "0")}s`;
  if (ms < 48 * HOUR)
    return `${Math.floor(ms / HOUR)}h ${String(Math.floor(ms % HOUR / MINUTE)).padStart(2, "0")}m`;
  return `${Math.floor(ms / (24 * HOUR))}d ${Math.floor(ms % (24 * HOUR) / HOUR)}h`;
};
var span = (ms) => {
  const s = Math.max(0, Math.floor(ms / 1000));
  if (s < 90)
    return `${s}s`;
  if (ms < 90 * MINUTE)
    return `${Math.round(ms / MINUTE)}m`;
  if (ms < 48 * HOUR)
    return `${Math.floor(ms / HOUR)}h ${String(Math.floor(ms % HOUR / MINUTE)).padStart(2, "0")}m`;
  return `${Math.floor(ms / (24 * HOUR))}d`;
};
var rate = (bytes) => bytes >= 1 << 20 ? `${(bytes / (1 << 20)).toFixed(1)} MB/s` : bytes >= 1 << 10 ? `${Math.round(bytes / (1 << 10))} KB/s` : `${bytes} B/s`;
var WRAPPERS = new Set(["nohup", "exec", "env", "time", "nice", "ionice", "stdbuf", "setsid", "command", "sudo"]);
var KEYWORD = /^(?:for|while|until|if|elif|else|fi|done|case|esac|select|function)\b|^[{}()]$/;
var FILLER = /^(?:cd|echo|printf|sleep|set|export|source|\.|true|false|:|wait|read|trap|ulimit|umask|mkdir|rm|exit|return|shopt|unset)(?:\s|$)/;
var ASSIGNS = /^(?:[A-Za-z_][A-Za-z0-9_]*=(?:"[^"]*"|'[^']*'|\$\{[^}]*\}\S*|\$\([^)]*\)\S*|\S*)\s*)+$/;
var BANNER = /^(?:echo|printf)\s+(?:-[a-zA-Z]+\s+)*(['"]?)\s*(?:={2,}|-{2,}|#{2,}|\*{2,})\s*(.+?)\s*(?:={2,}|-{2,}|#{2,}|\*{2,})?\s*(?:\\n)?\1\s*$/;
function scriptLines(command) {
  const out = [];
  let until;
  for (const raw of command.split(`
`)) {
    const line = raw.trim();
    if (until !== undefined) {
      if ((until.tabs ? raw.replace(/^\t+/, "") : raw).trimEnd() === until.word)
        until = undefined;
      continue;
    }
    if (!line || line.startsWith("#"))
      continue;
    out.push(line);
    const here = /<<(-?)\s*(['"]?)([A-Za-z_][A-Za-z0-9_]*)\2/.exec(line);
    if (here)
      until = { word: here[3], tabs: here[1] === "-" };
  }
  return out;
}
function shellLabel(command) {
  const lines = scriptLines(command);
  if (lines.length > 3) {
    const banner = lines.map((line) => BANNER.exec(line)?.[2]?.trim()).find(Boolean);
    if (banner)
      return banner;
  }
  const steps = lines.join("; ").split(/\s*(?:&&|\|\||;|\|)\s*/).map((step) => step.replace(/^(?:do|then|else)\s+/, "").trim()).filter((step) => step && !KEYWORD.test(step));
  const working = (s) => !FILLER.test(s) && !ASSIGNS.test(s) && !/<<-?\s*['"]?[A-Za-z_]/.test(s) && !/^chmod\s/.test(s);
  const step = steps.find(working) ?? steps.find((s) => !/^cd(\s|$)/.test(s) && !ASSIGNS.test(s)) ?? lines[0] ?? command.trim();
  const words = step.split(/\s+/).map((w) => w.replace(/^(['"])(.+)\1$/, "$2"));
  let i = 0;
  while (i < words.length) {
    const w = words[i];
    if (/^[A-Za-z_][A-Za-z0-9_]*=/.test(w) || WRAPPERS.has(w))
      i++;
    else if (w === "timeout")
      i += 2;
    else
      break;
  }
  const rest = words.slice(i);
  if (!rest.length)
    return step;
  const short = (w) => /^\.{0,2}\/[^/]+\/./.test(w) ? w.replace(/\/+$/, "").split("/").pop() || w : w;
  return [short(rest[0]), ...rest.slice(1).map((w) => w.startsWith("-") ? w : short(w))].join(" ");
}
var ANSI = /\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])/g;
function screenText(text) {
  return text.replace(ANSI, "").split(`
`).map((line) => line.split("\r").filter(Boolean).pop() ?? "").join(`
`);
}
var NOISE = /^\[[\w.-]+\]\s+(?:WARNING|WARN)\b|^\S*(?:Deprecation|Future|User|Runtime)Warning\b|^\s*warnings\.warn\(/;
function outputLine(text) {
  const lines = screenText(text).split(`
`).map((l) => l.replace(/[\x00-\x08\x0b-\x1f\x7f]/g, "").trim()).filter(Boolean);
  for (let i = lines.length - 1;i >= Math.max(0, lines.length - 8); i--)
    if (!NOISE.test(lines[i]))
      return lines[i];
  return lines.at(-1) ?? "";
}
function compactLine(line) {
  let out = line;
  for (let i = 0;i < 3; i++) {
    const next = out.replace(/^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?\s*/, "").replace(/^\[(?!(?:ERROR|WARN|WARNING|FATAL|CRITICAL)\])[A-Za-z][\w.:-]{0,39}\]:?\s+/, "").replace(/^(?:INFO|DEBUG|TRACE)\b[:\s-]+/, "");
    if (next === out)
      break;
    out = next;
  }
  return out || line;
}
function shellItem(shell, reading, tail, now, watchedSince = now) {
  const base = { key: `shell:${shell.id}`, kind: "shell", title: shell.tool ?? shellLabel(shell.command), startedAt: shell.started, shellID: shell.id };
  const result = tail?.line && !shell.tool ? [{ text: compactLine(tail.line), tone: "muted" }] : [];
  const output = result.length ? result : tail && tail.size === 0 && !shell.tool ? [{ text: "no output yet", tone: "muted" }] : [];
  if (shell.status && shell.status !== "running") {
    const endedAt = shell.completed ?? now;
    if (shell.status === "killed" || shell.signal)
      return { ...base, endedAt, state: "stopped", detail: [{ text: shell.signal ?? "stopped", tone: "warning" }, ...result] };
    if (shell.status === "timeout")
      return { ...base, endedAt, state: "failed", detail: [{ text: "timed out", tone: "error" }, ...result] };
    if (shell.exit === 0)
      return { ...base, endedAt, state: "done", detail: result };
    if (shell.exit === undefined)
      return { ...base, endedAt, state: "ended", detail: [{ text: "ended", tone: "muted" }, ...result] };
    return { ...base, endedAt, state: "failed", detail: [{ text: `exit ${shell.exit}`, tone: "error" }, ...result] };
  }
  if (reading && now - reading.sampledAt > READING_STALE_MS)
    return { ...base, state: "running", detail: [{ text: "activity unavailable", tone: "muted" }, ...output] };
  if (!reading || reading.state === "unverified")
    return { ...base, state: "running", detail: output };
  if (reading.state === "gone")
    return { ...base, state: "running", detail: [{ text: "exiting", tone: "muted" }, ...output] };
  if (reading.cpu === undefined)
    return { ...base, state: reading.activeAt ? "active" : "running", detail: output };
  const quietFor = now - (reading.activeAt ?? watchedSince);
  if (quietFor < SHELL_ACTIVE_MS) {
    const work = reading.cpu >= 1 ? `cpu ${reading.cpu}%` : reading.io ? `io ${rate(reading.io)}` : "";
    return { ...base, state: "active", detail: [...work ? [{ text: work, tone: "muted" }] : [], ...output] };
  }
  const stale = quietFor >= QUIET_SAY_MS;
  return { ...base, state: "quiet", stale, detail: [...stale ? [{ text: `quiet ${span(quietFor)}`, tone: "warning" }] : [], ...output] };
}
var PHASE = { model: "waiting for model", queued: "queued", reading: "reading context", thinking: "thinking", writing: "writing", compacting: "compacting context" };
function agentItem(agent, title, now) {
  const base = { key: `agent:${agent.session}`, kind: agent.kind, title: title || agent.kind, startedAt: agent.startedAt, session: agent.session };
  const role = agent.kind === "subagent" ? agent.agent && agent.agent !== "general" ? agent.agent : "subagent" : agent.kind;
  const tools = agent.tools ? [{ text: `${agent.tools} tool${agent.tools === 1 ? "" : "s"}`, tone: "muted" }] : [];
  const lead = { text: role, tone: "muted" };
  if (agent.terminal) {
    const { outcome, endedAt } = agent.terminal;
    const state = outcome === "succeeded" ? "done" : outcome === "failed" ? "failed" : outcome === "interrupted" ? "stopped" : "ended";
    const ending = outcome === "failed" ? [{ text: "failed", tone: "error" }] : outcome === "interrupted" ? [{ text: "stopped", tone: "warning" }] : outcome === "unknown" ? [{ text: "ended", tone: "muted" }] : [];
    return { ...base, state, endedAt, detail: [lead, ...ending] };
  }
  if (agent.sampledAt !== undefined && now - agent.sampledAt > READING_STALE_MS)
    return { ...base, state: "running", detail: [lead, { text: "activity unavailable", tone: "muted" }] };
  if (agent.phase === "unknown")
    return {
      ...base,
      state: agent.stalledSince !== undefined ? "quiet" : "running",
      stale: agent.stalledSince !== undefined,
      detail: [lead, ...agent.stalledSince !== undefined ? [{ text: `no progress ${span(now - agent.stalledSince)}`, tone: "warning" }] : []]
    };
  if (agent.phase === "asking")
    return { ...base, state: "quiet", stale: true, detail: [lead, { text: "asks you", tone: "warning" }, ...tools] };
  const quietFor = now - (agent.activeAt ?? agent.startedAt);
  const place = agent.queue?.position ? ` ${agent.queue.position}${agent.queue.total ? `/${agent.queue.total}` : ""}` : "";
  const doing = agent.tool ? `${agent.tool.name}${agent.tool.detail ? ` ${agent.tool.detail}` : ""}` : `${PHASE[agent.phase] ?? agent.phase}${agent.phase === "queued" ? place : ""}`;
  if (agent.stalledSince !== undefined)
    return { ...base, state: "quiet", stale: true, detail: [lead, { text: `no progress ${span(quietFor)}`, tone: "warning" }, { text: doing, tone: "muted" }, ...tools] };
  if (quietFor < AGENT_ACTIVE_MS)
    return { ...base, state: "active", detail: [lead, { text: doing, tone: "muted" }, ...tools] };
  if (!agent.tool && (agent.phase === "model" || agent.phase === "queued" || agent.phase === "reading" || agent.phase === "compacting"))
    return { ...base, state: "active", detail: [lead, { text: `${doing} ${span(quietFor)}`, tone: "muted" }, ...tools] };
  if (agent.tool && (agent.tool.name === "subagent" || agent.tool.name === "review" || agent.tool.deadline !== undefined && now < agent.tool.deadline))
    return { ...base, state: "running", detail: [lead, { text: `${agent.tool.name} ${span(now - agent.tool.startedAt)}${agent.tool.detail ? ` ${agent.tool.detail}` : ""}`, tone: "muted" }, ...tools] };
  const stale = quietFor >= QUIET_SAY_MS;
  return { ...base, state: "quiet", stale, detail: [lead, ...stale ? [{ text: `quiet ${span(quietFor)}`, tone: "warning" }] : [], { text: doing, tone: "muted" }, ...tools] };
}
function finishedAgent(item, endedAt) {
  const lead = item.detail[0];
  return { ...item, state: "ended", stale: false, endedAt, detail: [...lead ? [lead] : [], { text: "ended", tone: "muted" }] };
}
var statusMark = (item) => item.state === "done" ? "\u2713" : item.state === "failed" ? "\u2717" : item.state === "stopped" ? "\u25AA" : "\u2022";
var statusTone = (item) => item.state === "active" || item.state === "running" ? "info" : item.state === "failed" ? "error" : item.state === "stopped" || item.stale ? "warning" : "muted";
function workSummary(items) {
  const count = (state) => items.filter((item) => item.endedAt !== undefined && item.state === state).length;
  const running = items.filter((item) => item.endedAt === undefined).length;
  return [
    [running, "running", "muted"],
    [count("failed"), "failed", "error"],
    [count("stopped"), "stopped", "warning"],
    [count("done"), "done", "muted"],
    [count("ended"), "ended", "muted"]
  ].filter(([n]) => n > 0).map(([n, word, tone]) => ({ text: `${n} ${word}`, tone }));
}
function orderItems(items) {
  const live = (i) => i.endedAt === undefined;
  return [...items].sort((a, b) => Number(live(b)) - Number(live(a)) || (live(a) ? a.startedAt - b.startedAt : (b.endedAt ?? 0) - (a.endedAt ?? 0)) || a.key.localeCompare(b.key));
}
var listed = (item) => item.endedAt === undefined || item.state === "failed" || item.state === "stopped";
function previewItems(items) {
  const ordered = orderItems(items);
  const running = ordered.filter((item) => item.endedAt === undefined);
  const attention = [...ordered.filter((item) => item.state === "failed"), ...ordered.filter((item) => item.state === "stopped")];
  return [...running.slice(0, 4), ...attention.slice(0, running.length ? 1 : 2)];
}
function workOptions(items, now) {
  return orderItems(items).map((item) => {
    const line = item.detail.map((d) => d.text);
    if (item.endedAt !== undefined)
      line.push(`${span(now - item.endedAt)} ago`);
    const tone = statusTone(item);
    return {
      value: item.key,
      title: item.title,
      category: item.endedAt === undefined ? "In progress" : "Recent",
      mark: { text: statusMark(item), ...tone === "muted" ? {} : { tone } },
      footer: span((item.endedAt ?? now) - item.startedAt),
      details: [line.join(" \xB7 ") || "running"],
      searchText: [item.kind, item.state, ...item.detail.map((d) => d.text)].join(" ")
    };
  });
}

// src/driver-opencode/sidebar.ts
var READ_QUIET_MS = 250;
var READ_MAX_WAIT_MS = 1000;
function createSidebarReader(query, publish, options = {}) {
  const quietMs = options.quietMs ?? READ_QUIET_MS;
  const maxWaitMs = options.maxWaitMs ?? READ_MAX_WAIT_MS;
  const setTimer = options.setTimer ?? ((run, ms) => setTimeout(run, ms));
  const clearTimer = options.clearTimer ?? ((timer) => clearTimeout(timer));
  let status = null;
  let partial = false;
  let generation = 0;
  let closed = false;
  let pending;
  let again = false;
  const kept = (sync) => partial ? { status, sync, settling: true } : { status, sync };
  let changes = 0;
  let burst = false;
  let quiet;
  let force;
  const read = () => {
    const current = generation;
    const seen = changes;
    const inBurst = burst;
    const promise = Promise.resolve().then(query).then((value) => {
      if (!value || typeof value !== "object" || !Array.isArray(value.actors))
        throw new Error("Invalid Kernel session snapshot");
      if (closed || current !== generation)
        return;
      status = shareActors(status, value);
      partial = inBurst || seen !== changes;
      publish(kept("ready"));
    }).catch(() => {
      if (!closed && current === generation)
        publish(kept("error"));
    }).finally(() => {
      if (pending?.promise !== promise)
        return;
      pending = undefined;
      if (again && !closed && current === generation) {
        again = false;
        refresh();
      }
    });
    pending = { generation: current, promise };
    return promise;
  };
  const refresh = () => {
    if (closed)
      return Promise.resolve();
    if (pending?.generation === generation) {
      again = true;
      return pending.promise;
    }
    return read();
  };
  const scheduled = () => {
    if (!closed && options.ready?.() !== false)
      refresh();
  };
  return {
    invalidate() {
      generation++;
      again = false;
      if (!closed)
        publish(kept("loading"));
    },
    refresh,
    changed() {
      if (closed)
        return;
      changes++;
      burst = true;
      if (quiet !== undefined)
        clearTimer(quiet);
      quiet = setTimer(() => {
        quiet = undefined;
        burst = false;
        if (force !== undefined)
          clearTimer(force);
        force = undefined;
        scheduled();
      }, quietMs);
      force ??= setTimer(() => {
        force = undefined;
        scheduled();
      }, maxWaitMs);
    },
    poll() {
      if (!burst)
        scheduled();
    },
    close() {
      closed = true;
      generation++;
      if (quiet !== undefined)
        clearTimer(quiet);
      if (force !== undefined)
        clearTimer(force);
      quiet = force = undefined;
    }
  };
}
var serialized = new WeakMap;
var json = (value) => {
  let text = serialized.get(value);
  if (text === undefined)
    serialized.set(value, text = JSON.stringify(value));
  return text;
};
function shareActors(previous, next) {
  if (!previous?.actors.length || !next.actors.length)
    return next;
  const before = new Map(previous.actors.map((a) => [a.id, a]));
  let shared = 0;
  const actors = next.actors.map((a) => {
    const old = before.get(a.id);
    if (!old || json(old) !== json(a))
      return a;
    shared++;
    return old;
  });
  return shared ? { ...next, actors } : next;
}
var ROSTER_HOLD_MS = 15000;
function admitRoots(previous, roots, settling, now, holdMs = ROSTER_HOLD_MS) {
  if (!settling || !previous)
    return { shown: new Set(roots) };
  const shown = new Set(roots.filter((id) => previous.shown.has(id)));
  if (shown.size === roots.length)
    return { shown };
  const heldSince = previous.heldSince ?? now;
  return now - heldSince >= holdMs ? { shown: new Set(roots) } : { shown, heldSince };
}
var sameRow = (a, b) => a === b || a.id === b.id && a.actor === b.actor && a.depth === b.depth && a.current === b.current && a.hasChildren === b.hasChildren && a.expanded === b.expanded;
var sessionOf = (a) => a.runtime === "opencode" ? a.runtimeRef?.sessionID : undefined;
var currentActorId = (actors, sessionID) => actors.find((a) => sessionID && sessionOf(a) === sessionID)?.id ?? (sessionID ? `oc:${sessionID}` : "");
var titleOf = (a) => (a.title || a.id).replace(/[\p{Cc}\u2028\u2029\u202a-\u202e\u2066-\u2069]/gu, " ");
var activityOf = (a) => lastActivity(a);
var since = (a) => a.stopped && a.terminal ? stoppedAt(a, a.terminal) : a.phase !== "ACTIVE" && a.phaseSince ? a.phaseSince : a.health === "SUSPECTED_STALL" ? a.progressAt ?? a.observedSince : a.phase === "ACTIVE" && a.observed === "busy" ? turnStateSince(a) ?? a.observedSince ?? activityOf(a) : activityOf(a);
var MINUTE2 = 60000;
var HOUR2 = 60 * MINUTE2;
var DAY = 24 * HOUR2;
var MONTH = 30 * DAY;
var YEAR = 365 * DAY;
var age = (ms) => ms < 90000 ? `${Math.max(0, Math.round(ms / 1000))}s` : ms < 90 * MINUTE2 ? `${Math.round(ms / MINUTE2)}m` : ms < 36 * HOUR2 ? `${Math.round(ms / HOUR2)}h` : ms < 45 * DAY ? `${Math.round(ms / DAY)}d` : ms < 18 * MONTH ? `${Math.round(ms / MONTH)}mo` : `${Math.round(ms / YEAR)}y`;
var stateOf = (a) => a.phase !== "ACTIVE" ? a.phase.toLowerCase() : a.stopped ? a.terminal?.outcome ?? "stopped" : a.health === "SUSPECTED_STALL" ? "stalled?" : a.health === "WAITING_EXTERNAL" ? "user wait" : a.observed === "busy" && (!a.waiting || a.waiting.delivery === "park") ? turnState(a) : a.waiting ? a.waiting.targets?.length && a.waiting.targets.every((t) => t.kind === "timer") ? "timer" : "waiting" : a.observed;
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
  const paused = new Map((status?.drivers ?? []).filter((d) => !d.responsive).map((d) => [d.id, d.silentMs]));
  const hostPausedMs = Math.max(0, ...current.map((a) => (a.driver ? paused.get(a.driver) : undefined) ?? 0));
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
    roots: allRoots,
    otherRoots,
    hostPausedMs,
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
function fitStatus(state, elapsed, width) {
  const whole = elapsed ? `${state} ${elapsed}` : state;
  const name = /^tool (.+)$/u.exec(state)?.[1];
  if (!name || columns(whole) <= width)
    return whole;
  const age = elapsed ? ` ${elapsed}` : "";
  const room = Math.floor(width) - 5 - columns(age);
  const short = name.slice(name.lastIndexOf(".") + 1);
  return room >= 4 ? `tool ${fit(short, room)}${age}` : `tool${age}`;
}
function rowLayout(row, width, statusWidth) {
  const available = Math.max(1, Math.floor(width));
  const indent = Math.min(row.depth * 2, Math.max(0, available - statusWidth - 12));
  const suffix = Math.min(statusWidth, Math.max(0, available - indent - 10));
  const titleWidth = Math.max(1, available - indent - 2 - (suffix ? suffix + 1 : 0));
  return { indent, statusWidth: suffix, titleWidth };
}
function fitSegments(segments, width) {
  const out = [];
  let used = 0;
  for (const segment of segments) {
    const sep = out.length ? 3 : 0;
    const room = Math.floor(width) - used - sep;
    if (room < 4)
      break;
    const text = columns(segment.text) <= room ? segment.text : fitTitle(segment.text, room);
    out.push({ ...segment, text });
    used += sep + columns(text);
    if (text !== segment.text)
      break;
  }
  return out;
}
export {
  FINISHED_SHOW_MS,
  READING_STALE_MS,
  READ_MAX_WAIT_MS,
  READ_QUIET_MS,
  ROSTER_HOLD_MS,
  activityOf,
  admitRoots,
  age,
  agentItem,
  backgroundDelegations,
  columns,
  compactLine,
  createSidebarReader,
  currentActorId,
  duration,
  finishedAgent,
  fit,
  fitSegments,
  fitStatus,
  fitTitle,
  foldRows,
  listed,
  orderItems,
  outputLine,
  previewItems,
  rate,
  rowLayout,
  rowTitle,
  sameRow,
  screenText,
  scriptLines,
  sessionOf,
  sessionOptions,
  shareActors,
  shellItem,
  shellLabel,
  sidebarModel,
  since,
  span,
  stateOf,
  statusMark,
  statusTone,
  titleOf,
  waitDependencies,
  workOptions,
  workSummary
};
