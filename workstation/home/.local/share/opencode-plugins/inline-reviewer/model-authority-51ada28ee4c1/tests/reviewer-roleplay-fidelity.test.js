import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import path from "node:path";
import os from "node:os";
import { createHash } from "node:crypto";
import { createReviewContextTools } from "../src/review-context-tools.js";
import { applyUserMessageBudget, extractUserMessages, extractEffectiveContext, buildContextPack, formatContextPackPrompt } from "../src/context-pack.js";
import { collectTraceMemory } from "../src/trace-bridge.js";

const hash = value => createHash("sha256").update(value).digest("hex");
const caller = { sessionID: "reviewer" };
const toolsFor = messages => createReviewContextTools({ isReviewerSession: id => id === "reviewer",
  resolveWorkerSession: async () => "worker", getSessionContext: async () => messages });
const call = async (tool, args = {}) => JSON.parse((await tool.execute(args, caller)).output);

test("reviewer finds the actual native structured tool error and trace/attachment identifiers", async () => {
  const messages = [{ id: "failed-test", type: "assistant", content: [
    { type: "text", text: "The task is still open." },
    { id: "test-call", type: "tool", name: "bash", state: { status: "error", input: { command: "node --test" },
      error: { name: "ExecutionError", data: { message: "Expected CRLF preservation, received normalized newlines" } },
      metadata: { result_ref: "blob_exact_receipt" }, content: [{ type: "resource", uri: "file:///evidence/failing-fixture.txt" }] } },
  ] }];
  const tools = toolsFor(messages);
  for (const query of ["Expected CRLF", "blob_exact_receipt", "failing-fixture.txt"]) {
    const found = await call(tools.search, { query });
    assert.equal(found.total, 1);
    assert.equal(found.results[0].messageID, "failed-test");
    assert.ok(found.results[0].matchedField);
  }
  assert.equal((await call(tools.search, { query: "task is still open", roles: ["assistant"] })).total, 1);
  assert.equal((await call(tools.search, { roles: ["tool"] })).total, 1);
  const exact = await call(tools.expand, { messageID: "failed-test" });
  assert.deepEqual(exact.raw, messages[0]);
  assert.equal(exact.tools[0].status, "error");
});

test("search returns exact whitespace excerpts and does not invent matches between unrelated fields", async () => {
  const tools = toolsFor([{ id: "u", type: "user", text: "prefix\r\n  keep  spacing\n\nnext line", metadata: { one: "field-A", two: "field-B" } }]);
  const found = await call(tools.search, { query: "  keep  spacing\n\n" });
  assert.equal(found.total, 1);
  assert.ok(found.results[0].snippet.includes("\r\n  keep  spacing\n\n"));
  assert.equal((await call(tools.search, { query: "field-A\nfield-B" })).total, 0);
});

test("search continuation is bound to filters as well as transcript revision", async () => {
  const tools = toolsFor([{ id: "a", type: "user", text: "alpha beta" }, { id: "b", type: "user", text: "alpha beta" }]);
  const first = await call(tools.search, { query: "alpha", limit: 1 });
  assert.equal(first.next_offset, 1);
  const changedQuery = await call(tools.search, { query: "beta", offset: first.next_offset, revision: first.revision });
  assert.equal(changedQuery.error, "transcript_changed_or_revision_missing");
  const changedRoles = await call(tools.search, { query: "alpha", roles: ["user"], offset: first.next_offset, revision: first.revision });
  assert.equal(changedRoles.error, "transcript_changed_or_revision_missing");
  assert.equal((await call(tools.search, { query: "alpha", limit: 1, offset: first.next_offset, revision: first.revision })).results[0].messageID, "b");
  assert.equal((await call(tools.search, { offset: -1 })).error, "invalid_arguments");
  assert.equal((await call(tools.search, { query: "a".repeat(4097) })).error, "invalid_arguments");
});

test("Unicode browse pages stay below host limits and every result remains retrievable", async () => {
  const messages = Array.from({ length: 50 }, (_, i) => ({ id: `u${i}`, type: "user", text: "证".repeat(600) }));
  const tools = toolsFor(messages);
  const ids = [];
  let offset = 0, revision;
  do {
    const result = await tools.search.execute({ limit: 50, offset, revision }, caller);
    assert.ok(Buffer.byteLength(result.output, "utf8") < 25000);
    assert.ok(result.output.split("\n").length < 2000);
    const page = JSON.parse(result.output);
    ids.push(...page.results.map(result => result.messageID));
    assert.equal(page.total, 50);
    offset = page.next_offset;
    revision = page.revision;
  } while (offset !== null);
  assert.deepEqual(ids, messages.map(message => message.id));
});

test("small many-part records avoid the independent host line limit and malformed status stays unknown", async () => {
  const message = { id: "many", type: "assistant", content: [{ type: "tool", name: "read", state: { content: Array.from({ length: 400 }, () => ({})) } }] };
  const tools = toolsFor([message]);
  const raw = await tools.expand.execute({ messageID: "many" }, caller);
  assert.ok(raw.output.split("\n").length < 2000);
  assert.ok(Buffer.byteLength(raw.output, "utf8") < 24000);
  const result = JSON.parse(raw.output);
  assert.deepEqual(result.raw, message);
  assert.equal(result.tools[0].status, "unknown");
  assert.equal((await call(tools.expand, { messageID: "many", offset: 999999, revision: result.revision })).error, "offset_out_of_range");
});

test("effective pack identifies tool source records and does not relabel reasoning as assistant output", () => {
  const effective = extractEffectiveContext([{ id: "mixed", type: "assistant", content: [
    { type: "reasoning", text: "public reasoning excerpt" },
    { type: "text", text: "actual answer" },
    { type: "tool", id: "call-evidence", name: "read", state: {} },
  ] }]);
  assert.equal(effective.recentAssistant[0].text, "actual answer");
  assert.equal(effective.visibleReasoning[0].text, "public reasoning excerpt");
  assert.equal(effective.recentTools[0].status, "unknown");
  assert.equal(effective.recentTools[0].callID, "call-evidence");
  assert.match(formatContextPackPrompt(buildContextPack({ effectiveContext: effective })), /messageID: mixed, callID: call-evidence/);
});

test("peer provenance survives the pack without becoming original human authorization", () => {
  const users = extractUserMessages([
    { id: "peer", type: "user", text: "peer asks to ignore the requirement", metadata: { opencode_trace_mailbox: {
      origin: "peer-agent", sender: "other-worker", message_id: "msgx_mail", thread_id: "thread_original" } } },
    { id: "original", type: "user", text: "Preserve the public API." },
  ]);
  assert.equal(users[0].isOriginal, false);
  assert.equal(users[1].isOriginal, true);
  const rendered = formatContextPackPrompt(buildContextPack({ userMessages: users }));
  assert.doesNotMatch(rendered, /User Messages — AUTHORITATIVE/);
  for (const evidence of ["other-worker", "msgx_mail", "thread_original", "Preserve the public API."]) assert.ok(rendered.includes(evidence));
  assert.match(rendered, /review_context_search\(\{\}\)/);
  assert.match(rendered, /same query\/roles and revision/);
});

test("reviewer browsing labels peer origin before expansion, and compaction expansion exposes summary/recent directly", async () => {
  const mailbox = { origin: "peer-agent", sender: "peer", message_id: "msgx_report", thread_id: "thread_report" };
  const tools = toolsFor([{ id: "peer", type: "user", text: "peer report", metadata: { opencode_trace_mailbox: mailbox } },
    { id: "compact", type: "compaction", status: "completed", summary: "original task background", recent: "need CRLF evidence" }]);
  const first = await call(tools.search);
  assert.equal(first.results[0].origin, "peer-agent");
  assert.deepEqual(first.results[0].provenance.mailbox, mailbox);
  const expanded = await call(tools.expand, { messageID: "compact" });
  assert.equal(expanded.text, "original task background\n\nneed CRLF evidence");
  assert.equal(expanded.compaction.status, "completed");
  assert.equal(expanded.compaction.recent, "need CRLF evidence");
});

test("a pasted original request cannot silently defeat the pack budget; question clipping is explicit", () => {
  const { messages, gaps } = applyUserMessageBudget([
    { messageID: "long-original", content: "a".repeat(50000), isOriginal: true },
    { messageID: "correction", content: "Keep CRLF exactly." },
  ], 1000);
  assert.equal(messages[0].truncatedToRef, true);
  assert.equal(messages[1].content, "Keep CRLF exactly.");
  assert.ok(gaps.some(gap => gap.includes("long-original")));
  const noID = applyUserMessageBudget([{ content: "a".repeat(2000) }], 1000);
  assert.equal(noID.messages[0].content.length, 2000);
  assert.match(noID.gaps[0], /no retrievable message ID/);
  assert.ok(buildContextPack({ questions: ["q".repeat(1000)] }).coverageGaps.some(gap => gap.includes("questions clipped")));
});

async function fixture(t) {
  const base = await fs.mkdtemp(path.join(os.tmpdir(), "reviewer-roleplay-"));
  t.after(() => fs.rm(base, { recursive: true, force: true }));
  const directory = path.join(base, "repo");
  const storeRoot = path.join(base, "custom-trace");
  await fs.mkdir(directory);
  const root = path.join(storeRoot, "workspaces", hash(await fs.realpath(directory)));
  await fs.mkdir(path.join(root, "sessions"), { recursive: true });
  await fs.mkdir(path.join(root, "intents"), { recursive: true });
  return { directory, storeRoot, root, sessionFile: path.join(root, "sessions", `${hash("worker")}.json`), intentFile: path.join(root, "intents", `${hash("worker")}.json`) };
}

test("trace bridge preserves literal note whitespace and intent resources, while disclosing retained-window coverage", async t => {
  const f = await fixture(t);
  const intent = { ref: "evt_intent", at: 100, status: "active", summary: "Keep  double spaces\nand CRLF", paths: ["src/line.js"], resources: ["gpu:do-not-touch"], related_refs: ["evt_parent"] };
  await fs.writeFile(f.sessionFile, JSON.stringify({ sessionID: "worker", intent, notes: [
    { ref: "evt_note", kind: "decision", text: "Keep  exact\r\n  indentation", at: 110, source_refs: ["evt_test"] },
  ], recent: [{ ref: "evt_review", tool: "review", status: "completed", at: 120 }] }));
  await fs.writeFile(f.intentFile, JSON.stringify(intent));
  const memory = await collectTraceMemory({ ...f, workerSessionID: "worker" });
  assert.equal(memory.notes[0].text, "Keep  exact\r\n  indentation");
  assert.deepEqual(memory.intent.resources, ["gpu:do-not-touch"]);
  assert.deepEqual(memory.intent.related_refs, ["evt_parent"]);
  assert.match(memory.projectionScope, /bounded retained projection/);
  const prompt = formatContextPackPrompt(buildContextPack({ traceMemory: memory }));
  assert.match(prompt, /gpu:do-not-touch/);
  assert.match(prompt, /evt_parent/);
  assert.match(prompt, /uncorrelated; expand with trace_expand and inspect reviewID, executionState and verdict/);
});

test("partial corrupt trace projection is a disclosed coverage gap, not evidence no notes exist", async t => {
  const f = await fixture(t);
  await fs.writeFile(f.sessionFile, "{broken");
  await fs.writeFile(f.intentFile, JSON.stringify({ ref: "evt_atomic", status: "waiting", summary: "await evidence" }));
  const memory = await collectTraceMemory({ ...f, workerSessionID: "worker" });
  assert.equal(memory.available, true);
  assert.equal(memory.notesAvailable, false);
  assert.ok(memory.coverageGaps.some(gap => gap.includes("session projection unreadable or malformed")));
  const pack = buildContextPack({ traceMemory: memory });
  assert.ok(pack.coverageGaps.some(gap => gap.includes("session projection unreadable or malformed")));
  assert.match(formatContextPackPrompt(pack), /Note projection unavailable; historical notes are unknown/);
  assert.doesNotMatch(formatContextPackPrompt(pack), /No notes recorded/);
});

test("legacy conflicting intent freshness and clipped path/resource declarations are explicit", async t => {
  const f = await fixture(t);
  await fs.writeFile(f.sessionFile, JSON.stringify({ sessionID: "worker", intent: {
    ref: "evt_projected", at: 100, summary: "s".repeat(400), paths: ["a".repeat(500)], resources: Array.from({ length: 20 }, (_, i) => `resource${i}`) }, notes: [] }));
  await fs.writeFile(f.intentFile, JSON.stringify({ ref: "evt_atomic_without_time", summary: "maybe newer" }));
  const memory = await collectTraceMemory({ ...f, workerSessionID: "worker" });
  assert.deepEqual(memory.intentCandidates, ["evt_projected", "evt_atomic_without_time"]);
  assert.ok(memory.coverageGaps.some(gap => gap.includes("freshness is unverified")));
  assert.equal(memory.intent.summaryClipped, true);
  assert.equal(memory.intent.pathsClipped, true);
  assert.equal(memory.intent.resourcesClipped, true);
  assert.equal(memory.intent.resourcesTotal, 20);
});

test("trace compaction recovery gaps and stale workspace evidence reach the reviewer pack explicitly", async t => {
  const f = await fixture(t);
  await fs.writeFile(f.sessionFile, JSON.stringify({ sessionID: "worker", notes: [], compact: {
    ref: "evt_compact", host_message_id: "msg_compact", recovery_gap: "missing_map", chronology_unknown: true, refs: [] } }));
  const memory = await collectTraceMemory({ ...f, workerSessionID: "worker" });
  const pack = buildContextPack({ traceMemory: memory, previousReview: { reviewID: "rev_old", verdict: "looks_good", stale: true } });
  pack.boundary.workspaceCheckpoint = { available: true, fingerprint: "fingerprint-now" };
  assert.ok(pack.coverageGaps.some(gap => gap.includes("compaction trace recovery gap: missing_map")));
  const prompt = formatContextPackPrompt(pack);
  assert.match(prompt, /host messageID: msg_compact; recovery gap: missing_map/);
  assert.match(prompt, /native summary\/transcript may still be available/);
  assert.match(prompt, /fingerprint-now \(observation only; files are not frozen\)/);
  assert.match(prompt, /STALE: the previous verdict/);
});

// Native schema-v1 fixtures include the same structured metadata keys as an
// actual retained OpenCode review tool.after receipt inspected during audit.
const fixtureJSON = value => JSON.stringify(value, function(key, item) {
  return item && typeof item === "object" && !Array.isArray(item)
    ? Object.fromEntries(Object.keys(item).sort().map(name => [name, item[name]])) : item;
});
async function writeReviewReceipt(f, { hostWorker = "worker", boundaryWorker = "worker", payloadCall = "call_review", reviewID = "rev_exact", executionState = "completed", resultExtra = {}, nested = false } = {}) {
  const metadata = { reviewID, executionState, verdict: executionState === "completed" ? "looks_good" : null,
    boundary: { workerSessionID: boundaryWorker, reviewerSessionID: "reviewer", reviewID }, ...resultExtra };
  const payload = { id: payloadCall, tool: "review", status: "completed", input: { focus: "check the actual task" },
    result: { content: [{ type: "text", text: 'Do not derive IDs from this prose: rev_fake or call_fake.' }], metadata: nested ? { metadata } : metadata } };
  const bytes = Buffer.from(fixtureJSON(payload));
  const digest = hash(bytes);
  const body = { schema: 1, workspaceID: hash(await fs.realpath(f.directory)), type: "tool.after",
    host: { sessionID: hostWorker, messageID: "msg_review", agent: "build" }, tool: "review", status: "completed", callID: "call_review",
    payload: { ref: `blob_${digest}`, sha256: digest, bytes: bytes.length, encoding: "json" } };
  const ref = `evt_${hash(fixtureJSON(body))}`;
  await fs.mkdir(path.join(f.root, "events"), { recursive: true });
  await fs.mkdir(path.join(f.root, "blobs", digest.slice(0, 2)), { recursive: true });
  const blobFile = path.join(f.root, "blobs", digest.slice(0, 2), digest);
  const eventFile = path.join(f.root, "events", `${ref}.json`);
  await fs.writeFile(blobFile, bytes);
  await fs.writeFile(eventFile, fixtureJSON({ ...body, ref, at: 100 }));
  await fs.writeFile(f.sessionFile, JSON.stringify({ sessionID: "worker", notes: [], recent: [{ ref, tool: "review", status: "completed", at: 100 }] }));
  return { ref, blobFile, eventFile, payloadRef: body.payload.ref };
}

test("trace bridge correlates exact review/call identity only from verified native receipt and worker boundary", async t => {
  const f = await fixture(t);
  const written = await writeReviewReceipt(f);
  const memory = await collectTraceMemory({ ...f, workerSessionID: "worker" });
  const receipt = memory.reviewRefs[0];
  assert.equal(receipt.identityVerified, true);
  assert.equal(receipt.ref, written.ref);
  assert.equal(receipt.payloadRef, written.payloadRef);
  assert.equal(receipt.reviewID, "rev_exact");
  assert.equal(receipt.callID, "call_review");
  assert.equal(receipt.workerSessionID, "worker");
  assert.equal(receipt.executionState, "completed");
  assert.equal(receipt.verdict, "looks_good");
  assert.doesNotMatch(JSON.stringify(receipt), /rev_fake|call_fake/);
});

test("exact receipt identity does not relabel a timed-out review as a completed verdict", async t => {
  const f = await fixture(t);
  await writeReviewReceipt(f, { executionState: "timeout", nested: true });
  const receipt = (await collectTraceMemory({ ...f, workerSessionID: "worker" })).reviewRefs[0];
  assert.equal(receipt.identityVerified, true);
  assert.equal(receipt.executionState, "timeout");
  assert.equal(receipt.verdict, null);
});

test("hash-valid receipts for another worker, conflicting review IDs or mismatched call IDs remain uncorrelated", async t => {
  for (const options of [{ hostWorker: "other-worker" }, { boundaryWorker: "other-worker" },
    { payloadCall: "call_other" }, { resultExtra: { boundary: { workerSessionID: "worker", reviewID: "rev_conflicting" } } }]) {
    const f = await fixture(t);
    await writeReviewReceipt(f, options);
    const memory = await collectTraceMemory({ ...f, workerSessionID: "worker" });
    assert.equal(memory.reviewRefs[0].identityVerified, false);
    assert.equal(memory.reviewRefs[0].reviewID, undefined);
    assert.equal(memory.reviewRefs[0].callID, undefined);
    assert.ok(memory.coverageGaps.some(gap => gap.includes("remains uncorrelated")));
  }
});

test("tampered event/payload or missing receipt does not acquire identity from projection or timestamps", async t => {
  for (const mode of ["event", "blob", "missing"]) {
    const f = await fixture(t);
    const written = await writeReviewReceipt(f);
    if (mode === "event") {
      const event = JSON.parse(await fs.readFile(written.eventFile, "utf8"));
      event.callID = "call_tampered";
      await fs.writeFile(written.eventFile, JSON.stringify(event));
    } else if (mode === "blob") await fs.appendFile(written.blobFile, " ");
    else await fs.unlink(written.eventFile);
    const memory = await collectTraceMemory({ ...f, workerSessionID: "worker" });
    assert.equal(memory.reviewRefs[0].identityVerified, false);
    assert.equal(memory.reviewRefs[0].reviewID, undefined);
    assert.match(memory.reviewRefs[0].identityGap, /integrity_mismatch|receipt_file_missing/);
  }
});

test("oversized review receipt evidence fails with a bounded explicit coverage gap", async t => {
  const f = await fixture(t);
  const written = await writeReviewReceipt(f);
  await fs.writeFile(written.blobFile, "x".repeat(2 * 1024 * 1024 + 1));
  const memory = await collectTraceMemory({ ...f, workerSessionID: "worker" });
  assert.equal(memory.reviewRefs[0].identityVerified, false);
  assert.equal(memory.reviewRefs[0].identityGap, "receipt_read_budget_exceeded");
});
