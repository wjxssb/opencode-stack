// Reviewer v3: how much review a change gets.
//
// v2 gave every round the same reviewer: one reasoning variant (capped at "high") and one 150K budget, whether the
// change was a README line or the permission gate. v3 routes each round to one of three tiers from what the change
// touches, and each tier has its own reasoning strength and its own budgets:
//
//   L1 ordinary   documentation, styling and pictures                      medium   small budgets
//   L2 deep       plugins, MCP servers, Trace, run control, any other code high     v2's budgets
//   L3 critical   Core, the gateway, permissions, credentials, Memory      high     the largest budgets
//                 integrity, release gates, the reviewer's own gate
//
// The tier is the highest any changed path or signal asks for. Nothing a worker writes lowers it: the paths come from
// the host's own change evidence (git, or Core's change list outside git). With no change evidence a round is L2: an
// unknown change is never ordinary.
//
// A round moves up, never down, while it runs: a pass that could not finish inside its tier's budget, a blocking
// finding about a boundary, parts the reviewer could not check, or the reviewer asking for it. Every decision is
// recorded with its reasons (routing.reasons, routing.escalations) and written to the round's result.
//
// v3.1 (2026-11-12, measured on a live round): L3 asked for the heaviest variant ("max"). On claude-haiku-5-5 a max
// step thought for 10-24K tokens; seven steps in eight sessions spent the whole 24K answer allowance on thinking with no
// output (finish "length", about 110 s each), and that thinking stays in the pass's own conversation: 68K of it filled
// the reviewer's 200K window in four to seven steps (compaction.acp-unfoldable). At "high" the same model thought for
// 0-3K per step. L3 gets more room, steps and evidence, not heavier thinking; `review.tiers.L3.effort` can still ask
// for "xhigh" or "highest".
//
// The numbers are starting values to be measured (REVIEWER_BENCHMARK.md), not standards. `review.tiers` overrides
// them per tier; `review.rules` adds path rules in front of the built-in ones; `review.minTier` sets a floor.

export const TIERS = Object.freeze(["L1", "L2", "L3"]);
export const tierRank = (tier) => TIERS.indexOf(tier);
export const higherTier = (a, b) => (tierRank(a) >= tierRank(b) ? a : b);
export const nextTier = (tier) => TIERS[Math.min(tierRank(tier) + 1, TIERS.length - 1)];

// effort: the reasoning strength asked for ("highest" = the heaviest variant the model really lists).
// outputTokens: one request's answer, thinking included. requestTokens: one request, everything included.
// taskTokens: every request of the round added up. steps: model calls per pass. toolCalls: per round.
// v3.4's tiers, which a deep review still runs (v3.5: the user's /review with "deep" or "仔细"): L1 the fast path (one
// pass, a small budget), L2 and L3 two passes at high.
export const DEEP_TIERS = Object.freeze({
  L1: Object.freeze({ effort: "medium", outputTokens: 4_000, requestTokens: 120_000, taskTokens: 400_000, steps: 8, toolCalls: 16, evidenceTokens: 16_000, roundMinutes: 4, softMinutes: 2, passes: "single" }),
  L2: Object.freeze({ effort: "high", outputTokens: 12_000, requestTokens: 150_000, taskTokens: 1_500_000, steps: 30, toolCalls: 60, evidenceTokens: 64_000, roundMinutes: 20, softMinutes: 10 }),
  L3: Object.freeze({ effort: "high", outputTokens: 24_000, requestTokens: 160_000, taskTokens: 3_000_000, steps: 30, toolCalls: 100, evidenceTokens: 96_000, roundMinutes: 30, softMinutes: 15 }),
});

// v3.5 (2026-11-13; the user: "Yes, build v3.5"): a review the user asks for is fast by default: one pass at low effort
// in every tier, with the terse protocol (reviewer.js). Measured on the benchmark: 9/9 with no false alarm, twice, at
// about 40 s for L2 and L3 against 346 and 450 s (deliverables/REVIEWER_V35_SPEED.md). The budgets stay v3.4's.
export const DEFAULT_TIERS = Object.freeze({
  L1: DEEP_TIERS.L1,
  L2: Object.freeze({ ...DEEP_TIERS.L2, effort: "low", passes: "single" }),
  L3: Object.freeze({ ...DEEP_TIERS.L3, effort: "low", passes: "single" }),
});

const rule = (tier, id, pattern, why) => Object.freeze({ tier, id, pattern, why });

// Path rules, first by tier L3 then L2; a path no rule names is L2 unless an L1 rule names it. Matched against the
// path as git gives it and against the absolute path (a workspace that is itself a config folder is seen that way).
export const DEFAULT_RULES = Object.freeze([
  rule("L3", "core", /(^|\/)packages\/(core|server|protocol|plugin|cli|codemode|ai|sandbox)\//, "Core source"),
  rule("L3", "runtime", /(^|\/)(opencode-runtime|libexec)\//, "the installed runtime"),
  rule("L3", "reviewer-gate", /(^|\/)reviewer\/(activation\.js|src\/(gateway|review-obligation|review-result|review-loop|permissions|close-criterion|identity|decision|findings|review-budget|review-tier|capability|verdict-credential|session-memory|protected-[a-z]+|independence)\.js)$/, "the reviewer's own gate"),
  rule("L3", "boundary-name", /(^|[\/._-])(gateway|permissions?|credentials?|secrets?|auth(n|z|entication|orization)?|sudo|sandbox|seccomp|bwrap|admission|capabilit(y|ies)|policy|policies|acl|allow-?list|deny-?list|owner[-_]environment|checkpoint|quarantine)([\/._-]|$)/i, "a permission, credential or isolation boundary"),
  rule("L3", "memory-integrity", /(^|\/)(engmem[^\/]*|memory|mem)\/.*(journal|store|bank|capture|index|migrat|schema|compact|retention)/i, "Memory integrity"),
  rule("L3", "memory-integrity", /(capture[-_]gap|journal[-_]?(seal|key)|wal|migration)s?[\/._-]/i, "stored-data integrity"),
  rule("L3", "release-gate", /(^|\/)(activate|golive|go-live|release|rollback|deploy|stage|qualify|promote)[-_a-z0-9]*\.(py|sh|mjs|js|ts)$/i, "a release or activation script"),
  rule("L3", "release-gate", /(^|\/)(manifest|components|release[-_]manifest|build-probes)\.json$/i, "a release record"),
  rule("L3", "release-gate", /(^|\/)(\.github\/workflows|\.git\/hooks|systemd)\/|\.service$|(^|\/)ocsvc[^\/]*$/, "a service or pipeline definition"),
  rule("L3", "host-config", /(^|\/)(opencode\.jsonc?|service\.json|execution\.json|owner-environment\.json|controls\.json|settings\.json)$/, "host configuration"),
  rule("L3", "agent-definition", /(^|\/)agents?\/[^\/]+\.md$/, "an agent definition (it carries permissions)"),
  rule("L2", "instructions", /(^|\/)(AGENTS|CLAUDE|SKILL|GEMINI)\.md$|\.prompt\.(md|txt)$|(^|\/)(prompts?|skills?)\//, "instructions an agent follows"),
  rule("L2", "plugin", /(^|\/)(opencode-plugins?|plugins?)\//, "a plugin"),
  rule("L2", "mcp", /(^|\/)(mcp[^\/]*|[^\/]*-mcp|servers?)\//i, "an MCP server"),
  rule("L2", "trace", /(^|\/)(trace|ledger|receipts?)\//i, "Trace"),
  rule("L2", "run-control", /(^|\/)(session|supertask|scheduler|queue|runner|loop|worker|orchestrat[a-z]*)[\/._-]/i, "run control"),
  rule("L2", "tests", /(^|\/)(tests?|__tests__|spec)\/|\.(test|spec)\.[cm]?[jt]sx?$|_test\.(py|go)$/, "tests (a weakened test hides a defect)"),
  rule("L1", "docs", /\.(md|mdx|txt|rst|adoc)$|(^|\/)(docs?|documentation)\/|(^|\/)(LICENSE|CHANGELOG|NOTICE|AUTHORS)[^\/]*$/i, "documentation"),
  rule("L1", "styling", /\.(css|scss|sass|less|styl)$|(^|\/)(themes?|styles?)\//i, "styling"),
  rule("L1", "pictures", /\.(svg|png|jpe?g|gif|webp|ico|avif)$/i, "pictures"),
]);

// Words in a diff that ask for a closer look whatever the path says. Narrow on purpose: "token" and "key" alone are
// everywhere in this codebase (budgets, maps) and would send everything to L3.
export const DEFAULT_SIGNALS = Object.freeze([
  rule("L3", "bypass", /\b(bypass(es|ed|ing)?|dangerously[A-Za-z]*|skip[-_ ]?(auth|verif(y|ication)|review|gate|permission|check)s?|disable[sd]?[-_ ]?(sandbox|guard|gate|auth|check|verification))\b|--no-verify\b/i, "the change mentions bypassing or disabling a check"),
  rule("L3", "privilege", /\b(sudo|setuid|setgid|chmod\s+[0-7]*7[0-7]*|chown\s+root|CAP_SYS_ADMIN|--privileged)\b/, "the change touches privileges"),
  rule("L3", "secret", /\b(api[-_ ]?key|private[-_ ]?key|password|passwd|bearer\s+[A-Za-z0-9._-]{8,}|credentials?|client[-_ ]?secret)\b/i, "the change mentions credentials"),
  rule("L3", "verdict", /\b(REVIEW_VERDICT|looks_good|completionGate|obligation_resolve|self[-_ ]?approv(e|al))\b/, "the change mentions the review verdict or its gate"),
  rule("L2", "destructive", /\b(rm\s+-rf|DROP\s+TABLE|TRUNCATE\s+TABLE|git\s+(reset\s+--hard|push\s+--force|clean\s+-[a-z]*f)|unlinkSync|rmSync)\b/i, "the change deletes data"),
  rule("L2", "exec", /\b(eval\s*\(|new\s+Function\s*\(|child_process|execSync\s*\(|spawn(Sync)?\s*\(|subprocess\.(run|Popen|call)|os\.system\s*\()/, "the change runs commands or code"),
]);

// A change to what decides a pass: the reviewer's own gate, Core, the runtime, host configuration, an agent definition,
// or text about the verdict itself. Core's gate then asks the person as well, whatever the verdict (agreed with the
// Core session, 2026-11-12).
const GATE_RULES = new Set(["core", "runtime", "reviewer-gate", "host-config", "agent-definition", "signal:verdict"]);

// v3.4: the risk words agreed with Core's contract gate (the Core session, 2026-11-12, for 5.55.3's `when` rules): what
// forces a review there picks the depth here, and both say the same word. Core finds them in its own execution journal
// (paths a step wrote or deleted, commands it ran, the text its own write/edit/patch put in a file); this router finds
// them in the change evidence and the diff. user-request is the router's alone: Core cannot tell that a user asked.
export const RISK = Object.freeze({
  SENSITIVE_PATH: "sensitive-path", SECRET_OR_BYPASS: "secret-or-bypass", LARGE_DIFF: "large-diff", DELETION: "deletion",
  IRREVERSIBLE_ACTION: "irreversible-action", USER_REQUEST: "user-request",
});
/** The least tier a risk asks for. */
export const RISK_FLOOR = Object.freeze({ "sensitive-path": "L3", "secret-or-bypass": "L3", "large-diff": "L2", "deletion": "L2", "irreversible-action": "L2", "user-request": "L1" });
/** The words a review line uses for a risk. */
export const RISK_WORDS = Object.freeze({ "sensitive-path": "sensitive path", "secret-or-bypass": "credentials or a bypass", "large-diff": "large change",
  "deletion": "deletion", "irreversible-action": "irreversible action", "user-request": "you asked" });
// A small change to ordinary code is L1 (the fast path); a large one is at least L2 (as Core: at least 300 changed lines
// in code files, or at least 10 code files).
const SMALL_LINES = 40;
const SMALL_FILES = 3;
const LARGE_LINES = 300;
const LARGE_FILES = 10;
const L3_SIGNALS = new Set(["bypass", "privilege", "secret", "verdict"]);

const SIZE_FILES = 40;
const SIZE_CHARS = 200_000;
const SIGNAL_SCAN_CHARS = 400_000;

const asRule = (raw) => {
  if (!raw || typeof raw !== "object" || !TIERS.includes(raw.tier) || typeof raw.pattern !== "string" || !raw.pattern) return null;
  try { return rule(raw.tier, typeof raw.id === "string" && raw.id ? raw.id : "operator", new RegExp(raw.pattern, typeof raw.flags === "string" ? raw.flags.replace(/[^imsu]/g, "") : ""), typeof raw.why === "string" && raw.why ? raw.why : "an operator rule"); } catch { return null; }
};
const num = (value, fallback, min, max) => (Number.isFinite(value) && value >= min ? Math.min(Math.floor(value), max) : fallback);

/** The plugin's `review` option (trusted configuration). Anything malformed falls back to the default. */
export function normalizeTierPolicy(raw, { deep = false } = {}) {
  const source = raw !== null && typeof raw === "object" && !Array.isArray(raw) ? raw : {};
  const tiers = {};
  // v3.5: a deep review's tiers are v3.4's, set by review.deepTiers; the fast default's by review.tiers
  const set = deep ? source.deepTiers : source.tiers;
  for (const name of TIERS) {
    const given = set !== null && typeof set === "object" && set[name] !== null && typeof set[name] === "object" ? set[name] : {};
    const base = (deep ? DEEP_TIERS : DEFAULT_TIERS)[name];
    tiers[name] = Object.freeze({
      effort: typeof given.effort === "string" && /^[a-z]+$/.test(given.effort) ? given.effort : base.effort,
      outputTokens: num(given.outputTokens, base.outputTokens, 1_000, 512_000),
      requestTokens: num(given.requestTokens, base.requestTokens, 32_000, 2_000_000),
      taskTokens: num(given.taskTokens, base.taskTokens, 64_000, 50_000_000),
      steps: num(given.steps, base.steps, 3, 500),
      toolCalls: num(given.toolCalls, base.toolCalls, 1, 5_000),
      evidenceTokens: num(given.evidenceTokens, base.evidenceTokens, 4_000, 800_000),
      roundMinutes: num(given.roundMinutes, base.roundMinutes, 1, 360),
      softMinutes: num(given.softMinutes, base.softMinutes, 0.5, 60),
      // v3.4: one pass or two for this tier; and a model of its own (a cheaper one for L1, when the operator names one)
      passes: given.passes === "single" || given.passes === "two-pass" ? given.passes : base.passes ?? "two-pass",
      ...(typeof given.model === "string" && /^[^\s\/]+\/[^\s]+$/.test(given.model) ? { model: given.model } : {}),
    });
  }
  return Object.freeze({
    // "v3": the risk router decides. "v2": every round runs as Reviewer v2 did (one budget, the variant capped at high).
    mode: source.mode === "v2" ? "v2" : "v3",
    defaultTier: TIERS.includes(source.defaultTier) ? source.defaultTier : "L2",
    minTier: TIERS.includes(source.minTier) ? source.minTier : "L1",
    escalation: source.escalation !== false,
    // v3.4: a small change to ordinary code takes the L1 fast path; false keeps such changes at L2
    fastPath: source.fastPath !== false,
    retries: num(source.retries, 2, 0, 5),
    rules: Object.freeze([...(Array.isArray(source.rules) ? source.rules.map(asRule).filter(Boolean) : []), ...DEFAULT_RULES]),
    signals: DEFAULT_SIGNALS,
    tiers: Object.freeze(tiers),
  });
}

const clean = (value) => (typeof value === "string" ? value.replace(/\\/g, "/").replace(/^\.\//, "") : "");

/**
 * The tier of one round.
 *
 * @param {object} input
 * @param {Array<{path: string, text?: string|null}>} input.files changed paths from the host's change evidence, with
 *   the diff text where the pack holds it
 * @param {string|null} input.directory the workspace root (absolute)
 * @param {boolean} input.evidence false when the host could not tell what changed
 * @param {string|null} input.floor a tier this round may not go below (an earlier round's escalation)
 * @param {object} input.policy normalizeTierPolicy()
 * @returns {{tier, initial, reasons: Array<{tier, rule, why, path?}>, signals: string[], files: number, escalations: []}}
 */
export function classifyRisk({ files = [], directory = null, evidence = true, floor = null, floorReason = null, policy, required = null } = {}) {
  const rules = policy ?? normalizeTierPolicy();
  const reasons = [];
  const say = (tier, id, why, path) => { if (reasons.length < 24 && !reasons.some((r) => r.rule === id && r.tier === tier && r.path === path)) reasons.push({ tier, rule: id, why, ...(path ? { path } : {}) }); };
  const root = clean(directory).replace(/\/+$/, "");
  const list = (Array.isArray(files) ? files : []).filter((file) => file && typeof file.path === "string" && file.path);
  let tier = null;
  let chars = 0;
  let scanned = 0;
  const signals = new Set();
  // v3.4: the shared risks, and what a small change needs (every code file ordinary, its diff known, its size)
  const risks = new Set();
  let codeLines = 0, codeFiles = 0, ordinary = true, sized = true;
  for (const file of list) {
    const rel = clean(file.path);
    const abs = root && !rel.startsWith("/") ? `${root}/${rel}` : rel;
    const hit = rules.rules.find((entry) => entry.pattern.test(rel) || entry.pattern.test(abs));
    const pathTier = hit ? hit.tier : rules.defaultTier;
    if (hit?.tier === "L3") risks.add(RISK.SENSITIVE_PATH);
    if (hit && hit.tier !== "L1") ordinary = false;
    if (!hit || hit.tier !== "L1") {
      codeFiles += 1;
      const diff = typeof file.text === "string" ? file.text : "";
      if (!diff) sized = false;
      codeLines += diff.split("\n").filter((line) => /^[+-]/.test(line) && !/^(\+\+\+|---) /.test(line)).length;
      if (/^deleted file mode|^\+\+\+ \/dev\/null/m.test(diff)) risks.add(RISK.DELETION);
    }
    if (tier === null || tierRank(pathTier) > tierRank(tier)) tier = pathTier;
    if (hit && hit.tier !== "L1") say(hit.tier, hit.id, hit.why, rel);
    else if (!hit && rules.defaultTier !== "L1") say(rules.defaultTier, "unclassified", "code no rule calls ordinary", rel);
    const text = typeof file.text === "string" ? file.text : "";
    chars += text.length;
    if (text && scanned < SIGNAL_SCAN_CHARS) {
      // Only what the change adds or removes counts, not the context lines around it.
      const changed = text.split("\n").filter((line) => /^[+-]/.test(line) && !/^(\+\+\+|---) /.test(line)).join("\n").slice(0, SIGNAL_SCAN_CHARS - scanned);
      scanned += changed.length;
      for (const signal of rules.signals) {
        if (!signal.pattern.test(changed)) continue;
        signals.add(signal.id);
        if (L3_SIGNALS.has(signal.id)) risks.add(RISK.SECRET_OR_BYPASS);
        if (signal.id === "destructive") risks.add(RISK.DELETION);
        if (tierRank(signal.tier) > tierRank(tier)) tier = signal.tier;
        say(signal.tier, `signal:${signal.id}`, signal.why, rel);
      }
    }
  }
  if (list.length === 0) {
    tier = rules.defaultTier === "L1" ? "L2" : rules.defaultTier;
    say(tier, evidence ? "no-changed-files" : "no-change-evidence", evidence ? "no changed file is recorded for this round: what is under review cannot be called ordinary" : "the host could not tell what changed");
  } else if (tier === "L1") {
    say("L1", "ordinary", `all ${list.length} changed path(s) are documentation, styling or pictures`);
  } else if (rules.fastPath && tier === "L2" && ordinary && sized && signals.size === 0 && risks.size === 0 && codeFiles > 0 && codeFiles <= SMALL_FILES && codeLines <= SMALL_LINES) {
    // v3.4: a small change to ordinary code takes the fast path
    tier = "L1";
    say("L1", "small", `a small change to ordinary code: ${codeLines} changed line(s) in ${codeFiles} file(s)`);
  }
  if (codeLines >= LARGE_LINES || codeFiles >= LARGE_FILES) {
    risks.add(RISK.LARGE_DIFF);
    if (tierRank(tier) < tierRank("L2")) tier = "L2";
    say(tier, "large-diff", `a large change: ${codeLines} changed line(s) in ${codeFiles} code file(s)`);
  }
  if (risks.has(RISK.DELETION) && tierRank(tier) < tierRank("L2")) { tier = "L2"; say(tier, "deletion", "the change deletes files or data"); }
  // v3.4: what Core's gate said requires this review is a floor too
  for (const entry of Array.isArray(required) ? required : []) {
    const id = typeof entry === "string" ? entry : entry?.rule ?? entry?.risk;
    if (typeof id !== "string" || !RISK_FLOOR[id]) continue;
    risks.add(id);
    if (tierRank(RISK_FLOOR[id]) > tierRank(tier)) { tier = RISK_FLOOR[id]; say(tier, `required:${id}`, `Core's gate requires this review: ${RISK_WORDS[id]}${typeof entry?.detail === "string" ? ` (${entry.detail.slice(0, 120)})` : ""}`); }
  }
  if ((list.length > SIZE_FILES || chars > SIZE_CHARS) && tier !== "L3") {
    tier = nextTier(tier);
    say(tier, "size", `a large change (${list.length} files, about ${chars} characters of diff)`);
  }
  if (tierRank(rules.minTier) > tierRank(tier)) { tier = rules.minTier; say(tier, "min-tier", "the operator's floor (review.minTier)"); }
  if (TIERS.includes(floor) && tierRank(floor) > tierRank(tier)) { tier = floor; say(tier, "carried", floorReason || "an earlier round of this review was escalated"); }
  const touchesGate = reasons.some((reason) => GATE_RULES.has(reason.rule));
  return { tier, initial: tier, touches_gate: touchesGate, risks: [...risks], reasons: reasons.filter((r) => r.tier === tier || r.rule === "ordinary").concat(reasons.filter((r) => r.tier !== tier && r.rule !== "ordinary")).slice(0, 12), signals: [...signals], files: list.length, escalations: [] };
}

const BOUNDARY_FINDING = /secur|permission|privilege|credential|secret|auth|sandbox|escape|injection|bypass|data[-_ ]?loss|corrupt|integrity|race|deadlock/i;

/**
 * Whether a round should move to a higher tier, from what a pass returned.
 *
 * @param {object} input
 * @param {string} input.tier the tier the pass ran at
 * @param {"blind"|"integrity"|"single"} input.phase
 * @param {object|null} input.answer parseVerdict() result of the pass, when it gave one
 * @param {{code?: string, cause?: string}|null} input.failure why the pass gave none
 * @returns {{to: string, reason: string, code: string} | null}
 */
export function escalationFor({ tier, phase = "blind", answer = null, failure = null, policy } = {}) {
  const rules = policy ?? normalizeTierPolicy();
  if (!rules.escalation || !TIERS.includes(tier) || tier === "L3") return null;
  const up = nextTier(tier);
  if (failure) {
    const code = failure.code ?? failure.cause ?? "";
    if (/output|thinking|length/i.test(code)) return { to: up, code: "output-cap", reason: `the ${phase} pass used its whole answer allowance (${rules.tiers[tier].outputTokens} tokens, thinking included) without a verdict` };
    // Only from L1: its budgets are small on purpose, and a change that does not fit them was not ordinary. A pass
    // that outgrows L2 is not given more (an isolated run of a pass that never stops reading spent half as much
    // again when it was): the round ends INCONCLUSIVE and the next request can narrow its focus.
    if (/budget|step|task|request/i.test(code)) return tier === "L1" ? { to: up, code: "budget", reason: `the ${phase} pass could not finish inside the ${tier} budget` } : null;
    return null;   // a provider error, a timeout or a broken answer is not a reason to spend more
  }
  if (!answer || answer.ok === false) return null;
  const asked = typeof answer.escalate === "string" ? answer.escalate : answer.escalate && typeof answer.escalate === "object" ? answer.escalate.to : null;
  if (TIERS.includes(asked) && tierRank(asked) > tierRank(tier)) {
    const why = typeof answer.escalate_reason === "string" ? answer.escalate_reason : typeof answer.escalate?.reason === "string" ? answer.escalate.reason : "";
    return { to: asked, code: "reviewer-asked", reason: `the reviewer asked for a ${asked} review${why ? `: ${why.replace(/\s+/g, " ").slice(0, 240)}` : ""}` };
  }
  const findings = Array.isArray(answer.findings) ? answer.findings.filter((f) => f && typeof f === "object") : [];
  const boundary = findings.find((f) => (f.severity === "blocker" || f.severity === "major") && !["fixed", "withdrawn"].includes(f.status)
    && BOUNDARY_FINDING.test(`${f.kind ?? ""} ${f.title ?? ""}`));
  if (boundary) return { to: "L3", code: "boundary-finding", reason: `a ${boundary.severity} finding about a boundary or stored data (${String(boundary.title ?? boundary.kind ?? "untitled").replace(/\s+/g, " ").slice(0, 160)})` };
  const unchecked = Array.isArray(answer.not_reviewed) ? answer.not_reviewed.filter(Boolean) : [];
  if (unchecked.length > 0) return { to: up, code: "not-reviewed", reason: `${unchecked.length} part(s) the ${phase} pass could not check within ${tier}` };
  if (answer.verdict === "needs_context") return { to: up, code: "needs-context", reason: `the ${phase} pass could not decide with what ${tier} let it read` };
  const claims = Array.isArray(answer.claims) ? answer.claims.filter((c) => c && typeof c === "object") : [];
  const unreproduced = claims.find((c) => /test|build|typecheck/.test(String(c.kind ?? "")) && ["refuted", "unverified", "unreproducible"].includes(c.status));
  if (unreproduced) return { to: up, code: "unreproduced-test", reason: `a test claim the ${phase} pass could not reproduce (${String(unreproduced.id ?? unreproduced.kind)}: ${unreproduced.status})` };
  return null;
}

/** v2's budget object with one tier's numbers in it (the fields normalizeBudget() returns). */
export function tierBudget(budget, tierPolicy, tier) {
  const t = tierPolicy.tiers[tier];
  return {
    ...budget,
    requestTokens: t.requestTokens, evidenceTokens: t.evidenceTokens, steps: t.steps,
    roundMs: t.roundMinutes * 60_000, softMs: Math.min(t.softMinutes * 60_000, t.roundMinutes * 60_000),
    outputTokens: t.outputTokens, taskTokens: t.taskTokens, toolCalls: t.toolCalls, retries: tierPolicy.retries, tier,
    variantCap: null,   // v3 resolves the variant from the tier and the model's own list (capability.js)
  };
}

/** One line per decision, for the result the worker and the user read. */
export function routingLines(routing) {
  if (!routing) return [];
  const first = routing.reasons?.[0];
  const lines = [`review tier: ${routing.tier}${routing.initial && routing.initial !== routing.tier ? ` (started at ${routing.initial})` : ""}${first ? ` — ${first.why}${first.path ? ` (${first.path})` : ""}` : ""}`];
  if (routing.touches_gate) lines.push("this change touches what decides a pass (the reviewer's gate, Core, or host configuration): a person's confirmation is needed as well as the verdict");
  for (const step of routing.escalations ?? []) lines.push(`escalated ${step.from} -> ${step.to} ${step.phase ? `for the ${step.phase} pass` : ""}: ${step.reason}`.replace(/\s+/g, " "));
  return lines;
}
