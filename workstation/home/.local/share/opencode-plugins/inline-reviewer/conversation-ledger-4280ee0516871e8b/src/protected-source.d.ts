import type { CheckSource } from './evidence-producer.js';
/** These roots are protected host configuration, never worker wire inputs. */
export function readProtectedReviewResult(input: { directory: string; file?: string; maxBytes?: number; expectedDigest?: `sha256:${string}` }): Uint8Array;
/** Original host scratch spool. Already-ACKed/deleted sources refuse; use existing custody for replay. */
export function readProtectedCheckSource(input: { root: string; sourceOperation: string }): CheckSource;
