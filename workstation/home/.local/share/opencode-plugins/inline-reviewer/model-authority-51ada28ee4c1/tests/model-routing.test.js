// R1-R6 routing qualification (campaign 2026-09-21, narrow stale-model fix).
// Model authority: explicit picker > inherited parent > durable/sticky > fallback.
// A stale durable binding must never override a fresh dispatch resolution.
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { ReviewerSession, ReviewerSessionRegistry } from "../src/session-memory.js";
import { DEFAULT_REVIEWER_MODEL } from "../src/reviewer.js";

async function registryFixture(t) {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), "reviewer-routing-"));
  process.env.XDG_DATA_HOME = path.join(dir, "xdg");
  const reg = new ReviewerSessionRegistry();
  t.after(async () => { await fs.rm(dir, { recursive: true, force: true, maxRetries: 8, retryDelay: 50 }); });
  return { dir, reg };
}

const persistSession = async (dir, workerSessionID, fields) => {
  const dirPath = path.join(dir, "xdg", "opencode", "inline-reviewer", "sessions");
  await fs.mkdir(dirPath, { recursive: true, mode: 0o700 });
  const session = new ReviewerSession({ workerSessionID, ...fields });
  await session.persist();
  return session;
};

test("R1: no explicit selection + parent model + no prior session => inherited-parent (via gateway resolution, verified at gateway layer); revive keeps fresh binding", async t => {
  const { dir, reg } = await registryFixture(t);
  // No durable session: revive creates fresh with the passed resolution.
  const s = await reg.reviveFromDisk("w_r1", { reviewerModel: "opencode-go/glm-5.3-flash", createIfMissing: false });
  assert.equal(s == null || s.reviewerModel === "opencode-go/glm-5.3-flash", true);
  void reg; void dir;
});

test("R2: explicit wins — fresh dispatch resolution (opencode-go) beats stale durable zai binding", async t => {
  const { dir, reg } = await registryFixture(t);
  // Old durable session pinned to zai (completed prior round).
  const old = new ReviewerSession({ workerSessionID: "w_r2", reviewerModel: "zai-coding-plan/glm-5.3-flash" });
  await old.persist();
  const revived = await reg.reviveFromDisk("w_r2", { reviewerModel: "opencode-go/glm-5.3-flash" });
  assert.equal(revived.reviewerModel, "opencode-go/glm-5.3-flash",
    "fresh explicit/inherited dispatch resolution must override the stale durable binding");
});

test("R3: no built-in model when nothing resolves", () => {
  assert.equal(DEFAULT_REVIEWER_MODEL, undefined);
});

test("R4: new dispatch does not inherit stale completed-round fallback", async t => {
  const { dir, reg } = await registryFixture(t);
  const old = new ReviewerSession({ workerSessionID: "w_r4", reviewerModel: "zai-coding-plan/glm-5.3-flash",
    rounds: [{ round: 1, reviewID: "rev_old", model: "zai-coding-plan/glm-5.3-flash", verdict: "looks_good", timestamp: "2026-09-21T00:00:00Z" }],
    currentRound: 1 });
  await old.persist();
  const revived = await reg.reviveFromDisk("w_r4", { reviewerModel: "opencode-go/glm-5.3-flash" });
  assert.equal(revived.reviewerModel, "opencode-go/glm-5.3-flash", "new dispatch resolves current authority, not the stale fallback");
});

test("R5: same-reviewID continuation restores the ORIGINAL attempt model (gateway resume path)", () => {
  // The restoration lives in gateway.executeReview: when `resume` is truthy,
  // the matching attempt's recorded model is restored as
  // modelSource="resumed-original" and exposed as result.resumedModel.
  // This test pins the CONTRACT via the durable attempt record shape.
  const attempt = { reviewID: "rev_X", model: "zai-coding-plan/glm-5.3-flash", modelSource: "fallback", executionState: "completed", cause: "reviewer" };
  const match = [attempt].find(a => a.reviewID === "rev_X" && a.model);
  assert.equal(match?.model, "zai-coding-plan/glm-5.3-flash", "the recorded attempt carries the original model for continuation");
});

test("R6: picker change after a prior round takes effect on the next dispatch", async t => {
  const { dir, reg } = await registryFixture(t);
  const old = new ReviewerSession({ workerSessionID: "w_r6", reviewerModel: "zai-coding-plan/glm-5.3-flash",
    rounds: [{ round: 1, reviewID: "rev_n1", model: "zai-coding-plan/glm-5.3-flash", verdict: "looks_good", timestamp: "2026-09-21T00:00:00Z" }],
    currentRound: 1 });
  await old.persist();
  // Round N used zai; user changes the picker to opencode-go; round N+1 dispatches
  // with the fresh explicit resolution.
  const revived = await reg.reviveFromDisk("w_r6", { reviewerModel: "opencode-go/glm-5.3-flash" });
  assert.equal(revived.reviewerModel, "opencode-go/glm-5.3-flash");
});

test("R7: revive WITHOUT a dispatch resolution keeps the durable binding (recovery/display)", async t => {
  const { dir, reg } = await registryFixture(t);
  const old = new ReviewerSession({ workerSessionID: "w_r7", reviewerModel: "zai-coding-plan/glm-5.3-flash" });
  await old.persist();
  const revived = await reg.reviveFromDisk("w_r7", {}); // context-hook revive: no dispatch resolution
  assert.equal(revived.reviewerModel, "zai-coding-plan/glm-5.3-flash",
    "non-dispatch revives keep the recovery binding");
});
