// What one review round may spend.
//
// A round had no limit of any kind: no wall-clock time (rounds of 8 to 25 minutes), no bound on what the reviewer
// pulled into its context (one reviewer conversation reached 718K-865K tokens per request), and 300 seconds for a
// command whatever the round had left. A round now has a budget, the reviewer is told it up front, and the host
// holds it:
//
//   request    the size of every request the reviewer's model is sent. One reviewer conversation reached 906K
//              tokens (ses_e3ba388, 2026-11-11): two thirds of it the model's own thinking, which the provider carries
//              into every next step and which no limit on tool output sees. A pass's next request is measured from
//              what the provider reported for its last step (its prompt: input + cache read + cache write; plus that
//              step's output and thinking) and the tool output taken since; the step still running is assumed to add
//              as much as the largest step of the pass so far. From the budget minus the conclusion reserve on, only
//              the verdict fits: every tool call is refused, and the reserve is what the concluding step spends. A pass
//              that keeps calling tools all the same is stopped once its next request would pass the budget plus the
//              reserve, or once it steps past its step limit; a step that ends with an answer is never cut off.
//   seed       what a pass starts from (the fixed part of every request, measured, plus the pass's own prompt) has to
//              leave room for the work and the conclusion; a pack that does not is cut, section by section
//              (context-pack.js fitContextPack), and one that still does not is not dispatched.
//   evidence   tokens of tool output the reviewer may take in. At the limit only review_check still runs: the
//              reviewer concludes and lists what it did not reach.
//   steps      model steps per pass. Core's own limit is the reviewer agent's (100 in its definition).
//   variant    the heaviest reasoning variant a round runs with: "#max" let one step think for 128K tokens.
//   time       the round's wall clock. The blind pass gets a share of it; what is left belongs to the integrity
//              pass. A round that runs out ends as a timeout, which the next request may continue.
//   sandbox    seconds of command time across the round's review_check / review_scratch_exec / shell calls.
//
// Estimates are deliberately simple and err high: bytes over 3.5 for text (CJK text is denser than four characters
// a token), a flat figure for each picture. The provider's own counts replace them as soon as a step reports.

export const REQUEST_TOKEN_TARGET = 150_000;

/** Reasoning variants from lightest to heaviest, as Core names them (core/src/variant.ts). */
export const VARIANT_ORDER = Object.freeze(["none", "minimal", "low", "medium", "high", "xhigh", "max"]);

export const DEFAULT_BUDGET = Object.freeze({
  evidenceTokens: 64_000,
  roundMs: 20 * 60_000,
  softMs: 5 * 60_000,
  blindShare: 0.65,
  sandboxMs: 10 * 60_000,
  execTimeoutMs: 120_000,
  maxExecTimeoutMs: 600_000,
  requestTokens: REQUEST_TOKEN_TARGET,
  // Kept free for the conclusion: the verdict line with every finding and claim, and the thinking before it.
  reserveTokens: 16_000,
  // Room a pass needs for its own investigation beyond the seed; a seed that leaves less is cut.
  workTokens: 24_000,
  // System prompt and tool definitions of a reviewer request, until a round has measured them (60-75K with the
  // worker's 80 tools; far less with the reviewer's own list).
  baseTokens: 60_000,
  steps: 30,
  variantCap: "high",
});

const IMAGE_TOKENS = 1_600;
const BYTES_PER_TOKEN = 3.5;
// Steps a pass may still take after its step limit, each answered with a refusal, before it is stopped.
const STEP_GRACE = 5;
const positive = (value, fallback, { min = 1, max = Number.MAX_SAFE_INTEGER } = {}) =>
  (Number.isFinite(value) && value >= min ? Math.min(Math.floor(value), max) : fallback);
const count = (value) => (Number.isFinite(value) && value > 0 ? Math.floor(value) : 0);

/** The plugin's `budget` option (trusted configuration), in the units an operator writes: tokens, minutes, seconds. */
export function normalizeBudget(raw) {
  const source = raw !== null && typeof raw === "object" && !Array.isArray(raw) ? raw : {};
  return {
    evidenceTokens: positive(source.evidenceTokens, DEFAULT_BUDGET.evidenceTokens, { min: 4_000, max: 800_000 }),
    roundMs: source.roundMinutes === 0 ? 0 : positive(source.roundMinutes * 60_000, DEFAULT_BUDGET.roundMs, { min: 60_000, max: 6 * 3_600_000 }),
    softMs: positive(source.softMinutes * 60_000, DEFAULT_BUDGET.softMs, { min: 30_000, max: 3_600_000 }),
    blindShare: Number.isFinite(source.blindShare) && source.blindShare >= 0.3 && source.blindShare <= 0.9 ? source.blindShare : DEFAULT_BUDGET.blindShare,
    sandboxMs: positive(source.sandboxSeconds * 1000, DEFAULT_BUDGET.sandboxMs, { min: 10_000, max: 3 * 3_600_000 }),
    execTimeoutMs: positive(source.execSeconds * 1000, DEFAULT_BUDGET.execTimeoutMs, { min: 1_000, max: 3_600_000 }),
    maxExecTimeoutMs: positive(source.maxExecSeconds * 1000, DEFAULT_BUDGET.maxExecTimeoutMs, { min: 1_000, max: 3_600_000 }),
    requestTokens: positive(source.requestTokens, DEFAULT_BUDGET.requestTokens, { min: 32_000, max: 2_000_000 }),
    reserveTokens: positive(source.reserveTokens, DEFAULT_BUDGET.reserveTokens, { min: 4_000, max: 128_000 }),
    workTokens: positive(source.workTokens, DEFAULT_BUDGET.workTokens, { min: 4_000, max: 1_000_000 }),
    baseTokens: Number.isFinite(source.baseTokens) && source.baseTokens >= 0 ? Math.min(Math.floor(source.baseTokens), 1_000_000) : DEFAULT_BUDGET.baseTokens,
    steps: positive(source.steps, DEFAULT_BUDGET.steps, { min: 3, max: 500 }),
    variantCap: source.variantCap === null || source.variantCap === "off" ? null
      : VARIANT_ORDER.includes(source.variantCap) ? source.variantCap : DEFAULT_BUDGET.variantCap,
  };
}

export const estimateTokens = (text) => (typeof text === "string" && text.length ? Math.ceil(Buffer.byteLength(text) / BYTES_PER_TOKEN) : 0);

/**
 * What one request may hold at all on a model: its window less its output allowance and a slack of 2% of the window
 * (as Core's own margin: at least 1,024 and at most 8,192 tokens). Infinity when the window is not known.
 */
export function windowCeiling({ contextLimit = null, outputLimit = null, pressure = null } = {}) {
  if (!Number.isSafeInteger(contextLimit) || contextLimit <= 0) return Infinity;
  const output = Math.min(Number.isSafeInteger(outputLimit) && outputLimit > 0 ? outputLimit : 32_000, 32_000, Math.floor(contextLimit / 4));
  const slack = Math.min(8_192, Math.max(1_024, Math.floor(contextLimit * 0.02)));
  const fits = Math.max(0, contextLimit - output - slack);
  // v3.1: where the host starts its context maintenance (agent `context.pressure`), a reviewer's request stays below
  // it: inside one pass nothing can be folded (the current turn stays verbatim), so maintenance can only fail it.
  return Number.isFinite(pressure) && pressure > 0 && pressure < 1 ? Math.min(fits, Math.floor(contextLimit * pressure)) : fits;
}

/**
 * The most one request of this round may hold: the budget, and on a small window less: a pass is stopped only past
 * the budget plus the reserve its conclusion keeps, so both together stay inside what the window takes.
 */
export function requestLimitFor(budget, window = {}) {
  const target = Number.isFinite(budget?.requestTokens) && budget.requestTokens > 0 ? budget.requestTokens : REQUEST_TOKEN_TARGET;
  const ceiling = windowCeiling(window);
  if (!Number.isFinite(ceiling)) return target;
  const reserve = Math.min(budget?.reserveTokens ?? DEFAULT_BUDGET.reserveTokens, Math.floor(ceiling * 0.15));
  return Math.max(0, Math.min(target, ceiling - reserve));
}

/**
 * What a pass plans a request of `limit` tokens for: the reserve its conclusion keeps, the room its investigation
 * needs, and the fixed part of a request (`base` when it has been measured). Each is the budget's figure, scaled down
 * for a small window so a smaller model gets a smaller review rather than none; at 150K they are the figures as set.
 */
export function requestShares(budget, { limit, base = null }) {
  return {
    reserve: Math.min(budget?.reserveTokens ?? DEFAULT_BUDGET.reserveTokens, Math.floor(limit * 0.15)),
    work: Math.min(budget?.workTokens ?? DEFAULT_BUDGET.workTokens, Math.floor(limit * 0.2)),
    base: Number.isFinite(base) && base >= 0 ? Math.floor(base) : Math.min(budget?.baseTokens ?? DEFAULT_BUDGET.baseTokens, Math.floor(limit * 0.4)),
  };
}

/**
 * Whether a measured fixed part can be one: at most twice the budget's estimate for this limit and at most 60% of the
 * limit. A first prompt that carried earlier history is not one, and planning with it would leave no room for any seed.
 */
export function plausibleBase(tokens, budget, { limit }) {
  return Number.isFinite(tokens) && tokens >= 0 && tokens <= requestShares(budget, { limit }).base * 2 && tokens <= limit * 0.6;
}

/** Tokens a pass's own prompt may take: the request limit less the fixed part, the work and the reserve. */
export function seedAllowance(budget, { limit, base = null }) {
  const shares = requestShares(budget, { limit, base });
  return Math.max(0, limit - shares.base - shares.reserve - shares.work);
}

/**
 * The prompt size of one model step as the provider reported it (Core's step tokens: `input` is the uncached part,
 * so the prompt is input + cache read + cache write), and what the step added (output and thinking). Null when the
 * report is not one.
 */
export function stepUsage(tokens) {
  if (tokens === null || typeof tokens !== "object") return null;
  const cache = tokens.cache !== null && typeof tokens.cache === "object" ? tokens.cache : {};
  const prompt = count(tokens.input) + count(cache.read) + count(cache.write);
  const output = count(tokens.output);
  const reasoning = count(tokens.reasoning);
  if (prompt === 0 && output === 0 && reasoning === 0) return null;
  return { prompt, output, reasoning };
}

/** Tokens a tool result puts into the reviewer's context: its text, and each picture or file part at a flat cost. */
export function resultTokens(result) {
  if (result === null || result === undefined) return 0;
  if (typeof result === "string") return estimateTokens(result);
  if (typeof result !== "object") return estimateTokens(String(result));
  const content = result.content ?? result.output ?? result.result;
  if (typeof content === "string") return estimateTokens(content);
  if (Array.isArray(content)) {
    return content.reduce((total, part) => total + (part?.type === "text" && typeof part.text === "string" ? estimateTokens(part.text)
      : part?.type === "file" || part?.type === "image" ? IMAGE_TOKENS : estimateTokens(safeJson(part))), 0);
  }
  if (content !== undefined) return estimateTokens(safeJson(content));
  return estimateTokens(safeJson(result));
}

function safeJson(value) {
  try { return JSON.stringify(value) ?? ""; } catch { return String(value); }
}

/** What stays callable once the evidence budget is spent: one bounded mechanical check at a time. */
const AFTER_LIMIT = new Set(["review_check"]);
/** What stays callable whatever the budget: a session closing its own request answers in a few hundred bytes. */
const CLOSING = new Set(["obligation_read", "obligation_resolve"]);
/** Core truncates a tool's text output at 50 KiB before the model sees it (core ToolOutput.truncate). */
const RESULT_TOKENS_MAX = Math.ceil(51_200 / BYTES_PER_TOKEN);
/** What a step adds (output and thinking) before any step of the round has reported. */
const FIRST_STEP_OUT = 8_192;

// `start`: the size of the conversation a pass continues (null: it opened its own); `carried`: the tool output of the
// step that just ended (Core runs a step's tools before it reports the step, so that output is taken first and is
// part of the next request); `since`: output taken in the step running now; `pending`: calls of the running step
// admitted and not yet answered; `refusedAt`: the step in which the pass was first told to conclude.
const freshPass = (phase, seed, start = null) => ({ phase, seed, start, steps: 0, firstPrompt: null, lastPrompt: null, lastOut: 0, maxOut: 0,
  lastFinish: null, lastVisible: null, thinkingOnly: 0, carried: 0, since: 0, pending: 0, maxPrompt: 0, reasoning: 0, output: 0, refused: 0, refusedAt: null });
const passSummary = (pass) => ({ phase: pass.phase, seed: pass.seed, steps: pass.steps, firstPrompt: pass.firstPrompt,
  maxPrompt: pass.maxPrompt, reasoning: pass.reasoning, output: pass.output, refused: pass.refused, ...(pass.thinkingOnly ? { thinkingOnly: pass.thinkingOnly } : {}) });

/**
 * The running account of one round.
 *
 * @param {object} budget normalizeBudget's result
 * @param {object} [options]
 * @param {number} [options.requestLimit] requestLimitFor's result for the round's model (default: the budget's)
 * @param {number} [options.base] the measured fixed part of a request (default: the budget's estimate)
 */
export function createRoundMeter(initialBudget = DEFAULT_BUDGET, { now = () => Date.now(), requestLimit = null, base = null, ceiling = null } = {}) {
  let budget = initialBudget;
  const startedAt = now();
  let limit = Number.isFinite(requestLimit) && requestLimit > 0 ? requestLimit : budget.requestTokens ?? REQUEST_TOKEN_TARGET;
  const shares = requestShares(budget, { limit, base });
  let reserve = shares.reserve;
  let stepLimit = budget.steps ?? DEFAULT_BUDGET.steps;
  let fixed = shares.base;
  let evidence = 0, calls = 0, sandboxMs = 0, refused = 0, roundMaxOut = 0;
  const passes = [];
  let pass = freshPass(null, 0);
  // What the model's window takes at all (windowCeiling): a request past it cannot be sent.
  let hardCeiling = Number.isFinite(ceiling) && ceiling > 0 ? ceiling : Infinity;
  // Reviewer v3 (a tier's budget, review-tier.js tierBudget): limits checked before a model call is made. Absent in
  // a v2 budget, where precall() only counts.
  const whole = (value) => (Number.isFinite(value) && value > 0 ? Math.floor(value) : null);
  let outputCap = whole(budget.outputTokens), taskLimit = whole(budget.taskTokens), toolLimit = whole(budget.toolCalls);
  let retryLimit = Number.isFinite(budget.retries) && budget.retries >= 0 ? Math.floor(budget.retries) : null;
  let tier = typeof budget.tier === "string" ? budget.tier : null;
  let task = 0, modelCalls = 0, toolCount = 0, retries = 0, precallStop = null;
  const seenSteps = new Set();
  const nextOf = (p) => (p.lastPrompt === null ? (p.start ?? fixed) + p.seed : p.lastPrompt + p.lastOut) + p.carried + p.since;
  const projected = () => nextOf(pass);
  const conclude = (message) => {
    refused += 1; pass.refused += 1;
    // Told in the running step; the step after it is the pass's chance to conclude.
    if (pass.refusedAt === null) pass.refusedAt = pass.steps + 1;
    return message;
  };
  return {
    get budget() { return budget; }, startedAt, get requestLimit() { return limit; },
    /**
     * A pass begins. One that opened its conversation is counted from the fixed part and its own prompt; one that
     * continues a conversation (`continues`: pass 1's, or a resumed round's, whose size is `conversationTokens`) from
     * that conversation's size.
     */
    beginPass(phase, { seedTokens = 0, continues = false, conversationTokens = null } = {}) {
      const start = !continues ? null
        : pass.phase !== null || pass.steps > 0 ? nextOf(pass)
          : Number.isFinite(conversationTokens) && conversationTokens > 0 ? Math.floor(conversationTokens) : null;
      if (pass.phase !== null || pass.steps > 0) passes.push(passSummary(pass));
      pass = freshPass(phase ?? "single", count(seedTokens), start);
      pass.continues = continues === true;
    },
    /**
     * A model step of the current pass ended: the provider's usage report (Core's step tokens) and how the step
     * finished ("tool-calls" when another step follows, "stop" when it answered; null when not reported).
     */
    step(tokens, { finish = null, id = null } = {}) {
      // One step may be reported twice (the run's own stream and the host's event feed): it counts once.
      if (typeof id === "string" && id) {
        if (seenSteps.has(id)) return false;
        seenSteps.add(id);
      }
      const usage = stepUsage(tokens);
      if (usage) task += usage.prompt + usage.output + usage.reasoning;
      pass.steps += 1;
      pass.pending = 0;
      pass.lastFinish = typeof finish === "string" ? finish : null;
      // A step whose provider reported no usage still happened: its tool output stays with the next request, and its
      // own output is unknown (the largest step so far stands in for it).
      if (!usage) {
        pass.carried += pass.since + (pass.maxOut || roundMaxOut || FIRST_STEP_OUT);
        pass.since = 0;
        return;
      }
      if (pass.firstPrompt === null) pass.firstPrompt = usage.prompt;
      pass.lastPrompt = usage.prompt;
      pass.lastOut = usage.output + usage.reasoning;
      // v3.1: a step that ended on the answer's cap having written nothing but thinking (measured live: 24,000 of
      // 24,000 tokens thinking, finish "length", 110 s) is not continued: precall stops the pass.
      pass.lastVisible = usage.output;
      if (pass.lastFinish === "length" && usage.output === 0 && usage.reasoning > 0) pass.thinkingOnly += 1;
      pass.maxOut = Math.max(pass.maxOut, pass.lastOut);
      roundMaxOut = Math.max(roundMaxOut, pass.lastOut);
      // This step's tool output was taken before the step was reported: it is part of the next request.
      pass.carried = pass.since;
      pass.since = 0;
      pass.maxPrompt = Math.max(pass.maxPrompt, usage.prompt);
      pass.reasoning += usage.reasoning;
      pass.output += usage.output;
      return true;
    },
    /**
     * Before a model call of the current pass is made (the host's request hook). Returns the most the answer may hold
     * (`maxTokens`, thinking included; null when this budget sets none) and, when the call may not be made at all,
     * `stop` with its `code`: "window" (it would not fit the model), "request" (over the request budget after the
     * pass was told to conclude, or half as much again in any case), "task" (the round's requests added up), "steps".
     * `bytes` is the request as the host is about to send it; it sizes a pass that has no reported step yet.
     */
    precall({ bytes = null, modelOutput = null } = {}) {
      modelCalls += 1;
      pass.calls = (pass.calls ?? 0) + 1;
      const enforced = outputCap !== null || taskLimit !== null;
      const cap = outputCap === null ? null : Math.max(256, Math.min(outputCap, Number.isFinite(modelOutput) && modelOutput > 0 ? Math.floor(modelOutput) : outputCap));
      if (!enforced) return { maxTokens: null, stop: null, code: null };
      const sized = Number.isFinite(bytes) && bytes > 0 ? Math.ceil(bytes / BYTES_PER_TOKEN) : 0;
      const next = pass.lastPrompt === null ? Math.max(projected(), sized) : projected();
      const out = cap ?? (pass.maxOut || roundMaxOut || FIRST_STEP_OUT);
      const stop = (code, message) => { precallStop = { code, message, phase: pass.phase, next, at: now() }; return { maxTokens: cap, stop: message, code }; };
      if (pass.lastFinish === "length" && pass.lastVisible === 0 && pass.thinkingOnly > 0) {
        return stop("thinking", `its last step spent the whole ${cap ?? "answer"}-token allowance on thinking and wrote nothing: the pass is not continued`);
      }
      if (next + out > hardCeiling) return stop("window", `its next request would hold about ${next} tokens plus up to ${out} of answer, more than the model's window takes`);
      if (next > limit + reserve && (pass.refusedAt !== null || next > limit * 1.5)) {
        return stop("request", `its next request would hold about ${next} tokens, over the ${limit}-token request budget and the ${reserve} kept for its conclusion`);
      }
      if (taskLimit !== null && task + next + out > taskLimit) return stop("task", `the round's requests add up to about ${task} tokens and the next one would take about ${next + out} more, over the round's ${taskLimit}-token budget`);
      if (pass.calls > stepLimit + STEP_GRACE) return stop("steps", `it made ${pass.calls - 1} model calls, past its limit of ${stepLimit}`);
      return { maxTokens: cap, stop: null, code: null };
    },
    /** The last call precall() refused, or null. */
    stoppedBeforeCall() { return precallStop; },
    /** A provider error is about to be retried (`attempt` is the number of the try that would follow, from 2). False: no more. */
    retry(attempt) {
      if (retryLimit === null) return true;
      if (!Number.isFinite(attempt) || attempt - 1 > retryLimit) return false;
      retries += 1;
      return true;
    },
    /**
     * The round moves to a higher tier (review-tier.js): its limits are replaced by the new tier's and the pass that
     * follows may use tools again. What was used stays counted.
     */
    retier(next, { requestLimit: nextLimit = null, ceiling: nextCeiling = null } = {}) {
      if (!next || typeof next !== "object") return;
      budget = { ...budget, ...next };
      limit = Number.isFinite(nextLimit) && nextLimit > 0 ? nextLimit : budget.requestTokens ?? limit;
      reserve = requestShares(budget, { limit, base: fixed }).reserve;
      stepLimit = budget.steps ?? stepLimit;
      if (Number.isFinite(nextCeiling) && nextCeiling > 0) hardCeiling = nextCeiling;
      outputCap = whole(budget.outputTokens); taskLimit = whole(budget.taskTokens); toolLimit = whole(budget.toolCalls);
      retryLimit = Number.isFinite(budget.retries) && budget.retries >= 0 ? Math.floor(budget.retries) : retryLimit;
      tier = typeof budget.tier === "string" ? budget.tier : tier;
      precallStop = null;
    },
    /** A tool result reached the reviewer (charged as Core delivers it: text past 50 KiB is cut). */
    took(result) {
      const tokens = Math.min(resultTokens(result), RESULT_TOKENS_MAX);
      calls += 1; evidence += tokens; pass.since += tokens;
      if (pass.pending > 0) pass.pending -= 1;
    },
    ran(ms) { if (Number.isFinite(ms) && ms > 0) sandboxMs += ms; },
    /** The size of the current pass's next request, as well as it is known. */
    projected,
    /** null when the call may run; otherwise why it may not. */
    refuse(tool) {
      if (CLOSING.has(tool)) return null;
      if (toolLimit !== null && toolCount >= toolLimit) {
        return conclude(`this round has made its ${toolLimit} tool calls. No tool runs from here: write your verdict line now on what you have checked, and list under not_reviewed what you did not get to.`);
      }
      // The step running now adds output and thinking nobody has reported yet: assume as much as the largest step so far.
      const running = pass.maxOut || roundMaxOut || FIRST_STEP_OUT;
      const next = projected() + running;
      if (next >= limit - reserve) {
        return conclude(`this pass's next request would hold about ${next} tokens of its ${limit}-token budget, and ${reserve} are kept for your conclusion. No tool runs from here: write your verdict line now on what you have checked, and list under not_reviewed what you did not get to.`);
      }
      if (pass.steps >= stepLimit) {
        return conclude(`this pass has used its ${stepLimit} steps. No tool runs from here: write your verdict line now on what you have checked, and list under not_reviewed what you did not get to.`);
      }
      if (evidence >= budget.evidenceTokens && !AFTER_LIMIT.has(tool)) {
        refused += 1; pass.refused += 1;
        return `this round's evidence budget is used (about ${evidence} of ${budget.evidenceTokens} tokens of tool output). Conclude now: give the verdict on what you have checked, and list under not_reviewed what you did not get to. review_check still runs if a mechanical fact has to be settled.`;
      }
      // Every call of this step may bring as much as Core passes on (50 KiB): the request after it must still fit the window.
      if (next + (pass.pending + 1) * RESULT_TOKENS_MAX > hardCeiling) {
        refused += 1; pass.refused += 1;
        return `this step already runs ${pass.pending} other call(s), and with this one their output might not fit the model's window. Make this call in your next step if you still need it.`;
      }
      pass.pending += 1;
      toolCount += 1;
      return null;
    },
    /**
     * Why the current pass has to be stopped now, or null. Only a pass that is still stepping, and one that has had its
     * chance to conclude: its next request would not fit the model's window at all; or it was refused, took a step
     * after that, kept calling tools, and its next request would pass the budget plus the reserve kept for its
     * conclusion; or it kept stepping past its step limit. A step that ended with an answer is never cut off.
     */
    overrun() {
      if (pass.lastFinish === "stop" || (pass.lastPrompt === null && pass.steps === 0)) return null;
      const next = projected();
      if (next > hardCeiling) return `its next request would hold about ${next} tokens, more than the model's window takes`;
      if (next > limit + reserve && pass.refusedAt !== null && pass.steps > pass.refusedAt) {
        return `its next request would hold about ${next} tokens, over the ${limit}-token budget and the ${reserve} kept for its conclusion, and it went on calling tools after it was told to conclude`;
      }
      if (pass.steps >= stepLimit + STEP_GRACE) return `it took ${pass.steps} steps, past its limit of ${stepLimit}`;
      return null;
    },
    /** The fixed part of a request as this pass measured it (its first prompt less its seed), or null: only a pass that opened its conversation measures it. */
    measuredBase() { return pass.firstPrompt === null || pass.continues ? null : Math.max(0, pass.firstPrompt - pass.seed); },
    /** Use a measured fixed part for the passes that have not stepped yet. */
    setBase(tokens) { if (Number.isFinite(tokens) && tokens >= 0) fixed = Math.floor(tokens); },
    /** Milliseconds a sandbox command may still take, at most `wanted`; 0 when the round's command time is spent. */
    execAllowance(wanted) {
      const left = Math.max(0, budget.sandboxMs - sandboxMs);
      const clock = budget.roundMs > 0 ? Math.max(0, budget.roundMs - (now() - startedAt)) : Infinity;
      return Math.max(0, Math.min(Number.isFinite(wanted) && wanted > 0 ? wanted : budget.execTimeoutMs, budget.maxExecTimeoutMs, left, clock));
    },
    /** Milliseconds the round's wall clock has left; Infinity when it has no limit. */
    timeLeft() { return budget.roundMs > 0 ? Math.max(0, budget.roundMs - (now() - startedAt)) : Infinity; },
    /** The budget as it stands now (a round that moved up a tier has the higher tier's). */
    current() { return budget; },
    usage() {
      const all = [...passes, ...(pass.phase !== null || pass.steps > 0 ? [passSummary(pass)] : [])];
      return {
        ...(tier ? { tier } : {}),
        // What the provider reported after the fact that no check before a call could have known (a single step far
        // larger than its request could be sized): said, not hidden.
        ...((outputCap !== null || taskLimit !== null) && ((taskLimit !== null && task > taskLimit) || all.some((entry) => entry.maxPrompt > limit + reserve))
          ? { exceeded: [...(taskLimit !== null && task > taskLimit ? ["task"] : []), ...(all.some((entry) => entry.maxPrompt > limit + reserve) ? ["request"] : [])] } : {}),
        ...(outputCap !== null || taskLimit !== null ? { outputCap, taskTokens: task, taskLimit, modelCalls, toolCalls: toolCount, toolCallLimit: toolLimit, retries, retryLimit,
          ...(precallStop ? { stoppedBeforeCall: { code: precallStop.code, phase: precallStop.phase, next: precallStop.next } } : {}) } : {}),
        evidenceTokens: evidence, evidenceLimit: budget.evidenceTokens, toolResults: calls, sandboxMs, sandboxLimitMs: budget.sandboxMs,
        refusedAfterLimit: refused, elapsedMs: now() - startedAt, roundLimitMs: budget.roundMs,
        requestLimit: limit, reserveTokens: reserve, baseTokens: fixed, stepLimit,
        maxPrompt: all.reduce((max, entry) => Math.max(max, entry.maxPrompt), 0),
        reasoningTokens: all.reduce((sum, entry) => sum + entry.reasoning, 0),
        steps: all.reduce((sum, entry) => sum + entry.steps, 0),
        passes: all,
      };
    },
  };
}

const minutes = (ms) => (ms % 60_000 === 0 ? `${ms / 60_000}` : (ms / 60_000).toFixed(1));

/** The budget as the reviewer is told it. */
export function budgetLines(budget, { round = null, max = null, requestLimit = null } = {}) {
  const limit = Number.isFinite(requestLimit) && requestLimit > 0 ? requestLimit : budget.requestTokens;
  return [
    ...(Number.isSafeInteger(round) && Number.isSafeInteger(max) ? [`- Round ${round} of at most ${max} without a pass: after that the open findings go to the user, so say what matters most first.`] : []),
    `- Time: aim to conclude within ${minutes(budget.softMs)} minutes${budget.roundMs > 0 ? `; the round is stopped at ${minutes(budget.roundMs)} minutes` : ""}. Sandbox commands share ${Math.round(budget.sandboxMs / 1000)} seconds across the round (one command: ${Math.round(budget.execTimeoutMs / 1000)} s by default, ${Math.round(budget.maxExecTimeoutMs / 1000)} s at most).`,
    ...(Number.isFinite(limit) ? [`- Size: each request of this pass holds at most about ${limit} tokens, your own thinking and every tool result included, and at most ${budget.steps ?? DEFAULT_BUDGET.steps} steps. When the next request would come within ${budget.reserveTokens ?? DEFAULT_BUDGET.reserveTokens} tokens of that, no tool runs any more and only your verdict fits: think briefly, check the parts that decide the verdict first.`] : []),
    `- Evidence: about ${budget.evidenceTokens} tokens of tool output in total. Read the part you need (a line range, a page, a time span) rather than the whole; once the budget is used only review_check still runs.`,
    "- What you could not check within the budget goes under not_reviewed by name. An unchecked part is never part of a looks_good.",
  ];
}

/**
 * The reasoning variant a round runs with: `model` ("provider/id#variant") with its variant lowered to at most
 * `cap`, choosing the heaviest variant the host's catalog lists for the model at or below the cap, or none when it
 * lists none. A variant outside VARIANT_ORDER (a toggle such as "thinking", or an unknown name) is left as it is.
 * Returns {model, capped: {from, to} | null}.
 */
export function capVariant(model, cap, { variants = null } = {}) {
  if (typeof model !== "string" || !model.includes("#") || !cap || !VARIANT_ORDER.includes(cap)) return { model, capped: null };
  const at = model.indexOf("#");
  const base = model.slice(0, at);
  const variant = model.slice(at + 1);
  const rank = VARIANT_ORDER.indexOf(variant);
  const limit = VARIANT_ORDER.indexOf(cap);
  if (rank === -1 || rank <= limit) return { model, capped: null };
  const listed = Array.isArray(variants) ? variants.map((entry) => (typeof entry === "string" ? entry : entry?.id)).filter((id) => typeof id === "string") : null;
  const choice = listed
    ? listed.filter((id) => VARIANT_ORDER.includes(id) && VARIANT_ORDER.indexOf(id) <= limit).sort((a, b) => VARIANT_ORDER.indexOf(b) - VARIANT_ORDER.indexOf(a))[0] ?? null
    : null;
  const next = choice ? `${base}#${choice}` : base;
  return { model: next, capped: { from: variant, to: choice ?? "default" } };
}
