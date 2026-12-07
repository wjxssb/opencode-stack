/**
 * Canonical Review Tool Schema definition.
 * Shared between activation.js (host V2 adapter) and src/index.js (plugin core).
 */

export const REVIEW_TOOL_NAME = "review";

/**
 * Bounded transport + semantic limits for review tool inputs.
 *
 * The OpenCode host validates model tool args against `reviewInputSchema`
 * (this file) BEFORE the plugin's normalizer runs, so the schema carries
 * TRANSPORT ceilings only: generous enough that oversized requests reach
 * `normalizeReviewInput` and produce a deterministic, actionable error
 * instead of an opaque host JSON-schema rejection. The semantic ATOMIC
 * limits (one atomic claim/question per entry) are enforced by the
 * normalizer, never silently truncated.
 */
export const REVIEW_LIMITS = Object.freeze({
  focus: 4000,
  why: 2000,
  handoff: 16000,
  changesSincePrevious: 16000,
  /** Max entries per questions/claims list. */
  listCount: 16,
  /** Host-side transport ceiling for a single questions/claims entry. */
  transportItem: 4000,
  /** Semantic atomic limit per question/claim entry (normalizer). */
  atomicItem: 1000,
});

/** Host-transport bounds for object-form claim/question entries: only the
 * string fields the normalizer extracts are bounded here; all other
 * properties stay unconstrained (structured claim objects carry arbitrary
 * supplemental metadata) and are judged by the normalizer's atomic limit. */
const questionObjectShape = {
  type: "object",
  properties: {
    question: { type: "string", maxLength: REVIEW_LIMITS.transportItem },
    text: { type: "string", maxLength: REVIEW_LIMITS.transportItem },
    q: { type: "string", maxLength: REVIEW_LIMITS.transportItem },
  },
};
const claimObjectShape = {
  type: "object",
  properties: {
    claim: { type: "string", maxLength: REVIEW_LIMITS.transportItem },
    text: { type: "string", maxLength: REVIEW_LIMITS.transportItem },
    c: { type: "string", maxLength: REVIEW_LIMITS.transportItem },
  },
};
/** Model generation tolerance keys (questions0..7 / claims0..7): same
 * transport ceilings as array items so oversized payloads are rejected
 * deterministically at the transport layer instead of silently passing. */
const flattenedQuestionKey = { anyOf: [{ type: "string", maxLength: REVIEW_LIMITS.transportItem }, questionObjectShape] };
const flattenedClaimKey = { anyOf: [{ type: "string", maxLength: REVIEW_LIMITS.transportItem }, claimObjectShape] };

export const reviewInputSchema = {
  type: "object",
  properties: {
    focus: {
      type: "string",
      maxLength: REVIEW_LIMITS.focus,
      description: "Optional review focus or specific questions/invariants to audit",
    },
    handoff: {
      anyOf: [{ type: "string", maxLength: 16000 }, { type: "object" }],
      description:
        "Your concise handoff for the reviewer: current goal, changes made, tests run, uncertainties",
    },
    why: {
      type: "string",
      maxLength: 2000,
      description: "Why review is requested at this specific checkpoint (optional, can also be supplied in handoff)",
    },
    questions: {
      anyOf: [
        {
          type: "array",
          items: {
            anyOf: [
              // Transport ceiling only; the semantic atomic limit per
              // question (REVIEW_LIMITS.atomicItem) is enforced by the
              // plugin normalizer with an actionable error.
              { type: "string", maxLength: REVIEW_LIMITS.transportItem },
              questionObjectShape
            ]
          },
          maxItems: REVIEW_LIMITS.listCount,
        },
        // A whole list may arrive as its JSON text; the normalizer decodes it and
        // applies the atomic limit per entry, so the ceiling is a full list.
        { type: "string", maxLength: REVIEW_LIMITS.listCount * REVIEW_LIMITS.transportItem }
      ],
      description:
        "Questions or open trade-offs you want the reviewer's judgment on (optional; keep each question atomic, at most " + REVIEW_LIMITS.atomicItem + " characters)",
    },
    claims: {
      anyOf: [
        {
          type: "array",
          items: {
            anyOf: [
              // Transport ceiling only; the semantic atomic limit per
              // claim (REVIEW_LIMITS.atomicItem) is enforced by the
              // plugin normalizer with an actionable error.
              { type: "string", maxLength: REVIEW_LIMITS.transportItem },
              claimObjectShape
            ]
          },
          maxItems: REVIEW_LIMITS.listCount,
        },
        // A whole list may arrive as its JSON text; the normalizer decodes it and
        // applies the atomic limit per entry, so the ceiling is a full list.
        { type: "string", maxLength: REVIEW_LIMITS.listCount * REVIEW_LIMITS.transportItem }
      ],
      description:
        "Verify-me list of facts you believe hold that the reviewer should verify (optional; keep each claim atomic, at most " + REVIEW_LIMITS.atomicItem + " characters)",
    },
    changesSincePrevious: {
      type: "string",
      maxLength: REVIEW_LIMITS.changesSincePrevious,
      description:
        "Round 2+ optional detailed change context the host does not record durably: what you changed since the previous review round, what you deferred and why, and what specifically to re-verify. Host-recorded history (previous verdict, findings, candidate git HEAD) is delivered to the Reviewer automatically — do not restate it here.",
    },
    // Model generation tolerance properties (flattened array support):
    // bounded at the transport layer with the same ceilings as array items.
    questions0: flattenedQuestionKey,
    questions1: flattenedQuestionKey,
    questions2: flattenedQuestionKey,
    questions3: flattenedQuestionKey,
    questions4: flattenedQuestionKey,
    questions5: flattenedQuestionKey,
    questions6: flattenedQuestionKey,
    questions7: flattenedQuestionKey,
    claims0: flattenedClaimKey,
    claims1: flattenedClaimKey,
    claims2: flattenedClaimKey,
    claims3: flattenedClaimKey,
    claims4: flattenedClaimKey,
    claims5: flattenedClaimKey,
    claims6: flattenedClaimKey,
    claims7: flattenedClaimKey,
    // Semantic supplement properties:
    task: { type: "string" },
    changes: { anyOf: [{ type: "string" }, { type: "array" }] },
    verification: { anyOf: [{ type: "string" }, { type: "array" }] },
    manual: { type: "boolean", description: "Ignored for initiator identity; manual review comes from trusted host context or a user review command." },
    agentInitiated: { type: "boolean" },
    directory: { type: "string", description: "Ignored for security (identity comes from host context)" },
  },
  additionalProperties: false,
};

export const reviewArgsDef = {
  focus: {
    type: "string",
    description: "Optional review focus or specific questions",
    optional: true,
  },
  handoff: {
    type: "string",
    description: "Your own concise handoff for the reviewer: goal, changes, tests run, uncertainties",
    optional: true,
  },
  why: {
    type: "string",
    description: "Why review is requested at this specific checkpoint",
    optional: true,
  },
  questions: {
    type: "array",
    description: "Why you are asking: difficulties, confusions, open trade-offs",
    optional: true,
  },
  claims: {
    type: "array",
    description: "Verify-me list: facts you believe hold for the reviewer to verify",
    optional: true,
  },
};
