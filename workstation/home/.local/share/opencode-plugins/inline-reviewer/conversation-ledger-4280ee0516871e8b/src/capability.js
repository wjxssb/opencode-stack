// Reviewer v3: the reasoning strength a tier runs with, from what the model really offers.
//
// A variant is a per-model name: glm-5.3-flash lists low/high/max and no "medium", kimi-k3 lists only "max", some
// models list none. v2 lowered "#max" to the heaviest listed variant at or below "high", or to no variant at all
// (kimi-k3: its default; a model listing only low and max: low). v3 asks per tier and never sends a name the host's
// catalog does not list for that model:
//
//   - the model is the one already chosen (the review picker, or the selection order): it is never changed here;
//   - a variant the user wrote in the picker is a ceiling: no tier goes above it;
//   - the tier's target ("medium", "high", "highest") is met by the heaviest listed variant at or below it;
//   - "none" (thinking off) is taken only when the tier asks for it;
//   - when nothing listed fits, or the catalog could not be read, the request carries no variant (the model's own
//     default), and the decision says so. A user's variant at or below the target is kept as written in that case:
//     it is their choice, and the host checks it.
//
// The decision is recorded with the round ({target, ceiling, variant, listed, source, note}).

export const EFFORT_ORDER = Object.freeze(["none", "minimal", "low", "medium", "high", "xhigh", "max"]);
const rank = (id) => EFFORT_ORDER.indexOf(id);

export function splitRef(model) {
  if (typeof model !== "string" || !model) return { base: null, variant: null };
  const at = model.indexOf("#");
  return at === -1 ? { base: model, variant: null } : { base: model.slice(0, at), variant: model.slice(at + 1) || null };
}

/** The catalog entry of "provider/id", or null. */
export function catalogEntry(catalog, base) {
  if (!Array.isArray(catalog) || typeof base !== "string") return null;
  const slash = base.indexOf("/");
  if (slash <= 0) return null;
  const providerID = base.slice(0, slash), id = base.slice(slash + 1);
  return catalog.find((entry) => entry?.providerID === providerID && entry?.id === id) ?? null;
}

const listedOf = (entry) => (entry && Array.isArray(entry.variants)
  ? entry.variants.map((item) => (typeof item === "string" ? item : item?.id)).filter((id) => typeof id === "string" && id) : null);

/**
 * @param {object} input
 * @param {string} input.model "provider/id" or "provider/id#variant" as chosen
 * @param {string} input.target the tier's effort: a name of EFFORT_ORDER, or "highest"
 * @param {object[]|null} input.catalog the host's model list (null or empty: unknown)
 * @returns {{model: string, variant: string|null, target: string, ceiling: string|null, listed: string[]|null,
 *   source: "catalog"|"user-variant"|"unknown-capabilities", output: number|null, context: number|null, note?: string}}
 */
export function resolveReasoning({ model, target = "high", catalog = null } = {}) {
  const { base, variant: asked } = splitRef(model);
  const entry = Array.isArray(catalog) && catalog.length > 0 ? catalogEntry(catalog, base) : null;
  const listed = listedOf(entry);
  const limits = { output: Number.isFinite(entry?.limit?.output) ? entry.limit.output : null, context: Number.isFinite(entry?.limit?.context) ? entry.limit.context : null };
  const done = (variant, source, note) => ({ model: variant ? `${base}#${variant}` : base, variant: variant ?? null, target, ceiling: asked ?? null, listed, source, ...limits, ...(note ? { note } : {}) });
  if (!base) return { model: model ?? null, variant: null, target, ceiling: null, listed: null, source: "unknown-capabilities", output: null, context: null, note: "no model reference" };

  // A variant that is not a strength (a toggle such as "thinking", a provider's own name) is the user's to choose.
  if (asked && rank(asked) === -1) {
    if (listed && !listed.includes(asked)) return done(null, "catalog", `the picker's variant "${asked}" is not one the host lists for this model (${listed.join(", ") || "none"}): the model's default is used`);
    return done(asked, "user-variant", `the picker's variant "${asked}" is not a strength level: it is kept as chosen for every tier`);
  }
  const want = target === "highest" ? EFFORT_ORDER.length - 1 : rank(target) === -1 ? rank("high") : rank(target);
  const ceiling = asked ? rank(asked) : EFFORT_ORDER.length - 1;
  const most = Math.min(want, ceiling);

  if (!listed) {
    // Capabilities unknown: never invent a name. The user's own variant stands when the tier allows that much.
    if (asked && rank(asked) <= want) return done(asked, "unknown-capabilities", "the host's model catalog could not be read: the picker's variant is used as chosen");
    return done(null, "unknown-capabilities", `the host's model catalog could not be read: no variant is sent (the model's default), not "${EFFORT_ORDER[most]}"`);
  }
  const fits = listed.filter((id) => rank(id) !== -1 && rank(id) <= most && (id !== "none" || most === rank("none")))
    .sort((a, b) => rank(b) - rank(a));
  if (fits.length > 0) {
    const chosen = fits[0];
    const exact = chosen === EFFORT_ORDER[most] || target === "highest";
    return done(chosen, "catalog", exact ? undefined : `this model lists no "${EFFORT_ORDER[most]}" (${listed.join(", ")}): "${chosen}" is the heaviest it offers at or below it`);
  }
  return done(null, "catalog", listed.length === 0 ? "this model lists no variants: its default is used"
    : `this model lists nothing at or below "${EFFORT_ORDER[most]}" (${listed.join(", ")}): its default is used`);
}

/** One line for the result. */
export function reasoningLine(reasoning) {
  if (!reasoning) return null;
  const asked = reasoning.target === "highest" ? "the highest the model offers" : reasoning.target;
  return `reasoning: ${reasoning.variant ?? "model default"} (tier asks for ${asked}${reasoning.ceiling ? `, picker ceiling ${reasoning.ceiling}` : ""})${reasoning.note ? ` — ${reasoning.note}` : ""}`;
}
