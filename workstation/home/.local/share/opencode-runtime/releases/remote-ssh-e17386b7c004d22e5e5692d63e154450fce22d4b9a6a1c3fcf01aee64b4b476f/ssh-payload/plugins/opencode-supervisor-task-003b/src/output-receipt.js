// Copies the native producer's sealed original-byte receipt. It never hashes a
// bounded display, claims command success, or seals running/unreadable output.
export function nativeOutputSeal(info, { shellID, sessionID }) {
  const gap = (reason) => ({ outputSealGap: reason })
  if (typeof sessionID !== "string" || !sessionID || info?.id !== shellID || info?.metadata?.sessionID !== sessionID)
    return gap("OUTPUT_SEAL_OWNER_MISMATCH")
  if (!["exited", "timeout", "killed"].includes(info.status)) return gap("OUTPUT_SEAL_NOT_TERMINAL")
  const receipt = info.outputReceipt, capture = info.capture
  if (!receipt) return gap("OUTPUT_SEAL_MISSING")
  if (capture?.state !== "complete" || capture.settled !== true || !Array.isArray(capture.reasons) || capture.reasons.length ||
      !Number.isSafeInteger(capture.captured_bytes) || capture.captured_bytes < 0)
    return gap("OUTPUT_SEAL_CAPTURE_INCOMPLETE")
  if (receipt.version !== 1 || !/^[a-f0-9]{64}$/.test(receipt.sha256) || !Number.isSafeInteger(receipt.bytes) || receipt.bytes < 0 ||
      receipt.bytes !== capture.captured_bytes || receipt.shell_id !== shellID || receipt.session_id !== sessionID ||
      typeof receipt.project_id !== "string" || !receipt.project_id || /[\u0000-\u001f\u007f]/.test(receipt.project_id) ||
      typeof info.file !== "string" || !info.file.startsWith("/") || /[\u0000-\u001f\u007f]/.test(info.file))
    return gap("OUTPUT_SEAL_RECEIPT_INVALID")
  return { outputPath: info.file, outputReceipt: { ...receipt } }
}

export function attachNativeOutputSeal(result, info, owner) {
  const seal = nativeOutputSeal(info, owner)
  const metadata = { ...result.metadata }
  delete metadata.outputPath; delete metadata.outputReceipt
  metadata.supervisor = { ...metadata.supervisor }
  delete metadata.supervisor.outputSealGap
  if (seal.outputSealGap) metadata.supervisor.outputSealGap = seal.outputSealGap
  else Object.assign(metadata, seal)
  return { ...result, metadata }
}

// Called only after the durable tracker has authorized this caller and bound
// shell. Fresh native Info may be newer than the durable terminal observation.
export async function attachFreshNativeOutputSeal(result, { shellID, sessionID, fetchInfo, waiterTimeout, signal }) {
  if (waiterTimeout || typeof shellID !== "string") {
    return { ...result, metadata: { ...result.metadata, supervisor: { ...result.metadata?.supervisor,
      outputSealGap: waiterTimeout ? "OUTPUT_SEAL_WAITER_TIMEOUT" : "OUTPUT_SEAL_SHELL_UNAVAILABLE" } } }
  }
  try { return attachNativeOutputSeal(result, await fetchInfo(shellID, signal), { shellID, sessionID }) }
  catch { return { ...result, metadata: { ...result.metadata, supervisor: { ...result.metadata?.supervisor, outputSealGap: "OUTPUT_SEAL_NATIVE_UNREADABLE" } } } }
}
