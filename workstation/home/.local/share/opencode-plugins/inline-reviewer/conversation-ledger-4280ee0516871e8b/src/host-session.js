// Real OpenCode host session lifecycle and execution runner (R2.3).
//
// Manages real OpenCode Reviewer sessions via \`opencode api v2.session.*\`
// and executes prompt turns with tool loop via \`opencode run ... --session\`.
// Persists session mapping to disk for durable recovery across restarts.

import { spawn } from "node:child_process";
import { createHash } from "node:crypto";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { StringDecoder } from "node:string_decoder";
import { reviewerPath } from "./host-paths.js";
import { hostArguments } from "./host-contract.js";

export const DEFAULT_HOST_TIMEOUT_MS = 15_000;
export const DEFAULT_REVIEW_RUN_TIMEOUT_MS = 0;

function requireReviewerModel(model, allowObject = false) {
  const valid = typeof model === "string"
    ? /^[^/\s#]+\/[^\s#]+(?:#[^\s#]+)?$/.test(model)
    : allowObject && model && typeof model.providerID === "string" && typeof model.id === "string"
      && /^[^/\s#]+$/.test(model.providerID) && /^[^\s#]+$/.test(model.id)
      && (model.variant === undefined || typeof model.variant === "string" && /^[^\s#]+$/.test(model.variant));
  if (!valid) throw new TypeError("Reviewer model is unavailable; an explicit provider/model reference is required before host dispatch");
}

// A failure is a diagnostic projection, not another copy of the complete
// JSONL transcript. In particular, never put old tool output or opaque
// reasoning envelopes into durable attempt.reason via an exception string.
function failureProjection(result, sessionID, terminalError) {
  if (!terminalError) {
    // Some native CLI failures use stderr instead of the JSONL stdout stream.
    // Parse only a bounded terminal JSON record; arbitrary text is not allowed
    // to impersonate a provider classification or a review verdict.
    for (const output of [result.stderr, result.stdout]) {
      const tail = String(output ?? "").slice(-16384).trim().split("\n").at(-1);
      if (!tail?.startsWith("{")) continue;
      try {
        const event = JSON.parse(tail);
        if (event.type === "error" && (!event.sessionID || event.sessionID === sessionID) &&
            event.error && typeof event.error === "object" && !Array.isArray(event.error)) {
          terminalError = event.error;
          break;
        }
      } catch { /* A partial or non-JSON diagnostic has no structured classification. */ }
    }
  }
  const describe = (value) => {
    const text = String(value ?? "");
    return { bytes: Buffer.byteLength(text), sha256: createHash("sha256").update(text).digest("hex") };
  };
  const bounded = (value, limit) => {
    const buffer = Buffer.from(String(value ?? ""));
    let end = Math.min(buffer.length, limit);
    while (end < buffer.length && end > 0 && (buffer[end] & 0xc0) === 0x80) end--;
    return buffer.subarray(0, end).toString("utf8");
  };
  const message = typeof terminalError?.message === "string"
    ? terminalError.message : "Host command failed without a structured terminal error; raw CLI output is not embedded in this diagnostic.";
  return JSON.stringify({
    type: "error", sessionID,
    error: {
      type: bounded(terminalError?.type ?? "host.execution", 160),
      message: bounded(message, 2048),
      ...(Number.isInteger(terminalError?.status) ? { status: terminalError.status } : {}),
    },
    diagnostic: {
      kind: "bounded-host-error-projection",
      messageTruncated: Buffer.byteLength(message) > 2048,
      originalMessage: describe(message),
      stdout: describe(result.stdout), stderr: describe(result.stderr),
      rawTransportRecovery: "not-provided-by-this-projection; canonical-session-history-is-separate",
    },
  });
}

export class ReviewTimeoutError extends Error {
  constructor(message, { timeoutMs, command } = {}) {
    super(message);
    this.name = "ReviewTimeoutError";
    this.code = "ETIMEDOUT";
    this.timeoutMs = timeoutMs;
    this.command = command;
  }
}

export class ReviewCancelledError extends Error {
  constructor(message = "Operation aborted", { command } = {}) {
    super(message);
    this.name = "ReviewCancelledError";
    this.code = "ECANCELLED";
    this.command = command;
  }
}

export function getSessionStorageDir(customDir) {
  if (customDir) return customDir;
  return reviewerPath("sessions");
}

// The pinned host CLI exits explicitly after printing API JSON. Large pipe
// writes can be lost before process exit. A regular file receives the entire
// API response synchronously; interactive JSONL runs retain streaming pipes.
export async function execOpencode(args, options = {}) {
  if (args[0] !== "api") return execOpencodeTransport(args, options);
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), "opencode-review-api-"));
  const output = path.join(directory, "response.json");
  const file = await fs.open(output, "wx", 0o600);
  try {
    const result = await execOpencodeTransport(args, { ...options, stdoutFD: file.fd });
    return { ...result, stdout: await fs.readFile(output, "utf8") };
  } finally {
    await file.close();
    await fs.rm(directory, { recursive: true, force: true });
  }
}

function execOpencodeTransport(args, { stdinData = null, timeoutMs = DEFAULT_HOST_TIMEOUT_MS, signal = null, cwd = null, onStdoutLine = null, stdoutFD = null } = {}) {
  return new Promise((resolve, reject) => {
    let timer = null;
    let timedOut = false;
    let aborted = false;
    let onAbort = null;

    const cleanup = () => {
      if (timer) {
        clearTimeout(timer);
        timer = null;
      }
      if (signal && onAbort) {
        signal.removeEventListener("abort", onAbort);
        onAbort = null;
      }
    };

    const spawnOptions = {
      stdio: [stdinData ? "pipe" : "ignore", stdoutFD ?? "pipe", "pipe"],
    };
    if (cwd) {
      spawnOptions.cwd = cwd;
    }

    const child = spawn("opencode", hostArguments(args), spawnOptions);

    const stdoutDecoder = new StringDecoder("utf8");
    const stderrDecoder = new StringDecoder("utf8");
    let stdout = "";
    let stderr = "";
    let lineBuf = "";
    let stdinError = null;

    if (signal) {
      if (signal.aborted) {
        aborted = true;
        child.kill("SIGTERM");
        cleanup();
        return reject(new ReviewCancelledError("Operation aborted", { command: args[0] }));
      }
      onAbort = () => {
        aborted = true;
        child.kill("SIGTERM");
        cleanup();
        reject(new ReviewCancelledError("Operation aborted", { command: args[0] }));
      };
      signal.addEventListener("abort", onAbort, { once: true });
    }

    if (timeoutMs > 0) {
      timer = setTimeout(() => {
        timedOut = true;
        child.kill("SIGKILL");
        cleanup();
        reject(new ReviewTimeoutError(`opencode ${args[0] || ""} timed out after ${timeoutMs}ms`, { timeoutMs, command: args[0] }));
      }, timeoutMs);
    }

    if (stdinData) {
      child.stdin.on("error", error => { stdinError = error; });
      child.stdin.end(stdinData);
    }

    child.stdout?.on("data", (d) => {
      const chunk = stdoutDecoder.write(d);
      stdout += chunk;
      if (typeof onStdoutLine === "function") {
        lineBuf += chunk;
        const parts = lineBuf.split("\n");
        lineBuf = parts.pop() || "";
        for (const line of parts) {
          if (line.trim().length > 0) {
            try {
              onStdoutLine(line);
            } catch {}
          }
        }
      }
    });
    child.stderr.on("data", (d) => {
      stderr += stderrDecoder.write(d);
    });

    child.on("close", (code, processSignal) => {
      cleanup();
      if (timedOut || aborted) return;
      if (typeof onStdoutLine === "function" && lineBuf.trim().length > 0) {
        try {
          onStdoutLine(lineBuf);
        } catch {}
      }
      stdout += stdoutDecoder.end();
      stderr += stderrDecoder.end();
      if (stdinError) { reject(stdinError); return; }
      const effectiveCode = processSignal ? 1 : (code ?? 0);
      resolve({ code: effectiveCode, stdout, stderr, signal: processSignal });
    });

    child.on("error", (err) => {
      cleanup();
      if (timedOut || aborted) return;
      reject(err);
    });
  });
}

/**
 * Create a real OpenCode session for the reviewer.
 */
export async function createHostReviewerSession({
  directory = process.cwd(),
  model,
  agent = "build",
  title = "OpenCode Inline Reviewer",
  timeoutMs = DEFAULT_HOST_TIMEOUT_MS,
  permissions,
  // v3.5: Core's durable host metadata on the session (Core 5.55.6 links a reviewer session to its worker by it)
  metadata,
} = {}) {
  requireReviewerModel(model, true);
  let modelRef = model;
  if (typeof model === "string") {
    let raw = model;
    let variant;
    if (raw.includes("#")) {
      const parts = raw.split("#");
      raw = parts[0];
      variant = parts[1];
    }
    if (raw.includes("/")) {
      const idx = raw.indexOf("/");
      modelRef = { providerID: raw.slice(0, idx), id: raw.slice(idx + 1) };
    } else {
      modelRef = { providerID: "default", id: raw };
    }
    if (variant) {
      modelRef.variant = variant;
    }
  }

  const payload = {
    title,
    agent,
    model: modelRef,
    location: { directory },
    // Session rules (Permission.Ruleset), e.g. the visual store / media archive read grants (REV-3).
    ...(Array.isArray(permissions) && permissions.length ? { permissions } : {}),
    ...(metadata && typeof metadata === "object" && !Array.isArray(metadata) && Object.keys(metadata).length ? { metadata } : {}),
  };
  const res = await execOpencode(["api", "v2.session.create", "--data", JSON.stringify(payload)], { timeoutMs });
  if (res.code !== 0) {
    throw new Error(`Failed to create host reviewer session (exit ${res.code}): ${res.stderr || res.stdout}`);
  }
  const parsed = JSON.parse(res.stdout);
  const sessionID = parsed.data?.id;
  if (!sessionID || !sessionID.startsWith("ses_")) {
    throw new Error(`Invalid session ID from host session creation: ${res.stdout}`);
  }
  return {
    sessionID,
    projectID: parsed.data?.projectID ?? null,
    title: parsed.data?.title ?? title,
    directory: parsed.data?.location?.directory ?? directory,
    model,
    agent,
  };
}

/**
 * Verify an existing host session is active.
 */
export async function getHostReviewerSession(sessionID, { timeoutMs = DEFAULT_HOST_TIMEOUT_MS } = {}) {
  if (!sessionID || typeof sessionID !== "string") return null;
  try {
    const res = await execOpencode(["api", "v2.session.get", "--param", `sessionID=${sessionID}`], { timeoutMs });
    if (res.code !== 0) return null;
    const parsed = JSON.parse(res.stdout);
    return parsed.data ?? null;
  } catch {
    return null;
  }
}

/**
 * Natively compact the host reviewer session.
 */
export async function compactHostReviewerSession(sessionID, { timeoutMs = DEFAULT_HOST_TIMEOUT_MS } = {}) {
  if (!sessionID || typeof sessionID !== "string") return false;
  try {
    const res = await execOpencode(["api", "v2.session.compact", "--param", `sessionID=${sessionID}`, "--data", "{}"], {
      timeoutMs,
    });
    return res.code === 0;
  } catch {
    return false;
  }
}

/**
 * Remove a host reviewer session.
 */
export async function removeHostReviewerSession(sessionID, { timeoutMs = DEFAULT_HOST_TIMEOUT_MS } = {}) {
  if (!sessionID || typeof sessionID !== "string") return false;
  try {
    const res = await execOpencode(["api", "v2.session.remove", "--param", `sessionID=${sessionID}`], { timeoutMs });
    return res.code === 0;
  } catch {
    return false;
  }
}

/**
 * Check if the OpenCode host API is available and responsive.
 */
export async function isHostAvailable({ timeoutMs = 2000 } = {}) {
  try {
    const res = await execOpencode(["api", "v2.session.list"], { timeoutMs });
    return res.code === 0;
  } catch {
    return false;
  }
}

let cachedHostModels = null;
let lastHostModelCheck = 0;

/**
 * Fetch available model catalog from host API.
 */
export async function getHostModels({ directory = null, timeoutMs = 3000, fresh = false } = {}) {
  const now = Date.now();
  if (!fresh && cachedHostModels && now - lastHostModelCheck < 10000) {
    return cachedHostModels;
  }
  try {
    const res = await execOpencode(["api", "get", "/api/model"], { cwd: directory, timeoutMs });
    if (res.code === 0) {
      const parsed = JSON.parse(res.stdout);
      if (Array.isArray(parsed?.data)) {
        // An empty list is not kept: a host that has not loaded its catalog yet answers one, and for ten seconds every
        // model would look as if it offered no variants.
        if (parsed.data.length > 0) {
          cachedHostModels = parsed.data;
          lastHostModelCheck = now;
        }
        return parsed.data;
      }
    }
  } catch {
    // fallback
  }
  return null;
}

/**
 * Check if a model reference and optional variant is available in the host catalog.
 */
export async function isHostModelAvailable(ref, { directory = null } = {}) {
  if (!ref || typeof ref !== "object" || !ref.providerID || !ref.id) return false;
  const models = await getHostModels({ directory });
  if (!models || models.length === 0) {
    // Fail-open if host catalog is unreachable
    return true;
  }
  const match = models.find((m) => m?.providerID === ref.providerID && m?.id === ref.id);
  if (!match) return false;
  if (ref.variant && Array.isArray(match.variants) && match.variants.length > 0) {
    const ids = match.variants.map((v) => (typeof v === "string" ? v : v?.id));
    if (ids.length > 0 && !ids.includes(ref.variant)) return false;
  }
  return true;
}

/**
 * Fetch effective model for an agent from host API.
 */
export async function getHostAgentModel(agentID, { directory = null, timeoutMs = 3000 } = {}) {
  if (!agentID || typeof agentID !== "string") return null;
  const dir = directory ?? process.cwd();
  try {
    const res = await execOpencode(["api", "get", `/api/agent?location[directory]=${dir}`], { cwd: dir, timeoutMs });
    if (res.code === 0) {
      const agents = JSON.parse(res.stdout)?.data;
      if (Array.isArray(agents)) {
        const match = agents.find((a) => a?.id === agentID);
        if (match?.model && typeof match.model === "object") {
          return match.model;
        }
      }
    }
  } catch {
    // ignore
  }
  return null;
}

/**
 * The context an agent's sessions run within, as the host applies it (Core 5.55 agent `context`: {budget, pressure,
 * target}). A reviewer whose agent sets `budget: 200000` gets Core's context maintenance at `pressure` of that, whatever
 * window the model's catalog entry lists (measured 2026-11-12: catalog 1,000,000, agent 200,000; the round planned for
 * 200,000 requests and Core refused the pass, compaction.acp-unfoldable). Null when the host does not say.
 */
export async function getHostAgentContext(agentID, { directory = null, timeoutMs = 3000 } = {}) {
  if (!agentID || typeof agentID !== "string") return null;
  const dir = directory ?? process.cwd();
  try {
    const res = await execOpencode(["api", "get", `/api/agent?location[directory]=${dir}`], { cwd: dir, timeoutMs });
    if (res.code !== 0) return null;
    const agents = JSON.parse(res.stdout)?.data;
    const match = Array.isArray(agents) ? agents.find((a) => a?.id === agentID || a?.name === agentID) : null;
    return agentContextOf(match?.context);
  } catch {
    return null;
  }
}

/** {budget, pressure} from an agent's `context` entry, or null. */
export function agentContextOf(context) {
  if (!context || typeof context !== "object") return null;
  const budget = Number.isSafeInteger(context.budget) && context.budget > 0 ? context.budget : null;
  if (budget === null) return null;
  const pressure = Number.isFinite(context.pressure) && context.pressure > 0 && context.pressure <= 1 ? context.pressure : null;
  return { budget, pressure };
}

/**
 * Fetch effective session context (messages, tools, turns) from host.
 */
export async function getSessionEffectiveContext(sessionID, { directory = null, timeoutMs = DEFAULT_HOST_TIMEOUT_MS } = {}) {
  if (!sessionID || typeof sessionID !== "string") return null;
  try {
    const res = await execOpencode(["api", "v2.session.context", "--param", `sessionID=${sessionID}`], {
      cwd: directory,
      timeoutMs,
    });
    if (res.code !== 0) return null;
    const parsed = JSON.parse(res.stdout);
    return parsed.data ?? parsed;
  } catch {
    return null;
  }
}

/** Read all durable projected messages, including those before compaction.
 * Fail closed on incomplete pagination; never label a partial page full history.
 * Injection is a transport seam for schema-realistic tests, not model input.
 */
export async function getSessionTranscript(sessionID, { directory = null, timeoutMs = DEFAULT_HOST_TIMEOUT_MS, execute = execOpencode } = {}) {
  if (!sessionID || typeof sessionID !== "string") return null;
  const messages = [];
  const seen = new Set();
  const messageIDs = new Set();
  let cursor;
  const deadline = Date.now() + timeoutMs;
  try {
    for (let page = 0; page < 100; page++) {
      const remaining = deadline - Date.now();
      if (remaining <= 0) return null;
      const args = ["api", "v2.message.list", "--param", `sessionID=${sessionID}`, "--param", "limit=200"];
      args.push("--param", cursor ? `cursor=${cursor}` : "order=asc");
      const res = await execute(args, { cwd: directory, timeoutMs: remaining });
      if (res.code !== 0) return null;
      const parsed = JSON.parse(res.stdout);
      if (!Array.isArray(parsed.data) || !parsed.cursor || typeof parsed.cursor !== "object" || Array.isArray(parsed.cursor)) return null;
      for (const message of parsed.data) {
        if (!message || typeof message.id !== "string" || !message.id || messageIDs.has(message.id)) return null;
        messageIDs.add(message.id);
        messages.push(message);
      }
      const next = parsed.cursor.next;
      if (next === undefined || next === null) return messages;
      if (typeof next !== "string" || !next || seen.has(next) || parsed.data.length === 0) return null;
      seen.add(next);
      cursor = next;
    }
  } catch { /* caller records a coverage gap */ }
  return null;
}

/**
 * Execute a review prompt inside the real OpenCode Reviewer session.
 * Streams JSONL events, capturing reasoning, tool calls, and text output.
 */
export async function executeHostReviewPrompt({
  sessionID,
  workerSessionID = null,
  reviewID = null,
  callID = null,
  prompt,
  model,
  agent = "build",
  directory = null,
  timeoutMs = DEFAULT_REVIEW_RUN_TIMEOUT_MS,
  signal = null,
  execute = execOpencode,
  // Called with each model step's usage as the provider reported it ({tokens, cost, reason, messageID, at}): the
  // round's meter measures every request from it while the pass runs.
  onStep = null,
}) {
  requireReviewerModel(model);
  const args = [
    "run",
    "--model",
    model,
    "--agent",
    agent,
    "--session",
    sessionID,
    "--format",
    "json",
    "--thinking",
  ];

  const lifecycleTimeoutMs = Math.min(DEFAULT_HOST_TIMEOUT_MS,
    Number.isFinite(timeoutMs) && timeoutMs > 0 ? timeoutMs : DEFAULT_HOST_TIMEOUT_MS);
  const checkCancellation = () => {
    if (signal?.aborted) throw new ReviewCancelledError("Operation aborted", { command: "run" });
  };
  const sessionOperation = async (operation, operationSignal = null) => {
    const result = await execute(["api", `v2.session.${operation}`, "--param", `sessionID=${sessionID}`], {
      timeoutMs: lifecycleTimeoutMs, signal: operationSignal, cwd: directory,
    });
    if (result.code !== 0) {
      throw new Error(`reviewer session ${operation} failed (exit ${result.code}): ${String(result.stderr || result.stdout || "").slice(0, 4000)}`);
    }
    return result;
  };
  // `run --session` submits with delivery:steer. Do not mix a new review into
  // an existing remote turn; a failed preflight never interrupts that turn.
  checkCancellation();
  await sessionOperation("wait", signal);
  checkCancellation();

  const liveDir = reviewerPath("live");
  const livePath = workerSessionID ? path.join(liveDir, `${workerSessionID}.json`) : null;
  if (livePath) {
    try {
      await fs.mkdir(liveDir, { recursive: true });
      await fs.writeFile(
        livePath,
        JSON.stringify({
          workerSessionID,
          reviewID,
          callID,
          reviewerSessionID: sessionID,
          tools: [],
          reasoning: [],
          text: "",
          status: "running",
          updatedAt: Date.now(),
        }),
        "utf8",
      );
    } catch {}
  }

  const events = [];
  let terminalError;
  const reasoning = [];
  const tools = [];
  const steps = [];
  let text = "";

  const timeline = [];
  let liveWrites = Promise.resolve();
  let liveTimer = null;
  let liveClosed = false;
  let lastLiveSync = 0;
  const syncLiveState = async () => {
    if (!livePath || liveClosed) return;
    const now = Date.now();
    if (now - lastLiveSync < 200) {
      if (!liveTimer) liveTimer = setTimeout(() => { liveTimer = null; void syncLiveState(); }, 200 - (now - lastLiveSync));
      return;
    }
    lastLiveSync = now;
    try {
      const payload = JSON.stringify({
        workerSessionID,
        reviewID,
        callID,
        timeline: [...timeline],
        reviewerSessionID: sessionID,
        tools: [...tools],
        reasoning: [...reasoning],
        text,
        status: "running",
        updatedAt: now,
      });
      const tmpPath = path.join(liveDir, `.${workerSessionID}.${now}.tmp`);
      liveWrites = liveWrites.then(async () => {
        await fs.writeFile(tmpPath, payload, { encoding: "utf8", mode: 0o600 });
        await fs.rename(tmpPath, livePath);
      }).catch(() => {});
      await liveWrites;
    } catch {}
  };

  const onStdoutLine = (line) => {
    try {
      const event = JSON.parse(line);
      events.push(event);
      if (event.type === "error" && (!event.sessionID || event.sessionID === sessionID) &&
          event.error && typeof event.error === "object" && !Array.isArray(event.error)) terminalError = event.error;

      // Core's step_finish carries the provider's usage of that step: what the next request of this pass is built on.
      if (event.type === "step_finish" && event.part?.tokens && typeof event.part.tokens === "object" &&
          (!event.part.sessionID || event.part.sessionID === sessionID)) {
        const step = { tokens: event.part.tokens, cost: event.part.cost ?? null, reason: event.part.reason ?? null,
          messageID: event.part.messageID ?? null, at: Date.now() };
        steps.push(step);
        if (typeof onStep === "function") {
          try { onStep(step); } catch { /* accounting never breaks a run */ }
        }
      }

      if (event.type === "tool_use" && event.part) {
        const part = event.part;
        const state = part.state && typeof part.state === "object" && !Array.isArray(part.state) ? part.state : {};
        tools.push({
          id: part.id ?? part.partID ?? null,
          partID: part.partID ?? null,
          callID: part.callID ?? part.id ?? null,
          messageID: part.messageID ?? null,
          sessionID: part.sessionID ?? event.sessionID ?? null,
          tool: part.tool ?? null,
          state: {
            ...state,
            status: state.status ?? "unknown",
            input: state.input ?? null,
            output: state.output ?? null,
            error: state.error ?? null,
            title: state.title ?? null,
          },
          time: state.time ?? part.time ?? null,
        });
        timeline.push({ kind: "tool", value: tools[tools.length - 1] });
        void syncLiveState();
      }

      if (event.type === "reasoning" && event.part?.text) {
        const item = { id: event.part.id ?? event.part.partID ?? null, text: event.part.text, time: event.part.time ?? null };
        reasoning.push(item);
        timeline.push({ kind: "thought", value: item });
        void syncLiveState();
      }

      if (event.type === "text" && event.part?.text) {
        text += event.part.text;
        void syncLiveState();
      }

      if (event.part?.content && Array.isArray(event.part.content)) {
        for (const item of event.part.content) {
          if (item.type === "reasoning" && item.text) {
            const thought = { id: item.id ?? item.partID ?? null, text: item.text, time: item.time ?? null };
            reasoning.push(thought);
            timeline.push({ kind: "thought", value: thought });
            void syncLiveState();
          }
        }
      }
    } catch {
      // Ignore unparseable non-json lines
    }
  };

  let runDispatched = false;
  try {
    checkCancellation();
    runDispatched = true;
    const res = await execute(args, { stdinData: prompt, timeoutMs, signal, cwd: directory, onStdoutLine });
    // What Core said ended the turn (the stream's error event), carried on the error as fields: the reviewer tells a
    // provider that kept failing and thinking that used the whole answer allowance from any other failure by them,
    // not by reading the message.
    const hostError = () => (terminalError ? {
      hostErrorType: typeof terminalError.type === "string" ? terminalError.type : "host.execution",
      hostErrorStatus: Number.isInteger(terminalError.status) ? terminalError.status : null,
      hostErrorMessage: typeof terminalError.message === "string" ? terminalError.message.slice(0, 600) : "" } : {});
    if (res.code !== 0) {
      throw Object.assign(new Error(`Reviewer execution failed (exit ${res.code}): ${failureProjection(res, sessionID, terminalError)}`), hostError());
    }
    // A run that printed an error event and still exited 0 is a failed turn too (Core 5.54-safe exits 1; a wrapper
    // that pipes the run's output can hide that), unless the pass had already written its verdict line.
    if (terminalError && !/REVIEW_VERDICT\s*:/.test(text)) {
      throw Object.assign(new Error(`Reviewer execution failed (host error): ${failureProjection(res, sessionID, terminalError)}`), hostError());
    }
  } catch (cause) {
    const error = cause instanceof Error ? cause : new Error(String(cause));
    // What the run had produced when it ended: a pass stopped after its verdict line keeps it (reviewer.js). Not
    // enumerable, so a logged error never carries the reviewer's text.
    for (const [key, value] of [["partialText", text], ["partialTools", [...tools]], ["partialReasoning", [...reasoning]]]) {
      try { Object.defineProperty(error, key, { value, enumerable: false, configurable: true, writable: true }); } catch { /* a frozen error keeps nothing */ }
    }
    if (runDispatched) {
      // Killing the local CLI does not interrupt the background server's turn.
      // Cleanup is bounded and deliberately does not inherit an aborted signal.
      const cleanup = { sessionID, interrupted: null, idleConfirmed: false, errors: [] };
      try {
        const result = await sessionOperation("interrupt");
        const receipt = JSON.parse(result.stdout);
        if (typeof receipt?.interrupted !== "boolean") throw new Error("invalid reviewer session interrupt receipt");
        cleanup.interrupted = receipt.interrupted;
      } catch (cleanupError) {
        cleanup.errors.push(`interrupt: ${cleanupError instanceof Error ? cleanupError.message : String(cleanupError)}`);
      }
      // interrupted:false can mean already idle. The wait confirms the remote
      // session settled, including when interrupt itself returned an error.
      try {
        await sessionOperation("wait");
        cleanup.idleConfirmed = true;
      } catch (cleanupError) {
        cleanup.errors.push(`wait: ${cleanupError instanceof Error ? cleanupError.message : String(cleanupError)}`);
      }
      error.cleanup = cleanup;
      if (cleanup.errors.length > 0) error.message += `; reviewer cleanup failed: ${cleanup.errors.join("; ")}; idleConfirmed=${cleanup.idleConfirmed}`;
    }
    throw error;
  } finally {
    liveClosed = true;
    if (liveTimer) clearTimeout(liveTimer);
    await liveWrites;
    if (livePath) {
      await fs.rm(livePath, { force: true }).catch(() => {});
    }
  }

  for (const ev of events) {
    if (ev.part?.content && Array.isArray(ev.part.content)) {
      for (const item of ev.part.content) {
        if (item.type === "reasoning" && item.text && !reasoning.some((r) => r.text === item.text)) {
          reasoning.push({ text: item.text, time: item.time ?? null });
        }
      }
    }
  }

  return {
    text: text.trim(),
    reasoning,
    tools,
    events,
    steps,
  };
}

/**
 * The last model step of a host session as the provider reported it: {prompt, output, reasoning, messageID}, or
 * null. The session's own token counters are lifetime sums, and their `input` is the uncached part only (316 tokens
 * for a conversation whose last request held 906,386); the last assistant message says how big the next request is.
 */
export async function getHostLastStep(sessionID, { directory = null, timeoutMs = DEFAULT_HOST_TIMEOUT_MS, execute = execOpencode } = {}) {
  if (!sessionID || typeof sessionID !== "string") return null;
  try {
    // Newest assistant messages first; the newest may still be streaming and carry no usage yet.
    const res = await execute(["api", "v2.message.list", "--param", `sessionID=${sessionID}`, "--param", "type=assistant",
      "--param", "limit=5", "--param", "order=desc"], { cwd: directory, timeoutMs });
    if (res.code !== 0) return null;
    const parsed = JSON.parse(res.stdout);
    const messages = Array.isArray(parsed?.data) ? parsed.data : [];
    const last = messages.find((message) => message?.type === "assistant" && message.tokens && typeof message.tokens === "object");
    if (!last) return null;
    const cache = last.tokens.cache && typeof last.tokens.cache === "object" ? last.tokens.cache : {};
    const n = (value) => (Number.isFinite(value) && value > 0 ? Math.floor(value) : 0);
    return { prompt: n(last.tokens.input) + n(cache.read) + n(cache.write), output: n(last.tokens.output), reasoning: n(last.tokens.reasoning),
      messageID: typeof last.id === "string" ? last.id : null };
  } catch {
    return null;
  }
}

/**
 * Save session mapping to disk.
 */
const mappingWrites = new Map();
export function saveSessionMapping(workerSessionID, data, customDir = null) {
  if (data.deleted) return Promise.resolve(null);
  const dir = getSessionStorageDir(customDir);
  const filePath = path.join(dir, `${workerSessionID}.json`);
  // Capture at invocation and serialize renames: an older fire-and-forget
  // recordRound write must never overwrite the awaited obligation write.
  const payload = JSON.stringify({
    workerSessionID, reviewerSessionID: data.reviewerSessionID,
    model: data.model ?? data.reviewerModel, agent: data.agent ?? data.reviewerAgent,
    directory: data.directory, rounds: data.rounds ?? [], attempts: data.attempts ?? [],
    currentRound: data.currentRound ?? data.rounds?.length ?? 0,
    reviewObligation: data.reviewObligation ?? null,
    campaignObjective: data.campaignObjective ?? null,
    hostGeneration: data.hostGeneration ?? 1,
    hostUsageAnchor: data.hostUsageAnchor ?? null,
    hostLastPressure: data.hostLastPressure ?? null,
    hostRotations: data.hostRotations ?? [],
    // Reviewer v2 campaign state (findings across rounds, the loop, the reviewed files' hashes at the last round)
    ...(data.ledger ? { ledger: data.ledger } : {}),
    ...(data.loop ? { loop: data.loop } : {}),
    ...(data.changeSnapshot ? { changeSnapshot: data.changeSnapshot } : {}),
    ...(data.hostLastStep ? { hostLastStep: data.hostLastStep } : {}),
    // Reviewer v3: the tier an escalated round leaves as the floor of later rounds, and the last round's credential
    ...(data.tierFloor ? { tierFloor: data.tierFloor } : {}),
    ...(data.credential ? { credential: data.credential } : {}),
    createdAt: data.createdAt ?? Date.now(), updatedAt: Date.now(),
  }, null, 2);
  const previous = mappingWrites.get(filePath) ?? Promise.resolve();
  const writing = previous.catch(() => {}).then(async () => {
    let tmpPath;
    try {
      await fs.mkdir(dir, { recursive: true });
      tmpPath = path.join(dir, `.${workerSessionID}.${Date.now()}.${Math.random().toString(36).slice(2, 8)}.tmp`);
      const file = await fs.open(tmpPath, "wx", 0o600);
      try { await file.writeFile(payload, "utf8"); await file.sync(); } finally { await file.close(); }
      await fs.rename(tmpPath, filePath);
      const directory = await fs.open(dir, "r");
      try { await directory.sync(); } finally { await directory.close(); }
      return filePath;
    } catch {
      if (tmpPath) await fs.unlink(tmpPath).catch(() => {});
      return null;
    }
  });
  mappingWrites.set(filePath, writing);
  writing.finally(() => { if (mappingWrites.get(filePath) === writing) mappingWrites.delete(filePath); });
  return writing;
}

/**
 * Load session mapping from disk.
 */
export async function loadSessionMapping(workerSessionID, customDir = null, { strict = false } = {}) {
  try {
    const dir = getSessionStorageDir(customDir);
    const filePath = path.join(dir, `${workerSessionID}.json`);
    const content = await fs.readFile(filePath, "utf8");
    const parsed = JSON.parse(content);
    return {
      ...parsed,
      reviewerModel: parsed.reviewerModel ?? parsed.model,
      reviewerAgent: parsed.reviewerAgent ?? parsed.agent,
    };
  } catch (error) {
    if (strict && error.code !== "ENOENT") throw error;
    return null;
  }
}

/**
 * Remove session mapping from disk.
 */
export async function removeSessionMapping(workerSessionID, customDir = null) {
  try {
    const dir = getSessionStorageDir(customDir);
    const filePath = path.join(dir, `${workerSessionID}.json`);
    await (mappingWrites.get(filePath) ?? Promise.resolve());
    await fs.unlink(filePath);
    return true;
  } catch {
    return false;
  }
}
