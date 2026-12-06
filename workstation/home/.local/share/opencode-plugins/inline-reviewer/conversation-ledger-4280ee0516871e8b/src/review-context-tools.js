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
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { normalizeContent, isUserMessage, extractUserMessages, MEDIA_MIN_PAYLOAD, parseDataUri, isMediaPayload } from "./context-pack.js";

export const REVIEW_CONTEXT_SEARCH_TOOL = "review_context_search";
export const REVIEW_CONTEXT_EXPAND_TOOL = "review_context_expand";

const DEFAULT_SEARCH_LIMIT = 10;
const MAX_SEARCH_LIMIT = 50;
const MAX_INDEX_LIMIT = 60;

/** One line of the record's index: place, time, role, the tools a message called, its size, its id. */
function indexLine(match, message) {
  const tools = contentPartsOf(message).filter((part) => isPlainObject(part) && (part.type === "tool" || part.type === "tool-call"))
    .map((part) => part.name ?? part.tool ?? part.toolName).filter((name) => typeof name === "string");
  let chars = 0;
  try { chars = JSON.stringify(message).length; } catch { chars = 0; }
  const size = chars >= 10_000 ? `${Math.round(chars / 1000)}K chars` : `${chars} chars`;
  const tally = [...tools.reduce((map, name) => map.set(name, (map.get(name) ?? 0) + 1), new Map())].map(([name, n]) => (n > 1 ? `${name}×${n}` : name));
  return `#${match.order} ${match.at ?? "?"} ${match.role}${tally.length ? ` · ${tally.join(", ")}` : ""} · ${size} · ${match.messageID ?? "(no id: not expandable)"}`;
}
const SNIPPET_RADIUS = 120;
const EXPAND_TEXT_BUDGET = 8000;
const RESPONSE_BYTE_BUDGET = 24000;
const MAX_QUERY_CHARACTERS = 4096;
const revisionOf = (value) => createHash("sha256").update(JSON.stringify(value)).digest("hex");
const offsetOf = (value) => Number.isSafeInteger(value) && value >= 0 ? value : 0;

// Inline media in worker messages (tool screenshots as data: URIs, V2 user
// attachments and compaction recentFiles as {mime, data: <plain base64>}).
// Expand replaces each payload with a numbered stub and returns the bytes as
// real file parts on request, the way trace_expand {media:[n]} does; search
// never indexes payloads. Same per-call limits as Trace and ACP decompress.
export { MEDIA_MIN_PAYLOAD };
export const MEDIA_ITEMS_PER_CALL = 6;
export const MEDIA_BYTES_PER_CALL = 8 * 1024 * 1024;
const DATA_URI_PREFIX = /^data:[^,]*;base64,/i;
// What a reviewer whose model lacks an input can still do with a file of that kind (the host's visual and media tools)
export const WITHOUT_INPUT = {
  image: "visual_inspect on that path reports what it shows",
  pdf: "document_read gives its text and visual_observe its pages",
  audio: "visual_listen measures its levels over time and media_transcribe_audio transcribes speech",
  video: "visual_observe samples its frames with their times, visual_listen measures its soundtrack and media_transcribe_audio transcribes speech",
};
// Only these go back to the host as file parts; providers reject unknown file types.
const SENDABLE_MIME = /^(?:image\/|video\/|audio\/|application\/pdf$)/i;

/** Mirrors core MediaArchive.directory(): OPENCODE_MEDIA_ARCHIVE, else <opencode data root>/media-archive. */
export function mediaArchiveDirectory(env = process.env) {
  if (env.OPENCODE_MEDIA_ARCHIVE !== undefined) return env.OPENCODE_MEDIA_ARCHIVE;
  const data = env.OPENCODE_DATA_ROOT
    ?? path.join(env.XDG_DATA_HOME || path.join(os.homedir(), ".local", "share"), "opencode");
  return path.join(data, "media-archive");
}

// Same table as core media-archive.ts MIME_EXTENSIONS: without it audio/mpeg looks for .mpeg, finds no original, and the
// worker's archived audio and video read as not archived.
const MIME_EXTENSIONS = {
  "image/svg+xml": "svg",
  "image/x-icon": "ico",
  "image/vnd.microsoft.icon": "ico",
  "audio/mpeg": "mp3",
  "audio/mp3": "mp3",
  "audio/wav": "wav",
  "audio/wave": "wav",
  "audio/x-wav": "wav",
  "audio/vnd.wave": "wav",
  "audio/x-flac": "flac",
  "audio/mp4": "m4a",
  "audio/x-m4a": "m4a",
  "video/quicktime": "mov",
  "video/x-matroska": "mkv",
  "video/x-msvideo": "avi",
  "video/x-m4v": "m4v",
  "text/plain": "txt",
  "text/markdown": "md",
  "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
  "application/vnd.ms-powerpoint": "ppt",
};

/** Mirrors core media-archive.ts extension(mime): the table, else the lowercased subtype, alphanumerics only, at most 8 chars. */
export function mediaExtension(mime) {
  const known = typeof mime === "string" ? MIME_EXTENSIONS[mime.toLowerCase()] : undefined;
  if (known) return known;
  return (typeof mime === "string" ? mime.split("/")[1]?.replace(/[^a-z0-9]/gi, "").toLowerCase().slice(0, 8) : "") || "bin";
}

/** A media entry's stub plus its archive path, for unpaged per-response metadata only. */
const withArchive = ({ stub, archive }) => (archive ? { ...stub, archive } : stub);

/**
 * Deep-clone a host message, replacing every inline media payload with a
 * stub {type:"file", mime, name?, bytes, sha256, media:n, path}.
 * Media are numbered 1..N in one walk, so the raw record, tools[] and pages
 * built from `sanitized` share one numbering. `sanitized` is a pure function
 * of the message, so its pages stay valid under the message's revision.
 * Each media entry also carries `archive`, the archive file for these exact
 * bytes when one exists (resized history images often have none; the core's
 * adjacent "lossless original" note names that file). It depends on the
 * filesystem, so it is reported only in unpaged per-response metadata.
 */
export function collectMedia(message) {
  const media = [];
  const directory = mediaArchiveDirectory();
  const stub = (mime, payload, name, at) => {
    const bytes = Buffer.from(payload, "base64");
    const sha256 = createHash("sha256").update(bytes).digest("hex");
    const candidate = path.join(directory, `${sha256}.${mediaExtension(mime)}`);
    let archive = null;
    try { if (fs.statSync(candidate).isFile()) archive = candidate; } catch { /* not archived */ }
    const entry = { type: "file", mime, ...(name ? { name } : {}), bytes: bytes.length, sha256,
      media: media.length + 1, path: at };
    media.push({ stub: entry, payload, archive });
    return entry;
  };
  const nameOf = (parent) => (isPlainObject(parent) ? firstStringOf(parent, ["name", "filename"]) : null);
  const walk = (value, at, parent) => {
    if (typeof value === "string") {
      const uri = parseDataUri(value);
      return uri && isMediaPayload(uri.payload) ? stub(uri.mime, uri.payload, nameOf(parent), at) : value;
    }
    if (Array.isArray(value)) return value.map((item, index) => walk(item, `${at}[${index}]`, null));
    if (!isPlainObject(value)) return value;
    const attachment = typeof value.mime === "string" && isMediaPayload(value.data);
    const out = {};
    for (const [key, item] of Object.entries(value)) {
      const child = at ? `${at}.${key}` : key;
      out[key] = attachment && key === "data" ? stub(value.mime, item, nameOf(value), child) : walk(item, child, value);
    }
    return out;
  };
  return { sanitized: walk(message, "", null), media };
}

/** Inline media a recorded message holds, counted without decoding a byte. */
function countInlineMedia(value) {
  if (typeof value === "string") { const uri = parseDataUri(value); return uri && isMediaPayload(uri.payload) ? 1 : 0; }
  if (Array.isArray(value)) return value.reduce((total, item) => total + countInlineMedia(item), 0);
  if (!isPlainObject(value)) return 0;
  const attachment = typeof value.mime === "string" && isMediaPayload(value.data);
  return Object.entries(value).reduce((total, [key, item]) => total + (attachment && key === "data" ? 1 : countInlineMedia(item)), 0);
}

const kindOf = (mime) => /^image\//i.test(mime) ? "image" : /^audio\//i.test(mime) ? "audio" : /^video\//i.test(mime) ? "video"
  : /^application\/pdf$/i.test(mime) ? "pdf" : "file";
/** The modality a model needs to take this mime inline, as the host's catalog names inputs; null when there is none. */
export const modalityOf = (mime) => { const kind = kindOf(String(mime ?? "")); return kind === "file" ? null : kind; };
const ORIGINAL_NOTE = /lossless original \(\d+ bytes\): (.+)\]$/;
const isoSeconds = (value) => {
  const ms = typeof value === "number" ? value : typeof value === "string" ? Date.parse(value) : NaN;
  return Number.isFinite(ms) ? new Date(ms).toISOString().replace(/\.\d+Z$/, "Z") : null;
};
const at = (value, steps) => steps.reduce((node, step) => (node === null || node === undefined ? node : node[step]), value);
const stepsOf = (pathText) => [...pathText.matchAll(/([^.[\]]+)|\[(\d+)\]/g)].map((match) => match[1] ?? Number(match[2]));

export const MEDIA_INDEX_INLINE_MAX = 16;

/**
 * The screenshots, recordings and attachments the worker's recorded messages hold inline, newest first: one line
 * each with its kind, when and which call returned it, where it is (message and media number, as
 * review_context_expand takes them) and the archived file for those exact bytes when there is one. A reviewer
 * given only prose had to find these by reading the transcript, or operate the application again (2026-11-10).
 * Only the newest `limit` are hashed; older ones are counted, so a long session costs no more than its tail.
 */
export function indexInlineMedia(messages, { limit = MEDIA_INDEX_INLINE_MAX } = {}) {
  const entries = [];
  const seen = new Set();
  let omitted = 0;
  for (const message of Array.isArray(messages) ? messages.toReversed() : []) {
    if (!isPlainObject(message)) continue;
    if (entries.length >= limit) { omitted += countInlineMedia(message); continue; }
    if (countInlineMedia(message) === 0) continue;
    const messageID = firstStringOf(message, ["id", "messageID", "messageId", "message_id"]);
    const found = [];
    for (const { stub, archive } of collectMedia(message).media) {
      if (seen.has(stub.sha256)) continue;
      seen.add(stub.sha256);
      const steps = stepsOf(stub.path);
      // The tool part that returned it (content[i] or parts[i]), else the user who attached it
      const partAt = steps.findIndex((step, index) => typeof step === "number" && ["content", "parts"].includes(steps[index - 1]));
      const part = partAt === -1 ? null : at(message, steps.slice(0, partAt + 1));
      const tool = isPlainObject(part) && part.type === "tool" ? firstStringOf(part, ["name", "tool"]) : null;
      const call = tool ? firstStringOf(part, ["id", "callID", "callId"]) : null;
      const time = isoSeconds((tool && isPlainObject(part.time) ? part.time.completed ?? part.time.created : null)
        ?? (isPlainObject(message.time) ? message.time.completed ?? message.time.created : message.time) ?? message.timestamp);
      // A resized image is followed by the host's note naming its lossless original
      const holder = steps.slice(0, -1);
      const siblings = typeof holder.at(-1) === "number" ? at(message, holder.slice(0, -1)) : null;
      const next = Array.isArray(siblings) ? siblings[holder.at(-1) + 1] : null;
      const original = isPlainObject(next) && typeof next.text === "string" ? ORIGINAL_NOTE.exec(next.text)?.[1] : null;
      const role = firstStringOf(message, ["role", "type"]);
      found.push([
        kindOf(stub.mime),
        time ?? "time not recorded",
        tool ? `from ${tool}${call ? ` (call ${call})` : ""}` : role === "user" ? "attached by the user" : "in the message",
        `message ${messageID ?? "(unknown)"} media ${stub.media}`,
        `${stub.mime}${stub.name ? ` "${stub.name}"` : ""}, ${stub.bytes} bytes`,
        ...(archive ? [`${archive} (media:${stub.sha256.slice(0, 12)})`] : []),
        ...(original ? [`lossless original ${original}`] : []),
      ].join(" · "));
    }
    // Within a message, in its own order; across messages, newest first
    const room = limit - entries.length;
    omitted += Math.max(0, found.length - room);
    entries.push(...found.slice(0, room));
  }
  return { entries, omitted };
}

// Search individual recorded fields. Joining fields can fabricate a match
// across unrelated parts; coercing objects drops native structured errors.
// Media payloads (data: URIs, {mime, data} attachments) are not text and are skipped.
function searchableFields(value, path = "", out = []) {
  if (typeof value === "string") { if (!DATA_URI_PREFIX.test(value)) out.push({ path, text: value }); }
  else if (typeof value === "number" || typeof value === "boolean") out.push({ path, text: JSON.stringify(value) });
  else if (Array.isArray(value)) value.forEach((item, index) => searchableFields(item, `${path}[${index}]`, out));
  else if (isPlainObject(value)) {
    const attachment = typeof value.mime === "string" && typeof value.data === "string";
    for (const [key, item] of Object.entries(value)) {
      if (attachment && key === "data") continue;
      searchableFields(item, path ? `${path}.${key}` : key, out);
    }
  }
  return out;
}

function invalidPageArgs(args) {
  if (args.offset !== undefined && (!Number.isSafeInteger(args.offset) || args.offset < 0)) return "offset must be a non-negative integer";
  if (args.revision !== undefined && typeof args.revision !== "string") return "revision must be a string";
  return null;
}

function invalidMediaArgs(args) {
  if (args.raw !== undefined && typeof args.raw !== "boolean") return "raw must be a boolean";
  if (args.media === undefined) return null;
  if (!Array.isArray(args.media) || args.media.length === 0) return `media must list 1 to ${MEDIA_ITEMS_PER_CALL} media numbers`;
  if (args.media.length > MEDIA_ITEMS_PER_CALL) return `at most ${MEDIA_ITEMS_PER_CALL} media items per call; request the rest in another call`;
  if (!args.media.every(n => Number.isSafeInteger(n) && n >= 1)) return "media numbers are positive integers from the stubs' media field";
  if (args.raw === true || offsetOf(args.offset) > 0) return "media cannot be combined with raw or offset";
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

const BLIND_NOTE = "withheld in the blind pass: the assistant's own text, reasoning and notes open in pass 2; its tool calls, their inputs and outputs are shown";
const NARRATIVE_TOOLS = new Set(["review", "trace_note", "trace_checkpoint", "trace_reference", "kernel_send", "subagent"]);

/**
 * The transcript as the blind pass of a review round reads it: what the user said and what the tools did, without
 * the worker's own account of it. An assistant message keeps its tool parts (the calls, their inputs, outputs and
 * media) and loses its text and reasoning parts; a compaction keeps its place and loses its model-written summary.
 * Nothing is dropped from the order, and each message that lost something says so.
 */
export function blindTranscript(messages) {
  return (Array.isArray(messages) ? messages : []).map((message) => {
    if (!isPlainObject(message) || isUserMessage(message)) return message;
    const type = typeOf(message);
    if (type === "compaction" || type === "compact") {
      const { summary: _summary, recent: _recent, content: _content, text: _text, ...kept } = message;
      return { ...kept, review_note: BLIND_NOTE };
    }
    if (type !== "assistant" && message.role !== "assistant") return message;
    const narrative = (part) => isPlainObject(part) && (part.type === "text" || part.type === "reasoning");
    // A call whose input is the worker telling its own story: the review request's handoff, a ledger note.
    const told = (part) => isPlainObject(part) && part.type === "tool" && NARRATIVE_TOOLS.has(part.name ?? part.tool) && isPlainObject(part.state) && part.state.input !== undefined;
    const strip = (parts) => parts.filter((part) => !narrative(part)).map((part) => {
      if (!told(part)) return part;
      const input = isPlainObject(part.state.input) ? part.state.input : {};
      // The claims and the files of a review request are what this round checks: they stay.
      const kept = (part.name ?? part.tool) === "review" ? Object.fromEntries(["claims", "files", "tests", "background"].filter((key) => input[key] !== undefined).map((key) => [key, input[key]])) : {};
      return { ...part, state: { ...part.state, input: { ...kept, review_note: BLIND_NOTE } } };
    });
    const hadText = typeof message.text === "string" && message.text.length > 0;
    const hadParts = contentPartsOf(message).some((part) => narrative(part) || told(part));
    if (!hadText && !hadParts) return message;
    const { text: _text, ...kept } = message;
    return {
      ...kept,
      ...(Array.isArray(message.content) ? { content: strip(message.content) } : {}),
      ...(Array.isArray(message.parts) ? { parts: strip(message.parts) } : {}),
      ...(isPlainObject(message.info) && Array.isArray(message.info.parts) ? { info: { ...message.info, parts: strip(message.info.parts) } } : {}),
      review_note: BLIND_NOTE,
    };
  });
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
export function createReviewContextTools({ isReviewerSession, resolveWorkerSession, getSessionContext, reviewerInputs, phaseOf, logger } = {}) {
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
  // The inputs the calling reviewer's model takes, from the host's catalog; unknown is null and changes nothing
  const inputsFor = async (context) => {
    if (typeof reviewerInputs !== "function") return null;
    try {
      const inputs = await reviewerInputs(callingSessionID(context));
      return Array.isArray(inputs) ? inputs : null;
    } catch { return null; }
  };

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
    // Which pass the calling reviewer's round is in. In the blind pass the worker's own account is held back; a
    // pass that cannot be determined is treated as the open one only when no round says otherwise.
    let phase = null;
    if (typeof phaseOf === "function") {
      try { phase = await phaseOf(caller); } catch { phase = null; }
    }
    return phase === "blind" ? { workerSessionID, messages: blindTranscript(messages), blind: true } : { workerSessionID, messages };
  }

  const search = {
    name: REVIEW_CONTEXT_SEARCH_TOOL,
    description:
      "Browse or search the bound worker session's retained host-visible transcript, including retained pre-compaction records. Without a query it returns a short index: one line per retained message (place, time, role, tools, size, messageID). " +
      "Text search only; use next_offset and revision to page, then review_context_expand for exact content. Trace recordings may contain events absent from this transcript.",
    args: {
      offset: { type: "number", description: "Result offset from next_offset; default 0", optional: true },
      revision: { type: "string", description: "Revision from the first page; required when offset > 0", optional: true },
      query: {
        type: "string",
        description: "Optional text to search for (case-insensitive substring); without it the answer is the record's index",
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
          // Results are in the transcript's own order, oldest first; the raw epoch did not read as one
          at: isoSeconds(timestampOf(message)),
          partTypes: [...new Set(contentPartsOf(message)
            .map((part) => (isPlainObject(part) ? part.type : null))
            .filter((t) => typeof t === "string"))],
          matchedField: matched?.path ?? null,
          snippet: excerptAround(matched?.text ?? "", query),
        });
      }

      // v3.2: no query is a request for the index, one short line per record (it was ten full records, about 5,000
      // characters, read first in a research review before any answer the subagents gave).
      if (!query) {
        const indexLimit = Number.isFinite(limitRaw) && limitRaw > 0 ? Math.min(Math.floor(limitRaw), MAX_INDEX_LIMIT) : MAX_INDEX_LIMIT;
        const page = matches.slice(offset, offset + indexLimit).map((match) => indexLine(match, bound.messages[match.order]));
        const next = offset + page.length;
        if (log) log("review_context.index", { total: matches.length, returned: page.length });
        return { title: "review_context_search", output: [
          `Index of the worker's record: ${matches.length} message(s)${page.length < matches.length ? `, ${offset + 1}-${next} shown` : ""}. Open one with review_context_expand({messageID}); search a word with review_context_search({query}).`,
          ...page,
          ...(next < matches.length ? [`(more: review_context_search({offset: ${next}, revision: "${revision}"}))`] : []),
        ].join("\n") };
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
        note: "Results are in transcript order, oldest first (order is the message's place, at its time in UTC). Case-insensitive substring search within individual recorded fields of the retained host transcript; excerpts preserve whitespace. Role filters overlap for assistant messages with tools. Not the full provider request. Use review_context_expand for exact records; records lacking an ID are explicitly not expandable.",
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
      "provider-public reasoning parts, tool calls with inputs/outputs, and metadata. Large records return JSON content pages; continue with next_offset and revision. " +
      "Images and other inline media (screenshots, attachments) appear as numbered stubs {type:\"file\", mime, bytes, sha256, media:n, path}; " +
      `pass media:[n] (at most ${MEDIA_ITEMS_PER_CALL} per call) to receive them as file parts you can see. raw:true pages the exact JSON including the base64 bytes (its own revision).`,
    args: {
      offset: { type: "number", description: "JSON character offset from next_offset for large messages", optional: true },
      revision: { type: "string", description: "Message revision from first page; required when offset > 0", optional: true },
      messageID: {
        type: "string",
        description: "messageID from review_context_search results",
        optional: false,
      },
      media: {
        type: "array",
        description: `Media numbers from the stubs' media field (1-${MEDIA_ITEMS_PER_CALL} per call, ${MEDIA_BYTES_PER_CALL / 1024 / 1024} MB total): returns those images/PDFs/video/audio as file parts`,
        optional: true,
      },
      raw: { type: "boolean", description: "true pages the exact host JSON with media bytes inline instead of stubs", optional: true },
    },
    input: {
      type: "object",
      properties: {
        messageID: { type: "string" },
        offset: { type: "number" },
        revision: { type: "string" },
        media: { type: "array", items: { type: "integer", minimum: 1 }, minItems: 1, maxItems: MEDIA_ITEMS_PER_CALL },
        raw: { type: "boolean" },
      },
      required: ["messageID"],
      additionalProperties: false,
    },
    async execute(rawArgs, context) {
      const args = isPlainObject(rawArgs) ? rawArgs : {};
      const invalid = invalidPageArgs(args) ?? invalidMediaArgs(args);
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
          output: `message ${messageID} was not found in the retained bound worker session transcript. Trace recordings may still contain related events; use trace_find.`,
        };
      }
      const message = bound.messages[index];
      // One walk numbers the media; every view below is built from `sanitized`.
      const { sanitized, media } = collectMedia(message);
      const rawMode = args.raw === true;
      // Elided and raw pages have different offsets: the mode is part of the
      // revision, so a page offset from one mode is refused in the other.
      const revision = rawMode ? revisionOf({ mode: "raw", message }) : revisionOf(message);
      const offset = offsetOf(args.offset);
      if ((offset > 0 || args.revision) && args.revision !== revision) {
        return { title: "review_context_expand", output: JSON.stringify({ error: "message_changed_or_revision_missing", restart_offset: 0, revision }) };
      }
      if (Array.isArray(args.media))
        return mediaResult({ workerSessionID: bound.workerSessionID, messageID, revision, media, wanted: args.media, inputs: await inputsFor(context) });
      const view = rawMode ? message : sanitized;
      const mediaNote = !rawMode && media.length > 0
        ? { media_count: media.length, media_note: "Inline media payloads are replaced by stubs {type:\"file\", mime, bytes, sha256, media:n, path}; call review_context_expand {messageID, media:[n]} to see them, or raw:true for the exact bytes." }
        : {};
      const serialized = JSON.stringify(view);
      if (offset > serialized.length) return { title: "review_context_expand", output: JSON.stringify({ error: "offset_out_of_range", total_characters: serialized.length, revision }) };
      const elided = !rawMode && media.length > 0;
      const exactPage = () => {
        const outputAt = end => JSON.stringify({
          workerSessionID: bound.workerSessionID, messageID, revision,
          format: "host-message-json", ...(rawMode ? { raw: true } : {}), offset, total_characters: serialized.length,
          next_offset: end < serialized.length ? end : null, content: serialized.slice(offset, end),
          note: elided
            ? "Concatenate content pages in offset order then JSON.parse for the host message with inline media payloads replaced by numbered stubs (raw:true pages the exact bytes under its own revision). Offsets are UTF-16 code units. Supply revision on subsequent pages."
            : "Concatenate content pages in offset order then JSON.parse for the complete exact host message. Offsets are UTF-16 code units. Supply revision on subsequent pages.",
          ...(elided ? { elided: true } : {}),
          ...mediaNote,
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
      if (rawMode || serialized.length > EXPAND_TEXT_BUDGET || Buffer.byteLength(serialized, "utf8") > 6000 || offset > 0) {
        return exactPage();
      }
      const record = sanitized;
      const compaction = ["compaction", "compact"].includes(record.type)
        ? { summary: typeof record.summary === "string" ? record.summary : null,
            recent: typeof record.recent === "string" ? record.recent : null, status: record.status ?? "unknown" } : null;
      const text = compaction && (compaction.summary !== null || compaction.recent !== null)
        ? [compaction.summary, compaction.recent].filter(value => typeof value === "string" && value.length > 0).join("\n\n")
        : normalizeContent(record.content ?? record.parts ?? record.text ?? null);
      const parts = contentPartsOf(record);
      const reasoning = parts
        .filter((part) => isPlainObject(part) && part.type === "reasoning" && typeof part.text === "string")
        .map((part) => part.text);
      const tools = toolPartsOf(record).map((part) => {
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
        role: roleOf(record),
        ...(isUserMessage(record) ? userProvenance(record) : {}),
        type: typeOf(record),
        order: index,
        timestamp: timestampOf(record),
        revision,
        next_offset: null,
        raw: record,
        text,
        reasoning,
        tools,
        ...(compaction ? { compaction } : {}),
        ...(media.length > 0 ? { media: media.map(withArchive), ...mediaNote } : {}),
      };
      if (log) log("review_context.expand", { messageID, role: payload.role });
      // V2 host tool contract: result objects with an `output` string.
      // Compact JSON also avoids the host's independent 2,000-line limit.
      const output = JSON.stringify(payload);
      return Buffer.byteLength(output, "utf8") <= RESPONSE_BYTE_BUDGET
        ? { title: "review_context_expand", output } : exactPage();
    },
  };

  /**
   * File parts for the requested media numbers. The JSON summary is the first
   * text part and there is no top-level `output`, so the host adapter
   * (projectHostReviewResult) keeps `content` with the file parts.
   */
  function mediaResult({ workerSessionID, messageID, revision, media, wanted, inputs }) {
    const files = [];
    const delivered = [];
    const unavailable = [];
    const deferred = [];
    const notes = [];
    let remaining = MEDIA_BYTES_PER_CALL;
    for (const n of [...new Set(wanted)]) {
      const item = media[n - 1];
      if (!item) { unavailable.push(n); continue; }
      const { stub, payload } = item;
      if (!SENDABLE_MIME.test(stub.mime)) {
        notes.push({ media: n, note: `${stub.mime} is not returned as a file part (only image/*, application/pdf, video/*, audio/*); sha256 ${stub.sha256}, ${stub.bytes} bytes; raw:true pages the exact payload` });
        continue;
      }
      // What this reviewer's model cannot take inline is not sent as bytes it would never see: its archived file is
      // named, which the host's own tools read. With no archived copy the part still goes, so the host archives it.
      const modality = modalityOf(stub.mime);
      if (Array.isArray(inputs) && modality && !inputs.some((input) => String(input).startsWith(modality)) && item.archive) {
        notes.push({ media: n, note: `your model has no ${modality} input, so the ${stub.mime} is not attached: it is at ${item.archive} (media:${stub.sha256.slice(0, 12)}); ${WITHOUT_INPUT[modality]}` });
        delivered.push(withArchive(item));
        continue;
      }
      if (stub.bytes > remaining) { deferred.push({ media: n, bytes: stub.bytes }); continue; }
      remaining -= stub.bytes;
      delivered.push(withArchive(item));
      files.push({ type: "file", mime: stub.mime, name: stub.name ?? `${messageID}-media-${n}.${mediaExtension(stub.mime)}`,
        uri: `data:${stub.mime};base64,${payload}` });
    }
    if (log) log("review_context.expand.media", { messageID, delivered: delivered.length, unavailable: unavailable.length, deferred: deferred.length });
    const summary = { workerSessionID, messageID, revision, media_count: media.length, media: delivered,
      ...(unavailable.length ? { unavailable } : {}),
      ...(deferred.length ? { deferred, deferred_note: `over the ${MEDIA_BYTES_PER_CALL} byte per-call budget; request these in a separate call` } : {}),
      ...(notes.length ? { notes } : {}) };
    if (files.length === 0 && delivered.length > 0)
      return { title: "review_context_expand", output: JSON.stringify(summary) };
    if (files.length === 0) {
      const error = deferred.length ? "media_budget_exceeded" : unavailable.length ? "media_unavailable" : "media_not_returnable";
      return { title: "review_context_expand", output: JSON.stringify({ error, limit_bytes: MEDIA_BYTES_PER_CALL, ...summary }) };
    }
    return { title: "review_context_expand", content: [{ type: "text", text: JSON.stringify(summary) }, ...files] };
  }

  return { search, expand };
}
