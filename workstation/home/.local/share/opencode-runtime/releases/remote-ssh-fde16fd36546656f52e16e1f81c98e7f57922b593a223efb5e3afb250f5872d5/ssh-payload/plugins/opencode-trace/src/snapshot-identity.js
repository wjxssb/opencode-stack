import { hash, stable } from './util.js';

// Only the outer rendering timestamp is volatile. Observation times, peer
// activity, coverage, diagnostics, handles and budgeting remain in the hash.
export const SNAPSHOT_AT_MEANING = 'snapshot_at is when the snapshot content formed; unchanged content reuses this time. It is not a heartbeat or proof of current external state.';

export function validSnapshotIdentity(value) {
  return value?.version === 1 && /^[a-f0-9]{64}$/.test(value.content_sha256 ?? '')
    && Number.isSafeInteger(value.snapshot_at) && value.snapshot_at >= 0
    && Number.isSafeInteger(value.observed_at) && value.observed_at >= value.snapshot_at;
}

export function identifySnapshot(snapshot, previous, observedAt) {
  const { snapshot_at: _renderedAt, ...content } = snapshot;
  const content_sha256 = hash(stable(content));
  return {
    version: 1, content_sha256, observed_at: observedAt,
    snapshot_at: validSnapshotIdentity(previous) && previous.content_sha256 === content_sha256
      && previous.snapshot_at <= observedAt ? previous.snapshot_at : observedAt,
  };
}
