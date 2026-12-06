import type { VerifierPlan, CheckObservation, CheckSource, Digest } from './evidence-producer.js';
import type { CollectRequest } from './protected-bridge.js';
export interface GuardianCompletedCheck {
  spec_digest: string;
  launch_bytes: Uint8Array;
  launch: { schema_version: 1; kind: 'direct-guardian-launch'; scope: 'direct-sandbox-launch-only'; launch_id: string; spec_digest: string;
    executable: string; argv: readonly string[]; cwd: string; process: { pid: number; boot_id: string; start_ticks: string; pgid?: number };
    spawned_at: string; finished_at: string; duration_ms: number; exit_code: number | null; signal: string | null };
  stdout: Uint8Array; stderr: Uint8Array;
  output: Readonly<Record<'stdout' | 'stderr', { observed_bytes: number; retained_bytes: number; retained_digest: string; observed_digest: string; complete: boolean; errors: readonly string[]; truncated: boolean; eof_observed: boolean }>>;
  candidate: Readonly<Record<'before' | 'after', { content_ref: Digest; spec_digest: Digest; launch_id: string }>>;
}
export function createGuardianReviewerSource<Context extends object>(options: {
  contracts: { canonicalJson(value: never): string };
  /** Must bind current authenticated context to a configured guardian, freshly prove
   * actual drain and recheck immutable launch/stream/candidate records around IO. */
  readCompleted(context: Context, request: Readonly<CollectRequest>, plan: Readonly<VerifierPlan>, options: { signal: AbortSignal }): GuardianCompletedCheck | Promise<GuardianCompletedCheck>;
  readObligation(context: Context, request: Readonly<CollectRequest>, plan: Readonly<VerifierPlan>, options: { signal: AbortSignal }): { state: 'none' | 'pending' | 'unavailable'; snapshot_ref: Digest } | Promise<{ state: 'none' | 'pending' | 'unavailable'; snapshot_ref: Digest }>;
}): {
  readCompletedSource(context: Context, request: Readonly<CollectRequest>, plan: Readonly<VerifierPlan>, options: { signal: AbortSignal }): Promise<{ method: 'command'; source: CheckSource }>;
  readObservation(context: Context, request: Readonly<CollectRequest>, plan: Readonly<VerifierPlan>, options: { signal: AbortSignal }): Promise<CheckObservation>;
};
