import { createHash } from "node:crypto"

/** An operation identity, never a payload digest or producer credential. */
export function operationKey(namespace: string, ...identity: string[]): string {
  if (!namespace || identity.length === 0 || [namespace, ...identity].some((part) => typeof part !== "string" || part.length === 0 || part.length > 8192))
    throw new Error("operation identity requires nonempty bounded components")
  return `op1:${createHash("sha256").update(JSON.stringify([namespace, ...identity])).digest("hex")}`
}
