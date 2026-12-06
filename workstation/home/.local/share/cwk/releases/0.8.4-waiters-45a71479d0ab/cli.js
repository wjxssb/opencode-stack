#!/usr/bin/env bun
// @bun

// src/client.ts
import net from "net";
import { randomUUID } from "crypto";
import { hostname } from "os";
import { readFileSync } from "fs";

// src/protocol.ts
import { homedir } from "os";
import { join } from "path";
var PROTOCOL_VERSION = 1;
function paths(env = process.env) {
  const runtimeDir = env.XDG_RUNTIME_DIR ?? join("/tmp", `cwk-${process.getuid?.() ?? "user"}`);
  const stateDir = env.CWK_STATE_DIR ?? join(env.XDG_STATE_HOME ?? join(homedir(), ".local", "state"), "cwk");
  return {
    socket: env.CWK_SOCKET ?? join(runtimeDir, "cwk", "kernel.sock"),
    stateDir,
    ledger: join(stateDir, "ledger.sqlite3"),
    policy: env.CWK_POLICY ?? join(env.XDG_CONFIG_HOME ?? join(homedir(), ".config"), "cwk", "policy.json")
  };
}

class LineDecoder {
  buf = "";
  push(chunk, onLine) {
    this.buf += chunk;
    let nl = this.buf.indexOf(`
`);
    while (nl >= 0) {
      const line = this.buf.slice(0, nl).trim();
      this.buf = this.buf.slice(nl + 1);
      if (line)
        onLine(line);
      nl = this.buf.indexOf(`
`);
    }
    if (this.buf.length > 16 * 1024 * 1024)
      throw new Error("frame exceeds 16 MiB");
  }
}
function encode(frame) {
  return `${JSON.stringify(frame)}
`;
}

// src/client.ts
class KernelRequestError extends Error {
  code;
  data;
  constructor(code, message, data) {
    super(message);
    this.code = code;
    this.data = data;
  }
}
function procStart(pid = process.pid) {
  try {
    const stat = readFileSync(`/proc/${pid}/stat`, "utf8");
    return stat.slice(stat.lastIndexOf(")") + 2).split(" ")[19] ?? "0";
  } catch {
    return "0";
  }
}

class KernelClient {
  options;
  socket = null;
  nextId = 1;
  pending = new Map;
  heartbeat = null;
  closed = false;
  backoff = 250;
  ready = null;
  connecting = null;
  protocolReady = false;
  connected = false;
  constructor(options) {
    this.options = options;
  }
  start() {
    this.closed = false;
    return this.beginConnect();
  }
  beginConnect() {
    if (this.connecting)
      return this.connecting;
    if (this.protocolReady)
      return Promise.resolve();
    const pending = this.connectLoop().finally(() => {
      if (this.connecting === pending)
        this.connecting = null;
    });
    this.connecting = pending;
    this.ready = pending;
    return pending;
  }
  async connectLoop() {
    for (;; ) {
      if (this.closed)
        return;
      try {
        await this.connectOnce();
        this.backoff = 250;
        return;
      } catch (err) {
        if (!this.options.reconnect)
          throw err;
        await new Promise((r) => setTimeout(r, this.backoff));
        this.backoff = Math.min(this.backoff * 2, 5000);
      }
    }
  }
  connectOnce() {
    return new Promise((resolve, reject) => {
      const socket = net.connect(this.options.socketPath);
      const decoder = new LineDecoder;
      let settled = false;
      socket.setEncoding("utf8");
      socket.once("error", (err) => {
        if (!settled) {
          settled = true;
          reject(err);
        }
      });
      socket.on("data", (chunk) => {
        decoder.push(chunk, (line) => this.onFrame(JSON.parse(line)));
      });
      socket.on("close", () => {
        this.onClose(socket);
        if (!settled) {
          settled = true;
          reject(new KernelRequestError("DISCONNECTED", "connection closed before registration completed"));
        }
      });
      socket.once("connect", async () => {
        this.socket = socket;
        this.connected = true;
        try {
          const hello = await this.request("hello", {
            protocol: PROTOCOL_VERSION,
            role: this.options.role,
            driver: this.options.driver ?? `operator-${process.pid}`,
            runtime: this.options.runtime ?? "sim",
            pid: process.pid,
            procStart: procStart(),
            host: hostname(),
            spawns: this.options.spawns ?? []
          });
          this.protocolReady = true;
          if (this.options.role === "driver") {
            const every = this.options.heartbeatMs ?? 5000;
            this.heartbeat = setInterval(() => void this.request("heartbeat").catch(() => {}), every);
          }
          this.options.onState?.("connected");
          await this.options.onReady?.(hello);
          if (this.socket !== socket || !this.protocolReady)
            throw new KernelRequestError("DISCONNECTED", "connection closed during driver registration");
          settled = true;
          resolve();
        } catch (err) {
          settled = true;
          socket.destroy();
          reject(err);
        }
      });
    });
  }
  onClose(socket) {
    if (this.socket !== socket)
      return;
    this.socket = null;
    this.connected = false;
    this.protocolReady = false;
    if (this.heartbeat)
      clearInterval(this.heartbeat);
    this.heartbeat = null;
    for (const [, p] of this.pending) {
      clearTimeout(p.timer);
      p.reject(new KernelRequestError("DISCONNECTED", "kernel connection closed"));
    }
    this.pending.clear();
    this.options.onState?.("disconnected");
    if (!this.closed && this.options.reconnect)
      this.beginConnect().catch(() => {});
  }
  onFrame(frame) {
    if ("push" in frame) {
      this.options.onPush?.(frame);
      return;
    }
    if (!("ok" in frame))
      return;
    const res = frame;
    const p = this.pending.get(res.id);
    if (!p)
      return;
    this.pending.delete(res.id);
    clearTimeout(p.timer);
    if (res.ok)
      p.resolve(res.result);
    else
      p.reject(new KernelRequestError(res.error?.code ?? "ERROR", res.error?.message ?? "error", res.error?.data));
  }
  request(method, params) {
    const socket = this.socket;
    if (!socket)
      return Promise.reject(new KernelRequestError("DISCONNECTED", "not connected to the kernel"));
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new KernelRequestError("TIMEOUT", `${method} timed out`));
      }, this.options.requestTimeoutMs ?? 15000);
      this.pending.set(id, { resolve, reject, timer });
      socket.write(encode({ id, method, params }));
    });
  }
  async whenReady() {
    await this.ready;
  }
  async command(cmd, commandId = `op1:${randomUUID()}`) {
    if (typeof commandId !== "string" || commandId.length === 0 || commandId.length > 512)
      throw new KernelRequestError("BAD_COMMAND_ID", "command identity must be a nonempty string of at most 512 characters");
    const params = JSON.parse(JSON.stringify({ cmd, commandId }));
    const timeout = this.options.requestTimeoutMs ?? 15000;
    let failure;
    let transmitted = false;
    let uncertain = false;
    for (let attempt = 0;attempt < 3; attempt++) {
      try {
        if (this.closed)
          throw new KernelRequestError("CLOSED", "kernel client was closed");
        if (!this.protocolReady) {
          this.beginConnect().catch(() => {});
          const deadline = performance.now() + timeout;
          while (!this.protocolReady && !this.closed && performance.now() < deadline)
            await new Promise((resolve) => setTimeout(resolve, Math.min(25, Math.max(1, deadline - performance.now()))));
          if (this.closed)
            throw new KernelRequestError("CLOSED", "kernel client was closed");
          if (!this.protocolReady)
            throw new KernelRequestError("DISCONNECTED", "kernel did not reconnect before command deadline");
        }
        transmitted = true;
        return await this.request("command", params);
      } catch (error) {
        if (!(error instanceof KernelRequestError))
          throw error;
        uncertain ||= transmitted && (error.code === "DISCONNECTED" || error.code === "TIMEOUT");
        failure = new KernelRequestError(error.code, error.message, { ...error.data, commandId, outcome_unknown: uncertain });
        if (error.code !== "DISCONNECTED" && error.code !== "TIMEOUT")
          throw failure;
      }
    }
    throw failure;
  }
  query(params) {
    return this.request("query", params);
  }
  close() {
    this.closed = true;
    this.protocolReady = false;
    if (this.heartbeat)
      clearInterval(this.heartbeat);
    this.socket?.destroy();
  }
}

// src/cli/main.ts
import { randomUUID as randomUUID2 } from "crypto";

// src/cli/args.ts
function parseArgs(args) {
  const values = new Map;
  const flags = new Set;
  const positional = [];
  for (let i = 0;i < args.length; i++) {
    const arg = args[i];
    if (arg === "--") {
      positional.push(...args.slice(i + 1));
      break;
    }
    if (arg === "--command-id" || arg === "--limit" || arg === "--type") {
      const value = args[++i];
      if (!value || value.startsWith("--") || values.has(arg))
        throw new Error(`${arg} requires exactly one value`);
      values.set(arg, value);
    } else if (arg.startsWith("--"))
      flags.add(arg);
    else
      positional.push(arg);
  }
  return { positional, values, flags };
}

// src/cli/main.ts
var [, , sub = "status", ...args] = process.argv;
var parsed = parseArgs(args);
var json = parsed.flags.has("--json");
var positional = parsed.positional;
var flag = (name) => parsed.values.get(`--${name}`);
var client = new KernelClient({ socketPath: paths().socket, role: "operator", requestTimeoutMs: 1e4 });
try {
  await client.start();
} catch (err) {
  console.error(`cwk: kernel not reachable at ${paths().socket} (${err.message}). Start it with: cwkd`);
  process.exit(2);
}
var out = (value, render) => {
  console.log(json || !render ? JSON.stringify(value, null, 2) : render(value));
};
var secs = (ms) => `${Math.round(ms / 1000)}s`;
var mutate = (cmd) => {
  const key = flag("command-id") ?? `op1:${randomUUID2()}`;
  console.error(`cwk command-id: ${key}`);
  return client.command(cmd, key);
};
try {
  switch (sub) {
    case "status": {
      out(await client.query({ what: "status" }), (s) => {
        const lines = [`revision ${s.revision}  pending outbox ${s.pendingOutbox}`, "", "ACTORS"];
        for (const a of s.actors)
          lines.push(`  ${a.id.padEnd(14)} ${a.role.padEnd(10)} ${a.phase.padEnd(12)} ${a.health.padEnd(16)} ${a.observed.padEnd(7)} run=[${a.running.join(",")}] ${a.waiting ? `wait=${a.waiting.wait}(${a.waiting.reason})` : ""}`);
        lines.push("", "TASKS");
        for (const t of s.tasks)
          lines.push(`  ${t.id.padEnd(8)} ${t.status.padEnd(9)} owner=${t.owner ?? "-"} assignee=${t.assignee ?? "-"} deps=[${t.deps.join(",")}] ${t.subject}`);
        lines.push("", "WAITS");
        for (const w of s.waits) {
          lines.push(`  ${w.id.padEnd(8)} ${w.waiter} (${w.reason}) remaining ${secs(w.remainingMs)} ext=${w.extensions}`);
          for (const f of w.facts)
            lines.push(`      [${f.state}] ${f.detail}`);
        }
        if (s.approvals?.length) {
          lines.push("", "APPROVALS (cwk approve|deny <id>)");
          for (const a of s.approvals)
            lines.push(`  ${a.id} ${a.kind} ${a.actor} -> ${a.deciders.join(",")}: ${a.summary}`);
        }
        if (s.deadlocks.length) {
          lines.push("", "DEADLOCKS");
          for (const d of s.deadlocks)
            lines.push(`  ${d.id} ${d.cycle.join(" -> ")} arbiter=${d.arbiter ?? "-"}`);
        }
        return lines.join(`
`);
      });
      break;
    }
    case "graph":
      out(await client.query({ what: "graph" }), (g) => [...g.edges.map((e) => `${e.from} -> ${e.to.join(", ")}`), `stuck: ${g.stuck.join(", ") || "none"}`, ...g.cycles.map((c) => `cycle: ${c.join(" -> ")}`)].join(`
`));
      break;
    case "events":
      out(await client.query({ what: "events", limit: Number(flag("limit") ?? 50), type: flag("type") }), (rows) => rows.map((r) => `${String(r.seq).padStart(6)} ${new Date(r.at).toISOString()} ${r.event.type.padEnd(20)} ${JSON.stringify(r.event).slice(0, 160)}`).join(`
`));
      break;
    case "actor":
      out(await client.query({ what: "actor", actor: positional[0] }));
      break;
    case "inbox":
      out(await client.query({ what: "inbox", actor: positional[0], limit: Number(flag("limit") ?? 20) }), (rows) => rows.map((m) => `${m.id.padEnd(8)} ${m.kind.padEnd(10)} ${m.state.padEnd(9)} from ${m.from}: ${m.body.split(`
`)[0]}`).join(`
`));
      break;
    case "send":
      out(await mutate({ op: "message.send", by: "user", to: positional[0], body: positional.slice(1).join(" "), priority: parsed.flags.has("--urgent") ? "urgent" : "normal" }));
      break;
    case "cancel":
      out(await mutate({ op: "task.cancel", by: "user", task: positional[0], reason: positional.slice(1).join(" ") || "cancelled by operator" }));
      break;
    case "retry":
      out(await mutate({ op: "task.retry", by: "user", task: positional[0] }));
      break;
    case "interrupt":
      out(await mutate({ op: "actor.interrupt", by: "user", actor: positional[0], reason: positional.slice(1).join(" ") || "operator interrupt" }));
      break;
    case "terminate":
      out(await mutate({ op: "actor.terminate", by: "user", actor: positional[0], reason: positional.slice(1).join(" ") || "operator" }));
      break;
    case "resolve":
      out(await mutate({ op: "deadlock.resolve", by: "user", deadlock: positional[0], wait: positional[1], how: positional.slice(2).join(" ") || "operator decision" }));
      break;
    case "approvals":
      out(await client.query({ what: "status" }), (s) => (s.approvals.length ? s.approvals : []).map((a) => `${a.id.padEnd(8)} ${a.kind.padEnd(10)} ${a.actor} -> ${a.deciders.join(",")} (${secs(a.remainingMs)} left): ${a.summary}`).join(`
`) || "no pending approvals");
      break;
    case "approve":
    case "deny":
      out(await mutate({ op: "approval.decide", by: "user", approval: positional[0], decision: sub === "approve" ? "allow" : "deny", note: positional.slice(1).join(" ") || undefined }));
      break;
    case "inbound":
      out(await mutate({ op: "actor.inbound", by: "user", actor: positional[0], policy: positional[1] }));
      break;
    case "watch":
      client.options.onPush = (p) => {
        if (p.push === "events")
          for (const e of p.events)
            console.log(`${new Date().toISOString()} ${e.type.padEnd(20)} ${JSON.stringify(e).slice(0, 200)}`);
      };
      await client.request("subscribe");
      await new Promise(() => {});
      break;
    default:
      console.error("usage: cwk status|graph|events [--type t --limit n]|actor <id>|inbox <id>|send <to> <text> [--urgent]|cancel <task>|retry <task>|interrupt <actor>|terminate <actor>|resolve <deadlock> <wait> <how>|approvals|approve <id> [note]|deny <id> [note]|inbound <actor> allow|hold|deny|watch [--json] [--command-id stable-key]");
      process.exit(2);
  }
} catch (err) {
  const e = err;
  console.error(`cwk ${sub}: ${e.code ?? "ERROR"} ${e.message}`);
  process.exit(1);
}
client.close();
