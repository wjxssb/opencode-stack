// Persistent Reviewer Session Memory & Compaction (R2.2).
//
// Per SPEC_AMENDMENT.md §5, §8, §9:
//   - Canonical project/location + Worker session identity maps to ONE
//     persistent Reviewer session.
//   - Consecutive review rounds by the same Worker reuse this session;
//     different Worker sessions are strictly isolated.
//   - Session records multi-round history (reviewID, verdict, reason,
//     feedback, boundary, gitHead).
//   - Compaction: when history grows, older rounds retain their essential
//     verdict and refs without accumulating unbounded diff/action text.
//   - Drift detection: detects if git HEAD shifted between rounds.

import { conclusiveReview } from "./review-obligation.js";
import { randomUUID } from "node:crypto";
import {
  HOST_ROTATION_HISTORY_LIMIT,
  HOST_ROTATION_REASONS,
  normalizeHostLifecycle,
  normalizeHostPressure,
  normalizeHostRotation,
} from "./host-lifecycle.js";
import { readdir } from "node:fs/promises";
import {
  createHostReviewerSession,
  getHostReviewerSession,
  getSessionStorageDir,
  loadSessionMapping,
  saveSessionMapping,
  removeSessionMapping,
} from "./host-session.js";

export function generateReviewerSessionID(workerSessionID) {
  const base = typeof workerSessionID === "string" && workerSessionID.length > 0
    ? workerSessionID
    : "default";
  const randomSuffix = Math.random().toString(36).slice(2, 8);
  return `ses_rev_${base}_${randomSuffix}`;
}

// P1: durable host-owned campaign objective. Accepts only authentic
// user-role material; peer/agent prose can never become or replace it.
// Normalizes to {text, messageID, origin, recordedAt} or null.
export function normalizeCampaignObjective(objective) {
  if (!objective || typeof objective !== "object") return null;
  const origin = typeof objective.origin === "string" ? objective.origin : "user";
  if (origin !== "user") return null; // peer/agent prose never owns the objective
  if (typeof objective.text !== "string" || objective.text.trim().length === 0) return null;
  const text = objective.text.trim().slice(0, 4000);
  return {
    text,
    messageID: typeof objective.messageID === "string" && objective.messageID.length > 0
      ? objective.messageID
      : null,
    origin,
    recordedAt: typeof objective.recordedAt === "string" && objective.recordedAt.length > 0
      ? objective.recordedAt
      : new Date().toISOString(),
  };
}

export class ReviewerSession {
  /**
   * @param {object} options
   * @param {string} options.workerSessionID
   * @param {string} [options.reviewerSessionID]
   * @param {string} [options.reviewerModel]
   * @param {string | null} [options.reviewerAgent]
   * @param {string | null} [options.directory]
   * @param {Array} [options.rounds]
   * @param {string | null} [options.createdAt]
   */
  constructor({
    workerSessionID,
    reviewerSessionID = null,
    reviewerModel,
    model = null,
    reviewerAgent = null,
    agent = null,
    directory = null,
    rounds = [],
    attempts = [],
    currentRound = 0,
    reviewObligation = null,
    campaignObjective = null,
    hostGeneration = null,
    hostUsageAnchor = null,
    hostLastPressure = null,
    hostRotations = null,
    createdAt = null,
  } = {}) {
    this.workerSessionID = typeof workerSessionID === "string" ? workerSessionID : "default";
    this.reviewerSessionID =
      typeof reviewerSessionID === "string" && reviewerSessionID.length > 0
        ? reviewerSessionID
        : generateReviewerSessionID(this.workerSessionID);
    this.reviewerModel = typeof reviewerModel === "string" ? reviewerModel : typeof model === "string" ? model : "default";
    this.reviewerAgent = reviewerAgent ?? agent ?? null;
    this.directory = directory;
    this.reviewObligation = reviewObligation == null ? null :
      typeof reviewObligation === "object" ? { ...reviewObligation } : { state: "incomplete", reason: "state-unavailable" };
    this.currentRound = Math.max(0, currentRound || 0, rounds.length,
      ...rounds.map(r => Number.isSafeInteger(r.round) ? r.round : 0),
      ...attempts.map(a => Number.isSafeInteger(a.boundary?.round) ? a.boundary.round : 0),
      Number.isSafeInteger(this.reviewObligation?.round) ? this.reviewObligation.round : 0);
    this.rounds = Array.isArray(rounds) ? [...rounds] : [];
    this.attempts = Array.isArray(attempts) ? [...attempts] : [];
    this.createdAt = createdAt ?? new Date().toISOString();
    // P1 campaign objective (host-owned): durable provenance-labeled pointer
    // to the overarching user objective. Derived ONLY from authentic
    // user-role messages (origin "user"); peer/agent prose never sets or
    // replaces it. Rendered in pack §1 with its provenance.
    this.campaignObjective = normalizeCampaignObjective(campaignObjective);
    // P5 host lifecycle: durable transport metadata. The durable campaign
    // state stays authoritative; reviewerSessionID remains the single current
    // host binding. Generation and rotation history are diagnostics.
    const lifecycle = normalizeHostLifecycle({
      generation: hostGeneration,
      usageAnchor: hostUsageAnchor,
      lastPressure: hostLastPressure,
      rotations: hostRotations,
    });
    this.hostGeneration = lifecycle.generation;
    this.hostUsageAnchor = lifecycle.usageAnchor;
    this.hostLastPressure = lifecycle.lastPressure;
    this.hostRotations = lifecycle.rotations;
  }

  /**
   * Host-owned campaign objective update. Returns false (and mutates
   * nothing) when the candidate is not an authentic user-role text.
   * @param {{text: string, messageID?: string, origin?: string, isLater?: boolean}} objective
   */
  setCampaignObjective(objective) {
    const normalized = normalizeCampaignObjective(objective);
    if (normalized == null) return false;
    const first = this.campaignObjective == null;
    this.campaignObjective = {
      ...normalized,
      source: first ? "first-authentic-user-message" : "later-authentic-user-message",
      ...(first ? {} : { replaced: this.campaignObjective.text !== normalized.text ? true : undefined }),
    };
    return true;
  }

  async persist() {
    if (!await saveSessionMapping(this.workerSessionID, this)) throw new Error("review obligation persistence failed");
  }

  async beginReview({ reviewID, round, focus, checkpointFingerprint, gitHead, model, observationID, inputBoundary = null, resumeAttempts = null }) {
    this.currentRound = round;
    this.reviewObligation = { state: "in_flight", reviewID, round,
      attemptID: randomUUID(), model: model ?? this.reviewerModel,
      ...(observationID ? { observationID } : {}),
      ...(inputBoundary ? { inputBoundary: { ...inputBoundary } } : {}),
      reviewerSessionID: this.reviewerSessionID, startedAt: new Date().toISOString(),
      ...(focus ? { focus: focus.slice(0, 2048) } : {}),
      ...(checkpointFingerprint ? { checkpointFingerprint } : {}), ...(gitHead ? { gitHead } : {}),
      ...(Number.isSafeInteger(resumeAttempts) ? { resumeAttempts } : {}) };
    try { await this.persist(); } catch (error) {
      this.reviewObligation = { ...this.reviewObligation, state: "incomplete", reason: "persistence-error" };
      throw error;
    }
  }

  async settleReview(result) {
    if (!this.reviewObligation) return;
    const pending = this.reviewObligation;
    const exact = result.reviewID === pending.reviewID && result.boundary?.round === pending.round;
    this.reviewObligation = exact && conclusiveReview(result) ? null : {
      ...pending, state: "incomplete", reason: result.stale ? "stale" :
        ["timeout", "cancelled", "error"].includes(result.executionState) ? result.executionState : "inconclusive",
      // A failed continuation consumes one of the two allowed resume
      // attempts for this round; a conclusive resumed round clears the
      // obligation above.
      ...(result.resumed === true
        ? { resumeAttempts: (Number.isSafeInteger(pending.resumeAttempts) ? pending.resumeAttempts : 0) + 1 }
        : {}),
    };
    try { await this.persist(); } catch (error) {
      this.reviewObligation = { ...pending, state: "incomplete", reason: "persistence-error" };
      throw error;
    }
  }

  hostSessionID() {
    return typeof this.reviewerSessionID === "string" &&
      this.reviewerSessionID.startsWith("ses_") &&
      !this.reviewerSessionID.startsWith("ses_rev_")
      ? this.reviewerSessionID
      : null;
  }

  setHostUsageAnchor(hostRecord, source = "provider-cumulative") {
    const input = Number.isSafeInteger(hostRecord?.tokens?.input) && hostRecord.tokens.input >= 0
      ? hostRecord.tokens.input
      : null;
    this.hostUsageAnchor = input === null ? null : {
      inputTokens: input,
      at: new Date().toISOString(),
      source,
    };
    return this.hostUsageAnchor;
  }

  getHostTelemetry() {
    return {
      sessionID: this.reviewerSessionID,
      generation: this.hostGeneration,
      usageAnchor: this.hostUsageAnchor ? { ...this.hostUsageAnchor } : null,
      lastPressure: this.hostLastPressure ? { ...this.hostLastPressure } : null,
      rotations: this.hostRotations.length,
      lastRotation: this.hostRotations.length > 0 ? { ...this.hostRotations[this.hostRotations.length - 1] } : null,
    };
  }

  recordHostRotation(record) {
    const normalized = normalizeHostRotation(record);
    if (!normalized) throw new Error("invalid host rotation record");
    this.hostRotations = [...this.hostRotations, normalized].slice(-HOST_ROTATION_HISTORY_LIMIT);
    return normalized;
  }

  async rotateHostSession({
    reason,
    reviewID = null,
    round = null,
    model = null,
    modelSource = null,
    usageBefore = null,
    projectedUsage = null,
    contextLimit = null,
    directory = null,
    agent = null,
    timeoutMs = 5000,
    createHost = createHostReviewerSession,
    verifyHost = getHostReviewerSession,
  } = {}) {
    if (!HOST_ROTATION_REASONS.includes(reason)) {
      throw new Error(`invalid host rotation reason: ${JSON.stringify(reason)}`);
    }
    const from = this.hostSessionID();
    if (!from) throw new Error("cannot rotate without a bound real host session");
    const dir = directory ?? this.directory ?? process.cwd();
    const activeAgent = agent ?? this.reviewerAgent ?? "build";
    const created = await createHost({
      directory: dir,
      model: model ?? this.reviewerModel,
      agent: activeAgent,
      title: `Inline Reviewer [Worker ${this.workerSessionID}]`,
      timeoutMs,
    });
    const to = created?.sessionID;
    if (typeof to !== "string" || !to.startsWith("ses_") || to.startsWith("ses_rev_") || to === from) {
      const error = new Error("rotated host session creation returned an invalid session");
      error.orphanedSessionID = typeof to === "string" ? to : null;
      throw error;
    }
    const verified = await verifyHost(to, { timeoutMs });
    if (!verified) {
      const error = new Error("rotated host session failed verification");
      error.orphanedSessionID = to;
      throw error;
    }
    const previous = {
      reviewerSessionID: this.reviewerSessionID,
      reviewObligation: this.reviewObligation ? { ...this.reviewObligation } : null,
      hostGeneration: this.hostGeneration,
      hostUsageAnchor: this.hostUsageAnchor ? { ...this.hostUsageAnchor } : null,
      hostLastPressure: this.hostLastPressure ? { ...this.hostLastPressure } : null,
      hostRotations: [...this.hostRotations],
    };
    this.reviewerSessionID = to;
    this.hostGeneration = previous.hostGeneration + 1;
    if (this.reviewObligation?.state === "in_flight" && this.reviewObligation.reviewerSessionID === from)
      this.reviewObligation = { ...this.reviewObligation, reviewerSessionID: to, attemptID: randomUUID() };
    this.setHostUsageAnchor(verified, "provider-cumulative");
    const rotation = this.recordHostRotation({
      from,
      to,
      reason,
      outcome: "bound",
      reviewID: typeof reviewID === "string" && reviewID.length > 0 ? reviewID : null,
      round: Number.isSafeInteger(round) ? round : null,
      model: typeof model === "string" && model.length > 0 ? model : this.reviewerModel,
      modelSource: typeof modelSource === "string" && modelSource.length > 0 ? modelSource : null,
      usageBefore: Number.isSafeInteger(usageBefore) && usageBefore >= 0 ? usageBefore : null,
      projectedUsage: Number.isSafeInteger(projectedUsage) && projectedUsage >= 0 ? projectedUsage : null,
      contextLimit: Number.isSafeInteger(contextLimit) && contextLimit > 0 ? contextLimit : null,
    });
    try {
      await this.persist();
    } catch (error) {
      Object.assign(this, previous);
      const wrapped = error instanceof Error ? error : new Error(String(error));
      wrapped.orphanedSessionID = to;
      throw wrapped;
    }
    return { from, to, generation: this.hostGeneration, anchor: this.hostUsageAnchor, rotation };
  }

  /**
   * Ensure a real host session exists for this reviewer on the OpenCode server.
   */
  async ensureHostSession({ directory = null, model = null, agent = "build", timeoutMs = 5000, createHost = createHostReviewerSession, verifyHost = getHostReviewerSession } = {}) {
    const dir = directory ?? this.directory ?? process.cwd();
    const activeModel = model ?? this.reviewerModel;
    const activeAgent = agent ?? this.reviewerAgent ?? "build";
    const prior = this.hostSessionID();

    // 1. If already bound to a real host session, verify it
    if (prior) {
      const active = await verifyHost(prior, { timeoutMs });
      if (active) return this.reviewerSessionID;
    }

    // 2. Check disk mapping
    try {
      const disk = await loadSessionMapping(this.workerSessionID);
      if (disk && disk.reviewerSessionID && !disk.reviewerSessionID.startsWith("ses_rev_")) {
        const active = await verifyHost(disk.reviewerSessionID, { timeoutMs });
        if (active) {
          this.reviewerSessionID = disk.reviewerSessionID;
          if (Number.isSafeInteger(disk.hostGeneration) && disk.hostGeneration > 0) {
            this.hostGeneration = disk.hostGeneration;
          }
          this.hostUsageAnchor = normalizeHostLifecycle({
            generation: this.hostGeneration,
            usageAnchor: disk.hostUsageAnchor,
            lastPressure: disk.hostLastPressure,
            rotations: disk.hostRotations,
          }).usageAnchor;
          this.hostLastPressure = normalizeHostLifecycle({
            generation: this.hostGeneration,
            usageAnchor: disk.hostUsageAnchor,
            lastPressure: disk.hostLastPressure,
            rotations: disk.hostRotations,
          }).lastPressure;
          this.hostRotations = normalizeHostLifecycle({
            generation: this.hostGeneration,
            usageAnchor: disk.hostUsageAnchor,
            lastPressure: disk.hostLastPressure,
            rotations: disk.hostRotations,
          }).rotations;
          return this.reviewerSessionID;
        }
      }
    } catch {
      // ignore
    }

    // 3. Try creating a host reviewer session
    try {
      const hostSession = await createHost({
        directory: dir,
        model: activeModel,
        agent: activeAgent,
        title: `Inline Reviewer [Worker ${this.workerSessionID}]`,
        timeoutMs,
      });
      if (hostSession && hostSession.sessionID) {
        const created = hostSession.sessionID;
        const verified = await verifyHost(created, { timeoutMs });
        this.reviewerSessionID = created;
        if (prior && prior !== created) {
          this.hostGeneration += 1;
          this.recordHostRotation({
            from: prior,
            to: created,
            reason: "corrupt-host-session",
            outcome: verified ? "bound" : "failed",
            model: activeModel,
          });
        } else if (this.hostGeneration < 1) {
          this.hostGeneration = 1;
        }
        if (verified) this.setHostUsageAnchor(verified, "provider-cumulative");
        await saveSessionMapping(this.workerSessionID, this);
        return this.reviewerSessionID;
      }
    } catch {
      // Host session creation failed (e.g. host unavailable or mock env), keep fallback
    }

    return this.reviewerSessionID;
  }

  /**
   * Get the most recent review record, if any.
   * @returns {object | null}
   */
  getLastReview() {
    return this.rounds.length > 0 ? this.rounds[this.rounds.length - 1] : null;
  }

  /**
   * Record a completed review round.
   *
   * @param {object} param0
   * @param {string} param0.reviewID
   * @param {"looks_good"|"changes_requested"|"needs_context"} param0.verdict
   * @param {string} param0.reason
   * @param {string} [param0.feedback]
   * @param {string} [param0.cause]
   * @param {string | null} [param0.gitHead]
   * @param {object | null} [param0.boundary]
   * @returns {object} recorded round
   */
  recordRound({
    round = null,
    reviewID,
    verdict,
    reason,
    feedback,
    cause,
    gitHead = null,
    stale = false,
    boundary = null,
    model = null,
    modelSource = null,
    callID = null,
    messageID = null,
    partID = null,
    durationMs = null,
  }) {
    this.currentRound = Number.isSafeInteger(round) ? Math.max(this.currentRound, round) : this.currentRound + 1;
    const record = {
      round: this.currentRound,
      reviewID: typeof reviewID === "string" ? reviewID : `rev_r${this.currentRound}`,
      model: typeof model === "string" && model.length > 0 ? model : this.reviewerModel,
      verdict: typeof verdict === "string" ? verdict : "needs_context",
      reason: typeof reason === "string" ? reason : "",
      timestamp: new Date().toISOString(),
      gitHead: gitHead ?? null,
      stale: stale === true,
      boundary: boundary ?? null,
      callID: callID ?? null,
      messageID: messageID ?? null,
      partID: partID ?? null,
      durationMs: durationMs ?? null,
      compacted: false,
    };
    if (typeof modelSource === "string" && modelSource.length > 0) {
      record.modelSource = modelSource;
    }
    if (typeof feedback === "string" && feedback.length > 0) {
      record.feedback = feedback;
    }
    if (typeof cause === "string" && cause.length > 0) {
      record.cause = cause;
    }

    this.rounds.push(record);

    // Persist mapping and round history to disk asynchronously
    saveSessionMapping(this.workerSessionID, this).catch(() => {});

    // Automatically compact older rounds when history exceeds threshold
    if (this.rounds.length > 5) {
      this.compact({ maxRecent: 3 });
    }

    return record;
  }

  /**
   * Record a review execution attempt (successful, failed, timed out, or cancelled).
   */
  recordAttempt({
    reviewID,
    callID = null,
    messageID = null,
    partID = null,
    model = null,
    modelSource = null,
    executionState,
    verdict = null,
    cause = null,
    reason = null,
    durationMs = null,
    boundary = null,
    startedAt = null,
    completedAt = null,
  }) {
    const attempt = {
      reviewID: typeof reviewID === "string" ? reviewID : null,
      workerSessionID: this.workerSessionID,
      reviewerSessionID: this.reviewerSessionID,
      callID: callID ?? null,
      messageID: messageID ?? null,
      partID: partID ?? null,
      model: typeof model === "string" ? model : this.reviewerModel,
      executionState: typeof executionState === "string" ? executionState : "unknown",
      verdict: verdict ?? null,
      cause: cause ?? null,
      reason: reason ?? null,
      durationMs: durationMs ?? null,
      boundary: boundary ?? null,
      startedAt: startedAt ?? new Date().toISOString(),
      completedAt: completedAt ?? new Date().toISOString(),
    };
    if (typeof modelSource === "string" && modelSource.length > 0) {
      attempt.modelSource = modelSource;
    }
    this.attempts.push(attempt);
    saveSessionMapping(this.workerSessionID, this).catch(() => {});
    return attempt;
  }

  /**
   * Compact older review rounds to conserve memory/context.
   *
   * Preserves round, reviewID, verdict, reason, feedback, timestamp, and
   * gitHead; trims any extended boundary metadata while marking compacted.
   *
   * @param {object} [options]
   * @param {number} [options.maxRecent] keep this many recent rounds uncompacted
   * @returns {number} count of compacted rounds
   */
  compact({ maxRecent = 2 } = {}) {
    const keepCount = Math.max(1, maxRecent);
    const compactUntil = Math.max(0, this.rounds.length - keepCount);
    let compactedCount = 0;

    for (let i = 0; i < compactUntil; i++) {
      const item = this.rounds[i];
      if (!item.compacted) {
        item.compacted = true;
        // Strip deep boundary / diff representations
        if (item.boundary) {
          item.boundary = {
            reviewID: item.boundary.reviewID,
            round: item.boundary.round,
            gitHead: item.boundary.gitHead,
            isGit: item.boundary.isGit,
          };
        }
        compactedCount += 1;
      }
    }

    // Durable round presentation and model context have separate owners.
    // The host now owns automatic pressure and /compact at every model call;
    // a background compaction here could race an active review/tool loop.

    return compactedCount;
  }

  /**
   * Check whether the git HEAD has drifted since the previous review.
   *
   * @param {string | null} currentHead
   * @returns {{drifted: boolean, previousHead: string | null, currentHead: string | null}}
   */
  checkDrift(currentHead) {
    const last = this.getLastReview();
    const prevHead = last && typeof last.gitHead === "string" ? last.gitHead : null;
    const curHead = typeof currentHead === "string" ? currentHead : null;

    if (prevHead && curHead && prevHead !== curHead) {
      return { drifted: true, previousHead: prevHead, currentHead: curHead };
    }
    return { drifted: false, previousHead: prevHead, currentHead: curHead };
  }
}

export class ReviewerSessionRegistry {
  constructor() {
    /** @type {Map<string, ReviewerSession>} */
    this.sessions = new Map();
    this.deletedSessions = new Set();
  }

  /**
   * Get an existing session or create a new persistent ReviewerSession.
   *
   * @param {string} workerSessionID
   * @param {object} [options]
   * @returns {ReviewerSession}
   */
  getOrCreate(workerSessionID, options = {}) {
    const key = typeof workerSessionID === "string" && workerSessionID.length > 0
      ? workerSessionID
      : "default";

    if (this.deletedSessions.has(key)) throw new Error("worker session was deleted");
    let session = this.sessions.get(key);
    if (!session) {
      session = new ReviewerSession({
        workerSessionID: key,
        reviewerSessionID: options.reviewerSessionID,
        reviewerModel: options.reviewerModel,
        reviewerAgent: options.reviewerAgent,
        directory: options.directory,
      });
      this.sessions.set(key, session);
    }
    return session;
  }

  /**
   * Asynchronously revive session from disk mapping or host if available.
   */
  async reviveFromDisk(workerSessionID, options = {}) {
    const key = typeof workerSessionID === "string" && workerSessionID.length > 0
      ? workerSessionID
      : "default";

    const existing = this.sessions.get(key);
    if (existing) return existing;

    if (this.deletedSessions.has(key)) return null;
    const disk = await loadSessionMapping(key, null, { strict: true });
    // Context hooks and review dispatch can revive concurrently. Reuse the
    // instance installed while disk I/O was pending; never replace active debt.
    if (this.deletedSessions.has(key)) return null;
    const concurrent = this.sessions.get(key);
    if (concurrent) return concurrent;
    if (disk) {
      // Durable obligation/history does not depend on a currently healthy host.
      // ensureHostSession remains the owner of host-session availability checks.
      // Model authority (campaign 2026-09-21): a NEW dispatch resolves the
      // model fresh (explicit picker > inherited parent > fallback) and the
      // gateway passes that resolution as options.reviewerModel — it MUST win
      // over any stale durable binding. The stored model remains the recovery
      // binding for revives that carry no dispatch resolution (context hooks,
      // display) and as prior-round history. Same-reviewID continuations keep
      // their original model explicitly in the gateway resume path
      // (resumed-original), never via silent sticky state here.
      const session = new ReviewerSession({ ...disk, workerSessionID: key,
        reviewerModel: options.reviewerModel ?? disk.reviewerModel ?? disk.model,
        reviewerAgent: disk.reviewerAgent ?? disk.agent ?? options.reviewerAgent,
        directory: disk.directory ?? options.directory });
      this.sessions.set(key, session);
      if (session.reviewObligation?.state === "in_flight") {
        const pending = session.reviewObligation;
        const matching = session.rounds.filter(r => r.reviewID === pending.reviewID && r.round === pending.round &&
          r.boundary?.workerSessionID === key && r.boundary?.reviewerSessionID === pending.reviewerSessionID &&
          conclusiveReview({ ...r, executionState: "completed" }));
        const finished = session.attempts.some(a => a.reviewID === pending.reviewID &&
          a.boundary?.round === pending.round && a.executionState === "completed" && a.verdict === matching[0]?.verdict);
        session.reviewObligation = matching.length === 1 && finished && session.currentRound === pending.round
          ? null : { ...pending, state: "incomplete", reason: "interrupted" };
        // No execution is resumed. Keep the debt even if reconciliation cannot write.
        await session.persist().catch(() => {});
      }
      return session;
    }
    return options.createIfMissing === false ? null : this.getOrCreate(key, options);
  }

  /**
   * Get an existing session by workerSessionID.
   * @param {string} workerSessionID
   * @returns {ReviewerSession | null}
   */
  get(workerSessionID) {
    if (typeof workerSessionID !== "string") return null;
    return this.sessions.get(workerSessionID) ?? null;
  }

  /**
   * Reverse binding lookup (R5.3.1 §7): which worker session does a
   * reviewer session belong to? In-memory entries win; otherwise the
   * persisted mappings on disk are scanned — the reviewer's tool process
   * may be a different process than the one that created the binding.
   *
   * @param {string} reviewerSessionID
   * @returns {Promise<string | null>} workerSessionID or null
   */
  async findWorkerSessionID(reviewerSessionID) {
    if (typeof reviewerSessionID !== "string" || reviewerSessionID.length === 0) return null;
    for (const [workerSessionID, session] of this.sessions) {
      if (session.reviewerSessionID === reviewerSessionID) return workerSessionID;
    }
    try {
      const dir = getSessionStorageDir();
      const files = await readdir(dir);
      for (const file of files) {
        if (!file.endsWith(".json")) continue;
        const workerSessionID = file.slice(0, -".json".length);
        const mapping = await loadSessionMapping(workerSessionID);
        if (mapping && mapping.reviewerSessionID === reviewerSessionID) {
          return mapping.workerSessionID ?? workerSessionID;
        }
      }
    } catch {
      // unreadable storage: no binding found
    }
    return null;
  }

  /**
   * Reset / clear session for a given workerSessionID.
   * @param {string} workerSessionID
   * @returns {boolean} true if deleted
   */
  reset(workerSessionID) {
    if (typeof workerSessionID !== "string") return false;
    return this.sessions.delete(workerSessionID);
  }

  async delete(workerSessionID) {
    this.deletedSessions.add(workerSessionID);
    const session = this.sessions.get(workerSessionID);
    if (session) session.deleted = true;
    this.sessions.delete(workerSessionID);
    return removeSessionMapping(workerSessionID);
  }

  /** Clear all sessions. */
  clear() {
    this.sessions.clear();
  }

  /** Get count of active sessions. */
  get size() {
    return this.sessions.size;
  }
}
