// Bound observation independently of whether a transport/storage implementation
// cooperates with AbortSignal. This never grants authority to stop a workload.
export function boundedRead(read, { timeoutMs, signal = null, timeoutCode = "EWAITTIMEOUT" } = {}) {
  return new Promise((resolve, reject) => {
    const aborter = new AbortController()
    let settled = false
    let timer
    const finish = (ok, value) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      signal?.removeEventListener?.("abort", onAbort)
      if (!ok) reject(value)
      else resolve(value)
    }
    const stop = (code, message) => {
      const error = Object.assign(new Error(message), { code })
      finish(false, error)
      aborter.abort(error)
    }
    const onAbort = () => stop("ECANCELLED", "observation cancelled; the command was not terminated")
    if (signal?.aborted) { onAbort(); return }
    signal?.addEventListener?.("abort", onAbort, { once: true })
    timer = setTimeout(() => stop(timeoutCode, "observation deadline reached"), Math.max(0, timeoutMs))
    try {
      // Both callbacks remain attached after cancellation to consume late rejects.
      Promise.resolve(read(aborter.signal)).then((value) => finish(true, value), (error) => finish(false, error))
    } catch (error) { finish(false, error) }
  })
}
