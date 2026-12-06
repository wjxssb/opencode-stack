// The review loop: a round that asks for changes is not the end of the review.
//
// A changes_requested used to count as a conclusive review and cleared the obligation. A quarter of them were never
// reviewed again (24 of 92), and nothing stopped the opposite either: one session went through 18 rounds, another
// through six in a row over a day, with nobody asked. The loop is now explicit and bounded:
//
//   open      a round did not pass; the obligation stays until a later round passes or the user accepts
//   passed    a round returned looks_good on a fresh checkpoint
//   accepted  the user accepted the open findings as they are (their own message, on record)
//   max_iterations_reached
//             `max` rounds in a row did not pass and the user has not spoken since: the worker stops asking for
//             reviews and hands the open findings to the user. A new message from the user, or the user asking for
//             a review themselves, gives the loop a new budget.
//
// A round counts when it ran to a verdict and did not pass. A timeout, an error or a cancelled round is not an
// iteration (the interrupted-round rules bound those).

export const DEFAULT_MAX_ITERATIONS = 3;
export const MAX_ITERATIONS_LIMIT = 20;
export const LOOP_STATES = Object.freeze(["idle", "open", "passed", "accepted", "max_iterations_reached"]);

const isObject = (value) => value !== null && typeof value === "object" && !Array.isArray(value);

/** The plugin's `maxIterations` option: an integer from 1 to 20, default 3. */
export function maxIterationsOf(value) {
  return Number.isSafeInteger(value) && value >= 1 ? Math.min(value, MAX_ITERATIONS_LIMIT) : DEFAULT_MAX_ITERATIONS;
}

export function normalizeLoop(raw, { max } = {}) {
  const source = isObject(raw) ? raw : {};
  const limit = maxIterationsOf(max ?? source.max);
  return {
    schema: 1,
    max: limit,
    state: LOOP_STATES.includes(source.state) ? source.state : "idle",
    iteration: Number.isSafeInteger(source.iteration) && source.iteration >= 0 ? source.iteration : 0,
    since: isObject(source.since) ? { round: source.since.round ?? null, reviewID: source.since.reviewID ?? null } : null,
    // The delivered user input the count belongs to: when it changes, the user has spoken and the count starts over.
    inputDigest: typeof source.inputDigest === "string" ? source.inputDigest : null,
    acceptance: isObject(source.acceptance) ? { by: "user", messageID: source.acceptance.messageID ?? null, at: source.acceptance.at ?? null,
      findings: Array.isArray(source.acceptance.findings) ? source.acceptance.findings.filter((id) => typeof id === "string") : [] } : null,
    updatedAt: typeof source.updatedAt === "string" ? source.updatedAt : null,
  };
}

/**
 * May another round run? At the cap, a round the agent asks for by itself is refused without running: the answer
 * tells it to hand the findings over. The user's own review command always runs, and so does a round after the user
 * has said something new.
 */
export function admitRound(loop, { inputDigest = null, userInitiated = false, max } = {}) {
  const current = normalizeLoop(loop, { max });
  if (current.state !== "max_iterations_reached") return { admit: true, loop: current };
  const userSpoke = typeof inputDigest === "string" && typeof current.inputDigest === "string" && inputDigest !== current.inputDigest;
  if (userInitiated || userSpoke) {
    return { admit: true, reopened: userInitiated ? "the user asked for this review" : "the user has sent a message since the limit was reached",
      loop: { ...current, state: "open", iteration: 0, inputDigest: inputDigest ?? current.inputDigest } };
  }
  return { admit: false, loop: current,
    reason: `the review limit is reached: ${current.iteration} round${current.iteration === 1 ? "" : "s"} in a row did not pass (max_iterations ${current.max}). No further round runs until the user answers.` };
}

/**
 * The loop after a completed round.
 *
 * @param {object} loop
 * @param {object} round {passed: boolean, round, reviewID, inputDigest}
 */
export function settleLoop(loop, { passed, round = null, reviewID = null, inputDigest = null, max, now = new Date().toISOString() } = {}) {
  const current = normalizeLoop(loop, { max });
  if (passed) return { ...current, state: "passed", iteration: 0, since: null, inputDigest: inputDigest ?? current.inputDigest, acceptance: null, updatedAt: now };
  // The user said something new since the last counted round: this is the first round of a new budget.
  const userSpoke = typeof inputDigest === "string" && typeof current.inputDigest === "string" && inputDigest !== current.inputDigest;
  const counted = current.state === "open" && !userSpoke ? current.iteration : 0;
  const iteration = counted + 1;
  return {
    ...current,
    state: iteration >= current.max ? "max_iterations_reached" : "open",
    iteration,
    since: counted > 0 && current.since ? current.since : { round, reviewID },
    inputDigest: inputDigest ?? current.inputDigest,
    acceptance: null,
    updatedAt: now,
  };
}

export function acceptLoop(loop, { messageID = null, findings = [], at = new Date().toISOString(), max } = {}) {
  const current = normalizeLoop(loop, { max });
  return { ...current, state: "accepted", iteration: 0, since: null, acceptance: { by: "user", messageID, at, findings }, updatedAt: at };
}

// ---- The user's acceptance, in the user's own words -----------------------------------------------------------
//
// A false acceptance closes an open review on the user's word; a missed one only leaves it open until the user says
// it plainly. So a message is an acceptance only when it plainly is one, and it accepts only the findings it names.

const IDS = /\bF(\d{1,4})\b/gi;
const idsIn = (text) => [...new Set([...text.matchAll(IDS)].map((match) => `F${Number(match[1])}`))];

// A list of ids: "F2 F3", "f1, f03 and F1", "F2和F10". Each separator matches one way only, so a long run of ids
// cannot make the pattern backtrack without end.
const ID_LIST = String.raw`\bF\d{1,4}\b(?:\s*(?:[,，、/&+]\s*)?(?:(?:and|和|与|以?及|跟)\s*)?\bF\d{1,4}\b)*`;
// The message has to open with the acceptance and name what is accepted: a passing "ok" is not an acceptance of
// open blockers, and a long message that mentions accepting something somewhere is not one either. What it names is
// findings by id, or the open findings as a whole ("the review findings", "all of them", "it", "评审发现", "全部"). A
// narrower set ("the minor findings", "the first two") is not one the plugin can name, so naming one accepts nothing.
const SOME_EN = String.raw`(?:(?:the|only|both)\s+)?(?:(?:findings?|blockers?|issues?)\s+)?${ID_LIST}(?:\s+(?:findings?|blockers?|issues?))?(?:\s+only)?`;
const MOD_EN = String.raw`(?:open|remaining|outstanding|current|pending|unresolved|listed|last|latest|whole|review|reviewer['’]?s|review['’]s)\s+`;
const ALL_EN = String.raw`(?:(?:all|each|every\s+one)\s+of\s+|all\s+)?(?:(?:the|these|those|this|its|your|our|their)\s+)?(?:${MOD_EN})*` +
  String.raw`(?:findings|blockers|issues|concerns|comments|problems|results|conclusions|review|result|verdict|conclusion|outcome)` +
  String.raw`|(?:every|each)\s+(?:${MOD_EN})*(?:finding|blocker|issue)|all\s+(?:of\s+)?(?:them|these|those|it)|them\s+all|all|everything|them|it`;
const FROM_EN = String.raw`(?:\s+(?:above|so\s+far))?(?:\s+(?:raised|found|reported|listed))?(?:\s+(?:of|from|in|by)\s+(?:the|this|that)\s+(?:(?:last|latest|current)\s+)?(?:review|round|reviewer))?`;
const AS_IS_EN = String.raw`as[\s-]+(?:is|they\s+are|it\s+is|they\s+stand|it\s+stands)`;
const SOME_ZH = String.raw`${ID_LIST}(?:\s*号?(?:发现|问题|阻断项?))?`;
const ALL_ZH = String.raw`(?:全部|所有|一切|这些|那些|这个|这|该|此|本次|这次|本轮|这轮|上述|以上|当前|目前|剩余|剩下|评审|审查|审核|的|\s)*` +
  String.raw`(?:发现|问题|结论|结果|意见|阻断项?|评审|审查)|全部|所有|一切|它们?`;
// The accept clause ends at a break (punctuation, the line's end, "and", "then", "so"), and never inside a list of
// ids: "accept F1, F2 stays open" is not cut short to "accept F1".
const SPLIT = String.raw`[\s,，、/&+;；.。:：!！]*(?:(?:and|then|so|also|plus)\s+|和|与|以?及|跟)?F\d`;
const SPLIT_AHEAD = new RegExp(`^${SPLIT}`, "i");
const ACCEPT_EN = new RegExp(String.raw`^(?:/review\s+)?(?:(?:i|we)\s+)?(?:accept|waive)\s+` +
  String.raw`(?:${AS_IS_EN}|(?:${SOME_EN}|(?:${ALL_EN})(?:(?:\s*[:：]\s*|\s+)${ID_LIST})?)${FROM_EN}(?:\s+${AS_IS_EN})?)` +
  String.raw`(?:\s+(?:for\s+now|anyway|please|now|too|thanks|thank\s+you))?(?=\s*(?:[,.;:!]|$)|\s+(?:and|then|so)\b)(?!${SPLIT})`, "i");
const ACCEPT_ZH = new RegExp(String.raw`^(?:/review\s+)?(?:我们?\s*)?(?:接受|认可|豁免)\s*(?:${SOME_ZH}|(?:${ALL_ZH})(?:\s*(?:[:：]\s*)?${ID_LIST})?)` +
  String.raw`(?:\s*(?:吧|了|啦|即可|就好|就行|就可以|好了))*(?=\s*(?:[，,。.；;：:！!]|$))(?!${SPLIT})`, "i");
// The bare command accepts what is open.
const BARE = /^\/review\s+(?:accept|waive)\s*$/i;
// Words that refuse, retract, narrow or condition the acceptance, and a question: one anywhere in the message and it
// accepts nothing ("accept none of the findings", "accept all except F2", "接受不了", "accept them?").
const REFUSAL = [
  /\b(?:no|not|none|nothing|nobody|neither|nor|never|nevermind|nope|nah|cannot|without|refus\w*|reject\w*|declin\w*|deny|denie[sd]|disagree\w*|disput\w*)\b/i,
  /\b(?:revok\w*|retract\w*|withdr[ae]w\w*|cancel\w*|undo|wait\w*|hold|kidding|joking|scratch)\b|n['’]t\b|\b(?:dont|doesnt|didnt|cant|wont|isnt|arent|wasnt|werent|wouldnt|shouldnt|couldnt|havent|hasnt|hadnt|mustnt|neednt)\b|[?？]/i,
  /\b(?:except\w*|exclud\w*|besides|apart|aside|other\s+than|rather|instead|but|however|though|although|unless|if|until|till|provided|assuming|whether|maybe|perhaps|probably|possibly|might|later)\b/i,
  /不|没|无|别|勿|莫|拒|否|难以|除|但|可是|然而|只是|却|如果|假如|要是|若|万一|等|撤|取消|算了|玩笑|吗|呢|么|再说|也许|可能|或许|大概|稍后|以后|之后|回头/,
];
// Words that ask for more work. After an acceptance of everything they contradict it; after named findings they have
// to name the findings they are about ("accept F1, fix F2"), or "fix it" may mean the ones just accepted.
const MORE_WORK = [
  /\b(?:fix\w*|repair\w*|rework\w*|redo\w*|address\w*|resolv\w*|chang\w*|keep\w*|kept|stay\w*|remain\w*|leav\w*|left|reopen\w*|continu\w*|still|must|should|need\w*)\b/i,
  /修|改|还|仍|继续|保留|留|必须|需要|应该|应当|要|处理/,
];
// The user's review command renders through a template that ends with their own words.
const TEMPLATE = /user scope or concerns:([\s\S]*)/i;

/**
 * Whether a user message accepts the open findings, and which: {ids: "all" | ["F1", …]} or null. The caller makes
 * sure the message is the user's own (never a peer's, a synthetic one or a tool's). Ids count only from the accept
 * clause: "accept F1, fix F2" accepts F1, and "accept all except F2" accepts nothing.
 */
export function acceptanceIn(message) {
  if (typeof message !== "string") return null;
  const said = message.trim();
  if (said.length === 0) return null;
  // The rendered command reads as the user typed it: "/review" and their own words, held to the same length.
  const rendered = TEMPLATE.exec(said);
  const text = rendered ? `/review ${rendered[1].trim()}` : said;
  if (text.length > 240) return null;
  if (BARE.test(text)) return { ids: "all" };
  if (REFUSAL.some((pattern) => pattern.test(text))) return null;
  // The acceptance itself is said on the first line. What follows may go on to other lines, but it may not carry on
  // the clause's list of ids, name one of them again, or narrow "all".
  const line = text.split("\n", 1)[0];
  const clause = ACCEPT_EN.exec(line) ?? ACCEPT_ZH.exec(line);
  if (!clause) return null;
  const ids = idsIn(clause[0]);
  const rest = text.slice(clause[0].length);
  if (SPLIT_AHEAD.test(rest)) return null;
  const others = idsIn(rest);
  const moreWork = MORE_WORK.some((pattern) => pattern.test(rest));
  if (ids.length === 0) return others.length > 0 || moreWork ? null : { ids: "all" };
  if (others.some((id) => ids.includes(id)) || (moreWork && others.length === 0)) return null;
  return { ids };
}

// ---- What the worker is told ------------------------------------------------------------------------------------

export const HOW_TO_CLOSE = "A later review round that returns looks_good closes it. The user closes it by accepting the open findings in their own message (for example \"accept the review findings\" or \"接受评审发现\", optionally naming ids such as F2). " +
  "A statement that replaces a refuted claim is a new, unverified claim until a round has checked it.";

export const HAND_OVER = "Stop requesting reviews for this work: no further round will run until the user answers. Tell the user, in your reply, " +
  "that the review did not pass after the allowed rounds, list every open finding with its id, severity and place as given here, say what you changed for each and what remains, " +
  "and ask whether to keep fixing, to accept the findings as they are, or to drop the work. Do not report the task as reviewed, passed or complete.";

/** The loop as one line of the review result. */
export function loopLine(loop) {
  const current = normalizeLoop(loop);
  if (current.state === "passed") return "review loop: passed";
  if (current.state === "accepted") return `review loop: closed by the user's acceptance${current.acceptance?.findings?.length ? ` of ${current.acceptance.findings.join(", ")}` : ""}`;
  if (current.state === "max_iterations_reached") return `review loop: max_iterations_reached (${current.iteration} of ${current.max} rounds did not pass)`;
  if (current.state === "open") return `review loop: open, round ${current.iteration} of ${current.max} without a pass`;
  return "review loop: no open review";
}
