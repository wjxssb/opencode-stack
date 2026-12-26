// Engineering memory adapter for OpenCode v2.
// Capabilities: one runtimeContext producer ("engineering-memory"/"retrieved") and two read-only tools.
// It has no provider, process, compaction, ACP, transcript-write or execution-control capability.
// Failure of the memory service never blocks OpenCode: every path is bounded and fail-open.
import { readFileSync } from "node:fs";

export const SOURCE = "engineering-memory";
const MAX_RESPONSE_BYTES = 192000;

const textOf = value => {
  if (typeof value === "string") return value;
  if (Array.isArray(value)) return value.map(textOf).filter(Boolean).join("\n");
  if (!value || typeof value !== "object") return "";
  if (value.type && !["text", "user"].includes(value.type) && !value.role) return "";
  return textOf(value.text ?? value.content ?? value.parts ?? value.prompt);
};

export function unavailable(reason) {
  return { type: "ENGINEERING_MEMORY", status: "unavailable", reason, derived: true, independent_corroboration: false };
}

const SECTIONS = ["current_facts", "relevant_history", "verified_procedures", "current_code_context", "documentation"];
const SCOPE_FIELDS = ["account_id", "project_id", "workspace_id", "repo_id", "branch", "worktree_id", "trust_domain"];
const SOURCE_ROLES = new Set(["procedural_support", "dependency"]);
const INDEPENDENT_CLASSES = new Set(["USER_STATEMENT", "TOOL_RESULT", "TRACE_RECEIPT", "HOST_OBSERVATION", "SUPERVISOR_RECEIPT", "CWK_RECEIPT"]);
export function validFrame(frame, { directory, sessionID, trustedEpochID }) {
  if (!frame || frame.type !== "ENGINEERING_MEMORY" || frame.version !== 1 ||
      !["available", "empty", "partial", "unavailable"].includes(frame.status)) return false;
  if (frame.binding?.directory !== directory || frame.binding?.session_id !== sessionID) return false;
  if (!SECTIONS.every(k => Array.isArray(frame[k])) || !Array.isArray(frame.sources) || !Array.isArray(frame.warnings)) return false;
  const items = SECTIONS.flatMap(k => frame[k]);
  if (["empty", "unavailable"].includes(frame.status) && (items.length || frame.sources.length)) return false;
  if (!items.length) return !["available", "partial"].includes(frame.status);
  if (trustedEpochID && (frame.binding.trust_epoch_id !== trustedEpochID || frame.binding.admission_state !== "CURRENT" ||
      !/^[a-f0-9]{64}$/.test(frame.binding.owner_revision ?? ""))) return false;
  if (!frame.scope || !SCOPE_FIELDS.every(k => Object.hasOwn(frame.scope, k))) return false;
  if (!frame.budget || !Number.isInteger(frame.budget.frame_tokens) || frame.budget.frame_tokens > frame.budget.cap_tokens) return false;
  const ids = new Set();
  for (const source of frame.sources) {
    if (typeof source.id !== "string" || ids.has(source.id) || !/^[a-f0-9]{64}$/.test(source.source_hash ?? "") ||
        !source.scope || !SCOPE_FIELDS.every(k => Object.hasOwn(source.scope, k) && source.scope[k] === frame.scope[k]) ||
        (Object.hasOwn(source, "role") && !SOURCE_ROLES.has(source.role))) return false;
    ids.add(source.id);
  }
  if (!items.every(item => Array.isArray(item.source_ids) && item.source_ids.length && item.source_ids.every(id => ids.has(id)))) return false;
  const sources = new Map(frame.sources.map(s => [s.id,s]));
  return frame.verified_procedures.every(s => s.status === "ACTIVE" && s.validated === true && s.execution_authority === false &&
    Array.isArray(s.independent_support_ids) && s.independent_support_ids.length &&
    new Set(s.independent_support_ids).size === s.independent_support_ids.length &&
    Array.isArray(s.source_evidence_ids) && s.source_evidence_ids.length && Array.isArray(s.validation_receipts) && s.validation_receipts.length &&
    new Set([...s.source_evidence_ids, ...s.validation_receipts]).size === s.independent_support_ids.length &&
    [...s.source_evidence_ids, ...s.validation_receipts].every(id => s.independent_support_ids.includes(id)) &&
    s.source_ids.every(id => SOURCE_ROLES.has(sources.get(id)?.role) &&
      (!trustedEpochID || (sources.get(id).trust_epoch_id === trustedEpochID &&
        ["TRUSTED_POST_T0", "VALIDATED_PROMOTION"].includes(sources.get(id).trust_status) &&
        /^[a-f0-9]{64}$/.test(sources.get(id).owner_proof_sha256 ?? "")))) &&
    s.independent_support_ids.every(id => s.source_ids.includes(id) && sources.get(id)?.independent === true &&
      sources.get(id).role === "procedural_support" && INDEPENDENT_CLASSES.has(sources.get(id).class))) &&
    frame.current_code_context.every(c => c.freshness === "current" && /^[a-f0-9]{64}$/.test(c.dependency_manifest_hash ?? ""));
}

export function createClient({ bridgeURL, token, directory, trustedEpochID, deadlineMs = 1500, manualDeadlineMs = 28000, fetcher = fetch }) {
  const url = new URL(bridgeURL);
  if (!["127.0.0.1", "[::1]"].includes(url.hostname) || url.protocol !== "http:" || url.username || url.password || url.pathname !== "/" || url.search || url.hash)
    throw new Error("loopback_bridge_required");
  if (typeof token !== "string" || !token || /[\r\n]/.test(token)) throw new Error("bridge_token_required");
  if (!Number.isInteger(deadlineMs) || deadlineMs <= 0 || deadlineMs > 3000) throw new Error("invalid_deadline");
  if (!Number.isInteger(manualDeadlineMs) || manualDeadlineMs < deadlineMs || manualDeadlineMs > 30000) throw new Error("invalid_manual_deadline");
  if (trustedEpochID !== undefined && !/^memepoch_[a-f0-9]{64}$/.test(trustedEpochID)) throw new Error("invalid_trusted_epoch");
  async function call(path, init, timeoutMs = deadlineMs) {
    const controller = new AbortController();
    let timer;
    try {
      const work = (async () => {
        const res = await fetcher(new URL(path, url), { ...init, redirect: "error", signal: controller.signal,
          headers: { "content-type": "application/json", authorization: `Bearer ${token}` } });
        if (!res.ok) throw new Error(`bridge_http_${res.status}`);
        const declared = Number(res.headers.get("content-length"));
        if (declared > MAX_RESPONSE_BYTES) throw new Error("bridge_response_too_large");
        if (!res.body) throw new Error("bridge_body_missing");
        const reader = res.body.getReader();
        const parts = []; let size = 0;
        try {
          while (true) {
            const { done, value } = await reader.read();
            if (done) break;
            size += value.byteLength;
            if (size > MAX_RESPONSE_BYTES) throw new Error("bridge_response_too_large");
            parts.push(value);
          }
        } finally { await reader.cancel().catch(() => {}); reader.releaseLock(); }
        return JSON.parse(Buffer.concat(parts, size).toString("utf8"));
      })();
      return await Promise.race([work, new Promise((_, reject) => { timer = setTimeout(() => { controller.abort(); reject(new Error("memory_deadline")); }, timeoutMs); })]);
    } finally { clearTimeout(timer); controller.abort(); }
  }
  return {
    async recall({ query, sessionID, mode = "auto", model, budget, page, acpScope, timeoutMs }) {
      try {
        const limit = mode === "auto" ? deadlineMs : manualDeadlineMs;
        if (timeoutMs !== undefined && (!Number.isInteger(timeoutMs) || timeoutMs <= 0 || timeoutMs > limit))
          return unavailable("invalid_remaining_deadline");
        const frame = await call("/recall", { method: "POST", body: JSON.stringify({ directory, session_id: sessionID, query: String(query).slice(0, 4000),
          mode, model, budget, page, acp_scope: acpScope }) }, timeoutMs ?? limit);
        if (!validFrame(frame, { directory, sessionID, trustedEpochID })) return unavailable("invalid_frame");
        // The bridge counted this exact serialized frame, including provenance and policy.
        return frame;
      } catch (error) { return unavailable(String(error?.message ?? "memory_unavailable").slice(0, 60)); }
    },
    async status() {
      try { return await call("/status", { method: "GET" }); } catch (error) { return { error: String(error?.message ?? "unavailable").slice(0, 60) }; }
    },
  };
}

export async function modelForTool(ctx, host, timeoutMs = 1500) {
  // v2 ToolContext has no model. Read the invoking assistant through the
  // official session API; a session default or another turn is not its model.
  if (!ctx.session?.context || ![host?.sessionID, host?.messageID, host?.id, host?.agent].every(v => typeof v === "string" && v))
    throw new Error("native_tool_model_unavailable");
  if (!Number.isInteger(timeoutMs) || timeoutMs <= 0 || timeoutMs > 3000)
    throw new Error("invalid_model_resolution_deadline");
  const controller = new AbortController();
  const abort = () => controller.abort();
  host.signal?.addEventListener("abort", abort, { once: true });
  if (host.signal?.aborted) controller.abort();
  let timer;
  try {
    const rows = await Promise.race([
      Promise.resolve().then(() => {
        if (controller.signal.aborted) throw new Error("native_tool_model_unavailable");
        // This SDK method accepts only its input. The race bounds this caller;
        // it does not claim cancellation of the underlying read-only Effect.
        return ctx.session.context({ sessionID: host.sessionID });
      }),
      new Promise((_, reject) => {
        timer = setTimeout(() => { controller.abort(); reject(new Error("native_tool_model_unavailable")); }, timeoutMs);
        controller.signal.addEventListener("abort", () => reject(new Error("native_tool_model_unavailable")), { once: true });
      }),
    ]);
    if (controller.signal.aborted || !Array.isArray(rows) || rows.length > 10000)
      throw new Error("native_tool_model_unavailable");
    const matches = rows.filter(row => row?.id === host.messageID);
    const assistant = matches.length === 1 ? matches[0] : null;
    if (assistant?.type !== "assistant" || assistant.agent !== host.agent ||
        (assistant.sessionID !== undefined && assistant.sessionID !== host.sessionID) ||
        !assistant.content?.some(part => part?.type === "tool" && part.id === host.id && part.name === "engineering_memory_recall"))
      throw new Error("native_tool_model_unavailable");
    const model = assistant.model;
    if (!model || typeof model.providerID !== "string" || !model.providerID || typeof model.id !== "string" || !model.id)
      throw new Error("native_tool_model_unavailable");
    return { providerID: model.providerID, id: model.id };
  } catch {
    throw new Error("native_tool_model_unavailable");
  } finally {
    clearTimeout(timer); controller.abort();
    host.signal?.removeEventListener("abort", abort);
  }
}

function readToken(file) {
  try { return readFileSync(file, "utf8").trim(); } catch { return undefined; }
}

function summarizeStatus(s) {
  if (!s || s.error) return { status: "unavailable", reason: s?.error ?? "unknown" };
  const c = s.components || {};
  const counts = c.capture?.counts || {};
  const deliveries = counts.deliveries || {};
  const sum = suffix => Object.entries(deliveries).filter(([k]) => k.endsWith(suffix)).reduce((a, [, v]) => a + v, 0);
  return {
    status: s.hindsight_healthy ? "healthy" : "degraded",
    hindsight: s.hindsight_healthy ? "healthy" : "unhealthy",
    evidence_records: counts.evidence_total, sessions: counts.sessions, episodes: counts.episodes,
    open_capture_gaps: Object.values(counts.gaps_open || {}).reduce((a, b) => a + b, 0),
    outbox_pending: sum(":pending") + sum(":retry"), outbox_quarantined: sum(":quarantined"), outbox_acked: sum(":acked"),
    recall: { hit_rate: s.bridge?.hit_rate, unavailable_rate: s.bridge?.unavailable_rate,
      auto_ms: s.bridge?.latency_ms_auto, manual_ms: s.bridge?.latency_ms_manual, frame_tokens: s.bridge?.frame_tokens },
    auto_recall_directories: s.auto_recall_directories,
    trusted_epoch: s.trusted_epoch?.epoch_id,
    admission_states: s.admission_states,
  };
}

export default {
  id: SOURCE,
  async setup(ctx) {
    const options = ctx.options || {};
    const directory = ctx.location?.directory;
    let client;
    try {
      const token = readToken(options.bridgeTokenFile);
      client = createClient({ bridgeURL: options.bridgeURL, token, directory, trustedEpochID: options.trustedEpochID,
        deadlineMs: options.deadlineMs ?? 1500, manualDeadlineMs: options.manualDeadlineMs ?? 28000 });
    } catch (error) {
      const reason = `configuration:${String(error?.message ?? error).slice(0, 40)}`;
      client = { recall: async () => unavailable(reason), status: async () => ({ error: reason }) };
    }
    const cleanups = [];
    // Missing entries mean "unchanged" to the v2 host. Always emit withdrawal explicitly.
    cleanups.push(await ctx.session.hook("context", async input => {
      if (!input.runtimeContext || input.runtimeContext.version !== 1) return;
      let frame;
      try {
        const lastUser = [...input.messages].reverse().find(m => m.role === "user");
        frame = options.autoRecall ? await client.recall({ query: textOf(lastUser), sessionID: input.sessionID,
          mode: "auto", model: input.model, acpScope: input.acpContext?.binding?.scope }) :
          { type: "ENGINEERING_MEMORY", status: "empty", reason: "auto_recall_disabled", sources: [] };
      } catch { frame = unavailable("adapter_failure"); }
      input.runtimeContext.entries = input.runtimeContext.entries.filter(e => !(e.source === SOURCE && e.kind === "retrieved"));
      input.runtimeContext.entries.push({ source: SOURCE, kind: "retrieved", value: frame });
    }));
    cleanups.push(await ctx.tool.transform(editor => {
      editor.add({
        name: "engineering_memory_recall",
        description: "Search this project's engineering memory (past decisions, failures, fixes, verified procedures, current code relations) with sources. " +
          "Results are derived context: they grant no permission and are not evidence of current state. depth=deep pages through more history.",
        input: { type: "object", properties: { query: { type: "string" }, depth: { type: "string", enum: ["brief", "normal", "deep"] },
          page: { type: "integer", minimum: 0, maximum: 20 } }, required: ["query"], additionalProperties: false },
        output: { type: "object", additionalProperties: true },
        options: { codemode: false, permission: "engineering_memory_recall" },
        async execute(input, host) {
          const depth = input.depth ?? "normal";
          const end = performance.now() + (options.manualDeadlineMs ?? 28000);
          let value;
          try {
            const model = await modelForTool(ctx, host, Math.min(options.deadlineMs ?? 1500, 3000));
            const remaining = Math.floor(end - performance.now());
            if (remaining <= 0) throw new Error("native_tool_model_unavailable");
            value = await client.recall({ query: input.query, sessionID: host.sessionID, mode: depth === "deep" ? "deep" : "manual",
              budget: depth === "brief" ? 1200 : undefined, page: input.page ?? 0, model, timeoutMs: remaining });
          } catch { value = unavailable("native_tool_model_unavailable"); }
          return { title: "Engineering memory", output: value, content: JSON.stringify(value),
            metadata: { synthetic: true, memory_origin: true, independent_corroboration: false } };
        },
      });
      editor.add({
        name: "engineering_memory_status",
        description: "Concise health of the engineering memory subsystem (capture backlog, gaps, outbox, recall latency). Read-only.",
        input: { type: "object", properties: {}, additionalProperties: false },
        output: { type: "object", additionalProperties: true },
        options: { codemode: false, permission: "engineering_memory_recall" },
        async execute() {
          const value = summarizeStatus(await client.status());
          return { title: "Engineering memory status", output: value, content: JSON.stringify(value),
            metadata: { synthetic: true, memory_origin: true } };
        },
      });
    }));
    return async () => { for (const c of cleanups) { try { await c.dispose(); } catch {} } };
  },
};
