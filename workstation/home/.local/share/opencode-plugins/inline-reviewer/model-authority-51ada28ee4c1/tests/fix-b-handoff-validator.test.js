import test from "node:test";
import assert from "node:assert/strict";
import { analyzeReviewHandoff } from "../src/index.js";

test("B1: English objective + verification passes cleanly", () => {
  const res = analyzeReviewHandoff({
    focus: "Audit authentication middleware changes and token validation",
    handoff: "Objective: Refactor token refresh logic to avoid deadlocks.\nVerification: Ran mocha auth-tests suite, exit 0, 24/24 passed.\nChanges: Updated auth.js and session.js.",
    why: "Checkpoint before merging into main branch",
  });
  assert.equal(res.ok, true);
  assert.equal(res.missing.length, 0);
});

test("B2: Chinese 任务：+ 验证：passes cleanly", () => {
  const res = analyzeReviewHandoff({
    focus: "验证并修复 opencode 运行环境软链接与宿主二进制",
    handoff: "任务：重建 opencode2-bin 符号链接并验证运行态。\n验证：10 项系统回归测试全 PASS，exit 0。\n改动：更新了 bin/opencode2-bin 目标路径。",
    why: "上线前独立复核",
  });
  assert.equal(res.ok, true);
  assert.equal(res.missing.length, 0);
});

test("B3: structured claims complete, but free text has no labels -> PASS", () => {
  const res = analyzeReviewHandoff({
    focus: "Inspect database migration scripts and schema definitions",
    handoff: "The schema migration updates column constraints and optimizes table indexes for high throughput query performance.",
    why: "Pre-deployment verification",
    claims: [
      { objective: "Optimize table indices and add nullability constraint", verification: "Ran migration dry-run and sqlite test suite with exit 0" },
      { cmd: "npm test -- tests/db.test.js", exit: 0, note: "PASS" },
    ],
  });
  assert.equal(res.ok, true);
  assert.equal(res.missing.length, 0);
});

test("B4: claims empty + text complete -> PASS", () => {
  const res = analyzeReviewHandoff({
    focus: "Verify memory leak fix in event bus dispatcher",
    handoff: "任务: 修复 EventBus 监听器未解除绑定的内存泄漏。\n验证证据: 经 5000 次轮询测试，内存占用恒定，已验证通过全部通过。\n改动: 在 componentWillUnmount 中增加 dispose() 调用。",
    why: "发布前质量复核",
    claims: [],
  });
  assert.equal(res.ok, true);
  assert.equal(res.missing.length, 0);
});

test("B5: objective missing strictly fails", () => {
  const res = analyzeReviewHandoff({
    focus: "Inspect recent changes",
    handoff: "验证：已运行完整测试套件，exit 0 全部通过。\n改动：修改了多个辅助函数。",
    why: "Routine checkpoint",
    claims: [],
  });
  assert.equal(res.ok, false);
  assert.ok(res.missing.some((m) => m.includes("objective")));
});

test("B6: verification missing strictly fails", () => {
  const res = analyzeReviewHandoff({
    focus: "Audit refactored parser implementation",
    handoff: "任务：重构解析器以支持更复杂的语法结构并增强异常捕获。\n改动：重写了 parser.js 的状态机循环。",
    why: "Checkpoint before user testing",
    claims: [],
  });
  assert.equal(res.ok, false);
  assert.ok(res.missing.some((m) => m.includes("verification")));
});

test("B7: only 'PASS' strictly fails without objective or substance", () => {
  const res = analyzeReviewHandoff({
    focus: "check",
    handoff: "PASS",
    why: "done",
    claims: [],
  });
  assert.equal(res.ok, false);
  assert.ok(res.missing.some((m) => m.includes("objective") || m.includes("handoff summary")));
});

test("B8: claims present but empty/whitespace content does not bypass", () => {
  const res = analyzeReviewHandoff({
    focus: "Inspect code",
    handoff: "Changes were made to improve system performance.",
    why: "Review checkpoint",
    claims: ["", "   ", "\t\n  "],
  });
  assert.equal(res.ok, false);
  assert.ok(res.missing.some((m) => m.includes("objective") || m.includes("verification")));
});
