/**
 * Canonical Review Handoff Builder.
 *
 * Automatically extracts and supplements changes summary, verification evidence,
 * objectives, and audit scope from:
 * 1. Model args (focus, handoff, why, questions, claims)
 * 2. Structured git status / diff state
 * 3. Trace memory (intent declarations, active notes, recent events)
 * 4. Host session execution history (recent edits, test commands with exit codes)
 *
 * Ensures that agent-initiated reviews do not fail due to trivial formatting omissions
 * when concrete execution evidence already exists, while refusing to auto-pass when
 * evidence is genuinely missing.
 */

/**
 * Verification evidence in free text, shared by analyzeReviewHandoff, evaluateStructuredClaims and
 * this builder (three diverging copies before 2026-10-02). Every earlier form still matches; added
 * are Chinese labels with a qualifier ("验证方式：", "测试结果："), Chinese punctuation before a
 * label, and exit codes written as rc=0 / exit code 0 / 退出码 0. Production 2026-10-01: a complete
 * Chinese handoff ("增量编译成功（rc=0）…验证方式：…", claim "退出码 0") was refused as missing
 * verification and cost a local-model round.
 */
export const VERIFICATION_LABEL =
  /(?:^|\n|\s|[.?!;。；，,、)）])(?:verif(?:y|ication)|tests?|测试[^\s:：]{0,4}|验证[^\s:：]{0,4}|evidence|实测|复测)[:：]\s*([^\n]+)/i;
export const VERIFICATION_OUTCOME =
  /exit\s*0|exit\s*(?:code|status)\s*[=:：]?\s*0\b|\b(?:rc|returncode)\s*[=:：]\s*0\b|退出码\s*[=:：]?\s*0|pass(?:ed)?|全部通过|全\s*pass|已验证|验证通过|测试通过|编译成功|构建成功|10\/10|\btests?\s+passed\b/i;

/** Host-observed edits and shell commands (with exit codes) from session messages, legacy or v2. */
function extractFromMessages(messages) {
  if (!Array.isArray(messages)) return { edits: [], commands: [] };
  const edits = [];
  const commands = [];

  for (const m of messages) {
    // V2 session messages (host session.context): tool parts carry name, state.input and
    // state.metadata.exit. The tool context never carried a message list, so before 2026-10-02
    // this history was empty in production.
    if (Array.isArray(m?.content)) {
      for (const part of m.content) {
        if (part?.type !== "tool") continue;
        const input = part.state?.input ?? {};
        if (part.name === "edit" || part.name === "write" || part.name === "patch") {
          const path = input.path || input.filePath || input.file;
          if (path) edits.push(String(path));
        } else if (part.name === "shell" || part.name === "bash") {
          const cmd = input.command || input.cmd;
          const exit = part.state?.metadata?.exit ?? part.state?.metadata?.exitCode;
          if (cmd) commands.push({ command: String(cmd), exitCode: typeof exit === "number" ? exit : undefined });
        }
      }
    }
    // Look for tool calls and tool results
    if (m.toolCalls && Array.isArray(m.toolCalls)) {
      for (const tc of m.toolCalls) {
        const name = tc.name || tc.tool;
        if (name === "edit" || name === "write") {
          const path = tc.args?.path || tc.args?.filePath || tc.args?.file;
          if (path) edits.push(String(path));
        } else if (name === "shell" || name === "bash" || name === "execute") {
          const cmd = tc.args?.command || tc.args?.cmd;
          if (cmd) commands.push({ command: String(cmd), exitCode: tc.result?.metadata?.exitCode });
        }
      }
    }
  }
  return { edits: [...new Set(edits)], commands };
}

export function buildReviewHandoff({
  focus = "",
  handoff = "",
  why = "",
  questions = [],
  claims = [],
  structuredFields = {},
  gitState = null,
  traceMemory = null,
  messages = [],
  round = 1,
  hostContinuity = null,
  previousReview = null,
} = {}) {
  const missing = [];
  let focusText = typeof focus === "string" ? focus.trim() : "";
  let handoffText = typeof handoff === "string" ? handoff.trim() : "";
  let whyText = typeof why === "string" ? why.trim() : "";

  const combined = `${focusText}\n${handoffText}\n${whyText}`.toLowerCase();

  // 1. Audit Focus Quality
  const trivialFocusRegex =
    /^(review\s*(this|code|changes|all)?|please\s*review|check\s*(this|code)?|done|fixed|ok|测试|审查|看看|帮我看下)[\s.?!]*$/i;
  if (!focusText || trivialFocusRegex.test(focusText) || focusText.length < 10) {
    // If focus is trivial but handoff or intent has substance, derive focus
    if (traceMemory?.intent?.summary) {
      focusText = `Audit verification for intent: ${traceMemory.intent.summary.slice(0, 300)}`;
    } else if (handoffText.length >= 20) {
      focusText = `Audit task implementation: ${handoffText.slice(0, 200)}`;
    } else {
      missing.push("concrete focus (focus must explain what specifically to inspect, risks or invariants, not generic 'review this')");
    }
  }

  // 2. Objective / Goal
  let objective = structuredFields.task || structuredFields.objective;
  if (!objective && Array.isArray(claims)) {
    for (const c of claims) {
      if (typeof c === "object" && c) {
        const val = c.objective || c.task || c.goal || c.target;
        if (typeof val === "string" && val.trim()) { objective = val.trim(); break; }
      } else if (typeof c === "string" && c.trim()) {
        const m = /(?:objective|task|goal|target|任务|目标|需求)[:：]\s*([^\n]+)/i.exec(c);
        if (m && m[1].trim()) { objective = m[1].trim(); break; }
      }
    }
  }
  const hasObjectiveInProse =
    round > 1 ||
    /objective[:：]|goal[:：]|target[:：]|目标[:：]|任务[:：]|用户(需要|要求|要)|task[:：]|需求[:：]|resolution[:：]|addressed?[:：]|fix(ed)?[:：]/i.test(combined) ||
    /旨在|为了|to\s+(fix|add|implement|support|resolve|refactor)/i.test(combined);

  if (!hasObjectiveInProse && !objective) {
    if (traceMemory?.intent?.summary) {
      objective = traceMemory.intent.summary;
    } else if (focusText.length > 20) {
      objective = focusText.split("\n")[0].slice(0, 300);
    } else {
      missing.push("objective (what user goal or task requirement this addresses)");
    }
  }

  // 3. Why review now
  let derivedWhy = whyText;
  const hasWhyInProse =
    whyText.length > 0 ||
    /why(_\s*now)?[:：]|为什么(现在|此刻)?(审|review|需要)|reason[:：]|checkpoint|checkpoint before|ready for review|完成.*复核|提交前|合并前|verify.*complete|promotion/i.test(combined);

  if (!hasWhyInProse) {
    if (round === 1) {
      derivedWhy = "Independent review checkpoint prior to reporting completion of task changes.";
    } else if (previousReview && typeof previousReview === "object") {
      // Host-bound: derive the "why" from the host-recorded previous round.
      const prevRound = Number.isSafeInteger(previousReview.round) ? previousReview.round : round - 1;
      const prevVerdict = typeof previousReview.verdict === "string" ? previousReview.verdict : "unknown";
      derivedWhy =
        `Round ${round} re-review following the host-recorded round ${prevRound} verdict "${prevVerdict}" ` +
        `(reviewID ${previousReview.reviewID ?? "unknown"}; delivered to the Reviewer in Context Pack §9).`;
    } else {
      derivedWhy = `Round ${round} re-review; continuity is established from the host's durable review state.`;
    }
  }

  // 4. Changes summary
  let changesSummary = structuredFields.changes;
  const hasChangesInProse =
    /changes?[:：]|modified[:：]|affected(_files)?[:：]|改动[:：]|修改[:：]|实现了?|重构了?|diff[:：]|files?[:：]|implemented|done[:：]|what\s+(was\s+)?done|resolution[:：]|fix(ed)?[:：]|resolved?[:：]|patch(ed)?|promot(e|ed)|release|installed|delivered|normalized/i.test(combined);

  const changedPaths = [];
  if (gitState?.changedFiles && Array.isArray(gitState.changedFiles)) {
    changedPaths.push(...gitState.changedFiles);
  }
  if (traceMemory?.intent?.paths && Array.isArray(traceMemory.intent.paths)) {
    changedPaths.push(...traceMemory.intent.paths);
  }

  if (!changesSummary) {
    if (gitState?.diffStat) {
      changesSummary = `Git diff summary:\n${gitState.diffStat}`;
    } else if (changedPaths.length > 0) {
      changesSummary = `Git-reported or intent-declared paths (verify actual changes): ${changedPaths.slice(0, 10).join(", ")}`;
    } else if (focusText && /patch|promot|release|commit|installed|delivered|implement|fix|modifi/i.test(focusText)) {
      changesSummary = `Changes from focus: ${focusText.slice(0, 300)}`;
    } else if (traceMemory?.intent?.summary) {
      changesSummary = `Intent summary: ${traceMemory.intent.summary}`;
    } else if (Array.isArray(claims) && claims.length > 0) {
      changesSummary = `Worker claims (UNVERIFIED):\n- ${claims.map(c => typeof c === "string" ? c : JSON.stringify(c)).join("\n- ")}`;
    } else {
      const { edits } = extractFromMessages(messages);
      if (edits.length > 0) {
        changesSummary = `Modified files in session: ${edits.slice(0, 10).join(", ")}`;
      }
    }
  }

  const hasChanges = hasChangesInProse || Boolean(changesSummary);
  if (!hasChanges) {
    missing.push("changes summary (what was actually modified, implemented, or refactored)");
  }

  // 5. Verification / Tests
  let verification = structuredFields.verification;
  if (!verification && Array.isArray(claims)) {
    const claimEvidence = [];
    for (const c of claims) {
      if (typeof c === "object" && c) {
        const val = c.verification || c.evidence || c.test || c.tests || c.note;
        if (typeof val === "string" && val.trim()) claimEvidence.push(val.trim());
        else if (c.cmd || c.command) claimEvidence.push(`${c.cmd || c.command} (exit: ${c.exit ?? c.exitCode ?? "unknown"})`);
      } else if (typeof c === "string" && c.trim()) {
        if (/(?:verif|test|测试|验证|exit\s*0|pass|通过)/i.test(c) || VERIFICATION_OUTCOME.test(c)) {
          claimEvidence.push(c.trim());
        }
      }
    }
    if (claimEvidence.length > 0) {
      verification = `Worker verification claims (UNVERIFIED):\n- ${claimEvidence.join("\n- ")}`;
    }
  }

  const hasVerificationInProse =
    VERIFICATION_LABEL.test(combined) || VERIFICATION_OUTCOME.test(combined) ||
    /verif(y|ication)[:：]|tests?[:：]|ran\s+|executed|replay pass|suite|isolated-gated|gate/i.test(combined);

  if (!verification) {
    if (focusText && /pass|verified|gate|suite|10\/10|exit\s*0|replay/i.test(focusText)) {
      verification = `Worker focus claim (UNVERIFIED): ${focusText.slice(0, 500)}`;
    } else if (traceMemory?.intent?.summary && /pass|verified|gate|suite|10\/10/i.test(traceMemory.intent.summary)) {
      verification = `Worker intent claim (UNVERIFIED): ${traceMemory.intent.summary}`;
    } else {
      const { commands } = extractFromMessages(messages);
      // Host-observed checks: tests, and builds/typechecks/benchmarks whose exit code the host recorded.
      const testCommands = commands.filter(c =>
        /test|pytest|npm t|cargo test|go test|verify|gate|check/i.test(c.command) ||
        (c.exitCode !== undefined &&
          /(?:^|&&|\|\||;|\|)\s*(?:cmake\s+--build|make|ninja|tsc|tsgo|cargo\s+(?:build|clippy)|go\s+(?:build|vet)|(?:npm|bun|pnpm|yarn)\s+(?:run\s+)?(?:build|typecheck|lint|bench|smoke)[\w:-]*)\b/i.test(c.command))
      );
      if (testCommands.length > 0) {
        verification = testCommands
          .map(c => `Command: \`${c.command}\`${c.exitCode !== undefined ? ` (exit: ${c.exitCode})` : ""}`)
          .join("\n");
      }
    }
  }

  const hasVerification = hasVerificationInProse || Boolean(verification);
  if (!hasVerification) {
    missing.push("verification (what tests or commands were run and their outcomes)");
  }

  // 6. Round 2+ continuity — HOST-BOUND (durable ReviewerSession state).
  // The host owns review history: the Context Pack renders the previous
  // review (§9) and the outstanding review obligation, and the reviewer
  // prompt enforces round-2 re-verification. The model does not restate
  // host-known history.
  //   - hostContinuity === true         → established from durable host
  //     state; no continuity requirement on the model.
  //   - hostContinuity === "unrecovered" → durable history unreadable; the
  //     gate fails closed upstream. Keep the missing marker so a direct
  //     call to this builder cannot silently pass without continuity.
  //   - null/undefined (legacy direct callers) → degrade to the prose-based
  //     continuity signal.
  if (round > 1 && hostContinuity !== true) {
    if (hostContinuity === "unrecovered") {
      missing.push("round 2+ continuity (durable review history exists but is unreadable; the review cannot verify continuity until host state is restored)");
    } else {
      const hasRound2 =
        /round\s*2|previous(\s*review)?|上一轮|reviewer\s*(feedback|findings?|意见|指出)|addressed|fixed|修正|重新验证|re-verify/i.test(combined);
      if (!hasRound2) {
        missing.push("round 2+ continuity (explain what the previous review requested, what was fixed, what was left unfixed, and what to re-verify)");
      }
    }
  }

  // Assemble supplemented canonical handoff
  const handoffSections = [];
  if (handoffText) {
    handoffSections.push(handoffText);
  }
  if (objective && !handoffText.includes("objective:")) {
    handoffSections.push(`objective: ${objective}`);
  }
  if (derivedWhy && !handoffText.includes("why_now:")) {
    handoffSections.push(`why_now: ${derivedWhy}`);
  }
  if (changesSummary && !handoffText.includes("changes:")) {
    handoffSections.push(`changes:\n${changesSummary}`);
  }
  if (changedPaths.length > 0 && !handoffText.includes("affected_files:")) {
    handoffSections.push(`affected_files: ${[...new Set(changedPaths)].slice(0, 16).join(", ")}`);
  }
  if (verification && !handoffText.includes("verification:")) {
    handoffSections.push(`verification:\n${verification}`);
  }

  const finalHandoff = handoffSections.join("\n\n");

  const guidance = [
    "Review admission: Additional evidence required.",
    "",
    "An agent-initiated review requires verification evidence and a changes summary.",
    "Identified deficiencies:",
    ...missing.map(m => `- Missing ${m}`),
    "",
    "Please supply the missing verification results (tests executed, exit codes) and rerun review."
  ].join("\n");

  return {
    ok: missing.length === 0,
    missing,
    focus: focusText,
    why: derivedWhy || whyText,
    handoff: finalHandoff,
    changed_paths: [...new Set(changedPaths)],
    evidence: verification ? [verification] : [],
    guidance,
  };
}
