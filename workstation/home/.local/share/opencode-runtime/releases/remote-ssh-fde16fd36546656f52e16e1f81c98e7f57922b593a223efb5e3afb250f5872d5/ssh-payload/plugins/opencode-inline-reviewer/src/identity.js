// Session identity and recursion guard.
//
// Reviewer sessions carry an explicit execution identity. The registry is the
// single source of truth that lets the gateway distinguish reviewer-originated
// tool calls from worker tool calls:
//
//   - reviewer session  -> bypass the review gateway completely (recursion
//                          guard: never review a reviewer's tool call),
//   - worker/unknown    -> every tool call passes through the gateway.

import fs from "node:fs";
import path from "node:path";
import { reviewerPath } from "./host-paths.js";

export function getReviewerIdentityStorageDir() {
  return reviewerPath("reviewer-sessions");
}

/**
 * Tracks which sessions run with the reviewer's execution identity.
 */
export class SessionIdentityRegistry {
  #reviewers = new Map(); // sessionID -> { ...binding, markedAt }
  #persist = false;

  constructor({ persist = false } = {}) {
    this.#persist = Boolean(persist);
  }

  /**
   * Explicitly mark a session as a reviewer session.
   *
   * This is the explicit binding mechanism: only sessions marked here (by
   * registered reviewer session ID, plugin configuration, or an explicit
   * session-event decision) carry the reviewer execution identity.
   *
   * @param {string} sessionID reviewer session ID (or review binding key)
   * @param {object} [binding] optional review binding metadata
   */
  markReviewerSession(sessionID, binding = {}) {
    if (typeof sessionID !== "string" || sessionID.length === 0) {
      throw new TypeError("sessionID must be a non-empty string");
    }
    this.#reviewers.set(sessionID, {
      source: "explicit",
      ...(binding && typeof binding === "object" ? binding : {}),
      markedAt: Date.now(),
    });
    if (this.#persist || binding.persist === true) {
      try {
        const dir = getReviewerIdentityStorageDir();
        fs.mkdirSync(dir, { recursive: true });
        fs.writeFileSync(path.join(dir, sessionID), JSON.stringify({ sessionID, markedAt: Date.now() }), "utf8");
      } catch {
        // ignore
      }
    }
  }

  /** @returns {boolean} whether the session was unmarked */
  unmarkReviewerSession(sessionID) {
    if (this.#persist) {
      try {
        const file = path.join(getReviewerIdentityStorageDir(), sessionID);
        if (fs.existsSync(file)) fs.unlinkSync(file);
      } catch {
        // ignore
      }
    }
    return this.#reviewers.delete(sessionID);
  }

  /** @returns {boolean} true when the session carries the reviewer identity */
  isReviewerSession(sessionID) {
    if (typeof sessionID !== "string" || sessionID.length === 0) return false;
    if (this.#reviewers.has(sessionID)) return true;
    if (this.#persist) {
      try {
        const file = path.join(getReviewerIdentityStorageDir(), sessionID);
        if (fs.existsSync(file)) {
          this.#reviewers.set(sessionID, { source: "disk-marker", markedAt: Date.now() });
          return true;
        }
      } catch {
        // ignore
      }
    }
    return false;
  }

  /** @returns {object | null} the review binding stored for the session */
  bindingOf(sessionID) {
    return this.#reviewers.get(sessionID) ?? null;
  }

  /** @returns {string[]} all reviewer session IDs */
  list() {
    return [...this.#reviewers.keys()];
  }

  /** @returns {number} number of tracked reviewer sessions */
  get size() {
    return this.#reviewers.size;
  }

  clear() {
    this.#reviewers.clear();
  }
}
