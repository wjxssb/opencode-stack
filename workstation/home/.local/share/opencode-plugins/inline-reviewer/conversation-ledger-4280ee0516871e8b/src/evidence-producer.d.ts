export type Digest = `sha256:${string}`;
export type JsonValue = null | boolean | number | string | JsonValue[] | { [key: string]: JsonValue };
export interface Artifact { artifact_id: Digest; bytes: number; media_type: string; role: string; locator: string; retention_ref?: Digest }
export interface ModelBinding { provider_id: string; model_id: string; variant?: string; catalog_ref: Digest }
export interface ReviewBinding {
  definition_ref: Digest; model: ModelBinding; review_ref: string; round: number;
  worker_session_ref: string; reviewer_session_ref: string; scope_ref: Digest; input_boundary_ref: Digest;
}
export interface VerifierPlan {
  schema: 'reviewer.verifier-plan/v1'; method: 'command' | 'review' | 'aggregate'; policy_ref: Digest;
  grant_ref: string; grant_revision: number; binding: JsonValue;
  base: {
    producer: { adapter: string; build_digest: Digest; principal_ref: string };
    subject: { kind: 'execution'; task_id: string; attempt_id: string; criterion_id: string; acceptance_revision: Digest } | { kind:'aggregate';task_id:string;criterion_id:string;acceptance_revision:Digest;operation_ref:string;contract_ref:Digest;dependency_snapshot_ref:Digest };
    claim: { predicate: string; scope: string };
    environment: { host_ref: string; boot_id: string; toolchain_ref: Digest; workspace_ref: string; git_head?: string; worktree_digest: Digest; config_digest: Digest };
    validity: { candidate_must_match: boolean; expires_at: string | null };
    provenance: { source_operation_ref: string; adapter_attestation_ref: string; coverage: string };
  };
  aggregate?: { dependencies: {task_id:string;criterion_id:string;acceptance_revision:Digest;verifying_event_id:string;subject_digest:Digest;applicability_ref:Digest}[]; integration_ref:Digest; allowed_verdicts:('looks_good'|'pass')[]; require_no_findings:boolean };
  review?: ReviewBinding; obligation_snapshot_ref: Digest; artifacts: Artifact[];
  check?: { definition_ref: Digest; command: string; argv: string[]; cwd: string };
  native_review?: { [key: string]: JsonValue };
}
export interface CheckObservation {
  source_operation_ref: string;
  candidate: { before: Digest; after: Digest; unchanged: boolean; observation_ref: Digest };
  obligation: { state: 'none' | 'pending' | 'unavailable'; snapshot_ref: Digest };
  artifacts?: Artifact[];
}
export interface ReviewObservation extends CheckObservation, ReviewBinding {
  /** Original protected candidate endpoints; if supplied, retained after exact digest validation. */
  candidate_observation?: JsonValue;
  native_result_digest?: Digest;
  timing?: { started_at: string; finished_at: string; duration_ms: number };
  execution_state?: 'completed' | 'interrupted' | 'cancelled' | 'timeout' | 'error' | 'unknown';
  verdict?: 'looks_good' | 'pass' | 'changes_requested' | 'needs_context' | null;
  stale?: boolean; finding_refs?: Digest[];
}
export interface ProducerGrant {
  grant_ref: string; grant_revision: number; origin: string; mode: string;
  actor: { principal: string }; evidence_methods: readonly string[]; policy_refs: readonly Digest[];
  task_scope: readonly string[] | 'operator_all'; workspace_ref: string;
  binding: { task_id: string; attempt_id: string } | null;
}
export interface OperationRequest { operation: string; source_operation_ref: string }
export interface CheckSource {
  sourceKind?: 'guardian-direct';
  sourceOperation: string; nativeReceipt: object; nativeReceiptBytes: Uint8Array; launch: object;
  streams: Record<'stdout' | 'stderr', { bytes: Uint8Array; observed_bytes: number; captured_bytes: number; observed_sha256: Digest; captured_sha256: Digest; complete: boolean; reasons: string[] }>;
}
export interface ProducerOptions<Context, Prepared> {
  signal?: AbortSignal;
  /** Protected callback only; honor the request signal and final live gate. */
  onPrepared?(value: Prepared, context: Context, options: { signal: AbortSignal }): void | Promise<void>;
}
export class ReviewerEvidenceError extends Error { readonly code: string }
export function createIndependentReviewerProducer<Context extends object, Prepared extends { receipt_id: string }>(options: {
  contracts: { canonicalJson(value: never): string; parseEvidenceReceipt(value: unknown): object; assertEvidenceReceiptConsistency(value: never): void; parseProcessRef(value: unknown): object };
  custody: {
    putArtifact(context: Context, request: { source_operation_ref: string; artifact_key: string; bytes: Uint8Array; media_type: string; role: string }, options: { signal: AbortSignal; onOwned?: (settled: Promise<void>) => void }): Promise<{ artifact: Artifact }>;
    prepare(context: Context, request: { source_operation_ref: string; receipt: unknown }, options: { signal: AbortSignal; onOwned?: (settled: Promise<void>) => void }): Promise<Prepared>;
  };
  gate: { assertCurrent(context: Context, request?: OperationRequest): ProducerGrant };
  authorizeOperation(context: Context, request: OperationRequest): Context | Promise<Context>;
  resolveVerifierPlan(context: Context, source: string, options: { signal: AbortSignal }): VerifierPlan | Promise<VerifierPlan>;
  readReviewObservation(context: Context, source: string, options: { signal: AbortSignal } ): CheckObservation | ReviewObservation | Promise<CheckObservation | ReviewObservation>;
  deadlineMs?: number;
}): {
  checkSink(context: Context, options?: ProducerOptions<Context, Prepared>): (source: CheckSource, delivery?: { signal?: AbortSignal }) => Promise<{
    status: 'durable'; receiptArtifact: Artifact; outputArtifacts: Artifact[]; retentionRefs: Digest[];
    canonicalReceiptId: string; canonicalEvidence: 'prepared-not-admitted';
  }>;
  prepareAggregate(context: Context, request: { source_operation_ref: string; native_result_bytes: Uint8Array }, options?: ProducerOptions<Context, Prepared>): Promise<{ prepared: Prepared; context: Context; nativeResultArtifact: Artifact }>;
  prepareReview(context: Context, request: { source_operation_ref: string; native_result_bytes: Uint8Array }, options?: ProducerOptions<Context, Prepared>): Promise<{ prepared: Prepared; context: Context; nativeResultArtifact: Artifact }>;
};
