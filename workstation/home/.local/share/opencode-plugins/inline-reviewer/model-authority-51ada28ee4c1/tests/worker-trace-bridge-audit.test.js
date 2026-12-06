import test from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { mkdtemp, mkdir, writeFile, rm } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";

const moduleRoot = process.env.REVIEW_TEST_ROOT
  ? pathToFileURL(path.resolve(process.env.REVIEW_TEST_ROOT) + path.sep)
  : new URL("../", import.meta.url);
const { collectTraceMemory } = await import(new URL("src/trace-bridge.js", moduleRoot));
const { buildContextPack, formatContextPackPrompt } = await import(new URL("src/context-pack.js", moduleRoot));
const hash = value => createHash("sha256").update(value).digest("hex");
const ref = value => `evt_${hash(value)}`;

async function fixture(t, projection, options = {}) {
  const root = await mkdtemp(path.join(os.tmpdir(), "review-worker-trace-audit-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const directory = path.join(root, "workspace"), storeRoot = path.join(root, "trace");
  await mkdir(directory);
  const workspaceID = hash(directory), workerSessionID = "ses_worker_trace_audit";
  const workspace = path.join(storeRoot, "workspaces", workspaceID);
  await mkdir(path.join(workspace, "sessions"), { recursive: true });
  await mkdir(path.join(workspace, "intents"));
  await writeFile(path.join(workspace, "sessions", `${hash(workerSessionID)}.json`),
    JSON.stringify({ sessionID: workerSessionID, workspaceID, recent: [], ...projection }));
  await writeFile(path.join(workspace, "intents", `${hash(workerSessionID)}.json`),
    JSON.stringify({ sessionID: workerSessionID, workspaceID }));
  if (options.eventNotes) {
    await mkdir(path.join(workspace, "events"));
    const canonical = value => JSON.stringify(value, function (_key, item) {
      return item && typeof item === "object" && !Array.isArray(item)
        ? Object.fromEntries(Object.keys(item).sort().map(key => [key, item[key]])) : item;
    });
    for (const { note, messageID, callID } of options.eventNotes) {
      const { ref: ignoredRef, at, ...storedNote } = note;
      const body = { schema: 1, type: "trace.note", workspaceID, ...(callID ? { callID } : {}),
        host: { sessionID: workerSessionID, ...(messageID ? { messageID } : {}) }, note: storedNote };
      note.ref = `evt_${hash(canonical(body))}`;
      await writeFile(path.join(workspace, "events", `${note.ref}.json`), JSON.stringify({ ...body, ref: note.ref, at }));
    }
    await writeFile(path.join(workspace, "sessions", `${hash(workerSessionID)}.json`),
      JSON.stringify({ sessionID: workerSessionID, workspaceID, recent: [], ...projection }));
  }
  return collectTraceMemory({ directory, workerSessionID, storeRoot, ...options });
}

const recentNotes = () => Array.from({ length: 64 }, (_, i) => ({
  ref: ref(`recent-${i}`), kind: "finding", at: i + 10, text: `Routine observation ${i}`,
}));

test("worker bridge retains durable unresolved notes after the recent ring rolls over", async t => {
  const blocker = { ref: ref("blocker"), kind: "unresolved", at: 1, text: "Deployment still lacks verification" };
  const notes = recentNotes();
  const memory = await fixture(t, { notes, milestones: [blocker, notes[0]] });
  assert.equal(memory.available, true);
  assert.equal(memory.unresolvedCount, 1);
  assert.equal(memory.noteTotal, 65, "a ref present in both projections is counted once");
  assert.equal(memory.notes[0].ref, blocker.ref);
});

test("worker bridge applies durable milestone supersession after correction leaves the recent ring", async t => {
  const blocker = { ref: ref("old-blocker"), kind: "unresolved", at: 1, text: "Old blocker" };
  const correction = { ref: ref("fixed-blocker"), kind: "correction", at: 2, text: "Blocker verified fixed",
    milestone: { kind: "correction", summary: "Blocker verified fixed", supersedes: [blocker.ref] } };
  const memory = await fixture(t, { notes: recentNotes(), milestones: [blocker, correction] });
  assert.equal(memory.unresolvedCount, 0);
  assert.equal(memory.noteTotal, 65);
  assert.equal(memory.supersededCount, 1);
  assert.equal(memory.notes.some(note => note.ref === blocker.ref), false);
  assert.equal(memory.notes[0].ref, correction.ref);
  assert.deepEqual(memory.notes[0].supersedes, [blocker.ref]);
});

test("worker bridge keeps milestone constraints, outstanding evidence and provenance visible to review", async t => {
  const evidence = ref("evidence"), dependency = ref("dependency");
  const milestone = { kind: "state_change", summary: "Implementation ready", current_state: "NOT_PROVEN",
    unresolved: ["Live request validation pending"], do_not_repeat: ["Do not restart the active service"],
    next_action: "Collect fixture proof", evidence_refs: [evidence], depends_on: [dependency] };
  const durable = { ref: ref("state"), kind: "finding", at: 1, text: "Implementation ready", milestone };
  const memory = await fixture(t, { notes: recentNotes(), milestones: [durable] }, { noteClipChars: 4096 });
  assert.equal(memory.unresolvedCount, 1);
  assert.equal(memory.notes[0].ref, durable.ref, "structured open items have unresolved priority");
  assert.deepEqual(memory.notes[0].source_refs, [evidence]);
  assert.deepEqual(memory.notes[0].depends_on, [dependency]);
  const prompt = formatContextPackPrompt(buildContextPack({ workerSessionID: "ses_worker_trace_audit", traceMemory: memory }));
  for (const expected of ["Live request validation pending", "Do not restart the active service", "Collect fixture proof", "NOT_PROVEN", evidence, dependency]) {
    assert.ok(prompt.includes(expected), `review prompt must carry ${expected}`);
  }
});

test("worker bridge flags clipped milestone detail instead of silently dropping it", async t => {
  const durable = { ref: ref("long-state"), kind: "finding", at: 1, text: "Ready",
    milestone: { kind: "state_change", summary: "Ready", unresolved: ["Evidence needed ".repeat(80)],
      do_not_repeat: ["Do not restart"] } };
  const memory = await fixture(t, { milestones: [durable] }, { noteClipChars: 80 });
  assert.equal(memory.notesAvailable, true, "durable-only projection is still available memory");
  assert.equal(memory.notes.length, 1);
  assert.ok(memory.notes[0].text.length <= 80);
  assert.equal(memory.notes[0].clipped, true);
  const prompt = formatContextPackPrompt(buildContextPack({ traceMemory: memory }));
  assert.match(prompt, /excerpt clipped; expand note ref for full text/);
});

function checkpoint(extra = {}) {
  return { ref: ref("checkpoint"), kind: "finding", text: "Compaction checkpoint: pending", at: 2,
    source_refs: [], supersedes: [], depends_on: [],
    milestone: { kind: "state_change", summary: "Compaction checkpoint: pending", current_state: "pending", unresolved: ["Old blocker"],
      do_not_repeat: [], evidence_refs: [], ...extra } };
}

test("worker bridge does not reintroduce blockers copied into automatic compaction snapshots", async t => {
  const memory = await fixture(t, { notes: [], milestones: [checkpoint({ projection_snapshot: true })] });
  assert.equal(memory.unresolvedCount, 0);
  assert.equal(memory.noteTotal, 0);
  assert.equal(memory.projectionSnapshotsOmitted, 1);
  assert.equal(memory.supersededCount, 0);
});

test("worker bridge verifies legacy compaction provenance and preserves identical user-authored prose", async t => {
  const automated = checkpoint(), authored = checkpoint(), toolAuthored = checkpoint();
  const memory = await fixture(t, { notes: [], milestones: [automated, authored, toolAuthored] }, {
    eventNotes: [{ note: automated }, { note: authored, messageID: "msg_user_declaration" },
      { note: toolAuthored, callID: "call_user_declaration" }],
  });
  assert.equal(memory.projectionSnapshotsOmitted, 1);
  assert.equal(memory.noteTotal, 2);
  assert.equal(memory.unresolvedCount, 2);
  assert.deepEqual(new Set(memory.notes.map(note => note.ref)), new Set([authored.ref, toolAuthored.ref]));
});

test("worker bridge retains possible legacy checkpoints when original provenance is unavailable", async t => {
  const memory = await fixture(t, { notes: [], milestones: [checkpoint()] });
  assert.equal(memory.projectionSnapshotsOmitted, 0);
  assert.equal(memory.unresolvedCount, 1);
  assert.match(memory.coverageGaps.join("\n"), /unverified provenance; retained/);
});
