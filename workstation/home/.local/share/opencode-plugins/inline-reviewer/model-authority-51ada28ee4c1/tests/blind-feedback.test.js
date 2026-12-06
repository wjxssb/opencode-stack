import test from "node:test";
import assert from "node:assert/strict";
import { createReviewContextTools } from "../src/review-context-tools.js";
import { buildContextPack, extractEffectiveContext, formatContextPackPrompt } from "../src/context-pack.js";
import { buildReviewPrompt } from "../src/reviewer.js";

const caller = { sessionID: "reviewer" };
const toolsFor = messages => createReviewContextTools({
  isReviewerSession: id => id === "reviewer",
  resolveWorkerSession: async () => "worker",
  getSessionContext: async () => messages,
});
const toolMessage = (part, id = "run-tests") => ({ id, type: "assistant", content: [part] });

test("normalized tool evidence preserves native call identity, exit metadata and the exact host record", async () => {
  const metadata = { exitCode: 7, receipt: { ref: "blob_failure", reason: "assertion failed" }, flags: [false, null] };
  const message = toolMessage({ id: "part-native", callID: "run_regressions", type: "tool", name: "shell", state: {
    status: "completed", input: { command: "node --test retry.test.js" },
    content: [{ type: "text", text: "# fail 1\n" }], metadata,
  } });
  const result = JSON.parse((await toolsFor([message]).expand.execute({ messageID: message.id }, caller)).output);
  assert.deepEqual(result.raw, message);
  assert.equal(result.tools[0].callID, "run_regressions");
  assert.equal(result.tools[0].status, "completed");
  assert.deepEqual(result.tools[0].metadata, metadata);
  const effective = extractEffectiveContext([message]);
  assert.equal(effective.recentTools[0].callID, "run_regressions");
  assert.equal(effective.recentTools[0].exitCode, 7);
  const prompt = formatContextPackPrompt(buildContextPack({ effectiveContext: effective }));
  assert.match(prompt, /callID: run_regressions\) · exitCode: 7/);
  assert.match(prompt, /completed is a lifecycle status, not proof of success/);
});

test("tool identity aliases remain consistent across expansion and the initial pack", async () => {
  for (const identity of [{ callId: "camel-call" }, { call_id: "snake-call" }, { id: "legacy-call" }]) {
    const expected = Object.values(identity)[0];
    const message = toolMessage({ ...identity, type: "tool", name: "read", state: {} });
    const result = JSON.parse((await toolsFor([message]).expand.execute({ messageID: message.id }, caller)).output);
    assert.equal(result.tools[0].callID, expected);
    assert.equal(extractEffectiveContext([message]).recentTools[0].callID, expected);
    assert.equal(result.tools[0].metadata, null);
  }
});

test("large metadata stays outside the initial prompt while recorded exit zero remains visible", () => {
  const message = toolMessage({ callID: "actual-call", type: "tool", name: "shell", state: {
    status: "completed", metadata: { exitCode: 0, diagnostic: "DO_NOT_COPY_TO_PROMPT".repeat(20000) },
  } });
  const effective = extractEffectiveContext([message]);
  assert.equal(effective.recentTools[0].exitCode, 0);
  assert.equal(effective.recentTools[0].metadata, undefined);
  const prompt = formatContextPackPrompt(buildContextPack({ effectiveContext: effective }));
  assert.match(prompt, /callID: actual-call\) · exitCode: 0/);
  assert.match(prompt, /review_context_expand for complete tool metadata/);
  assert.doesNotMatch(prompt, /DO_NOT_COPY_TO_PROMPT/);
  assert.ok(Buffer.byteLength(prompt, "utf8") < 12000);
});

test("Unicode and escaped metadata paginate within the byte budget and reconstruct the complete original JSON", async () => {
  const message = toolMessage({ callID: "large-metadata-call", type: "tool", name: "shell", state: {
    status: "completed", metadata: {
      diagnostic: "界".repeat(10000) + "🙂".repeat(6000) + '\u0000\n"\\'.repeat(1200),
      exitCode: 0, receipt: { ref: "blob_last_byte" },
    },
  } });
  const tools = toolsFor([message]);
  const chunks = [];
  let offset = 0, revision;
  do {
    const result = await tools.expand.execute({ messageID: message.id, offset, revision }, caller);
    assert.ok(Buffer.byteLength(result.output, "utf8") <= 24000, "the complete encoded response must fit the host byte budget");
    const page = JSON.parse(result.output);
    assert.equal(page.format, "host-message-json");
    assert.equal(page.offset, offset);
    if (revision) assert.equal(page.revision, revision);
    chunks.push(page.content);
    if (page.next_offset !== null) assert.ok(page.next_offset > offset);
    offset = page.next_offset;
    revision = page.revision;
  } while (offset !== null);
  assert.ok(chunks.length > 1);
  assert.equal(chunks.join(""), JSON.stringify(message));
  assert.deepEqual(JSON.parse(chunks.join("")), message);
});

test("prompt and exposed tool descriptions distinguish retained transcript coverage from trace records", async () => {
  const tools = toolsFor([]);
  assert.match(tools.search.description, /retained host-visible transcript/);
  assert.match(tools.search.description, /Trace recordings may contain events absent/);
  assert.match(tools.expand.description, /exact retained host-visible message/);
  const prompt = buildReviewPrompt({ contextPack: buildContextPack({}) });
  assert.doesNotMatch(prompt, /entire durable worker transcript|full host-visible transcript/);
  assert.match(prompt, /retained pre-compaction records/);
  assert.match(prompt, /a trace event can exist even when its host message is absent/);
  const missing = (await tools.expand.execute({ messageID: "trace-only-message" }, caller)).output;
  assert.match(missing, /not found in the retained bound worker session transcript/);
  assert.match(missing, /Trace recordings may still contain related events/);
});

test("an empty action capture stream does not conceal independently retained tool activity", () => {
  const effectiveContext = extractEffectiveContext([toolMessage({ callID: "executed-test", type: "tool", name: "shell",
    state: { status: "completed", metadata: { exitCode: 0 } } })]);
  const prompt = formatContextPackPrompt(buildContextPack({ round: 2, effectiveContext, actions: [] }));
  assert.match(prompt, /callID: executed-test/);
  const section = prompt.split("### 8. Actions & Events")[1].split("### 11.")[0];
  assert.match(section, /Source: the inline-reviewer action\/event capture stream/);
  assert.match(section, /Mode: delta \(round 2\) — entries supplied by this capture stream/);
  assert.match(section, /does not establish that no worker activity occurred/);
  assert.match(section, /review_context_search \/ review_context_expand and trace_find \/ trace_expand/);
  assert.doesNotMatch(section, /No actions or events were captured for this round/);
});
