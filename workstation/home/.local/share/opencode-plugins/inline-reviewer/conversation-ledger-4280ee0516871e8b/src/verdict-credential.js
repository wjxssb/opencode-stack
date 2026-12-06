// Reviewer v3: the verdict as a credential for the gate.
//
// What a gate may rest a completion on is not the review tool's text and not the plugin's session file: both are
// things a worker can write. It is a record that
//
//   - only this process could have signed: an HMAC with a key that is made when the service starts, never written
//     anywhere and never handed to a tool or a model. A worker's shell runs as the same user and can read and rewrite
//     every file the plugin keeps, so a key on disk would protect nothing;
//   - names the exact state it vouches for: the git HEAD and the worktree checkpoint the round froze (outside git:
//     the fingerprint of Core's change list), and a digest of the dependency manifests and lockfiles in the workspace;
//   - names the worker session, the review, the round, the reviewer's conversations and the tier;
//   - carries the gate state the round reached. Only "PASS" lets a completion through.
//
// verify() gives "PASS" only when the signature holds, the session is the one asking, and the state and environment
// are what they were. Otherwise it says why, and the gate stays closed:
//
//   forged      the signature does not match (an edited record, a hand-written one)
//   foreign     signed by an earlier service process: its key is gone, so it cannot be told from a forgery. After a
//               restart a passed review has to be shown again by Core's own journal (the close-check criterion,
//               Core 5.55) or by a new round. It is never assumed.
//   stale-code / stale-environment   the code or the lockfiles moved after the review
//   wrong-session   a credential of another session
//   not-pass    a valid record of a round that did not pass
//
// Limits, stated: the key lives in the service's memory. A process that can read that memory (same user, ptrace
// allowed) can forge; so can anything that replaces the plugin's code before the service loads it. Those are Core's
// and the operating system's boundaries, not this file's.

import { createHash, createHmac, randomBytes, randomUUID, timingSafeEqual } from "node:crypto";
import fs from "node:fs/promises";
import path from "node:path";

export const CREDENTIAL_SCHEMA = "opencode.review-credential/1";
export const GATE_STATES = Object.freeze(["PASS", "FAIL", "INCONCLUSIVE", "BLOCKED", "PENDING_RECOVERY"]);

// A review that cannot run until someone changes something: asking again as things are gives the same answer.
const BLOCKING_CAUSES = new Set(["reviewer-model-unavailable", "reviewer-independence-unavailable", "reviewer-host-unavailable", "reviewer-unavailable",
  "context-pack-too-large", "review-disabled", "reviewer-permissions"]);

/**
 * The gate state of a round, from the facts the gateway settled.
 * PASS: a completed looks_good on a state that did not move, with its integrity pass, nothing else owed.
 * FAIL: the reviewer asked for changes. INCONCLUSIVE: no verdict the gate can rest on, and asking again may give one.
 * BLOCKED: no further round helps as things are (the review cannot run, or the allowed rounds are used: the user
 * decides). PENDING_RECOVERY: a round was running when the host went away.
 */
export function gateStateOf({ executionState, verdict = null, stale = false, integrityIncomplete = null, obligation = null, loop = null, cause = null, bound = true } = {}) {
  const limit = loop?.state === "max_iterations_reached" || obligation?.state === "max_iterations_reached";
  if (obligation?.state === "in_flight" && executionState !== "completed") return { state: "PENDING_RECOVERY", cause: "interrupted", retryable: true };
  if (executionState !== "completed") {
    if (BLOCKING_CAUSES.has(cause)) return { state: "BLOCKED", cause, retryable: false };
    return { state: "INCONCLUSIVE", cause: cause ?? executionState ?? "error", retryable: true };
  }
  if (verdict === "looks_good" || verdict === "pass") {
    if (stale) return { state: "INCONCLUSIVE", cause: "stale", retryable: true };
    if (integrityIncomplete) return { state: "INCONCLUSIVE", cause: integrityIncomplete.kind === "partial" ? "partial-review" : "integrity-incomplete", retryable: true };
    if (obligation !== null) return { state: limit ? "BLOCKED" : "INCONCLUSIVE", cause: obligation.state ?? "obligation-open", retryable: !limit };
    if (!bound) return { state: "INCONCLUSIVE", cause: "unbound", retryable: false };
    return { state: "PASS", cause: "reviewer", retryable: false };
  }
  if (limit) return { state: "BLOCKED", cause: "max-iterations-reached", retryable: false };
  if (verdict === "changes_requested") return { state: "FAIL", cause: "changes-requested", retryable: true };
  if (verdict === "needs_context") return { state: "INCONCLUSIVE", cause: "needs-context", retryable: true };
  return { state: "INCONCLUSIVE", cause: cause ?? "unknown-verdict", retryable: true };
}

const canonical = (value) => {
  if (value === null || typeof value !== "object") return JSON.stringify(value ?? null);
  if (Array.isArray(value)) return `[${value.map(canonical).join(",")}]`;
  return `{${Object.keys(value).filter((key) => value[key] !== undefined).sort().map((key) => `${JSON.stringify(key)}:${canonical(value[key])}`).join(",")}}`;
};
const sha = (text) => createHash("sha256").update(text).digest("hex");

/**
 * The code state a round vouches for, in the credential's terms: `tree` is the working tree's identity in git
 * (workspace-state.js: the same before and after a commit of the same content), `changes` the fingerprint of Core's
 * change list outside git. Without either the state is unbound.
 */
export function stateOf({ head = null, tree = null, changes = null } = {}) {
  if (typeof tree === "string" && tree) return { kind: "git", head: typeof head === "string" && head ? head : null, tree, id: sha(`tree\n${tree}`) };
  if (typeof changes === "string" && changes) return { kind: "changes", fingerprint: changes, id: sha(`changes\n${changes}`) };
  return { kind: "unbound", id: null };
}

const MANIFESTS = ["package.json", "bun.lock", "bun.lockb", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "deno.lock", "pyproject.toml", "uv.lock",
  "poetry.lock", "requirements.txt", "requirements-dev.txt", "Pipfile.lock", "Cargo.toml", "Cargo.lock", "go.mod", "go.sum", "Gemfile.lock", ".tool-versions",
  ".nvmrc", ".node-version", ".python-version", "tsconfig.json", "Dockerfile", "Makefile"];
const MANIFEST_MAX = 16 * 1024 * 1024;

/** A digest of the dependency manifests and lockfiles at the workspace root: what "the test environment" means here. */
export async function environmentDigest(directory) {
  const found = [];
  if (typeof directory === "string" && directory) {
    for (const name of MANIFESTS) {
      try {
        const file = path.join(directory, name);
        const stat = await fs.lstat(file);
        if (!stat.isFile() || stat.size > MANIFEST_MAX) continue;
        found.push([name, sha(await fs.readFile(file))]);
      } catch { /* not there */ }
    }
  }
  return { files: found.map(([name]) => name), digest: sha(canonical(found)) };
}

/**
 * @param {object} [options]
 * @param {Buffer} [options.key] the signing key (default: 32 random bytes made now, kept only in this object)
 */
export function createCredentialAuthority({ key = randomBytes(32), now = () => Date.now(), instance = randomUUID() } = {}) {
  const mac = (body) => createHmac("sha256", key).update(canonical(body)).digest("hex");
  return {
    instance,
    /** Sign the settled facts of one round. Returns the credential (a plain object, safe to store and show). */
    issue({ workerSessionID, reviewID, round = null, verdict = null, gate, tier = null, touchesGate = false, reviewer = null, state, environment = null, mark = null, openFindings = [] }) {
      const body = {
        schema: CREDENTIAL_SCHEMA, instance, issuedAt: new Date(now()).toISOString(), nonce: randomBytes(12).toString("hex"),
        workerSessionID: String(workerSessionID ?? ""), reviewID: String(reviewID ?? ""), round: Number.isSafeInteger(round) ? round : null,
        verdict: verdict ?? null, gate: GATE_STATES.includes(gate?.state) ? { state: gate.state, cause: gate.cause ?? null } : { state: "INCONCLUSIVE", cause: "unknown" },
        tier: tier ?? null, touches_gate: touchesGate === true,
        reviewer: reviewer && typeof reviewer === "object" ? { model: reviewer.model ?? null, sessions: Array.isArray(reviewer.sessions) ? reviewer.sessions.filter((id) => typeof id === "string") : [] } : null,
        state: state && typeof state === "object" ? { kind: state.kind ?? "unbound", id: state.id ?? null, head: state.head ?? null } : { kind: "unbound", id: null, head: null },
        environment: environment && typeof environment.digest === "string" ? { digest: environment.digest, files: environment.files ?? [] } : null,
        mark: typeof mark === "string" && mark ? mark : null,
        openFindings: Array.isArray(openFindings) ? openFindings.slice(0, 64).map(String) : [],
      };
      return { ...body, mac: mac(body) };
    },
    /**
     * What a credential is worth now. `current`: the session asking, and the state and environment as they are.
     * A field of `current` that is null is not compared (the caller could not compute it) and is named in `unchecked`.
     */
    verify(credential, { workerSessionID = null, state = null, environment = null } = {}) {
      const no = (reason, detail) => ({ ok: false, gate: reason === "foreign" ? "PENDING_RECOVERY" : reason === "not-pass" ? credential?.gate?.state ?? "INCONCLUSIVE" : "INCONCLUSIVE", reason, ...(detail ? { detail } : {}) });
      if (!credential || typeof credential !== "object" || credential.schema !== CREDENTIAL_SCHEMA || typeof credential.mac !== "string") return no("forged", "no credential, or not one of this schema");
      const { mac: given, ...body } = credential;
      if (body.instance !== instance) return no("foreign", "signed by an earlier service process; its key no longer exists");
      const expected = Buffer.from(mac(body), "hex");
      let presented;
      try { presented = Buffer.from(given, "hex"); } catch { presented = Buffer.alloc(0); }
      if (presented.length !== expected.length || !timingSafeEqual(presented, expected)) return no("forged", "the signature does not match the record");
      if (workerSessionID !== null && body.workerSessionID !== workerSessionID) return no("wrong-session", `issued for session ${body.workerSessionID}`);
      if (body.gate?.state !== "PASS") return no("not-pass", `the round's gate state is ${body.gate?.state ?? "unknown"}`);
      const unchecked = [];
      // A pass that could not be bound to a code state (outside git, no change list) says so: nothing can show it
      // stale, and nothing can show it fresh. The gate's policy decides what an unbound pass is worth.
      if (body.state?.kind === "unbound" || !body.state?.id) return { ok: true, gate: "PASS", reason: "valid-unbound", unchecked: ["state"] };
      if (state === null) unchecked.push("state");
      else if (state.id !== body.state.id) return no("stale-code", `reviewed state ${String(body.state.id).slice(0, 12)}, now ${String(state.id ?? "unbound").slice(0, 12)}`);
      if (body.environment) {
        if (environment === null) unchecked.push("environment");
        else if (environment.digest !== body.environment.digest) return no("stale-environment", "a dependency manifest or lockfile changed after the review");
      }
      return { ok: true, gate: "PASS", reason: "valid", ...(unchecked.length ? { unchecked } : {}) };
    },
  };
}

/**
 * The signer of this service process. One key for the life of the process, whichever plugin instance or reload asks:
 * kept on globalThis (a reloaded copy of this module would otherwise make a new key and call every earlier pass of
 * the same process foreign).
 */
export function processAuthority() {
  const slot = Symbol.for("opencode.inline-reviewer.credential-authority");
  if (!globalThis[slot] || typeof globalThis[slot].issue !== "function") {
    Object.defineProperty(globalThis, slot, { value: createCredentialAuthority(), enumerable: false, configurable: false, writable: false });
  }
  return globalThis[slot];
}
