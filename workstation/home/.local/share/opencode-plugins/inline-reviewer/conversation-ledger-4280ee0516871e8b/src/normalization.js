/**
 * Canonical input normalizer for the review tool.
 *
 * Provides safe, loss-less normalization for model-generated tool arguments
 * while strictly rejecting unrecoverable schema errors with deterministic,
 * machine-actionable error types.
 *
 * Transport vs. semantic limits: the host JSON-schema validation
 * (schema.js `reviewInputSchema`) only carries generous transport ceilings,
 * so oversized-but-recoverable requests reach this normalizer and get a
 * deterministic, actionable error here. This normalizer owns the semantic
 * ATOMIC limits (one atomic claim/question per entry, REVIEW_LIMITS.atomicItem)
 * and never silently truncates model input.
 */

import { REVIEW_LIMITS } from "./schema.js";

/**
 * Some models send an array argument as its JSON text (`"[{\"text\": ...}]"`). Decode it
 * only when the whole string is a JSON array whose entries have the list's own shapes
 * (strings, or objects carrying one of `keys`); any other string stays one entry.
 */
function decodeJsonList(value, keys) {
  if (typeof value !== "string") return value;
  const text = value.trim();
  if (!text.startsWith("[") || !text.endsWith("]")) return value;
  let parsed;
  try {
    parsed = JSON.parse(text);
  } catch {
    return value;
  }
  const entry = (item) =>
    typeof item === "string" ||
    (item && typeof item === "object" && !Array.isArray(item) && keys.some((key) => typeof item[key] === "string"));
  return Array.isArray(parsed) && parsed.length > 0 && parsed.every(entry) ? parsed : value;
}

/** Entries a model put under numbered keys (claims1, claim_2, …) instead of the list itself, in key
 * order; an array value contributes each of its items. Merged after the list, never instead of it. */
function numberedEntries(raw, plural, singular) {
  const pattern = new RegExp(`^(?:${plural}|${singular}_?)(\\d+)$`);
  return Object.keys(raw)
    .map((key) => [key, pattern.exec(key)])
    .filter(([, match]) => match)
    .sort((a, b) => Number(a[1][1]) - Number(b[1][1]))
    .flatMap(([key]) => (Array.isArray(raw[key]) ? raw[key] : [raw[key]]))
    .filter((item) => item !== undefined && item !== null);
}

/** The list plus its numbered entries; undefined when neither was given. */
function mergedList(raw, plural, singular, keys) {
  const extra = numberedEntries(raw, plural, singular);
  const list = decodeJsonList(raw[plural], keys);
  if (extra.length === 0) return list;
  if (list === undefined || list === null) return extra;
  if (Array.isArray(list)) return [...list, ...extra];
  return [list, ...extra];
}

function formatStructuredHandoff(obj) {
  if (!obj || typeof obj !== "object") return "";
  const parts = [];
  if (obj.objective) parts.push(`objective: ${obj.objective}`);
  if (obj.why_now || obj.why) parts.push(`why_now: ${obj.why_now || obj.why}`);
  if (obj.changes || obj.changes_summary) {
    const changes = Array.isArray(obj.changes) ? obj.changes.join("\n- ") : (obj.changes || obj.changes_summary);
    parts.push(`changes: ${changes}`);
  }
  if (obj.affected_files || obj.files) {
    const files = Array.isArray(obj.affected_files || obj.files)
      ? (obj.affected_files || obj.files).join(", ")
      : (obj.affected_files || obj.files);
    parts.push(`affected_files: ${files}`);
  }
  if (obj.verification || obj.tests) {
    const verif = Array.isArray(obj.verification || obj.tests)
      ? (obj.verification || obj.tests).join("\n- ")
      : (obj.verification || obj.tests);
    parts.push(`verification: ${verif}`);
  }
  if (obj.known_risks || obj.risks) parts.push(`known_risks: ${obj.known_risks || obj.risks}`);
  if (obj.unresolved) parts.push(`unresolved: ${obj.unresolved}`);

  // Preserve supplemental fields even when recognized handoff keys are present.
  const recognized = new Set(['objective', 'why_now', 'why', 'changes', 'changes_summary',
    'affected_files', 'files', 'verification', 'tests', 'known_risks', 'risks', 'unresolved']);
  for (const [k, v] of Object.entries(obj)) {
    if (!recognized.has(k) && v != null) parts.push(`${k}: ${typeof v === "object" ? JSON.stringify(v) : v}`);
  }
  return parts.join("\n\n");
}

export function normalizeReviewInput(raw) {
  if (raw === null || typeof raw !== "object" || Array.isArray(raw)) {
    return {
      ok: false,
      errorType: "SCHEMA_ERROR",
      message: `review input must be an object, received ${raw === null ? "null" : typeof raw}`,
      expected: "object: { focus?: string, handoff?: string, why?: string, questions?: string[], claims?: string[] }",
      received: String(raw),
    };
  }

  const normalized = {};

  // 1. Focus
  if (raw.focus !== undefined && raw.focus !== null) {
    if (typeof raw.focus === "string") {
      normalized.focus = raw.focus.trim();
    } else {
      return {
        ok: false,
        errorType: "SCHEMA_ERROR",
        message: `expected "focus" to be a string, received ${typeof raw.focus}`,
        expected: "focus: string",
        received: typeof raw.focus,
      };
    }
  }

  // 2. Why
  if (raw.why !== undefined && raw.why !== null) {
    if (typeof raw.why === "string") {
      normalized.why = raw.why.trim();
    } else {
      return {
        ok: false,
        errorType: "SCHEMA_ERROR",
        message: `expected "why" to be a string, received ${typeof raw.why}`,
        expected: "why: string",
        received: typeof raw.why,
      };
    }
  }

  // 3. Handoff
  if (raw.handoff !== undefined && raw.handoff !== null) {
    if (typeof raw.handoff === "string") {
      normalized.handoff = raw.handoff.trim();
    } else if (typeof raw.handoff === "object" && !Array.isArray(raw.handoff)) {
      normalized.handoff = formatStructuredHandoff(raw.handoff);
      normalized.handoffStructured = raw.handoff;
    } else {
      return {
        ok: false,
        errorType: "SCHEMA_ERROR",
        message: `expected "handoff" to be string or structured object, received ${typeof raw.handoff}`,
        expected: "handoff: string | object",
        received: typeof raw.handoff,
      };
    }
  }

  // 4. Questions (support array, single string, or flattened keys questions0, questions1...)
  let rawQuestions = mergedList(raw, "questions", "question", ["question", "text", "q"]);

  if (Array.isArray(rawQuestions) && rawQuestions.length > 16) {
    return { ok: false, errorType: "INVALID_REVIEW_QUESTIONS", message: "questions accepts at most 16 entries; split the request" };
  }
  if (rawQuestions !== undefined && rawQuestions !== null) {
    if (typeof rawQuestions === "string") {
      const trimmed = rawQuestions.trim();
      if (trimmed.length > REVIEW_LIMITS.atomicItem) {
        return {
          ok: false,
          errorType: "INVALID_REVIEW_QUESTIONS",
          message: `questions arrived as one string of ${trimmed.length} characters, which counts as a single question; pass questions as a JSON array of strings, each question atomic (at most ${REVIEW_LIMITS.atomicItem} characters, max ${REVIEW_LIMITS.listCount} entries)`,
          expected: `questions: string[] with each entry <= ${REVIEW_LIMITS.atomicItem} characters`,
          received: `questions: ${trimmed.length} characters`,
        };
      }
      normalized.questions = trimmed ? [trimmed] : [];
    } else if (Array.isArray(rawQuestions)) {
      const questions = [];
      for (let i = 0; i < rawQuestions.length; i++) {
        const item = rawQuestions[i];
        if (typeof item === "string") {
          const trimmed = item.trim();
          if (trimmed.length > REVIEW_LIMITS.atomicItem) {
            return {
              ok: false,
              errorType: "INVALID_REVIEW_QUESTIONS",
              message: `questions[${i}] is ${trimmed.length} characters; keep each question atomic (at most ${REVIEW_LIMITS.atomicItem} characters) and split it into multiple smaller questions (max ${REVIEW_LIMITS.listCount} entries)`,
              expected: `questions: string[] with each entry <= ${REVIEW_LIMITS.atomicItem} characters`,
              received: `questions[${i}]: ${trimmed.length} characters`,
            };
          }
          if (trimmed) questions.push(trimmed);
        } else if (item && typeof item === "object" && !Array.isArray(item)) {
          // Supported object shape: { question?: string, text?: string, q?: string }
          const extracted = item.question ?? item.text ?? item.q;
          if (typeof extracted === "string" && extracted.trim()) {
            const value = extracted.trim();
            if (value.length > REVIEW_LIMITS.atomicItem) {
              return {
                ok: false,
                errorType: "INVALID_REVIEW_QUESTIONS",
                message: `questions[${i}] is ${value.length} characters; keep each question atomic (at most ${REVIEW_LIMITS.atomicItem} characters) and split it into multiple smaller questions (max ${REVIEW_LIMITS.listCount} entries)`,
                expected: `questions: string[] with each entry <= ${REVIEW_LIMITS.atomicItem} characters`,
                received: `questions[${i}]: ${value.length} characters`,
              };
            }
            questions.push(value);
          } else {
            return {
              ok: false,
              errorType: "INVALID_REVIEW_QUESTIONS",
              message: `questions[${i}] object must contain "question" or "text" string, received: ${JSON.stringify(item)}`,
              expected: "questions: string[]",
              received: JSON.stringify(item),
            };
          }
        } else {
          return {
            ok: false,
            errorType: "INVALID_REVIEW_QUESTIONS",
            message: `expected questions[${i}] to be a string, received ${typeof item}`,
            expected: "questions: string[]",
            received: String(item),
          };
        }
      }
      normalized.questions = questions;
    } else {
      return {
        ok: false,
        errorType: "INVALID_REVIEW_QUESTIONS",
        message: `expected "questions" to be string[] or string, received ${typeof rawQuestions}`,
        expected: "questions: string[]",
        received: typeof rawQuestions,
      };
    }
  }

  // 5. Claims (support array, single string, or flattened keys claims0, claims1...)
  let rawClaims = mergedList(raw, "claims", "claim", ["claim", "text", "c"]);

  if (Array.isArray(rawClaims) && rawClaims.length > 16) {
    return { ok: false, errorType: "INVALID_REVIEW_CLAIMS", message: "claims accepts at most 16 entries; split the request" };
  }
  if (rawClaims !== undefined && rawClaims !== null) {
    if (typeof rawClaims === "string") {
      const trimmed = rawClaims.trim();
      if (trimmed.length > REVIEW_LIMITS.atomicItem) {
        return {
          ok: false,
          errorType: "INVALID_REVIEW_CLAIMS",
          message: `claims arrived as one string of ${trimmed.length} characters, which counts as a single claim; pass claims as a JSON array of strings, each claim atomic (at most ${REVIEW_LIMITS.atomicItem} characters, max ${REVIEW_LIMITS.listCount} entries)`,
          expected: `claims: string[] with each entry <= ${REVIEW_LIMITS.atomicItem} characters`,
          received: `claims: ${trimmed.length} characters`,
        };
      }
      normalized.claims = trimmed ? [trimmed] : [];
      normalized.claimsTyped = trimmed ? [{ text: trimmed }] : [];
    } else if (Array.isArray(rawClaims)) {
      const claims = [];
      // The same claims with what an object entry says about itself (kind, evidence); a string is its text alone.
      const typed = [];
      const typedOf = (text, item = null) => ({
        text,
        ...(item && typeof item.kind === "string" && item.kind.trim() ? { kind: item.kind.trim().slice(0, 40) } : {}),
        ...(item && Array.isArray(item.evidence ?? item.receipts ?? item.refs)
          ? { evidence: (item.evidence ?? item.receipts ?? item.refs).filter((ref) => typeof ref === "string" && ref.trim()).map((ref) => ref.trim().slice(0, 400)).slice(0, 12) } : {}),
      });
      for (let i = 0; i < rawClaims.length; i++) {
        const item = rawClaims[i];
        if (typeof item === "string") {
          const trimmed = item.trim();
          if (trimmed.length > REVIEW_LIMITS.atomicItem) {
            return {
              ok: false,
              errorType: "INVALID_REVIEW_CLAIMS",
              message: `claims[${i}] is ${trimmed.length} characters; keep each claim atomic (at most ${REVIEW_LIMITS.atomicItem} characters) and split it into multiple smaller claims (max ${REVIEW_LIMITS.listCount} entries)`,
              expected: `claims: string[] with each entry <= ${REVIEW_LIMITS.atomicItem} characters`,
              received: `claims[${i}]: ${trimmed.length} characters`,
            };
          }
          if (trimmed) { claims.push(trimmed); typed.push(typedOf(trimmed)); }
        } else if (item && typeof item === "object" && !Array.isArray(item)) {
          const extracted = item.claim ?? item.text ?? item.c;
          if (typeof extracted === "string" && extracted.trim()) {
            const value = extracted.trim();
            if (value.length > REVIEW_LIMITS.atomicItem) {
              return {
                ok: false,
                errorType: "INVALID_REVIEW_CLAIMS",
                message: `claims[${i}] is ${value.length} characters; keep each claim atomic (at most ${REVIEW_LIMITS.atomicItem} characters) and split it into multiple smaller claims (max ${REVIEW_LIMITS.listCount} entries)`,
                expected: `claims: string[] with each entry <= ${REVIEW_LIMITS.atomicItem} characters`,
                received: `claims[${i}]: ${value.length} characters`,
              };
            }
            claims.push(value);
            typed.push(typedOf(value, item));
          } else {
            return {
              ok: false,
              errorType: "INVALID_REVIEW_CLAIMS",
              message: `claims[${i}] object must contain "claim" or "text" string, received: ${JSON.stringify(item)}`,
              expected: "claims: string[]",
              received: JSON.stringify(item),
            };
          }
        } else {
          return {
            ok: false,
            errorType: "INVALID_REVIEW_CLAIMS",
            message: `expected claims[${i}] to be a string, received ${typeof item}`,
            expected: "claims: string[]",
            received: String(item),
          };
        }
      }
      normalized.claims = claims;
      normalized.claimsTyped = typed;
    } else {
      return {
        ok: false,
        errorType: "INVALID_REVIEW_CLAIMS",
        message: `expected "claims" to be string[] or string, received ${typeof rawClaims}`,
        expected: "claims: string[]",
        received: typeof rawClaims,
      };
    }
  }

  // 5b. Tests: the worker's own account of its test, build, lint and typecheck runs. A claim like any other: the
  // host sets it against its own record of the session's shell calls. Entries that name no command are dropped.
  const rawTests = decodeJsonList(raw.tests, ["command", "cmd", "name"]);
  if (rawTests !== undefined && rawTests !== null) {
    const list = Array.isArray(rawTests) ? rawTests : [rawTests];
    if (list.length > REVIEW_LIMITS.listCount) {
      return { ok: false, errorType: "SCHEMA_ERROR", message: `tests accepts at most ${REVIEW_LIMITS.listCount} entries; list the runs that matter for this checkpoint` };
    }
    const count = (value) => (Number.isSafeInteger(value) && value >= 0 ? value : undefined);
    normalized.tests = list.flatMap((item) => {
      if (typeof item === "string") return item.trim() ? [{ command: item.trim().slice(0, 2000) }] : [];
      if (!item || typeof item !== "object" || Array.isArray(item)) return [];
      const command = [item.command, item.cmd, item.name].find((value) => typeof value === "string" && value.trim());
      if (!command) return [];
      const exit = [item.exit, item.exit_code, item.exitCode].find((value) => Number.isSafeInteger(value));
      return [{
        command: command.trim().slice(0, 2000),
        ...(exit !== undefined ? { exit } : {}),
        ...(count(item.passed ?? item.pass) !== undefined ? { passed: count(item.passed ?? item.pass) } : {}),
        ...(count(item.failed ?? item.fail) !== undefined ? { failed: count(item.failed ?? item.fail) } : {}),
        ...(count(item.skipped ?? item.skip) !== undefined ? { skipped: count(item.skipped ?? item.skip) } : {}),
        ...(typeof item.log === "string" && item.log.trim() ? { log: item.log.trim().slice(0, 400) } : {}),
      }];
    });
  }

  // 6. Optional semantic fields
  if (raw.task) normalized.task = String(raw.task);
  if (raw.changes) normalized.changes = raw.changes;
  if (raw.verification) normalized.verification = raw.verification;
  if (raw.files) normalized.files = raw.files;
  if (raw.manual === true) normalized.manual = true;
  if (raw.agentInitiated === true) normalized.agentInitiated = true;

  // 7. Bounded detailed-change channel (round 2+): what changed since the
  // previous review round. Host-recorded history (previous verdict,
  // findings, candidate git HEAD) is NOT restated here; this field carries
  // only worker-side implementation detail. Bounded, never truncated.
  if (raw.changesSincePrevious !== undefined && raw.changesSincePrevious !== null) {
    if (typeof raw.changesSincePrevious === "string") {
      const trimmed = raw.changesSincePrevious.trim();
      if (trimmed.length > REVIEW_LIMITS.changesSincePrevious) {
        return {
          ok: false,
          errorType: "SCHEMA_ERROR",
          message: `changesSincePrevious is ${trimmed.length} characters; summarize within ${REVIEW_LIMITS.changesSincePrevious} characters`,
          expected: `changesSincePrevious: string <= ${REVIEW_LIMITS.changesSincePrevious} characters`,
          received: `changesSincePrevious: ${trimmed.length} characters`,
        };
      }
      if (trimmed) normalized.changesSincePrevious = trimmed;
    } else {
      return {
        ok: false,
        errorType: "SCHEMA_ERROR",
        message: `expected "changesSincePrevious" to be a string, received ${typeof raw.changesSincePrevious}`,
        expected: "changesSincePrevious: string",
        received: typeof raw.changesSincePrevious,
      };
    }
  }

  for (const [key, max] of Object.entries({
    focus: REVIEW_LIMITS.focus,
    why: REVIEW_LIMITS.why,
    handoff: REVIEW_LIMITS.handoff,
    changesSincePrevious: REVIEW_LIMITS.changesSincePrevious,
  })) {
    if (normalized[key]?.length > max) return { ok: false, errorType: "SCHEMA_ERROR", message: `${key} exceeds ${max} characters; shorten the field` };
  }
  return { ok: true, value: normalized };
}
