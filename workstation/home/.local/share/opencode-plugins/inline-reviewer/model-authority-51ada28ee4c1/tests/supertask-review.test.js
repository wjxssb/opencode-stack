import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { createPlugin } from "../src/index.js";
import { createHostV2Plugin } from "../activation.js";
import { SessionIdentityRegistry, getReviewerIdentityStorageDir } from "../src/identity.js";
import { reviewerAcpContext } from "../src/acp-context.js";
import { checkReviewerTool } from "../src/permissions.js";

function host(directory) {
  let nativeExecutions = 0;
  const tools = new Map([["shell", {
    name: "shell",
    async execute() { nativeExecutions++; return { content: "native-shell" }; },
  }]]);
  const hooks = new Map();
  const ctx = {
    location: { directory },
    tool: {
      async transform(callback) {
        callback({
          get: (name) => tools.get(name),
          update: (name, update) => update(tools.get(name)),
          add: (tool) => tools.set(tool.name, tool),
        });
        return { async dispose() {} };
      },
      async hook(name, callback) {
        hooks.set(name, callback);
        return { async dispose() { hooks.delete(name); } };
      },
    },
    session: {
      async hook() { return { async dispose() {} }; },
    },
  };
  return { ctx, tools, hooks, get nativeExecutions() { return nativeExecutions; } };
}

test("review policy admits only the bounded SuperTask tool names", () => {
  for (const name of ["supertask_add", "supertask_status", "supertask_list", "supertask_get", "supertask_wait", "supertask_retry", "supertask_cancel"])
    assert.equal(checkReviewerTool(name, {}).allowed, true, name);
  for (const name of ["supertask_upgrade", "supertask_schedule"])
    assert.equal(checkReviewerTool(name, {}).code, "DENIED_SYSTEM_SIDE_EFFECT", name);
  for (const name of ["supertask_next", "supertask_exec", "superTask_add", "mcp_supertask_add", "supertask_add_evil", "arbitrary_tool"])
    assert.equal(checkReviewerTool(name, {}).code, "UNKNOWN_TOOL_CAPABILITY", name);
  assert.equal(checkReviewerTool("write", { filePath: "candidate.txt" }).allowed, false);
  assert.equal(checkReviewerTool("supertask_get", { path: "/home/user/.ssh/id_ed25519" }).code, "DENIED_SENSITIVE_PATH");
});

test("persisted child identity reaches the existing reviewer gate and real Bubblewrap shell without creating a Review obligation", async (t) => {
  assert.ok(process.env.XDG_DATA_HOME?.includes("review-supertask-state-"), "run with the isolated preload");
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "review-supertask-fixture-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const workspace = path.join(root, "workspace");
  fs.mkdirSync(workspace);
  fs.writeFileSync(path.join(workspace, "candidate.txt"), "unchanged\n");
  const v2 = host(workspace);
  let backend;
  const plugin = createHostV2Plugin({
    persistControls: true,
    scratchRoot: path.join(root, "scratch"),
    reviewer: { model: "fixture/reviewer", async review() { throw new Error("Review lifecycle must not start"); } },
  }, (options) => (backend = createPlugin(options)));
  t.after(await plugin.setup(v2.ctx));

  const parentID = "ses_fixture_review_parent";
  const childID = "ses_fixture_supertask_child";
  const bridgeIdentity = new SessionIdentityRegistry({ persist: true });
  bridgeIdentity.markReviewerSession(parentID, { source: "fixture-existing-review" });
  assert.equal(bridgeIdentity.isReviewerSession(parentID), true);
  assert.equal(backend.identity.isReviewerSession(childID), false);
  // The bridge verifies owner/agent/permission ancestry before this existing API.
  // Its authorization logic is tested by the bridge, not duplicated in Review.
  bridgeIdentity.markReviewerSession(childID, { source: "supertask-child", parentSessionID: parentID, persist: true });
  assert.ok(fs.existsSync(path.join(getReviewerIdentityStorageDir(), childID)));
  assert.equal(backend.identity.isReviewerSession(childID), true);
  assert.equal(new SessionIdentityRegistry({ persist: true }).isReviewerSession(childID), true, "identity survives registry reload");

  const context = { sessionID: childID, agent: "reviewer", messageID: "msg_fixture", id: "call_fixture" };
  const before = v2.hooks.get("execute.before");
  await before({ ...context, tool: "supertask_add", input: { name: "inspect child", prompt: "read the candidate" } });
  await assert.rejects(() => before({ ...context, tool: "supertask_upgrade", input: {} }), /reviewer role cannot run/);
  await assert.rejects(() => before({ ...context, tool: "arbitrary_tool", input: {} }), /unknown capability/);

  const input = { command: "cat candidate.txt", timeout: 5000 };
  await before({ ...context, tool: "shell", input });
  const read = await v2.tools.get("shell").execute(input, context);
  assert.equal(read.metadata.bwrap, true);
  assert.equal(read.output.exit, 0);
  assert.equal(read.output.output.trim(), "unchanged");

  // The established command policy admits interpreter probes; the OS mount
  // boundary must still prevent mutation, even without a shell denylist hit.
  const mutation = { command: 'python3 -c "open(\'candidate.txt\', \'w\').write(\'altered\')"', timeout: 5000 };
  await before({ ...context, tool: "shell", input: mutation });
  const denied = await v2.tools.get("shell").execute(mutation, context);
  assert.equal(denied.metadata.bwrap, true);
  assert.notEqual(denied.output.exit, 0);
  assert.match(denied.output.output, /Read-only file system|EROFS/);
  assert.equal(fs.readFileSync(path.join(workspace, "candidate.txt"), "utf8"), "unchanged\n");
  assert.equal(v2.nativeExecutions, 0, "restricted child never reaches the unrestricted original executor");

  assert.equal(await backend.gateway.sessions.findWorkerSessionID(childID), null);
  assert.equal(await reviewerAcpContext({ sessionID: childID, identity: backend.identity, sessions: backend.gateway.sessions }), null);
  assert.equal(backend.gateway.sessions.get(parentID), null);
  const scratch = backend.scratch.activeFor(childID);
  assert.ok(scratch, "the existing shell wrapper owns a separate scratch context");
  assert.equal(scratch.reviewerSessionID, childID);
  await backend.scratch.endRound(childID);

  await v2.tools.get("shell").execute({ command: "printf ordinary" }, { ...context, sessionID: "ses_fixture_ordinary", agent: "build" });
  assert.equal(v2.nativeExecutions, 1, "ordinary sessions keep their original executor");
});
