// Read-only trace-memory bridge (P2): the persistent Reviewer's Context Pack
// gains the worker's model-authored trace memory — current intent, notes
// (unresolved first) and the latest review-round evidence ref.
//
// Boundary rules:
//   - READ-ONLY. This module never writes to the opencode-trace store and
//     never becomes a second writer. It reads two documented projection
//     files (sessions/<sha256(sessionID)>.json, intents/<sha256(sessionID)>.json)
//     from the store root of the same canonical workspace
//     (workspaces/<sha256(realpath(directory))>/).
//   - Fail-open. A missing store (trace plugin not installed), an unreadable
//     file, or malformed JSON all degrade to `{ available: false, reason }`.
//     The caller records a coverage gap; review never blocks on trace.
//   - Claims, not truth. Everything in trace memory was authored by the
//     worker LLM; the pack marks the section UNVERIFIED and every entry
//     carries its evt ref so the Reviewer can expand exact evidence with
//     trace_expand (which hash-verifies).
//   - Bounded. Note count and text length are capped here; the pack renders
//     at most what this adapter collected.

import { createHash } from "node:crypto";
import { traceRoot } from "./host-paths.js";
import path from "node:path";
import { readFile, realpath, open } from "node:fs/promises";
import { collectWorkingTrace } from "./working-trace-bridge.js";

const sha256 = (value) => createHash("sha256").update(value).digest("hex");
const RECEIPT_EVENT_BYTES = 64 * 1024;
const RECEIPT_PAYLOAD_BYTES = 2 * 1024 * 1024;
const RECEIPT_TOTAL_BYTES = 8 * 1024 * 1024;

// Schema-v1 trace event refs hash recursively key-sorted JSON, excluding
// the local observation timestamp and ref itself. This is a read-only
// implementation of that documented file format, not a second Store: no
// init/recovery, watcher, projection mutation or write is performed here.
function canonicalJSON(value) {
  const visit = item => Array.isArray(item) ? item.map(visit)
    : isPlainObject(item) ? Object.fromEntries(Object.keys(item).sort().map(key => [key, visit(item[key])])) : item;
  return JSON.stringify(visit(value));
}

async function readBoundedReceipt(file, maxBytes, budget) {
  const handle = await open(file, "r");
  try {
    const stat = await handle.stat();
    if (!stat.isFile() || stat.size > maxBytes || stat.size > budget.remaining) throw new Error("receipt_read_budget_exceeded");
    const data = Buffer.alloc(stat.size + 1);
    let size = 0;
    while (size < data.length) {
      const read = await handle.read(data, size, data.length - size, size);
      if (read.bytesRead === 0) break;
      size += read.bytesRead;
    }
    budget.remaining -= size;
    if (size !== stat.size) throw new Error("receipt_changed_during_read");
    return data.subarray(0, size);
  } finally { await handle.close(); }
}

async function enrichReviewReceipt(candidate, { workspaceDir, workspaceID, workerSessionID, budget }) {
  try {
    if (!/^evt_[a-f0-9]{64}$/.test(candidate.ref ?? "")) throw new Error("invalid_event_ref");
    const event = JSON.parse((await readBoundedReceipt(path.join(workspaceDir, "events", `${candidate.ref}.json`), RECEIPT_EVENT_BYTES, budget)).toString("utf8"));
    const { at, ref, ...body } = event;
    if (ref !== candidate.ref || `evt_${sha256(canonicalJSON(body))}` !== ref || body.schema !== 1 || body.workspaceID !== workspaceID) throw new Error("event_integrity_mismatch");
    if (event.type !== "tool.after" || event.tool !== "review" || event.status !== "completed" || event.host?.sessionID !== workerSessionID) throw new Error("event_worker_or_tool_binding_mismatch");
    const descriptor = event.payload;
    if (!/^blob_[a-f0-9]{64}$/.test(descriptor?.ref ?? "") || descriptor.encoding !== "json") throw new Error("invalid_payload_descriptor");
    const digest = descriptor.ref.slice(5);
    const bytes = await readBoundedReceipt(path.join(workspaceDir, "blobs", digest.slice(0, 2), digest), RECEIPT_PAYLOAD_BYTES, budget);
    if (sha256(bytes) !== digest || descriptor.sha256 !== digest || descriptor.bytes !== bytes.length) throw new Error("payload_integrity_mismatch");
    const payload = JSON.parse(bytes.toString("utf8"));
    if (payload.tool !== "review" || payload.status !== "completed" || typeof event.callID !== "string" || !event.callID || payload.id !== event.callID) throw new Error("payload_call_binding_mismatch");
    // Native tool.after keeps review identity in result.metadata. A direct
    // adapter result and the pinned nested metadata wrapper are supported
    // only as structured records; prose/tool output is never parsed for IDs.
    const records = [payload.result, payload.result?.metadata, payload.result?.metadata?.metadata].filter(isPlainObject);
    const ids = records.flatMap(record => [record.reviewID, record.boundary?.reviewID]).filter(value => typeof value === "string" && value.length > 0);
    const reviewIDs = [...new Set(ids)];
    if (reviewIDs.length !== 1) throw new Error("review_identity_missing_or_conflicting");
    const boundaries = records.map(record => record.boundary).filter(isPlainObject);
    if (!boundaries.length || boundaries.some(boundary => boundary.workerSessionID !== workerSessionID)) throw new Error("review_worker_boundary_missing_or_mismatched");
    const declaredCalls = records.flatMap(record => [record.callID, record.boundary?.callID]).filter(value => value !== undefined && value !== null);
    if (declaredCalls.some(callID => callID !== event.callID)) throw new Error("review_call_identity_mismatch");
    const states = [...new Set(records.map(record => record.executionState).filter(value => typeof value === "string"))];
    const verdicts = [...new Set(records.map(record => record.verdict).filter(value => value !== undefined))];
    if (states.length > 1 || verdicts.length > 1) throw new Error("review_outcome_metadata_conflicting");
    return { ...candidate, identityVerified: true, reviewID: reviewIDs[0], callID: event.callID,
      workerSessionID, messageID: event.host?.messageID ?? null,
      payloadRef: descriptor.ref, executionState: states[0] ?? null, verdict: verdicts[0] ?? null,
      identitySource: "hash-verified schema-v1 tool.after event and JSON payload; timestamp is not an identity" };
  } catch (error) {
    const reason = error?.code === "ENOENT" ? "receipt_file_missing" : error instanceof SyntaxError ? "malformed_receipt_json" : error?.message ?? "receipt_unreadable";
    return { ...candidate, identityVerified: false, identityGap: reason };
  }
}

function isPlainObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

async function readJsonFile(file) {
  const text = await readFile(file, "utf8");
  return JSON.parse(text);
}

const NOTE_PRIORITY = Object.freeze([
  "unresolved",
  "correction",
  "decision",
  "handoff",
  "finding",
  "fact",
]);

function clip(text, max) {
  const line = String(text ?? "");
  return line.length > max ? line.slice(0, max - 1) + "…" : line;
}

const stringList = value => Array.isArray(value) ? value.filter(item => typeof item === "string") : [];

function noteRefs(note, field, milestoneField = field) {
  return [...new Set([...stringList(note[field]), ...stringList(note.milestone?.[milestoneField])])];
}

function unresolvedNote(note) {
  return note?.kind === "unresolved" || note?.kind === "blocker" || note?.milestone?.kind === "blocker"
    || stringList(note?.milestone?.unresolved).some(item => item.trim().length > 0);
}

// The normal note text can be just the milestone summary. Retain the
// constraints and evidence still attached to that same declaration in the
// existing bounded excerpt; clipping is explicit and the ref remains expandable.
function noteText(note) {
  const text = String(note.text ?? note.milestone?.summary ?? "");
  if (!isPlainObject(note.milestone)) return text;
  const details = {};
  for (const field of ["kind", "unresolved", "do_not_repeat", "next_action", "current_state", "decision",
    "summary", "what_changed", "why_it_matters", "to_session", "to_worker", "task_ref", "handoff_id", "continuation_of"]) {
    const value = note.milestone[field];
    if (field === "summary" && value === text) continue;
    if (typeof value === "string" && value.length > 0) details[field] = value;
    else if (Array.isArray(value) && stringList(value).length > 0) details[field] = stringList(value);
  }
  return Object.keys(details).length ? `${text}\nMilestone: ${JSON.stringify(details)}` : text;
}

function legacyCheckpointShape(note) {
  const milestone = note?.milestone;
  const fields = new Set(["kind", "summary", "current_state", "decision", "unresolved", "next_action", "do_not_repeat", "evidence_refs"]);
  return note?.kind === "finding" && milestone?.kind === "state_change"
    && Object.keys(milestone).every(key => fields.has(key))
    && typeof milestone.current_state === "string"
    && (milestone.summary === `Compaction checkpoint: ${milestone.current_state}`
      || milestone.current_state === "CHECKPOINTED" && milestone.summary === "Compaction checkpoint: active state preserved")
    && note.text === milestone.summary && Array.isArray(milestone.unresolved)
    && Array.isArray(milestone.do_not_repeat) && Array.isArray(milestone.evidence_refs)
    && Array.isArray(note.source_refs) && canonicalJSON(note.source_refs) === canonicalJSON(milestone.evidence_refs)
    && Array.isArray(note.supersedes) && note.supersedes.length === 0
    && Array.isArray(note.depends_on) && note.depends_on.length === 0;
}

async function projectionCheckpoint(note, { workspaceDir, workspaceID, workerSessionID, budget, coverageGaps }) {
  if (note.milestone?.projection_snapshot === true) return true;
  if (!legacyCheckpointShape(note)) return false;
  try {
    if (!/^evt_[a-f0-9]{64}$/.test(note.ref ?? "")) throw new Error("invalid_event_ref");
    const event = JSON.parse((await readBoundedReceipt(path.join(workspaceDir, "events", `${note.ref}.json`), RECEIPT_EVENT_BYTES, budget)).toString("utf8"));
    const { at, ref, ...body } = event;
    if (ref !== note.ref || `evt_${sha256(canonicalJSON(body))}` !== ref || body.schema !== 1
      || body.workspaceID !== workspaceID || body.type !== "trace.note" || body.host?.sessionID !== workerSessionID
      || !legacyCheckpointShape(body.note) || body.note?.kind !== note.kind || body.note?.text !== note.text
      || canonicalJSON(body.note?.milestone) !== canonicalJSON(note.milestone)) throw new Error("checkpoint_event_binding_mismatch");
    // Historical automatic compaction snapshots had no model message. A
    // user-authored note with the same prose must remain an active claim.
    return body.host.messageID == null && body.callID == null;
  } catch {
    coverageGaps.push(`possible compaction checkpoint ${note.ref ?? "unknown"} has unverified provenance; retained as an unverified note`);
    return false;
  }
}

/**
 * Order notes so the pack leads with what is unresolved, then corrections,
 * then decisions/handoffs; within one kind, newest first. Deterministic.
 */
export function orderNotes(notes) {
  const rank = (note) => {
    const index = NOTE_PRIORITY.indexOf(unresolvedNote(note) ? "unresolved" : note?.kind);
    return index === -1 ? NOTE_PRIORITY.length : index;
  };
  return [...notes]
    .map((note, index) => ({ note, index }))
    .sort(
      (a, b) =>
        rank(a.note) - rank(b.note) ||
        (b.note?.at ?? 0) - (a.note?.at ?? 0) ||
        String(a.note?.ref ?? "").localeCompare(String(b.note?.ref ?? "")) ||
        a.index - b.index,
    )
    .map((entry) => entry.note);
}

/**
 * Collect the worker's bounded trace memory for the Context Pack.
 *
 * @param {object} [options]
 * @param {string} [options.directory] worker workspace directory
 * @param {string | null} [options.workerSessionID] worker session id
 * @param {string} [options.storeRoot] explicit trace store root override
 *   (defaults to ~/.local/share/opencode-trace; tests inject a fixture root)
 * @param {number} [options.maxNotes] note cap (default 8, matching recall's
 *   bounded per-kind windows)
 * @param {number} [options.noteClipChars] per-note text clip (default 220)
 * @returns {Promise<object>} `{ available: true, ...memory }` or
 *   `{ available: false, reason }` — never throws
 */
export async function collectTraceMemory({
  directory,
  workerSessionID,
  storeRoot,
  maxNotes = 8,
  noteClipChars = 220,
} = {}) {
  try {
    if (typeof workerSessionID !== "string" || workerSessionID.length === 0) {
      return { available: false, reason: "no worker session identity" };
    }
    if (typeof directory !== "string" || directory.length === 0) {
      return { available: false, reason: "no workspace directory" };
    }
    const root =
      typeof storeRoot === "string" && storeRoot.length > 0
        ? storeRoot
        : traceRoot();
    const real = await realpath(directory);
    const working = await collectWorkingTrace({ root, real, workerSessionID, maxNotes });
    if (working !== null) return working;
    const workspaceDir = path.join(root, "workspaces", sha256(real));

    const sessionFile = path.join(workspaceDir, "sessions", `${sha256(workerSessionID)}.json`);
    const intentFile = path.join(workspaceDir, "intents", `${sha256(workerSessionID)}.json`);

    const readProjection = async (file, label) => {
      try {
        const value = await readJsonFile(file);
        if (!isPlainObject(value)) return { value: null, gap: `${label} projection is not an object` };
        if (value.sessionID && value.sessionID !== workerSessionID) return { value: null, gap: `${label} projection session identity mismatch` };
        if (value.workspaceID && value.workspaceID !== sha256(real)) return { value: null, gap: `${label} projection workspace identity mismatch` };
        return { value, gap: null };
      } catch (error) { return { value: null, gap: `${label} projection ${error?.code === "ENOENT" ? "missing" : "unreadable or malformed"}` }; }
    };
    const [sessionRead, intentRead] = await Promise.all([
      readProjection(sessionFile, "session"), readProjection(intentFile, "intent"),
    ]);
    const sessionProjection = sessionRead.value;
    const declaredIntent = intentRead.value;
    const coverageGaps = [sessionRead.gap, intentRead.gap].filter(Boolean);
    if (!isPlainObject(sessionProjection) && !isPlainObject(declaredIntent)) {
      return {
        available: false,
        reason: `no trace projection readable for this worker session under ${workspaceDir}: ${coverageGaps.join("; ")}`,
      };
    }

    // Old atomic declarations lacked timestamps. Conflicting refs without
    // comparable timestamps are a freshness gap, not proof of which is newer.
    const intentSource = [sessionProjection?.intent, declaredIntent]
      .filter(isPlainObject)
      .sort((a, b) => (Number(b.at) || 0) - (Number(a.at) || 0)
        || String(b.ref ?? "").localeCompare(String(a.ref ?? "")))[0] ?? null;
    if (sessionProjection?.intent?.ref && declaredIntent?.ref && sessionProjection.intent.ref !== declaredIntent.ref
      && !(Number.isFinite(sessionProjection.intent.at) && Number.isFinite(declaredIntent.at))) {
      coverageGaps.push("intent projections disagree and at least one has no timestamp; selected intent freshness is unverified; expand both candidate refs");
    }
    if (sessionProjection?.intent?.ref && declaredIntent?.ref && sessionProjection.intent.ref !== declaredIntent.ref
      && Number.isFinite(sessionProjection.intent.at) && sessionProjection.intent.at === declaredIntent.at) {
      coverageGaps.push("intent projections contain different declarations at the same timestamp; deterministic display selection does not establish a newer decision; expand both candidate refs");
    }

    // Trace retains durable decisions/blockers/corrections in milestones
    // after they leave its rolling 64-note window. Match Trace's own active
    // memory union, including supersession carried only by a milestone.
    const noteMap = new Map();
    for (const list of [sessionProjection?.milestones, sessionProjection?.notes]) {
      for (const note of Array.isArray(list) ? list.filter(isPlainObject) : []) {
        noteMap.set(typeof note.ref === "string" && note.ref ? note.ref : Symbol(), note);
      }
    }
    const allNotes = [...noteMap.values()];
    const notesAvailable = Array.isArray(sessionProjection?.notes) || Array.isArray(sessionProjection?.milestones);
    const superseded = new Set(allNotes.flatMap(n => noteRefs(n, "supersedes")));
    const snapshotBudget = { remaining: RECEIPT_TOTAL_BYTES };
    const checkpointNotes = new Set();
    for (const note of allNotes) {
      if (await projectionCheckpoint(note, { workspaceDir, workspaceID: sha256(real), workerSessionID,
        budget: snapshotBudget, coverageGaps })) checkpointNotes.add(note);
    }
    const activeNotes = allNotes.filter(n => !superseded.has(n.ref) && !checkpointNotes.has(n));
    const unresolvedCount = activeNotes.filter(unresolvedNote).length;
    const noteLimit = Number.isSafeInteger(maxNotes) ? Math.max(0, Math.min(64, maxNotes)) : 8;
    const excerptLimit = Number.isSafeInteger(noteClipChars) ? Math.max(40, Math.min(4096, noteClipChars)) : 220;
    const notes = orderNotes(activeNotes).slice(0, noteLimit).map((note) => {
      const text = noteText(note);
      return {
        ref: typeof note.ref === "string" ? note.ref : null,
        kind: typeof note.kind === "string" ? note.kind : null,
        at: Number.isFinite(note.at) ? note.at : null,
        text: clip(text, excerptLimit),
        supersedes: noteRefs(note, "supersedes"),
        depends_on: noteRefs(note, "depends_on"),
        clipped: text.length > excerptLimit,
        source_refs: noteRefs(note, "source_refs", "evidence_refs"),
      };
    });

    // Review-round evidence from the bounded recent window: every completed
    // `review` tool.after event this worker session produced, newest last.
    // The gateway correlates verified structured IDs against the previous
    // completed round — the newest ref alone is NOT proof it
    // belongs to that round (a later timed-out invocation also lands here).
    const reviewCandidates = [];
    if (isPlainObject(sessionProjection) && Array.isArray(sessionProjection.recent)) {
      for (const entry of sessionProjection.recent) {
        if (isPlainObject(entry) && entry.tool === "review" && entry.status === "completed") {
          reviewCandidates.push({ ref: entry.ref ?? null, at: Number.isFinite(entry.at) ? entry.at : null, status: entry.status });
        }
      }
    }
    reviewCandidates.sort((a, b) => (a.at ?? 0) - (b.at ?? 0));
    const reviewRefs = [];
    const receiptBudget = { remaining: RECEIPT_TOTAL_BYTES };
    // The projection normally retains only 32 recent events. Enforce that
    // bound independently if a malformed projection contains more entries.
    if (reviewCandidates.length > 32) coverageGaps.push("review receipt candidates clipped to the newest 32 retained entries");
    for (const candidate of reviewCandidates.slice(-32)) {
      const receipt = await enrichReviewReceipt(candidate, { workspaceDir, workspaceID: sha256(real), workerSessionID, budget: receiptBudget });
      reviewRefs.push(receipt);
      if (!receipt.identityVerified) coverageGaps.push(`review receipt ${receipt.ref ?? "unknown"} remains uncorrelated: ${receipt.identityGap}`);
    }
    const latestReview = reviewRefs.length > 0 ? reviewRefs[reviewRefs.length - 1] : null;
    const compactSource = isPlainObject(sessionProjection?.compact) ? sessionProjection.compact : null;
    const compact = compactSource ? {
      ref: compactSource.ref ?? null,
      host_message_id: compactSource.host_message_id ?? null,
      host_created_at: compactSource.host_created_at ?? null,
      recovery_gap: compactSource.recovery_gap ?? null,
      chronology_unknown: compactSource.chronology_unknown === true,
      map: isPlainObject(compactSource.map) ? compactSource.map : null,
      refs: Array.isArray(compactSource.refs) ? compactSource.refs : [],
    } : null;
    if (compact?.recovery_gap) coverageGaps.push(`compaction trace recovery gap: ${compact.recovery_gap}; native summary/transcript may still be available; inspect ${compact.ref ?? compact.host_message_id ?? "the compaction record"}`);
    if (compact?.chronology_unknown) coverageGaps.push("compaction projection chronology is unknown; source host creation timestamp was unavailable");

    return {
      available: true,
      workspaceID: sha256(real),
      workerSessionID,
      coverageGaps,
      projectionScope: "bounded retained projection of recent notes plus durable milestones; counts do not cover all historical notes, unresolved items or conflicts",
      notesAvailable,
      noteWindowLimit: 64,
      compact,
      intentCandidates: [...new Set([sessionProjection?.intent?.ref, declaredIntent?.ref].filter(ref => typeof ref === "string"))],
      intent: intentSource
        ? {
            ref: typeof intentSource.ref === "string" ? intentSource.ref : null,
            summary: typeof intentSource.summary === "string" ? clip(intentSource.summary, 300) : null,
            status: typeof intentSource.status === "string" ? intentSource.status : null,
            at: Number.isFinite(intentSource.at) ? intentSource.at : null,
            summaryClipped: String(intentSource.summary ?? "").length > 300,
            paths: Array.isArray(intentSource.paths) ? intentSource.paths.slice(0, 16).map(value => clip(value, 300)) : [],
            pathsTotal: Array.isArray(intentSource.paths) ? intentSource.paths.length : 0,
            pathsClipped: Array.isArray(intentSource.paths) && (intentSource.paths.length > 16 || intentSource.paths.some(value => String(value).length > 300)),
            resources: Array.isArray(intentSource.resources) ? intentSource.resources.slice(0, 16).map(value => clip(value, 256)) : [],
            resourcesTotal: Array.isArray(intentSource.resources) ? intentSource.resources.length : 0,
            resourcesClipped: Array.isArray(intentSource.resources) && (intentSource.resources.length > 16 || intentSource.resources.some(value => String(value).length > 256)),
            related_refs: Array.isArray(intentSource.related_refs) ? intentSource.related_refs : [],
          }
        : null,
      intentConflicts: isPlainObject(sessionProjection) && Array.isArray(sessionProjection.intent_conflicts)
        ? sessionProjection.intent_conflicts.length
        : null,
      unresolvedCount: notesAvailable ? unresolvedCount : null,
      notes,
      noteTotal: activeNotes.length,
      supersededCount: allNotes.filter(note => superseded.has(note.ref)).length,
      projectionSnapshotsOmitted: checkpointNotes.size,
      notesOmitted: activeNotes.length - notes.length,
      reviewRefs,
      latestReviewRef: latestReview,
    };
  } catch (error) {
    return {
      available: false,
      reason: `trace memory unreadable: ${error instanceof Error ? error.message : String(error)}`,
    };
  }
}
