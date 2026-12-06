// Who reviews: independence as policy.
//
// Without a model chosen in the review picker, a round used to run on the worker's own model: 104 of 381 recorded
// rounds did, and a model judging its own text is the judge most likely to pass it. The order is now:
//
//   1. the model the user chose in the review picker (controls.json), as before;
//   2. the first model of the plugin's `independence.prefer` list that the host offers and whose family is not the
//      worker's;
//   3. a model the host's catalog offers from another family;
//   4. the plugin's configured `reviewerModel`, when its family differs from the worker's (with no worker model
//      known it is simply the fallback it always was);
//   5. only then the worker's own model, recorded and shown as "context" independence, never silently.
//
// `independence.require` is the least a round may run with, and every step keeps to it: a model below it is passed
// over, and a round that nothing meets it for is refused instead of run.
//
// A model's family is what the host's catalog declares, or else its model id: the same table as Core's review.ts
// (familyOf), so both reviewers answer the question the same way. An unknown family is never "another family": for a
// worker of unknown family steps 2-4 give another model at most, and with no worker model known what a round is
// independent of cannot be stated. Their sources then drop "-cross-family" ("preferred", "auto", "configured"), and
// their notes say what is unknown.

export const INDEPENDENCE_LEVELS = Object.freeze(["family", "model", "context"]);

const FAMILIES = [
  ["qwen", /qwen|qwq/i],
  ["glm", /glm|zhipu|chatglm/i],
  ["claude", /claude|anthropic/i],
  ["gpt", /\bgpt|openai|\bo[134](?:-|$)/i],
  ["gemini", /gemini|gemma/i],
  ["llama", /llama/i],
  ["mistral", /mistral|mixtral|pixtral/i],
  ["deepseek", /deepseek/i],
  ["kimi", /kimi|moonshot/i],
  ["minimax", /minimax/i],
  ["flux", /flux/i],
];

// The part of a "provider/model" reference that names the model. The provider is where a model is served, not what it
// is: ollama and llamacpp are runtimes, and /llama/ read in their names made ollama/mistral-small-3 a llama. A relay
// keeps the maker in the id (openrouter/anthropic/claude-sonnet-5). Core's review.ts still reads the whole reference
// and has to read the id alone too, or the two reviewers answer differently for a model a runtime serves.
const idOf = (model) => (typeof model === "string" ? model.slice(model.indexOf("/") + 1) : model);

/** A model's family, from what it says it is or else its model id, never its provider. Unknown is never another family. */
export function familyOf(model, declared) {
  const named = [declared, idOf(model)].find((value) => typeof value === "string" && value && FAMILIES.some(([, pattern]) => pattern.test(value)));
  return named ? FAMILIES.find(([, pattern]) => pattern.test(named))[0] : "unknown";
}

const bare = (model) => (typeof model === "string" ? model.split("#")[0] : null);

/** How independent a reviewer is of the worker it reviews: another family, another model, or only another context. */
export function independenceOf(reviewer, worker = {}) {
  const theirs = familyOf(reviewer?.model, reviewer?.family);
  const ours = familyOf(worker?.model, worker?.family);
  const sameModel = Boolean(worker?.model) && bare(reviewer?.model) === bare(worker.model);
  const level = theirs !== "unknown" && ours !== "unknown" && theirs !== ours ? "family" : worker?.model && !sameModel ? "model" : "context";
  return {
    level,
    reviewer: { model: reviewer?.model ?? null, family: theirs },
    worker: { model: worker?.model ?? null, family: ours },
    same_family: theirs !== "unknown" && theirs === ours,
    same_model: sameModel,
  };
}

const refOf = (entry) => (entry && typeof entry.providerID === "string" && typeof entry.id === "string" ? `${entry.providerID}/${entry.id}` : null);
const takes = (entry, kind) => Array.isArray(entry?.capabilities?.input) && entry.capabilities.input.some((input) => String(input).startsWith(kind));
// A provider that serves from this host's own GPUs holds them for the main model: it is no reviewer unless the
// operator names it in `prefer`.
const LOCAL_PROVIDER = /(^|[-_.])(local|ollama|llamacpp|llama-cpp|lmstudio|vllm|localhost)([-_.]|$)/i;

function usable(entry) {
  if (!refOf(entry)) return false;
  if (entry.status !== undefined && entry.status !== "active") return false;
  const output = entry.capabilities?.output;
  if (Array.isArray(output) && !output.some((kind) => String(kind).startsWith("text"))) return false;
  const input = entry.capabilities?.input;
  if (Array.isArray(input) && !input.some((kind) => String(kind).startsWith("text"))) return false;
  if (entry.capabilities?.toolcall === false || entry.capabilities?.tools === false) return false;
  return true;
}

/**
 * Normalize the plugin's `independence` option (trusted configuration): {require?, prefer?, exclude?, auto?}.
 * Anything malformed falls back to the default, which never refuses a review.
 */
export function normalizeIndependencePolicy(raw) {
  const source = raw !== null && typeof raw === "object" && !Array.isArray(raw) ? raw : {};
  const refs = (value) => (Array.isArray(value) ? value.filter((item) => typeof item === "string" && /^[^/\s#]+\/[^\s#]+(?:#[^\s#]+)?$/.test(item)) : []);
  return {
    // The least a round may run with: "context" lets the last resort (the worker's own model) through, labelled.
    require: INDEPENDENCE_LEVELS.includes(source.require) ? source.require : "context",
    prefer: refs(source.prefer),
    exclude: Array.isArray(source.exclude) ? source.exclude.filter((item) => typeof item === "string" && item) : [],
    auto: source.auto !== false,
  };
}

// What keeps a round from another family when it is the worker's side that is unknown: said of the worker, never of
// the review model, whose family a note calls unknown only when it is.
const unknownWorker = (independence) => (independence.worker.model
  ? `the worker's model is of an unknown family: independence is ${independence.level}`
  : "the invoking session's model is unknown, so this round's independence from it cannot be stated");

// A required level that no review model can reach for this worker: another family when its family is unknown, and any
// level that can be stated when its model is. A refusal for that says so, rather than send the user to another model.
const outOfReach = (independence, required) => (!independence.worker.model && required !== "context"
  ? "the invoking session's model is unknown, so no review model's independence from it can be stated"
  : independence.worker.family === "unknown" && required === "family"
    ? "the worker's model is of an unknown family, so no review model can be shown to be of another family" : null);

/**
 * Choose the reviewer's model for one round.
 *
 * @param {object} input
 * @param {string | null} input.explicit the review picker's model, when the user chose one
 * @param {{model: string, family?: string} | null} input.worker the invoking session's model
 * @param {object[] | null} input.catalog the host's model list, or null when it could not be read
 * @param {string | undefined} input.configured the plugin's `reviewerModel`
 * @param {object} input.policy normalizeIndependencePolicy()
 * @param {boolean} [input.needsImages] this round's evidence includes pictures
 * @returns {{model: string | null, source: string, independence: object | null, note?: string, refused?: string}}
 */
export function chooseReviewerModel({ explicit = null, worker = null, catalog = null, configured, policy, needsImages = false } = {}) {
  const rules = policy ?? normalizeIndependencePolicy();
  const entries = Array.isArray(catalog) ? catalog.filter(usable) : [];
  const declared = (model) => entries.find((entry) => refOf(entry) === bare(model))?.family;
  const workerRef = worker?.model ? { model: worker.model, family: worker.family ?? declared(worker.model) } : {};
  const judge = (model) => independenceOf({ model, family: declared(model) }, workerRef);
  const meets = (level) => INDEPENDENCE_LEVELS.indexOf(level) <= INDEPENDENCE_LEVELS.indexOf(rules.require);
  const done = (model, source, note) => ({ model, source, independence: { ...judge(model), selection: source }, ...(note ? { note } : {}) });

  // 1. The user's own choice stands, whatever its family: it is recorded and shown for what it is.
  if (typeof explicit === "string" && explicit) {
    const independence = judge(explicit);
    if (!meets(independence.level)) {
      const reach = outOfReach(independence, rules.require);
      return { model: null, source: "unavailable", independence: { ...independence, selection: "explicit-review-selection" },
        refused: `the review model chosen in the picker (${explicit}) gives ${independence.level} independence from the worker (${worker?.model ?? "unknown model"}); this plugin is configured to require ${rules.require}${reach ? `, and ${reach}.` : ". Choose a review model from another family."}` };
    }
    // The note says what keeps it from another family, of the side that does: the review model's family is called
    // unknown only when it is, and only against a worker model that is known.
    const is = independence.same_model ? "is the worker's own model" : independence.same_family ? "is from the worker's model family"
      : independence.worker.model && independence.reviewer.family === "unknown" ? "is of an unknown family" : null;
    return done(explicit, "explicit-review-selection", independence.level === "family" ? undefined
      : `the review model was chosen in the picker and ${is ? `${is}: independence is ${independence.level}` : unknownWorker(independence)}`);
  }

  const workerFamily = judge(worker?.model ?? "").worker.family;
  const other = (model) => {
    const family = familyOf(model, declared(model));
    return family !== "unknown" && (workerFamily === "unknown" ? bare(model) !== bare(worker?.model) : family !== workerFamily);
  };
  const excluded = (model) => rules.exclude.some((item) => bare(model) === item || bare(model).startsWith(`${item}/`));
  // Steps 2-4 take another model than the worker's, of a known family: another family only where the worker's family
  // is known too. A step takes it only where that meets the required level, and calls it cross-family only where it
  // is family; otherwise its note says what is unknown. The first model passed over for the level is what a refusal
  // names: it is what the order would have run.
  let passed = null;
  const take = (model, how, lead, familyNote) => {
    const independence = judge(model);
    if (!meets(independence.level)) {
      passed ??= { model, how };
      return null;
    }
    return independence.level === "family" ? done(model, `${how}-cross-family`, familyNote) : done(model, how, `${lead}, and ${unknownWorker(independence)}`);
  };

  // 2. The operator's order of preference.
  for (const model of rules.prefer) {
    if (!other(model) || excluded(model)) continue;
    if (Array.isArray(catalog) && !entries.some((entry) => refOf(entry) === bare(model))) continue;
    const chosen = take(model, "preferred", "the review model comes from independence.prefer");
    if (chosen) return chosen;
  }

  // 3. Another family from the host's catalog: one that sees pictures when the round has them, then the roomiest.
  if (rules.auto && entries.length > 0) {
    const candidates = entries
      .filter((entry) => other(refOf(entry)) && !excluded(refOf(entry)) && !LOCAL_PROVIDER.test(entry.providerID))
      .sort((a, b) => (needsImages ? Number(takes(b, "image")) - Number(takes(a, "image")) : 0)
        || (b.limit?.context ?? 0) - (a.limit?.context ?? 0) || refOf(a).localeCompare(refOf(b)));
    const chosen = candidates.length > 0 ? take(refOf(candidates[0]), "auto",
      "no review model is chosen in the picker: the host's catalog gave a model (set independence.prefer to choose which)",
      "no review model is chosen in the picker: the host's catalog gave a model from another family than the worker's (set independence.prefer to choose which)") : null;
    if (chosen) return chosen;
  }

  // 4. The configured fallback, when it is not the worker's family. With no worker model known there is nothing to
  // be independent of: the configured model is the plain fallback it always was (step 5).
  if (worker?.model && typeof configured === "string" && configured && other(configured)) {
    const chosen = take(configured, "configured", "the review model is the configured reviewerModel");
    if (chosen) return chosen;
  }

  // 5. Nothing else fits. The worker's own model is the last resort, and it is said. Where a step passed a model over
  // for the required level, the last resort is below it too: the round is refused, naming that model.
  const last = worker?.model ?? (typeof configured === "string" && configured ? configured : null);
  const would = passed ?? (last ? { model: last, how: worker?.model ? "inherited-parent" : "fallback" } : null);
  if (!would) return { model: null, source: "unavailable", independence: null, refused: "No reviewer model is available. Select a Review model, choose an invoking session model, or configure reviewerModel." };
  const independence = judge(would.model);
  const why = Array.isArray(catalog) ? "the host offers no usable model from another family" : "the host's model catalog could not be read";
  if (!meets(independence.level)) {
    const reach = outOfReach(independence, rules.require);
    return { model: null, source: "unavailable", independence: { ...independence, selection: would.how },
      refused: reach ? `${reach}, and this plugin is configured to require ${rules.require} independence: no review ran.`
        : `${why}, and this plugin is configured to require ${rules.require} independence: no review ran. Choose a review model in the picker.` };
  }
  // No worker model known: the configured model runs, and what it is independent of cannot be said.
  if (!worker?.model) return done(last, "fallback", unknownWorker(independence));
  return done(last, "inherited-parent",
    `${why}: this round ran on ${independence.same_model ? "the worker's own model" : "a model of the worker's family"}, so its independence is ${independence.level} only. Choose a review model in the picker for an independent one.`);
}

/** One line for the result the worker and the user read. */
export function independenceLine(independence) {
  if (!independence) return null;
  const reviewer = `${independence.reviewer.model ?? "unknown"} (${independence.reviewer.family})`;
  const worker = `${independence.worker.model ?? "unknown"} (${independence.worker.family})`;
  // Context is also the level of a round whose worker model nobody knows: that reviewer is not the worker's own model.
  const how = { family: "another model family", model: "another model of the same or an unknown family",
    context: independence.worker.model ? "the worker's own model in a fresh context" : "the worker's model is unknown, so independence from it cannot be stated" }[independence.level] ?? independence.level;
  return `independence: ${independence.level} — reviewer ${reviewer}, worker ${worker}: ${how}${independence.context ? `; context ${independence.context}` : ""}`;
}
