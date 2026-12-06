// Structured verdict protocol for reviewer display evaluations.
//
// The reviewer model emits structured feedback with a verdict, reason, and optional feedback.
// Parsing is deterministic and bounded: robustly extracting balanced JSON objects,
// handling strings, escaped characters, markdown fences, thought blocks, and Chinese markers.
// If multiple conflicting verdict objects are found, the parser fails closed.

export const VERDICT_MARKER = "REVIEW_VERDICT:";

/** The canonical verdicts the reviewer model may emit (display evaluations). */
export const VERDICT_VALUES = Object.freeze([
  "looks_good",
  "changes_requested",
  "needs_context",
]);

export const ACCEPTED_VERDICTS = new Set([...VERDICT_VALUES, "pass"]);

/**
 * Scan string for all balanced top-level JSON objects.
 * Accurately tracks string state, escaped quotes, escaped backslashes,
 * and braces inside strings.
 */
function extractBalancedJsonObjects(text) {
  const objects = [];
  let depth = 0;
  let inString = false;
  let escaped = false;
  let start = -1;

  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (escaped) {
      escaped = false;
      continue;
    }
    if (inString) {
      if (ch === "\\") {
        escaped = true;
      } else if (ch === '"') {
        inString = false;
      }
    } else {
      if (ch === '"') {
        inString = true;
      } else if (ch === "{") {
        if (depth === 0) {
          start = i;
        }
        depth++;
      } else if (ch === "}") {
        if (depth > 0) {
          depth--;
          if (depth === 0 && start !== -1) {
            objects.push({ text: text.slice(start, i + 1), start, end: i + 1 });
            start = -1;
          }
        }
      }
    }
  }
  return objects;
}

/**
 * Validate that an object adheres to the strict verdict schema.
 */
function validateVerdictSchema(parsed) {
  if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
    return { ok: false, reason: "verdict JSON must be a plain object" };
  }
  const { verdict, reason, feedback, ...extra } = parsed;
  if (typeof verdict !== "string" || !ACCEPTED_VERDICTS.has(verdict)) {
    const vocabulary = [...VERDICT_VALUES, "pass"].map((v) => JSON.stringify(v)).join(" | ");
    return { ok: false, reason: `verdict must be exactly ${vocabulary} (got ${JSON.stringify(verdict)})` };
  }
  if (typeof reason !== "string" || reason.trim().length === 0) {
    return { ok: false, reason: 'verdict JSON requires a non-empty string "reason"' };
  }
  if (feedback !== undefined && typeof feedback !== "string") {
    return { ok: false, reason: '"feedback" must be a string when present' };
  }
  if (Object.keys(extra).length > 0) {
    return { ok: false, reason: `verdict JSON has unknown keys: ${Object.keys(extra).join(", ")}` };
  }
  return {
    ok: true,
    verdict,
    reason: reason.trim(),
    ...(feedback !== undefined ? { feedback: feedback.trim() } : {}),
  };
}

// Remove reasoning, including nested or unfinished blocks, without touching tags
// inside JSON strings. Never fall back to excluded reasoning as a final answer.
function stripReasoning(text) {
  const stack = [];
  let output = '', jsonDepth = 0, quoted = false, escaped = false;
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (!quoted || stack.length) {
      const tag = ch === '<' && text.slice(i).match(/^<(\/?)(thought|think|reasoning)\b[^>]*>/i);
      if (tag) {
        if (!tag[1]) stack.push(tag[2].toLowerCase());
        else if (stack.at(-1) === tag[2].toLowerCase()) stack.pop();
        i += tag[0].length - 1;
        continue;
      }
    }
    if (stack.length) continue;
    output += ch;
    if (quoted) {
      if (escaped) escaped = false;
      else if (ch === "\\") escaped = true;
      else if (ch === '"') quoted = false;
    } else if (ch === '{' || ch === '[') jsonDepth++;
    else if (ch === '}' || ch === ']') jsonDepth = Math.max(0, jsonDepth - 1);
    else if (ch === '"' && jsonDepth > 0) quoted = true;
  }
  return output;
}

/**
 * Parse a reviewer response into a structured verdict.
 *
 * @param {unknown} text raw reviewer response
 * @returns {{ok: true, verdict: "looks_good"|"changes_requested"|"needs_context"|"pass",
 *           reason: string, feedback?: string}
 *          | {ok: false, reason: string}}
 */
export function parseVerdict(text) {
  if (typeof text !== "string" || text.trim().length === 0) {
    return { ok: false, reason: "reviewer response is empty or not a string" };
  }

  // 1. Strip reasoning blocks (<thought>...</thought>, <think>...</think>, <reasoning>...</reasoning>)
  let clean = stripReasoning(text);

  // 2. Strip markdown code fences (```json ... ```)
  clean = clean.replace(/^\s*```[a-zA-Z0-9_-]*\s*$/gm, "");

  // 3. Scan for balanced top-level JSON objects
  const candidateObjects = extractBalancedJsonObjects(clean);

  if (candidateObjects.length === 0) {
    return { ok: false, reason: "reviewer response contains no valid verdict JSON object" };
  }

  // 4. Parse each candidate object and validate against verdict schema
  const validVerdicts = [];
  for (const item of candidateObjects) {
    try {
      const parsed = JSON.parse(item.text);
      const validation = validateVerdictSchema(parsed);
      if (validation.ok) {
        validVerdicts.push({
          verdict: validation.verdict,
          reason: validation.reason,
          ...(validation.feedback !== undefined ? { feedback: validation.feedback } : {}),
        });
      }
    } catch {
      // Not valid JSON (e.g. {verdict:pass}) -> ignored as a valid candidate
    }
  }

  if (validVerdicts.length === 0) {
    return { ok: false, reason: "reviewer response contains no valid verdict JSON object" };
  }

  // 5. Evaluate candidate verdicts
  if (validVerdicts.length === 1) {
    return { ok: true, ...validVerdicts[0] };
  }

  // If multiple verdict objects exist, check if they are identical or conflicting
  const first = validVerdicts[0];
  const allIdentical = validVerdicts.every(
    (v) => v.verdict === first.verdict && v.reason === first.reason && v.feedback === first.feedback
  );
  if (allIdentical) {
    return { ok: true, ...first };
  }

  // Conflicting verdict objects -> FAIL CLOSED
  return {
    ok: false,
    reason: "ambiguous reviewer output: multiple conflicting verdict objects found",
  };
}
