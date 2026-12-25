// Deterministic, high-precision credential scrubbing for non-file tool text
// (shell, MCP, webfetch output; command and URL targets) before Trace persists
// it or replays an excerpt in a later frame (2026-10-30 audit TRACE-6). File
// tools keep their path-based privacy (file-privacy.js); checkpoint paths and
// sha256 values never pass through here. Only shapes with a fixed, distinctive
// prefix or framing are matched, so ordinary hashes, ids and prose survive.
// The native tool result is never changed; only Trace's copy is.
const RULES = [
  ['private_key', /-----BEGIN ((?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?)-----[\s\S]*?(?:-----END \1-----|$)/g],
  ['aws_access_key_id', /\b(?:AKIA|ASIA)[0-9A-Z]{16}\b/g],
  ['github_token', /\bgh[pousr]_[A-Za-z0-9]{36,255}\b/g],
  ['github_pat', /\bgithub_pat_[A-Za-z0-9_]{22,255}\b/g],
  // sk-..., sk-proj-..., sk-ant-api03-...: a digit and a 20+ character alphanumeric run, which
  // kebab-case names (sk-prod-cluster-2024-east-1) do not have. Bounded so hostile text stays linear.
  ['sk_api_key', /\bsk-(?=[A-Za-z0-9_-]{0,256}\d)[A-Za-z0-9_-]{0,256}?[A-Za-z0-9]{20,256}[A-Za-z0-9_-]{0,256}/g],
  ['slack_token', /\bxox[abpr]-(?=[A-Za-z0-9-]{0,256}\d)[A-Za-z0-9-]{10,256}/g],
  // Header and payload are base64url JSON objects ("eyJ" = '{"').
  ['jwt', /\beyJ[A-Za-z0-9_-]{8,4096}\.eyJ[A-Za-z0-9_-]{8,8192}\.[A-Za-z0-9_-]{8,4096}/g],
];
// The scheme and header name stay readable; only the credential is replaced.
const BEARER = /(\bAuthorization["']?\s*[:=]\s*["']?Bearer\s+)(?!\[REDACTED:)[A-Za-z0-9._~+/=-]{8,4096}/gi;

/** Returns the scrubbed text and per-kind counts. Non-strings pass through unchanged. */
export function scrubSecrets(value) {
  if (typeof value !== 'string' || !value) return { text: value, redactions: [] };
  const counts = new Map();
  let text = value;
  for (const [kind, rule] of RULES) text = text.replace(rule, () => { counts.set(kind, (counts.get(kind) ?? 0) + 1); return `[REDACTED:${kind}]`; });
  text = text.replace(BEARER, (_, prefix) => { counts.set('bearer_token', (counts.get('bearer_token') ?? 0) + 1); return `${prefix}[REDACTED:bearer_token]`; });
  return { text, redactions: [...counts].map(([kind, count]) => ({ kind, count })) };
}

/**
 * One scrubber per captured call: the same string (e.g. output reused as the
 * result excerpt) is counted once; redactions() totals the distinct strings.
 */
export function secretScrubber(prior = []) {
  const seen = new Map(), totals = new Map(prior.map(x => [x.kind, x.count]));
  return {
    text(value) {
      if (typeof value !== 'string') return value;
      if (seen.has(value)) return seen.get(value);
      const out = scrubSecrets(value);
      for (const { kind, count } of out.redactions) totals.set(kind, (totals.get(kind) ?? 0) + count);
      seen.set(value, out.text);
      return out.text;
    },
    redactions() { return [...totals].map(([kind, count]) => ({ kind, count })); },
  };
}
