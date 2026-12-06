import { REVIEW_SCRATCH_TOOLS } from './review-scratch.js';
import { REVIEWER_OBSERVATION_TOOLS, REVIEWER_PERCEPTION_TOOLS, REVIEWER_SUPERTASK_TOOLS } from './permissions.js';
import { REVIEW_CONTEXT_SEARCH_TOOL, REVIEW_CONTEXT_EXPAND_TOOL } from './review-context-tools.js';

/**
 * Discovery follows the host-bound role; execution still checks the identity independently.
 *
 * A reviewer session is sent the tools its policy lets it call and no others (`policy`: permissions.js
 * createReviewerToolPolicy). A tool that would be refused anyway is a wasted step when the model tries it, and
 * the definitions of every tool the worker has were most of a reviewer request's fixed size. Returns the names
 * taken out, for the caller's log.
 */
/**
 * v3.1: the tools a narrower retry keeps: reading the workspace and the worker's record, the reviewer's own checks.
 * On the live host the policy's full set was about 39K tokens of every reviewer request (2026-11-12), a fifth of its
 * 200K window before the review read anything.
 */
export const LEAN_REVIEW_TOOL = /^(?:read|grep|glob|list|ls|bash|shell|checkpoint|review_context_search|review_context_expand|review_check|review_scratch_[a-z_]+|trace_find|trace_receipt)$/;

// v3.1: what a review of code needs by default ("core"): the policy's tools without the ones for eyes (pictures,
// documents, 3D, web pages, sandbox and desktop screens), the SuperTask bridge and Code Mode's `execute` (a gateway
// whose definition describes every MCP tool). A round with media evidence gets the eyes back ("perception").
const EYES = new Set([...REVIEWER_PERCEPTION_TOOLS, ...REVIEWER_OBSERVATION_TOOLS]);
const NOT_CORE = new Set([...REVIEWER_SUPERTASK_TOOLS, 'execute']);
function inProfile(name, profile) {
  if (profile === 'lean') return LEAN_REVIEW_TOOL.test(name);
  if (profile === 'core') return !EYES.has(name) && !NOT_CORE.has(name);
  if (profile === 'perception') return !NOT_CORE.has(name);
  return true;
}

/** How much a request's tool definitions weigh: count, bytes, and the heaviest by name. */
export function toolDefinitionWeight(tools) {
  if (!tools || typeof tools !== 'object') return { count: 0, bytes: 0, largest: [] };
  const sizes = Object.entries(tools).map(([name, def]) => {
    let bytes = 0;
    // Core's context hook hands each tool as {description, input: JsonSchema} (plugin/src/promise/session.ts).
    try { bytes = Buffer.byteLength(JSON.stringify({ name, description: def?.description ?? null, parameters: def?.input ?? def?.parameters ?? def?.inputSchema ?? def?.schema ?? null })); } catch { bytes = 0; }
    return [name, bytes];
  }).sort((a, b) => b[1] - a[1]);
  return { count: sizes.length, bytes: sizes.reduce((total, [, bytes]) => total + bytes, 0), largest: sizes.slice(0, 16) };
}

export function scopeReviewTools(tools, reviewer, policy = null, { lean = false, profile = null } = {}) {
  const chosen = profile ?? (lean ? 'lean' : 'full');
  if (!tools) return [];
  if (!reviewer) {
    for (const name of [...REVIEW_SCRATCH_TOOLS, REVIEW_CONTEXT_SEARCH_TOOL, REVIEW_CONTEXT_EXPAND_TOOL]) delete tools[name];
    return [];
  }
  delete tools.review;
  if (!policy || typeof policy.allows !== 'function') return [];
  const removed = [];
  for (const name of Object.keys(tools)) {
    if (policy.allows(name) && inProfile(name, chosen)) continue;
    delete tools[name];
    removed.push(name);
  }
  return removed;
}
