import type { CheckSource, VerifierPlan, CheckObservation, ReviewObservation, ProducerGrant, Artifact, OperationRequest } from './evidence-producer.js';
export type Digest = `sha256:${string}`;
export type CollectRequest = { schema_version: 1; plan_ref: Digest; source_operation_ref: string };
export type CollectResponse = { schema_version: 1; status: 'prepared'; plan_ref: Digest; source_operation_ref: string; receipt_id: `rcpt_${string}`; canonical_evidence: 'prepared-not-admitted' };
export type CollectAdmission = OperationRequest & { resource_refs: readonly Digest[] };
export type CompletedSource = { method: 'command'; source: CheckSource } | { method: 'review'|'aggregate'; native_result_bytes: Uint8Array };
export function decodeCollectRequest(input: unknown): Readonly<CollectRequest>;
export function createProtectedReviewerBridge<Context extends object, Prepared extends { receipt_id: string }>(options: {
  contracts: { canonicalJson(value: never): string; parseEvidenceReceipt(value: unknown): object; assertEvidenceReceiptConsistency(value: never): void; parseProcessRef(value: unknown): object };
  gate: { assertCurrent(context: Context, request?: OperationRequest): ProducerGrant };
  custody: {
    putArtifact(context: Context, request: { source_operation_ref: string; artifact_key: string; bytes: Uint8Array; media_type: string; role: string }, options: { signal: AbortSignal; onOwned?: (settled: Promise<void>) => void }): Promise<{ artifact: Artifact }>;
    prepare(context: Context, request: { source_operation_ref: string; receipt: unknown }, options: { signal: AbortSignal; onOwned?: (settled: Promise<void>) => void }): Promise<Prepared>;
  };
  resolvePlan(context: Context, request: Readonly<CollectRequest>, options: { signal: AbortSignal; onOwned?: (settlement: Promise<void>) => void }): VerifierPlan | Promise<VerifierPlan>;
  readCompletedSource(context: Context, request: Readonly<CollectRequest>, plan: Readonly<VerifierPlan>, options: { signal: AbortSignal; onOwned?: (settlement: Promise<void>) => void }): CompletedSource | Promise<CompletedSource>;
  readObservation(context: Context, request: Readonly<CollectRequest>, plan: Readonly<VerifierPlan>, options: { signal: AbortSignal; onOwned?: (settlement: Promise<void>) => void } ): CheckObservation | ReviewObservation | Promise<CheckObservation | ReviewObservation>;
  onPrepared?(prepared: Prepared, context: Context, options: { signal: AbortSignal; request: Readonly<CollectRequest>; plan: Readonly<VerifierPlan>; onOwned(settlement: Promise<void>): void }): void | Promise<void>;
  /** Protected immutable selector; defaults to exact plan_ref. */
  resourceForRequest?(request: Readonly<CollectRequest>): Digest;
  deadlineMs?: number; maxInFlight?: number;
}): {
  handlers: Readonly<Record<'/v1/reviewer/collect', {
    maxBodyBytes: number; maxResponseBytes: number; deadlineMs: number;
    admission(input: unknown): CollectAdmission;
    execute(context: Context, input: unknown, signal: AbortSignal, execution: { deriveOperation(context: Context, request: OperationRequest): Context | Promise<Context>; retainOwned?(settlement: Promise<void>): void }): Promise<CollectResponse>;
  }>>;
  collect(context: Context, input: unknown, signal: AbortSignal, execution: { deriveOperation(context: Context, request: OperationRequest): Context | Promise<Context>; retainOwned?(settlement: Promise<void>): void }): Promise<CollectResponse>;
  status(): { closed: boolean; in_flight: number }; close(): void; whenQuiescent(): Promise<void>;
};
