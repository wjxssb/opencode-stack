// R1: Explicit review tool & persistent reviewer binding.
//
// Covers, per LOOPRAIL_TASK.md:
//   1. Ordinary tools (read, edit, write, bash) execute WITHOUT calling the
//      reviewer (client.calls.length === 0) — the automatic per-tool audit
//      path is gone.
//   2. Worker calling review({ focus }) invokes the reviewer and returns
//      { verdict, feedback, reviewID }.
//   3. changes_requested returns as a valid result and does not throw or
//      block subsequent actions.
//   4. Reviewer session cannot call review (recursion guard).
//   5. Reviewer permissions deny edit/write.
//   6. When review is OFF (enabled: false), review() returns disabled
//      without calling the reviewer model.
//   7. Fail-safe handling for timeouts and errors without throwing
//      unhandled exceptions.
//
// The security tests carried over from Phase 2 (reviewer permission
// isolation, identity binding, fail-safe posture) are preserved: the old
// blocking-gate behavior was retracted by SPEC_AMENDMENT.md, but the
// reviewer's own isolation is not.

import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";

import plugin, {
  PLUGIN_ID,
  REVIEW_TOOL_NAME,
  VERDICT_VALUES,
  GateDeniedError,
  SessionIdentityRegistry,
  createPlugin,
  createReviewer,
  generateReviewID,
  parseVerdict,
  checkReviewerTool,
  isReadOnlyShellCommand,
} from "../src/index.js";

// ---------------------------------------------------------------------------
// Fixtures
// ---------------------------------------------------------------------------

const WORKER_CONTEXT = "worker implementing R1 of opencode-inline-reviewer in /repo";

const LOOKS_GOOD_TEXT = [
  "The checkpoint is coherent and the proposed changes match the task.",
  'REVIEW_VERDICT: {"verdict":"looks_good","reason":"direction is sound and changes are reversible","feedback":"no blockers; note the rollback step for the next stage"}',
].join("\n");

const CHANGES_REQUESTED_TEXT = [
  "The change overwrites the only copy of the config file.",
  'REVIEW_VERDICT: {"verdict":"changes_requested","reason":"destroys the only config copy","feedback":"keep a backup before overwriting"}',
].join("\n");

const NEEDS_CONTEXT_TEXT = [
  "I cannot evaluate the concurrency semantics from the material provided.",
  'REVIEW_VERDICT: {"verdict":"needs_context","reason":"no concurrency context was provided","feedback":"include the affected call sites"}',
].join("\n");

/**
 * Fake reviewer model client.
 * behavior: "looks_good" | "changes_requested" | "needs_context" |
 *           "no-marker" | "hang" | "throw" | "null"
 */
function makeFakeClient(behavior = "looks_good") {
  const calls = [];
  const generate = async ({ model, prompt, signal } = {}) => {
    calls.push({ model, prompt, signal });
    if (behavior === "hang") return new Promise(() => {}); // never settles
    if (behavior === "throw") throw new Error("reviewer backend exploded");
    if (behavior === "null") return null;
    await new Promise((resolve) => setTimeout(resolve, 5));
    if (behavior === "changes_requested") return CHANGES_REQUESTED_TEXT;
    if (behavior === "needs_context") return NEEDS_CONTEXT_TEXT;
    if (behavior === "no-marker") return "I think this is probably fine, but I will not follow the protocol.";
    return LOOKS_GOOD_TEXT;
  };
  return { calls, generate };
}

/**
 * Fake OpenCode host: drives the plugin's hook contract exactly the way the
 * runtime does — `tool.execute.before` first; then the tool executes (once);
 * then `tool.execute.after` observes the result. `review(args, opts)` calls
 * the native review tool the way the host would: model-supplied args plus a
 * host-provided context carrying the trusted identity.
 */
async function makeHost({ client = makeFakeClient("looks_good"), reviewTimeoutMs = 2000, pluginOptions = {} } = {}) {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), "oir-"));
  const shellCommands = [];

  const tools = {
    // Real side effects against the real filesystem:
    write: async (args) => {
      await fs.mkdir(path.dirname(args.path), { recursive: true });
      await fs.writeFile(args.path, args.content ?? "", "utf8");
      return { written: args.path };
    },
    edit: async (args) => {
      const before = await fs.readFile(args.path, "utf8");
      if (!before.includes(args.oldString)) throw new Error("oldString not found");
      await fs.writeFile(args.path, before.replaceAll(args.oldString, args.newString), "utf8");
      return { edited: args.path };
    },
    patch: async () => {
      await fs.writeFile(path.join(dir, "patched.txt"), "patched", "utf8");
      return { patched: true };
    },
    shell: async (args) => {
      shellCommands.push(args.command);
      return { stdout: "ok", command: args.command };
    },
    bash: async (args) => {
      shellCommands.push(args.command);
      return { stdout: "ok", command: args.command };
    },
    // Read-only tools:
    read: async () => ({ content: "file content" }),
    glob: async () => ({ files: ["a.js"] }),
    grep: async () => ({ matches: [] }),
    lsp: async () => ({ diagnostics: [] }),
    trace_status: async () => ({ memory: "ok" }),
    trace_find: async () => ({ candidates: [] }),
    trace_expand: async () => ({ text: "evidence" }),
  };

  const plugin = createPlugin({ reviewerModel: "fixture/reviewer",
    reviewerClient: client,
    reviewTimeoutMs,
    workerContext: WORKER_CONTEXT,
    controlsPath: path.join(dir, "controls.json"),
    ...pluginOptions,
  });

  const executions = { count: 0, results: [] };
  let hooks = null;

  async function invoke(tool, args, { sessionID = "ses_worker_1", callID = "call_1", messageID = "msg_1" } = {}) {
    hooks ??= await plugin.server({}, {});
    const input = { tool, sessionID, callID, messageID };
    const output = { args: JSON.parse(JSON.stringify(args)) };
    try {
      await hooks["tool.execute.before"](input, output);
    } catch (error) {
      return { blocked: true, error };
    }
    // Ordinary tools always run: the gate no longer audits them.
    executions.count += 1;
    const result = await tools[tool](output.args);
    executions.results.push({ tool, result });
    await hooks["tool.execute.after"]({ ...input, status: "completed" }, { result });
    return { blocked: false, result };
  }

  /**
   * Call the native `review` tool exactly the way the host would: args come
   * from the model, the session/call/message identity comes from the host
   * context (trusted, not model-supplied).
   */
  async function review(args = {}, { sessionID = "ses_worker_1", callID = "call_review_1", messageID = "msg_review_1", ...extra } = {}) {
    hooks ??= await plugin.server({}, {});
    const context = { sessionID, callID, messageID, ...extra };
    try {
      const result = await hooks.tool[REVIEW_TOOL_NAME].execute(args, context);
      return { blocked: false, result };
    } catch (error) {
      return { blocked: true, error };
    }
  }

  return { plugin, invoke, review, executions, shellCommands, dir };
}

/**
 * Fake OpenCode V2 plugin context: `ctx.tool.register`/`add` registers the
 * native review tool and returns a registration with `dispose()`;
 * `ctx.tool.hook(name, callback)` registers execute hooks;
 * `ctx.event.subscribe({ signal })` returns an async iterable of events.
 * `publish(event)` feeds the subscribed stream the way the server would.
 */
function makeV2Context({ withRegister = true, withAdd = false } = {}) {
  const hooks = {};
  const registered = {};
  const disposals = [];
  const events = [];
  const waiters = [];
  let aborted = false;
  const registrationFor = (name) => ({
    dispose: async () => {
      disposals.push(name);
    },
  });
  const ctx = {
    generate: {
      text: async () => null,
    },
    tool: {
      hook: (name, callback) => {
        hooks[name] = callback;
        return registrationFor(`hook:${name}`);
      },
      ...(withRegister
        ? {
            register: (name, def) => {
              registered[name] = def;
              return registrationFor(name);
            },
          }
        : {}),
      ...(withAdd
        ? {
            add: (name, def) => {
              registered[name] = def;
              return registrationFor(name);
            },
          }
        : {}),
    },
    event: {
      subscribe({ signal } = {}) {
        if (signal) {
          signal.addEventListener("abort", () => {
            aborted = true;
            for (const wake of waiters.splice(0)) wake();
          });
        }
        return {
          [Symbol.asyncIterator]() {
            return {
              async next() {
                if (events.length > 0) return { value: events.shift(), done: false };
                if (aborted) return { value: undefined, done: true };
                await new Promise((resolve) => waiters.push(resolve));
                if (events.length > 0) return { value: events.shift(), done: false };
                return { value: undefined, done: true };
              },
            };
          },
        };
      },
    },
  };
  return {
    ctx,
    hooks,
    registered,
    disposals,
    publish: (event) => {
      events.push(event);
      const wake = waiters.shift();
      if (wake) wake();
    },
  };
}

// ---------------------------------------------------------------------------
// 0. Plugin contract
// ---------------------------------------------------------------------------

import { REVIEW_WORKFLOW } from "../src/index.js";

const REVIEW_TOOL_DESC =
  "Request an independent review from the persistent Reviewer on the current task and proposed changes. " +
  REVIEW_WORKFLOW + " Use the " +
  "structured fields to say WHY you are asking: questions (difficulties, confusions, things you could not settle) and " +
  "claims (facts you believe hold that the Reviewer should verify). " +
  "The Reviewer treats handoff/questions/claims as unverified claims and checks them against the user's messages, the trace memory and the repository.";

test("plugin contract: server() exposes the native review tool with hooks and event", async () => {
  assert.equal(plugin.id, "opencode-inline-reviewer");
  assert.equal(PLUGIN_ID, "opencode-inline-reviewer");
  assert.equal(typeof plugin.server, "function");
  assert.equal(typeof plugin.setup, "function");
  assert.equal(typeof plugin.executeReview, "function");

  const hooks = await plugin.server({}, {});
  const reviewTool = hooks.tool?.[REVIEW_TOOL_NAME];
  assert.equal(typeof reviewTool, "object");
  assert.equal(REVIEW_TOOL_NAME, "review");
  assert.equal(reviewTool.name, "review");
  assert.equal(
    reviewTool.description,
    REVIEW_TOOL_DESC,
  );
  assert.equal(typeof reviewTool.execute, "function");
  assert.deepEqual(reviewTool.args.focus, {
    type: "string",
    description: "Optional review focus or specific questions",
    optional: true,
  });
  assert.equal(typeof hooks["tool.execute.before"], "function");
  assert.equal(typeof hooks["tool.execute.after"], "function");
  assert.equal(typeof hooks.event, "function");
});

test("plugin contract: setup() registers the native review tool and keeps the hooks", async () => {
  const v2 = makeV2Context();
  const p = createPlugin({ reviewerModel: "fixture/reviewer", reviewerClient: makeFakeClient("looks_good") });
  const cleanup = await p.setup(v2.ctx);

  assert.equal(typeof v2.registered[REVIEW_TOOL_NAME], "object");
  assert.equal(
    v2.registered[REVIEW_TOOL_NAME].description,
    REVIEW_TOOL_DESC,
  );
  assert.equal(typeof v2.registered[REVIEW_TOOL_NAME].execute, "function");
  // The registered definition is live: calling it dispatches a review.
  const result = await v2.registered[REVIEW_TOOL_NAME].execute({ focus: "via v2" }, { sessionID: "ses_v2" });
  assert.equal(result.verdict, "looks_good");
  assert.equal(typeof result.reviewID, "string");

  assert.equal(typeof v2.hooks["execute.before"], "function");
  assert.equal(typeof v2.hooks["execute.after"], "function");

  assert.equal(typeof cleanup, "function");
  await cleanup();
  assert.ok(v2.disposals.includes(REVIEW_TOOL_NAME));
  assert.ok(v2.disposals.includes("hook:execute.before"));
  assert.ok(v2.disposals.includes("hook:execute.after"));
});

test("plugin contract: setup() falls back to ctx.tool.add when register is absent", async () => {
  const v2 = makeV2Context({ withRegister: false, withAdd: true });
  const p = createPlugin({ reviewerModel: "fixture/reviewer", reviewerClient: makeFakeClient("looks_good") });
  const cleanup = await p.setup(v2.ctx);
  assert.equal(typeof v2.registered[REVIEW_TOOL_NAME], "object");
  assert.equal(typeof v2.hooks["execute.before"], "function");
  assert.equal(typeof cleanup, "function");
  await cleanup();
});

test("plugin contract: setup() tolerates a context without tool/event capabilities", async () => {
  const p = createPlugin({ reviewerModel: "fixture/reviewer", reviewerClient: makeFakeClient("looks_good") });
  const cleanup = await p.setup(null);
  assert.equal(cleanup, undefined);
});

test("plugin contract: createPlugin instances are isolated", () => {
  const a = createPlugin({ reviewerModel: "fixture/reviewer", reviewerClient: makeFakeClient() });
  const b = createPlugin({ reviewerModel: "fixture/reviewer", reviewerClient: makeFakeClient() });
  a.identity.markReviewerSession("ses_rev");
  assert.equal(a.identity.isReviewerSession("ses_rev"), true);
  assert.equal(b.identity.isReviewerSession("ses_rev"), false);
  a.setReviewEnabled(false);
  assert.equal(a.isReviewEnabled(), false);
  assert.equal(b.isReviewEnabled(), true);
});

// ---------------------------------------------------------------------------
// 1. Ordinary tools never trigger the reviewer
// ---------------------------------------------------------------------------

test("ordinary tools: read/edit/write/bash execute WITHOUT calling the reviewer", async () => {
  const client = makeFakeClient("looks_good");
  const host = await makeHost({ client });
  const target = path.join(host.dir, "free.txt");
  await fs.writeFile(target, "alpha", "utf8");

  const read = await host.invoke("read", { path: target });
  assert.equal(read.blocked, false);
  assert.deepEqual(read.result, { content: "file content" });

  const edit = await host.invoke("edit", { path: target, oldString: "alpha", newString: "beta" });
  assert.equal(edit.blocked, false);
  assert.equal(await fs.readFile(target, "utf8"), "beta"); // real side effect

  const write = await host.invoke("write", { path: path.join(host.dir, "w.txt"), content: "new file" });
  assert.equal(write.blocked, false);

  const bash = await host.invoke("bash", { command: "echo done" });
  assert.equal(bash.blocked, false);

  assert.equal(host.executions.count, 4);
  assert.equal(client.calls.length, 0); // no audit request, no reviewer tokens
  assert.deepEqual(host.shellCommands, ["echo done"]);

  // The gate logged pass-throughs, never a review.
  const phases = host.plugin.gateway.observed.map((e) => e.phase);
  assert.ok(!phases.includes("reviewed"));
  assert.ok(phases.filter((p) => p === "passed-through").length >= 4);
});

test("ordinary tools: a work sequence never creates a review request", async () => {
  const client = makeFakeClient("looks_good");
  const host = await makeHost({ client });
  for (const i of [1, 2, 3]) {
    const out = await host.invoke("write", { path: path.join(host.dir, `f${i}.txt`), content: `c${i}` });
    assert.equal(out.blocked, false);
  }
  const shell = await host.invoke("shell", { command: "ls -la" });
  assert.equal(shell.blocked, false);
  assert.equal(client.calls.length, 0);
  assert.equal(host.executions.count, 4);
  assert.ok(!host.plugin.gateway.observed.some((e) => e.phase === "reviewed"));
});

// ---------------------------------------------------------------------------
// 2. Explicit review tool (worker-initiated)
// ---------------------------------------------------------------------------

test("explicit review: worker review({ focus }) invokes the reviewer once and returns a structured verdict", async () => {
  const client = makeFakeClient("looks_good");
  const host = await makeHost({ client });
  const out = await host.review({ focus: "check the restore semantics" });
  assert.equal(out.blocked, false);
  assert.equal(client.calls.length, 1);
  const result = out.result;
  assert.equal(result.verdict, "looks_good");
  assert.equal(typeof result.reason, "string");
  assert.equal(typeof result.feedback, "string");
  assert.match(result.reviewID, /^rev_\d+_[0-9a-z]+$/);
  assert.equal(result.disabled, undefined);

  const prompt = client.calls[0].prompt;
  assert.match(prompt, /check the restore semantics/); // the focus
  assert.match(prompt, /worker implementing R1 of opencode-inline-reviewer in \/repo/); // worker context
  assert.match(prompt, /- sessionID: ses_worker_1/); // host-provided identity
  assert.match(prompt, /- callID: call_review_1/);
  assert.match(prompt, /- messageID: msg_review_1/);
  assert.match(prompt, /REVIEW_VERDICT:/); // decision protocol
  assert.match(prompt, /looks_good/);
  assert.doesNotMatch(prompt, /Pending tool call/); // no per-tool audit framing
  assert.doesNotMatch(prompt, /- tool: write/);
});

test("explicit review: empty args are valid (focus is optional)", async () => {
  const client = makeFakeClient("looks_good");
  const host = await makeHost({ client });
  const out = await host.review({});
  assert.equal(out.blocked, false);
  assert.equal(out.result.verdict, "looks_good");
  assert.equal(client.calls.length, 1);
  assert.match(client.calls[0].prompt, /\(none provided\)/); // no focus supplied
});

test("explicit review: consecutive reviews dispatch separately with distinct reviewIDs", async () => {
  const client = makeFakeClient("looks_good");
  const host = await makeHost({ client });
  const first = await host.review({ focus: "one" });
  const second = await host.review({ focus: "two" });
  assert.equal(first.blocked, false);
  assert.equal(second.blocked, false);
  assert.notEqual(first.result.reviewID, second.result.reviewID);
  assert.equal(client.calls.length, 2);
});

test("explicit review: changes_requested returns as a valid result and does not block subsequent tools", async () => {
  const client = makeFakeClient("changes_requested");
  const host = await makeHost({ client });
  const out = await host.review({ focus: "is the config change safe?" });
  assert.equal(out.blocked, false); // audit feedback, not a plugin exception
  assert.equal(out.result.verdict, "changes_requested");
  assert.equal(out.result.feedback, "keep a backup before overwriting");
  assert.equal(typeof out.result.reviewID, "string");
  assert.equal(client.calls.length, 1);

  // The worker keeps working: the next ordinary tool runs normally and does
  // not get a review gate appended to it.
  const target = path.join(host.dir, "after-review.txt");
  const next = await host.invoke("write", { path: target, content: "ok" });
  assert.equal(next.blocked, false);
  assert.equal(host.executions.count, 1);
  assert.equal(await fs.readFile(target, "utf8"), "ok");
  assert.equal(client.calls.length, 1); // no new audit request for the write
});

test("explicit review: executeReview exposes the structured result on the plugin", async () => {
  const client = makeFakeClient("looks_good");
  const host = await makeHost({ client });
  const result = await host.plugin.executeReview({
    focus: "focus via api",
    sessionID: "ses_worker_api",
    callID: "call_api",
    messageID: "msg_api",
  });
  assert.equal(result.verdict, "looks_good");
  assert.equal(typeof result.reason, "string");
  assert.match(result.reviewID, /^rev_\d+_[0-9a-z]+$/);
  assert.equal(result.disabled, undefined);
  assert.equal(client.calls.length, 1);
  const prompt = client.calls[0].prompt;
  assert.match(prompt, /focus via api/);
  assert.match(prompt, /- sessionID: ses_worker_api/);
  assert.match(prompt, /- callID: call_api/);
});

// ---------------------------------------------------------------------------
// 3. Recursion guard & reviewer permission boundary
// ---------------------------------------------------------------------------

test("recursion guard: a reviewer session cannot call the review tool (hook path)", async () => {
  const client = makeFakeClient("looks_good");
  const host = await makeHost({ client });
  host.plugin.identity.markReviewerSession("ses_reviewer_rg1");
  const hooks = await host.plugin.server({}, {});
  await assert.rejects(
    hooks["tool.execute.before"]({ tool: "review", sessionID: "ses_reviewer_rg1", callID: "c" }, { args: {} }),
    (error) => error instanceof GateDeniedError && error.decision.cause === "review-recursion",
  );
  assert.equal(client.calls.length, 0);
});

test("recursion guard: executeReview rejects a reviewer session (API path)", async () => {
  const client = makeFakeClient("looks_good");
  const host = await makeHost({ client });
  host.plugin.identity.markReviewerSession("ses_reviewer_rg2");
  await assert.rejects(
    host.plugin.executeReview({ sessionID: "ses_reviewer_rg2", focus: "x" }),
    (error) => error instanceof GateDeniedError && error.decision.cause === "review-recursion",
  );
  assert.equal(client.calls.length, 0);
});

test("recursion guard: the review tool execute rejects a reviewer context", async () => {
  const client = makeFakeClient("looks_good");
  const host = await makeHost({ client });
  host.plugin.identity.markReviewerSession("ses_reviewer_rg3");
  const hooks = await host.plugin.server({}, {});
  await assert.rejects(
    hooks.tool[REVIEW_TOOL_NAME].execute({ focus: "recursive?" }, { sessionID: "ses_reviewer_rg3" }),
    (error) => error instanceof GateDeniedError && error.decision.cause === "review-recursion",
  );
  assert.equal(client.calls.length, 0);
});

test("recursion guard: reviewer-originated mutations are denied without review and without side effects", async () => {
  const client = makeFakeClient("looks_good");
  const host = await makeHost({ client });
  host.plugin.identity.markReviewerSession("ses_reviewer_mut");

  const target = path.join(host.dir, "mutated.txt");
  const out = await host.invoke("write", { path: target, content: "boom" }, { sessionID: "ses_reviewer_mut" });
  assert.equal(out.blocked, true);
  assert.ok(out.error instanceof GateDeniedError);
  assert.equal(out.error.decision.cause, "reviewer-permissions");
  assert.equal(client.calls.length, 0); // never recursively triggers the reviewer
  await assert.rejects(fs.access(target)); // zero side effects
  assert.equal(host.executions.count, 0);
});

test("recursion guard: reviewer sessions run investigation tools without review", async () => {
  const client = makeFakeClient("looks_good");
  const host = await makeHost({ client });
  host.plugin.identity.markReviewerSession("ses_reviewer_1");

  const read = await host.invoke("read", { path: "/repo/a.js" }, { sessionID: "ses_reviewer_1" });
  assert.equal(read.blocked, false);
  assert.equal(client.calls.length, 0);

  const status = await host.invoke("shell", { command: "git status" }, { sessionID: "ses_reviewer_1" });
  assert.equal(status.blocked, false);
  assert.equal(client.calls.length, 0);
  assert.deepEqual(host.shellCommands, ["git status"]);
});

// ---------------------------------------------------------------------------
// 4. Reviewer role permissions (carried over from Phase 2)
// ---------------------------------------------------------------------------

test("permissions: reviewer role allows only investigation tools", () => {
  for (const tool of ["read", "glob", "grep", "lsp", "trace_status", "trace_find", "trace_expand", "webfetch", "websearch"]) {
    assert.equal(checkReviewerTool(tool, { path: "x" }).allowed, true, tool);
  }
  for (const tool of ["edit", "write", "patch", "apply_patch", "task"]) {
    assert.equal(checkReviewerTool(tool, {}).allowed, false, tool);
  }
  assert.equal(checkReviewerTool("unregistered_mcp_tool", {}).allowed, false); // unknown capability fails closed
  assert.equal(checkReviewerTool("shell", { command: "git status" }).allowed, true);
  assert.equal(checkReviewerTool("shell", { command: "rm -rf /tmp/x" }).allowed, false);
  assert.equal(checkReviewerTool(null, {}).allowed, false);
});

test("permissions: read-only shell classification (allowlist)", () => {
  const allowed = [
    "ls -la",
    "cat README.md",
    "rg 'gate' src",
    "grep -rn TODO .",
    "wc -l package.json",
    "git status",
    "git diff --staged",
    "git log -n 5",
    "git show HEAD",
    "git ls-files",
    "git branch -v",
    "git remote -v",
    "git tag -l",
    "git diff | grep added",
    "git stash list",
    "git stash show",
    "git stash show stash@{0}",
    "git reflog",
    "git reflog -g",
    "git reflog show",
    "find . -name '*.js'",
    "find . -name '*.js' -print",
    "echo done 2>&1",
    "sort file.txt",
    "sort -n -r file.txt",
    "fd . src",
    "fd -t js .",
    "yq '.a' f.yml",
    "cat a < b",
    "npm run build",
    "pnpm build",
    "npm test",
    "npm run test",
    "node --test tests/",
    "node app.js",
  ];
  for (const command of allowed) {
    assert.equal(isReadOnlyShellCommand(command).readOnly, true, command);
  }
});

test("permissions: read-only shell classification (denied)", () => {
  const denied = [
    "",
    "rm -rf /tmp/x",
    "git commit -m msg",
    "git push origin main",
    "npm install lodash",
    "env",
    "env FOO=bar",
    "env FOO=bar BAZ=qux",
    "printenv",
    "printenv PATH",
    "cat .env",
    "grep secret .env.local",
    "cat ~/.ssh/id_rsa",
    "cat /home/frank/.opencode/service.json",
    "echo hi > out.txt",
    "ls; rm x",
    "ls && rm x",
    "ls || rm x",
    "cat file | tee out",
    "find . -delete",
    "find . -exec rm -rf {} -print",
    "xargs rm",
    "git branch new-branch",
    "git remote add origin url",
    "sh -c 'rm -rf x'",
    "$(reboot)",
    "curl -O http://x",
    "sed -i s/a/b/ f",
    "truncate -s 0 f",
  ];
  for (const command of denied) {
    assert.equal(isReadOnlyShellCommand(command).readOnly, false, command);
  }
});

test("permissions: shell escape hardening (env/sort/find/fd/yq/git)", () => {
  // `env` must not be able to run a subcommand; only bare env or
  // KEY=VALUE pairs (environment printout) are read-only.
  const envEscapes = [
    "env rm -rf x",
    "env git commit",
    "env -i rm x",
    "env FOO=bar rm x",
    "env -u FOO",
  ];
  for (const command of envEscapes) {
    assert.equal(isReadOnlyShellCommand(command).readOnly, false, command);
  }

  // `sort` must not be able to write output files.
  const sortEscapes = [
    "sort -o out.txt in.txt",
    "sort -oout.txt in.txt",
    "sort --output out.txt in.txt",
    "sort --output=out.txt in.txt",
  ];
  for (const command of sortEscapes) {
    assert.equal(isReadOnlyShellCommand(command).readOnly, false, command);
  }

  // `find` must not be able to write files or execute commands on matches.
  const findEscapes = [
    "find . -fprint out.txt",
    "find . -fprintf out.txt '%p\\n'",
    "find . -fls listing",
    "find . -delete",
    "find . -exec rm -rf {} -print",
    "find . -execdir rm {} -print",
    "find . -ok rm {} -print",
    "find . -okdir rm {} -print",
  ];
  for (const command of findEscapes) {
    assert.equal(isReadOnlyShellCommand(command).readOnly, false, command);
  }

  // `fd` must not be able to run commands on matches.
  const fdEscapes = ["fd -x rm .", "fd -X rm .", "fd --exec rm .", "fd --exec-batch rm ."];
  for (const command of fdEscapes) {
    assert.equal(isReadOnlyShellCommand(command).readOnly, false, command);
  }

  // `yq` must not be able to edit files in place.
  const yqEscapes = ["yq -i '.x = 1' f.yml", "yq --inplace '.x = 1' f.yml"];
  for (const command of yqEscapes) {
    assert.equal(isReadOnlyShellCommand(command).readOnly, false, command);
  }

  // `git`: --output[=FILE] writes to a file; stash push forms and reflog
  // delete mutate repository state.
  const gitEscapes = [
    "git log --output=FILE",
    "git log --output FILE",
    "git diff --output=FILE",
    "git show --output=FILE",
    "git stash",
    "git stash -q",
    "git stash push",
    "git stash apply",
    "git stash pop",
    "git reflog delete 0",
  ];
  for (const command of gitEscapes) {
    assert.equal(isReadOnlyShellCommand(command).readOnly, false, command);
  }
});

test("permissions: reviewer may run read-only shell, not mutating shell", async () => {
  const client = makeFakeClient("looks_good");
  const host = await makeHost({ client });
  host.plugin.identity.markReviewerSession("ses_reviewer_3");

  const ok = await host.invoke("shell", { command: "git status" }, { sessionID: "ses_reviewer_3" });
  assert.equal(ok.blocked, false);

  const bad = await host.invoke("shell", { command: "git commit -m 'x'" }, { sessionID: "ses_reviewer_3" });
  assert.equal(bad.blocked, true);

  assert.equal(client.calls.length, 0); // bypass, never review
  assert.deepEqual(host.shellCommands, ["git status"]);
});

test("permissions: reviewer cannot execute edit/write mutations end-to-end", async () => {
  const client = makeFakeClient("looks_good");
  const host = await makeHost({ client });
  host.plugin.identity.markReviewerSession("ses_reviewer_2");

  const target = path.join(host.dir, "protected.txt");
  await fs.writeFile(target, "keep", "utf8");

  for (const [tool, args] of [
    ["edit", { path: target, oldString: "keep", newString: "hacked" }],
    ["write", { path: target, content: "hacked" }],
    ["patch", { path: target, patch: "diff" }],
  ]) {
    const out = await host.invoke(tool, args, { sessionID: "ses_reviewer_2" });
    assert.equal(out.blocked, true, tool);
    assert.ok(out.error instanceof GateDeniedError, tool);
    assert.equal(out.error.decision.cause, "reviewer-permissions", tool);
  }
  assert.equal(await fs.readFile(target, "utf8"), "keep"); // untouched
  assert.equal(client.calls.length, 0); // no recursive review
  assert.equal(host.executions.count, 0);
});

// ---------------------------------------------------------------------------
// 5. Decision protocol (display evaluations)
// ---------------------------------------------------------------------------

test("decision protocol: structured verdict parsing (looks_good/changes_requested/needs_context)", () => {
  const looksGood = parseVerdict('REVIEW_VERDICT: {"verdict":"looks_good","reason":"ok"}');
  assert.deepEqual(looksGood, { ok: true, verdict: "looks_good", reason: "ok" });

  const changes = parseVerdict(
    'thinking...\nREVIEW_VERDICT: {"verdict":"changes_requested","reason":"unsafe","feedback":"fix it"}',
  );
  assert.deepEqual(changes, {
    ok: true,
    verdict: "changes_requested",
    reason: "unsafe",
    feedback: "fix it",
  });

  const needs = parseVerdict('REVIEW_VERDICT: {"verdict":"needs_context","reason":"missing context"}');
  assert.equal(needs.ok, true);
  assert.equal(needs.verdict, "needs_context");

  // Conflicting verdict objects fail closed.
  const both = parseVerdict(
    'REVIEW_VERDICT: {"verdict":"looks_good","reason":"a"}\nREVIEW_VERDICT: {"verdict":"changes_requested","reason":"b"}',
  );
  assert.equal(both.ok, false);

  // Identical verdict objects succeed.
  const identical = parseVerdict(
    'REVIEW_VERDICT: {"verdict":"looks_good","reason":"a"}\nREVIEW_VERDICT: {"verdict":"looks_good","reason":"a"}',
  );
  assert.equal(identical.ok, true);
  assert.equal(identical.verdict, "looks_good");
});

test("decision protocol: malformed responses are rejected", () => {
  const bad = [
    "no verdict here",
    "",
    "REVIEW_VERDICT:",
    "REVIEW_VERDICT: {not json}",
    'REVIEW_VERDICT: {"verdict":"allow","reason":"x"}', // old vocabulary: rejected
    'REVIEW_VERDICT: {"verdict":"deny","reason":"x"}', // old vocabulary: rejected
    'REVIEW_VERDICT: {"verdict":"maybe","reason":"x"}',
    'REVIEW_VERDICT: {"verdict":"LOOKS_GOOD","reason":"x"}',
    'REVIEW_VERDICT: {"verdict":"looks_good"}',
    'REVIEW_VERDICT: {"verdict":"looks_good","reason":"   "}',
    'REVIEW_VERDICT: {"verdict":"looks_good","reason":"x","feedback":42}',
    'REVIEW_VERDICT: {"verdict":"looks_good","reason":"x","confidence":0.9}',
    "REVIEW_VERDICT: [1,2,3]",
    null,
    42,
  ];
  for (const input of bad) {
    const result = parseVerdict(input);
    assert.equal(result.ok, false, JSON.stringify(input));
    assert.equal(typeof result.reason, "string", JSON.stringify(input));
  }
});

test("decision protocol: VERDICT_VALUES exposes exactly the three display evaluations", () => {
  assert.deepEqual([...VERDICT_VALUES], ["looks_good", "changes_requested", "needs_context"]);
});

// ---------------------------------------------------------------------------
// 6. Reviewer execution & fail-safe fallbacks (reviewer unit level)
// ---------------------------------------------------------------------------

test("reviewer: runs the model and returns a structured verdict with a reviewID", async () => {
  const client = makeFakeClient("looks_good");
  const reviewer = createReviewer({ model: "fixture/reviewer", client, timeoutMs: 1000 });
  const decision = await reviewer.review({ focus: "x", sessionID: "s1", callID: "c1" });
  assert.equal(decision.verdict, "looks_good");
  assert.equal(decision.cause, "reviewer");
  assert.equal(decision.model, "fixture/reviewer");
  assert.equal(typeof decision.reason, "string");
  assert.match(decision.reviewID, /^rev_\d+_[0-9a-z]+$/);
  assert.equal(client.calls.length, 1);
});

test("reviewer: timeouts resolve to an executionState fallback without throwing", async () => {
  const reviewer = createReviewer({ model: "fixture/reviewer", client: makeFakeClient("hang"), timeoutMs: 60 });
  const started = Date.now();
  const decision = await reviewer.review({ focus: "x", sessionID: "s1" });
  assert.ok(Date.now() - started < 2000, `timeout path took ${Date.now() - started}ms`);
  assert.equal(decision.executionState, "timeout");
  assert.equal(decision.verdict, null);
  assert.equal(decision.cause, "timeout");
  assert.match(decision.reason, /timed out/);
  assert.match(decision.reviewID, /^rev_\d+_[0-9a-z]+$/);
});

test("reviewer: client errors resolve to an executionState fallback without throwing", async () => {
  const reviewer = createReviewer({ model: "fixture/reviewer", client: makeFakeClient("throw"), timeoutMs: 500 });
  const decision = await reviewer.review({ focus: "x", sessionID: "s1" });
  assert.equal(decision.executionState, "error");
  assert.equal(decision.verdict, null);
  assert.equal(decision.cause, "reviewer-error");
  assert.match(decision.reason, /reviewer backend exploded/);
});

test("reviewer: empty and malformed responses resolve to an executionState fallback", async () => {
  const nullReviewer = createReviewer({ model: "fixture/reviewer", client: makeFakeClient("null"), timeoutMs: 500 });
  const empty = await nullReviewer.review({ focus: "x" });
  assert.equal(empty.executionState, "error");
  assert.equal(empty.verdict, null);
  assert.equal(empty.cause, "malformed-response");

  const badReviewer = createReviewer({ model: "fixture/reviewer", client: makeFakeClient("no-marker"), timeoutMs: 500 });
  const bad = await badReviewer.review({ focus: "x" });
  assert.equal(bad.executionState, "error");
  assert.equal(bad.verdict, null);
  assert.equal(bad.cause, "malformed-response");
});

test("reviewer: an unconfigured client fails safe to an error execution state", async () => {
  const reviewer = createReviewer({ model: "fixture/reviewer", timeoutMs: 500 });
  const decision = await reviewer.review({ focus: "x", sessionID: "s1" });
  assert.equal(decision.executionState, "error");
  assert.equal(decision.verdict, null);
  assert.equal(decision.cause, "reviewer-unavailable");
});

test("reviewer: after a failed review the next review dispatches again", async () => {
  const failing = createReviewer({ model: "fixture/reviewer", client: makeFakeClient("throw"), timeoutMs: 100 });
  const failed = await failing.review({ focus: "x" });
  assert.equal(failed.executionState, "error");
  assert.equal(failed.verdict, null);

  const working = createReviewer({ model: "fixture/reviewer", client: makeFakeClient("looks_good"), timeoutMs: 100 });
  const ok = await working.review({ focus: "x" });
  assert.equal(ok.verdict, "looks_good");
});

test("reviewer: reviewIDs are unique and use the rev_<timestamp>_<random> format", () => {
  const ids = new Set(
    Array.from({ length: 50 }, (_, i) => generateReviewID(Date.now() + i, `r${i}`)),
  );
  assert.equal(ids.size, 50);
  for (const id of ids) assert.match(id, /^rev_\d+_[0-9a-z]+$/);
  assert.match(generateReviewID(), /^rev_\d+_[0-9a-z]+$/);
});

// ---------------------------------------------------------------------------
// 7. Fail-safe end-to-end (through the review tool)
// ---------------------------------------------------------------------------

test("fail-safe: a timed-out review returns executionState timeout as a normal tool result", async () => {
  const host = await makeHost({ client: makeFakeClient("hang"), reviewTimeoutMs: 80 });
  const started = Date.now();
  const out = await host.review({ focus: "slow review" });
  const elapsed = Date.now() - started;
  assert.equal(out.blocked, false); // no exception surfaced to the worker
  assert.equal(out.result.executionState, "timeout");
  assert.equal(out.result.verdict, null);
  assert.match(out.result.reason, /timed out/);
  assert.equal(typeof out.result.reviewID, "string");
  assert.ok(elapsed < 2000, `timeout path took ${elapsed}ms`);

  // The worker keeps working; the timeout is not an execution failure.
  const target = path.join(host.dir, "post-timeout.txt");
  const next = await host.invoke("write", { path: target, content: "carry on" });
  assert.equal(next.blocked, false);
  assert.equal(await fs.readFile(target, "utf8"), "carry on");
});

test("fail-safe: a reviewer error returns executionState error as a normal tool result", async () => {
  const host = await makeHost({ client: makeFakeClient("throw"), reviewTimeoutMs: 500 });
  const out = await host.review({ focus: "broken" });
  assert.equal(out.blocked, false);
  assert.equal(out.result.executionState, "error");
  assert.equal(out.result.verdict, null);
  assert.match(out.result.reason, /reviewer failed: reviewer backend exploded/);
});

test("fail-safe: an unconfigured reviewer returns an error state without throwing", async () => {
  const host = await makeHost({ client: null, reviewTimeoutMs: 500 });
  const out = await host.review({ focus: "no client" });
  assert.equal(out.blocked, false);
  assert.equal(out.result.executionState, "error");
  assert.equal(out.result.verdict, null);
  assert.match(out.result.reason, /not configured/);
});

// ---------------------------------------------------------------------------
// 8. Review switch (ON/OFF)
// ---------------------------------------------------------------------------

test("disabled: review OFF returns a disabled result without calling the reviewer model", async () => {
  const client = makeFakeClient("looks_good");
  const host = await makeHost({ client, pluginOptions: { enabled: false } });
  assert.equal(host.plugin.isReviewEnabled(), false);
  const out = await host.review({ focus: "anything" });
  assert.equal(out.blocked, false);
  assert.equal(out.result.executionState, "disabled");
  assert.equal(out.result.verdict, null); // OFF is never an LLM verdict
  assert.equal(out.result.disabled, true);
  // R5.3.2 §5/§18: a disabled control event is not a review round — no
  // reviewer-round identity is generated for it.
  assert.equal(out.result.reviewID, null);
  assert.equal(out.result.round, null);
  assert.equal(out.result.reviewerSessionID, null);
  assert.equal(client.calls.length, 0); // no reviewer request, no tokens
});

test("disabled: normal tools are unaffected while review is OFF", async () => {
  const client = makeFakeClient("looks_good");
  const host = await makeHost({ client, pluginOptions: { enabled: false } });
  const target = path.join(host.dir, "off.txt");
  const out = await host.invoke("write", { path: target, content: "still runs" });
  assert.equal(out.blocked, false);
  assert.equal(await fs.readFile(target, "utf8"), "still runs");
  assert.equal(client.calls.length, 0);
});

test("disabled: the switch affects the next request (runtime toggle)", async () => {
  const client = makeFakeClient("looks_good");
  const host = await makeHost({ client });
  assert.equal(host.plugin.isReviewEnabled(), true); // ON by default
  const on = await host.review({ focus: "while on" });
  assert.equal(on.blocked, false);
  assert.equal(on.result.disabled, undefined);
  assert.equal(client.calls.length, 1);

  host.plugin.setReviewEnabled(false);
  assert.equal(host.plugin.isReviewEnabled(), false);
  const off = await host.review({ focus: "while off" });
  assert.equal(off.blocked, false);
  assert.equal(off.result.disabled, true);
  assert.equal(off.result.executionState, "disabled");
  assert.equal(off.result.verdict, null);
  assert.equal(client.calls.length, 1); // no dispatch while off

  host.plugin.setReviewEnabled(true);
  const back = await host.review({ focus: "back on" });
  assert.equal(back.blocked, false);
  assert.equal(back.result.disabled, undefined);
  assert.equal(client.calls.length, 2);
});

// ---------------------------------------------------------------------------
// 9. Identity binding (trusted host identity)
// ---------------------------------------------------------------------------

test("identity: session events bind and release the trusted host binding", async () => {
  const client = makeFakeClient("looks_good");
  const host = await makeHost({ client, pluginOptions: { reviewerAgent: "plan" } });
  const hooks = await host.plugin.server({}, {});

  // Reviewer-shaped session (default model + explicit reviewer agent) is
  // bound on creation from trusted host session data.
  hooks.event({
    type: "session.created",
    properties: {
      session: {
        id: "ses_reviewer_ev",
        agent: "plan",
        model: { providerID: "fixture", id: "reviewer" },
      },
    },
  });
  assert.equal(host.plugin.identity.isReviewerSession("ses_reviewer_ev"), true);
  assert.equal(host.plugin.identity.bindingOf("ses_reviewer_ev").agent, "plan");

  // A bound reviewer session cannot request a review (recursion guard)...
  await assert.rejects(
    host.plugin.executeReview({ sessionID: "ses_reviewer_ev" }),
    (error) => error instanceof GateDeniedError && error.decision.cause === "review-recursion",
  );
  // ...and its ordinary tools never trigger a reviewer either.
  const read = await host.invoke("read", { path: "a.js" }, { sessionID: "ses_reviewer_ev" });
  assert.equal(read.blocked, false);
  assert.equal(client.calls.length, 0);

  // Worker-shaped session is NOT bound and can request reviews.
  hooks.event({
    type: "session.created",
    properties: {
      session: {
        id: "ses_worker_ev",
        agent: "build",
        model: { providerID: "frank-local", id: "unsloth/Qwen3.8-27B-NVFP4" },
      },
    },
  });
  assert.equal(host.plugin.identity.isReviewerSession("ses_worker_ev"), false);
  const reviewed = await host.review({ focus: "check" }, { sessionID: "ses_worker_ev" });
  assert.equal(reviewed.blocked, false);
  assert.equal(client.calls.length, 1);

  // Deletion releases the identity binding: the recursion guard lifts again.
  hooks.event({ type: "session.deleted", properties: { session: { id: "ses_reviewer_ev" } } });
  assert.equal(host.plugin.identity.isReviewerSession("ses_reviewer_ev"), false);

  // The deleted session is tombstoned (deleted-session store integrity): the
  // request is no longer denied as `review-recursion` (blocked stays false),
  // but it must not recreate durable review state either, so the reviewer is
  // never dispatched for a session the host has deleted.
  const reviewedAgain = await host.review({ focus: "check" }, { sessionID: "ses_reviewer_ev" });
  assert.equal(reviewedAgain.blocked, false);
  assert.equal(reviewedAgain.result.executionState, "error");
  assert.equal(reviewedAgain.result.cause, "reviewer-error");
  assert.match(reviewedAgain.result.reason, /worker session was deleted/);
  assert.equal(client.calls.length, 1); // no dispatch for a deleted session

  // Other live sessions are unaffected: the worker session still reviews.
  const reviewedTwice = await host.review({ focus: "check" }, { sessionID: "ses_worker_ev" });
  assert.equal(reviewedTwice.blocked, false);
  assert.equal(client.calls.length, 2);
});

test("identity registry: explicit bindings, lookup, cleanup", () => {
  const registry = new SessionIdentityRegistry();
  assert.equal(registry.isReviewerSession("ses_a"), false);
  registry.markReviewerSession("ses_a", { source: "manual", bindingID: "b1" });
  assert.equal(registry.isReviewerSession("ses_a"), true);
  assert.equal(registry.bindingOf("ses_a").bindingID, "b1");
  assert.equal(registry.bindingOf("ses_a").source, "manual"); // binding metadata preserved
  registry.markReviewerSession("ses_b");
  assert.equal(registry.bindingOf("ses_b").source, "explicit"); // default source
  assert.deepEqual(registry.list(), ["ses_a", "ses_b"]);
  assert.equal(registry.size, 2);
  assert.equal(registry.unmarkReviewerSession("ses_a"), true);
  assert.equal(registry.isReviewerSession("ses_a"), false);
  assert.throws(() => registry.markReviewerSession(42), TypeError);
});

// ---------------------------------------------------------------------------
// 10. Gate observation & robustness
// ---------------------------------------------------------------------------

test("gate: tool.execute.after observes results and tolerates error status", async () => {
  const host = await makeHost();
  const hooks = await host.plugin.server({}, {});
  const input = { tool: "read", sessionID: "s", callID: "c", messageID: "m" };
  const output = { args: {} };

  await hooks["tool.execute.before"](input, output);
  await hooks["tool.execute.after"]({ ...input, status: "completed" }, { result: { ok: true } });
  await hooks["tool.execute.after"]({ ...input, status: "error" }, { error: new Error("boom") });

  const observed = host.plugin.gateway.observed;
  assert.ok(
    observed.some((e) => e.phase === "observed" && e.status === "completed" && e.result?.ok === true),
  );
  assert.ok(observed.some((e) => e.phase === "observed-error" && e.status === "error"));
});

test("gate: event hook ignores malformed events without throwing", async () => {
  const host = await makeHost();
  const hooks = await host.plugin.server({}, {});
  hooks.event(undefined);
  hooks.event({});
  hooks.event({ type: "session.created", properties: {} });
  hooks.event({ type: "session.created", properties: { session: {} } });
  hooks.event({ type: "message.end", properties: { message: { id: "m1" } } });
  assert.equal(host.plugin.identity.size, 0);
});
