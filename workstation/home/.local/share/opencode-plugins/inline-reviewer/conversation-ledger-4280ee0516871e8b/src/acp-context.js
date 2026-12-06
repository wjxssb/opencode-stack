// Native context-hook binding. No model text, title, parent shape, or tool
// argument can grant Review ACP scope. Read the durable mapping afresh; loading
// a ReviewerSession here would incorrectly reconcile an active review as a crash.
import { loadSessionMapping } from "./host-session.js";
import { captureWorkspaceEvidence } from "./workspace-evidence.js";
import { workspaceObservationStatus } from "./workspace-observation.js";

export async function reviewerAcpContext({ sessionID, model, identity, sessions,
  load = loadSessionMapping, checkpoint = captureWorkspaceEvidence }) {
  if (!identity.isReviewerSession(sessionID)) return null;
  const worker = await sessions.findWorkerSessionID(sessionID);
  if (!worker) return null;
  const read = async () => {
    const mapping = await load(worker, null, { strict: true });
    const debt = mapping?.reviewObligation;
    if (mapping?.reviewerSessionID !== sessionID || debt?.reviewerSessionID !== sessionID ||
      debt.state !== "in_flight" || typeof debt.attemptID !== "string" ||
      typeof debt.checkpointFingerprint !== "string" || typeof debt.model !== "string" || (model !== undefined && debt.model !== model) ||
      !Number.isSafeInteger(mapping.hostGeneration) || !Number.isSafeInteger(debt.round) ||
      typeof mapping.directory !== "string") return null;
    return { mapping, binding: { scope: "review", workspace: mapping.directory,
      logicalSessionID: worker, hostSessionID: sessionID, generation: mapping.hostGeneration, model: debt.model,
      review: { reviewID: debt.reviewID, round: debt.round, attempt: debt.attemptID, candidate: debt.checkpointFingerprint } } };
  };
  const current = await read();
  if (!current) return null;
  const snapshot = JSON.stringify(current.binding);
  return {
    binding: current.binding,
    state: { obligation: current.mapping.reviewObligation, objective: current.mapping.campaignObjective,
      authority: "durable-reviewer-session", maintenance_can_settle_review: false },
    validate: async () => {
      if (JSON.stringify((await read())?.binding) !== snapshot) throw new Error("ACP_REVIEW_BINDING_CHANGED");
      const epoch = current.mapping.reviewObligation.observationID;
      if (epoch) {
        const witness = workspaceObservationStatus(epoch);
        if (!witness.available || witness.changed) throw new Error("ACP_REVIEW_CANDIDATE_OBSERVATION_LOST_OR_CHANGED");
      }
      const workspace = await checkpoint(current.binding.workspace);
      if (!workspace.available || workspace.fingerprint !== current.binding.review.candidate)
        throw new Error("ACP_REVIEW_CANDIDATE_CHANGED");
    },
  };
}
