import test from "node:test";
import assert from "node:assert/strict";

import { analyzeReviewHandoff } from "../src/index.js";
import { buildReviewHandoff, VERIFICATION_LABEL, VERIFICATION_OUTCOME } from "../src/handoff-builder.js";

const missesVerification = (result) => result.missing.some((m) => m.startsWith("verification"));

// Production 2026-10-01 (local model, wallpaper leak fix): refused as "Missing verification".
const productionHandoff =
  "目标：审计 wallpaper 与整机内存泄漏。改动文件：src/WallpaperEngine/Render/Drivers/Detectors/X11FullScreenDetector.cpp（+5/-1）。" +
  "随后 `cmake --build build -j8` 增量编译成功（rc=0），重链 output/linux-wallpaperengine。" +
  "验证方式：两次用 systemd-run --user 以完全相同的参数跑 180s，每 20s 采样 VmRSS；修复前 310020→357328 kB，修复后 288008→294524 kB。";
const productionClaims = [
  "补丁与上游 PR #643 的 diff 语义一致",
  "cmake --build build -j8 退出码 0，output/linux-wallpaperengine 被重新链接",
  "修复前 180s 运行 VmRSS 增长 47,308 kB，修复后增长 6,516 kB",
];

test("VERIFICATION_ZH: a complete Chinese handoff with 验证方式 / rc=0 / 退出码 0 is not refused", () => {
  const result = analyzeReviewHandoff({
    focus: "补丁是否与上游 PR #643 一致，是否引入新的 UAF/double-free；A/B 结论是否成立",
    handoff: productionHandoff,
    why: "改了 C++ 源码并重新编译，报告完成前需要独立核对",
    round: 1,
    claims: productionClaims,
  });
  assert.equal(missesVerification(result), false, result.missing.join("; "));
  // Each new form is enough on its own.
  for (const text of ["改了两处。验证方式：A/B 实测", "构建结果：编译成功", "make -j8 rc=0", "exit code 0", "退出码 0"]) {
    assert.ok(VERIFICATION_LABEL.test(text) || VERIFICATION_OUTCOME.test(text), text);
  }
});

test("VERIFICATION_ZH: a handoff that names no check is still refused", () => {
  const result = analyzeReviewHandoff({
    focus: "检查 X11FullScreenDetector 的释放顺序是否正确",
    handoff: "目标：修复壁纸内存泄漏。改动文件：X11FullScreenDetector.cpp，把 XFree(children) 改成 XFree(schildren)。",
    why: "报告完成前请独立复核",
    round: 1,
    claims: ["只改了一个文件"],
  });
  assert.equal(missesVerification(result), true);
  for (const text of ["改了文件", "password reset flow", "rc=1", "退出码 2"]) {
    assert.ok(!VERIFICATION_LABEL.test(text) && !/\b(?:rc|returncode)\s*[=:：]\s*0\b|退出码\s*[=:：]?\s*0/.test(text), text);
  }
});

test("host-observed history: v2 session messages supply build commands with exit codes", () => {
  const v2 = [
    { type: "user", text: "审计下为什么wallpaper和内存泄漏" },
    {
      type: "assistant",
      content: [
        { type: "tool", name: "shell", state: { input: { command: "cmake --build build -j8" }, metadata: { exit: 0 } } },
        { type: "tool", name: "edit", state: { input: { path: "/repo/src/X11FullScreenDetector.cpp" }, metadata: {} } },
        { type: "tool", name: "shell", state: { input: { command: "ls -la build" }, metadata: { exit: 0 } } },
      ],
    },
  ];
  const built = buildReviewHandoff({
    focus: "检查释放顺序",
    handoff: "目标：修复壁纸内存泄漏。改动：X11FullScreenDetector.cpp。",
    why: "报告完成前复核",
    messages: v2,
  });
  assert.ok(!built.missing.some((m) => m.startsWith("verification")), built.missing.join("; "));
  assert.match(built.handoff, /Command: `cmake --build build -j8` \(exit: 0\)/);
  assert.doesNotMatch(built.handoff, /ls -la build/, "only checks count, not every command");

  // The legacy toolCalls shape still works.
  const legacy = buildReviewHandoff({
    focus: "检查释放顺序",
    handoff: "目标：修复壁纸内存泄漏。改动：X11FullScreenDetector.cpp。",
    why: "报告完成前复核",
    messages: [{ toolCalls: [{ name: "bash", args: { command: "npm test" }, result: { metadata: { exitCode: 0 } } }] }],
  });
  assert.match(legacy.handoff, /Command: `npm test` \(exit: 0\)/);
});
