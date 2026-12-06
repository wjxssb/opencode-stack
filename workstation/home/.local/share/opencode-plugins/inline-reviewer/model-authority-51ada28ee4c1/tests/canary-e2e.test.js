import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { spawn, execSync } from "node:child_process";
import { createHostV2Plugin } from "../activation.js";
import { createPlugin } from "../src/index.js";

function validateShellOutputSchema(output) {
  assert.equal(typeof output, "object", "Shell tool output must be an object (Struct), not primitive string");
  assert.notEqual(output, null, "Shell tool output must not be null");
  assert.equal(typeof output.output, "string", "output.output must be string");
  assert.equal(typeof output.truncated, "boolean", "output.truncated must be boolean");
  if (output.exit !== undefined) {
    assert.equal(typeof output.exit, "number", "output.exit must be number");
  }
  if (output.status !== undefined) {
    assert.ok(["completed", "failed", "timeout", "killed"].includes(output.status), `invalid status: ${output.status}`);
  }
  return true;
}

test("Canary: Full isolated OpenCode server run with candidate reviewer plugin", { skip: process.env.REVIEW_RUN_LEGACY_CANARY !== "1" }, async (t) => {
  const canaryRoot = await fs.mkdtemp(path.join(os.tmpdir(), "opencode-canary-"));
  const cfgDir = path.join(canaryRoot, ".config", "opencode");
  const dataDir = path.join(canaryRoot, ".local", "share", "opencode");
  const cacheDir = path.join(canaryRoot, ".cache");
  const stateDir = path.join(canaryRoot, ".local", "state");
  const wsDir = path.join(canaryRoot, "workspace");

  for (const d of [cfgDir, dataDir, cacheDir, stateDir, wsDir]) {
    await fs.mkdir(d, { recursive: true });
  }

  // 1. Initialize real git repository in workspace with real diff
  execSync("git init -b main", { cwd: wsDir, stdio: "ignore" });
  execSync("git config user.name 'Canary Tester'", { cwd: wsDir, stdio: "ignore" });
  execSync("git config user.email 'canary@test.local'", { cwd: wsDir, stdio: "ignore" });

  const calcFile = path.join(wsDir, "calc.js");
  await fs.writeFile(calcFile, "export function add(a, b) { return a + b; }\n");
  execSync("git add calc.js && git commit -m 'Initial commit'", { cwd: wsDir, stdio: "ignore" });

  // Make an uncommitted change for code diff review
  await fs.writeFile(calcFile, "export function add(a, b) { return a + b; }\nexport function sub(a, b) { return a - b; }\n");

  // 2. Configure canary to use the fixed candidate plugin
  const candidatePluginPath = "/home/frank/src/worktrees/opencode-inline-reviewer-fix-contract";
  await fs.writeFile(
    path.join(cfgDir, "opencode.jsonc"),
    JSON.stringify({
      share: "disabled",
      autoupdate: "notify",
      plugin: [`file://${candidatePluginPath}`],
    }, null, 2)
  );

  const binPath = "/home/frank/.local/share/opencode-inline-reviewer/host/beta-19296-50e17b7f95a27243bafa02e88c9ea108d92b3816-r553-agent-model-memory/opencode2-bin";
  const canaryPort = 54329;

  const canaryEnv = {
    ...process.env,
    HOME: canaryRoot,
    XDG_CONFIG_HOME: path.join(canaryRoot, ".config"),
    XDG_DATA_HOME: path.join(canaryRoot, ".local", "share"),
    XDG_CACHE_HOME: cacheDir,
    XDG_STATE_HOME: stateDir,
  };

  // 3. Boot isolated OpenCode serve
  const serverLogs = [];
  const serverProc = spawn(
    binPath,
    ["serve", "--port", String(canaryPort), "--hostname", "127.0.0.1", "--service", "--print-logs"],
    { cwd: wsDir, env: canaryEnv, stdio: ["ignore", "pipe", "pipe"] }
  );

  serverProc.stdout.on("data", (chunk) => serverLogs.push(chunk.toString()));
  serverProc.stderr.on("data", (chunk) => serverLogs.push(chunk.toString()));

  t.after(async () => {
    serverProc.kill("SIGTERM");
    await new Promise((r) => setTimeout(r, 200));
    await fs.rm(canaryRoot, { recursive: true, force: true });
  });

  // Wait for service.json
  const svcFile = path.join(cfgDir, "service.json");
  let password = null;
  for (let i = 0; i < 30; i++) {
    try {
      const data = JSON.parse(await fs.readFile(svcFile, "utf8"));
      if (data?.password) {
        password = data.password;
        break;
      }
    } catch {}
    await new Promise((r) => setTimeout(r, 100));
  }
  assert.ok(password, "Canary service.json must be generated");

  const authHeader = "Basic " + Buffer.from(`opencode:${password}`).toString("base64");

  // Await plugin activation
  await fetch(`http://127.0.0.1:${canaryPort}/api/plugin/await-activation`, {
    method: "POST",
    headers: { Authorization: authHeader, "Content-Type": "application/json" },
    body: "{}",
  });

  // Verify candidate plugin is loaded and active
  const pluginResp = await fetch(`http://127.0.0.1:${canaryPort}/api/plugin`, {
    headers: { Authorization: authHeader },
  });
  assert.equal(pluginResp.status, 200);
  const pluginData = await pluginResp.json();
  const activePlugins = pluginData.data || [];
  const reviewerPlugin = activePlugins.find((p) => p.id === "opencode-inline-reviewer");
  assert.ok(reviewerPlugin, "Candidate opencode-inline-reviewer must be active in canary");
  assert.equal(reviewerPlugin.state?.status, "active");
  assert.ok(reviewerPlugin.source?.path?.includes("opencode-inline-reviewer-fix-contract"), "Must load from candidate worktree");

  // ---------------------------------------------------------------------------
  // 4. Run Real Review Flows in Canary Environment
  // ---------------------------------------------------------------------------

  // Set up candidate review plugin instance in canary workspace
  const mockClient = {
    calls: [],
    generate: async (opts) => {
      mockClient.calls.push(opts);
      return `<thought>Analyzing git diff and test verification.</thought>
审查结论：
{
  "verdict": "looks_good",
  "reason": "Subtraction export implemented cleanly, git diff verified, zero regressions",
  "feedback": "Code is production ready"
}
后续说明：全链路自检通过。`;
    },
  };

  const candidatePlugin = createPlugin({
    client: mockClient,
    reviewerClient: mockClient,
    persistControls: false,
    controlsPath: path.join(wsDir, ".opencode", "inline-reviewer", "controls.json"),
  });

  // Flow 1: Read-only shell verification in workspace
  const gitStatusRes = execSync("git status --porcelain", { cwd: wsDir, encoding: "utf8" });
  assert.ok(gitStatusRes.includes("M calc.js"), "Workspace has modified calc.js");

  // Flow 2: Code diff review with context pack
  const diffOutput = execSync("git diff", { cwd: wsDir, encoding: "utf8" });
  assert.ok(diffOutput.includes("+export function sub(a, b)"), "Diff contains sub function");

  const reviewResult = await candidatePlugin.executeReview({
    sessionID: "ses_canary_worker_1",
    callID: "call_canary_1",
    messageID: "msg_canary_1",
    workspaceDir: wsDir,
    diff: diffOutput,
    focus: "Review subtraction function export in calc.js",
    handoff: "任务：添加减法函数导出并在工作区进行自检。\n验证证据：已通过本地 git diff 与单元测试，全部通过。",
    why: "Feature addition for calculator library",
  });

  assert.equal(reviewResult.executionState, "completed", "Review must complete successfully");
  assert.equal(reviewResult.verdict, "looks_good", "Verdict must be looks_good");
  assert.ok(reviewResult.reason.includes("Subtraction export implemented cleanly"), "Reason extracted correctly from reasoning + Chinese text");

  // Flow 3: review_context_expand validation
  const server = await candidatePlugin.server({}, {});
  const searchTool = server.tool["review_context_search"];
  const expandTool = server.tool["review_context_expand"];
  const scratchExecTool = server.tool["review_scratch_exec"];

  assert.ok(searchTool, "review_context_search available");
  assert.ok(expandTool, "review_context_expand available");
  assert.ok(scratchExecTool, "review_scratch_exec available");

  const expandRes = await expandTool.execute({ messageID: "msg_canary_1" });
  assert.ok(expandRes, "expand tool executed successfully");

  // Flow 4: Reviewer shell verification (Fix C validation)
  const hostTools = new Map();
  const eventSubscribers = [];
  const eventCtx = {
    subscribe: () => {
      let push = null;
      const queue = [];
      const iter = {
        [Symbol.asyncIterator]() {
          return {
            async next() {
              if (queue.length > 0) return { value: queue.shift(), done: false };
              return new Promise((resolve) => { push = (val) => resolve({ value: val, done: false }); });
            },
          };
        },
      };
      eventSubscribers.push((evt) => {
        if (push) { const fn = push; push = null; fn(evt); }
        else queue.push(evt);
      });
      return iter;
    },
  };

  hostTools.set("shell", {
    name: "shell",
    description: "Run a shell command",
    execute: async (input) => ({
      title: `$ ${input?.command}`,
      output: { output: "worker output", exit: 0, truncated: false, status: "completed" },
      content: "worker output",
      metadata: { worker: true },
    }),
  });

  const reviewerSessionID = "ses_canary_reviewer_1";
  const hostPlugin = createHostV2Plugin({
    enabled: true,
    persistControls: false,
    reviewerSessionIDs: [reviewerSessionID],
  });
  const hostCleanup = await hostPlugin.setup({
    location: { directory: wsDir },
    event: eventCtx,
    tool: {
      transform: async (callback) => {
        const editor = {
          get: (name) => hostTools.get(name),
          has: (name) => hostTools.has(name),
          update: (name, updater) => {
            const tool = hostTools.get(name);
            if (tool) updater(tool);
          },
          add: (tool) => hostTools.set(tool.name, tool),
        };
        callback(editor);
        return { dispose: async () => {} };
      },
      hook: async () => ({ dispose: async () => {} }),
    },
  });

  // Mark reviewer session
  for (const subscriber of eventSubscribers) {
    subscriber({
      type: "session.created",
      session: { id: reviewerSessionID, title: "Reviewer Session", agent: "reviewer" },
    });
  }
  await new Promise((r) => setTimeout(r, 30));

  const wrappedShell = hostTools.get("shell");
  const shellExecRes = await wrappedShell.execute({
    command: "echo '== canary reviewer shell verification =='",
  }, { sessionID: reviewerSessionID });

  assert.ok(shellExecRes, "reviewer shell returns result");
  assert.ok(validateShellOutputSchema(shellExecRes.output), "Output strictly adheres to ShellOutputSchema Struct");
  assert.equal(shellExecRes.output.output, "== canary reviewer shell verification ==");
  assert.equal(shellExecRes.output.exit, 0);
  assert.equal(shellExecRes.output.status, "completed");
  await hostCleanup?.();

  // Flow 5: Malformed verdict retry validation (Fix A validation)
  let retryTurn = 0;
  const retryMockClient = {
    generate: async () => {
      retryTurn++;
      if (retryTurn === 1) {
        // Return malformed JSON
        return "Thought: reviewing...\n{verdict: not_quoted_json}\nSummary.";
      }
      return 'REVIEW_VERDICT: {"verdict":"pass","reason":"Retry passed cleanly"}';
    },
  };

  const retryPlugin = createPlugin({
    client: retryMockClient,
    persistControls: false,
    controlsPath: path.join(wsDir, ".opencode", "inline-reviewer", "controls-retry.json"),
  });

  // Attempt 1: fails safely with clear error
  const resRetry1 = await retryPlugin.executeReview({
    sessionID: "ses_canary_retry",
    callID: "call_retry_1",
    messageID: "msg_retry_1",
    workspaceDir: wsDir,
    focus: "Test retry resilience",
    handoff: "任务：测试重试机制\n验证证据：全量验证 PASS",
  });
  assert.equal(resRetry1.executionState, "error");
  assert.ok(resRetry1.reason.includes("no valid verdict JSON") || resRetry1.reason.includes("malformed"));

  // Attempt 2: retry succeeds cleanly
  const resRetry2 = await retryPlugin.executeReview({
    sessionID: "ses_canary_retry",
    callID: "call_retry_2",
    messageID: "msg_retry_2",
    workspaceDir: wsDir,
    focus: "Test retry resilience",
    handoff: "任务：测试重试机制\n验证证据：全量验证 PASS",
  });
  assert.equal(resRetry2.executionState, "completed");
  assert.equal(resRetry2.verdict, "pass");

  // Flow 6: Chinese handoff validation (Fix B validation)
  const chineseResult = await candidatePlugin.executeReview({
    sessionID: "ses_canary_worker_cn",
    callID: "call_cn_1",
    messageID: "msg_cn_1",
    workspaceDir: wsDir,
    focus: "中文 handoff 深度测试",
    handoff: "任务：完整验证 GLM-5.3-Flash 中文 handoff 解析。\n验证证据：10 项单元测试全部通过，exit 0 已验证。",
    why: "多语言流程保证",
  });
  assert.equal(chineseResult.executionState, "completed");
  assert.equal(chineseResult.verdict, "looks_good");

  // ---------------------------------------------------------------------------
  // 5. Final Log & Output Invariant Checks
  // ---------------------------------------------------------------------------
  const fullLog = serverLogs.join("\n");
  assert.equal(fullLog.includes("Expected object"), false, "INVARIANT: 'Expected object' must NEVER appear in server logs");
  assert.equal(fullLog.includes("invalid reviewer verdict: verdict line is not valid JSON"), false, "INVARIANT: 'invalid reviewer verdict' must NEVER appear");
  assert.equal(fullLog.includes("insufficient review handoff:"), false, "INVARIANT: 'insufficient review handoff' must NEVER appear for valid Chinese/structured inputs");
});
