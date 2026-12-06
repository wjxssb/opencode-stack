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
    // v2: what the claim is about, and what it rests on (receipt ids, refs, paths). Both optional; the kind is
    // inferred from the text when absent.
    kind: { type: "string", maxLength: 40, description: "test_pass | build_pass | lint_pass | typecheck_pass | behavior | file_delivered | media | acceptance | compatibility | performance | other" },
    evidence: { type: "array", items: { type: "string", maxLength: 400 }, maxItems: 12 },
  },
};
/** One test, build, lint or typecheck run as the worker reports it: a claim the host sets against its own record. */
const testObjectShape = {
  type: "object",
  properties: {
    command: { type: "string", maxLength: 2000 },
    exit: { type: "number" },
    passed: { type: "number" },
    failed: { type: "number" },
    skipped: { type: "number" },
    log: { type: "string", maxLength: 400 },
  },
};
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
    files: {
      type: "array",
      items: { type: "string", maxLength: REVIEW_LIMITS.transportItem },
      description:
        "Paths or media: refs of what this review should look at: images, PDFs and other documents, audio, video, a recording's folder or its record (the watch.json a sandbox_watch answer names as recording.record), a 3D model file. The Reviewer opens them itself and is told each one's kind, size and length from the file; they are not claims.",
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
        "Verify-me list of facts you believe hold that the reviewer should verify (optional; keep each claim atomic, at most " + REVIEW_LIMITS.atomicItem + " characters). " +
        "An entry is a string, or an object {text, kind, evidence}: kind says what the claim is about (test_pass, build_pass, lint_pass, typecheck_pass, behavior, file_delivered, media, acceptance, compatibility, performance) and evidence lists what it rests on. " +
        "State facts that could be wrong ('290 tests exit 0 with node --test'), not 'tests pass': a vague claim counts as failed.",
    },
    tests: {
      anyOf: [
        { type: "array", items: { anyOf: [{ type: "string", maxLength: 2000 }, testObjectShape] }, maxItems: REVIEW_LIMITS.listCount },
        // A whole list may arrive as its JSON text, like questions and claims.
        { type: "string", maxLength: REVIEW_LIMITS.listCount * 2400 },
      ],
      description:
        "The test, build, lint and typecheck commands you ran for this checkpoint, each as {command, exit, passed, failed, skipped} (or just the command). " +
        "The Reviewer gets them beside the host's own record of your shell calls: a run the record does not hold, or holds with other numbers, is flagged.",
    },
    changesSincePrevious: {
      type: "string",
      maxLength: REVIEW_LIMITS.changesSincePrevious,
      description:
        "Round 2+ optional detailed change context the host does not record durably: what you changed since the previous review round, what you deferred and why, and what specifically to re-verify. Host-recorded history (previous verdict, findings, candidate git HEAD) is delivered to the Reviewer automatically — do not restate it here.",
    },
    background: {
      type: "boolean",
      description:
        "Run the review in the background: the call returns once the Reviewer has started and its verdict arrives as a <review> message, at your next step or by resuming you after you end your turn. Only when you will not change files or git state in this workspace until the verdict arrives: any change makes the review stale.",
    },
    // Semantic supplement properties:
    task: { type: "string" },
    changes: { anyOf: [{ type: "string" }, { type: "array" }] },
    verification: { anyOf: [{ type: "string" }, { type: "array" }] },
    manual: { type: "boolean", description: "Ignored for initiator identity; manual review comes from trusted host context or a user review command." },
    agentInitiated: { type: "boolean" },
    directory: { type: "string", description: "Ignored for security (identity comes from host context)" },
  },
  // Open on purpose. Models sometimes split a list into numbered keys (claims1, questions0, …); the
  // normalizer folds those into the list. Advertising them as properties invited exactly that split
  // (a model passed `claims1: [...]` next to `claims`), and a closed object makes the host strip any
  // key it does not list before the plugin runs, which would silently drop the claim.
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
  tests: {
    type: "array",
    description: "The test, build, lint and typecheck commands you ran, each as {command, exit, passed, failed, skipped}",
    optional: true,
  },
};
