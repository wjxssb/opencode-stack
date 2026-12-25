// Stable public interface for the erase redesign module.
// Additive, self-contained, and merge-ready alongside the legacy erase path.

export {
  ATOM_STATUS,
  EDGE_KIND,
  atomContentHash,
  canonicalizeText,
  canonicalizeValue,
  createAtomStore,
  decomposeContent,
  ensureAtomSchema,
  segmentGraphemes,
  sha256,
} from "./atoms.mjs"

export { DEFAULT_MAX_CLOSURE_ATOMS, DEFAULT_MAX_STEPS, computeClosure } from "./provenance.mjs"
export { createErasePipeline, runPhysicalCleanup } from "./pipeline.mjs"
export { createEraseAdapter, scrubLegacyProjections } from "./adapter.mjs"
