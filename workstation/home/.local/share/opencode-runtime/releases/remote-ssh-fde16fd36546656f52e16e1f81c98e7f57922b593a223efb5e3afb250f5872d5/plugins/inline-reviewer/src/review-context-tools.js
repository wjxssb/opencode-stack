// Reviewer-only, read-only Worker-session retrieval tools (R5.3.1 §7).
//
// `review_context_search` and `review_context_expand` give the persistent
// Reviewer searchable access to the BOUND Worker session's retained
// host-visible transcript, including retained pre-compaction records,
// without copying the whole transcript into every review prompt.
//
// Boundary rules (user directive §7/§22):
//   - The tools carry NO session argument the model could set. The worker
//     session is derived from the CALLING session's reviewer binding.
//   - Only reviewer sessions may execute them; every other caller gets a
//     deterministic refusal (and the execution gate denies them earlier
//     still — defense in depth).
//   - Text/structure search only: no keyword intent classification, no
//     semantic ranking. Snippets are exact excerpts.
//   - Only host-visible content is returned: user/assistant text,
//     provider-public reasoning parts, and tool calls/results. Hidden
//     chain-of-thought is never synthesized or inferred.
//
// These tools do not duplicate the opencode-trace store: they read the
// live bound Worker session; the reviewer keeps using trace_* tools for
// durable cross-session history.

import { createHash } from "node:crypto";
import { normalizeContent, isUserMessage, extractUserMessages } from "./context-pack.js";

export const REVIEW_CONTEXT_SEARCH_TOOL = "review_context_search";
export const REVIEW_CONTEXT_EXPAND_TOOL = "review_context_expand";

const DEFAULT_SEARCH_LIMIT = 10;
const MAX_SEARCH_LIMIT = 50;
const SNIPPET_RADIUS = 120;
const EXPAND_TEXT_BUDGET = 8000;
const RESPONSE_BYTE_BUDGET = 24000;
const MAX_QUERY_CHARACTERS = 4096;
const revisionOf = (value) => createHash("sha256").update(JSON.stringify(value)).digest("hex");
const offsetOf = (value) => Number.isSafeInteger(value) && value >= 0 ? value : 0;

// Search individual recorded fields. Joining fields can fabricate a match
// across unrelated parts; coercing objects drops native structured errors.
function searchableFields(value, path = "", out = []) {
  if (typeof value === "string") out.push({ path, text: value });
  else if (typeof value === "number" || typeof value === "boolean") out.push({ path, text: JSON.stringify(value) });
  else if (Array.isArray(value)) value.forEach((item, index) => searchableFields(item, `${path}[${index}]`, out));
  else if (isPlainObject(value)) {
    for (const [key, item] of Object.entries(value)) searchableFields(item, path ? `${path}.${key}` : key, out);
  }
  return out;
}

function invalidPageArgs(args) {
  if (args.offset !== undefined && (!Number.isSafeInteger(args.offset) || args.offset < 0)) return "offset must be a non-negative integer";
  if (args.revision !== undefined && typeof args.revision !== "string") return "revision must be a string";
  return null;
}

function userProvenance(message, bounded = false) {
  const user = extractUserMessages([message])[0];
  const provenance = user?.provenance ?? null;
  return { origin: user?.origin ?? "unverified-native-user",
    provenance: bounded && Buffer.byteLength(JSON.stringify(provenance), "utf8") > 2048
      ? { omitted: true, note: "provenance exceeds search excerpt budget; retrieve the exact message with review_context_expand" }
      : provenance };
}

function isPlainObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function firstStringOf(obj, keys) {
  if (!isPlainObject(obj)) return null;
  for (const key of keys) {
    const value = obj[key];
    if (typeof value === "string" && value.length > 0) return value;
  }
  return null;
}

function messageIDOf(message) {
  return firstStringOf(message, ["id", "messageID", "messageId", "message_id"]);
}

function timestampOf(message) {
  if (!isPlainObject(message)) return null;
  return (
    message.timestamp ??
    (isPlainObject(message.time) ? message.time.created : message.time) ??
    message.createdAt ??
    null
  );
}

function typeOf(message) {
  return typeof message?.type === "string" ? message.type : null;
}

function roleOf(message) {
  if (isUserMessage(message)) return "user";
  if (isPlainObject(message)) {
    if (message.type === "assistant" || message.role === "assistant") {
      const content = contentPartsOf(message);
      if (content.some((p) => isPlainObject(p) && p.type === "tool")) return "tool";
      return "assistant";
    }
  }
  return "other";
}

function contentPartsOf(message) {
  if (!isPlainObject(message)) return [];
  if (Array.isArray(message.content)) return message.content;
  if (Array.isArray(message.parts)) return message.parts;
  if (isPlainObject(message.info) && Array.isArray(message.info.parts)) return message.info.parts;
  return [];
}

function toolPartsOf(message) {
  return contentPartsOf(message).filter(
    (part) => isPlainObject(part) && part.type === "tool",
  );
}

/** Bounded exact excerpt around the first case-insensitive match. */
function excerptAround(text, query) {
  const haystack = text;
  const index = haystack.toLowerCase().indexOf(query.toLowerCase());
  if (index === -1) {
    return haystack.slice(0, SNIPPET_RADIUS * 2) + (haystack.length > SNIPPET_RADIUS * 2 ? "…" : "");
  }
  const start = Math.max(0, index - SNIPPET_RADIUS);
  const end = Math.min(haystack.length, start + SNIPPET_RADIUS * 2);
  return (
    (start > 0 ? "…" : "") +
    haystack.slice(start, end) +
    (end < haystack.length ? "…" : "")
  );
}

/**
 * Create the two reviewer-only context tools.
 *
 * @param {object} deps
 * @param {(sessionID: string) => boolean} deps.isReviewerSession
 *   identity check from the trusted session registry
 * @param {(reviewerSessionID: string) => Promise<string | null>} deps.resolveWorkerSession
 *   reverse binding lookup (reviewer session → worker session)
 * @param {(workerSessionID: string) => Promise<unknown[] | null>} deps.getSessionContext
 *   host-visible transcript loader for the worker session
 * @param {Function} [deps.logger]
 * @returns {{ search: object, expand: object }} native tool definitions
 */
export function createReviewContextTools({ isReviewerSession, resolveWorkerSession, getSessionContext, logger } = {}) {
  if (typeof isReviewerSession !== "function") {
    throw new TypeError("review context tools require isReviewerSession()");
  }
  if (typeof resolveWorkerSession !== "function") {
    throw new TypeError("review context tools require resolveWorkerSession()");
  }
  if (typeof getSessionContext !== "function") {
    throw new TypeError("review context tools require getSessionContext()");
  }
  const log = typeof logger === "function" ? logger : null;

  function callingSessionID(context) {
    const c = isPlainObject(context) ? context : {};
    return (
      firstStringOf(c, ["sessionID", "sessionId", "session_id"]) ??
      firstStringOf(c.session, ["id", "sessionID"])
    );
  }

  /**
   * Resolve the bound worker transcript for a calling context, or a
   * structured refusal string.
   */
  async function boundTranscript(context) {
    const caller = callingSessionID(context);
    if (typeof caller !== "string" || !isReviewerSession(caller)) {
      return {
        refused: "review_context tools are available only to the bound reviewer session.",
      };
    }
    const workerSessionID = await resolveWorkerSession(caller);
    if (typeof workerSessionID !== "string" || workerSessionID.length === 0) {
      return {
        refused: "no worker session is currently bound to this reviewer session.",
      };
    }
    let messages;
    try { messages = await getSessionContext(workerSessionID); }
    catch { return { refused: `worker session ${workerSessionID} transcript retrieval failed; coverage is unavailable, not empty.` }; }
    if (!Array.isArray(messages)) {
      return {
        refused: `worker session ${workerSessionID} context is unavailable right now.`,
      };
    }
    return { workerSessionID, messages };
  }

  const search = {
    name: REVIEW_CONTEXT_SEARCH_TOOL,
    description:
      "Browse or search the bound worker session's retained host-visible transcript, including retained pre-compaction records. Omit query to list every retained message in order. " +
      "Text search only; use next_offset and revision to page, then review_context_expand for exact content. Trace recordings may contain events absent from this transcript.",
    args: {
      offset: { type: "number", description: "Result offset from next_offset; default 0", optional: true },
      revision: { type: "string", description: "Revision from the first page; required when offset > 0", optional: true },
      query: {
        type: "string",
        description: "Optional text to search for (case-insensitive substring); empty lists all messages",
        optional: true,
      },
      roles: {
        type: "array",
        description: 'Optional role filter: any of "user", "assistant", "tool", "other"',
        optional: true,
      },
      limit: {
        type: "number",
        description: "Maximum results (default 10, max 50)",
        optional: true,
      },
    },
    input: {
      type: "object",
      properties: {
        offset: { type: "number" },
        revision: { type: "string" },
        query: { type: "string" },
        roles: { type: "array", items: { type: "string", enum: ["user", "assistant", "tool", "other"] } },
        limit: { type: "number" },
      },
      required: [],
      additionalProperties: false,
    },
    async execute(rawArgs, context) {
      const args = isPlainObject(rawArgs) ? rawArgs : {};
      const query = typeof args.query === "string" ? args.query : "";
      const roles = Array.isArray(args.roles)
        ? [...new Set(args.roles.filter((r) => typeof r === "string"))].sort()
        : [];
      const invalid = invalidPageArgs(args)
        ?? (query.length > MAX_QUERY_CHARACTERS ? `query exceeds ${MAX_QUERY_CHARACTERS} characters; use a shorter exact substring` : null)
        ?? (roles.some(role => !["user", "assistant", "tool", "other"].includes(role)) ? "unknown role filter" : null);
      if (invalid) return { title: "review_context_search", output: JSON.stringify({ error: "invalid_arguments", reason: invalid }) };
      const limitRaw = Number(args.limit);
      const limit = Number.isFinite(limitRaw) && limitRaw > 0
        ? Math.min(Math.floor(limitRaw), MAX_SEARCH_LIMIT)
        : DEFAULT_SEARCH_LIMIT;

      const bound = await boundTranscript(context);
      if (bound.refused) {
        return { title: "review_context_search", output: bound.refused };
      }

      const revision = revisionOf({ workerSessionID: bound.workerSessionID, query, roles, messages: bound.messages });
      const offset = offsetOf(args.offset);
      if ((offset > 0 || args.revision) && args.revision !== revision) {
        return { title: "review_context_search", output: JSON.stringify({ error: "transcript_changed_or_revision_missing", restart_offset: 0, revision }) };
      }
      const matches = [];
      for (let order = 0; order < bound.messages.length; order += 1) {
        const message = bound.messages[order];
        if (!isPlainObject(message)) continue;
        const role = roleOf(message);
        const messageRoles = role === "tool" ? ["assistant", "tool"] : [role];
        if (roles.length > 0 && !roles.some(role => messageRoles.includes(role))) continue;

        // Searchable text: visible message text plus tool call names,
        // inputs, and outputs (exact strings, mechanical concatenation).
        const fields = searchableFields(message);
        const matched = query
          ? fields.find(field => field.text.toLowerCase().includes(query.toLowerCase()))
          : fields.find(field => /(?:^|\.)(?:text|summary|recent)$/.test(field.path)) ?? fields[0];
        if (query && !matched) continue;
        matches.push({
          messageID: messageIDOf(message),
          expandable: messageIDOf(message) !== null,
          role,
          roles: messageRoles,
          ...(role === "user" ? userProvenance(message, true) : {}),
          order,
          timestamp: timestampOf(message),
          partTypes: [...new Set(contentPartsOf(message)
            .map((part) => (isPlainObject(part) ? part.type : null))
            .filter((t) => typeof t === "string"))],
          matchedField: matched?.path ?? null,
          snippet: excerptAround(matched?.text ?? "", query),
        });
      }

      const results = matches.slice(offset, offset + limit);
      const payload = {
        workerSessionID: bound.workerSessionID,
        query,
        roles,
        total: matches.length,
        returned: results.length,
        revision,
        offset,
        next_offset: null,
        truncated: false,
        results,
        note: "Case-insensitive substring search within individual recorded fields of the retained host transcript; excerpts preserve whitespace. Role filters overlap for assistant messages with tools. Not the full provider request. Use review_context_expand for exact records; records lacking an ID are explicitly not expandable.",
      };
      // Keep every page below the host's output byte limit, including large
      // Unicode filters and record metadata. Never silently truncate a page.
      while (results.length > 1 && Buffer.byteLength(JSON.stringify(payload), "utf8") > RESPONSE_BYTE_BUDGET) results.pop();
      payload.returned = results.length;
      const next = offset + results.length;
      payload.next_offset = next < matches.length ? next : null;
      payload.truncated = next < matches.length;
      if (log) log("review_context.search", { query, total: matches.length, returned: results.length });
      // The V2 host tool contract requires a result OBJECT with an `output`
      // string (plain strings fail the host's `"output" in result` check).
      return { title: "review_context_search", output: JSON.stringify(payload) };
    },
  };

  const expand = {
    name: REVIEW_CONTEXT_EXPAND_TOOL,
    description:
      "Return one exact retained host-visible message from the bound worker session: verbatim text, " +
      "provider-public reasoning parts, tool calls with inputs/outputs, and metadata. Large records return JSON content pages; continue with next_offset and revision.",
    args: {
      offset: { type: "number", description: "JSON character offset from next_offset for large messages", optional: true },
      revision: { type: "string", description: "Message revision from first page; required when offset > 0", optional: true },
      messageID: {
        type: "string",
        description: "messageID from review_context_search results",
        optional: false,
      },
    },
    input: {
      type: "object",
      properties: {
        messageID: { type: "string" },
        offset: { type: "number" },
        revision: { type: "string" },
      },
      required: ["messageID"],
      additionalProperties: false,
    },
    async execute(rawArgs, context) {
      const args = isPlainObject(rawArgs) ? rawArgs : {};
      const invalid = invalidPageArgs(args);
      if (invalid) return { title: "review_context_expand", output: JSON.stringify({ error: "invalid_arguments", reason: invalid }) };
      const messageID = typeof args.messageID === "string" ? args.messageID.trim() : "";
      if (!messageID) {
        return { title: "review_context_expand", output: "messageID is required: take it from review_context_search results." };
      }

      const bound = await boundTranscript(context);
      if (bound.refused) {
        return { title: "review_context_expand", output: bound.refused };
      }

      const index = bound.messages.findIndex(
        (message) => messageIDOf(message) === messageID,
      );
      if (index === -1) {
        return {
          title: "review_context_expand",
          output: `message ${messageID} was not found in the retained bound worker session transcript. Trace recordings may still contain related events; use trace_find and trace_expand.`,
        };
      }
      const message = bound.messages[index];
      const revision = revisionOf(message);
      const offset = offsetOf(args.offset);
      if ((offset > 0 || args.revision) && args.revision !== revision) {
        return { title: "review_context_expand", output: JSON.stringify({ error: "message_changed_or_revision_missing", restart_offset: 0, revision }) };
      }
      const serialized = JSON.stringify(message);
      if (offset > serialized.length) return { title: "review_context_expand", output: JSON.stringify({ error: "offset_out_of_range", total_characters: serialized.length, revision }) };
      const exactPage = () => {
        const outputAt = end => JSON.stringify({
          workerSessionID: bound.workerSessionID, messageID, revision,
          format: "host-message-json", offset, total_characters: serialized.length,
          next_offset: end < serialized.length ? end : null, content: serialized.slice(offset, end),
          note: "Concatenate content pages in offset order then JSON.parse for the complete exact host message. Offsets are UTF-16 code units. Supply revision on subsequent pages.",
        });
        let end = Math.min(serialized.length, offset + EXPAND_TEXT_BUDGET);
        let output = outputAt(end);
        // The response encodes JSON inside JSON. Unicode and escaped metadata
        // can exceed the host byte limit even within the character page size.
        if (Buffer.byteLength(output, "utf8") > RESPONSE_BYTE_BUDGET) {
          let low = offset, high = end;
          while (low < high) {
            const middle = Math.ceil((low + high) / 2);
            if (Buffer.byteLength(outputAt(middle), "utf8") <= RESPONSE_BYTE_BUDGET) low = middle;
            else high = middle - 1;
          }
          end = low;
          output = outputAt(end);
        }
        if ((end === offset && offset < serialized.length) || Buffer.byteLength(output, "utf8") > RESPONSE_BYTE_BUDGET) {
          return { title: "review_context_expand", output: JSON.stringify({ error: "page_envelope_exceeds_byte_budget" }) };
        }
        return { title: "review_context_expand", output };
      };
      // Small responses include normalized fields plus the raw record. Bound
      // bytes as well as characters so Unicode duplication cannot hit host truncation.
      if (serialized.length > EXPAND_TEXT_BUDGET || Buffer.byteLength(serialized, "utf8") > 6000 || offset > 0) {
        return exactPage();
      }
      const compaction = ["compaction", "compact"].includes(message.type)
        ? { summary: typeof message.summary === "string" ? message.summary : null,
            recent: typeof message.recent === "string" ? message.recent : null, status: message.status ?? "unknown" } : null;
      const text = compaction && (compaction.summary !== null || compaction.recent !== null)
        ? [compaction.summary, compaction.recent].filter(value => typeof value === "string" && value.length > 0).join("\n\n")
        : normalizeContent(message.content ?? message.parts ?? message.text ?? null);
      const parts = contentPartsOf(message);
      const reasoning = parts
        .filter((part) => isPlainObject(part) && part.type === "reasoning" && typeof part.text === "string")
        .map((part) => part.text);
      const tools = toolPartsOf(message).map((part) => {
        const state = isPlainObject(part.state) ? part.state : {};
        return {
          name: part.name ?? null,
          callID: firstStringOf(part, ["callID", "callId", "call_id", "id"]),
          status: state.status ?? "unknown",
          input: state.input ?? null,
          output: normalizeContent(state.content ?? state.output),
          content: state.content ?? null,
          error: state.error ?? null,
          metadata: state.metadata ?? null,
        };
      });

      const payload = {
        workerSessionID: bound.workerSessionID,
        messageID,
        role: roleOf(message),
        ...(isUserMessage(message) ? userProvenance(message) : {}),
        type: typeOf(message),
        order: index,
        timestamp: timestampOf(message),
        revision,
        next_offset: null,
        raw: message,
        text,
        reasoning,
        tools,
        ...(compaction ? { compaction } : {}),
      };
      if (log) log("review_context.expand", { messageID, role: payload.role });
      // V2 host tool contract: result objects with an `output` string.
      // Compact JSON also avoids the host's independent 2,000-line limit.
      const output = JSON.stringify(payload);
      return Buffer.byteLength(output, "utf8") <= RESPONSE_BYTE_BUDGET
        ? { title: "review_context_expand", output } : exactPage();
    },
  };

  return { search, expand };
}
