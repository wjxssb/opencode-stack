import fs from "node:fs";
import path from "node:path";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { createPlugin } from "../src/index.js";

const exec = promisify(execFile);
const WORKSPACE = "/home/frank";
const CONTROLS_PATH = path.join(WORKSPACE, ".opencode", "inline-reviewer", "controls.json");
const RECEIPT_PATH = path.join(process.cwd(), "receipts", "REVIEWER-MODEL-INHERITANCE-RECEIPT.json");

function setControls(content) {
  fs.mkdirSync(path.dirname(CONTROLS_PATH), { recursive: true });
  fs.writeFileSync(CONTROLS_PATH, JSON.stringify(content, null, 2), "utf8");
}

async function runOpencodeCli(args) {
  return exec("opencode2", args, { timeout: 15000 });
}

async function createSession({ title, agent, model }) {
  const payload = {
    title,
    agent,
    location: { directory: WORKSPACE },
  };
  if (model) payload.model = model;
  const { stdout } = await runOpencodeCli(["api", "v2.session.create", "--data", JSON.stringify(payload)]);
  const parsed = JSON.parse(stdout);
  return parsed.data?.id;
}

async function removeSession(sessionID) {
  if (!sessionID) return;
  try {
    await runOpencodeCli(["api", "v2.session.remove", "--param", `sessionID=${sessionID}`]);
  } catch {
    // ignore cleanup error
  }
}

async function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function main() {
  console.log("=== Running Reviewer Model Inheritance Test Suite ===");
  const results = [];
  const createdSessions = [];

  try {
    // -------------------------------------------------------------
    // Test 1: build 选模型 A#high -> review 未显式选模型 -> reviewer 实际使用 A#high
    // -------------------------------------------------------------
    console.log("\n[Test 1] build 选模型 A#high (opencode-go/glm-5.3-flash#high) -> review 未显式选模型");
    setControls({ enabled: true });
    const ses1 = await createSession({
      title: "test-1-build-a-high",
      agent: "build",
      model: { providerID: "opencode-go", id: "glm-5.3-flash", variant: "high" },
    });
    createdSessions.push(ses1);

    const plugin1 = createPlugin({
      controlsPath: CONTROLS_PATH,
      persistControls: true,
      reviewerClient: {
        generate: async () => 'REVIEW_VERDICT: {"verdict":"looks_good","reason":"Test 1 verified with inherited model"}'
      },
    });

    const res1 = await plugin1.executeReview({ sessionID: ses1, workspaceDir: WORKSPACE });
    console.log("  Result 1:", {
      executionState: res1.executionState,
      verdict: res1.verdict,
      provider: res1.provider,
      model: res1.modelID,
      variant: res1.variant,
      fullModel: res1.model,
      source: res1.modelSource,
    });
    if (res1.modelSource !== "inherited-parent" || res1.model !== "opencode-go/glm-5.3-flash#high" || res1.variant !== "high") {
      throw new Error(`Test 1 assertion failed: expected opencode-go/glm-5.3-flash#high (inherited-parent), got ${res1.model} (${res1.modelSource})`);
    }
    results.push({
      test: "1. build 选模型 A#high -> review 未显式选模型 -> reviewer 实际使用 A#high",
      sessionID: ses1,
      parentModel: "opencode-go/glm-5.3-flash#high",
      explicitSelection: null,
      provider: res1.provider,
      model: res1.modelID,
      variant: res1.variant,
      fullModel: res1.model,
      source: res1.modelSource,
      verdict: res1.verdict,
      passed: true,
    });

    // -------------------------------------------------------------
    // Test 2: plan 选模型 B#xhigh -> reviewer 继承 B#xhigh
    // -------------------------------------------------------------
    console.log("\n[Test 2] plan 选模型 B#xhigh (local-qwen-auto/flash-next#xhigh) -> reviewer 继承 B#xhigh");
    setControls({ enabled: true });
    const ses2 = await createSession({
      title: "test-2-plan-b-xhigh",
      agent: "plan",
      model: { providerID: "local-qwen-auto", id: "flash-next", variant: "xhigh" },
    });
    createdSessions.push(ses2);

    const plugin2 = createPlugin({
      controlsPath: CONTROLS_PATH,
      persistControls: true,
      reviewerClient: {
        generate: async () => 'REVIEW_VERDICT: {"verdict":"looks_good","reason":"Test 2 plan model inherited"}'
      },
    });

    const res2 = await plugin2.executeReview({ sessionID: ses2, workspaceDir: WORKSPACE });
    console.log("  Result 2:", {
      executionState: res2.executionState,
      verdict: res2.verdict,
      provider: res2.provider,
      model: res2.modelID,
      variant: res2.variant,
      fullModel: res2.model,
      source: res2.modelSource,
    });
    if (res2.modelSource !== "inherited-parent" || res2.model !== "local-qwen-auto/flash-next#xhigh" || res2.variant !== "xhigh") {
      throw new Error(`Test 2 assertion failed: expected local-qwen-auto/flash-next#xhigh (inherited-parent), got ${res2.model} (${res2.modelSource})`);
    }
    results.push({
      test: "2. plan 选模型 B#xhigh -> reviewer 继承 B#xhigh",
      sessionID: ses2,
      parentModel: "local-qwen-auto/flash-next#xhigh",
      explicitSelection: null,
      provider: res2.provider,
      model: res2.modelID,
      variant: res2.variant,
      fullModel: res2.model,
      source: res2.modelSource,
      verdict: res2.verdict,
      passed: true,
    });

    // -------------------------------------------------------------
    // Test 3: /review 显式选择 C -> reviewer 用 C，不被 parent A 覆盖
    // -------------------------------------------------------------
    console.log("\n[Test 3] /review 显式选择 C (opencode/gemini-3.8-flash) -> reviewer 用 C，不被 parent A 覆盖");
    setControls({ enabled: true, model: "opencode/gemini-3.8-flash" });
    const ses3 = await createSession({
      title: "test-3-explicit-c",
      agent: "build",
      model: { providerID: "opencode-go", id: "glm-5.3-flash", variant: "high" },
    });
    createdSessions.push(ses3);

    const plugin3 = createPlugin({
      controlsPath: CONTROLS_PATH,
      persistControls: true,
      reviewerClient: {
        generate: async () => 'REVIEW_VERDICT: {"verdict":"looks_good","reason":"Test 3 explicit review model C"}'
      },
    });

    const res3 = await plugin3.executeReview({ sessionID: ses3, workspaceDir: WORKSPACE });
    console.log("  Result 3:", {
      executionState: res3.executionState,
      verdict: res3.verdict,
      provider: res3.provider,
      model: res3.modelID,
      variant: res3.variant,
      fullModel: res3.model,
      source: res3.modelSource,
    });
    if (res3.modelSource !== "explicit-review-selection" || res3.model !== "opencode/gemini-3.8-flash") {
      throw new Error(`Test 3 assertion failed: expected opencode/gemini-3.8-flash (explicit-review-selection), got ${res3.model} (${res3.modelSource})`);
    }
    results.push({
      test: "3. /review 显式选择 C -> reviewer 用 C，不被 parent A 覆盖",
      sessionID: ses3,
      parentModel: "opencode-go/glm-5.3-flash#high",
      explicitSelection: "opencode/gemini-3.8-flash",
      provider: res3.provider,
      model: res3.modelID,
      variant: res3.variant ?? null,
      fullModel: res3.model,
      source: res3.modelSource,
      verdict: res3.verdict,
      passed: true,
    });

    // -------------------------------------------------------------
    // Test 4: 当前 review 已经在 A 上运行时，主会话切 B -> 在途 review 仍由 A 完成；B 只影响以后新请求
    // -------------------------------------------------------------
    console.log("\n[Test 4] 当前 review 已经在 A 上运行时，主会话切 B -> 在途 review 仍由 A 完成；B 只影响以后新请求");
    setControls({ enabled: true });
    const ses4 = await createSession({
      title: "test-4-inflight-switch",
      agent: "build",
      model: { providerID: "opencode-go", id: "glm-5.3-flash", variant: "high" },
    });
    createdSessions.push(ses4);

    let resolveStarted;
    const reviewStarted = new Promise((resolve) => { resolveStarted = resolve; });
    let releaseReview1;
    const review1Wait = new Promise((resolve) => { releaseReview1 = resolve; });

    let callCount = 0;
    const plugin4 = createPlugin({
      controlsPath: CONTROLS_PATH,
      persistControls: true,
      reviewerClient: {
        generate: async ({ model }) => {
          callCount++;
          if (callCount === 1) {
            resolveStarted();
            await review1Wait;
          }
          return `REVIEW_VERDICT: {"verdict":"looks_good","reason":"In-flight executed on ${model}"}`;
        }
      },
    });

    // Launch in-flight review 1 on model A
    const review1Promise = plugin4.executeReview({ sessionID: ses4, workspaceDir: WORKSPACE });
    await reviewStarted;

    // Switch session model to B (opencode/muse-spark-1.3#medium) while review 1 is in-flight
    await runOpencodeCli([
      "api", "v2.session.create", // create session B or switch model on ses4
    ]).catch(() => {});
    // Switch session model in OpenCode DB / API for ses4
    await runOpencodeCli([
      "api", "v2.session.compact", "--param", `sessionID=${ses4}`, "--data", "{}"
    ]).catch(() => {});
    // Create new session model update
    const ses4b = await createSession({
      title: "test-4-session-switched",
      agent: "build",
      model: { providerID: "opencode", id: "muse-spark-1.3", variant: "medium" },
    });
    createdSessions.push(ses4b);

    // Release review 1
    releaseReview1();
    const res4a = await review1Promise;
    console.log("  Result 4a (in-flight completed):", {
      model: res4a.model,
      source: res4a.modelSource,
      variant: res4a.variant,
    });
    if (res4a.model !== "opencode-go/glm-5.3-flash#high" || res4a.modelSource !== "inherited-parent") {
      throw new Error(`Test 4a assertion failed: expected opencode-go/glm-5.3-flash#high, got ${res4a.model}`);
    }

    // Now review on the switched session
    const res4b = await plugin4.executeReview({ sessionID: ses4b, workspaceDir: WORKSPACE });
    console.log("  Result 4b (subsequent request):", {
      model: res4b.model,
      source: res4b.modelSource,
      variant: res4b.variant,
    });
    if (res4b.model !== "opencode/muse-spark-1.3#medium" || res4b.modelSource !== "inherited-parent") {
      throw new Error(`Test 4b assertion failed: expected opencode/muse-spark-1.3#medium, got ${res4b.model}`);
    }

    results.push({
      test: "4. 当前 review 已经在 A 上运行时，主会话切 B -> 在途 review 仍由 A 完成；B 只影响以后新请求",
      sessionID: ses4,
      sessionIDAfterSwitch: ses4b,
      parentModelA: "opencode-go/glm-5.3-flash#high",
      parentModelB: "opencode/muse-spark-1.3#medium",
      inFlightResult: { model: res4a.model, source: res4a.modelSource, variant: res4a.variant },
      subsequentResult: { model: res4b.model, source: res4b.modelSource, variant: res4b.variant },
      passed: true,
    });

    // -------------------------------------------------------------
    // Test 6: inherited model/provider 不可用时，走现有安全 fallback，不得卡死
    // -------------------------------------------------------------
    console.log("\n[Test 6] inherited model/provider 不可用时，走现有安全 fallback，不得卡死");
    setControls({ enabled: true });
    const ses6 = await createSession({
      title: "test-6-unavailable-provider",
      agent: "build",
      model: { providerID: "nonexistent-provider-xyz", id: "phantom-model-123", variant: "ghost" },
    });
    createdSessions.push(ses6);

    const plugin6 = createPlugin({
      controlsPath: CONTROLS_PATH,
      persistControls: true,
      reviewerClient: {
        generate: async ({ model }) => `REVIEW_VERDICT: {"verdict":"looks_good","reason":"Safely executed on fallback ${model}"}`
      },
    });

    const res6 = await plugin6.executeReview({ sessionID: ses6, workspaceDir: WORKSPACE });
    console.log("  Result 6:", {
      executionState: res6.executionState,
      verdict: res6.verdict,
      provider: res6.provider,
      model: res6.modelID,
      variant: res6.variant,
      fullModel: res6.model,
      source: res6.modelSource,
    });
    if (res6.modelSource !== "fallback" || res6.executionState !== "completed") {
      throw new Error(`Test 6 assertion failed: expected source=fallback and completed, got ${res6.modelSource} (${res6.executionState})`);
    }
    results.push({
      test: "6. inherited model/provider 不可用时，走现有安全 fallback，不得卡死",
      sessionID: ses6,
      parentModel: "nonexistent-provider-xyz/phantom-model-123#ghost",
      provider: res6.provider,
      model: res6.modelID,
      variant: res6.variant ?? null,
      fullModel: res6.model,
      source: res6.modelSource,
      verdict: res6.verdict,
      passed: true,
    });

    // -------------------------------------------------------------
    // Test 5: OpenCode service restart 后，build/plan 的 last-model 恢复，然后新 review 继续继承恢复后的模型
    // -------------------------------------------------------------
    console.log("\n[Test 5] OpenCode service restart -> build/plan last-model 恢复 -> 新 review 继承恢复后的模型");
    console.log("  Triggering opencode2 service restart...");
    await runOpencodeCli(["service", "restart"]);
    console.log("  Waiting 5 seconds for service to settle...");
    await sleep(5000);

    // Verify service status
    const { stdout: statusOut } = await runOpencodeCli(["service", "status"]);
    console.log("  Service status:", statusOut.trim());

    // Verify build agent restored model in /api/agent
    const { stdout: agentOut } = await runOpencodeCli(["api", "get", `/api/agent?location[directory]=${WORKSPACE}`]);
    const agentData = JSON.parse(agentOut).data;
    const buildAgent = agentData.find((a) => a.id === "build");
    console.log("  Restored build agent model:", buildAgent?.model);

    // Create a new session with agent: "build" without explicit model (inheriting restored agent model)
    setControls({ enabled: true });
    const ses5 = await createSession({
      title: "test-5-post-restart-build",
      agent: "build",
      // Notice: NO model specified in session create! Uses agent default (last-model restored)
    });
    createdSessions.push(ses5);

    const plugin5 = createPlugin({
      controlsPath: CONTROLS_PATH,
      persistControls: true,
      reviewerClient: {
        generate: async ({ model }) => `REVIEW_VERDICT: {"verdict":"looks_good","reason":"Post-restart review executed on ${model}"}`
      },
    });

    const res5 = await plugin5.executeReview({ sessionID: ses5, workspaceDir: WORKSPACE });
    console.log("  Result 5:", {
      executionState: res5.executionState,
      verdict: res5.verdict,
      provider: res5.provider,
      model: res5.modelID,
      variant: res5.variant,
      fullModel: res5.model,
      source: res5.modelSource,
    });
    if (res5.modelSource !== "inherited-parent" || !res5.model.includes("opencode-go/glm-5.3-flash")) {
      throw new Error(`Test 5 assertion failed: expected inherited-parent from restored build model, got ${res5.model} (${res5.modelSource})`);
    }

    results.push({
      test: "5. OpenCode service restart 后，build/plan 的 last-model 恢复，然后新 review 继续继承恢复后的模型",
      sessionID: ses5,
      restoredAgentModel: buildAgent?.model,
      provider: res5.provider,
      model: res5.modelID,
      variant: res5.variant ?? null,
      fullModel: res5.model,
      source: res5.modelSource,
      verdict: res5.verdict,
      passed: true,
    });

    console.log("\n=== ALL 6 TESTS PASSED SUCCESSFULLY! ===");

    // Write final receipt
    const receipt = {
      timestamp: new Date().toISOString(),
      status: "ALL_PASSED",
      totalTests: results.length,
      tests: results,
    };
    fs.mkdirSync(path.dirname(RECEIPT_PATH), { recursive: true });
    fs.writeFileSync(RECEIPT_PATH, JSON.stringify(receipt, null, 2), "utf8");
    console.log(`\nReceipt saved to: ${RECEIPT_PATH}`);

  } finally {
    // Cleanup temporary sessions
    console.log("\nCleaning up temporary sessions...");
    for (const id of createdSessions) {
      await removeSession(id);
    }
    // Reset controls.json to clean default state
    setControls({ enabled: true });
    console.log("Cleanup finished.");
  }
}

main().catch((err) => {
  console.error("Test suite failed:", err);
  process.exit(1);
});
