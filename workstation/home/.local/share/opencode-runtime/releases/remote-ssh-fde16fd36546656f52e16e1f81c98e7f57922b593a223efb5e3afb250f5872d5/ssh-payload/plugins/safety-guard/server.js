import fs from "node:fs"
import path from "node:path"
import os from "node:os"
import crypto from "node:crypto"

const HOME = os.homedir()
const CONFIG_FILE = path.join(process.env.XDG_CONFIG_HOME ?? path.join(HOME, ".config"), "opencode/safety-guard.json")
const BACKUP_DIR = path.join(HOME, "backups/controlled-writes")
const AUDIT_LOG = path.join(HOME, "backups/controlled-writes.jsonl")

export function loadConfig() {
  try {
    if (fs.existsSync(CONFIG_FILE)) {
      const data = JSON.parse(fs.readFileSync(CONFIG_FILE, "utf8"))
      return {
        mode: ["enforce", "audit", "off"].includes(data.mode) ? data.mode : "enforce",
        protected_roots: Array.isArray(data.protected_roots)
          ? data.protected_roots.map((r) => path.resolve(String(r).replace(/^~(?=$|\/)/, HOME)))
          : [],
        controlled_write_max_bytes: Number(data.controlled_write_max_bytes) || 1048576
      }
    }
  } catch (err) {
    console.error("[Safety Guard V2] Config read warning:", err.message)
  }
  return { mode: "enforce", protected_roots: [], controlled_write_max_bytes: 1048576 }
}

export function isSecretPath(rawPath) {
  if (!rawPath || typeof rawPath !== "string") return false
  const clean = rawPath.trim().replace(/^['"]|['"]$/g, "")
  const norm = path.resolve(clean.replace(/^~(?=$|\/)/, HOME)).replace(/\\/g, "/")
  const base = path.posix.basename(norm)

  if (/\.(?:example|sample|template|test|dist)$/i.test(base)) return false
  if (/(?:^|\/)(?:fixtures|tests?|__tests__|examples?|docs?)\//i.test(norm)) return false

  if (/(?:^|\/)\.ssh\/(?:id_[a-zA-Z0-9_.-]+|[^/\s]+_key)(?:\.|$)/i.test(norm) && !norm.endsWith(".pub")) return true
  if (/(?:^|\/)\.gnupg\/private-keys-v1\.d(?:\/|$)/i.test(norm)) return true
  if (/(?:^|\/)\.aws\/credentials(?:\/|$)/i.test(norm)) return true
  if (/(?:^|\/)\.config\/gcloud\/.*credentials.*/i.test(norm)) return true
  if (/(?:^|\/)(?:\.netrc|\.git-credentials|\.pypirc)$/i.test(norm)) return true
  if (/(?:^|\/)opencode\/(?:auth|mcp-auth)\.json$/i.test(norm)) return true
  if (/(?:^|\/)\.docker\/config\.json$/i.test(norm)) return true
  if (/\.(?:pem|key)$/i.test(base)) return true
  if (/^\.env(?:\.(?:local|production|prod|secret))?$/i.test(base)) return true
  return false
}

export function handleControlledWrite(targetPath, toolName, maxBytes = 1048576) {
  try {
    if (!targetPath) return null
    const resolved = path.resolve(String(targetPath).replace(/^~(?=$|\/)/, HOME))
    if (!fs.existsSync(resolved)) return null
    const stat = fs.statSync(resolved)
    if (!stat.isFile() || stat.size > maxBytes || isSecretPath(resolved)) return null

    const norm = resolved.replace(/\\/g, "/")
    if (norm.startsWith("/tmp/") || norm.startsWith("/var/tmp/")) return null
    if (/(?:^|\/)(?:node_modules|\.cache|__pycache__|dist|build|target|\.next)\//i.test(norm)) return null
    if (/\.(?:safetensors|bin|pt|pth|onnx|gguf|db|sqlite|sqlite3|parquet|iso|tar|gz|zip|7z)$/i.test(norm)) return null

    if (!fs.existsSync(BACKUP_DIR)) fs.mkdirSync(BACKUP_DIR, { recursive: true, mode: 0o700 })
    fs.chmodSync(BACKUP_DIR, 0o700)

    const content = fs.readFileSync(resolved)
    const sha256 = crypto.createHash("sha256").update(content).digest("hex")
    const safeName = resolved.replace(/^\//, "").replace(/[^a-zA-Z0-9_.-]/g, "_")
    const backupFile = path.join(BACKUP_DIR, `${safeName}.${Date.now()}.bak`)
    fs.writeFileSync(backupFile, content, { mode: 0o600 })

    const entry = {
      timestamp: new Date().toISOString(),
      targetFile: resolved,
      backupFile,
      sha256,
      size: stat.size,
      tool: toolName
    }
    fs.appendFileSync(AUDIT_LOG, JSON.stringify(entry) + "\n")
    return entry
  } catch (err) {
    console.error("[Safety Guard V2] Controlled write audit warning:", err.message)
    return null
  }
}

export function splitPipeline(cmd) {
  const parts = []
  let cur = "", quote = null
  for (let i = 0; i < cmd.length; i++) {
    const c = cmd[i]
    if (quote) {
      if (c === quote && cmd[i - 1] !== "\\") quote = null
      cur += c
    } else if (c === "'" || c === '"') {
      quote = c; cur += c
    } else if (c === ";" || c === "\n" || (c === "&" && cmd[i + 1] === "&") || (c === "|" && cmd[i + 1] === "|")) {
      if (cur.trim()) parts.push(cur.trim())
      cur = ""; if (c === "&" || c === "|") i++
    } else if (c === "|") {
      if (cur.trim()) parts.push(cur.trim())
      cur = ""
    } else {
      cur += c
    }
  }
  if (cur.trim()) parts.push(cur.trim())
  return parts
}

export function tokenizeSimple(cmd) {
  const words = []
  let cur = "", quote = null
  for (let i = 0; i < cmd.length; i++) {
    const c = cmd[i]
    if (quote) {
      if (c === quote && cmd[i - 1] !== "\\") quote = null
      else cur += c
    } else if (c === "'" || c === '"') {
      quote = c
    } else if (/\s/.test(c)) {
      if (cur.length > 0) { words.push(cur); cur = "" }
    } else {
      cur += c
    }
  }
  if (cur.length > 0) words.push(cur)
  return words
}

const ROOT_SHELLS = new Set(["bash", "sh", "zsh", "fish", "csh", "tcsh", "dash", "ash", "ksh", "su"])
const SUDO_SHORT_OPTS_WITH_ARG = new Set(["u", "g", "p", "C", "D", "R", "r", "t", "T", "U", "h"])
const SUDO_LONG_OPTS_WITH_ARG = new Set([
  "--user", "--group", "--prompt", "--close-from", "--chdir",
  "--chroot", "--role", "--type", "--command-timeout", "--other-user", "--host"
])

export function parseSudoInvocation(words) {
  if (!words || words.length === 0) return null
  const base = path.basename(words[0])
  if (base !== "sudo" && base !== "doas") {
    return {
      sudo_detected: false, sudo_cmd: null, sudo_args: [],
      child_executable: words[0] || null, child_args: words.slice(1),
      interactive_shell_option: false, privileged_shell_exec: false, decision: "ALLOW"
    }
  }

  const sudoArgs = []
  let childExecutable = null, childArgs = [], interactiveShellOption = false
  let i = 1

  while (i < words.length) {
    const w = words[i]
    if (w === "--") {
      sudoArgs.push(w); i++
      if (i < words.length) { childExecutable = words[i]; childArgs = words.slice(i + 1) }
      break
    }
    if (w === "-") {
      childExecutable = w; childArgs = words.slice(i + 1); break
    }
    if (!w.startsWith("-")) {
      if (/^[a-zA-Z_][a-zA-Z0-9_]*=/.test(w)) { sudoArgs.push(w); i++; continue }
      childExecutable = w; childArgs = words.slice(i + 1); break
    }
    if (w.startsWith("--")) {
      sudoArgs.push(w)
      if (w === "--login" || w === "--shell") interactiveShellOption = true
      if (!w.includes("=") && SUDO_LONG_OPTS_WITH_ARG.has(w) && i + 1 < words.length) {
        i++; sudoArgs.push(words[i])
      }
      i++; continue
    }

    sudoArgs.push(w)
    const optStr = w.slice(1)
    for (let j = 0; j < optStr.length; j++) {
      const c = optStr[j]
      if (base === "doas") {
        if (c === "s") interactiveShellOption = true
        else if (c === "u") {
          if (optStr.slice(j + 1).length === 0 && i + 1 < words.length) { i++; sudoArgs.push(words[i]) }
          break
        }
        continue
      }
      if (SUDO_SHORT_OPTS_WITH_ARG.has(c)) {
        if (optStr.slice(j + 1).length === 0 && i + 1 < words.length) { i++; sudoArgs.push(words[i]) }
        break
      }
      if (c === "i" || c === "s") interactiveShellOption = true
    }
    i++
  }

  let privilegedShellExec = false, shellReason = null
  if (childExecutable) {
    const subCmd = path.basename(childExecutable).split(/\s+/)[0]
    if (ROOT_SHELLS.has(subCmd)) {
      privilegedShellExec = true
      shellReason = `sudo root shell (${subCmd}) is blocked`
    } else if (subCmd === "env") {
      let envIdx = 0
      while (envIdx < childArgs.length) {
        const a = childArgs[envIdx]
        if (a === "--") { envIdx++; break }
        if (/^[a-zA-Z_][a-zA-Z0-9_]*=/.test(a) || ["-i", "--ignore-environment", "-0", "--null", "-v", "--debug"].includes(a)) {
          envIdx++; continue
        }
        if (["-u", "--unset", "-C", "--chdir", "-S", "--split-string"].includes(a)) {
          envIdx += 2; continue
        }
        if (a.startsWith("-")) { envIdx++; continue }
        break
      }
      if (envIdx < childArgs.length) {
        const envSub = path.basename(childArgs[envIdx]).split(/\s+/)[0]
        if (ROOT_SHELLS.has(envSub)) {
          privilegedShellExec = true
          shellReason = `sudo env root shell (${childArgs[envIdx]}) is blocked`
        }
      }
    }
  }

  const decision = (interactiveShellOption || privilegedShellExec) ? "BLOCK" : "ALLOW"
  return {
    sudo_detected: true,
    sudo_cmd: base,
    sudo_args: sudoArgs,
    child_executable: childExecutable,
    child_args: childArgs,
    interactive_shell_option: interactiveShellOption,
    privileged_shell_exec: privilegedShellExec,
    decision,
    reason: interactiveShellOption ? "sudo interactive shell (-i/-s) is blocked" : shellReason
  }
}

export function checkPrivilegeEscape(words) {
  const parsed = parseSudoInvocation(words)
  if (!parsed || !parsed.sudo_detected || parsed.decision !== "BLOCK") return null
  return {
    guard: "Privilege-Escape Guard",
    reason: parsed.reason,
    details: parsed
  }
}

export function checkCatastrophic(words, rawCmd, config) {
  if (!words || words.length === 0) return null
  const cmdName = path.basename(words[0])

  // 1. Destructive rm
  if (cmdName === "rm") {
    const isRecursive = words.slice(1).some((w) => w.startsWith("-") && (/[rR]/.test(w) || w === "--recursive"))
    if (isRecursive) {
      const targets = words.slice(1).filter((w) => !w.startsWith("-"))
      for (const t of targets) {
        const cleanT = t.trim().replace(/^['"]|['"]$/g, "").replace(/\/+$/, "")
        if (cleanT === "" || cleanT === "/" || cleanT === "/*") {
          return { guard: "Catastrophic Guard", reason: "destructive rm / is blocked" }
        }
        if (cleanT === "/home" || cleanT === "/home/*" || cleanT === "~" || cleanT === "$HOME" || cleanT === "/root") {
          return { guard: "Catastrophic Guard", reason: `destructive rm ${cleanT} is blocked` }
        }
        if (config?.protected_roots?.length > 0) {
          const resolved = path.resolve(cleanT.replace(/^~(?=$|\/)/, HOME))
          for (const pr of config.protected_roots) {
            if (resolved === pr || resolved.startsWith(pr + "/")) {
              return { guard: "Catastrophic Guard", reason: `destructive rm on protected root '${pr}' is blocked` }
            }
          }
        }
      }
    }
    return null
  }

  // 2. File system wipes: mkfs.* / wipefs
  if (/^mkfs(?:\.[a-z0-9]+)?$/i.test(cmdName)) {
    return { guard: "Catastrophic Guard", reason: `mkfs filesystem format is blocked: ${cmdName}` }
  }
  if (cmdName === "wipefs" && words.some((w) => w === "-a" || w === "--all" || /\/dev\//i.test(w))) {
    return { guard: "Catastrophic Guard", reason: "destructive wipefs is blocked" }
  }

  // 3. dd writing directly to raw block devices
  if (cmdName === "dd" && words.some((w) => /\bof=\/dev\/(?:sd[a-z]|nvme[0-9]|vd[a-z]|hd[a-z]|mapper\/|loop)/i.test(w))) {
    return { guard: "Catastrophic Guard", reason: "dd writing directly to raw block device is blocked" }
  }

  // 4. Destructive partition tools: fdisk, parted, sfdisk, sgdisk, gdisk
  if (["fdisk", "sfdisk", "parted", "sgdisk", "gdisk"].includes(cmdName)) {
    const isListing = words.every((w) => w === "-l" || w === "--list" || w === cmdName)
    if (!isListing && words.some((w) => /\/dev\/(?:sd[a-z]|nvme[0-9]|vd[a-z]|hd[a-z])/i.test(w))) {
      return { guard: "Catastrophic Guard", reason: `destructive disk partition tool (${cmdName}) is blocked` }
    }
  }

  // 5. Git destruction on protected roots
  if (cmdName === "git" && config?.protected_roots?.length > 0) {
    let isResetHard = false, isCleanForce = false, targetDir = null
    for (let i = 1; i < words.length; i++) {
      if (words[i] === "-C" && words[i + 1]) { targetDir = words[i + 1]; i++; continue }
      if (words[i].startsWith("--git-dir=")) { targetDir = words[i].split("=")[1]; continue }
      if (words[i] === "reset" && words.slice(i + 1).some((a) => a === "--hard")) isResetHard = true
      if (words[i] === "clean" && words.slice(i + 1).some((a) => a.startsWith("-") && a.includes("f"))) isCleanForce = true
    }
    if (isResetHard || isCleanForce) {
      const resolved = targetDir ? path.resolve(targetDir.replace(/^~(?=$|\/)/, HOME)) : process.cwd()
      for (const pr of config.protected_roots) {
        if (resolved === pr || resolved.startsWith(pr + "/")) {
          return {
            guard: "Catastrophic Guard",
            reason: `destructive git ${isResetHard ? "reset --hard" : "clean -f"} on protected root '${pr}' is blocked`
          }
        }
      }
    }
  }
  return null
}

export function evaluateStatement(stmt, config, depth = 0) {
  if (depth > 2 || !stmt) return null
  const rawWords = tokenizeSimple(stmt)
  if (rawWords.length === 0) return null

  let idx = 0
  while (idx < rawWords.length && /^[a-zA-Z_][a-zA-Z0-9_]*=/.test(rawWords[idx])) idx++
  const words = rawWords.slice(idx)
  if (words.length === 0) return null

  const first = path.basename(words[0])

  // 1. Unwrap SSH wrapper: ssh [opts] host "remote cmd"
  if (first === "ssh") {
    let hostIdx = -1
    for (let i = 1; i < words.length; i++) {
      if (words[i].startsWith("-")) {
        if (["-p", "-i", "-o", "-F", "-l", "-c", "-b"].includes(words[i])) i++
        continue
      }
      hostIdx = i; break
    }
    if (hostIdx !== -1 && hostIdx + 1 < words.length) {
      const subRes = evaluateCommand(words.slice(hostIdx + 1).join(" "), config, depth + 1)
      if (subRes.blocked) return subRes
    }
    return null
  }

  // 2. Unwrap shell -c wrappers: bash -c "...", sh -c "..."
  if ((first === "bash" || first === "sh" || first === "zsh") && words.includes("-c")) {
    const cIdx = words.indexOf("-c")
    if (cIdx + 1 < words.length) {
      const subRes = evaluateCommand(words[cIdx + 1], config, depth + 1)
      if (subRes.blocked) return subRes
    }
    return null
  }

  // 3. Check Privilege-Escape & Catastrophic
  const privCheck = checkPrivilegeEscape(words)
  if (privCheck) return privCheck

  const catCheck = checkCatastrophic(words, stmt, config)
  if (catCheck) return catCheck

  // Default: PASS (ordinary command, left to OS permissions)
  return null
}

export function evaluateCommand(command, config, depth = 0) {
  if (!command || typeof command !== "string") return { blocked: false }
  const parts = splitPipeline(command)
  for (const part of parts) {
    const res = evaluateStatement(part, config, depth)
    if (res && res.guard) return { blocked: true, guard: res.guard, reason: res.reason }
  }
  return { blocked: false }
}

export function extractTargetPaths(tool, args) {
  const paths = []
  for (const k of ["filePath", "path", "directory", "file", "target", "destination", "source"]) {
    if (typeof args?.[k] === "string" && args[k]) paths.push(args[k])
  }
  if (Array.isArray(args?.files)) for (const f of args.files) if (typeof f === "string") paths.push(f)
  if (Array.isArray(args?.paths)) for (const p of args.paths) if (typeof p === "string") paths.push(p)
  if (typeof args?.patchText === "string" && args.patchText) {
    for (const line of args.patchText.split("\n")) {
      const m = line.match(/^(?:\*{3}|-{3}|\+{3})\s+([^\s\t]+)/)
      if (m && m[1] && m[1] !== "/dev/null") paths.push(m[1].replace(/^[ab]\//, ""))
    }
  }
  return [...new Set(paths.filter(Boolean))]
}

export async function checkSafety(tool, args, ctx = null) {
  const config = loadConfig()
  if (config.mode === "off") return

  if (["read", "glob", "grep", "list", "edit", "write", "patch", "apply_patch"].includes(tool)) {
    const targets = extractTargetPaths(tool, args)
    for (const t of targets) {
      if (isSecretPath(t)) {
        handleViolation("Secret Guard", "access to secret credential path is blocked", config.mode)
      }
    }
    if (["edit", "write", "patch", "apply_patch"].includes(tool)) {
      for (const t of targets) handleControlledWrite(t, tool, config.controlled_write_max_bytes)
    }
  }

  if (["shell", "bash"].includes(tool)) {
    const command = String(args?.command ?? "")
    const res = evaluateCommand(command, config)
    if (res.blocked) handleViolation(res.guard, res.reason, config.mode)
  }
}

function handleViolation(guard, reason, mode) {
  const msg = `Safety guard [${guard}]: ${reason}`
  if (mode === "audit") {
    console.warn(`[Safety Guard V2 AUDIT] would_block: ${msg}`)
    return
  }
  throw new Error(msg)
}

function argsOf(primary, fallback) {
  if (primary && typeof primary === "object") return primary
  if (fallback && typeof fallback === "object") {
    if (fallback.args && typeof fallback.args === "object") return fallback.args
    if (fallback.input && typeof fallback.input === "object") return fallback.input
    return fallback
  }
  return {}
}

export const SafetyGuardPlugin = async (ctx) => ({
  "tool.execute.before": async (input, output) => {
    await checkSafety(String(input?.tool ?? ""), argsOf(output?.args, input), ctx)
  }
})

export default {
  id: "safety-guard",
  setup: async (ctx) => {
    const registration = await ctx.tool?.hook?.("execute.before", async (event) => {
      await checkSafety(String(event.tool ?? ""), event.input ?? {}, ctx)
    })
    let disposal
    return () => disposal ??= Promise.resolve().then(() => registration?.dispose?.())
  }
}
